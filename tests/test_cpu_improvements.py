"""Tests for CPU grain improvements and encoder backend architecture."""

from __future__ import annotations

import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

import numpy as np

from autotranscode import (
    config,
    decodepool,
    encode,
    finetexture,
    grain,
    pipeline,
    scenegrain,
    texture,
    verify,
)
from autotranscode.probe import MediaInfo
from autotranscode.tools import Toolchain


def make_chain(**overrides: Any) -> Toolchain:
    base: dict[str, Any] = dict(
        ffmpeg="ffmpeg", ffprobe="ffprobe", av1an="av1an",
        svtav1encapp="SvtAv1EncApp", grav1synth="grav1synth",
        mkvmerge="mkvmerge", svtfg="SvtFgEssential",
    )
    base.update(overrides)
    return Toolchain(**base)


def make_info(**overrides: Any) -> MediaInfo:
    base: dict[str, Any] = dict(
        path=Path("/library/Film (1975).mkv"), size_bytes=20_000_000_000,
        duration=7200.0, container="matroska", codec="h264",
        width=1920, height=1080, pix_fmt="yuv420p", bit_depth=8,
        fps=24.0, frames=48, video_bitrate=20_000_000,
    )
    base.update(overrides)
    return MediaInfo(**base)


class TestDecodePool(unittest.TestCase):

    def test_priority_order_and_spillover(self):
        pool = decodepool.DecodePool([("cuda", 1), ("vaapi", 2)])
        self.assertEqual(pool.capacity, 3)
        self.assertEqual(pool.active_rungs(), ("cuda", "vaapi"))
        with pool.slot() as a:
            self.assertEqual(a, "cuda")
            with pool.slot() as b:
                self.assertEqual(b, "vaapi")
                with pool.slot() as c:
                    self.assertEqual(c, "vaapi")
                    # Saturated: spills round-robin.
                    with pool.slot() as d:
                        self.assertIn(d, ("cuda", "vaapi"))

    def test_disable_retires_failed_decoder(self):
        pool = decodepool.DecodePool([("cuda", 2), ("qsv", 2)])
        pool.disable("cuda")
        self.assertEqual(pool.active_rungs(), ("qsv",))
        with pool.slot() as picked:
            self.assertEqual(picked, "qsv")
        pool.disable("qsv")
        with pool.slot() as picked:
            self.assertEqual(picked, "")

    def test_as_pool_wraps_string_sequence_and_pool(self):
        self.assertEqual(decodepool.as_pool("").active_rungs(), ())
        self.assertEqual(decodepool.as_pool("cuda").active_rungs(), ("cuda",))
        self.assertEqual(
            decodepool.as_pool(["cuda", "vaapi", "cuda"]).active_rungs(),
            ("cuda", "vaapi"),
        )
        existing = decodepool.DecodePool([("qsv", 1)])
        self.assertIs(decodepool.as_pool(existing), existing)


class TestVerifyMultiDecoderAndSplitFlags(unittest.TestCase):

    def test_split_hw_flags_lifts_init_hw_device(self):
        flags = ["-init_hw_device", "vaapi=va:/dev/dri/renderD128",
                 "-hwaccel", "vaapi", "-hwaccel_device", "va"]
        global_hw, per_input = verify.split_hw_flags(flags)
        self.assertEqual(global_hw, ["-init_hw_device", "vaapi=va:/dev/dri/renderD128"])
        self.assertEqual(per_input, ["-hwaccel", "vaapi", "-hwaccel_device", "va"])

    def test_hardware_decoders_collects_all_matching_methods(self):
        chain = make_chain(hardware_decode=("cuda", "vaapi", "qsv"),
                           decoders={"h264_qsv"})
        path = Path("/tmp/test_multi.mkv")
        video = verify._Video("h264", "yuv420p", 100.0)
        with unittest.mock.patch.object(verify, "_video", return_value=video), \
             unittest.mock.patch.object(verify, "_same_as_software",
                                        side_effect=lambda c, p, m, v, g: "" if m != "vaapi" else "failed"):
            verify._decoders.clear()
            verify._all_decoders.clear()
            verify._passed_over.clear()
            found = verify.hardware_decoders(chain, path, grain=True)
            self.assertEqual(found, ("cuda", "qsv"))
            pool = verify.decode_pool(chain, path, grain=True, slots=2)
            self.assertEqual(pool.active_rungs(), ("cuda", "qsv"))
            self.assertEqual(pool.capacity, 4)


class TestBrightnessStratifiedFlatBlocks(unittest.TestCase):

    def test_stratified_selection_represents_dark_and_bright_bands(self):
        rng = np.random.default_rng(7)
        h, w = 256, 256
        # Top half dark (150) with tiny spread 0.5; bottom half bright (700) with spread 2.0.
        base = np.empty((h, w), dtype=np.float32)
        base[:128, :] = 150.0 + rng.normal(0, 0.5, (128, w))
        base[128:, :] = 700.0 + rng.normal(0, 2.0, (128, w))
        blocks = texture.flat_blocks(base)
        dark = [b for b in blocks if b[0] < 128]
        bright = [b for b in blocks if b[0] >= 128]
        # Both brightness bands must be represented, not just the quieter dark half.
        self.assertTrue(dark)
        self.assertTrue(bright)

    def test_grain_aware_selection_keeps_uneven_grain_blocks(self):
        rng = np.random.default_rng(11)
        h, w = 256, 256
        # Left half very quiet encode (spread 0.5), right half slightly rougher encode (spread 4.0)
        # where the source had strong grain (RMS 8.0).
        base = np.full((h, w), 500.0, dtype=np.float32)
        base[:, :128] += rng.normal(0, 0.5, (h, 128))
        base[:, 128:] += rng.normal(0, 4.0, (h, 128))
        source = base + rng.normal(0, 8.0, (h, w)).astype(np.float32)

        without_source = texture.flat_blocks(base)
        with_source = texture.flat_blocks(base, source)
        self.assertTrue(all(x < 128 for _, x in without_source))
        self.assertTrue(any(x >= 128 for _, x in with_source))
        self.assertGreater(len(with_source), len(without_source))


class TestBatchedPairCommand(unittest.TestCase):

    def test_batch_pair_command_shares_init_hw_device_and_concats(self):
        chain = make_chain()
        times = [i / 24 for i in range(200)]
        windows = [
            scenegrain.Window(0, 0, 1, 4),
            scenegrain.Window(0, 48, 49, 4),
            scenegrain.Window(1, 96, 97, 4),
        ]
        hw = ["-init_hw_device", "vaapi=va:/dev/dri/renderD128",
              "-hwaccel", "vaapi", "-hwaccel_device", "va"]
        with unittest.mock.patch.object(verify, "decode_args", return_value=hw):
            argv = scenegrain.batch_pair_command(
                chain, windows,
                (Path("/s.mkv"), True, "", times, 0.0, scenegrain.SOURCE_SEEK),
                (Path("/b.mkv"), False, "", times, 0.0, 0.0),
            )
        # -init_hw_device lifted once process-wide, not repeated per input.
        self.assertEqual(argv.count("-init_hw_device"), 1)
        joined = " ".join(argv)
        self.assertIn("concat=n=3:v=1:a=0[out]", joined)
        self.assertEqual(joined.count("hstack=inputs=2"), 3)

    def test_group_windows_batches_short_and_isolates_stepped(self):
        short = [scenegrain.Window(0, i * 24, i * 24 + 1, 4, 1) for i in range(16)]
        stepped = [scenegrain.Window(1, 500, 501, 40, 3)]
        groups = scenegrain._group_windows(short + stepped, processes=2)
        self.assertEqual(sum(len(g) for g in groups), 17)
        self.assertEqual(groups[-1], stepped)
        self.assertTrue(all(len(g) <= scenegrain.MAX_BATCH for g in groups))
        self.assertGreater(len(groups[0]), 1)


class TestFineTextureProbe(unittest.TestCase):

    def test_keep_ratio_boundaries_and_interpolation(self):
        self.assertEqual(finetexture.keep_ratio(5.0), 0.0)
        self.assertEqual(finetexture.keep_ratio(finetexture.CLEAN_MBPS), 0.0)
        self.assertEqual(finetexture.keep_ratio(finetexture.GRAINY_MBPS), 1.0)
        self.assertEqual(finetexture.keep_ratio(20.0), 1.0)
        mid = (finetexture.CLEAN_MBPS + finetexture.GRAINY_MBPS) / 2
        self.assertAlmostEqual(finetexture.keep_ratio(mid), 0.5, places=3)

    def test_scale_denoise_drops_or_scales_hqdn3d(self):
        self.assertEqual(grain._scale_denoise("hqdn3d=2.0:1.5:8:8", 0.0), "")
        self.assertEqual(grain._scale_denoise("hqdn3d=2.0:1.5:8:8", 1.0), "hqdn3d=2.0:1.5:8:8")
        self.assertEqual(grain._scale_denoise("hqdn3d=2.0:1.5:8:8", 0.5), "hqdn3d=1:0.75:4:4")

    def test_grain_measure_skips_denoise_on_cheap_fine_texture(self):
        cfg = config.Config()
        cfg.grain.samples = 1
        cfg.grain.fine_texture_probe = True
        info = make_info()
        chain = make_chain()

        def fake_run(argv, **kwargs):
            for part in argv:
                if "stats_file=" in part:
                    path = Path(part.split("stats_file=", 1)[1].split(",")[0])
                    path.write_text("n:1 psnr_avg:39.00\n", encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp, \
             unittest.mock.patch.object(grain, "run", side_effect=fake_run), \
             unittest.mock.patch.object(finetexture, "cost", return_value=5.2), \
             unittest.mock.patch.object(verify, "decode_pool", return_value=decodepool.DecodePool()):
            report = grain.measure(info, chain, cfg, Path(tmp))

        self.assertTrue(report.grainy)
        self.assertEqual(report.denoise_filter, "")
        self.assertAlmostEqual(report.noise_cost_mbps or 0.0, 5.2, places=2)
        self.assertIn("5.2 Mbit/s@4K", report.describe())

    def test_grav1synth_skips_grain_route_when_probe_drops_denoise(self):
        cfg = config.Config()
        cfg.grain.estimator = "grav1synth"
        cfg.grain.samples = 1
        cfg.grain.fine_texture_probe = True
        info = make_info()
        chain = make_chain()

        def fake_run(argv, **kwargs):
            for part in argv:
                if "stats_file=" in part:
                    path = Path(part.split("stats_file=", 1)[1].split(",")[0])
                    path.write_text("n:1 psnr_avg:39.00\n", encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp, \
             unittest.mock.patch.object(grain, "run", side_effect=fake_run), \
             unittest.mock.patch.object(finetexture, "cost", return_value=5.2), \
             unittest.mock.patch.object(verify, "decode_pool", return_value=decodepool.DecodePool()):
            report = grain.measure(info, chain, cfg, Path(tmp))
            self.assertFalse(report.grainy)
            self.assertEqual(report.denoise_filter, "")
            self.assertIsNone(grain.build_table(info, chain, cfg, report, Path(tmp)))

    def test_finetexture_cost_passes_codec_and_scales_by_fps(self):
        info60 = make_info(codec="hevc", width=3840, height=2160, fps=60.0)
        chain = make_chain()
        seen_codecs: list[str] = []

        def fake_flags(ch, method, codec=""):
            seen_codecs.append(codec)
            return ["-c:v", f"{codec}_qsv"]

        def fake_excerpt(source, start, ch, env, hw, first, idx, *, fps=24.0, timeout=60.0):
            # 4 Mbit over 24 frames at 60 fps = 0.4 s -> 10 Mbit/s.
            return 4_000_000.0 / (finetexture.FRAMES / fps)

        with unittest.mock.patch.object(verify, "decode_flags", side_effect=fake_flags), \
             unittest.mock.patch.object(finetexture, "_encode_excerpt", side_effect=fake_excerpt):
            mbps = finetexture.cost(info60, chain, decode="qsv", lanes=1)

        self.assertTrue(seen_codecs and all(c == "hevc" for c in seen_codecs))
        self.assertAlmostEqual(mbps or 0.0, 10.0, places=3)

    def test_encode_excerpt_rejects_failed_decoder(self):
        chain = make_chain()

        class FakeProc:
            def __init__(self, rc: int, ivf_path: Path | None = None):
                self.returncode = rc
                self.stdout = unittest.mock.MagicMock()
                if ivf_path is not None:
                    ivf_path.write_bytes(b"DKIF" + b"\x00" * 100)

            def wait(self):
                return self.returncode

            def poll(self):
                return self.returncode

            def kill(self):
                pass

        calls = 0

        def fake_popen(argv, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return FakeProc(rc=1)
            ivf = Path(argv[argv.index("-b") + 1])
            return FakeProc(rc=0, ivf_path=ivf)

        with unittest.mock.patch("subprocess.Popen", side_effect=fake_popen):
            bps = finetexture._encode_excerpt(
                Path("/film.mkv"), 10.0, chain, {}, (), "", 0, fps=24.0,
            )
        self.assertEqual(bps, 0.0)

    def test_stream_decode_args_preserves_explicit_software_empty_method(self):
        chain = make_chain()
        with unittest.mock.patch.object(verify, "decode_args") as mock_auto, \
             unittest.mock.patch.object(verify, "_video", return_value=verify._Video("h264", "yuv420p", 10.0)), \
             unittest.mock.patch.object(verify, "decode_flags", return_value=[]) as mock_flags:
            args = scenegrain._stream_decode_args(chain, Path("/s.mkv"), True, False, "")
        self.assertEqual(args, [])
        mock_auto.assert_not_called()
        mock_flags.assert_called_once_with(chain, "", "h264")


class TestEncoderBackendArchitecture(unittest.TestCase):

    def test_default_backend_is_svt_av1(self):
        self.assertIn("svt-av1", encode.registered_backends())
        self.assertTrue(encode.get_backend("svt-av1").requires_av1an)

    def test_unknown_backend_rejected_by_config_validate(self):
        cfg = config.Config()
        cfg.encode.backend = "nonexistent"
        with self.assertRaises(config.ConfigError):
            config.validate(cfg)

    def test_custom_backend_and_prefilter_hook_dispatch(self):
        called: list[str] = []

        def fake_build(info, output, chain, cfg, temp_dir, denoise, scenes):
            called.append(f"build:{info.path.name}:{denoise}")
            return ["fake-encoder", str(info.path), str(output)]

        def fake_run(argv, cfg, chain, **kwargs):
            called.append(f"run:{argv[0]}")
            return None

        def fake_hook(info, chain, cfg, work, denoise, dry_run):
            called.append(f"hook:{denoise}")
            return info, ""

        backend = encode.EncoderBackend(
            name="test-gpu", build_command=fake_build, run_encode=fake_run,
            requires_av1an=False,
        )
        try:
            encode.register_backend(backend)
            encode.register_prefilter(fake_hook)
            cfg = config.Config()
            cfg.encode.backend = "test-gpu"
            config.validate(cfg)
            info = make_info()
            chain = make_chain()
            pre_info, pre_denoise = encode.prepare_input(
                info, chain, cfg, Path("/tmp"), "hqdn3d=1.4:1.0:6:6",
            )
            self.assertEqual(pre_denoise, "")
            argv = encode.build_command(pre_info, Path("/tmp/out.mkv"), chain, cfg, Path("/tmp"))
            self.assertEqual(argv[0], "fake-encoder")
            encode.run_encode(argv, cfg, chain)
            self.assertEqual(called, [
                "hook:hqdn3d=1.4:1.0:6:6",
                "build:Film (1975).mkv:",
                "run:fake-encoder",
            ])
            # Non-default backend changes size_key so estimates do not collide.
            default_cfg = config.Config()
            self.assertNotEqual(
                pipeline.size_key(default_cfg, chain),
                pipeline.size_key(cfg, chain),
            )
        finally:
            encode.BACKENDS.pop("test-gpu", None)
            config.ENCODE_BACKENDS.discard("test-gpu")
            if fake_hook in encode.PRE_ENCODE_FILTERS:
                encode.PRE_ENCODE_FILTERS.remove(fake_hook)

    def test_resume_check_tracks_non_av1an_backend_and_source_replacement(self):
        from autotranscode import resume

        cfg = config.Config()
        cfg.library.on_changed_settings = "restart"
        info1 = make_info(size_bytes=1000, duration=100.0)
        info2 = make_info(size_bytes=2000, duration=100.0)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            encoded = work / resume.ENCODED
            # First run: non-Av1an backend writes fingerprint so finish() persists.
            _, postponed = resume.check(
                ["nvenc"], info1, info1, cfg, work,
                backend="nvenc", av1an=False, settings={"denoise": ""},
            )
            self.assertIsNone(postponed)
            encoded.write_bytes(b"encoded-bytes")
            resume.finish(work)
            self.assertTrue(resume.finished(work))

            # Same source + same backend + same settings -> keeps finished encode.
            _, postponed = resume.check(
                ["nvenc"], info1, info1, cfg, work,
                backend="nvenc", av1an=False, settings={"denoise": ""},
            )
            self.assertIsNone(postponed)
            self.assertTrue(resume.finished(work))

            # Source replaced -> invalidates finished encode.
            _, postponed = resume.check(
                ["nvenc"], info2, info2, cfg, work,
                backend="nvenc", av1an=False, settings={"denoise": ""},
            )
            self.assertIsNone(postponed)
            self.assertFalse(resume.finished(work))

            # Completed SVT encode invalidated when switching to non-Av1an with restart.
            encoded.write_bytes(b"svt-bytes")
            resume.check(["av1an", "-v", "--crf 24"], info1, info1, cfg, work, backend="svt-av1", av1an=True)
            resume.finish(work)
            self.assertTrue(resume.finished(work))
            _, postponed = resume.check(
                ["nvenc"], info1, info1, cfg, work,
                backend="nvenc", av1an=False, settings={"denoise": ""},
            )
            self.assertIsNone(postponed)
            self.assertFalse(resume.finished(work))


if __name__ == "__main__":
    unittest.main()
