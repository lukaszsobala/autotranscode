"""GPU Wiener film-grain scrubber ahead of encoders that cannot synthesize grain.

Ships ``grainscrub.cu`` — a 32x32 half-overlapped cuFFT Wiener filter matching
the design libaom and SVT-AV1 use for internal grain denoising, with optional
GPU-side ``p010le`` unpack so NVDEC feeds it without CPU format conversion.

Built on demand with ``nvcc`` into ``<work_dir>/grainscrub/`` (keyed by source
SHA-256) and verified with a tiny synthetic GPU proof-run (:func:`works`) before
being trusted in an encode pipeline.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path

from .tools import Toolchain
from .util import child_env

log = logging.getLogger("autotranscode")

PIXEL_FORMAT = "format=yuv420p10le"
P010_FORMAT = "format=p010le"

# Raw pictures in Matroska preserve frame timestamps and HDR metadata across
# the pipe between decoder, grainscrub, and encoder.
WRITE_ARGS = ("-c:v", "rawvideo", "-allow_raw_vfw", "1", "-f", "matroska", "pipe:1")
READ_ARGS = ("-c:v", "rawvideo", "-seek_timestamp", "1", "-f", "matroska", "-i", "pipe:0")

_USUAL_NVCC = "/usr/local/cuda/bin/nvcc"
_PROBE_LEVEL = "10"

# Cache of verified binaries per path so works() only proof-runs once per process.
_VERIFIED: dict[str, bool] = {}


class Unavailable(Exception):
    """CUDA grainscrub cannot be built or run on this machine."""


def find_nvcc() -> str:
    return shutil.which("nvcc") or (
        _USUAL_NVCC if os.access(_USUAL_NVCC, os.X_OK) else ""
    )


def source_path() -> Path:
    return Path(__file__).with_name("grainscrub.cu")


def build(work_dir: Path) -> Path:
    """Return the compiled ``grainscrub`` binary, building it with ``nvcc`` if
    not yet cached under ``work_dir / "grainscrub"``. Raises :class:`Unavailable`."""
    src = source_path()
    if not src.is_file():
        raise Unavailable(f"grainscrub.cu not found beside {__file__}")
    mark = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
    folder = work_dir / "grainscrub"
    binary = folder / f"grainscrub-{mark}"
    if binary.is_file() and os.access(binary, os.X_OK):
        return binary

    nvcc = find_nvcc()
    if not nvcc:
        raise Unavailable("CUDA toolkit's nvcc not found on PATH or in /usr/local/cuda/bin")

    libraries = str(Path(nvcc).resolve().parent.parent / "lib64")
    made = folder / f"grainscrub-{mark}.{os.getpid()}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        done = subprocess.run(
            [nvcc, "-O3", "-std=c++14", "-o", str(made), str(src), "-lcufft",
             "-Xlinker", "-rpath", "-Xlinker", libraries],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            check=False,
        )
        if done.returncode != 0:
            out = done.stdout.decode("utf-8", "replace").strip()
            raise Unavailable(f"nvcc could not build grainscrub:\n{out}")
        os.replace(made, binary)
    except OSError as exc:
        raise Unavailable(f"grainscrub could not be built: {exc}") from exc
    finally:
        made.unlink(missing_ok=True)
    return binary


def works(binary: Path, chain: Toolchain) -> None:
    """Proof-run ``binary`` on a tiny synthetic clip on the host GPU.

    A binary compiled for another compute capability or against a runtime the
    driver does not speak builds cleanly and fails only at kernel launch.
    Raises :class:`Unavailable` if it does not succeed.
    """
    key = str(binary)
    cached = _VERIFIED.get(key)
    if cached is True:
        return
    if cached is False:
        raise Unavailable("grainscrub failed its earlier GPU proof-run")

    source = [
        chain.ffmpeg or "ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
        "-f", "lavfi", "-i", "color=c=black:s=256x256:r=5:d=0.4",
        "-vf", PIXEL_FORMAT, *WRITE_ARGS,
    ]
    line = (f"set -o pipefail; {shlex.join(source)} | "
            f"{shlex.join([str(binary), _PROBE_LEVEL])} > /dev/null")
    try:
        done = subprocess.run(
            ["bash", "-c", line], stdin=subprocess.DEVNULL,
            capture_output=True, env=child_env(chain.bin_dirs), check=False,
        )
    except OSError as exc:
        _VERIFIED[key] = False
        raise Unavailable(f"grainscrub could not be tested on this GPU: {exc}") from exc
    if done.returncode != 0:
        _VERIFIED[key] = False
        said = done.stderr.decode("utf-8", "replace").strip().splitlines()
        reason = said[0] if said else f"exited with status {done.returncode}"
        raise Unavailable(f"grainscrub built but did not run on this GPU: {reason}")
    _VERIFIED[key] = True


def ready(work_dir: Path, chain: Toolchain) -> Path | None:
    """Build and verify ``grainscrub``; return its path or None with a log note."""
    try:
        binary = build(work_dir)
        works(binary, chain)
        return binary
    except Unavailable as exc:
        log.info("  GPU grainscrub unavailable (%s)", exc)
        return None


def level_for_denoise(denoise_filter: str) -> int:
    """Map an ``hqdn3d=...`` denoise choice to an equivalent SVT film-grain
    Wiener scrub level (4..24)."""
    if not denoise_filter:
        return 10
    if denoise_filter.startswith("hqdn3d="):
        try:
            luma = float(denoise_filter.removeprefix("hqdn3d=").split(":")[0])
            # hqdn3d luma 0.6 -> level 6, 0.9 -> 10, 1.4 -> 14, 2.0 -> 20
            return max(4, min(24, round(luma * 10)))
        except ValueError:
            pass
    return 10


def pipeline_argv(
    binary: Path,
    level: int,
    read_cmd: list[str],
    encode_cmd: list[str],
    *,
    input_format: str = "",
) -> list[str]:
    """Assemble ``read_cmd | grainscrub LEVEL [p010le] | encode_cmd`` under
    ``bash -c`` with ``pipefail``."""
    scrub = [str(binary), str(level), input_format] if input_format else [str(binary), str(level)]
    line = (
        f"set -o pipefail; trap : INT TERM HUP; "
        f"{shlex.join(read_cmd)} | {shlex.join(scrub)} | {shlex.join(encode_cmd)}"
    )
    return ["bash", "-c", line]


def prefilter_hook(
    info,
    chain: Toolchain,
    cfg,
    work: Path,
    denoise_filter: str,
    dry_run: bool,
):
    """Pre-encode filter hook offloading denoising to CUDA ``grainscrub`` for
    non-NVENC backends (e.g. ``svt-av1``) when ``grain.gpu_scrub == "always"``.
    ``nvenc`` pipes ``grainscrub`` inline per chunk without an intermediate file."""
    if cfg.encode.backend == "nvenc" or cfg.grain.gpu_scrub != "always":
        return info, denoise_filter
    if dry_run or not denoise_filter:
        return info, denoise_filter
    binary = ready(cfg.work_dir, chain)
    if binary is None:
        return info, denoise_filter

    from dataclasses import replace

    from . import encode, verify
    from .util import digest

    level = level_for_denoise(denoise_filter)
    deint = encode.deinterlace_filter(info, cfg)
    tonemap = encode.dovi_tonemap_filter(info, cfg)
    pre = [f for f in (deint, tonemap) if f]
    consumed = tuple(dict.fromkeys([
        *info.preprocessed_filters,
        *(["deinterlace"] if deint else []),
        *(["dovi_tonemap"] if tonemap else []),
    ]))

    cache_key = digest({
        "source": [str(info.path), info.size_bytes, info.duration],
        "level": level,
        "pre": pre,
        "scrubber": binary.name,
    })
    scrubbed = work / f"scrubbed-{cache_key}.mkv"
    for old in work.glob("scrubbed*.mkv*"):
        if old != scrubbed:
            old.unlink(missing_ok=True)

    if not scrubbed.is_file() or not scrubbed.stat().st_size:
        part = scrubbed.with_name(scrubbed.name + ".part")
        part.unlink(missing_ok=True)
        use_cuda = (
            cfg.machine.hardware_decode != "off"
            and verify.hardware_decoder(chain, info.path, grain=True) == "cuda"
        )
        use_p010 = use_cuda and not pre
        fmt = P010_FORMAT if use_p010 else PIXEL_FORMAT
        read_cmd = [
            chain.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y",
            *(["-hwaccel", "cuda"] if use_cuda else []),
            "-i", str(info.path),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", ",".join([*pre, fmt]),
            "-fps_mode", "passthrough",
            *WRITE_ARGS,
        ]
        encode_cmd = [
            chain.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y",
            *READ_ARGS,
            "-map", "0:v:0",
            "-c:v", "ffv1", "-level", "3", "-g", "1",
            "-f", "matroska", str(part),
        ]
        cmd = pipeline_argv(
            binary, level, read_cmd, encode_cmd,
            input_format="p010le" if use_p010 else "",
        )
        log.info("  scrubbing grain on GPU (level %d) -> %s", level, scrubbed.name)
        done = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", env=child_env(chain.bin_dirs), check=False,
        )
        if done.returncode != 0 or not part.is_file() or not part.stat().st_size:
            part.unlink(missing_ok=True)
            log.warning("  GPU grainscrub failed (%s); falling back to CPU denoise",
                        done.stderr.strip()[-200:])
            return info, denoise_filter
        os.replace(part, scrubbed)
    return replace(info, path=scrubbed, preprocessed_filters=consumed), ""
