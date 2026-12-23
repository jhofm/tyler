"""Unit tests for the ffprobe JSON parsing in src/mode_scan.py (docs/tyler-spec.md §9c).

The display-dimension corrections (sample aspect ratio, rotation) are checked
against crafted ffprobe JSON: the ffmpeg on this machine drops rotation metadata
on write, so no real fixture can carry it, and the parsing seam has to be
testable without one.
"""
import contextlib
import io
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.mode_scan import _parse_probe


def video(**extra):
    """A ffprobe stream dict for a 1280x720, 2 s, 120-frame clip."""
    stream = {"index": 0, "codec_type": "video", "width": 1280, "height": 720,
              "nb_frames": "120", "duration": "2.000000"}
    stream.update(extra)
    return stream


def probe_json(stream, duration="2.000000"):
    return {"streams": [stream], "format": {"duration": duration}}


def cover_art(**extra):
    """An attached picture stream: embedded cover art, 500x500."""
    stream = {"index": 0, "codec_type": "video", "codec_name": "mjpeg",
              "width": 500, "height": 500, "attached_pic": 1}
    stream.update(extra)
    return stream


class TestDisplayDimensions(unittest.TestCase):
    def test_square_pixels_keep_the_coded_dimensions(self):
        self.assertEqual(_parse_probe(probe_json(video())), (1280, 720, 2.0))

    def test_anamorphic_sample_aspect_ratio_is_applied(self):
        # 1280x720 stored with 2:1 pixels displays as 2560x720 (a 32:9 tile).
        self.assertEqual(_parse_probe(probe_json(video(sample_aspect_ratio="2:1"))),
                         (2560, 720, 2.0))
        # The classic case: 1440x1080 at 4:3 displays as 1920x1080.
        self.assertEqual(
            _parse_probe(probe_json(video(width=1440, height=1080,
                                          sample_aspect_ratio="4:3"))),
            (1920, 1080, 2.0))

    def test_missing_zero_or_unparsable_aspect_ratio_means_square_pixels(self):
        for sar in (None, "0:1", "1:1", "nonsense"):
            with self.subTest(sar=sar):
                self.assertEqual(
                    _parse_probe(probe_json(video(sample_aspect_ratio=sar))),
                    (1280, 720, 2.0))

    def test_display_matrix_rotation_swaps_width_and_height(self):
        # ffprobe reports side-data rotation in degrees; ±90° and 270° all swap.
        for rotation in (90, -90, 270):
            with self.subTest(rotation=rotation):
                stream = video(side_data_list=[
                    {"side_data_type": "Display Matrix", "rotation": rotation}])
                self.assertEqual(_parse_probe(probe_json(stream)), (720, 1280, 2.0))

    def test_rotation_of_180_keeps_the_orientation(self):
        stream = video(side_data_list=[
            {"side_data_type": "Display Matrix", "rotation": -180}])
        self.assertEqual(_parse_probe(probe_json(stream)), (1280, 720, 2.0))

    def test_legacy_rotate_tag_swaps_at_quarter_turns(self):
        for rotate in ("90", "-90", "270"):
            with self.subTest(rotate=rotate):
                self.assertEqual(
                    _parse_probe(probe_json(video(tags={"rotate": rotate}))),
                    (720, 1280, 2.0))

    def test_side_data_wins_over_the_legacy_tag(self):
        # A file carrying both agrees with itself; when they disagree the modern
        # side data is what mpv applies.
        stream = video(tags={"rotate": "90"},
                       side_data_list=[{"side_data_type": "Display Matrix",
                                        "rotation": 0}])
        self.assertEqual(_parse_probe(probe_json(stream)), (1280, 720, 2.0))

    def test_rotation_and_aspect_ratio_combine(self):
        # 1280x720 coded, 2:1 pixels → 2560x720 displayed, then rotated → 720x2560.
        stream = video(sample_aspect_ratio="2:1",
                       side_data_list=[{"side_data_type": "Display Matrix",
                                        "rotation": 90}])
        self.assertEqual(_parse_probe(probe_json(stream)), (720, 2560, 2.0))

    def test_a_stream_without_dimensions_is_a_probe_failure(self):
        self.assertIsNone(_parse_probe({"streams": [{"codec_type": "audio"}],
                                        "format": {}}))
        self.assertIsNone(_parse_probe({}))


class TestAttachedPictures(unittest.TestCase):
    """Embedded cover art decides the tile's shape only when it is all there is.

    Some containers list the poster before the real streams; taking the first
    stream with dimensions would cache the poster's size and give the clip the
    wrong tile shape (§9c).
    """

    def test_cover_art_before_the_video_does_not_set_the_shape(self):
        data = {"streams": [cover_art(), video()], "format": {"duration": "2.0"}}
        self.assertEqual(_parse_probe(data), (1280, 720, 2.0))

    def test_cover_art_after_the_video_loses_to_it_too(self):
        data = {"streams": [video(), cover_art()], "format": {"duration": "2.0"}}
        self.assertEqual(_parse_probe(data), (1280, 720, 2.0))

    def test_a_cover_art_only_file_falls_back_to_the_picture(self):
        data = {"streams": [cover_art()], "format": {}}
        self.assertEqual(_parse_probe(data), (500, 500, None))

    def test_a_picture_without_dimensions_is_still_skipped(self):
        data = {"streams": [{"codec_type": "video", "attached_pic": 1}, video()],
                "format": {"duration": "2.0"}}
        self.assertEqual(_parse_probe(data), (1280, 720, 2.0))

    def test_the_dispositions_spelling_counts_as_attached_pic_too(self):
        stream = {"index": 0, "codec_type": "video", "width": 500, "height": 500,
                  "dispositions": {"attached_pic": 1}}
        data = {"streams": [stream, video()], "format": {"duration": "2.0"}}
        self.assertEqual(_parse_probe(data), (1280, 720, 2.0))


class TestProbeBatchProgress(unittest.TestCase):
    """§9e: the progress line belongs to the scan, not to the executor.

    `--workers 1` probes serially and must still update every 20 probes; the
    probe itself is stubbed, so no ffprobe runs.
    """

    def test_serial_probing_reports_progress(self):
        import src.mode_scan as scan_module
        calls = []

        def fake_probe(ffprobe, path):
            calls.append(path)
            return (1280, 720, 2.0)

        saved = scan_module.probe
        scan_module.probe = fake_probe
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                paths = [f"file{i}.mp4" for i in range(45)]
                done = scan_module.probe_batch(None, "ffprobe", paths, "x.cache", False)
        finally:
            scan_module.probe = saved
        self.assertEqual(done, {p: (1280, 720, 2.0) for p in paths})
        self.assertEqual(calls, paths)
        text = out.getvalue()
        self.assertIn("[scan] x.cache 20/45 probed (44%)", text)
        self.assertIn("[scan] x.cache 40/45 probed (88%)", text)


class TestDurationRulesUnchanged(unittest.TestCase):
    """The parsing split must not move the duration rules (§9c)."""

    def test_a_single_frame_video_reports_no_duration(self):
        self.assertEqual(_parse_probe(probe_json(video(nb_frames="1"))),
                         (1280, 720, None))

    def test_an_empty_format_duration_falls_back_to_the_stream_duration(self):
        self.assertEqual(_parse_probe(probe_json(video(), duration="")),
                         (1280, 720, 2.0))


if __name__ == "__main__":
    unittest.main()
