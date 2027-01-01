"""Whether what an earlier run encoded still belongs to this encode.

Av1an resumes from whatever chunk list it finds in its temp directory. It checks
neither the source nor the settings, so on its own it would:

- finish a source replaced since (a better release under the same name) with the
  old one's chunks, cut at the old one's frames;
- carry on with the encoder flags the film started with -- they are kept with each
  chunk -- while taking the filters and pixel format from the new command line;
- fail on every run once the file it was reading is gone: its script names the
  staged copy, not the library file.

So each encode leaves a fingerprint beside the chunks: the source's size and
duration, the file Av1an reads, and the command line flags that shape the
picture. A changed source or a lost file starts the film again. Changed settings
are the operator's call (`library.on_changed_settings`): start again, finish the
film as it began, or leave it for now.

Av1an deletes its chunks once it has joined them. The joined encode is then all
there is, with the grain and the mux still to come, so `finish` notes it in the
fingerprint and a rerun takes it up by the same rules (`finished`). Without that
a stop during the grain estimate encoded the whole film again.
"""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

from .config import Config
from .probe import MediaInfo
from .tools import VAPOURSYNTH_CHUNK_METHODS
from .util import flush, log

FINGERPRINT = "encode.json"
ENCODED = "encoded.mkv"     # what Av1an joins the chunks into
# The Av1an flags that shape the picture. Workers, paths and the like do not.
FLAGS = {"-v": "encoder", "--pix-format": "pixel format", "-m": "chunk method",
         "-f": "filters"}
# Chunk methods whose chunks read the source itself, not split files Av1an made.
READS_SOURCE = {*VAPOURSYNTH_CHUNK_METHODS, "select"}

Ask = Callable[[str, list[str], str], str]


def flags(argv: list[str]) -> dict[str, str]:
    """The FLAGS' values in an Av1an command line; "" for one it does not have."""
    return {flag: argv[argv.index(flag) + 1] if flag in argv else "" for flag in FLAGS}


def with_flags(argv: list[str], values: dict[str, str]) -> list[str]:
    """`argv` with the FLAGS set to `values`, a flag with no value left out."""
    argv = list(argv)
    for flag in FLAGS:
        value = values.get(flag, "")
        if flag in argv:
            at = argv.index(flag)
            if value:
                argv[at + 1] = value
            else:
                del argv[at:at + 2]
        elif value:
            argv += [flag, value]
    return argv


def changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """What differs between two sets of FLAGS, one line each, encoder flags singly."""
    lines: list[str] = []
    for flag, label in FLAGS.items():
        old, new = before.get(flag, ""), after.get(flag, "")
        if old == new:
            continue
        if flag == "-v":
            was, now = _options(old), _options(new)
            for name in dict.fromkeys([*was, *now]):
                if was.get(name) != now.get(name):
                    lines.append(f"{name}: {was.get(name, '(not set)')} -> "
                                 f"{now.get(name, '(not set)')}")
        else:
            lines.append(f"{label}: {old or '(none)'} -> {new or '(none)'}")
    return lines


def _options(params: str) -> dict[str, str]:
    """SvtAv1EncApp's flags as {--name: value}. A value may be negative: -1."""
    tokens = params.split()
    options: dict[str, str] = {}
    for at, token in enumerate(tokens):
        if token.startswith("--"):
            following = tokens[at + 1] if at + 1 < len(tokens) else ""
            options[token] = "" if following.startswith("--") else following
    return options


def check(
    argv: list[str], info: MediaInfo, read: MediaInfo, cfg: Config, work: Path,
    *, ask: Ask | None = None, backend: str = "svt-av1", av1an: bool = True,
    settings: dict[str, str] | None = None,
) -> tuple[list[str], str | None]:
    """Make what an earlier run left fit this encode, and say how to run it.

    Returns the command line to run -- `argv`, or `argv` with the flags the film
    started with -- and None; or a reason to leave the file for now. `ask` puts
    the choice to the operator; it defaults to a prompt when there is a terminal.
    Whether there is anything left to run, `finished` says afterwards.
    """
    temp = work / "av1an"
    saved = work / FINGERPRINT
    current_flags = flags(argv) if av1an else dict(settings or {})
    now = {"source": [info.size_bytes, info.duration], "read": str(read.path),
           "backend": backend, "flags": current_flags}
    earlier = fingerprint(work)
    whole = finished(work)
    has_chunks = av1an and (temp / "chunks.json").is_file()

    if not whole and not has_chunks:
        # Nothing cut yet, so nothing to keep. A scene list is kept apart.
        _save(saved, now)
        return argv, None
    if earlier is None:
        # Chunks from before fingerprints were kept: nothing to compare them with.
        log.info("  resuming chunks from an earlier version; taking them as made with "
                 "these settings")
        _save(saved, now)
        return argv, None

    if earlier.get("source") != now["source"]:
        log.warning("  the source has changed since its encode started; starting it again")
        return _restart(argv, temp, saved, now, keep_index=False)
    earlier_backend = str(earlier.get("backend") or "svt-av1")
    before = dict(earlier.get("flags") or {})
    was_read = str(earlier.get("read") or "")
    if (av1an and not whole and was_read and was_read != now["read"] and not Path(was_read).exists()
            and before.get("-m", now["flags"].get("-m", "")) in READS_SOURCE):
        log.warning("  the encode was reading %s, which is gone; starting it again", was_read)
        return _restart(argv, temp, saved, now, keep_index=False)

    # Av1an goes on reading the file it started with: its own script names it.
    if av1an:
        now["read"] = was_read or now["read"]
    differences: list[str] = []
    if earlier_backend != backend:
        differences.append(f"backend: {earlier_backend} -> {backend}")
    elif av1an:
        differences = changes(before, now["flags"])
    else:
        for key in dict.fromkeys([*before, *now["flags"]]):
            if before.get(key) != now["flags"].get(key):
                differences.append(
                    f"{key}: {before.get(key) or '(none)'} -> {now['flags'].get(key) or '(none)'}"
                )
    if not differences:
        _save(saved, {**now, "finished": earlier["finished"]} if whole else now)
        return argv, None
    continuing_token: object = (
        now["flags"] if (av1an and earlier_backend == backend)
        else {"backend": backend, "flags": now["flags"]}
    )
    if earlier.get("continuing") == continuing_token:
        log.info("  finishing with the settings it started with, as chosen before")
        return (with_flags(argv, before) if (av1an and earlier_backend == backend) else argv), None

    done, total = progress(temp) if av1an else (0, 0)
    if not whole and not done:
        log.info("  settings changed before any chunk finished; starting with the new ones")
        return _restart(argv, temp, saved, now, keep_index=av1an)

    state = "all of it encoded" if whole else f"{done} of {total} chunks done"
    choice = cfg.library.on_changed_settings
    if choice == "ask":
        if ask is None and not sys.stdin.isatty():
            log.warning("  the settings changed since this file's encode started, %s (%s). "
                        "No terminal to ask on: leaving it for now. Set "
                        "library.on_changed_settings to restart, continue or skip to decide "
                        "without asking.", state, "; ".join(differences))
            return argv, "settings changed mid-encode; waiting for a decision"
        choice = (ask or prompt)(info.path.name, differences, state)

    if choice == "restart":
        log.info("  starting again with the new settings")
        return _restart(argv, temp, saved, now, keep_index=av1an)
    if choice == "continue":
        log.info("  finishing with the settings it started with; the new ones apply to "
                 "the next files")
        # Remembered, so that a stop and a rerun with the same settings do not ask again.
        _save(saved, {**earlier, "read": now["read"], "continuing": continuing_token})
        return (with_flags(argv, before) if (av1an and earlier_backend == backend) else argv), None
    log.info("  leaving it for now; what is encoded is kept")
    return argv, "settings changed mid-encode; left for now"


def fingerprint(work: Path) -> dict | None:
    """The fingerprint the last encode in `work` left, if any."""
    try:
        saved = json.loads((work / FINGERPRINT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) else None


def replaced(work: Path, source: Path) -> bool:
    """Whether what is in `work` was made from another file than `source` is now, as
    far as its size tells: for deciding about a film before it is probed. `check`
    compares the length too, and starts such a film again."""
    made_from = (fingerprint(work) or {}).get("source")
    try:
        return bool(made_from) and made_from[0] != source.stat().st_size
    except OSError:
        return False


def finish(work: Path) -> None:
    """Note that the encode in `work` is whole, for a rerun to take up. Again after
    anything that rewrites it: the note holds its size, so that a file cut short
    later (a power cut, a full disk) is not taken for the film."""
    noted = fingerprint(work)
    if noted is None:
        return
    flush(work / ENCODED)       # on the disk before the note that says so
    _save(work / FINGERPRINT, {**noted, "finished": (work / ENCODED).stat().st_size})


def expect(work: Path, coming: Path) -> None:
    """Note that `coming` is about to take the finished encode's place. Until `finish`
    is called again either of them counts as whole, so a stop between the two steps
    does not cost the encode."""
    noted = fingerprint(work)
    if noted is None or not finished(work):
        return
    flush(coming)
    _save(work / FINGERPRINT, {**noted, "finished": [(work / ENCODED).stat().st_size,
                                                     coming.stat().st_size]})


def unfinish(work: Path) -> None:
    """Take the note back: the encode is no use, and a rerun is to make it again."""
    if noted := fingerprint(work):
        noted.pop("finished", None)
        _save(work / FINGERPRINT, noted)


def finished(work: Path) -> bool:
    """Whether `work` holds a whole encode, with only the grain and mux to come."""
    noted = (fingerprint(work) or {}).get("finished")
    sizes = noted if isinstance(noted, list) else [noted]       # two: see `expect`
    try:
        size = (work / ENCODED).stat().st_size
        return size > 0 and size in sizes
    except OSError:
        return False


def _restart(argv: list[str], temp: Path, saved: Path, now: dict[str, object],
             *, keep_index: bool) -> tuple[list[str], str | None]:
    discard(temp, keep_index=keep_index)
    _save(saved, now)
    return argv, None


def discard(temp: Path, *, keep_index: bool) -> None:
    """Empty Av1an's temp directory, keeping the source's index if asked: indexing a
    film reads all of it again."""
    for entry in list(temp.iterdir()) if temp.is_dir() else []:
        if keep_index and entry.name == "split" and entry.is_dir():
            for inner in entry.iterdir():
                if not inner.name.startswith("cache."):
                    _remove(inner)
        else:
            _remove(entry)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _save(path: Path, fingerprint: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(fingerprint), encoding="utf-8")
    part.replace(path)


def progress(temp: Path) -> tuple[int, int]:
    """How many of the film's chunks are finished, and how many there are."""
    try:
        done = len(json.loads((temp / "done.json").read_text(encoding="utf-8"))["done"])
    except (OSError, ValueError, KeyError, TypeError):
        done = 0
    try:
        total = len(json.loads((temp / "chunks.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        total = 0
    return done, total


def prompt(name: str, differences: list[str], state: str) -> str:
    """Ask on the terminal: restart, continue or skip."""
    lines = [f"{name}: the settings changed since its encode started ({state}):",
             *(f"    {line}" for line in differences),
             "  [r]estart with the new settings, discarding what is encoded",
             "  [c]ontinue with the settings it started with; the new ones apply to the "
             "next files",
             "  [s]kip it for now, keeping what is encoded"]
    print("\n".join(lines), file=sys.stderr, flush=True)
    while True:
        try:
            answer = input("Restart, continue or skip? [r/c/s] ").strip().lower()
        except EOFError:
            return "skip"
        for choice in ("restart", "continue", "skip"):
            if answer and choice.startswith(answer):
                return choice
