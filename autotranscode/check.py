"""`autotranscode check`: read finished encodes through, packet by packet, and say
what is wrong with them; with `--fix`, put right what a remux of the file can.
`run` checks each new encode the same way before it keeps it (after_mux).

What it finds:

- Sound written ahead of its picture. Up to 0.4.10, a video with subtitles came
  out of the mux with stretches of its sound written ahead of its picture, up to
  as long as the subtitles stayed quiet; a video remuxed by `regrain`, with its
  scene list attached, or muxed from a source with an attachment of its own, had
  the whole video's sound written before its picture (mux.SUBTITLE_INPUT says
  why). Nothing was lost: every packet is there, in the wrong place. But a player
  that seeks lands on a picture whose sound lies behind it in the file, and stays
  silent until the sound catches up with where it is playing. A remux puts it
  right: the same packets, tracks, tags, dispositions and chapters, the video,
  the audio and the rest each read from an opening of the file of its own, so
  the muxer is handed them in step.
- Holes: stretches of the picture or of a sound track with no packets, or a
  track with none at all.
- A sound track that starts or ends well apart from the picture, or a picture
  that ends before its sound: an encode cut short.

No remux puts the last two right. The file's source, when the ledger knows it
and it is still there, is read through as well, to tell what the encode lost
from what it was given: a source with a gap in its sound passes it on. Only the
same track's problem in the source counts, and only when it is no smaller: the
source's 2-second hole does not excuse a 30-second one.

A file put right must hold every track's packets as the old one did, and keep in
step, before it takes the old one's place, with its modification time, so a
library sorted by date added stays as it was. It is held against `regrain`
(util.holding) from the first look to the last; it takes no run lock, so it can
run beside a `run`, which only adds new files.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import pipeline, regrain
from .config import Config
from .state import Ledger, Record
from .tools import Toolchain
from .util import (
    Busy,
    CommandError,
    flush,
    holding,
    human_duration,
    human_size,
    log,
    run,
)

# How far the sound may run ahead of the picture, in seconds. A muxer writing in
# step keeps it to a fraction of a second; the mux of 0.4.10 and earlier let it
# reach minutes, or the whole video.
LEAD_LIMIT = 2.0

# The longest wait between two packets of a track that is not a hole, in seconds,
# by kind. Sound comes in packets of a few hundredths of a second, end to end;
# a video's frames as rarely as a second apart, held on screen at a variable rate.
# Subtitles are quiet for minutes, and have no holes.
HOLES = {"video": 2.0, "audio": 1.0}

# How far apart a sound track may start or end from the picture, in seconds: a
# source's tracks seldom end together, but by a moment.
APART = 5.0

# How near a problem of the source's must be to count as the same, in seconds.
SAME_PLACE = 1.0

# Which opening of the file each kind of track is read from (remux_command); any
# other kind, subtitles and attachments among them, from the third.
OPENING = {"video": 0, "audio": 1}

PART_SUFFIX = ".check.part"
STAGED_NEW = ".check.out.mkv"   # ".out.mkv": `clean` knows it as half-written
NEW_ROOM = 1.1


@dataclass(frozen=True, slots=True)
class Scan:
    """A file's packets, read through."""
    lead: float     # the most seconds the sound was written ahead of the picture
    places: int     # stretches where that ran over LEAD_LIMIT
    # For each track that has packets: how many, their bytes, the first and last
    # timestamps they have ("N/A" if none). The same in a remux that copied every
    # packet.
    tracks: dict[int, tuple[int, int, str, str]]
    # For the picture and each sound track: its holes, where each starts and how
    # many seconds it lasts.
    holes: dict[int, list[tuple[float, float]]] = field(default_factory=dict)

    @property
    def in_step(self) -> bool:
        return self.lead <= LEAD_LIMIT


@dataclass(frozen=True, slots=True)
class Problem:
    """Something wrong with a file that a remux cannot put right."""
    what: str       # "hole", "empty" (no packets), "late" or "early" (a sound
                    # track's start or end), or "short" (the picture's end)
    kind: str       # the kind of track it is in, "video" or "audio"
    at: float       # seconds from the picture's start to the hole, or to the track's edge
    seconds: float  # how long the hole is, or how far apart the track's edge
    # Which sound track, counted among the sound tracks from 0: the mux carries
    # every one of the source's, in its order, where their indices may change.
    track: int = 0

    def __str__(self) -> str:
        sound = f"sound track {self.track + 1}"
        if self.what == "empty":
            return f"{sound} has no packets" if self.kind == "audio" \
                else "the picture has no packets"
        if self.what == "hole":
            name = sound if self.kind == "audio" else "the picture"
            return f"{name} has nothing for {self.seconds:.1f}s at {_clock(self.at)}"
        if self.what == "late":
            return f"{sound} starts {self.seconds:.0f}s after the picture"
        if self.what == "early":
            return f"{sound} ends {self.seconds:.0f}s before the picture"
        return f"the picture ends {self.seconds:.0f}s before the sound"


@dataclass(frozen=True, slots=True)
class Verdict:
    """What `check_one` found and did."""
    outcome: str    # beginning "fine", "to fix", "fixed" or "skipped"
    damage: list[Problem] = field(default_factory=list)   # what no remux puts right


class LedgerNotUpdated(Exception):
    """The file is as it should be, but its size could not be written to the ledger."""


def _clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 3600}:{whole // 60 % 60:02d}:{whole % 60:02d}"


def scan(chain: Toolchain, path: Path, found: list[regrain.Track]) -> Scan:
    """Read every packet of `path`, whose tracks are `found`."""
    picture = regrain.film_track(found).index
    kinds = {track.index: track.kind for track in found}
    out = run([chain.ffprobe, "-v", "error", "-show_entries",
               "packet=stream_index,dts_time,size", "-of", "compact=p=0", str(path)]).stdout
    return measure(out.splitlines(), picture, kinds)


def measure(lines: list[str], picture: int, kinds: dict[int, str]) -> Scan:
    """`scan` over ffprobe's lines, "stream_index=1|dts_time=0.032000|size=2560";
    `kinds` the kind of each track by its index, `picture` the picture's."""
    audio = {index for index, kind in kinds.items() if kind == "audio"}
    tracks: dict[int, list] = {}   # count, bytes, first and last timestamps
    previous: dict[int, float] = {}
    holes: dict[int, list[tuple[float, float]]] = {}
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
        seen = tracks.setdefault(index, [0, 0, "N/A", "N/A"])
        seen[0] += 1
        seen[1] += size
        try:
            at = float(stamp)
        except ValueError:
            continue   # a source's first H.264 frames, often
        if seen[2] == "N/A":
            seen[2] = stamp
        seen[3] = stamp
        if index in audio or index == picture:
            limit = HOLES["audio" if index in audio else "video"]
            if index in previous and at - previous[index] > limit:
                holes.setdefault(index, []).append((previous[index], at - previous[index]))
            previous[index] = max(at, previous.get(index, at))
        if index in audio:
            sound = at if sound is None else max(sound, at)
        elif index == picture and sound is not None:
            ahead = sound - at
            lead = max(lead, ahead)
            if ahead > LEAD_LIMIT and not over:
                places += 1
            over = ahead > LEAD_LIMIT
    return Scan(lead, places,
                {index: (n, size, first, last) for index, (n, size, first, last) in tracks.items()},
                holes)


def _span(seen: tuple[int, int, str, str]) -> tuple[float, float] | None:
    try:
        return float(seen[2]), float(seen[3])
    except ValueError:
        return None


def problems(found: Scan, tracks: list[regrain.Track]) -> list[Problem]:
    """What is wrong with the file `found` was read from, whose tracks are
    `tracks`, that a remux cannot put right; places counted from its picture's
    start. A picture or sound track with no packets (that have a time) is one."""
    picture = regrain.film_track(tracks).index
    span = _span(found.tracks[picture]) if picture in found.tracks else None
    if span is None:
        return [Problem("empty", "video", 0.0, 0.0)]
    start, end = span
    sounds = [track.index for track in tracks if track.kind == "audio"]
    out = [Problem("hole", "audio" if index in sounds else "video", at - start, seconds,
                   sounds.index(index) if index in sounds else 0)
           for index, holes in found.holes.items() for at, seconds in holes]
    ends = []
    for number, index in enumerate(sounds):
        sound = _span(found.tracks[index]) if index in found.tracks else None
        if sound is None:
            out.append(Problem("empty", "audio", 0.0, 0.0, number))
            continue
        if sound[0] - start > APART:
            out.append(Problem("late", "audio", sound[0] - start, sound[0] - start, number))
        if end - sound[1] > APART:
            out.append(Problem("early", "audio", sound[1] - start, end - sound[1], number))
        ends.append(sound[1])
    if ends and max(ends) - end > APART:
        out.append(Problem("short", "video", end - start, max(ends) - end))
    return sorted(out, key=lambda problem: problem.at)


def in_source(problem: Problem, theirs: list[Problem]) -> bool:
    """Whether the source had `problem` too, `theirs` being the source's: in the
    same track, and no worse there. A hole must lie within one of the source's,
    give or take SAME_PLACE."""
    for other in theirs:
        if (other.what, other.kind, other.track) != (problem.what, problem.kind,
                                                     problem.track):
            continue
        if problem.what == "hole":
            if other.at - SAME_PLACE <= problem.at and \
                    problem.at + problem.seconds <= other.at + other.seconds + SAME_PLACE:
                return True
        elif other.seconds >= problem.seconds - SAME_PLACE:
            return True
    return False


def source_problems(chain: Toolchain, source: Path) -> list[Problem]:
    found = regrain.tracks(chain, source)
    return problems(scan(chain, source, found), found)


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
        picture = found.index(regrain.film_track(found))
        argv += [f"-aspect:{picture}", aspect]
    return [*argv, "-f", "matroska", str(part)]


def confirm(chain: Toolchain, old: Path, new: Path, before: Scan) -> None:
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


def rewrite(chain: Toolchain, path: Path, found: list[regrain.Track], before: Scan,
            part: Path) -> None:
    """Write `path` (`found` its tracks, `before` its scan) again to `part`, in
    step, and confirm it."""
    _, aspect = regrain.video_details(chain, path, regrain.film_track(found).index)
    run(remux_command(chain, path, found, aspect, part))
    confirm(chain, path, part, before)


def describe(found: Scan) -> str:
    places = "1 place" if found.places == 1 else f"{found.places} places"
    return f"the sound runs up to {found.lead:.0f}s ahead of the picture in {places}"


def after_mux(chain: Toolchain, path: Path, source: Path) -> list[Problem]:
    """`run`'s check of the new encode `path` of `source`, before it is kept. Its
    sound in step with its picture, it is written again in place when not (which
    since 0.4.11 it should be); the problems that no remux puts right and that
    the source has not got are logged and given back."""
    found = regrain.tracks(chain, path)
    before = scan(chain, path, found)
    if not before.in_step:
        log.warning("  %s; writing it again", describe(before))
        part = path.with_name(path.name + PART_SUFFIX)
        try:
            rewrite(chain, path, found, before, part)
            flush(part)
            os.replace(part, path)
        finally:
            part.unlink(missing_ok=True)
    trouble = problems(before, found)
    if trouble:
        theirs = source_problems(chain, source)
        trouble = [problem for problem in trouble if not in_source(problem, theirs)]
    for problem in trouble:
        log.warning("  %s, which the source has not", problem)
    return trouble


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


def _records(path: Path, ledger: Ledger) -> Iterator[tuple[str, Record]]:
    """The ledger's records of `path`, an encode, with their keys."""
    for key, record in list(ledger.records.items()):
        if record.output and Path(record.output).resolve() == path.resolve():
            yield key, record


def _source(path: Path, ledger: Ledger) -> Path | None:
    """The source `path` was made from, when the ledger knows it and it is still there."""
    for _, record in _records(path, ledger):
        if Path(record.source).is_file():
            return Path(record.source)
    return None


def settle(path: Path, ledger: Ledger, state: str) -> None:
    """Bring the size the ledger has of `path` up to date: after a fix, or for a
    video written again elsewhere, or after a fix whose ledger change failed.
    `state` says how the file is, for the error."""
    size = path.stat().st_size

    # Still this video's record when the change comes: forgotten since and its source
    # encoded again elsewhere, the key holds the new encode's, not this one's.
    def resize(kept: Record) -> Record:
        ours = kept.output and Path(kept.output).resolve() == path.resolve()
        return replace(kept, output_bytes=size) if ours else kept

    try:
        for key, record in _records(path, ledger):
            if record.output_bytes != size:
                ledger.change(key, resize)
    except OSError as exc:
        raise LedgerNotUpdated(f"{state}, but its size could not be written to the "
                               f"ledger: {exc}") from exc


def _looked_at(path: Path, chain: Toolchain,
               ledger: Ledger) -> tuple[Scan, list[regrain.Track], list[Problem]]:
    """`path` read through: its scan, its tracks, and what is wrong with it that no
    remux puts right and its source has not got (all of it when the source is not
    known), each logged."""
    found = regrain.tracks(chain, path)
    regrain.film_track(found)   # ValueError: no video
    before = scan(chain, path, found)
    trouble = problems(before, found)
    if not trouble:
        return before, found, []
    source = _source(path, ledger)
    if source is None:
        for problem in trouble:
            log.warning("  %s (its source is not known, or gone: it may have had it)",
                        problem)
        return before, found, trouble
    theirs = source_problems(chain, source)
    damage = []
    for problem in trouble:
        if in_source(problem, theirs):
            log.info("  %s, as in its source", problem)
        else:
            log.warning("  %s, which its source has not", problem)
            damage.append(problem)
    return before, found, damage


def _in_step(found: Scan) -> str:
    return f"the sound keeps step with the picture (at most {found.lead:.1f}s ahead)"


def check_one(path: Path, chain: Toolchain, cfg: Config, ledger: Ledger,
              fix: bool) -> Verdict:
    """Check one file, and with `fix` put it right in place when a remux can."""
    if not fix:
        try:
            before, _, damage = _looked_at(path, chain, ledger)
        except ValueError:
            return Verdict("skipped: no video")
        if before.in_step:
            return Verdict(f"fine: {_in_step(before)}", damage)
        return Verdict(f"to fix: {describe(before)}", damage)
    try:
        with holding(path):
            return _fix(path, chain, cfg, ledger)
    except Busy as exc:
        return Verdict(f"skipped: {exc}")


def _fix(path: Path, chain: Toolchain, cfg: Config, ledger: Ledger) -> Verdict:
    """check_one's --fix, with `path` held."""
    stat = path.stat()
    try:
        before, found, damage = _looked_at(path, chain, ledger)
    except ValueError:
        return Verdict("skipped: no video")
    if before.in_step:
        settle(path, ledger, "the file is fine")
        return Verdict(f"fine: {_in_step(before)}", damage)
    log.info("  %s; writing it again", describe(before))
    part = _new_path(path, cfg)
    # Marked as `run` and `regrain` mark theirs, so a `clean` meanwhile leaves the
    # half-written file in the staging directory alone.
    work = cfg.work_dir / pipeline.source_digest(path)
    work.mkdir(parents=True, exist_ok=True)
    running = work / pipeline.RUNNING_FILE
    running.write_text(str(os.getpid()), encoding="ascii")
    try:
        rewrite(chain, path, found, before, part)
        now = path.stat()
        if (now.st_size, now.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
            return Verdict("skipped: the file changed while it was being fixed")
        if part.parent == path.parent:
            flush(part)
            os.replace(part, path)
        else:
            # Not regrain's own ".regrain.part", which a regrain may be writing.
            regrain.put_back(part, path, PART_SUFFIX)
    finally:
        part.unlink(missing_ok=True)
        running.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            work.rmdir()   # it held only the mark
    os.chmod(path, stat.st_mode & 0o7777)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    settle(path, ledger, "the file is fixed")
    return Verdict("fixed", damage)


def targets(inputs: list[Path], ledger: Ledger) -> list[Path]:
    """The Matroska files among `inputs` and in their folders; none: every finished
    encode in the ledger, where it was written. One moved since is not found
    there: those are counted in a warning, which says to name their folders."""
    if not inputs:
        recorded = ledger.outputs()
        found = sorted(path for path in recorded if path.is_file())
        if gone := len(recorded) - len(found):
            log.warning("%d finished encode(s) are no longer where they were written; if "
                        "they were moved, name the folders that hold them", gone)
        return found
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


def main(cfg: Config, chain: Toolchain, inputs: list[Path], *, fix: bool = False) -> int:
    ledger = Ledger(cfg.state_path)
    found = targets(inputs, ledger)
    if not found:
        log.error("nothing to check")
        return 1
    counts = {"fine": 0, "to fix": 0, "fixed": 0, "skipped": 0}
    damaged = 0
    failures = 0
    try:
        with pipeline.stop_signals():
            for number, path in enumerate(found, 1):
                log.info("[%d/%d] %s", number, len(found), path)
                started = time.monotonic()
                try:
                    verdict = check_one(path, chain, cfg, ledger, fix)
                except LedgerNotUpdated as exc:
                    failures += 1
                    log.error("  %s", exc)
                    continue
                except (CommandError, OSError, ValueError) as exc:
                    failures += 1
                    detail = (exc.stderr.strip()[-300:] if isinstance(exc, CommandError)
                              else str(exc))
                    log.error("  failed, the file is unchanged: %s", detail)
                    continue
                outcome = verdict.outcome
                counts[next(kind for kind in counts if outcome.startswith(kind))] += 1
                damaged += bool(verdict.damage)
                if outcome == "fixed":
                    log.info("  fixed in %s (%s)", human_duration(time.monotonic() - started),
                             human_size(path.stat().st_size))
                else:
                    log.info("  %s", outcome)
    except KeyboardInterrupt:
        log.warning("stopped; the file in progress is unchanged")
        return 130
    summary = ", ".join(f"{n} {kind}" for kind, n in counts.items() if n)
    if damaged:
        summary += f"; {damaged} with damage no remux puts right"
    log.info("%d file(s): %s%s", len(found), summary or "none done",
             f", {failures} failed" if failures else "")
    if counts["to fix"]:
        log.info("run `autotranscode check --fix` to put right the sound of those to fix")
    if damaged:
        log.info("to make a damaged one again from its source: delete it, "
                 "`autotranscode forget` it, then `autotranscode run` the source")
    return 1 if failures or damaged or counts["to fix"] else 0
