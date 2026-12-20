"""`autotranscode check`: what is wrong with finished encodes, and the sound put back
in step with the picture."""

from __future__ import annotations

import os
import tempfile
import unittest
import unittest.mock
from dataclasses import replace
from pathlib import Path

from autotranscode import check, config, regrain, util
from autotranscode.state import Ledger, Record
from autotranscode.tools import Toolchain

CHAIN = Toolchain(ffmpeg="ffmpeg", ffprobe="ffprobe", av1an="av1an",
                  svtav1encapp="SvtAv1EncApp", grav1synth="grav1synth", mkvmerge="mkvmerge")

TRACKS = [regrain.Track(0, "video", "av1", False, flags=("default",)),
          regrain.Track(1, "audio", "ac3", False, flags=("default",)),
          regrain.Track(2, "audio", "ac3", False),
          regrain.Track(3, "subtitle", "subrip", False),
          regrain.Track(4, "attachment", "", False)]


KINDS = {0: "video", 1: "audio", 2: "audio", 3: "subtitle", 4: "attachment"}

# TRACKS' picture and both sound tracks, a hundred seconds each.
WHOLE = {index: (9, 9, "0", "100") for index in (0, 1, 2)}


def packet(index: int, at: float, size: int = 100) -> str:
    return f"stream_index={index}|dts_time={at:.6f}|size={size}"


class TestMeasure(unittest.TestCase):
    def test_sound_written_ahead_is_measured_and_its_stretches_counted(self):
        # As the mux of 0.4.10 wrote a video: while the subtitles were quiet, the sound ran
        # on ahead of the picture, then fell back into step when one came.
        lines = [packet(1, 0.0), packet(0, 0.0),
                 *(packet(1, t / 10) for t in range(1, 300)),   # 30 s of sound first
                 packet(0, 0.04), packet(0, 0.08),
                 packet(3, 31.0), packet(1, 30.0), packet(0, 29.9),   # in step again
                 *(packet(1, 30 + t / 10) for t in range(1, 100)),
                 packet(0, 30.0)]
        found = check.measure(lines, picture=0, kinds=KINDS)
        self.assertAlmostEqual(found.lead, 29.9 - 0.04, places=6)
        self.assertEqual(found.places, 2)
        self.assertFalse(found.in_step)
        self.assertEqual(found.tracks[0], (5, 500, "0.000000", "30.000000"))
        self.assertEqual(found.tracks[3], (1, 100, "31.000000", "31.000000"))

    def test_a_file_in_step_passes(self):
        lines = []
        for n in range(500):
            lines += [packet(0, n * 0.04), packet(1, n * 0.04 + 0.01)]
        found = check.measure(lines, picture=0, kinds=KINDS)
        self.assertTrue(found.in_step)
        self.assertEqual(found.places, 0)

    def test_the_sound_of_any_audio_track_counts(self):
        lines = [packet(0, 0.0), packet(2, 10.0), packet(0, 0.04)]
        self.assertAlmostEqual(check.measure(lines, picture=0, kinds=KINDS).lead, 9.96)

    def test_lines_without_a_time_are_counted_but_not_measured(self):
        found = check.measure(["stream_index=1|dts_time=N/A|size=5", "garbage", packet(0, 0)],
                               picture=0, kinds=KINDS)
        self.assertEqual(found.tracks[1], (1, 5, "N/A", "N/A"))
        self.assertEqual(found.lead, 0.0)

    def test_a_track_spans_from_its_first_packet_with_a_time(self):
        # A source's first H.264 frames come without one: the picture's span
        # read from them would be none, and the source thought to have no problem.
        lines = ["stream_index=0|dts_time=N/A|size=5", packet(0, 0.054), packet(0, 9.0),
                 "stream_index=0|dts_time=N/A|size=5"]
        self.assertEqual(check.measure(lines, picture=0, kinds=KINDS).tracks[0],
                         (4, 210, "0.054000", "9.000000"))


class TestRemuxCommand(unittest.TestCase):
    def test_each_kind_of_track_is_read_from_an_opening_of_its_own(self):
        argv = check.remux_command(CHAIN, Path("/lib/F.mkv"), TRACKS, "", Path("/o.part"))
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
        argv = check.remux_command(CHAIN, Path("/F.mkv"), TRACKS, "", Path("/o.part"))
        self.assertEqual([argv[argv.index(f"-disposition:{n}") + 1] for n in range(5)],
                         ["default", "default", "0", "0", "0"])

    def test_the_picture_keeps_its_shape(self):
        found = [regrain.Track(0, "audio", "opus", False), regrain.Track(1, "video", "av1", False)]
        argv = check.remux_command(CHAIN, Path("/F.mkv"), found, "4:3", Path("/o.part"))
        self.assertEqual(argv[argv.index("-aspect:1") + 1], "4:3")


class TestHoles(unittest.TestCase):
    def test_holes_in_the_picture_and_the_sound_are_found_but_not_in_subtitles(self):
        lines = []
        for n in range(1000):
            at = n * 0.04
            if not 10 <= at < 13:          # three seconds of picture lost
                lines.append(packet(0, at))
            if not 20 <= at < 21.5:        # a second and a half of sound lost
                lines.append(packet(1, at + 0.01))
        lines += [packet(3, 1.0), packet(3, 35.0)]   # subtitles quiet for half a minute
        found = check.measure(lines, picture=0, kinds=KINDS)
        self.assertEqual(list(found.holes), [0, 1])
        (at, seconds), = found.holes[0]
        self.assertAlmostEqual(at, 9.96)
        self.assertAlmostEqual(seconds, 3.04)
        (at, seconds), = found.holes[1]
        self.assertAlmostEqual(at, 19.97)
        self.assertAlmostEqual(seconds, 1.56)
        self.assertTrue(found.in_step)

    def test_a_steady_video_has_none(self):
        lines = []
        for n in range(500):
            lines += [packet(0, n * 0.04), packet(1, n * 0.032), packet(2, n * 0.021)]
        self.assertEqual(check.measure(lines, picture=0, kinds=KINDS).holes, {})


def scanned(tracks, holes=None, lead=0.0):
    return check.Scan(lead, 0, tracks, holes or {})


class TestProblems(unittest.TestCase):
    def test_holes_are_placed_from_the_start_of_the_picture(self):
        found = scanned({index: (9, 9, "1.0", "100.0") for index in (0, 1, 2)},
                        {1: [(61.0, 1.5)]})
        self.assertEqual(check.problems(found, TRACKS),
                         [check.Problem("hole", "audio", 60.0, 1.5)])
        self.assertEqual(str(check.problems(found, TRACKS)[0]),
                         "sound track 1 has nothing for 1.5s at 0:01:00")

    def test_problems_name_their_sound_track_by_its_place_among_the_sound(self):
        found = scanned(WHOLE, {2: [(30.0, 2.0)], 0: [(50.0, 3.0)]})
        self.assertEqual([str(p) for p in check.problems(found, TRACKS)],
                         ["sound track 2 has nothing for 2.0s at 0:00:30",
                          "the picture has nothing for 3.0s at 0:00:50"])

    def test_a_track_with_no_packets_is_a_problem(self):
        # Declared in the header, but nothing of it in the file.
        found = scanned({0: WHOLE[0], 1: WHOLE[1], 2: (3, 30, "N/A", "N/A")})
        self.assertEqual([str(p) for p in check.problems(found, TRACKS)],
                         ["sound track 2 has no packets"])
        self.assertEqual([str(p) for p in check.problems(scanned({0: WHOLE[0]}), TRACKS)],
                         ["sound track 1 has no packets", "sound track 2 has no packets"])
        self.assertEqual([str(p) for p in check.problems(scanned({1: WHOLE[1]}), TRACKS)],
                         ["the picture has no packets"])

    def test_sound_cut_short_or_starting_late_and_a_picture_cut_short(self):
        found = scanned({0: (9, 9, "0", "100"), 1: (9, 9, "0", "90"), 2: (9, 9, "8", "100")})
        self.assertEqual([(p.what, p.seconds) for p in check.problems(found, TRACKS)],
                         [("late", 8.0), ("early", 10.0)])
        cut = scanned({**WHOLE, 0: (9, 9, "0", "60")})
        self.assertEqual([str(p) for p in check.problems(cut, TRACKS)],
                         ["the picture ends 40s before the sound"])

    def test_tracks_a_moment_apart_are_fine(self):
        found = scanned({**WHOLE, 1: (9, 9, "0.5", "97"),
                         3: (9, 9, "60", "61")})   # a subtitle's span is no matter
        self.assertEqual(check.problems(found, TRACKS), [])

    def test_what_the_source_had_is_told_from_what_the_encode_lost(self):
        hole = check.Problem("hole", "audio", 60.0, 1.5)
        self.assertTrue(check.in_source(hole, [check.Problem("hole", "audio", 59.5, 2.0)]))
        self.assertFalse(check.in_source(hole, [check.Problem("hole", "audio", 300, 2.0)]))
        self.assertFalse(check.in_source(hole, [check.Problem("hole", "video", 60.0, 1.5)]))
        early = check.Problem("early", "audio", 90.0, 10.0)
        self.assertTrue(check.in_source(early, [check.Problem("early", "audio", 90.2, 9.6)]))
        self.assertFalse(check.in_source(early, [check.Problem("early", "audio", 96, 4.0)]))

    def test_a_source_hole_excuses_no_longer_one(self):
        theirs = [check.Problem("hole", "audio", 60.0, 2.0)]
        self.assertTrue(check.in_source(check.Problem("hole", "audio", 60.0, 2.5), theirs))
        self.assertFalse(check.in_source(check.Problem("hole", "audio", 60.0, 30.0), theirs))
        self.assertFalse(check.in_source(check.Problem("hole", "audio", 58.0, 4.0), theirs))

    def test_only_the_same_sound_track_of_the_source_excuses(self):
        # The source's first sound track ending 20 s early says nothing of the
        # second's ending 15 s early in the encode.
        theirs = [check.Problem("early", "audio", 80.0, 20.0, track=0)]
        self.assertFalse(check.in_source(check.Problem("early", "audio", 85.0, 15.0, track=1),
                                         theirs))
        self.assertTrue(check.in_source(check.Problem("early", "audio", 85.0, 15.0, track=0),
                                        theirs))

    def test_an_empty_track_is_excused_only_by_the_same_one_empty(self):
        empty = check.Problem("empty", "audio", 0.0, 0.0, track=1)
        self.assertTrue(check.in_source(empty, [check.Problem("empty", "audio", 0, 0, 1)]))
        self.assertFalse(check.in_source(empty, [check.Problem("empty", "audio", 0, 0, 0)]))


class TestCheckOne(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = config.Config()
        self.cfg.paths.work_dir = str(self.root / "work")
        # Never the real ledger: Config's default is the user's own.
        self.cfg.paths.state_file = str(self.root / "state.json")
        self.cfg.staging.enabled = False
        self.video = self.root / "lib" / "Video.av1.mkv"
        self.video.parent.mkdir()
        self.video.write_bytes(b"old")
        os.chmod(self.video, 0o664)
        os.utime(self.video, (1_000_000_000, 1_000_000_000))
        self.source = self.root / "Video.mkv"
        self.source.write_bytes(b"source")
        self.ledger = Ledger(self.cfg.state_path)
        self.ledger.record(self.source, Record(str(self.source), "done",
                                               output=str(self.video), output_bytes=3))
        self.bad = check.Scan(100.0, 50, WHOLE)
        self.good = check.Scan(0.0, 0, WHOLE)

    def _check(self, scans, *, write=b"new!", fix=True, meanwhile=None, theirs=()):
        def fake_run(argv, **_kwargs):
            Path(argv[-1]).write_bytes(write)
            if meanwhile:
                meanwhile()
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(regrain, "video_details", return_value=([], "")), \
                unittest.mock.patch.object(check, "scan", side_effect=scans), \
                unittest.mock.patch.object(check, "source_problems",
                                           return_value=list(theirs)) as source, \
                unittest.mock.patch.object(check, "confirm") as confirm, \
                unittest.mock.patch.object(check, "run", side_effect=fake_run), \
                unittest.mock.patch.object(check, "flush"):
            verdict = check.check_one(self.video, CHAIN, self.cfg, self.ledger, fix)
        return verdict, confirm, source

    def _sizes(self):
        return [r.output_bytes for r in Ledger(self.cfg.state_path).records.values()]

    def test_a_file_in_step_is_left_as_it_is(self):
        verdict, confirm, source = self._check([self.good])
        self.assertTrue(verdict.outcome.startswith("fine"))
        confirm.assert_not_called()
        source.assert_not_called()   # nothing wrong: the source is not read
        self.assertEqual(self.video.read_bytes(), b"old")

    def test_without_fix_it_says_so_and_writes_nothing(self):
        verdict, _, _ = self._check([self.bad], fix=False)
        self.assertEqual(verdict.outcome, "to fix: the sound runs up to 100s ahead of the "
                                          "picture in 50 places")
        self.assertEqual(self.video.read_bytes(), b"old")
        self.assertEqual(self._sizes(), [3])

    def test_a_fixed_file_keeps_its_date_and_mode_and_the_ledger_its_size(self):
        # The date kept, so a library sorted by date added stays as it was.
        verdict, confirm, _ = self._check([self.bad])
        self.assertEqual(verdict.outcome, "fixed")
        confirm.assert_called_once()
        self.assertEqual(self.video.read_bytes(), b"new!")
        self.assertEqual(self.video.stat().st_mtime, 1_000_000_000)
        self.assertEqual(self.video.stat().st_mode & 0o777, 0o664)
        self.assertEqual(self._sizes(), [4])
        self.assertEqual(list(self.video.parent.iterdir()), [self.video])
        # The mark that kept `clean` off the new file is gone, its folder too.
        self.assertEqual(list((self.root / "work").iterdir()), [])

    def test_a_staged_file_is_copied_back_under_a_name_of_its_own(self):
        # Not regrain's ".regrain.part", which a regrain may be writing.
        self.cfg.staging.enabled = True
        with unittest.mock.patch.object(regrain, "put_back") as put_back:
            self._check([self.bad])
        new, path, suffix = put_back.call_args.args
        self.assertEqual(new.parent, self.cfg.staging_dir)
        self.assertEqual((path, suffix), (self.video, check.PART_SUFFIX))
        self.assertNotEqual(check.PART_SUFFIX, regrain.PART_SUFFIX)

    def test_a_fine_file_brings_its_ledger_size_up_to_date_when_fixing(self):
        # A fix whose ledger change failed is finished by the next --fix, and a
        # video written again elsewhere gets its size.
        self.video.write_bytes(b"made elsewhere")
        os.utime(self.video, (1_000_000_000, 1_000_000_000))
        self._check([self.good], fix=False)
        self.assertEqual(self._sizes(), [3])
        self._check([self.good])
        self.assertEqual(self._sizes(), [len(b"made elsewhere")])

    def test_a_record_another_encode_took_over_meanwhile_keeps_its_size(self):
        # Forgotten while the fix ran, and its source encoded again to another file
        # under the same key: the new record is that encode's, not this video's.
        key = next(iter(self.ledger.records))
        newer = self.root / "elsewhere" / "Video.av1.mkv"

        def encoded_again():   # by another process: this one's copy is as it was
            Ledger(self.cfg.state_path).change(
                key, lambda kept: replace(kept, output=str(newer), output_bytes=7))
        verdict, _, _ = self._check([self.bad], meanwhile=encoded_again)
        self.assertEqual(verdict.outcome, "fixed")
        record = Ledger(self.cfg.state_path).records[key]
        self.assertEqual((record.output, record.output_bytes), (str(newer), 7))

    def test_a_ledger_that_cannot_be_written_is_told_apart(self):
        with unittest.mock.patch.object(Ledger, "change", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(check.LedgerNotUpdated, "the file is fixed, but"):
            self._check([self.bad])
        self.assertEqual(self.video.read_bytes(), b"new!")

    def test_the_record_of_a_source_gone_since_is_changed_where_it_is(self):
        # Filed by the source's path and size, which a source deleted since its
        # encode (replace_source) no longer has: recorded again by its path, the
        # video would have had a second record.
        gone = self.root / "Gone.mkv"
        gone.write_bytes(b"12345")
        self.ledger.record(gone, Record(str(gone), "done", output=str(self.video)))
        gone.unlink()
        before = set(Ledger(self.cfg.state_path).records)
        self._check([self.bad])
        after = Ledger(self.cfg.state_path).records
        self.assertEqual(set(after), before)
        self.assertEqual({r.output_bytes for r in after.values()}, {4})

    def test_a_file_changed_meanwhile_is_left_as_it_became(self):
        def regrained():
            self.video.write_bytes(b"regrained")
        verdict, _, _ = self._check([self.bad], meanwhile=regrained)
        self.assertTrue(verdict.outcome.startswith("skipped"))
        self.assertEqual(self.video.read_bytes(), b"regrained")
        self.assertEqual(list(self.video.parent.iterdir()), [self.video])

    def test_a_video_held_by_a_regrain_is_left_alone(self):
        with util.holding(self.video):
            verdict, _, _ = self._check([self.bad])
        self.assertEqual(verdict.outcome, "skipped: another autotranscode is writing it again")
        self.assertEqual(self.video.read_bytes(), b"old")

    def test_a_failed_confirmation_leaves_the_file_and_no_part(self):
        def write(argv, **_kwargs):
            Path(argv[-1]).write_bytes(b"x")
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(regrain, "video_details", return_value=([], "")), \
                unittest.mock.patch.object(check, "scan", return_value=self.bad), \
                unittest.mock.patch.object(check, "confirm", side_effect=ValueError("no")), \
                unittest.mock.patch.object(check, "run", side_effect=write), \
                self.assertRaises(ValueError):
            check.check_one(self.video, CHAIN, self.cfg, self.ledger, True)
        self.assertEqual(self.video.read_bytes(), b"old")
        self.assertEqual(list(self.video.parent.iterdir()), [self.video])

    def test_a_file_without_video_is_skipped(self):
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS[1:]):
            for fix in (False, True):
                verdict = check.check_one(self.video, CHAIN, self.cfg, self.ledger, fix)
                self.assertEqual(verdict.outcome, "skipped: no video")

    def test_damage_is_what_the_source_had_not(self):
        holed = check.Scan(0.0, 0, WHOLE,
                           {1: [(30.0, 3.0), (70.0, 2.0)]})
        theirs = [check.Problem("hole", "audio", 70.5, 1.0)]
        verdict, _, source = self._check([holed], fix=False, theirs=theirs)
        self.assertTrue(verdict.outcome.startswith("fine"))
        self.assertEqual(verdict.damage, [check.Problem("hole", "audio", 30.0, 3.0)])
        source.assert_called_once_with(CHAIN, self.source)

    def test_without_a_source_everything_found_counts(self):
        self.source.unlink()
        holed = check.Scan(0.0, 0, WHOLE,
                           {1: [(70.0, 2.0)]})
        verdict, _, source = self._check([holed], fix=False)
        self.assertEqual(len(verdict.damage), 1)
        source.assert_not_called()


class TestAfterMux(unittest.TestCase):
    def test_a_new_encode_out_of_step_is_written_again_and_its_damage_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            muxed = Path(tmp) / "F.av1.mkv.part"
            muxed.write_bytes(b"muxed")
            bad = check.Scan(30.0, 2, WHOLE,
                             {1: [(30.0, 3.0), (70.0, 2.0)]})

            def rewrite(_chain, _path, _found, _before, part):
                part.write_bytes(b"in step")
            with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                    unittest.mock.patch.object(check, "scan", return_value=bad), \
                    unittest.mock.patch.object(check, "rewrite", side_effect=rewrite), \
                    unittest.mock.patch.object(check, "flush"), \
                    unittest.mock.patch.object(
                        check, "source_problems",
                        return_value=[check.Problem("hole", "audio", 70.0, 2.0)]):
                damage = check.after_mux(CHAIN, muxed, Path("/src/F.mkv"))
            self.assertEqual(muxed.read_bytes(), b"in step")
            self.assertEqual(list(Path(tmp).iterdir()), [muxed])
        self.assertEqual(damage, [check.Problem("hole", "audio", 30.0, 3.0)])

    def test_a_sound_new_encode_is_left_and_its_source_not_read(self):
        good = check.Scan(0.0, 0, WHOLE)
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(check, "scan", return_value=good), \
                unittest.mock.patch.object(check, "rewrite") as rewrite, \
                unittest.mock.patch.object(check, "source_problems") as source:
            self.assertEqual(check.after_mux(CHAIN, Path("/F.mkv"), Path("/src/F.mkv")), [])
        rewrite.assert_not_called()
        source.assert_not_called()


class TestConfirm(unittest.TestCase):
    def test_a_lost_packet_fails_the_confirmation(self):
        before = check.Scan(100.0, 1, {0: (10, 1000, "0", "9"), 1: (5, 50, "0", "9")})
        after = check.Scan(0.0, 0, {0: (10, 1000, "0", "9"), 1: (4, 40, "0", "8")})
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(check, "scan", return_value=after), \
                self.assertRaisesRegex(ValueError, r"track\(s\) \[1\]"):
            check.confirm(CHAIN, Path("/old"), Path("/new"), before)

    def test_a_remux_still_out_of_step_fails_the_confirmation(self):
        tracks = {0: (10, 1000, "0", "9")}
        with unittest.mock.patch.object(regrain, "tracks", return_value=TRACKS), \
                unittest.mock.patch.object(check, "scan",
                                           return_value=check.Scan(50.0, 1, tracks)), \
                self.assertRaisesRegex(ValueError, "still runs"):
            check.confirm(CHAIN, Path("/old"), Path("/new"), check.Scan(99.0, 1, tracks))


class TestRecoveryAdvice(unittest.TestCase):
    def test_only_irreparable_damage_calls_for_forgetting_the_encode(self):
        damage = [check.Problem("hole", "audio", 30.0, 3.0)]
        cases = (
            (check.Verdict("fine", damage), 1, True),
            (check.Verdict("fine", []), 0, False),
            (check.Verdict("to fix", []), 1, False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.Config()
            cfg.paths.state_file = str(Path(tmp) / "state.json")
            output = Path(tmp) / "Film.av1.mkv"
            output.touch()
            for verdict, status, damaged in cases:
                with self.subTest(outcome=verdict.outcome, damaged=damaged):
                    with unittest.mock.patch.object(check, "check_one", return_value=verdict), \
                            self.assertLogs(util.log, "INFO") as logged:
                        self.assertEqual(check.main(cfg, CHAIN, [output]), status)
                    messages = "\n".join(logged.output)
                    if damaged:
                        self.assertRegex(messages, r"delete it, .*autotranscode forget.*"
                                                    r"then .*autotranscode run.*the source")
                    else:
                        self.assertNotIn("autotranscode forget", messages)


class TestHolding(unittest.TestCase):
    def test_a_video_is_held_by_one_writer_at_a_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "F.mkv"
            video.write_bytes(b"x")
            with util.holding(video), self.assertRaises(util.Busy), util.holding(video):
                pass
            with util.holding(video):   # free again
                pass

    def test_a_regrain_leaves_a_video_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            video, source = Path(tmp) / "F.av1.mkv", Path(tmp) / "F.mkv"
            video.write_bytes(b"x")
            source.write_bytes(b"y")
            target = regrain.Target(video, Record(str(source), "done", output=str(video)),
                                    str(source))
            with util.holding(video), \
                    unittest.mock.patch.object(regrain, "_regrain") as work:
                outcome = regrain.regrain_one(target, CHAIN, config.Config(),
                                              unittest.mock.Mock(), False)
            work.assert_not_called()
        self.assertEqual(outcome, "skipped: another autotranscode is writing it again")


class TestTargets(unittest.TestCase):
    def test_folders_give_their_matroska_files_but_not_macos_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            for name in ("a/F.mkv", "G.mkv", "._G.mkv", "G.mkv.part", "notes.nfo"):
                (root / name).write_bytes(b"x")
            ledger = Ledger(root / "state.json")
            found = check.targets([root], ledger)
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
            with self.assertLogs(util.log, "WARNING") as logs:
                found = check.targets([], ledger)
            self.assertEqual(found, [(root / "F.av1.mkv").resolve()])
            # The one moved since is not found, but it is not passed over unsaid.
            self.assertIn("1 finished encode(s) are no longer where they were written",
                          logs.output[0])


if __name__ == "__main__":
    unittest.main()
