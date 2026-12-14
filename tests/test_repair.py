"""`autotranscode repair`: encodes whose sound was written ahead of their picture."""

from __future__ import annotations

import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from autotranscode import config, regrain, repair
from autotranscode.state import Ledger, Record
from autotranscode.tools import Toolchain

CHAIN = Toolchain(ffmpeg="ffmpeg", ffprobe="ffprobe", av1an="av1an",
                  svtav1encapp="SvtAv1EncApp", grav1synth="grav1synth", mkvmerge="mkvmerge")

TRACKS = [regrain.Track(0, "video", "av1", False, flags=("default",)),
          regrain.Track(1, "audio", "ac3", False, flags=("default",)),
          regrain.Track(2, "audio", "ac3", False),
          regrain.Track(3, "subtitle", "subrip", False),
          regrain.Track(4, "attachment", "", False)]


def packet(index: int, at: float, size: int = 100) -> str:
    return f"stream_index={index}|dts_time={at:.6f}|size={size}"


class TestMeasure(unittest.TestCase):
    def test_sound_written_ahead_is_measured_and_its_stretches_counted(self):
        # As the mux wrote one film: while the subtitles were quiet, the sound ran
        # on ahead of the picture, then fell back into step when one came.
        lines = [packet(1, 0.0), packet(0, 0.0),
                 *(packet(1, t / 10) for t in range(1, 300)),   # 30 s of sound first
                 packet(0, 0.04), packet(0, 0.08),
                 packet(3, 31.0), packet(1, 30.0), packet(0, 29.9),   # in step again
                 *(packet(1, 30 + t / 10) for t in range(1, 100)),
                 packet(0, 30.0)]
        found = repair.measure(lines, film=0, audio={1, 2})
        self.assertAlmostEqual(found.lead, 29.9 - 0.04, places=6)
        self.assertEqual(found.places, 2)
        self.assertFalse(found.in_step)
        self.assertEqual(found.tracks[0], (5, 500, "0.000000", "30.000000"))
        self.assertEqual(found.tracks[3], (1, 100, "31.000000", "31.000000"))

    def test_a_file_in_step_passes(self):
        lines = []
        for n in range(500):
            lines += [packet(0, n * 0.04), packet(1, n * 0.04 + 0.01)]
        found = repair.measure(lines, film=0, audio={1})
        self.assertTrue(found.in_step)
        self.assertEqual(found.places, 0)

    def test_the_sound_of_any_audio_track_counts(self):
        lines = [packet(0, 0.0), packet(2, 10.0), packet(0, 0.04)]
        self.assertAlmostEqual(repair.measure(lines, film=0, audio={1, 2}).lead, 9.96)

    def test_lines_without_a_time_are_counted_but_not_measured(self):
        found = repair.measure(["stream_index=1|dts_time=N/A|size=5", "garbage", packet(0, 0)],
                               film=0, audio={1})
        self.assertEqual(found.tracks[1], (1, 5, "N/A", "N/A"))
        self.assertEqual(found.lead, 0.0)


class TestRemuxCommand(unittest.TestCase):
    def test_each_kind_of_track_is_read_from_an_opening_of_its_own(self):
        argv = repair.remux_command(CHAIN, Path("/lib/F.mkv"), TRACKS, "", Path("/o.part"))
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "-i"],
                         ["/lib/F.mkv"] * 3)
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "-map"],
                         ["0:0", "1:1", "1:2", "2:3", "2:4"])
        self.assertIn("-copyts", argv)
        self.assertEqual(argv[argv.index("-map_chapters") + 1], "0")
        self.assertEqual(argv[argv.index("-map_metadata") + 1], "0")
        self.assertEqual(argv[-3:], ["-f", "matroska", "/o.part"])

    def test_every_tracks_dispositions_are_set(self):
        # Left to itself, ffmpeg marked the first subtitle track default.
        argv = repair.remux_command(CHAIN, Path("/F.mkv"), TRACKS, "", Path("/o.part"))
        self.assertEqual([argv[argv.index(f"-disposition:{n}") + 1] for n in range(5)],
                         ["default", "default", "0", "0", "0"])

    def test_the_picture_keeps_its_shape(self):
        found = [regrain.Track(0, "audio", "opus", False), regrain.Track(1, "video", "av1", False)]
        argv = repair.remux_command(CHAIN, Path("/F.mkv"), found, "4:3", Path("/o.part"))
        self.assertEqual(argv[argv.index("-aspect:1") + 1], "4:3")


class TestRepairOne(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = config.Config()
        self.cfg.paths.work_dir = str(self.root / "work")
        self.cfg.paths.state_file = str(self.root / "state.json")
        self.cfg.staging.enabled = False
        self.film = self.root / "lib" / "Film.av1.mkv"
        self.film.parent.mkdir()
        self.film.write_bytes(b"old")
        os.chmod(self.film, 0o664)
        os.utime(self.film, (1_000_000_000, 1_000_000_000))
        self.ledger = Ledger(self.cfg.state_path)
        self.ledger.record(Path("/src/Film.mkv"),
                           Record("/src/Film.mkv", "done", output=str(self.film), output_bytes=3))
        self.bad = repair.Scan(108.0, 57, {0: (1, 1, "0", "0")})
        self.good = repair.Scan(0.0, 0, {0: (1, 1, "0", "0")})

    def _repair(self, scans, *, write=b"new!", check_only=False, meanwhile=None):
        def fake_run(argv, **_kwargs):
            Path(argv[-1]).write_bytes(write)
            if meanwhile:
                meanwhile()
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(regrain, "video_details", return_value=([], "")), \
                unittest.mock.patch.object(repair, "scan", side_effect=scans), \
                unittest.mock.patch.object(repair, "check") as check, \
                unittest.mock.patch.object(repair, "run", side_effect=fake_run), \
                unittest.mock.patch.object(repair, "flush"):
            outcome = repair.repair_one(self.film, CHAIN, self.cfg, self.ledger, check_only)
        return outcome, check

    def test_a_file_in_step_is_left_as_it_is(self):
        outcome, check = self._repair([self.good])
        self.assertTrue(outcome.startswith("fine"))
        check.assert_not_called()
        self.assertEqual(self.film.read_bytes(), b"old")

    def test_check_only_says_so_and_writes_nothing(self):
        outcome, _ = self._repair([self.bad], check_only=True)
        self.assertEqual(outcome, "needs repair: the sound runs up to 108s ahead of the "
                                  "picture in 57 places")
        self.assertEqual(self.film.read_bytes(), b"old")

    def test_a_repaired_file_keeps_its_date_and_mode_and_the_ledger_its_size(self):
        # The date kept, so a library sorted by date added stays as it was.
        outcome, check = self._repair([self.bad])
        self.assertEqual(outcome, "repaired")
        check.assert_called_once()
        self.assertEqual(self.film.read_bytes(), b"new!")
        self.assertEqual(self.film.stat().st_mtime, 1_000_000_000)
        self.assertEqual(self.film.stat().st_mode & 0o777, 0o664)
        self.assertEqual([r.output_bytes for r in Ledger(self.cfg.state_path).records.values()],
                         [4])
        self.assertEqual(list(self.film.parent.iterdir()), [self.film])
        # The mark that kept `clean` off the new file is gone, its folder too.
        self.assertEqual(list((self.root / "work").iterdir()), [])

    def test_the_record_of_a_source_gone_since_is_changed_where_it_is(self):
        # Filed by the source's path and size, which a source deleted since its
        # encode (replace_source) no longer has: recorded again by its path, the
        # film would have had a second record.
        source = self.root / "Gone.mkv"
        source.write_bytes(b"12345")
        self.ledger.record(source, Record(str(source), "done", output=str(self.film)))
        source.unlink()
        before = set(Ledger(self.cfg.state_path).records)
        self._repair([self.bad])
        after = Ledger(self.cfg.state_path).records
        self.assertEqual(set(after), before)
        self.assertEqual({r.output_bytes for r in after.values()}, {4})

    def test_a_file_changed_meanwhile_is_left_as_it_became(self):
        def regrained():
            self.film.write_bytes(b"regrained")
        outcome, _ = self._repair([self.bad], meanwhile=regrained)
        self.assertTrue(outcome.startswith("skipped"))
        self.assertEqual(self.film.read_bytes(), b"regrained")
        self.assertEqual(list(self.film.parent.iterdir()), [self.film])

    def test_a_failed_check_leaves_the_file_and_no_part(self):
        def write(argv, **_kwargs):
            Path(argv[-1]).write_bytes(b"x")
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(regrain, "video_details", return_value=([], "")), \
                unittest.mock.patch.object(repair, "scan", return_value=self.bad), \
                unittest.mock.patch.object(repair, "check", side_effect=ValueError("no")), \
                unittest.mock.patch.object(repair, "run", side_effect=write), \
                self.assertRaises(ValueError):
            repair.repair_one(self.film, CHAIN, self.cfg, self.ledger, False)
        self.assertEqual(self.film.read_bytes(), b"old")
        self.assertEqual(list(self.film.parent.iterdir()), [self.film])

    def test_a_file_without_sound_needs_nothing(self):
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS[:1]):
            outcome = repair.repair_one(self.film, CHAIN, self.cfg, self.ledger, False)
        self.assertTrue(outcome.startswith("fine"))


class TestCheck(unittest.TestCase):
    def test_a_lost_packet_fails_the_check(self):
        before = repair.Scan(108.0, 1, {0: (10, 1000, "0", "9"), 1: (5, 50, "0", "9")})
        after = repair.Scan(0.0, 0, {0: (10, 1000, "0", "9"), 1: (4, 40, "0", "8")})
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(repair, "scan", return_value=after), \
                self.assertRaisesRegex(ValueError, r"track\(s\) \[1\]"):
            repair.check(CHAIN, Path("/old"), Path("/new"), before)

    def test_a_remux_still_out_of_step_fails_the_check(self):
        tracks = {0: (10, 1000, "0", "9")}
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(repair, "scan",
                                           return_value=repair.Scan(50.0, 1, tracks)), \
                self.assertRaisesRegex(ValueError, "still runs"):
            repair.check(CHAIN, Path("/old"), Path("/new"), repair.Scan(99.0, 1, tracks))


class TestTargets(unittest.TestCase):
    def test_folders_give_their_matroska_files_but_not_macos_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            for name in ("a/F.mkv", "G.mkv", "._G.mkv", "G.mkv.part", "notes.nfo"):
                (root / name).write_bytes(b"x")
            ledger = Ledger(root / "state.json")
            found = repair.targets([root], ledger)
        self.assertEqual([path.relative_to(root).as_posix() for path in found],
                         ["G.mkv", "a/F.mkv"])

    def test_no_inputs_means_every_finished_encode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "F.av1.mkv").write_bytes(b"x")
            ledger = Ledger(root / "state.json")
            ledger.record(Path("/src/F.mkv"),
                          Record("/src/F.mkv", "done", output=str(root / "F.av1.mkv")))
            ledger.record(Path("/src/G.mkv"),
                          Record("/src/G.mkv", "done", output=str(root / "gone.mkv")))
            self.assertEqual(repair.targets([], ledger), [(root / "F.av1.mkv").resolve()])


if __name__ == "__main__":
    unittest.main()
