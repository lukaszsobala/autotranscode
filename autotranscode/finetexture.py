"""Tell real film grain from fine picture texture before denoising.

A pre-encode denoiser cannot tell fabric weave, wool, or skin pores from film
grain. On a genuinely grainy film that trade is worth making: grain dominates
the bitrate and the post-encode grain step puts it back. On a clean film with
fine texture, denoising smears the picture while saving almost nothing.

What separates the two is what the noise costs to encode: a one-second excerpt
at several places is encoded at high CRF with nothing removed. Real grain stays
expensive even there; fine texture compresses cheaply.
"""

from __future__ import annotations

import logging
import statistics
import subprocess
import tempfile
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from .decodepool import DecodeAccel, as_pool
from .probe import MediaInfo
from .util import child_env
from .tools import Toolchain

log = logging.getLogger("autotranscode")

# Evenly spaced shares of the film's duration: a grainy film has quiet scenes
# and a clean one busy ones, so a handful of samples is not enough for a stable
# median.
PLACES = tuple(0.08 + 0.06 * step for step in range(15))

# One second of 24 fps film.
FRAMES = 24
# Per-excerpt deadline so a stalled hardware decoder cannot hang the probe
# and block software fallback.
EXCERPT_TIMEOUT = 60.0

# High CRF and fast preset with explicit flags so different SVT-AV1 builds stay
# comparable.
PROBE_CRF = 38
PROBE_PRESET = 8
SVT_ARGS = (
    "--tune", "0",
    "--enable-variance-boost", "1",
    "--variance-boost-strength", "2",
    "--variance-octile", "6",
    "--qp-scale-compress-strength", "1",
    "--enable-dlf", "2",
    "--sharpness", "1",
    "--enable-qm", "1",
    "--qm-max", "15",
    "--keyint", "10s",
    "--irefresh-type", "2",
    "--film-grain", "0",
    "--progress", "0",
)

# Normalized reference resolution (2160p).
REFERENCE_PIXELS = 3840 * 2160

# Megabits per second at 2160p: at or below CLEAN_MBPS the film's noise behaves
# like fine texture; at or above GRAINY_MBPS it behaves like real grain.
CLEAN_MBPS = 7.0
GRAINY_MBPS = 13.0


class DenoiseDecision(NamedTuple):
    """How much of the chosen denoise to keep after measuring noise cost."""

    keep_ratio: float
    megabits: float | None


def keep_ratio(megabits: float) -> float:
    """Fraction of pre-encode denoise to keep for a measured 2160p noise cost.

    Returns 0.0 at or below ``CLEAN_MBPS`` (fine texture, skip denoise), 1.0 at
    or above ``GRAINY_MBPS`` (real grain, keep full denoise), and interpolates
    linearly in between.
    """
    if megabits >= GRAINY_MBPS:
        return 1.0
    if megabits <= CLEAN_MBPS:
        return 0.0
    return (megabits - CLEAN_MBPS) / (GRAINY_MBPS - CLEAN_MBPS)


def cost(
    info: MediaInfo,
    chain: Toolchain,
    *,
    first: str = "",
    decode: DecodeAccel = "",
    lanes: int = 2,
) -> float | None:
    """Normalized 2160p bitrate (Mbit/s) of short un-denoised excerpts, or None
    when fewer than half the sample places could be measured."""
    if info.duration <= 0 or info.width <= 0 or info.height <= 0:
        return None
    if not chain.ffmpeg or not chain.svtav1encapp:
        return None

    from . import verify

    pool = as_pool(decode)
    env = child_env(chain.bin_dirs)
    fps = info.fps if info.fps > 0 else float(FRAMES)

    def one(index_place: tuple[int, float]) -> float:
        idx, place = index_place
        start = info.duration * place
        with pool.slot() as method:
            hw = verify.decode_flags(chain, method, info.codec) if method else ()
            bps = _encode_excerpt(info.path, start, chain, env, hw, first, idx, fps=fps)
            if hw and not bps:
                pool.disable(method)
                bps = _encode_excerpt(info.path, start, chain, env, (), first, idx, fps=fps)
            return bps

    workers = max(1, min(lanes, len(PLACES)))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        found = [bps for bps in executor.map(one, enumerate(PLACES)) if bps]

    if len(found) * 2 <= len(PLACES):
        return None
    return statistics.median(found) * REFERENCE_PIXELS / (info.width * info.height) / 1e6


def _ivf_frame_count(path: Path) -> int:
    """Count encoded frames in an IVF file, or 0 if not a valid IVF stream."""
    try:
        data = path.read_bytes()
    except OSError:
        return 0
    if len(data) < 32 or data[:4] != b"DKIF":
        return 0
    offset = 32
    count = 0
    while offset + 12 <= len(data):
        frame_size = int.from_bytes(data[offset:offset + 4], "little")
        offset += 12 + frame_size
        if offset > len(data):
            break
        count += 1
    if count > 0:
        return count
    return int.from_bytes(data[24:28], "little")


def _encode_excerpt(
    source: Path,
    start: float,
    chain: Toolchain,
    env: dict[str, str],
    hw_flags: Sequence[str],
    first: str,
    index: int,
    *,
    fps: float = float(FRAMES),
    timeout: float = EXCERPT_TIMEOUT,
) -> float:
    """Encode ``FRAMES`` starting at ``start`` seconds via ffmpeg -> SvtAv1EncApp
    and return the resulting bitrate in bits per second, or 0.0 on failure."""
    filters = ",".join(part for part in (first, "format=yuv420p10le") if part)
    decode_cmd = [
        chain.ffmpeg, "-nostdin", "-hide_banner", "-v", "error",
        *hw_flags,
        "-ss", f"{start:.3f}",
        "-i", str(source),
        "-map", "0:v:0",
        "-vf", filters,
        "-frames:v", str(FRAMES),
        "-fps_mode", "passthrough",
        "-strict", "-1",
        "-f", "yuv4mpegpipe", "-",
    ]
    with tempfile.TemporaryDirectory(prefix=f"autotranscode-ft-{index}-") as tmp:
        ivf = Path(tmp) / "excerpt.ivf"
        encode_cmd = [
            chain.svtav1encapp, "-i", "stdin", "-b", str(ivf),
            "--preset", str(PROBE_PRESET), "--crf", str(PROBE_CRF),
            *SVT_ARGS,
        ]
        timed_out = threading.Event()
        dec: subprocess.Popen[bytes] | None = None
        enc: subprocess.Popen[bytes] | None = None

        def expire() -> None:
            timed_out.set()
            for proc in (dec, enc):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass

        timer = threading.Timer(timeout, expire)
        try:
            dec = subprocess.Popen(
                decode_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=env,
            )
            enc = subprocess.Popen(
                encode_cmd, stdin=dec.stdout, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=env,
            )
            if dec.stdout is not None:
                dec.stdout.close()
            timer.start()
            enc.wait()
            dec.wait()
        except OSError:
            for proc in (dec, enc):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait()
                    except OSError:
                        pass
            return 0.0
        finally:
            timer.cancel()
            for proc in (dec, enc):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait()
                    except OSError:
                        pass

        if timed_out.is_set() or dec.returncode != 0 or enc.returncode != 0 or not ivf.is_file():
            return 0.0
        size = ivf.stat().st_size
        if size <= 0:
            return 0.0
        encoded_frames = _ivf_frame_count(ivf) or FRAMES
        duration = encoded_frames / (fps if fps > 0 else float(FRAMES))
        return (8.0 * size) / duration if duration > 0 else 0.0
