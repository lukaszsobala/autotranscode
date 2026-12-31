"""A per-frame grain table, applied and calibrated scene by scene.

Calibration measures the grain the source has, the fine texture the encode kept
of it, and the grain the table adds, and scales the table to match (see
grain.strength_factor). One factor for the whole film left scenes apart: on
Film B, SvtFgEssential's table wanted x0.59 in one window and x1.5 in another. So
each scene gets its own factor, from windows inside it.

The measure (a 3x3 median, verify.GRAIN_FILTER, on 10-bit) costs about 0.4
core-seconds a 1080p frame, and decoding a whole film twice more than that, so
it reads windows, not the film: a few frames just after keyframes of the encode
(Av1an starts every chunk with one), where a seek costs nothing in the encode,
and the same frames of the source, found by their timestamps. The keyframe
itself is left out: an intra frame keeps more texture than the frames around it.

A scene with few windows measures noisily, so its factor is pulled towards the
film's, the more the fewer frames it had; a scene with none takes the film's.
"""

from __future__ import annotations

import bisect
import concurrent.futures
import functools
import itertools
import math
import os
import shlex
import statistics
import subprocess
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import essential, grain, verify
from .config import Config
from .encode import frame_times
from .probe import MediaInfo
from .tools import Toolchain
from .util import Children, CommandError, child_env, log, run

if TYPE_CHECKING:
    # Imported where lag-1 texture runs: numpy may be missing until a run installs
    # it (pydeps.py), and every command must start without it.
    import numpy as np

    from . import texture

# Frames of measurement that count as much as the film's factor: a scene with
# this many measured frames takes half its own factor and half the film's (in
# the log domain), one with four times as many four fifths its own.
PRIOR_FRAMES = 8
# A scene's own factor is trusted within these bounds before the pull towards
# the film's: one scene's few windows can measure next to no synthesised grain,
# and the ratio then runs away. The result is kept above LOWEST. Neither floor
# lifts a scene above a film factor that is lower still: weak grain stays weak.
RAW_BOUNDS = (0.1, 4.0)
LOWEST = 0.1
# The measure's frame budget is set for this many pixels (grain.calibration_frames).
BUDGET_PIXELS = 1920 * 1080
MIN_BUDGET = 300
# grav1synth reads Matroska timestamps as milliseconds; see grain.retime.
TICKS_PER_MS = 10_000


@dataclass(frozen=True, slots=True)
class Stream:
    """A stream's frames as grav1synth and the windows see them, in display order."""

    stamps: list[int]          # grav1synth's timestamps (ms x 10,000)
    times: list[float]         # seconds
    keyframes: list[int]       # frame numbers


def read_stream(chain: Toolchain, path: Path) -> Stream:
    """The video packets of `path`: their timestamps and which are keyframes."""
    base = run([chain.ffprobe, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=time_base", "-of", "csv=p=0", str(path)]).stdout.strip()
    if base != "1/1000":
        raise ValueError(f"{path.name}: grav1synth reads timestamps as milliseconds, and "
                         f"this stream counts in {base or 'unknown units'}")
    out = run([chain.ffprobe, "-v", "error", "-select_streams", "v:0",
               "-show_entries", "packet=pts,flags", "-of", "csv=p=0", str(path)]).stdout
    packets: list[tuple[int, bool]] = []
    for line in out.splitlines():
        fields = line.strip().split(",")
        if len(fields) >= 2 and fields[0].lstrip("-").isdigit():
            packets.append((int(fields[0]), "K" in fields[1]))
    packets.sort()
    return Stream([pts * TICKS_PER_MS for pts, _ in packets],
                  [pts / 1000 for pts, _ in packets],
                  [index for index, (_, key) in enumerate(packets) if key])


@dataclass(frozen=True, slots=True)
class Window:
    scene: int      # index into the scene starts
    keyframe: int   # the encode's keyframe it is decoded from
    start: int      # its first frame
    frames: int     # frames measured
    step: int = 1   # every step-th frame from `start` is measured


def scene_of(starts: Sequence[int], frame: int) -> int:
    return max(0, bisect.bisect_right(starts, frame) - 1)


def _spread(count: int) -> list[int]:
    """0..count-1 in an order that keeps any prefix spread out: the middle first,
    then the quarters, and so on."""
    order: list[int] = []
    step = 1.0
    while len(order) < count:
        step /= 2
        for k in range(1, int(1 / step), 2):
            index = min(count - 1, int(k * step * count))
            if index not in order:
                order.append(index)
        if step < 1 / (4 * count):
            order += [index for index in range(count) if index not in order]
    return order[:count]


def plan_windows(scene_starts: Sequence[int], keyframes: Sequence[int], frames: int,
                 budget: int, length: int) -> list[Window]:
    """Windows of up to `length` frames just after keyframes, about `budget`
    frames in all: first one in each scene, longest scenes first, then a second
    in each that has room, and so on, spread out within each scene.

    When the keyframes are too few to fill the budget (a short excerpt: one with 9
    keyframes was calibrated on 36 frames, and its grain came out 38% strong over
    the whole), each keyframe's window runs to the next keyframe instead, every
    `step`-th frame measured, the step set to fill the budget: each stretch is
    decoded once. Longer windows just after each keyframe would decode far less,
    but measure each scene worse: on Film A, windows of 5 frames took calibration
    from 14 to 5.6 minutes, and doubled the spread of scenes' grain against the
    source's on held-out windows (0.128 to 0.247)."""
    starts = sorted({s for s in scene_starts if 0 <= s < frames} | {0})
    keys = sorted(k for k in set(keyframes) if 0 <= k < frames)
    spans = []
    for number, key in enumerate(keys):
        scene = scene_of(starts, key)
        scene_end = starts[scene + 1] if scene + 1 < len(starts) else frames
        stop = min(scene_end, keys[number + 1] if number + 1 < len(keys) else frames)
        if stop - key - 1 >= 1:
            spans.append((scene, key, stop))
    room = sum(min(length, stop - key - 1) for _, key, stop in spans)
    whole = sum(stop - key - 1 for _, key, stop in spans)
    step = 0
    if room < budget and whole > room:
        step = max(1, -(-whole // budget))
    candidates: dict[int, list[Window]] = {}
    for scene, key, stop in spans:
        if step:
            window = Window(scene, key, key + 1, max(1, (stop - key - 1) // step), step)
        else:
            window = Window(scene, key, key + 1, min(length, stop - key - 1))
        candidates.setdefault(scene, []).append(window)
    ordered = {scene: [found[i] for i in _spread(len(found))]
               for scene, found in candidates.items()}
    by_length = sorted(ordered, key=lambda scene: -((starts[scene + 1] if scene + 1 < len(starts)
                                                     else frames) - starts[scene]))
    chosen: list[Window] = []
    total = 0
    depth = 0
    while total < budget and any(len(ordered[s]) > depth for s in by_length):
        for scene in by_length:
            if depth < len(ordered[scene]) and total < budget:
                window = ordered[scene][depth]
                chosen.append(window)
                total += window.frames
        depth += 1
    return sorted(chosen, key=lambda window: window.start)


def describe_windows(windows: Sequence[Window], scenes: int) -> str:
    """What is about to be measured, for the log. A window is a "stretch" there."""
    where = f"in {len({w.scene for w in windows})} of {scenes} scenes"
    stepped = [w.step for w in windows if w.step > 1]
    if stepped:
        return (f"measuring {len(windows)} stretches {where}, 1 frame in {max(stepped)} up "
                f"to the next keyframe ({sum(w.frames for w in windows)} frames)")
    return f"measuring {len(windows)} short stretches {where}"


def budget(info: MediaInfo, cfg: Config) -> int:
    pixels = max(1, info.width * info.height)
    return max(MIN_BUDGET, round(cfg.grain.calibration_frames * BUDGET_PIXELS / pixels))


# --- measuring ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Energies:
    """Mean grain energy per plane (Y, U, V) over `frames` frames of each stream."""

    frames: int
    wanted: tuple[float, float, float]
    underneath: tuple[float, float, float]
    with_grain: tuple[float, float, float]


def _every(window: Window) -> list[str]:
    """The filter keeping every step-th frame of a stepped window, if it is one."""
    return [f"select=not(mod(n\\,{window.step}))"] if window.step > 1 else []


def window_command(chain: Toolchain, window: Window, source: Path, source_times: Sequence[float],
                   source_origin: float, base: Path, grainy: Path, stream: Stream,
                   stream_origin: float, prefilter: str, stats: Sequence[Path],
                   software: bool = False, cpu: Layout | None = None) -> list[str]:
    """One ffmpeg measuring a window in the source, the encode without grain and
    the encode with it, each into its own psnr stats file (verify's grain measure).
    `software` decodes all three in software, whatever hardware matched."""
    first = window.start
    inputs: list[str] = []
    graph: list[str] = []

    def decoder(path: Path, grain: bool) -> list[str]:
        # Through decode_args even in software, which keeps with_fallback's -xerror
        # in its retry: without it a retry after a hang would go past errors the
        # first attempt stopped at, and blame the hardware for them.
        return verify.decode_args(chain, path, grain=grain, software=software)

    # One thread each for dav1d and the graph: several windows run at once, one
    # per core, and ffmpeg's default of a thread per core in each made ~25 wait.
    cpu = cpu or Layout((chain.ffmpeg,), 1, 1)
    single = ["-threads", str(cpu.threads)]
    plan = [(source, source_times, source_origin, decoder(source, True), prefilter,
             SOURCE_SEEK),
            (base, stream.times, stream_origin,
             [*decoder(base, False), *single, *verify.GRAIN_OFF], "", 0.0),
            (grainy, stream.times, stream_origin,
             [*decoder(grainy, True), *single], "", 0.0)]
    for number, (path, times, origin, decode, pre, margin) in enumerate(plan):
        seek_to = times[window.keyframe] if margin == 0.0 else times[first] - margin
        seek = max(0.0, seek_to - origin + (0.0005 if margin == 0.0 else 0.0))
        middle = (times[first - 1] + times[first]) / 2 if first > 0 else -1.0
        inputs += [*decode, "-noaccurate_seek", "-ss", f"{seek:.4f}", "-copyts",
                   "-i", str(path)]
        chain_filters = ([pre] if pre else []) + [
            f"select=gte(t\\,{middle:.6f})",
            f"trim=end_frame={window.frames * window.step}", *_every(window),
            "format=yuv420p10le", f"split=2[r{number}][p{number}]"]
        graph.append(f"[{number}:v]{','.join(chain_filters)};"
                     f"[p{number}]{verify.GRAIN_FILTER}[d{number}];"
                     f"[d{number}][r{number}]psnr=stats_file={stats[number].as_posix()}[o{number}]")
    outputs: list[str] = []
    for number in range(len(plan)):
        outputs += ["-map", f"[o{number}]", "-f", "null", "-"]
    return [*cpu.prefix, "-hide_banner", "-nostats", "-v", "error", "-y", *inputs,
            "-filter_complex_threads", str(cpu.threads), "-filter_complex", ";".join(graph),
            *outputs]


# Seconds a calibration window of up to 16 decoded frames may take; a few is usual.
# A longer (stepped) window gets as much again for every 16 frames it decodes.
WINDOW_TIMEOUT = 180


@dataclass(frozen=True, slots=True)
class Layout:
    """How calibration's windows share the CPU."""
    prefix: tuple[str, ...]     # what ffmpeg is run as
    threads: int                # decoding threads per input
    processes: int              # windows at once


def layout(chain: Toolchain, windows: Sequence[Window]) -> Layout:
    """A window per core, each single-threaded, for short windows: 0.89 s a window
    on an RK3588 against 1.09 for four at ffmpeg's default threads. Stepped windows
    are few and long, and the ones that land on little cores (an A55 takes about
    twice an A76's time) hold up the rest: they run two at a time on the big cores,
    two decoding threads each."""
    long = any(window.step > 1 or window.frames > 16 for window in windows)
    if long and chain.big_cores:
        big = len(chain.big_cores.split(","))
        return Layout(("taskset", "-c", chain.big_cores, chain.ffmpeg), 2, max(1, big // 2))
    return Layout((chain.ffmpeg,), 1, os.cpu_count() or 2)


def window_timeout(window: Window) -> float:
    return WINDOW_TIMEOUT * max(1.0, window.frames * window.step / 16)


def log_progress(label: str, finished: int, total: int) -> None:
    """Logged as `finished` of `total` windows passes each tenth: 10% to 100%
    whatever the count, failed windows counted, and one line per tenth."""
    if total <= 0:
        return
    tenth = 10 * finished // total
    if tenth > 10 * (finished - 1) // total:
        log.info("  %s: %d%%", label, 10 * tenth)

# The source is sought from this far before the window: its keyframes are not
# the encode's, so the seek lands wherever the source's last one before was.
SOURCE_SEEK = 3.0


def _means(text: str) -> tuple[list[float], list[float], list[float]]:
    y, u, v = (verify.parse_mse_log(text, plane) for plane in grain.PLANES)
    return y, u, v


def measure(chain: Toolchain, windows: Sequence[Window], source: Path, base: Path,
            grainy: Path, stream: Stream, prefilter: str, work: Path,
            processes: int = 2) -> dict[int, Energies]:
    """Energies per scene, from every window in it."""
    source_times = frame_times(chain, source)
    if len(source_times) != len(stream.times):
        raise essential.Mismatch(f"the source has {len(source_times)} frames, the encode "
                                 f"{len(stream.times)}")
    source_origin = essential.start_time(chain, source)
    stream_origin = essential.start_time(chain, base)
    folder = work / "calibration"
    folder.mkdir(parents=True, exist_ok=True)
    plan = layout(chain, windows)
    processes = min(processes, plan.processes)

    # One graph decoding the source on h264_rkmpp and the encode twice once hung
    # for hours on jellyfin-ffmpeg 8.1.3-2 (TECHNICAL.md, "Why verify decodes each
    # file three times"). A window takes seconds; one that takes minutes is
    # stopped, and everything decoded in software from then on. A window that
    # fails or hangs on hardware is measured again in software.
    software = threading.Event()

    def one(number: int, window: Window) -> tuple[int, list[list[float]]]:
        if software.is_set():
            return attempt(number, window)
        return verify.with_fallback(chain, [(source, True), (base, False), (grainy, True)],
                                    lambda: attempt(number, window), children.stopping)

    def attempt(number: int, window: Window) -> tuple[int, list[list[float]]]:
        stats = [folder / f"{number:05d}-{name}.log" for name in ("src", "base", "grain")]
        argv = window_command(chain, window, source, source_times, source_origin, base,
                              grainy, stream, stream_origin, prefilter, stats,
                              software.is_set(), plan)
        if children.stopping.is_set():
            raise CommandError(argv, -1, "stopped")
        log.debug("exec: %s", shlex.join(argv))
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE,
                              text=True, errors="replace",
                              env=child_env(chain.bin_dirs)) as child:
            children.add(child)
            try:
                _, err = child.communicate(timeout=window_timeout(window))
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                if not software.is_set():
                    software.set()
                    log.warning("  a grain measurement got stuck; using the software "
                                "decoder from now on")
                raise CommandError(argv, -1, f"timed out after {window_timeout(window):.0f}s"
                                   ) from None
            finally:
                children.discard(child)
        if child.returncode:
            raise CommandError(argv, child.returncode, err)
        planes: list[list[float]] = []
        for path in stats:
            text = path.read_text(encoding="utf-8", errors="replace")
            planes += list(_means(text))
            path.unlink(missing_ok=True)
        return window.scene, planes

    sums: dict[int, list[float]] = {}
    counts: dict[int, int] = {}
    children = Children()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, processes)) as pool:
        futures = [pool.submit(one, number, window) for number, window in enumerate(windows)]
        try:
            for finished, future in enumerate(concurrent.futures.as_completed(futures), 1):
                log_progress("grain calibration", finished, len(windows))
                try:
                    scene, planes = future.result()
                except CommandError as exc:
                    log.debug("a calibration window failed: %s", exc.stderr.strip()[-200:])
                    continue
                frames = min(len(values) for values in planes)
                if frames == 0:
                    continue
                totals = sums.setdefault(scene, [0.0] * 9)
                for index, values in enumerate(planes):
                    totals[index] += sum(values[:frames])
                counts[scene] = counts.get(scene, 0) + frames
        except BaseException:
            children.stop(pool)
            raise
    return {scene: Energies(counts[scene],
                            (t[0] / counts[scene], t[1] / counts[scene], t[2] / counts[scene]),
                            (t[3] / counts[scene], t[4] / counts[scene], t[5] / counts[scene]),
                            (t[6] / counts[scene], t[7] / counts[scene], t[8] / counts[scene]))
            for scene, t in sums.items()}


# --- measuring in flat areas (grain.texture "lag1") -------------------------------


def pair_command(chain: Toolchain, window: Window, first: tuple[Path, bool, str, Sequence[float],
                 float, float], second: tuple[Path, bool, str, Sequence[float], float, float],
                 software: bool = False, plan: Layout | None = None) -> list[str]:
    """One ffmpeg decoding a window of two streams side by side, as raw 10-bit
    4:2:0 on stdout. Each stream is (path, grain, prefilter, frame times, origin,
    seek margin): a margin of 0 seeks to the window's keyframe (the encode), more
    seeks that far before the window (the source, whose keyframes differ)."""
    plan = plan or Layout((chain.ffmpeg,), 1, 1)
    inputs: list[str] = []
    graph: list[str] = []
    start = window.start
    for number, (path, with_grain, pre, times, origin, margin) in enumerate((first, second)):
        decode = verify.decode_args(chain, path, grain=with_grain, software=software)
        if not with_grain:
            decode = [*decode, *verify.GRAIN_OFF]
        seek_to = times[window.keyframe] if margin == 0.0 else times[start] - margin
        seek = max(0.0, seek_to - origin + (0.0005 if margin == 0.0 else 0.0))
        middle = (times[start - 1] + times[start]) / 2 if start > 0 else -1.0
        inputs += [*decode, "-threads", str(plan.threads), "-noaccurate_seek",
                   "-ss", f"{seek:.4f}",
                   "-copyts", "-i", str(path)]
        filters = ([pre] if pre else []) + [
            f"select=gte(t\\,{middle:.6f})",
            f"trim=end_frame={window.frames * window.step}", *_every(window),
            # Both streams numbered alike, so hstack pairs frame n with frame n;
            # an odd width or height cropped by one, so 4:2:0 planes split evenly.
            "settb=1/25", "setpts=N", "crop=trunc(iw/2)*2:trunc(ih/2)*2",
            "format=yuv420p10le"]
        graph.append(f"[{number}:v]{','.join(filters)}[v{number}]")
    graph.append("[v0][v1]hstack=inputs=2[out]")
    return [*plan.prefix, "-hide_banner", "-nostats", "-v", "error", "-y", *inputs,
            "-filter_complex_threads", str(plan.threads), "-filter_complex", ";".join(graph),
            # passthrough: a raw output otherwise takes the input's frame rate and
            # repeats frames to fill it (a 59.94 fps source gave 96 frames for 40).
            "-map", "[out]", "-fps_mode", "passthrough", "-f", "rawvideo",
            "-pix_fmt", "yuv420p10le", "-"]


# Maximum windows decoded in a single multi-input ffmpeg batch (two inputs per
# window -> 16 inputs per process). Batching amortizes process startup and
# hardware decode device initialization across windows.
MAX_BATCH = 8


def _stream_decode_args(chain: Toolchain, path: Path, with_grain: bool,
                        software: bool, method: str | None) -> list[str]:
    """Decode input options for one stream, honoring an explicit pool ``method``."""
    if software or method is None:
        decode = verify.decode_args(chain, path, grain=with_grain, software=software)
    else:
        codec = verify._video(chain.ffprobe, path).codec
        decode = verify.decode_flags(chain, method, codec)
    if not with_grain:
        decode = [*decode, *verify.GRAIN_OFF]
    return decode


def batch_pair_command(
    chain: Toolchain,
    windows: Sequence[Window],
    first: tuple[Path, bool, str, Sequence[float], float, float],
    second: tuple[Path, bool, str, Sequence[float], float, float],
    *,
    software: bool = False,
    plan: Layout | None = None,
    methods: tuple[str | None, str | None] = (None, None),
) -> list[str]:
    """One ffmpeg decoding a batch of ``windows`` side by side, concatenated on
    stdout as raw 10-bit 4:2:0. Hardware ``-init_hw_device`` options are lifted
    once before the inputs so the batch shares a single device context."""
    plan = plan or Layout((chain.ffmpeg,), 1, 1)
    global_hw: list[str] = []
    seen_hw: set[str] = set()
    per_input_hw: list[list[str]] = []
    for (path, with_grain, _, _, _, _), method in zip((first, second), methods, strict=True):
        raw = _stream_decode_args(chain, path, with_grain, software, method)
        gflags, iflags = verify.split_hw_flags(raw)
        for i in range(0, len(gflags), 2):
            spec = gflags[i + 1]
            if spec not in seen_hw:
                seen_hw.add(spec)
                global_hw.extend((gflags[i], spec))
        per_input_hw.append(iflags)

    inputs: list[str] = []
    graph: list[str] = []
    for w_idx, window in enumerate(windows):
        start = window.start
        for s_idx, (path, _, pre, times, origin, margin) in enumerate((first, second)):
            in_idx = 2 * w_idx + s_idx
            seek_to = times[window.keyframe] if margin == 0.0 else times[start] - margin
            seek = max(0.0, seek_to - origin + (0.0005 if margin == 0.0 else 0.0))
            middle = (times[start - 1] + times[start]) / 2 if start > 0 else -1.0
            inputs += [*per_input_hw[s_idx], "-threads", str(plan.threads),
                       "-noaccurate_seek", "-ss", f"{seek:.4f}",
                       "-copyts", "-i", str(path)]
            filters = ([pre] if pre else []) + [
                f"select=gte(t\\,{middle:.6f})",
                f"trim=end_frame={window.frames * window.step}", *_every(window),
                "settb=1/25", "setpts=N", "crop=trunc(iw/2)*2:trunc(ih/2)*2",
                "format=yuv420p10le"]
            graph.append(f"[{in_idx}:v]{','.join(filters)}[v{in_idx}]")
        graph.append(f"[v{2 * w_idx}][v{2 * w_idx + 1}]hstack=inputs=2[p{w_idx}]")
    if len(windows) == 1:
        out_label = "[p0]"
    else:
        joined = "".join(f"[p{i}]" for i in range(len(windows)))
        graph.append(f"{joined}concat=n={len(windows)}:v=1:a=0[out]")
        out_label = "[out]"
    return [*plan.prefix, "-hide_banner", "-nostats", "-v", "error", "-y",
            *global_hw, *inputs,
            "-filter_complex_threads", str(plan.threads), "-filter_complex", ";".join(graph),
            "-map", out_label, "-fps_mode", "passthrough", "-f", "rawvideo",
            "-pix_fmt", "yuv420p10le", "-"]


def _group_windows(windows: Sequence[Window], processes: int) -> list[list[Window]]:
    """Split ``windows`` into worker batches. Stepped windows run solo; short
    windows (step == 1) are batched up to ``MAX_BATCH`` while keeping enough
    batches to feed all ``processes`` workers."""
    batches: list[list[Window]] = []
    short = [w for w in windows if w.step == 1]
    stepped = [w for w in windows if w.step != 1]
    if short:
        workers = max(1, processes)
        size = min(MAX_BATCH, max(1, len(short) // workers)) if len(short) >= 2 * workers else 1
        for i in range(0, len(short), size):
            batches.append(short[i:i + size])
    for w in stepped:
        batches.append([w])
    return batches


def _planes(frame: np.ndarray, width: int,
            height: int) -> tuple[list[np.ndarray], list[np.ndarray]]:
    """The two pictures of a side-by-side yuv420p10le frame, plane by plane."""
    cw, ch = (2 * width + 1) // 2, (height + 1) // 2
    y = frame[:2 * width * height].reshape(height, 2 * width)
    u = frame[2 * width * height:2 * width * height + cw * ch].reshape(ch, cw)
    v = frame[2 * width * height + cw * ch:2 * width * height + 2 * cw * ch].reshape(ch, cw)
    half = cw // 2
    return ([y[:, :width], u[:, :half], v[:, :half]],
            [y[:, width:], u[:, half:], v[:, half:]])


def measure_flat(chain: Toolchain, windows: Sequence[Window], stream: Stream, base: Path,
                 size: tuple[int, int], *, source: Path | None = None, prefilter: str = "",
                 grainy: Path | None = None, processes: int = 2,
                 label: str = "grain calibration",
                 ) -> tuple[dict[int, texture.Sums], list[Window]]:
    """Flat-area sums per scene (texture.frame_sums) from every window: the source
    against the encode without grain, or the encode with grain against it; and
    the windows measured. Against the source, a window whose frames do not line up
    with the encode's (texture.aligned) is left out: its difference would be
    motion, not grain. `label` starts the progress lines."""
    import numpy as np

    from . import texture

    width, height = size[0] // 2 * 2, size[1] // 2 * 2
    source_times: list[float] = []
    source_origin = 0.0
    if source is not None:
        source_times = frame_times(chain, source)
        if len(source_times) != len(stream.times):
            raise essential.Mismatch(f"the source has {len(source_times)} frames, the encode "
                                     f"{len(stream.times)}")
        source_origin = essential.start_time(chain, source)
    stream_origin = essential.start_time(chain, base)
    plain = (base, False, "", stream.times, stream_origin, 0.0)
    if source is not None:
        pair = ((source, True, prefilter, source_times, source_origin, SOURCE_SEEK), plain)
        hardware = [(source, True), (base, False)]
    elif grainy is not None:
        pair = (plain, (grainy, True, "", stream.times, stream_origin, 0.0))
        hardware = [(base, False), (grainy, True)]
    else:
        raise ValueError("measure_flat needs the source or the encode with grain")
    frame_bytes = 2 * (2 * width * height + 2 * ((2 * width + 1) // 2) * ((height + 1) // 2))
    plan = layout(chain, windows)
    processes = min(processes, plan.processes)
    software = threading.Event()
    children = Children()
    pools = (verify.decode_pool(chain, hardware[0][0], grain=hardware[0][1]),
             verify.decode_pool(chain, hardware[1][0], grain=hardware[1][1]))

    def _accumulate(raw: bytes, sums: texture.Sums,
                    lows: tuple[list[np.ndarray], list[np.ndarray]]) -> None:
        first, second = _planes(np.frombuffer(raw, dtype="<u2"), width, height)
        plain_planes = second if source is not None else first
        if source is not None:
            lows[0].append(texture.low_pass(first[0]))
            lows[1].append(texture.low_pass(second[0]))
        blocks = texture.flat_blocks(plain_planes[0], first[0] if source is not None else None)
        sums.add(texture.frame_sums(first if source is not None else None,
                                    plain_planes,
                                    second if grainy is not None else None,
                                    blocks))
        sums.frames += 1

    def one(window: Window) -> tuple[Window, texture.Sums | None]:
        if software.is_set():
            return attempt(window)
        return verify.with_fallback(chain, hardware, lambda: attempt(window), children.stopping)

    def attempt(window: Window) -> tuple[Window, texture.Sums | None]:
        argv = pair_command(chain, window, *pair, software=software.is_set(), plan=plan)
        if children.stopping.is_set():
            raise CommandError(argv, -1, "stopped")
        log.debug("exec: %s", shlex.join(argv))
        sums = texture.Sums.empty()
        lows: tuple[list[np.ndarray], list[np.ndarray]] = ([], [])
        # stderr to a file, not a pipe: read only after stdout ends, a pipe that
        # filled with warnings would stop ffmpeg, and with it stdout, until the timeout.
        # Set only by the timer: a stop (Ctrl-C, children.stop) kills the child as
        # well, and is no sign of a hang. The timer can also fire after a child that
        # failed on its own has exited, before it is cancelled: its kill then does
        # nothing, and the exit status stays positive.
        timed_out = threading.Event()
        with tempfile.TemporaryFile() as errors, \
                subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=errors, env=child_env(chain.bin_dirs)) as child:
            children.add(child)

            def expire() -> None:
                timed_out.set()
                child.kill()

            timer = threading.Timer(window_timeout(window), expire)
            timer.start()
            try:
                assert child.stdout is not None
                while True:
                    raw = child.stdout.read(frame_bytes)
                    if len(raw) < frame_bytes:
                        break
                    _accumulate(raw, sums, lows)
                child.wait()
                errors.seek(0)
                err = errors.read()[-4000:].decode(errors="replace")
            finally:
                timer.cancel()
                children.discard(child)
        if child.returncode:
            if child.returncode < 0 and timed_out.is_set() \
                    and not children.stopping.is_set() and not software.is_set():
                software.set()
                log.warning("  a grain measurement got stuck; using the software decoder "
                            "from now on")
            raise CommandError(argv, child.returncode, err)
        if source is not None and not texture.aligned(*lows):
            log.debug("calibration window at frame %d left out: its frames do not line "
                      "up with the encode's", window.start)
            return window, None
        return window, sums

    def run_batch(batch: list[Window]) -> list[tuple[Window, texture.Sums | None]]:
        if len(batch) == 1:
            return [one(batch[0])]
        with pools[0].slot() as m0, pools[1].slot() as m1:
            methods = (m0 or None, m1 or None) if not software.is_set() else (None, None)
            argv = batch_pair_command(chain, batch, *pair, software=software.is_set(),
                                      plan=plan, methods=methods)
            if children.stopping.is_set():
                raise CommandError(argv, -1, "stopped")
            log.debug("exec batch(%d): %s", len(batch), shlex.join(argv))
            expected = sum(w.frames for w in batch)
            results: list[tuple[Window, texture.Sums | None]] = []
            read_frames = 0
            timed_out = threading.Event()
            with tempfile.TemporaryFile() as errors, \
                    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=errors, env=child_env(chain.bin_dirs)) as child:
                children.add(child)

                def expire() -> None:
                    timed_out.set()
                    child.kill()

                timer = threading.Timer(sum(window_timeout(w) for w in batch), expire)
                timer.start()
                try:
                    assert child.stdout is not None
                    for window in batch:
                        sums = texture.Sums.empty()
                        lows: tuple[list[np.ndarray], list[np.ndarray]] = ([], [])
                        for _ in range(window.frames):
                            raw = child.stdout.read(frame_bytes)
                            if len(raw) < frame_bytes:
                                break
                            _accumulate(raw, sums, lows)
                            read_frames += 1
                        if sums.frames < window.frames:
                            break
                        if source is not None and not texture.aligned(*lows):
                            log.debug("calibration window at frame %d left out: its frames do "
                                      "not line up with the encode's", window.start)
                            results.append((window, None))
                        else:
                            results.append((window, sums))
                    child.wait()
                finally:
                    timer.cancel()
                    children.discard(child)
            if child.returncode == 0 and read_frames == expected and len(results) == len(batch):
                return results
            if child.returncode < 0 and timed_out.is_set() \
                    and not children.stopping.is_set() and not software.is_set():
                software.set()
                log.warning("  a batched grain measurement got stuck; using the software "
                            "decoder from now on")
            elif m0:
                pools[0].disable(m0)
            if m1 and child.returncode != 0:
                pools[1].disable(m1)
        # Fall back to single-window reads (with verify.with_fallback) so a
        # short read or decoder quirk in one window never drops its neighbours.
        fallback: list[tuple[Window, texture.Sums | None]] = []
        for window in batch:
            try:
                fallback.append(one(window))
            except CommandError as exc:
                log.debug("a calibration window failed: %s", exc.stderr.strip()[-200:])
        return fallback

    out: dict[int, texture.Sums] = {}
    kept: list[Window] = []
    done = 0
    finished = 0
    batches = _group_windows(windows, processes)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, processes)) as pool:
        futures = {pool.submit(run_batch, batch): len(batch) for batch in batches}
        try:
            for future in concurrent.futures.as_completed(futures):
                finished += futures[future]
                log_progress(label, finished, len(windows))
                try:
                    batch_results = future.result()
                except CommandError as exc:
                    log.debug("a calibration window failed: %s", exc.stderr.strip()[-200:])
                    continue
                for window, sums in batch_results:
                    done += 1
                    if sums is not None:
                        out.setdefault(window.scene, texture.Sums.empty()).add(sums)
                        kept.append(window)
        except BaseException:
            children.stop(pool)
            raise
    if source is not None and len(kept) < done:
        log.info("  grain: %d of %d stretches left out (their frames didn't line up with "
                 "the encode's)", done - len(kept), done)
    return out, sorted(kept, key=lambda w: w.start)


# --- factors --------------------------------------------------------------------


def overall(energies: dict[int, Energies]) -> Energies | None:
    """The film's energies: every measured frame alike."""
    frames = sum(e.frames for e in energies.values())
    if not frames:
        return None

    def mean(pick: str) -> tuple[float, float, float]:
        y, u, v = (sum(getattr(e, pick)[plane] * e.frames for e in energies.values()) / frames
                   for plane in range(3))
        return y, u, v

    return Energies(frames, mean("wanted"), mean("underneath"), mean("with_grain"))


def factors(e: Energies) -> tuple[float | None, float | None, float | None]:
    return tuple(grain.strength_factor(e.wanted[p], e.underneath[p], e.with_grain[p])
                 for p in range(3))  # type: ignore[return-value]


def shrink(raw: float | None, film: float, frames: int, prior: int = PRIOR_FRAMES) -> float:
    """A scene's factor: its own measure `raw`, pulled towards the film's the
    fewer frames it rests on. None (nothing synthesised to measure) is the film's."""
    if raw is None or film <= 0:
        return film
    own = min(max(raw, min(RAW_BOUNDS[0], film)), RAW_BOUNDS[1])
    weight = frames / (frames + prior)
    blended = math.exp(weight * math.log(own) + (1 - weight) * math.log(film))
    return max(blended, min(LOWEST, film))


@dataclass(frozen=True, slots=True)
class Calibration:
    keep: bool
    film: tuple[float, float, float]
    scenes: dict[int, tuple[float, float, float]]   # scenes with windows; others take `film`
    # The film's factors as measured, before decide_strength's floor and defaults.
    measured: tuple[float | None, float | None, float | None] = (None, None, None)

    def for_scene(self, scene: int) -> tuple[float, float, float]:
        return self.scenes.get(scene, self.film)

    def _deciles(self) -> tuple[float, float] | None:
        """The 10th and 90th percentile of the scenes' luma factors, from 5 scenes."""
        luma = sorted(f[0] for f in self.scenes.values())
        if len(luma) < 5:
            return None
        deciles = statistics.quantiles(luma, n=10)
        return deciles[0], deciles[-1]

    def describe(self) -> str:
        """For the log: the film's strength, and most scenes' around it."""
        spread = self._deciles()
        most = (f", most scenes between x{spread[0]:.2f} and x{spread[1]:.2f}"
                if spread else "")
        return f"strength x{self.film[0]:.2f}{most}"

    def details(self) -> str:
        """For -v: every plane's factor, and how the scenes' spread was taken."""
        spread = self._deciles()
        scenes = (f"; luma by scene x{spread[0]:.2f} to x{spread[1]:.2f} (10th to 90th "
                  f"percentile) over {len(self.scenes)} scenes" if spread else "")
        return (f"luma x{self.film[0]:.2f}, Cb x{self.film[1]:.2f}, Cr x{self.film[2]:.2f} "
                f"for the whole video{scenes}")


def calibrate(energies: dict[int, Energies], mode: str,
              prior: int = PRIOR_FRAMES) -> Calibration | None:
    """Factors for the film and for each measured scene; None with nothing measured."""
    whole = overall(energies)
    if whole is None:
        return None
    measured = factors(whole)
    keep, ly, cb, cr = grain.decide_strength(measured, mode)
    film = (ly, cb, cr)
    scenes = {}
    for scene, e in energies.items():
        own = factors(e)
        scenes[scene] = tuple(shrink(own[p], film[p], e.frames, prior) for p in range(3))
    return Calibration(keep, film, scenes, measured)  # type: ignore[arg-type]


def scaled(entries: Sequence[grain.Entry], scene_starts: Sequence[int],
           calibration: Calibration) -> list[grain.Entry]:
    """Each frame's entry scaled by its scene's factors."""
    starts = sorted({s for s in scene_starts if s >= 0} | {0})
    cache: dict[tuple[tuple[str, ...], tuple[float, float, float]], tuple[str, ...]] = {}
    out: list[grain.Entry] = []
    for frame, entry in enumerate(entries):
        if not entry.apply:
            out.append(entry)
            continue
        f = tuple(round(x, 3) for x in calibration.for_scene(scene_of(starts, frame)))
        body = cache.get((entry.body, f))  # type: ignore[arg-type]
        if body is None:
            body = grain.scale_entry(entry, *f).body
            cache[(entry.body, f)] = body  # type: ignore[index]
        out.append(grain.replace_body(entry, body))
    return out


def frames_at_255(entries: Sequence[grain.Entry], scene_starts: Sequence[int],
                  calibration: Calibration) -> int:
    """How many frames `scaled` pushes past AV1's 255 scaling limit (grain.saturates)."""
    starts = sorted({s for s in scene_starts if s >= 0} | {0})
    cache: dict[tuple[tuple[str, ...], tuple[float, ...]], bool] = {}
    count = 0
    for frame, entry in enumerate(entries):
        if not entry.apply:
            continue
        f = tuple(round(x, 3) for x in calibration.for_scene(scene_of(starts, frame)))
        hit = cache.get((entry.body, f))
        if hit is None:
            hit = cache[(entry.body, f)] = grain.saturates(entry, *f)
        count += hit
    return count


# --- the whole step -------------------------------------------------------------


def report(luma: float, saturated: int, frames: int) -> None:
    """Warn of a film factor far from 1, and of grain cut short at 255."""
    if grain.far_off(luma):
        log.warning("  grain: the estimate needed luma x%.2f to match the source; "
                    "a factor this far from 1 says it was off by more than strength",
                    luma)
    if saturated:
        log.warning("  grain: %d of %d frames need more grain than AV1 can add; they get "
                    "the most it allows", saturated, frames)


@dataclass(frozen=True, slots=True)
class Result:
    keep: bool              # False: the source has no grain to put back
    video: Path | None      # the stream with grain, when kept
    table: Path | None      # the table it carries


def apply(read: MediaInfo, base: Path, table: Path, scene_starts: Sequence[int],
          chain: Toolchain, cfg: Config, work: Path, prefilter: str) -> Result:
    """Write the per-frame `table` into `base` (an encode, with grain or without),
    calibrated scene by scene against the source `read`.

    Raises essential.Mismatch when the stream's frames are not the table's.
    """
    if cfg.grain.texture == "lag1":
        return apply_lag1(read, base, table, scene_starts, chain, cfg, work, prefilter)
    return apply_estimate(read, base, table, scene_starts, chain, cfg, work, prefilter)


def apply_estimate(read: MediaInfo, base: Path, table: Path, scene_starts: Sequence[int],
                   chain: Toolchain, cfg: Config, work: Path, prefilter: str) -> Result:
    """`apply` with the estimate's own texture, calibrated on the 3x3 median."""
    entries = essential.load(table)
    stream = read_stream(chain, base)
    if len(entries) != len(stream.stamps):
        raise essential.Mismatch(f"the grain estimate has {len(entries)} frames, the encode "
                                 f"{len(stream.stamps)}")
    starts = sorted({s for s in scene_starts if 0 <= s < len(entries)} | {0})
    first = work / "grain_uncalibrated.tbl"
    first.write_text(grain.retime(entries, stream.stamps), encoding="utf-8")
    grainy = work / "grainy.mkv"
    grain.apply_table(base, first, chain, grainy)
    if not cfg.grain.calibrate:
        return Result(True, grainy, first)

    windows = plan_windows(starts, stream.keyframes, len(entries), budget(read, cfg),
                           cfg.grain.calibration_window)
    log.info("  grain: %s", describe_windows(windows, len(starts)))
    # A window per core, each single-threaded (window_command): 0.89 s a window on
    # an RK3588 against 1.09 for four at ffmpeg's default threads. Twelve, or two
    # threads in the graph, gave no more (TECHNICAL.md, "Calibration's threads").
    energies = measure(chain, windows, read.path, base, grainy, stream, prefilter, work,
                       processes=os.cpu_count() or 2)
    calibration = calibrate(energies, cfg.grain.mode, prior=2 * cfg.grain.calibration_window)
    if calibration is None:
        log.warning("  the grain's strength couldn't be measured reliably; it stays as "
                    "estimated")
        return Result(True, grainy, first)
    saturated = frames_at_255(entries, starts, calibration) if calibration.keep else 0
    grain.keep_calibration(work, calibration.measured, calibration.keep, calibration.film,
                           {starts[s]: f for s, f in calibration.scenes.items()
                            if 0 <= s < len(starts)}, saturated)
    if not calibration.keep:
        return Result(False, None, None)
    report(calibration.film[0], saturated, len(entries))
    final = work / "grain.tbl"
    final.write_text(grain.retime(scaled(entries, starts, calibration), stream.stamps),
                     encoding="utf-8")
    grain.apply_table(base, final, chain, grainy)
    first.unlink(missing_ok=True)
    log.info("  grain matched to the source: %s", calibration.describe())
    log.debug("  grain calibrated scene by scene: %s", calibration.details())
    return Result(True, grainy, final)


def _check(entries: Sequence[grain.Entry]) -> None:
    """Every distinct entry within AV1's limits (grain.check_entry), or ValueError."""
    for body in {entry.body for entry in entries if entry.apply}:
        grain.check_entry(grain.Entry(True, 0, body))


def _toward(own: float | None, film: float | None, frames: int, prior: int) -> float | None:
    """A scene's measure pulled towards the film's the fewer frames it rests on."""
    if own is None:
        return film
    if film is None:
        return own
    weight = frames / (frames + prior)
    return weight * own + (1 - weight) * film


def steady_scenes(entries: Sequence[grain.Entry], starts: Sequence[int]) -> list[grain.Entry]:
    """Every scene's frames given the same scaling curves (texture.steady)."""
    from . import texture

    bounds = [*starts, len(entries)]
    out: list[grain.Entry] = []
    for first, end in itertools.pairwise(bounds):
        out += texture.steady(list(entries[first:end]))
    return out


def apply_lag1(read: MediaInfo, base: Path, table: Path, scene_starts: Sequence[int],
               chain: Toolchain, cfg: Config, work: Path, prefilter: str) -> Result:
    """`apply` with lag-1 texture (texture.py): the source's grain measured in
    flat areas of each scene for its texture, the table made lag 1 with chosen
    seeds, then its strength matched to the source's in the same areas."""
    from . import texture

    entries = essential.load(table)
    stream = read_stream(chain, base)
    if len(entries) != len(stream.stamps):
        raise essential.Mismatch(f"the grain estimate has {len(entries)} frames, the encode "
                                 f"{len(stream.stamps)}")
    starts = sorted({s for s in scene_starts if 0 <= s < len(entries)} | {0})
    entries = steady_scenes(entries, starts)
    windows = plan_windows(starts, stream.keyframes, len(entries), budget(read, cfg),
                           cfg.grain.calibration_window)
    log.info("  grain: %s", describe_windows(windows, len(starts)))
    size = (read.width, read.height)
    processes = os.cpu_count() or 2
    prior = 2 * cfg.grain.calibration_window
    lost, kept = measure_flat(chain, windows, stream, base, size, source=read.path,
                              prefilter=prefilter, processes=processes,
                              label="measuring source grain")
    film_lost = texture.Sums.empty()
    for sums in lost.values():
        film_lost.add(sums)
    film_corr = [film_lost.correlation(p) for p in range(3)]
    film_rms = [film_lost.rms(p) for p in range(3)]
    # Grain or none: none only when the encode lost nothing at all. Weak lost grain
    # is put back weak, since calibration matches its strength; a cutoff made grain
    # jump from none to full strength across it (a film that lost 1.48 got none, one
    # that lost 1.77 all of it, and a colour plane went on and off with the dark bias).
    if cfg.grain.mode == "auto" and film_rms[0] == 0.0:
        grain.keep_calibration(work, (None, None, None), False, (0.0, 0.0, 0.0),
                               texture={"lost_rms": film_rms})
        log.info("  grain texture: the encode lost no grain in flat areas: no grain")
        return Result(False, None, None)
    if film_corr[0] is None:
        log.warning("  grain texture: no flat areas to measure in; the estimate's own "
                    "texture instead")
        return apply_estimate(read, base, table, scene_starts, chain, cfg, work, prefilter)
    film_texture: dict[str, object] = {
        "luma": film_corr[0], "cb": film_corr[1], "cr": film_corr[2],
        "drawn": [min(max(c or 0.0, 0.0), texture.SOFTEST) for c in film_corr],
        "lost_rms": film_rms}
    # A chroma plane that lost next to nothing (a black-and-white film's), or that
    # could not be measured, gets none.
    chroma = tuple((film_rms[p] or 0.0) >= texture.LEAST_CHROMA for p in (1, 2))

    @functools.cache
    def corr_of(scene: int) -> tuple[float, float, float]:
        own = lost.get(scene)
        values = [_toward(own.correlation(p) if own else None, film_corr[p],
                          own.frames if own else 0, prior) for p in range(3)]
        return tuple(0.0 if v is None else v for v in values)  # type: ignore[return-value]

    @functools.cache
    def strength_of(scene: int) -> tuple[float, float, float]:
        # The estimate's scaling, kept as strong as its own filter drew it.
        end = starts[scene + 1] if scene + 1 < len(starts) else len(entries)
        middle = entries[(starts[scene] + end - 1) // 2]
        if not middle.apply:
            return (1.0, 1.0, 1.0)
        corr = corr_of(scene)
        return tuple(texture.gain_ratio(middle, name, corr[p])  # type: ignore[return-value]
                     for p, name in enumerate(("cY", "cCb", "cCr")))

    pools = texture.seed_pools()
    seeds: list[int] = []
    for scene, start in enumerate(starts):
        end = starts[scene + 1] if scene + 1 < len(starts) else len(entries)
        pool = pools[texture.level(corr_of(scene)[0])]
        seeds += texture.scene_seeds(pool, start, end - start, seeds[-1] if seeds else None)
    # A scene's frames share one body (steady_scenes), so it is shaped once.
    @functools.lru_cache(maxsize=64)
    def textured_body(body: tuple[str, ...], scene: int) -> tuple[str, ...]:
        return texture.textured(grain.Entry(True, 0, body), *corr_of(scene), 0,
                                strength=strength_of(scene),
                                chroma=chroma).body  # type: ignore[arg-type]

    shaped = []
    for frame, entry in enumerate(entries):
        if entry.apply:
            entry = grain.Entry(True, texture.table_seed(seeds[frame]),
                                textured_body(entry.body, scene_of(starts, frame)))
        shaped.append(entry)
    _check(shaped)
    first = work / "grain_uncalibrated.tbl"
    first.write_text(grain.retime(shaped, stream.stamps, exact_seeds=True), encoding="utf-8")
    grainy = work / "grainy.mkv"
    grain.apply_table(base, first, chain, grainy)
    if not cfg.grain.calibrate:
        return Result(True, grainy, first)

    added, _ = measure_flat(chain, kept, stream, base, size, grainy=grainy,
                            processes=processes, label="matching new grain to the source")
    if kept and not added:
        raise CommandError([str(grainy)], 1, "no calibration window of the encode with "
                           "grain could be decoded")
    for scene, sums in added.items():
        mine = lost.get(scene)
        if mine is not None:
            mine.added, mine.added_count = sums.added, sums.added_count
            mine.by_level[2:] = sums.by_level[2:]
    film_added = texture.Sums.empty()
    for sums in added.values():
        film_added.add(sums)
    film_lost.added, film_lost.added_count = film_added.added, film_added.added_count
    measured = tuple(film_lost.factor(p) for p in range(3))
    film = tuple(1.0 if f is None else f for f in measured)
    scenes = {}
    for scene, sums in lost.items():
        own = [sums.factor(p) for p in range(3)]
        scenes[scene] = tuple(shrink(own[p], film[p], sums.frames, prior) for p in range(3))
    calibration = Calibration(True, film, scenes, measured)  # type: ignore[arg-type]
    # The factors match the grain's level; what is left is the estimate's curve over
    # brightness, corrected for the film and then, around that, for each scene.
    levelled = {scene: sums.scaled_by(scenes[scene][0]) for scene, sums in lost.items()}
    whole = texture.Sums.empty()
    for sums in levelled.values():
        whole.add(sums)
    film_shape = whole.shape()
    shapes = {scene: sums.shape(film_shape) for scene, sums in levelled.items()}
    film_texture["luma_by_level"] = [float(v) for v in film_shape]

    @functools.lru_cache(maxsize=64)
    def strengthened(body: tuple[str, ...], scene: int) -> tuple[tuple[str, ...], bool]:
        out, over = texture.scaled(grain.Entry(True, 0, body), *calibration.for_scene(scene),
                                   shape=shapes.get(scene, film_shape))
        return out.body, over

    final_entries = []
    saturated = 0
    for frame, entry in enumerate(shaped):
        if entry.apply:
            body, over = strengthened(entry.body, scene_of(starts, frame))
            entry = grain.replace_body(entry, body)
            saturated += over
        final_entries.append(entry)
    _check(final_entries)
    grain.keep_calibration(work, measured, True, film,
                           {starts[s]: f for s, f in scenes.items() if 0 <= s < len(starts)},
                           saturated, texture=film_texture)
    report(film[0], saturated, len(entries))
    final = work / "grain.tbl"
    final.write_text(grain.retime(final_entries, stream.stamps, exact_seeds=True),
                     encoding="utf-8")
    grain.apply_table(base, final, chain, grainy)
    first.unlink(missing_ok=True)
    off = [name for name, on in zip(("Cb", "Cr"), chroma, strict=True) if not on]
    log.info("  grain: coarseness %.2f (0 is finest); %s%s", film_corr[0],
             calibration.describe(),
             "" if not off else "; no colour grain (the encode lost almost none)"
             if len(off) == 2 else f"; no {off[0]} colour grain (the encode lost almost none)")
    log.debug("  grain texture: neighbour correlation %s; strength calibrated scene by "
              "scene: %s", "/".join("-" if c is None else f"{c:.2f}" for c in film_corr),
              calibration.details())
    return Result(True, grainy, final)
