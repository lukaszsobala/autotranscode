"""Unit tests for PR 2: GPU av1_nvenc backend and CUDA Wiener grain scrubbing."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autotranscode import config, encode, grainscrub, nvenc, pipeline, probe, tools


def _fake_info(
    path: Path = Path("/media/film.mkv"),
    *,
    width: int = 1920,
    height: int = 1080,
    duration: float = 1800.0,
    hdr: bool = False,
) -> probe.MediaInfo:
    return probe.MediaInfo(
        path=path,
        size_bytes=10_000_000_000,
        duration=duration,
        container="matroska",
        codec="h264",
        width=width,
        height=height,
        fps=24000 / 1001,
        frames=int(duration * 24),
        video_bitrate=20_000_000,
        pix_fmt="yuv420p10le" if hdr else "yuv420p",
        bit_depth=10 if hdr else 8,
        color_primaries="bt2020" if hdr else "bt709",
        color_transfer="smpte2084" if hdr else "bt709",
        color_space="bt2020nc" if hdr else "bt709",
        color_range="tv",
    )


def _fake_chain(*, with_nvenc: bool = True, with_av1an: bool = False) -> tools.Toolchain:
    return tools.Toolchain(
        ffmpeg="/usr/bin/ffmpeg",
        ffprobe="/usr/bin/ffprobe",
        av1an="/usr/bin/av1an" if with_av1an else None,
        svtav1encapp="/usr/bin/SvtAv1EncApp" if with_av1an else None,
        mkvmerge="/usr/bin/mkvmerge",
        grav1synth="/usr/bin/grav1synth",
        svtfg="/usr/bin/SvtFgEssential",
        encoders=frozenset({"av1_nvenc", "libopus"}) if with_nvenc else frozenset({"libopus"}),
    )


class TestGrainscrub(unittest.TestCase):
    def test_level_for_denoise_parses_hqdn3d_luma_strength(self) -> None:
        self.assertEqual(grainscrub.level_for_denoise("hqdn3d=0.6:0.6:3:3"), 6)
        self.assertEqual(grainscrub.level_for_denoise("hqdn3d=1.4:1.0:6:6"), 14)
        self.assertEqual(grainscrub.level_for_denoise("hqdn3d=10:10:12:12"), 24)
        # Empty / non-hqdn3d falls back to moderate level 10.
        self.assertEqual(grainscrub.level_for_denoise(""), 10)
        self.assertEqual(grainscrub.level_for_denoise("nlmeans=s=2"), 10)

    def test_pipeline_argv_includes_pipefail_and_optional_p010le(self) -> None:
        argv = grainscrub.pipeline_argv(
            Path("/cache/grainscrub"), 12,
            ["ffmpeg", "-i", "in.mkv"],
            ["ffmpeg", "-i", "-", "out.mkv"],
        )
        self.assertEqual(argv[:2], ["bash", "-c"])
        self.assertIn("set -o pipefail", argv[2])
        self.assertIn("/cache/grainscrub 12", argv[2])
        self.assertNotIn("p010le", argv[2])

        argv_p010 = grainscrub.pipeline_argv(
            Path("/cache/grainscrub"), 12,
            ["ffmpeg", "-i", "in.mkv"],
            ["ffmpeg", "-i", "-", "out.mkv"],
            input_format="p010le",
        )
        self.assertIn("/cache/grainscrub 12 p010le", argv_p010[2])

    def test_build_raises_unavailable_when_nvcc_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("shutil.which", return_value=None):
                with self.assertRaises(grainscrub.Unavailable):
                    grainscrub.build(Path(tmp))

    def test_ready_returns_none_when_build_unavailable(self) -> None:
        chain = _fake_chain()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(grainscrub, "build", side_effect=grainscrub.Unavailable("no nvcc")):
                self.assertIsNone(grainscrub.ready(Path(tmp), chain))

    def test_prefilter_hook_passthrough_for_nvenc_and_off(self) -> None:
        info = _fake_info()
        chain = _fake_chain()
        cfg = config.Config()
        # Default gpu_scrub == "off": untouched.
        out_info, out_denoise = grainscrub.prefilter_hook(
            info, chain, cfg, Path("/tmp"), "hqdn3d=3:3:5:5", dry_run=False,
        )
        self.assertIs(out_info, info)
        self.assertEqual(out_denoise, "hqdn3d=3:3:5:5")

        # backend == "nvenc": untouched (nvenc pipes grainscrub inline per chunk).
        cfg.encode.backend = "nvenc"
        cfg.grain.gpu_scrub = "always"
        out_info, out_denoise = grainscrub.prefilter_hook(
            info, chain, cfg, Path("/tmp"), "hqdn3d=3:3:5:5", dry_run=False,
        )
        self.assertIs(out_info, info)
        self.assertEqual(out_denoise, "hqdn3d=3:3:5:5")


class TestNvencPlanning(unittest.TestCase):
    def test_plan_chunks_single_session_or_short_clip(self) -> None:
        self.assertEqual(nvenc.plan_chunks([0], 1200, sessions=1), [nvenc.Chunk(0, 0, 1200)])
        self.assertEqual(nvenc.plan_chunks([0], 120, sessions=2), [nvenc.Chunk(0, 0, 120)])
        self.assertEqual(nvenc.plan_chunks([0], 0, sessions=2), [])

    def test_plan_chunks_subdivides_tail_for_parallel_sessions(self) -> None:
        chunks = nvenc.plan_chunks([0, 3000], 6000, sessions=2)
        # Long 3000-frame scenes are subdivided so no single slow chunk stalls the tail.
        self.assertGreater(len(chunks), 2)
        # Contiguous coverage from 0 to 6000.
        self.assertEqual(chunks[0].start, 0)
        self.assertEqual(chunks[-1].end, 6000)
        for c1, c2 in zip(chunks, chunks[1:]):
            self.assertEqual(c1.end, c2.start)
            self.assertGreater(c1.frames, 0)
            self.assertGreater(c2.frames, 0)

    def test_nvenc_cq_scales_with_resolution(self) -> None:
        cfg = config.Config()
        cfg.encode.nvenc_cq = 28
        cq_4k = nvenc.nvenc_cq(_fake_info(width=3840, height=2160), cfg)
        cq_1080 = nvenc.nvenc_cq(_fake_info(width=1920, height=1080), cfg)
        cq_sd = nvenc.nvenc_cq(_fake_info(width=720, height=480), cfg)
        self.assertEqual(cq_4k, 28)
        self.assertLessEqual(cq_1080, cq_4k)
        self.assertLessEqual(cq_sd, cq_1080)


class TestNvencCommands(unittest.TestCase):
    def test_nvenc_backend_registered_and_dispatched(self) -> None:
        backend = encode.get_backend("nvenc")
        self.assertEqual(backend.name, "nvenc")
        self.assertIn("nvenc", encode.registered_backends())

    def test_chunk_command_direct_and_with_inline_grainscrub(self) -> None:
        info = _fake_info(hdr=True)
        chain = _fake_chain()
        cfg = config.Config()
        cfg.encode.backend = "nvenc"

        # Direct chunk (no grainscrub): uses -c:v av1_nvenc, HDR10 signalling, CPU denoise.
        cmd0 = nvenc.chunk_command(
            info, nvenc.Chunk(0, 0, 240), 0.0, Path("/work/chunk_000.mkv"),
            chain, cfg, denoise_filter="hqdn3d=1.4:1.0:6:6",
            use_cuda_decode=True,
        )
        self.assertIn("av1_nvenc", cmd0)
        self.assertIn("p010le", cmd0)
        self.assertIn("bt2020", cmd0)
        self.assertIn("smpte2084", cmd0)
        self.assertIn("hqdn3d=1.4:1.0:6:6", " ".join(cmd0))

        # Inline GPU grainscrub chunk: bash pipefail pipeline, no CPU hqdn3d.
        cmd_scrub = nvenc.chunk_command(
            info, nvenc.Chunk(1, 240, 480), 10.0, Path("/work/chunk_001.mkv"),
            chain, cfg, denoise_filter="hqdn3d=1.4:1.0:6:6",
            scrub_binary=Path("/cache/grainscrub"),
            scrub_level=14,
            use_cuda_decode=True,
        )
        self.assertEqual(cmd_scrub[:2], ["bash", "-c"])
        self.assertIn("/cache/grainscrub 14 p010le", cmd_scrub[2])
        self.assertIn("av1_nvenc", cmd_scrub[2])
        self.assertNotIn("hqdn3d", cmd_scrub[2])

    def test_av1_nvenc_available_probes_gpu(self) -> None:
        chain_no = _fake_chain(with_nvenc=False)
        ok, reason = nvenc.av1_nvenc_available(chain_no)
        self.assertFalse(ok)
        self.assertIn("av1_nvenc", reason)

        chain_yes = _fake_chain(with_nvenc=True)
        fake_ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("subprocess.run", return_value=fake_ok):
            self.assertEqual(nvenc.av1_nvenc_available(chain_yes), (True, ""))

        fake_fail = subprocess.CompletedProcess([], 1, "", "No capable devices found\n")
        with mock.patch("subprocess.run", return_value=fake_fail):
            ok, reason = nvenc.av1_nvenc_available(chain_yes)
            self.assertFalse(ok)
            self.assertIn("No capable devices found", reason)

    def test_run_encode_chunks_resume_and_concat(self) -> None:
        info = _fake_info(duration=600.0)
        chain = _fake_chain()
        cfg = config.Config()
        cfg.encode.backend = "nvenc"
        cfg.encode.nvenc_sessions = 2
        cfg.grain.gpu_scrub = "off"

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            out = work / "encoded.mkv"
            temp_dir = work / "nvenc-temp"
            chunks_dir = temp_dir / "chunks"
            chunks_dir.mkdir(parents=True)

            fake_times = [i / 24.0 for i in range(4800)]
            chunks = nvenc.plan_chunks([0], len(fake_times), sessions=cfg.encode.nvenc_sessions)
            plan_sig = nvenc._plan_fingerprint(info, chunks, cfg, "", None, 10)
            (chunks_dir / "plan.json").write_text(
                f'{{"fingerprint": "{plan_sig}"}}', encoding="utf-8",
            )
            # Pre-create chunk 0 at the real cache path to verify resume skips it.
            cached_chunk0 = chunks_dir / "00000.mkv"
            cached_chunk0.write_bytes(b"existing-chunk-0")

            encoded_paths: list[str] = []
            concat_inputs: list[bytes] = []

            class FakePopen:
                def __init__(self, cmd, **kwargs):
                    target = Path(cmd[-1])
                    target.write_bytes(b"chunk-data")
                    encoded_paths.append(target.name)
                    self.returncode = 0

                def communicate(self):
                    return ("", "")

                def poll(self):
                    return 0

            def fake_run(cmd, **kwargs):
                if cmd[0] == chain.mkvmerge:
                    out_idx = cmd.index("-o") + 1
                    inputs = [Path(tok) for tok in cmd[out_idx + 1:] if tok != "+"]
                    concat_inputs.extend(p.read_bytes() for p in inputs)
                    Path(cmd[out_idx]).write_bytes(b"concatenated-mkv")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            argv = nvenc.build_command(info, out, chain, cfg, temp_dir)

            with mock.patch.object(nvenc, "av1_nvenc_available", return_value=(True, "")), \
                 mock.patch.object(nvenc, "_detect_scenes_ffmpeg", return_value=[0]), \
                 mock.patch("autotranscode.probe.probe", return_value=info), \
                 mock.patch("autotranscode.encode.frame_times", return_value=fake_times), \
                 mock.patch("autotranscode.verify.hardware_decoder", return_value=None), \
                 mock.patch("subprocess.Popen", side_effect=FakePopen), \
                 mock.patch("autotranscode.nvenc.run", side_effect=fake_run):
                nvenc.run_encode(argv, cfg, chain)

            self.assertTrue(out.is_file())
            self.assertEqual(out.read_bytes(), b"concatenated-mkv")
            # Chunk 0 was resumed; remaining chunks were encoded.
            self.assertNotIn("00000.mkv.part", encoded_paths)
            self.assertGreater(len(encoded_paths), 0)
            self.assertEqual(concat_inputs[0], b"existing-chunk-0")
            # Completion metadata is consumable by SavingWatch.
            from autotranscode import watch
            total, finished = watch.finished_chunks(temp_dir)
            self.assertEqual(total, len(fake_times))
            self.assertEqual(len(finished), len(chunks))

    def test_should_gpu_scrub_honors_empty_denoise_in_auto_mode(self) -> None:
        cfg = config.Config()
        cfg.grain.gpu_scrub = "auto"
        cfg.grain.mode = "auto"
        cfg.grain.denoise_before_encode = True
        self.assertFalse(nvenc.should_gpu_scrub(cfg, ""))
        self.assertTrue(nvenc.should_gpu_scrub(cfg, "hqdn3d=1.4:1.0:6:6"))
        cfg.grain.gpu_scrub = "always"
        self.assertTrue(nvenc.should_gpu_scrub(cfg, ""))

    def test_chunk_command_uses_absolute_seek_timestamp(self) -> None:
        info = _fake_info()
        chain = _fake_chain()
        cfg = config.Config()
        cfg.encode.backend = "nvenc"
        chunk = nvenc.Chunk(0, 0, 240)
        direct = nvenc.chunk_command(info, chunk, 5.0, Path("/work/00000.mkv"), chain, cfg)
        self.assertIn("-seek_timestamp", direct)
        self.assertEqual(direct[direct.index("-seek_timestamp") + 1], "1")
        scrub = nvenc.chunk_command(
            info, chunk, 5.0, Path("/work/00000.mkv"), chain, cfg,
            scrub_binary=Path("/cache/grainscrub"), scrub_level=10,
        )
        self.assertIn("-seek_timestamp 1 -ss 5.000000", scrub[2])

    def test_grainscrub_prefilter_avoids_double_deinterlace_and_atomic_publish(self) -> None:
        from dataclasses import replace
        info = replace(_fake_info(), field_order="tt")
        chain = _fake_chain()
        cfg = config.Config()
        cfg.encode.backend = "svt-av1"
        cfg.grain.gpu_scrub = "always"
        cfg.encode.deinterlace = "auto"

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # Stale partial file must not be reused.
            (work / "scrubbed.mkv").write_bytes(b"partial")

            def fake_subproc(cmd, **kwargs):
                # Write to the .part path mentioned at the end of the pipeline.
                line = cmd[2]
                part_token = line.rsplit(" ", 1)[-1].strip("'\"")
                Path(part_token).write_bytes(b"scrubbed-ffv1")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(grainscrub, "ready", return_value=Path("/cache/grainscrub-abc")), \
                 mock.patch("autotranscode.verify.hardware_decoder", return_value=None), \
                 mock.patch("subprocess.run", side_effect=fake_subproc):
                out_info, out_denoise = grainscrub.prefilter_hook(
                    info, chain, cfg, work, "hqdn3d=1.4:1.0:6:6", dry_run=False,
                )

            self.assertEqual(out_denoise, "")
            self.assertTrue(out_info.path.name.startswith("scrubbed-"))
            self.assertIn("deinterlace", out_info.preprocessed_filters)
            self.assertEqual(encode.deinterlace_filter(out_info, cfg), "")

    def test_tools_require_retains_svt_for_svt_grain_estimator_on_nvenc(self) -> None:
        from dataclasses import replace
        cfg = config.Config()
        cfg.encode.backend = "nvenc"
        cfg.grain.mode = "auto"
        cfg.grain.estimator = "svt"
        chain = replace(_fake_chain(), svtav1encapp=None)
        with self.assertRaises(tools.ToolError) as ctx:
            tools.require(chain, cfg)
        self.assertIn("SvtAv1EncApp", str(ctx.exception))

    def test_estimate_rejects_nvenc_backend(self) -> None:
        from autotranscode import estimate
        cfg = config.Config()
        cfg.encode.backend = "nvenc"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                estimate.estimate(_fake_info(), _fake_chain(), cfg, Path(tmp))


class TestConfigAndTools(unittest.TestCase):
    def test_config_validation_for_nvenc_and_gpu_scrub(self) -> None:
        cfg = config.Config()
        cfg.encode.backend = "nvenc"
        cfg.encode.nvenc_cq = 26
        cfg.encode.nvenc_preset = "p6"
        cfg.encode.nvenc_sessions = 2
        cfg.grain.gpu_scrub = "auto"
        config.validate(cfg)  # valid

        for attr, bad in [
            ("nvenc_cq", 0),
            ("nvenc_cq", 52),
            ("nvenc_preset", "p9"),
            ("nvenc_sessions", 0),
            ("nvenc_sessions", 9),
        ]:
            c = config.Config()
            setattr(c.encode, attr, bad)
            with self.assertRaises(config.ConfigError):
                config.validate(c)

        c = config.Config()
        c.grain.gpu_scrub = "sometimes"
        with self.assertRaises(config.ConfigError):
            config.validate(c)

    def test_tools_require_for_nvenc_does_not_need_av1an(self) -> None:
        cfg = config.Config()
        cfg.encode.backend = "nvenc"
        cfg.grain.mode = "auto"
        cfg.grain.estimator = "svtfg"
        # Toolchain has av1_nvenc + mkvmerge + grav1synth + svtfg, NO av1an/SvtAv1EncApp.
        tools.require(_fake_chain(with_nvenc=True, with_av1an=False), cfg)

        # Missing av1_nvenc fails cleanly.
        with self.assertRaises(tools.ToolError) as ctx:
            tools.require(_fake_chain(with_nvenc=False, with_av1an=False), cfg)
        self.assertIn("av1_nvenc", str(ctx.exception))

    def test_size_settings_preserves_default_digest(self) -> None:
        cfg = config.Config()
        chain = _fake_chain(with_nvenc=True, with_av1an=True)
        s_default = pipeline._size_settings(cfg, chain)
        self.assertNotIn("nvenc_cq", s_default["encode"])
        self.assertNotIn("gpu_scrub", s_default["grain"])

        cfg.encode.backend = "nvenc"
        cfg.grain.gpu_scrub = "auto"
        s_nvenc = pipeline._size_settings(cfg, chain)
        self.assertEqual(s_nvenc["encode"]["backend"], "nvenc")
        self.assertEqual(s_nvenc["encode"]["nvenc_cq"], 28)
        self.assertEqual(s_nvenc["grain"]["gpu_scrub"], "auto")


if __name__ == "__main__":
    unittest.main()
