"""Lag-1 grain texture: AV1's grain generator, the texture's coefficients and seeds,
flat-area measurement, and the calibration step that uses them."""

from __future__ import annotations

import itertools
import json
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

import numpy as np

from autotranscode import av1grain, config, grain, scenegrain, texture
from autotranscode.probe import MediaInfo
from autotranscode.tools import Toolchain

ENTRY = grain.Entry(True, 6378, (
    "p 3 7 0 11 0 1 128 192 256 128 192 256",
    "sY 4 0 39 27 40 67 50 255 45",
    "sCb 2 0 56 255 68",
    "sCr 2 0 57 255 44",
    "cY " + " ".join(["4"] * 24),
    "cCb " + " ".join(["2"] * 25),
    "cCr " + " ".join(["3"] * 25),
))


def make_chain() -> Toolchain:
    return Toolchain(ffmpeg="ffmpeg", ffprobe="ffprobe", av1an="av1an",
                     svtav1encapp="SvtAv1EncApp", grav1synth="grav1synth", mkvmerge="mkvmerge",
                     svtfg="SvtFgEssential")


def make_info(**overrides: Any) -> MediaInfo:
    base: dict[str, Any] = dict(
        path=Path("/library/Film (1975).mkv"), size_bytes=20_000_000_000, duration=7200.0,
        container="matroska", codec="h264", width=64, height=64, pix_fmt="yuv420p",
        bit_depth=8, fps=24.0, frames=48, video_bitrate=20_000_000)
    base.update(overrides)
    return MediaInfo(**base)


class TestGenerator(unittest.TestCase):
    """av1grain follows the spec closely enough to say what a seed draws."""

    def test_the_same_seed_draws_the_same_template(self):
        a = av1grain.template(1234, [-20, 51, 0, 51], 1, 7)
        self.assertEqual(a.shape, (73, 82))
        self.assertTrue(np.array_equal(a, av1grain.template(1234, [-20, 51, 0, 51], 1, 7)))
        self.assertFalse(np.array_equal(a, av1grain.template(1235, [-20, 51, 0, 51], 1, 7)))

    def test_white_grain_has_the_gaussian_tables_spread(self):
        # 12-bit Gaussian values shifted to 10 bits: a quarter of the table's spread
        spread = np.std(av1grain.GAUSSIAN_SEQUENCE) / 4
        self.assertAlmostEqual(av1grain.template(99, [0, 0, 0, 0], 1, 7).std() / spread, 1.0,
                               delta=0.05)

    def test_every_block_is_cut_from_the_template(self):
        seed = 777
        t = av1grain.template(seed, [0, 0, 0, 0], 1, 7)
        frame = av1grain.noise(seed, t, 128, 96, overlap=False)
        block = frame[32:64, 32:64]
        found = any(np.array_equal(block, t[oy:oy + 32, ox:ox + 32])
                    for oy in range(9, 41, 2) for ox in range(9, 41, 2))
        self.assertTrue(found)

    def test_ar_offsets_are_the_causal_neighbours(self):
        self.assertEqual(av1grain.offsets(1), [(-1, -1), (-1, 0), (-1, 1), (0, -1)])
        self.assertEqual(len(av1grain.offsets(3)), 24)


class TestShape(unittest.TestCase):

    def test_balanced_grain_has_the_asked_correlation_and_no_lean(self):
        for target in (0.1, 0.25, 0.4):
            coeffs = texture.balanced(target)
            c = texture.correlations(tuple(v / 128 for v in coeffs))
            self.assertAlmostEqual((c["right"] + c["down"]) / 2, target, delta=0.01)
            self.assertAlmostEqual(c["down_right"], c["down_left"], delta=0.01)
            self.assertEqual(coeffs[1], coeffs[3])          # left = up
            self.assertLessEqual(coeffs[0], 0)              # upper-left cancels the lean

    def test_softer_than_the_ceiling_is_drawn_at_the_ceiling(self):
        self.assertEqual(texture.balanced(0.8), texture.balanced(texture.SOFTEST))
        self.assertEqual(texture.balanced(0.0), (0, 0, 0, 0))
        self.assertEqual(texture.balanced(-0.2), (0, 0, 0, 0))

    def test_levels_round_to_the_nearest_pool(self):
        self.assertEqual(texture.level(0.37), 0.35)
        self.assertEqual(texture.level(0.9), texture.SOFTEST)
        self.assertEqual(texture.level(-1), 0.0)

    def test_every_level_has_a_pool_of_distinct_seeds(self):
        pools = texture.seed_pools()
        self.assertEqual(set(pools), set(texture.LEVELS))
        for seeds in pools.values():
            self.assertGreaterEqual(len(seeds), 64)
            self.assertEqual(len(set(seeds)), len(seeds))
            self.assertTrue(all(0 < s <= 0xFFFF for s in seeds))   # 0 draws a constant


class TestSeedOrder(unittest.TestCase):

    def test_a_scene_draws_the_pool_shuffled_and_reshuffled_each_pass(self):
        pool = tuple(range(100, 110))
        seeds = texture.scene_seeds(pool, 480, 30)
        self.assertEqual(len(seeds), 30)
        for start in (0, 10, 20):
            self.assertEqual(sorted(seeds[start:start + 10]), list(pool))
        self.assertNotEqual(seeds[:10], seeds[10:20])
        self.assertNotEqual(seeds[:10], list(pool))

    def test_scenes_differ_and_the_same_scene_draws_the_same(self):
        pool = tuple(range(1000))
        self.assertEqual(texture.scene_seeds(pool, 7, 50), texture.scene_seeds(pool, 7, 50))
        self.assertNotEqual(texture.scene_seeds(pool, 7, 50), texture.scene_seeds(pool, 8, 50))

    def test_no_frame_repeats_the_seed_before_it(self):
        pool = (1, 2, 3)
        for first in range(50):
            seeds = texture.scene_seeds(pool, first, 40, previous=2)
            self.assertNotEqual(seeds[0], 2)
            self.assertTrue(all(a != b for a, b in itertools.pairwise(seeds)))


class TestEntries(unittest.TestCase):

    def test_an_entry_becomes_lag_1_with_its_scaling_kept(self):
        out = texture.textured(ENTRY, 0.4, 0.2, 0.1, 12345)
        lines = {line.split()[0]: line.split()[1:] for line in out.body}
        self.assertEqual(lines["p"][:2], ["1", "7"])
        self.assertEqual(lines["p"][2:], ENTRY.body[0].split()[3:])
        self.assertEqual(tuple(map(int, lines["cY"])), texture.balanced(0.4))
        self.assertEqual(tuple(map(int, lines["cCb"])), (*texture.balanced(0.2), 0))
        self.assertEqual(tuple(map(int, lines["cCr"])), (*texture.balanced(0.1), 0))
        self.assertEqual(lines["sY"], ENTRY.body[1].split()[1:])
        self.assertEqual((out.seed + grain.GRAV1SYNTH_SEED_STEP) & 0xFFFF, 12345)

    def test_a_resonant_estimate_draws_stronger_than_lag_1(self):
        charade = grain.Entry(True, 1, (
            "p 3 6 0 11 0 1 128 192 256 128 192 256", "sY 2 0 40 255 40", "sCb 0", "sCr 0",
            "cY 0 0 -4 7 6 1 -2 1 -7 20 -25 -14 1 2 -7 26 -51 53 14 -4 -1 13 -39 65",
            "cCb " + " ".join(["0"] * 25), "cCr " + " ".join(["0"] * 25)))
        self.assertGreater(texture.gain_ratio(charade, "cY", 0.45), 1.5)
        self.assertAlmostEqual(texture.gain_ratio(charade, "cCb", 0.0), 1.0)

    def test_an_entry_without_grain_is_left_alone(self):
        empty = grain.Entry(False, 5, ())
        self.assertIs(texture.textured(empty, 0.4, 0.4, 0.4, 1), empty)

    def test_scaling_multiplies_each_plane(self):
        out, over = texture.scaled(ENTRY, 2.0, 1.0, 0.5)
        lines = {line.split()[0]: line.split()[1:] for line in out.body}
        self.assertFalse(over)
        self.assertEqual(lines["sY"], ["4", "0", "78", "27", "80", "67", "100", "255", "90"])
        self.assertEqual(lines["sCb"], ["2", "0", "56", "255", "68"])
        self.assertEqual(lines["sCr"], ["2", "0", "28", "255", "22"])
        self.assertEqual(lines["p"][3], "11")

    def test_room_above_255_comes_from_the_scaling_shift(self):
        out, over = texture.scaled(ENTRY, 6.0, 1.0, 1.0)       # 50 x 6 = 300
        lines = {line.split()[0]: line.split()[1:] for line in out.body}
        self.assertFalse(over)
        self.assertEqual(lines["p"][3], "10")                   # each point now means twice
        self.assertEqual(lines["sY"][2:4], [str(round(39 * 6 / 2)), "27"])
        self.assertEqual(lines["sCb"], ["2", "0", "28", "255", "34"])

    def test_beyond_shift_8_the_grain_is_cut_short_and_said_so(self):
        out, over = texture.scaled(ENTRY, 60.0, 1.0, 1.0)
        self.assertTrue(over)
        self.assertEqual(out.body[0].split()[4], "8")


class TestSpecLimits(unittest.TestCase):

    def test_one_chroma_plane_off_keeps_points_on_both(self):
        # Cb on and Cr off once made every frame of a film undecodable: 4:2:0 wants
        # points on both chroma planes or on neither.
        out = texture.textured(ENTRY, 0.2, 0.2, 0.2, 5, chroma=(True, False))
        grain.check_entry(out)
        self.assertIn("sCr 2 0 0 255 0", out.body)

    def test_one_chroma_plane_off_keeps_no_points_on_both(self):
        # A scene's curve without chroma points (texture.steady) and Cr off: a 4K
        # film's table once got points on Cr alone and its regrain stopped.
        none = grain.Entry(True, 1, tuple(
            line.split()[0] + " 0" if line.startswith(("sCb", "sCr")) else line
            for line in ENTRY.body))
        for chroma in ((True, False), (False, True), (False, False)):
            out = texture.textured(none, 0.2, 0.2, 0.2, 5, chroma=chroma)
            grain.check_entry(out)
            self.assertIn("sCb 0", out.body)
            self.assertIn("sCr 0", out.body)

    def test_entries_breaking_the_spec_are_refused(self):
        grain.check_entry(ENTRY)
        broken = {
            "one chroma plane": ("sCr 0",),
            "too many points": ("sY 15 " + " ".join(f"{i * 10} 5" for i in range(15)),),
            "points out of order": ("sY 2 50 10 40 10",),
            "a scaling over 255": ("sY 2 0 300 255 10",),
            "a coefficient over 127": ("cY " + " ".join(["200"] * 24),),
            "too few coefficients": ("cCb 1 2 3",),
            "scaling_shift 7": ("p 3 7 0 7 0 1 128 192 256 128 192 256",),
        }
        for what, replacement in broken.items():
            name = replacement[0].split()[0]
            body = tuple(replacement[0] if line.split()[0] == name else line
                         for line in ENTRY.body)
            with self.subTest(what), self.assertRaises(ValueError):
                grain.check_entry(grain.Entry(True, 1, body))


class TestExactSeeds(unittest.TestCase):

    def stream_seeds(self, table: str) -> list[int]:
        seeds = []
        for line in table.splitlines():
            if line.startswith("E "):
                seeds.append(int(line.split()[4]))
        return seeds

    def test_each_frame_gets_its_chosen_seed(self):
        wanted = [100, 900, 300, 50]
        entries = [grain.Entry(True, texture.table_seed(s), ENTRY.body) for s in wanted]
        table = grain.retime(entries, [0, 420000, 840000, 1250000], exact_seeds=True)
        self.assertEqual([(s + grain.GRAV1SYNTH_SEED_STEP) & 0xFFFF
                          for s in self.stream_seeds(table)], wanted)

    def test_frames_whose_seeds_follow_grav1synths_step_share_a_segment(self):
        step = grain.GRAV1SYNTH_SEED_STEP
        entries = [grain.Entry(True, (500 + k * step) & 0xFFFF, ENTRY.body) for k in range(3)]
        table = grain.retime(entries, [0, 420000, 840000], exact_seeds=True)
        self.assertEqual(self.stream_seeds(table), [500])

    def test_without_exact_seeds_runs_keep_their_first_seed(self):
        entries = [grain.Entry(True, s, ENTRY.body) for s in (1, 2, 3)]
        self.assertEqual(self.stream_seeds(grain.retime(entries, [0, 1, 2])), [1])


def planes(y: np.ndarray) -> list[np.ndarray]:
    h, w = y.shape
    flat = np.full((h // 2, w // 2), 512, dtype=np.float32)
    return [y, flat, flat.copy()]


class TestFlatMeasure(unittest.TestCase):
    """Strength and texture of the lost grain, from flat blocks only."""

    def setUp(self):
        rng = np.random.default_rng(1)
        h, w = 256, 256
        base = np.full((h, w), 500.0, dtype=np.float32)
        base[:, 128:] += 200 * rng.random((h, 128))        # busy half: not flat
        base[:64, :128] = 20                               # black: grain clips there
        self.base = base
        self.white = rng.normal(0, 8, (h, w)).astype(np.float32)
        smooth = rng.normal(0, 8, (h + 1, w + 1))
        self.soft = ((smooth[:-1, :-1] + smooth[1:, :-1] + smooth[:-1, 1:] + smooth[1:, 1:])
                     / 2).astype(np.float32)

    def test_flat_blocks_skip_busy_and_black_areas(self):
        blocks = texture.flat_blocks(self.base)
        self.assertTrue(blocks)
        for y, x in blocks:
            self.assertLess(x, 128)
            self.assertGreaterEqual(y, 64)

    def test_strength_factor_is_the_ratio_of_grain_amplitudes(self):
        blocks = texture.flat_blocks(self.base)
        lost = texture.frame_sums(planes(self.base + self.white), planes(self.base), None, blocks)
        added = texture.frame_sums(None, planes(self.base), planes(self.base + self.white / 2),
                                   blocks)
        lost.added, lost.added_count = added.added, added.added_count
        self.assertAlmostEqual(present(lost.factor(0)), 2.0, delta=0.1)
        # per pixel: a second pass over twice the frames gives the same factor
        twice = texture.Sums.empty()
        twice.add(added)
        twice.add(added)
        lost.added, lost.added_count = twice.added, twice.added_count
        self.assertAlmostEqual(present(lost.factor(0)), 2.0, delta=0.1)
        self.assertIsNone(lost.factor(1))       # no chroma grain synthesised

    def test_correlation_tells_soft_grain_from_white(self):
        blocks = texture.flat_blocks(self.base)
        white = texture.frame_sums(planes(self.base + self.white), planes(self.base), None, blocks)
        soft = texture.frame_sums(planes(self.base + self.soft), planes(self.base), None, blocks)
        self.assertAlmostEqual(present(white.correlation(0)), 0.0, delta=0.05)
        self.assertAlmostEqual(present(soft.correlation(0)), 0.5, delta=0.05)

    def test_a_block_the_encode_shifted_or_tilted_lost_no_grain(self):
        blocks = texture.flat_blocks(self.base)
        _, x = np.mgrid[0:256, 0:256].astype(np.float32)
        shifted = self.base.copy()
        for n, (by, bx) in enumerate(blocks):
            # each block a little brighter or darker, some tilted: not grain
            shifted[by:by + 32, bx:bx + 32] += (n % 5 - 2) + 0.05 * (x[:32, :32] - 16) * (n % 2)
        offset = texture.frame_sums(planes(shifted), planes(self.base), None, blocks)
        self.assertAlmostEqual(present(offset.rms(0)), 0.0, delta=0.01)
        # with grain on top, the grain alone is measured
        both = texture.frame_sums(planes(shifted + self.white), planes(self.base), None, blocks)
        alone = texture.frame_sums(planes(self.base + self.white), planes(self.base), None, blocks)
        self.assertAlmostEqual(present(both.rms(0)), present(alone.rms(0)), places=3)
        self.assertAlmostEqual(present(both.correlation(0)), present(alone.correlation(0)),
                               places=3)

    def test_sums_add_up(self):
        a = texture.Sums([1, 1, 1], [1.0] * 3, [2.0] * 3, [0.0] * 3, [0.0] * 3, [0.0] * 3, 2)
        a.add(texture.Sums([1, 1, 1], [3.0] * 3, [1.0] * 3, [0.0] * 3, [0.0] * 3, [0.0] * 3, 3))
        self.assertEqual((a.count, a.lost, a.added, a.frames), ([2] * 3, [4.0] * 3, [3.0] * 3, 5))


def present(value):
    if value is None:
        raise AssertionError("expected a value")
    return value


class TestFlatAndAligned(unittest.TestCase):

    def test_a_gradient_is_flat_but_texture_is_not(self):
        y, x = np.mgrid[0:256, 0:256].astype(np.float32)
        ramp = 300 + y + 0.5 * x                           # a gentle gradient everywhere
        self.assertEqual(len(texture.flat_blocks(ramp)), 64)   # all flat once planes are fitted
        busy = ramp + 60 * np.random.default_rng(2).standard_normal((256, 256))
        self.assertEqual(texture.flat_blocks(busy.astype(np.float32)), [])

    def test_frames_one_off_are_told_from_frames_in_place(self):
        rng = np.random.default_rng(4)
        scene = rng.normal(500, 80, (64, 400)).astype(np.float32)
        frames = [texture.low_pass(np.roll(scene, 8 * n, axis=1)[:, :256]) for n in range(6)]
        self.assertTrue(texture.aligned(frames[1:5], frames[1:5]))
        self.assertFalse(texture.aligned(frames[1:5], frames[2:6]))
        self.assertFalse(texture.aligned(frames[1:5], frames[0:4]))
        still = [frames[0]] * 4
        self.assertTrue(texture.aligned(still, still))
        self.assertTrue(texture.aligned(frames[:2], frames[1:3]))      # too short to tell

    def test_lag1_tables_always_carry_four_and_five_coefficients(self):
        # av1-grain's parser wants 2 lag (lag + 1) luma and one more chroma, even when
        # luma has no grain; grav1synth drops the luma term from the stream then.
        no_luma = grain.Entry(True, 1, tuple("sY 0" if line.startswith("sY") else line
                                             for line in ENTRY.body))
        body = {line.split()[0]: line.split()[1:] for line in
                texture.textured(no_luma, 0.3, 0.3, 0.3, 9).body}
        self.assertEqual((len(body["cY"]), len(body["cCb"]), len(body["cCr"])), (4, 5, 5))


class TestStepWindows(unittest.TestCase):
    """Few keyframes: windows run to the next keyframe, every step-th frame measured."""

    keys = (0, 577, 1154, 1731, 2308, 2885, 3462, 4039, 4616)

    def test_scarce_keyframes_fill_the_budget_with_stepped_windows(self):
        windows = scenegrain.plan_windows([0], self.keys, 5193, 2000, 4)
        self.assertEqual(len(windows), 9)
        self.assertTrue(all(w.step == 3 and w.start == w.keyframe + 1 for w in windows))
        self.assertGreaterEqual(sum(w.frames for w in windows), 1700)
        self.assertLessEqual(max(w.start + w.frames * w.step for w in windows), 5193)

    def test_a_budget_beyond_the_film_measures_every_frame(self):
        windows = scenegrain.plan_windows([0], self.keys, 5193, 9000, 4)
        self.assertEqual(sum(w.frames for w in windows), 5193 - 9)
        self.assertTrue(all(w.step == 1 for w in windows))

    def test_plenty_of_keyframes_keep_short_windows(self):
        windows = scenegrain.plan_windows([0, 100], list(range(0, 2000, 24)), 2000, 40, 4)
        self.assertTrue(all(w.step == 1 and w.frames <= 4 for w in windows))

    def test_the_log_tells_stepped_windows_from_short_ones(self):
        short = scenegrain.plan_windows([0, 100], list(range(0, 2000, 24)), 2000, 40, 4)
        self.assertEqual("measuring 11 short stretches in 2 of 2 scenes",
                         scenegrain.describe_windows(short, 2))
        stepped = scenegrain.plan_windows([0], self.keys, 5193, 2000, 4)
        self.assertIn("measuring 9 stretches in 1 of 1 scenes, 1 frame in 3 up to the next "
                      "keyframe", scenegrain.describe_windows(stepped, 1))

    def test_stepped_windows_select_every_step_and_get_longer_to_finish(self):
        window = scenegrain.Window(0, 577, 578, 192, 3)
        times = [i / 24 for i in range(1200)]
        argv = scenegrain.pair_command(
            make_chain(), window, (Path("/s.mkv"), True, "", times, 0.0, 3.0),
            (Path("/b.mkv"), False, "", times, 0.0, 0.0))
        joined = " ".join(argv)
        self.assertIn("trim=end_frame=576", joined)
        self.assertIn("select=not(mod(n\\,3))", joined)
        self.assertEqual(scenegrain.window_timeout(window), scenegrain.WINDOW_TIMEOUT * 36)
        self.assertEqual(scenegrain.window_timeout(scenegrain.Window(0, 0, 1, 4)),
                         scenegrain.WINDOW_TIMEOUT)


class TestWindowLayout(unittest.TestCase):

    def test_short_windows_take_a_core_each(self):
        plan = scenegrain.layout(make_chain(), [scenegrain.Window(0, 0, 1, 4)])
        self.assertEqual((plan.prefix, plan.threads), (("ffmpeg",), 1))

    def test_long_windows_go_to_the_big_cores_two_at_a_time(self):
        chain = Toolchain(ffmpeg="ffmpeg", ffprobe="ffprobe", av1an="", svtav1encapp="",
                          grav1synth="", mkvmerge="", big_cores="4,5,6,7")
        long = [scenegrain.Window(0, 0, 1, 192, 3)]
        plan = scenegrain.layout(chain, long)
        self.assertEqual(plan, scenegrain.Layout(("taskset", "-c", "4,5,6,7", "ffmpeg"), 2, 2))
        times = [i / 24 for i in range(1200)]
        argv = scenegrain.pair_command(chain, long[0], (Path("/s"), True, "", times, 0.0, 3.0),
                                       (Path("/b"), False, "", times, 0.0, 0.0), plan=plan)
        self.assertEqual(argv[:4], ["taskset", "-c", "4,5,6,7", "ffmpeg"])
        self.assertEqual(argv.count("-threads"), 2)
        self.assertEqual(argv[argv.index("-threads") + 1], "2")
        # without big and little cores, long windows keep a core each
        self.assertEqual(scenegrain.layout(make_chain(), long).prefix, ("ffmpeg",))


class TestPairs(unittest.TestCase):

    def test_a_side_by_side_frame_splits_into_its_two_pictures(self):
        width, height = 6, 4
        left_y = np.arange(24).reshape(4, 6)
        right_y = 100 + left_y
        u = np.arange(12).reshape(2, 6)        # chroma of both, side by side
        v = 50 + u
        frame = np.concatenate([np.hstack([left_y, right_y]).ravel(), u.ravel(), v.ravel()])
        first, second = scenegrain._planes(frame, width, height)
        self.assertTrue(np.array_equal(first[0], left_y))
        self.assertTrue(np.array_equal(second[0], right_y))
        self.assertTrue(np.array_equal(first[1], u[:, :3]))
        self.assertTrue(np.array_equal(second[2], v[:, 3:]))

    def test_the_pair_is_decoded_side_by_side_without_the_encodes_grain(self):
        times = [i / 24 for i in range(48)]
        window = scenegrain.Window(0, 24, 25, 4)
        argv = scenegrain.pair_command(
            make_chain(), window,
            (Path("/s.mkv"), True, "bwdif", times, 0.0, scenegrain.SOURCE_SEEK),
            (Path("/b.mkv"), False, "", times, 0.0, 0.0))
        joined = " ".join(argv)
        self.assertIn("hstack=inputs=2", joined)
        self.assertIn("-f rawvideo -pix_fmt yuv420p10le -", joined)
        self.assertIn("setpts=N", joined)
        self.assertIn("crop=trunc(iw/2)*2:trunc(ih/2)*2", joined)
        self.assertIn("-fps_mode passthrough -f rawvideo", joined)
        self.assertIn("bwdif", joined)
        second_input = argv.index("/b.mkv")
        self.assertIn("film_grain", argv[argv.index("/s.mkv"):second_input])


class TestShapeByBrightness(unittest.TestCase):
    """Luma's scaling curve corrected at each brightness, not only in level."""

    def sums(self, levels: dict[int, tuple[float, float, int]]) -> texture.Sums:
        """{10-bit brightness: (lost, added, blocks)}, energies a pixel."""
        out = texture.Sums.empty()
        for at, (lost, added, blocks) in levels.items():
            pixels = blocks * texture.BLOCK ** 2
            out.by_level[:, at * texture.LUMA_BINS // 1024] += (
                lost * pixels, pixels, added * pixels, pixels)
        return out

    def at(self, shape, level: int) -> float:
        return float(shape[level * texture.LUMA_BINS // 1024])

    def test_shadows_too_strong_are_weakened_and_the_rest_left(self):
        shape = self.sums({100: (4.0, 8.0, 50_000), 600: (16.0, 16.0, 50_000)}).shape()
        self.assertAlmostEqual(self.at(shape, 100), 0.5 ** 0.5, places=2)
        self.assertAlmostEqual(self.at(shape, 600), 1.0, places=2)
        self.assertAlmostEqual(self.at(shape, 900), 1.0, places=2)     # nothing measured

    def test_a_few_blocks_bend_little(self):
        few = self.at(self.sums({100: (4.0, 8.0, 4)}).shape(), 100)
        many = self.at(self.sums({100: (4.0, 8.0, 4000)}).shape(), 100)
        self.assertGreater(few, 0.95)
        self.assertLess(many, 0.75)

    def test_a_scene_bends_around_the_films_shape(self):
        film = self.sums({100: (4.0, 8.0, 50_000)}).shape()
        unmeasured = texture.Sums.empty().shape(film)
        np.testing.assert_allclose(unmeasured, film)
        scene = self.sums({100: (8.0, 8.0, 50_000)}).shape(film)
        self.assertAlmostEqual(self.at(scene, 100), 1.0, places=2)

    def test_near_black_without_grain_leaves_the_grainy_levels_beside_it(self):
        # JFK at Rice: almost half its flat blocks lie just above black and lost next
        # to nothing, and the grain is all in the levels right above them. Smoothed
        # over both, the correction took a tenth of the grain away.
        levels = {80: (3.5, 14.0, 9000), 112: (49.0, 40.0, 10_000), 144: (72.0, 56.0, 800)}
        shape = self.sums(levels).shape()
        got = sum(added * blocks * self.at(shape, at) ** 2
                  for at, (_, added, blocks) in levels.items())
        want = sum(lost * blocks for lost, _, blocks in levels.values())
        self.assertAlmostEqual((got / want) ** 0.5, 1.0, delta=0.01)
        for at, (lost, added, _) in levels.items():
            self.assertAlmostEqual(self.at(shape, at) * (added / lost) ** 0.5, 1.0, delta=0.3)
        self.assertAlmostEqual(self.at(shape, 112) * (40 / 49) ** 0.5, 1.0, delta=0.03)

    def test_the_total_is_matched_to_what_the_scene_lost(self):
        film = self.sums({100: (4.0, 8.0, 50_000)}).shape()
        levels = {72: (2.0, 9.0, 3000), 88: (30.0, 20.0, 3000), 104: (12.0, 25.0, 3000)}
        shape = self.sums(levels).shape(film)
        got = sum(added * self.at(shape, at) ** 2 for at, (_, added, _) in levels.items())
        self.assertAlmostEqual((got / 44.0) ** 0.5, 1.0, delta=0.02)

    def test_a_few_blocks_do_not_move_the_total(self):
        shape = self.sums({100: (40.0, 8.0, 2)}).shape()
        self.assertLess(abs(self.at(shape, 900) - 1), 0.1)

    def test_a_bin_past_the_limit_does_not_raise_the_others(self):
        shape = self.sums({100: (900.0, 1.0, 5000), 600: (16.0, 16.0, 50_000)}).shape()
        self.assertAlmostEqual(self.at(shape, 100), texture.SHAPE_LIMIT, delta=0.05)
        self.assertAlmostEqual(self.at(shape, 600), 1.0, delta=0.02)

    def test_grain_drawn_as_nothing_does_not_run_away(self):
        shape = self.sums({100: (4.0, 1e-6, 50_000), 300: (4.0, 0.0, 50_000)}).shape()
        self.assertLessEqual(shape.max(), texture.SHAPE_LIMIT)
        self.assertTrue(np.isfinite(shape).all())

    def test_bins_take_each_block_by_its_brightness(self):
        base = np.full((64, 64), 100.0, np.float32)
        base[:, 32:] = 600.0
        rng = np.random.default_rng(1)
        grainy = base + rng.normal(0, 4, base.shape).astype(np.float32)
        half = np.full((32, 32), 512.0, np.float32)
        blocks = [(y, x) for y in (0, 32) for x in (0, 32)]
        lost = texture.frame_sums([grainy, half, half], [base, half, half], None, blocks)
        self.assertEqual(sorted(np.flatnonzero(lost.by_level[1])), 
                         [at * texture.LUMA_BINS // 1024 for at in (100, 600)])
        self.assertAlmostEqual(lost.by_level[0].sum(), lost.lost[0], delta=1)
        self.assertEqual(lost.by_level[1].sum(), lost.count[0])
        self.assertEqual(lost.by_level[2:].sum(), 0)
        added = texture.frame_sums(None, [base, half, half], [grainy, half, half], blocks)
        np.testing.assert_allclose(added.by_level[2:], lost.by_level[:2])

    def test_a_curve_left_alone_keeps_its_points(self):
        points = [0.0, 30.0, 27.0, 39.0, 67.0, 80.0, 255.0, 60.0]
        self.assertEqual(texture.bent(points, np.ones(texture.LUMA_BINS)), points)
        self.assertEqual(texture.bent([], np.ones(texture.LUMA_BINS)), [])

    def test_a_bent_curve_follows_its_shape_within_av1s_points(self):
        shape = 1 + 0.5 * np.sin(texture.BIN_CENTRES / 120)
        points = texture.bent([0.0, 40.0, 255.0, 120.0], shape)
        x, y = np.array(points[0::2]), np.array(points[1::2])
        self.assertLessEqual(len(x), texture.MOST_LUMA_POINTS)
        self.assertTrue((np.diff(x) > 0).all())
        at = np.arange(4, 252)
        want = np.interp(at, [0, 255], [40, 120]) * np.interp(at, texture.BIN_CENTRES / 4, shape)
        self.assertLess(np.abs(np.interp(at, x, y) / want - 1).max(), 0.08)

    def test_a_bent_entry_is_valid_and_keeps_its_chroma(self):
        shape = 1 + 0.9 * np.sin(texture.BIN_CENTRES / 60)
        out, _ = texture.scaled(ENTRY, 1.0, 1.0, 1.0, shape)
        grain.check_entry(out)
        self.assertNotEqual(out.body[1], ENTRY.body[1])
        self.assertEqual([x for x in out.body if x.startswith(("sC", "c"))],
                         [x for x in ENTRY.body if x.startswith(("sC", "c"))])


def with_luma(entry: grain.Entry, points: str, shift: int = 11, seed: int | None = None
              ) -> grain.Entry:
    body = []
    for line in entry.body:
        fields = line.split()
        if fields[0] == "p":
            fields[4] = str(shift)
            line = " ".join(fields)
        elif fields[0] == "sY":
            line = "sY " + points
        body.append(line)
    return grain.Entry(True, entry.seed if seed is None else seed, tuple(body))


def luma_at(entry: grain.Entry, level: float) -> float:
    """Scaling at an 8-bit level, in units of scaling_shift 11."""
    fields = {line.split()[0]: line.split()[1:] for line in entry.body}
    count = int(fields["sY"][0])
    values = [float(v) for v in fields["sY"][1:1 + 2 * count]]
    return float(np.interp(level, values[0::2], values[1::2])) * 2 ** (11 - int(fields["p"][3]))


class TestSteadyScenes(unittest.TestCase):
    """A scene's frames share one set of scaling curves: the median of its frames'."""

    def test_a_jump_within_a_scene_takes_the_median(self):
        # The dark red scene: a few frames estimated ten times as strong as the rest.
        strong = [with_luma(ENTRY, "2 0 130 255 130", seed=i) for i in range(3)]
        weak = [with_luma(ENTRY, f"2 0 {v} 255 {v}", seed=10 + i)
                for i, v in enumerate((12, 25, 24, 26))]
        out = texture.steady(strong + weak)
        self.assertEqual(len({entry.body for entry in out}), 1)
        self.assertEqual([entry.seed for entry in out], [0, 1, 2, 10, 11, 12, 13])
        self.assertAlmostEqual(luma_at(out[0], 100), 26, delta=0.5)
        grain.check_entry(out[0])

    def test_the_curve_keeps_its_shape_over_brightness(self):
        # Grain that rises in the shadows stays so: the median is per brightness.
        frames = [with_luma(ENTRY, f"3 0 {80 + i} 60 {40 + i} 255 {20 + i}") for i in range(5)]
        out = texture.steady(frames)[0]
        for level, want in ((0, 82), (60, 42), (255, 22)):
            self.assertAlmostEqual(luma_at(out, level), want, delta=0.6)

    def test_scaling_shifts_are_compared_alike(self):
        # 40 at shift 10 is 80 at shift 11, and peaks past 255 lower the shift.
        frames = [with_luma(ENTRY, "2 0 40 255 40", shift=10)] * 3 + [
            with_luma(ENTRY, "2 0 10 255 10")]
        self.assertAlmostEqual(luma_at(texture.steady(frames)[0], 128), 80, delta=1)
        loud = [with_luma(ENTRY, "2 0 200 255 200", shift=10)] * 3
        out = texture.steady(loud)[0]
        self.assertEqual(out.body[0].split()[4], "10")
        self.assertAlmostEqual(luma_at(out, 128), 400, delta=2)
        grain.check_entry(out)

    def test_a_short_run_without_grain_takes_the_scenes(self):
        off = grain.Entry(False, 5, ())
        out = texture.steady([ENTRY, off, ENTRY])
        self.assertTrue(all(entry.apply for entry in out))
        self.assertEqual(out[1].seed, 5)
        self.assertTrue(all(entry.apply for entry in texture.steady([off, ENTRY, off])))

    def test_a_long_run_without_grain_keeps_none(self):
        # An opening that starts on titles: no grain there, grain once the picture comes.
        off = grain.Entry(False, 5, ())
        gap = texture.SHORTEST_GAP
        out = texture.steady([off] * gap + [ENTRY] * 10 + [off] * (gap - 1) + [ENTRY])
        self.assertEqual([entry.apply for entry in out],
                         [False] * gap + [True] * (10 + gap - 1 + 1))
        self.assertEqual(out[0], off)
        self.assertEqual(texture.steady([off, off]), [off, off])

    def test_a_chroma_plane_with_a_zero_median_keeps_zero_points(self):
        # Cb without points in most frames, Cr with them: both keep points in 4:2:0.
        no_cb = grain.Entry(True, 1, tuple("sCb 0" if line.startswith("sCb") else line
                                           for line in ENTRY.body))
        out = texture.steady([no_cb, no_cb, ENTRY])[0]
        lines = {line.split()[0]: line for line in out.body}
        self.assertEqual(lines["sCb"], "sCb 2 0 0 255 0")
        self.assertEqual(lines["sCr"].split()[1], "2")
        grain.check_entry(out)
        neither = grain.Entry(True, 1, tuple(
            line.split()[0] + " 0" if line.startswith(("sCb", "sCr")) else line
            for line in ENTRY.body))
        out = texture.steady([neither])[0]
        self.assertIn("sCb 0", out.body)
        self.assertIn("sCr 0", out.body)

    def test_each_scene_is_its_own(self):
        strong = with_luma(ENTRY, "2 0 130 255 130")
        weak = with_luma(ENTRY, "2 0 20 255 20")
        out = scenegrain.steady_scenes([strong, strong, weak, weak, weak, strong], [0, 2])
        self.assertEqual([round(luma_at(entry, 128)) for entry in out],
                         [130, 130, 20, 20, 20, 20])


class TestLag1Calibration(unittest.TestCase):
    """apply_lag1: texture from the source's grain, then strength in the same blocks."""

    def sums(self, frames: int, lost: float, added: float, corr: float) -> texture.Sums:
        n = 10_000 * frames
        return texture.Sums([n] * 3, [lost * n] * 3, [added * n] * 3, [corr * lost * n] * 3,
                            [corr * lost * n] * 3, [0.0] * 3, frames, [n] * 3)

    def run_lag1(self, lost, added, cfg=None, entries=None):
        cfg = cfg or config.Config()
        stream = scenegrain.Stream([i * 416_666 for i in range(48)], [i / 24 for i in range(48)],
                                   [0, 12, 24, 36])
        windows = [scenegrain.Window(0, 0, 1, 4), scenegrain.Window(1, 24, 25, 4)]
        written: dict[str, str] = {}

        def keep_table(video, table, chain, output):
            written[table.name] = table.read_text(encoding="utf-8")
            return output

        passes = [(lost, windows), (added, windows)]
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(scenegrain.essential, "load",
                                           return_value=entries or [ENTRY] * 48), \
                unittest.mock.patch.object(scenegrain, "read_stream", return_value=stream), \
                unittest.mock.patch.object(scenegrain, "measure_flat",
                                           side_effect=passes) as measured, \
                unittest.mock.patch.object(scenegrain.grain, "apply_table",
                                           side_effect=keep_table):
            work = Path(tmp)
            result = scenegrain.apply(make_info(), work / "base.mkv", work / "t.tbl", [0, 24],
                                      make_chain(), cfg, work, "")
            path = work / grain.CALIBRATION_FILE
            notes = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return result, written, notes, measured

    def test_the_table_is_shaped_seeded_and_scaled(self):
        cfg = config.Config()
        lost = {0: self.sums(8, 16.0, 0.0, 0.3), 1: self.sums(8, 64.0, 0.0, 0.3)}
        added = {0: self.sums(8, 0.0, 4.0, 0.0), 1: self.sums(8, 0.0, 4.0, 0.0)}
        result, written, notes, measured = self.run_lag1(lost, added, cfg)
        self.assertTrue(result.keep)
        final = grain.parse_entries(written["grain.tbl"])
        first = grain.parse_entries(written["grain_uncalibrated.tbl"])
        self.assertEqual(len(first), 48)                    # a segment per frame
        self.assertTrue(all(e.body[0].startswith("p 1 7") for e in final))
        self.assertIn("cY " + " ".join(map(str, texture.balanced(0.3))), final[0].body)
        # the uncalibrated table keeps the estimate's strength for its own filter
        ratio = texture.gain_ratio(ENTRY, "cY", 0.3)
        self.assertEqual(int(first[0].body[1].split()[3]), round(39 * ratio))
        # scene 0 lost 16 against 4 added (x2), scene 1 64 (x4), the film 40 (x3.16):
        # with 8 frames each and a prior of 8, each scene is pulled halfway to the film
        film = (40 / 4) ** 0.5
        prior = 2 * cfg.grain.calibration_window
        for frame, own in ((0, 2.0), (30, 4.0)):
            factor = scenegrain.shrink(own, film, 8, prior)
            want, _ = texture.scaled(first[frame], factor, factor, factor)
            self.assertEqual(final[frame].body[1], want.body[1])
        self.assertAlmostEqual(notes["texture"]["luma"], 0.3, places=3)
        self.assertAlmostEqual(notes["texture"]["lost_rms"][0], 40 ** 0.5, places=2)
        pool = texture.seed_pools()[texture.level(0.3)]
        drawn = [(e.seed + grain.GRAV1SYNTH_SEED_STEP) & 0xFFFF for e in first]
        self.assertEqual(drawn[:24], texture.scene_seeds(pool, 0, 24))
        self.assertEqual(drawn[24:], texture.scene_seeds(pool, 24, 24, drawn[23]))
        # the second pass measures the windows the first kept
        self.assertEqual(measured.call_args_list[1].args[1],
                         [scenegrain.Window(0, 0, 1, 4), scenegrain.Window(1, 24, 25, 4)])

    def test_the_curve_is_bent_by_brightness(self):
        # As strong as wanted over all, but twice the energy in the shadows.
        lost = {0: self.sums(8, 8.0, 0.0, 0.3)}
        added = {0: self.sums(8, 0.0, 8.0, 0.0)}
        pixels = 5000 * texture.BLOCK ** 2
        shadows = 112 * texture.LUMA_BINS // 1024       # 28 in 8 bits
        lost[0].by_level[0:2, shadows] = (4.0 * pixels, pixels)
        added[0].by_level[2:4, shadows] = (8.0 * pixels, pixels)
        _, written, notes, _ = self.run_lag1(lost, added)
        first = grain.parse_entries(written["grain_uncalibrated.tbl"])
        final = grain.parse_entries(written["grain.tbl"])

        def strength(entry: grain.Entry, level: int) -> float:
            values = [int(v) for v in entry.body[1].split()[2:]]
            return float(np.interp(level, values[0::2], values[1::2]))

        for frame in (2, 40):               # scene 1 was not measured: the film's shape
            self.assertAlmostEqual(strength(final[frame], 28) / strength(first[frame], 28),
                                   0.5 ** 0.5, delta=0.03)
            self.assertAlmostEqual(strength(final[frame], 200) / strength(first[frame], 200),
                                   1.0, delta=0.02)
        self.assertEqual(len(notes["texture"]["luma_by_level"]), texture.LUMA_BINS)

    def test_an_encode_that_lost_nothing_ends_after_one_pass(self):
        lost = {0: self.sums(8, 0.0, 0.0, 0.0)}
        result, written, notes, measured = self.run_lag1(lost, {})
        self.assertFalse(result.keep)
        self.assertEqual(measured.call_count, 1)
        self.assertEqual(written, {})
        self.assertFalse(notes["keep"])

    def test_weak_lost_grain_is_put_back_weak(self):
        # rms 1.0 (10-bit): once below a 1.5 cutoff, now matched like any other.
        lost = {0: self.sums(8, 1.0, 0.0, 0.3)}
        added = {0: self.sums(8, 0.0, 4.0, 0.0)}
        result, written, notes, _ = self.run_lag1(lost, added)
        self.assertTrue(result.keep)
        self.assertIn("grain.tbl", written)
        self.assertAlmostEqual(notes["film"][0], 0.5, places=3)

    def test_always_keeps_negligible_grain(self):
        cfg = config.Config()
        cfg.grain.mode = "always"
        lost = {0: self.sums(8, 1.0, 0.0, 0.3)}
        added = {0: self.sums(8, 0.0, 1.0, 0.0)}
        result, _, _, _ = self.run_lag1(lost, added, cfg)
        self.assertTrue(result.keep)

    def test_a_black_and_white_film_gets_no_chroma_grain(self):
        lost = {0: self.sums(8, 16.0, 0.0, 0.3)}
        for rms in (0.0, 0.04):            # 0.04: Night of the Living Dead's
            with self.subTest(rms):
                for plane in (1, 2):
                    lost[0].lost[plane] = rms ** 2 * lost[0].count[plane]
                    lost[0].right[plane] = lost[0].down[plane] = 0.0
                added = {0: self.sums(8, 0.0, 4.0, 0.0)}
                _, written, _, _ = self.run_lag1(lost, added)
                body = grain.parse_entries(written["grain.tbl"])[3].body
                self.assertIn("sCb 2 0 0 255 0", body)
                self.assertIn("sCr 2 0 0 255 0", body)
                self.assertTrue(any(line.startswith("sY 4") for line in body))

    def test_weak_chroma_grain_is_put_back(self):
        lost = {0: self.sums(8, 16.0, 0.0, 0.3)}
        lost[0].lost[1] = 1.0 * lost[0].count[1]       # rms 1.0, as Apollo 11's Cr
        lost[0].lost[2] = 0.1 * lost[0].count[2]       # rms 0.3
        added = {0: self.sums(8, 0.0, 4.0, 0.0)}
        _, written, notes, _ = self.run_lag1(lost, added)
        body = grain.parse_entries(written["grain.tbl"])[3].body
        self.assertNotIn("sCb 2 0 0 255 0", body)
        self.assertIn("sCr 2 0 0 255 0", body)
        self.assertAlmostEqual(notes["film"][1], 0.5, places=3)

    def test_no_flat_areas_falls_back_to_the_estimates_texture(self):
        with unittest.mock.patch.object(scenegrain, "apply_estimate",
                                        return_value=scenegrain.Result(True, None, None)) as old:
            self.run_lag1({}, {})
        old.assert_called_once()

    def test_grain_that_cannot_be_decoded_is_an_error(self):
        lost = {0: self.sums(8, 16.0, 0.0, 0.3)}
        with self.assertRaisesRegex(Exception, "could be decoded"):
            self.run_lag1(lost, {})

    def test_without_calibration_the_estimates_strength_is_kept(self):
        cfg = config.Config()
        cfg.grain.calibrate = False
        lost = {0: self.sums(8, 16.0, 0.0, 0.3)}
        _, written, _, measured = self.run_lag1(lost, {}, cfg)
        self.assertEqual(measured.call_count, 1)
        first = grain.parse_entries(written["grain_uncalibrated.tbl"])
        ratio = texture.gain_ratio(ENTRY, "cY", 0.3)
        self.assertEqual(int(first[0].body[1].split()[3]), round(39 * ratio))

    def test_estimate_texture_takes_the_old_path(self):
        cfg = config.Config()
        cfg.grain.texture = "estimate"
        with unittest.mock.patch.object(scenegrain, "apply_lag1") as lag1, \
                unittest.mock.patch.object(scenegrain.essential, "load",
                                           side_effect=RuntimeError("old path")), \
                self.assertRaisesRegex(RuntimeError, "old path"):
            scenegrain.apply(make_info(), Path("/b"), Path("/t"), [0], make_chain(), cfg,
                             Path("/w"), "")
        lag1.assert_not_called()

    def test_the_texture_setting_is_checked(self):
        cfg = config.Config()
        cfg.grain.texture = "lag3"
        with self.assertRaisesRegex(config.ConfigError, "grain.texture"):
            config.validate(cfg)


class TestMeasureFlatChildren(unittest.TestCase):
    """measure_flat decodes in software after a window hangs, and only then."""

    def run_windows(self, child_code: str, timeout: float) -> tuple[list[bool], list[str]]:
        """Two windows, one at a time, each running `child_code` in place of ffmpeg:
        whether each was built to decode in software, and the warnings logged."""
        stream = scenegrain.Stream([0, 416_666], [0.0, 1 / 24], [0])
        windows = [scenegrain.Window(0, 0, 0, 1), scenegrain.Window(0, 0, 1, 1)]
        built: list[bool] = []

        def command(*args, software=False, plan=None):
            built.append(software)
            return [sys.executable, "-c", child_code]

        with unittest.mock.patch.object(scenegrain.essential, "start_time", return_value=0.0), \
                unittest.mock.patch.object(scenegrain, "pair_command", side_effect=command), \
                unittest.mock.patch.object(scenegrain, "window_timeout", return_value=timeout), \
                unittest.mock.patch.object(
                    scenegrain.verify, "with_fallback",
                    side_effect=lambda chain, decodes, attempt, stopping: attempt()), \
                unittest.mock.patch.object(scenegrain, "layout",
                                           return_value=scenegrain.Layout(("ffmpeg",), 1, 1)), \
                self.assertLogs("autotranscode", level="DEBUG") as logs:
            scenegrain.measure_flat(make_chain(), windows, stream, Path("/base.mkv"), (64, 64),
                                    grainy=Path("/grainy.mkv"), processes=1)
        return built, [r.getMessage() for r in logs.records if r.levelname == "WARNING"]

    def test_a_window_killed_by_its_timer_turns_software_on(self):
        built, warnings = self.run_windows("import time; time.sleep(30)", 0.3)
        self.assertEqual(built, [False, True])
        self.assertEqual(len(warnings), 1)
        self.assertIn("got stuck", warnings[0])

    def test_a_window_killed_by_anything_else_is_not_a_hang(self):
        # As a Ctrl-C or children.stop kills it: by a signal, before its timeout.
        built, warnings = self.run_windows(
            "import os, signal; os.kill(os.getpid(), signal.SIGKILL)", 30.0)
        self.assertEqual(built, [False, False])
        self.assertEqual(warnings, [])

    def test_a_failure_the_timer_fires_on_late_is_not_a_hang(self):
        # The child fails on its own; the timer fires between its exit and the cancel.
        class Late:
            def __init__(self, interval, function):
                self.function = function

            def start(self):
                pass

            def cancel(self):
                self.function()

        with unittest.mock.patch.object(scenegrain.threading, "Timer", Late):
            built, warnings = self.run_windows("import sys; sys.exit(1)", 30.0)
        self.assertEqual(built, [False, False])
        self.assertEqual(warnings, [])

    def test_a_stop_is_not_a_hang(self):
        # The child is still running when the stop kills it.
        stopped = threading.Event()

        class Stopping(scenegrain.Children):
            def add(self, *procs):
                super().add(*procs)
                self.stop()
                stopped.set()

        with unittest.mock.patch.object(scenegrain, "Children", Stopping):
            built, warnings = self.run_windows("import time; time.sleep(30)", 30.0)
        self.assertTrue(stopped.is_set())
        self.assertEqual(built, [False, False])   # the second window stops before ffmpeg
        self.assertEqual(warnings, [])


class TestProgress(unittest.TestCase):
    def lines(self, total: int) -> list[str]:
        with self.assertLogs("autotranscode", level="INFO") as logs:
            for finished in range(1, total + 1):
                scenegrain.log_progress("matching new grain to the source", finished, total)
        return [r.getMessage().strip() for r in logs.records]

    def test_every_tenth_once_ending_at_100(self):
        self.assertEqual(self.lines(13), [f"matching new grain to the source: {p}%"
                                          for p in range(10, 101, 10)])
        self.assertEqual(self.lines(98), [f"matching new grain to the source: {p}%"
                                          for p in range(10, 101, 10)])

    def test_fewer_windows_than_tenths(self):
        self.assertEqual(self.lines(3), [f"matching new grain to the source: {p}%"
                                         for p in (30, 60, 100)])


if __name__ == "__main__":
    unittest.main()
