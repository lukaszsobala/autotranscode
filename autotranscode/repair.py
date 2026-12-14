"""`autotranscode repair`: put right encodes whose sound drops out after a seek.

Up to 0.4.10, a film with subtitles came out of the mux with stretches of its
sound written ahead of its picture, up to as long as the subtitles stayed quiet;
a film remuxed by `regrain`, with its scene list attached, had the whole film's
sound written before its picture (mux.SUBTITLE_INPUT says why). Nothing was lost:
every packet is there, in the wrong place. But a player that seeks lands on a
picture whose sound lies behind it in the file, and stays silent until the sound
catches up with where it is playing.

`repair` reads each file through and measures how far its sound runs ahead.
Over LEAD_LIMIT, the file is written again: the same packets, tracks, tags,
dispositions and chapters, the video, the audio and the rest each read from an
opening of the file of its own, so the muxer is handed them in step. The new
file must hold every track's packets as the old one did, and keep in step, before
it takes the old one's place, with its modification time, so a library sorted by
date added stays as it was. A file that changes while it is being repaired (a
regrain finishing, say) is left as it is.

Its own lock is the file: it can run beside a `run`, which only adds new files.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path

from . import pipeline, regrain
from .config import Config
from .state import Ledger
from .tools import Toolchain
from .util import CommandError, flush, human_duration, human_size, log, run

# How far the sound may run ahead of the picture, in seconds. A muxer writing in
# step keeps it to a fraction of a second; the films it was written for had it
# at 5 to 6000.
LEAD_LIMIT = 2.0

# Which opening of the file each kind of track is read from (remux_command); any
# other kind, subtitles and attachments among them, from the third.
OPENING = {"video": 0, "audio": 1}

PART_SUFFIX = ".repair.part"
STAGED_NEW = ".repair.out.mkv"   # ".out.mkv": `clean` knows it as half-written
NEW_ROOM = 1.1


@dataclass(frozen=True, slots=True)
class Scan:
    """A file's packets, read through."""
    lead: float     # the most seconds the sound was written ahead of the picture
    places: int     # stretches where that ran over LEAD_LIMIT
    # For each track that has packets: how many, their bytes, the first and last
    # timestamps. The same in a remux that copied every packet.
    tracks: dict[int, tuple[int, int, str, str]]

    @property
    def in_step(self) -> bool:
        return self.lead <= LEAD_LIMIT


def scan(chain: Toolchain, path: Path, found: list[regrain.Track]) -> Scan:
    """Read every packet of `path`, whose tracks are `found`."""
    film = regrain.film_track(found).index
    audio = {track.index for track in found if track.kind == "audio"}
    out = run([chain.ffprobe, "-v", "error", "-show_entries",
               "packet=stream_index,dts_time,size", "-of", "compact=p=0", str(path)]).stdout
    return measure(out.splitlines(), film, audio)


def measure(lines: list[str], film: int, audio: set[int]) -> Scan:
    """`scan` over ffprobe's lines, "stream_index=1|dts_time=0.032000|size=2560"."""
    tracks: dict[int, list] = {}   # count, bytes, first and last timestamps
    sound = None          # the latest sound written so far
    lead = 0.0
    places = 0
    over = False
    for line in lines:
        fields: dict[str, str] = {}
        for part in line.split("|"):
            key, _, value = part.partition("=")
            fields[key] = value
        try:
            index = int(fields["stream_index"])
            size = int(fields.get("size") or 0)
        except (KeyError, ValueError):
            continue
        stamp = fields.get("dts_time", "N/A")
        seen = tracks.setdefault(index, [0, 0, stamp, stamp])
        seen[0] += 1
        seen[1] += size
        seen[3] = stamp
        try:
            at = float(stamp)
        except ValueError:
            continue
        if index in audio:
            sound = at if sound is None else max(sound, at)
        elif index == film and sound is not None:
            ahead = sound - at
            lead = max(lead, ahead)
            if ahead > LEAD_LIMIT and not over:
                places += 1
            over = ahead > LEAD_LIMIT
    return Scan(lead, places, {index: (n, size, first, last)
                               for index, (n, size, first, last) in tracks.items()})


def remux_command(chain: Toolchain, path: Path, found: list[regrain.Track], aspect: str,
                  part: Path) -> list[str]:
    """`path` written again to `part` as it is, but in step: three openings of it,
    the video read from the first, the audio from the second, the rest from the
    third (mux.SUBTITLE_INPUT tells why). The times as they were (-copyts), every
    track's dispositions set by hand (ffmpeg would otherwise mark the first of
    several subtitles default when none is), the tags, chapters and attachments
    copied."""
    argv = [chain.ffmpeg, "-hide_banner", "-v", "error", "-y", "-copyts",
            "-i", str(path), "-i", str(path), "-i", str(path)]
    for track in found:
        argv += ["-map", f"{OPENING.get(track.kind, 2)}:{track.index}"]
    argv += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0"]
    for number, track in enumerate(found):
        argv += [f"-disposition:{number}", "+".join(track.flags) or "0"]
    if aspect:
        film = found.index(regrain.film_track(found))
        argv += [f"-aspect:{film}", aspect]
    return [*argv, "-f", "matroska", str(part)]


def check(chain: Toolchain, old: Path, new: Path, before: Scan) -> None:
    """Raise ValueError unless `new` is `old` (`before` its scan) in step: the same
    tracks with the same tags and dispositions, every packet, the same starts,
    chapters and length."""
    was, now = regrain.tracks(chain, old), regrain.tracks(chain, new)
    if [(t.kind, t.codec, t.tags, t.flags) for t in was] != \
            [(t.kind, t.codec, t.tags, t.flags) for t in now]:
        raise ValueError("the tracks, their tags or their dispositions changed")
    after = scan(chain, new, now)
    if after.tracks != before.tracks:
        changed = sorted(index for index in {*before.tracks, *after.tracks}
                         if before.tracks.get(index) != after.tracks.get(index))
        raise ValueError(f"the packets of track(s) {changed} changed")
    if not after.in_step:
        raise ValueError(f"the sound still runs {after.lead:.1f}s ahead of the picture")
    head, new_head = regrain.layout(chain, old), regrain.layout(chain, new)
    if head.starts != new_head.starts:
        raise ValueError(f"the tracks start at other times: {head.starts} -> {new_head.starts}")
    if head.chapters != new_head.chapters:
        raise ValueError("the chapters changed")
    if abs(head.duration - new_head.duration) > regrain.DURATION_TOLERANCE:
        raise ValueError(f"the length changed by {new_head.duration - head.duration:.2f}s")


def _new_path(path: Path, cfg: Config) -> Path:
    """Where the new file is written: in the staging directory when staging is on
    and there is room, so the library's disk sees one read and one write; else
    beside the old file."""
    beside = path.with_name(path.name + PART_SUFFIX)
    if not cfg.staging.enabled:
        return beside
    staged = pipeline._staged_path(path, cfg, STAGED_NEW)
    try:
        staged.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(staged.parent).free >= NEW_ROOM * path.stat().st_size:
            return staged
    except OSError:
        pass
    return beside


def describe(found: Scan) -> str:
    places = "1 place" if found.places == 1 else f"{found.places} places"
    return f"the sound runs up to {found.lead:.0f}s ahead of the picture in {places}"


def repair_one(path: Path, chain: Toolchain, cfg: Config, ledger: Ledger,
               check_only: bool) -> str:
    """Repair one file in place, or with `check_only` say whether it needs it; what
    became of it, beginning "fine", "needs repair", "repaired" or "skipped"."""
    found = regrain.tracks(chain, path)
    if not any(track.kind == "audio" for track in found):
        return "fine: no sound"
    try:
        regrain.film_track(found)
    except ValueError:
        return "skipped: no video"
    stat = path.stat()
    before = scan(chain, path, found)
    if before.in_step:
        return f"fine: the sound keeps step with the picture (at most {before.lead:.1f}s ahead)"
    if check_only:
        return f"needs repair: {describe(before)}"
    log.info("  %s; writing it again", describe(before))
    _, aspect = regrain.video_details(chain, path, regrain.film_track(found).index)
    part = _new_path(path, cfg)
    # Marked as `run` and `regrain` mark theirs, so a `clean` meanwhile leaves the
    # half-written file in the staging directory alone.
    work = cfg.work_dir / pipeline.source_digest(path)
    work.mkdir(parents=True, exist_ok=True)
    running = work / pipeline.RUNNING_FILE
    running.write_text(str(os.getpid()), encoding="ascii")
    try:
        run(remux_command(chain, path, found, aspect, part))
        check(chain, path, part, before)
        now = path.stat()
        if (now.st_size, now.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
            return "skipped: the file changed while it was being repaired"
        if part.parent == path.parent:
            flush(part)
            os.replace(part, path)
        else:
            regrain.put_back(part, path)
    finally:
        part.unlink(missing_ok=True)
        running.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            work.rmdir()   # it held only the mark
    os.chmod(path, stat.st_mode & 0o7777)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    size = path.stat().st_size
    for key, record in list(ledger.records.items()):
        if record.output and Path(record.output).resolve() == path.resolve():
            ledger.change(key, lambda kept: replace(kept, output_bytes=size))
    return "repaired"


def targets(inputs: list[Path], ledger: Ledger) -> list[Path]:
    """The Matroska files among `inputs` and in their folders; none: every finished
    encode in the ledger."""
    if not inputs:
        return sorted(path for path in ledger.outputs() if path.is_file())
    found: list[Path] = []
    for item in inputs:
        item = item.expanduser()
        if item.is_dir():
            found += sorted(path for path in item.rglob("*.mkv") if path.is_file()
                            and not path.name.startswith(pipeline.APPLEDOUBLE))
        elif item.is_file():
            found.append(item)
        else:
            log.warning("not found: %s", item)
    return list(dict.fromkeys(path.absolute() for path in found))


def main(cfg: Config, chain: Toolchain, inputs: list[Path], *, check_only: bool = False) -> int:
    ledger = Ledger(cfg.state_path)
    found = targets(inputs, ledger)
    if not found:
        log.error("nothing to repair")
        return 1
    counts = {"fine": 0, "needs repair": 0, "repaired": 0, "skipped": 0}
    failures = 0
    try:
        with pipeline.stop_signals():
            for number, path in enumerate(found, 1):
                log.info("[%d/%d] %s", number, len(found), path)
                started = time.monotonic()
                try:
                    outcome = repair_one(path, chain, cfg, ledger, check_only)
                except (CommandError, OSError, ValueError) as exc:
                    failures += 1
                    detail = (exc.stderr.strip()[-300:] if isinstance(exc, CommandError)
                              else str(exc))
                    log.error("  failed, the file is unchanged: %s", detail)
                    continue
                counts[next(kind for kind in counts if outcome.startswith(kind))] += 1
                if outcome == "repaired":
                    log.info("  repaired in %s (%s)", human_duration(time.monotonic() - started),
                             human_size(path.stat().st_size))
                else:
                    log.info("  %s", outcome)
    except KeyboardInterrupt:
        log.warning("stopped; the file in progress is unchanged")
        return 130
    said = {"fine": "fine", "needs repair": "to repair", "repaired": "repaired",
            "skipped": "skipped"}
    summary = ", ".join(f"{n} {said[kind]}" for kind, n in counts.items() if n)
    log.info("%d file(s): %s%s", len(found), summary or "none done",
             f", {failures} failed" if failures else "")
    if check_only and counts["needs repair"]:
        log.info("run `autotranscode repair` without --check to repair them")
    return 1 if failures or (check_only and counts["needs repair"]) else 0
