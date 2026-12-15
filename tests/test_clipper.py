import json, os, shutil, subprocess, sys, tempfile, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import clipper  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class Parsing(unittest.TestCase):
    def test_times(self):
        self.assertEqual(clipper.parse_time("90"), 90)
        self.assertEqual(clipper.parse_time("1:30"), 90)
        self.assertEqual(clipper.parse_time("01:02:03"), 3723)
        self.assertEqual(clipper.parse_time("1m30s"), 90)
        with self.assertRaises(clipper.ClipperError):
            clipper.parse_time("soon")

    def test_fmt(self):
        self.assertEqual(clipper.fmt_time(3723), "01:02:03")
        self.assertEqual(clipper.fmt_time(90, "."), "00.01.30")

    def test_range(self):
        self.assertEqual(clipper.parse_range("1:30-2:10 funny moment"), (90, 130, "funny moment"))
        self.assertEqual(clipper.parse_range("90 to 120"), (90, 120, ""))
        with self.assertRaises(clipper.ClipperError):
            clipper.parse_range("2:00-1:00")

    def test_lines_ranges_and_comments(self):
        got = clipper.parse_lines(["# hi", "", "1:00-1:10 a", "90-120  # note"])
        self.assertEqual(got, [(60, 70, "a"), (90, 120, "")])

    def test_chapters(self):
        got = clipper.parse_lines(["0:00 Intro", "1:00 - Setup", "[2:30] Reveal"], total=300)
        self.assertEqual(got, [(0, 60, "Intro"), (60, 150, "Setup"), (150, 300, "Reveal")])

    def test_chapter_with_number_title(self):
        got = clipper.parse_lines(["0:00 - 3 reasons", "1:00 end"], total=120)
        self.assertEqual(got[0], (0, 60, "3 reasons"))

    def test_chapter_needs_total(self):
        with self.assertRaises(clipper.ClipperError):
            clipper.parse_lines(["0:00 Intro"])

    def test_chapters_out_of_order(self):
        with self.assertRaises(clipper.ClipperError):
            clipper.parse_lines(["2:00 B", "1:00 A"], total=300)

    def test_garbage(self):
        with self.assertRaises(clipper.ClipperError):
            clipper.parse_lines(["hello world"])


class Helpers(unittest.TestCase):
    def test_unique_path(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.mp4")
            self.assertEqual(clipper.unique_path(p), p)
            open(p, "w").close()
            self.assertEqual(clipper.unique_path(p), os.path.join(d, "a_2.mp4"))
            open(os.path.join(d, "a_2.mp4"), "w").close()
            self.assertEqual(clipper.unique_path(p), os.path.join(d, "a_3.mp4"))

    def test_watermark_geometry(self):
        w, m = clipper.watermark_geometry(1280, 720, 400, 130, 12)
        self.assertEqual((w, m), (154, 38))
        w, _ = clipper.watermark_geometry(1920, 1080, 100, 1000, 12)     # very tall logo gets capped
        self.assertLessEqual(w * 10, 1080 * 0.25 + 10)

    def test_filter_graph(self):
        g = clipper.filter_graph("crop", wm_w=100, margin=20, opacity=80, aspect="4:5", crop_x=0, corner="tr")
        self.assertIn("overlay", g)
        self.assertIn("colorchannelmixer", g)
        self.assertIn("boxblur", clipper.filter_graph("blur", aspect="1:1"))

    def test_pick_windows(self):
        scores = [0] * 100
        for i in range(40, 50):
            scores[i] = 5
        self.assertEqual(clipper.pick_windows(scores, 10, 1, 5), [40])

    def test_friendly_hint(self):
        self.assertIn("sign", clipper.friendly_hint("Sign in to confirm you're not a bot").lower())
        self.assertTrue(clipper.friendly_hint("HTTP Error 403: Forbidden"))


def make_video(path, secs=6, size="640x360", vcodec="libx264"):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=25:d={secs}",
                    "-f", "lavfi", "-i", f"sine=f=440:d={secs}", "-c:v", vcodec, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", path], check=True)


def make_logo(path):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=200x80",
                    "-frames:v", "1", path], check=True)


def size_of(path):
    return clipper.probe_size(path)


def args_for(out, **kw):
    a = SimpleNamespace(out=out, reframe=None, aspect="9:16", crop_x=None, quality=720, crf=20, fast=False,
                        join=False, watermark=None, wm_size=None, wm_opacity=None, wm_pos=None,
                        cookies_from_browser=None)
    a.__dict__.update(kw)
    clipper.prepare_args(a)
    return a


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class Cutting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.video = os.path.join(cls.tmp, "in.mp4")
        make_video(cls.video)
        cls.logo = os.path.join(cls.tmp, "logo.png")
        make_logo(cls.logo)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def cut(self, name, ranges=((1, 4, "x"),), **kw):
        out = os.path.join(self.tmp, name)
        paths, joined = clipper.cut_all(self.video, list(ranges), args_for(out, **kw), "in")
        return paths, joined

    def test_plain_cut_and_no_overwrite(self):
        p1, _ = self.cut("plain", fast=True)
        p2, _ = self.cut("plain", fast=True)
        self.assertNotEqual(p1[0], p2[0])
        self.assertTrue(os.path.getsize(p1[0]) > 0)

    def test_reframe_shapes(self):
        for aspect, want in (("9:16", (1080, 1920)), ("4:5", (1080, 1350)), ("1:1", (1080, 1080))):
            for mode in ("crop", "blur"):
                p, _ = self.cut(f"rf_{mode}_{aspect[0]}", reframe=mode, aspect=aspect)
                self.assertEqual(size_of(p[0]), want, (mode, aspect))

    def test_watermark_every_corner(self):
        for corner in ("bl", "br", "tl", "tr"):
            p, _ = self.cut("wm_" + corner, watermark=self.logo, wm_pos=corner, wm_size=15, wm_opacity=70)
            self.assertEqual(size_of(p[0]), (640, 360))

    def test_join(self):
        p, joined = self.cut("join", ranges=((0, 2, "a"), (3, 5, "b")), join=True, watermark=self.logo)
        self.assertEqual(len(p), 2)
        self.assertTrue(joined and os.path.isfile(joined))
        dur = clipper.local_duration(joined)
        self.assertAlmostEqual(dur, 4, delta=0.6)

    def test_cancel(self):
        clipper.cancel_all()
        try:
            with self.assertRaises(clipper.Cancelled):
                self.cut("cancel", reframe="blur")
        finally:
            clipper.reset_cancel()

    def test_bad_watermark_rejected(self):
        bad = os.path.join(self.tmp, "fake.png")
        with open(bad, "wb") as f:
            f.write(b"not an image")
        with self.assertRaises(clipper.ClipperError):
            args_for(os.path.join(self.tmp, "x"), watermark=bad)

    def test_bad_options_rejected(self):
        with self.assertRaises(clipper.ClipperError):
            args_for(os.path.join(self.tmp, "x"), reframe="stretch")
        with self.assertRaises(clipper.ClipperError):
            args_for(os.path.join(self.tmp, "x"), reframe="crop", aspect="7:3")


if __name__ == "__main__":
    unittest.main()
