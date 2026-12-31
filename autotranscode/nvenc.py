"""NVIDIA av1_nvenc encoder backend wrapped by autotranscode's grain pipeline.

NVIDIA's AV1 hardware encoder (Ada Lovelace / Blackwell) encodes many times
faster than CPU SVT-AV1, but has no AV1 film grain synthesis of its own: it
either wastes bitrate trying to code incompressible grain or smears it away.

Registering ``nvenc`` as an ``encode.EncoderBackend`` lets autotranscode run
chunked ``av1_nvenc`` (with optional inline CUDA Wiener grain scrubbing via
``grainscrub``) and then run its existing post-encode ``SvtFgEssential`` +
``scenegrain`` + ``grav1synth`` pipeline on the finished bitstream, delivering
hardware-speed AV1 encodes with source-accurate AV1 film grain.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import shlex
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import encode, grainscrub, probe, scenes, verify
from .config import Config
from .probe import MediaInfo
from .tools import Toolchain
from .util import CommandError, child_env, run

log = logging.getLogger("autotranscode")

# Minimum chunk length when subdividing long scenes for multi-session NVENC.
MIN_SUBCHUNK_FRAMES = 240

# Sentinel prefix for the plan/dry-run descriptor argv passed between
# build_command() and run_encode().
NVENC_PLAN_ARG = "--nvenc-plan"


@dataclass(frozen=True, slots=True)
class Chunk:
    index: int
    start: int   # inclusive 0-based frame index
    end: int     # exclusive 0-based frame index

    @property
    def frames(self) -> int:
        return self.end - self.start


def plan_chunks(scene_starts: list[int], total_frames: int, sessions: int = 1) -> list[Chunk]:
    """Turn scene start frames into encode chunks, subdividing long scenes when
    ``sessions > 1`` so one long scene does not stall the tail."""
    if total_frames <= 0:
        return []
    starts = sorted({s for s in scene_starts if 0 <= s < total_frames})
    if not starts or starts[0] != 0:
        starts.insert(0, 0)
    raw: list[tuple[int, int]] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else total_frames
        if end > start:
            raw.append((start, end))

    if sessions > 1:
        cap = max(MIN_SUBCHUNK_FRAMES, total_frames // max(1, sessions * 3))
        divided: list[tuple[int, int]] = []
        for start, end in raw:
            length = end - start
            if length > cap * 1.5:
                parts = max(2, round(length / cap))
                step = length // parts
                for p in range(parts):
                    sub_start = start + p * step
                    sub_end = end if p == parts - 1 else start + (p + 1) * step
                    if sub_end > sub_start:
                        divided.append((sub_start, sub_end))
            else:
                divided.append((start, end))
        raw = divided

    return [Chunk(i, s, e) for i, (s, e) in enumerate(raw)]


def nvenc_cq(info: MediaInfo, cfg: Config) -> int:
    """Resolution-scaled CQ target for av1_nvenc using the same curve shape as
    encode.effective_crf(), anchored at ``cfg.encode.nvenc_cq``."""
    base_crf = encode.effective_crf(info, cfg)
    drop = cfg.encode.crf - base_crf
    return max(1, min(51, round(cfg.encode.nvenc_cq - drop)))


def av1_nvenc_available(chain: Toolchain) -> tuple[bool, str]:
    """Check whether ffmpeg can actually open an av1_nvenc session on this GPU.

    Returns ``(True, "")`` on Ada Lovelace / Blackwell cards with a working
    NVENC driver, or ``(False, reason)`` otherwise.
    """
    if "av1_nvenc" not in chain.encoders:
        return False, "ffmpeg was not built with av1_nvenc"
    argv = [
        chain.ffmpeg, "-hide_banner", "-v", "error",
        "-f", "lavfi", "-i", "color=c=black:s=256x256:r=24:d=0.1",
        "-frames:v", "1", "-pix_fmt", "p010le",
        "-c:v", "av1_nvenc", "-f", "null", "-",
    ]
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", env=child_env(chain.bin_dirs), check=False,
        )
    except OSError as exc:
        return False, str(exc)
    if done.returncode == 0:
        return True, ""
    lines = [line.strip() for line in done.stderr.splitlines() if line.strip()]
    return False, lines[-1] if lines else f"av1_nvenc exited with status {done.returncode}"


def color_args(info: MediaInfo, cfg: Config) -> list[str]:
    """FFmpeg output color-signalling flags matching the source (or BT.709 when
    Dolby Vision profile 5 is tonemapped to SDR)."""
    if encode.dovi_tonemap_filter(info, cfg):
        return ["-color_primaries", "bt709", "-color_trc", "bt709",
                "-colorspace", "bt709", "-color_range", "tv"]
    args: list[str] = []
    if info.color_primaries:
        args += ["-color_primaries", info.color_primaries]
    if info.color_transfer:
        args += ["-color_trc", info.color_transfer]
    if info.color_space:
        args += ["-colorspace", info.color_space]
    if info.color_range:
        args += ["-color_range", info.color_range]
    return args


def encoder_args(info: MediaInfo, cfg: Config) -> list[str]:
    """FFmpeg ``av1_nvenc`` output arguments."""
    cq = nvenc_cq(info, cfg)
    keyint = max(24, round((info.fps or 24.0) * 10))
    return [
        "-c:v", "av1_nvenc",
        "-preset", cfg.encode.nvenc_preset,
        "-rc", "vbr",
        "-cq", str(cq),
        "-b:v", "0",
        "-multipass", "fullres",
        "-spatial-aq", "1",
        "-temporal-aq", "1",
        "-aq-strength", "8",
        "-g", str(keyint),
        "-pix_fmt", "p010le",
        *color_args(info, cfg),
    ]


def should_gpu_scrub(cfg: Config, denoise_filter: str) -> bool:
    """Whether CUDA Wiener grainscrub should run ahead of av1_nvenc."""
    mode = cfg.grain.gpu_scrub
    if mode == "always":
        return True
    if mode == "auto":
        return bool(denoise_filter) or (
            cfg.grain.mode != "never" and cfg.grain.denoise_before_encode
        )
    return False


def chunk_command(
    info: MediaInfo,
    chunk: Chunk,
    start_time: float,
    output: Path,
    chain: Toolchain,
    cfg: Config,
    *,
    denoise_filter: str = "",
    scrub_binary: Path | None = None,
    scrub_level: int = 10,
    use_cuda_decode: bool = False,
) -> list[str]:
    """Build the command that encodes one ``Chunk`` to ``output``."""
    pre_filters = [f for f in (
        encode.deinterlace_filter(info, cfg),
        encode.dovi_tonemap_filter(info, cfg),
    ) if f]
    hw_decode = ["-hwaccel", "cuda"] if use_cuda_decode else []
    enc = encoder_args(info, cfg)

    if scrub_binary is not None:
        # Inline zero-intermediate pipe: ffmpeg decode -> CUDA grainscrub -> av1_nvenc.
        # When NVDEC decodes, p010le lets grainscrub unpack on the GPU without
        # CPU libswscale conversion.
        use_p010 = use_cuda_decode and not pre_filters
        fmt = grainscrub.P010_FORMAT if use_p010 else grainscrub.PIXEL_FORMAT
        vf = ",".join([*pre_filters, fmt])
        read_cmd = [
            chain.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y",
            *hw_decode,
            "-ss", f"{start_time:.6f}",
            "-i", str(info.path),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", vf,
            "-frames:v", str(chunk.frames),
            "-fps_mode", "passthrough",
            *grainscrub.WRITE_ARGS,
        ]
        encode_cmd = [
            chain.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y",
            *grainscrub.READ_ARGS,
            "-map", "0:v:0",
            *enc,
            "-f", "matroska", str(output),
        ]
        return grainscrub.pipeline_argv(
            scrub_binary, scrub_level, read_cmd, encode_cmd,
            input_format="p010le" if use_p010 else "",
        )

    filters = [*pre_filters, *([denoise_filter] if denoise_filter else []), "format=p010le"]
    return [
        chain.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y",
        *hw_decode,
        "-ss", f"{start_time:.6f}",
        "-i", str(info.path),
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", ",".join(filters),
        "-frames:v", str(chunk.frames),
        "-fps_mode", "passthrough",
        *enc,
        "-f", "matroska", str(output),
    ]


def build_command(
    info: MediaInfo,
    output: Path,
    chain: Toolchain,
    cfg: Config,
    temp_dir: Path,
    denoise_filter: str = "",
    scenes_path: Path | None = None,
) -> list[str]:
    """Assemble the NVENC backend plan descriptor for ``run_encode()`` and
    dry-run / ``plan`` display."""
    plan = {
        "source": str(info.path),
        "output": str(output),
        "temp_dir": str(temp_dir),
        "scenes": str(scenes_path) if scenes_path else "",
        "denoise": denoise_filter,
        "cq": nvenc_cq(info, cfg),
        "preset": cfg.encode.nvenc_preset,
        "sessions": cfg.encode.nvenc_sessions,
        "gpu_scrub": cfg.grain.gpu_scrub,
    }
    return [
        chain.ffmpeg or "ffmpeg",
        "-c:v", "av1_nvenc",
        "-preset", cfg.encode.nvenc_preset,
        "-cq", str(plan["cq"]),
        NVENC_PLAN_ARG, json.dumps(plan, sort_keys=True),
    ]


def _extract_plan(argv: list[str]) -> dict[str, object]:
    if NVENC_PLAN_ARG not in argv:
        raise ValueError("nvenc.run_encode expected a command built by nvenc.build_command")
    idx = argv.index(NVENC_PLAN_ARG)
    return json.loads(argv[idx + 1])


def _concat_chunks(chunk_files: list[Path], output: Path, chain: Toolchain) -> None:
    """Concatenate finished chunk Matroska files with mkvmerge."""
    if len(chunk_files) == 1:
        os.replace(chunk_files[0], output)
        return
    argv = [chain.mkvmerge, "-q", "-o", str(output), str(chunk_files[0])]
    for part in chunk_files[1:]:
        argv += ["+", str(part)]
    run(argv)


def run_encode(
    argv: list[str],
    cfg: Config,
    chain: Toolchain,
    dry_run: bool = False,
    check: Callable[[], str | None] | None = None,
    keyframes: Path | None = None,
) -> str | None:
    """Execute the scene-chunked ``av1_nvenc`` encode with optional GPU
    ``grainscrub`` and resume support."""
    del keyframes  # unused by nvenc
    plan = _extract_plan(argv)
    if dry_run:
        log.info("  [dry-run] av1_nvenc: preset=%s cq=%s sessions=%s gpu_scrub=%s",
                 plan["preset"], plan["cq"], plan["sessions"], plan["gpu_scrub"])
        return None

    ok, reason = av1_nvenc_available(chain)
    if not ok:
        raise CommandError(argv, 1, f"av1_nvenc is unavailable on this machine: {reason}")

    source = Path(str(plan["source"]))
    output = Path(str(plan["output"]))
    temp_dir = Path(str(plan["temp_dir"]))
    scenes_file = Path(str(plan["scenes"])) if plan["scenes"] else None
    denoise = str(plan["denoise"])

    info = probe.probe(source, chain)
    times = encode.frame_times(chain, source)
    total_frames = len(times)
    if total_frames <= 0:
        raise CommandError(argv, 1, f"no video frames found in {source}")

    scene_starts = (
        scenes.starts(scenes_file)
        if scenes_file is not None and scenes_file.is_file()
        else [0]
    )
    sessions = max(1, cfg.encode.nvenc_sessions)
    chunks = plan_chunks(scene_starts, total_frames, sessions=sessions)

    scrub_binary: Path | None = None
    scrub_level = grainscrub.level_for_denoise(denoise)
    if should_gpu_scrub(cfg, denoise):
        scrub_binary = grainscrub.ready(cfg.work_dir, chain)
        if scrub_binary is not None:
            log.info("  GPU grainscrub active ahead of av1_nvenc (level %d)", scrub_level)

    use_cuda_decode = (
        cfg.machine.hardware_decode != "off"
        and verify.hardware_decoder(chain, source, grain=True) == "cuda"
    )

    chunks_dir = temp_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    log.info("encoding with av1_nvenc (%d chunk(s), %d session(s), cq %d, preset %s)",
             len(chunks), sessions, nvenc_cq(info, cfg), cfg.encode.nvenc_preset)

    stop_reason: list[str] = []
    stop_event = threading.Event()
    env = child_env(chain.bin_dirs)

    def encode_one(chunk: Chunk) -> Path:
        final = chunks_dir / f"{chunk.index:05d}.mkv"
        if final.is_file() and final.stat().st_size > 0:
            return final
        if stop_event.is_set():
            return final
        part = chunks_dir / f"{chunk.index:05d}.mkv.part"
        part.unlink(missing_ok=True)
        cmd = chunk_command(
            info, chunk, times[chunk.start], part, chain, cfg,
            denoise_filter="" if scrub_binary is not None else denoise,
            scrub_binary=scrub_binary, scrub_level=scrub_level,
            use_cuda_decode=use_cuda_decode,
        )
        log.debug("exec nvenc chunk %d/%d: %s", chunk.index + 1, len(chunks), shlex.join(cmd))
        done = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            errors="replace", env=env, check=False,
        )
        if done.returncode != 0 or not part.is_file() or not part.stat().st_size:
            part.unlink(missing_ok=True)
            raise CommandError(cmd, done.returncode or 1, done.stderr[-2000:])
        os.replace(part, final)
        return final

    with concurrent.futures.ThreadPoolExecutor(max_workers=sessions) as pool:
        futures = {pool.submit(encode_one, c): c for c in chunks}
        for done_count, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            fut.result()
            if check is not None and not stop_event.is_set():
                if why := check():
                    stop_reason.append(why)
                    stop_event.set()
            if done_count % max(1, len(chunks) // 10) == 0 or done_count == len(chunks):
                log.info("  av1_nvenc: %d/%d chunks", done_count, len(chunks))

    if stop_reason:
        return stop_reason[0]

    chunk_files = [chunks_dir / f"{c.index:05d}.mkv" for c in chunks]
    _concat_chunks(chunk_files, output, chain)
    return None


encode.register_backend(encode.EncoderBackend(
    name="nvenc",
    build_command=build_command,
    run_encode=run_encode,
    requires_av1an=False,
))
