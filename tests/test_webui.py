import json, os, shutil, sys, tempfile, threading, time, unittest, urllib.request, urllib.error
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import webui  # noqa: E402
from test_clipper import HAVE_FFMPEG, make_video, make_logo  # noqa: E402


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        webui.OUT_DIR = os.path.join(cls.tmp, "clips")
        webui.LOGO_DIR = os.path.join(cls.tmp, "logos")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def call(self, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_page_has_version(self):
        with urllib.request.urlopen(self.base + "/") as r:
            html = r.read().decode()
        self.assertIn("v" + webui.clipper.__version__, html)
        self.assertNotIn("{{VERSION}}", html)

    def test_foreign_origin_blocked(self):
        code, _ = self.call("/api/open-folder", {}, headers={"Origin": "http://evil.example"})
        self.assertEqual(code, 403)
        code, _ = self.call("/api/load", {"source": "x"}, headers={"Host": "evil.example"})
        self.assertEqual(code, 403)

    def test_health(self):
        code, d = self.call("/api/health")
        self.assertEqual(code, 200)
        self.assertIn("ffmpeg", d)

    def test_missing_file_message(self):
        code, d = self.call("/api/load", {"source": "/no/such/file.mp4"})
        self.assertEqual(code, 400)
        self.assertIn("not found", d["error"])

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_full_flow(self):
        video = os.path.join(self.tmp, "v.mp4")
        make_video(video, secs=5)
        logo = os.path.join(self.tmp, "logo.png")
        make_logo(logo)
        code, info = self.call("/api/load", {"source": video})
        self.assertEqual(code, 200)
        self.assertAlmostEqual(info["duration"], 5, delta=0.5)
        # save a logo, twice: the second upload must reuse the first
        with open(logo, "rb") as f:
            raw = f.read()
        c1, l1 = self.call("/api/upload-watermark", raw=raw, headers={"X-Filename": "logo.png"})
        c2, l2 = self.call("/api/upload-watermark", raw=raw, headers={"X-Filename": "other.png"})
        self.assertEqual((c1, c2), (200, 200))
        self.assertEqual(l1["id"], l2["id"])
        self.assertEqual(len(os.listdir(webui.LOGO_DIR)), 1)
        # cut with watermark + join
        code, j = self.call("/api/clip", {"source": video, "ranges": [
            {"start": "0", "end": "2", "label": "a"}, {"start": "2", "end": "4", "label": "b"}],
            "join": True, "reframe": "crop", "aspect": "1:1",
            "watermark": {"id": l1["id"], "size": 12, "opacity": 90, "pos": "br"}})
        self.assertEqual(code, 200, j)
        for _ in range(120):
            _, st = self.call("/api/jobs/" + j["job"])
            if st["status"] in webui.TERMINAL:
                break
            time.sleep(0.5)
        self.assertEqual(st["status"], "done", st)
        self.assertEqual(len(st["outputs"]), 3)
        self.assertTrue(any(o["joined"] for o in st["outputs"]))
        # delete logo
        code, _ = self.call("/api/logos/delete", {"id": l1["id"]})
        self.assertEqual(code, 200)
        self.assertEqual(os.listdir(webui.LOGO_DIR), [])

    def test_bad_upload_rejected(self):
        code, d = self.call("/api/upload-watermark", raw=b"nope", headers={"X-Filename": "x.png"})
        self.assertEqual(code, 400)
        code, d = self.call("/api/upload-watermark", raw=b"nope", headers={"X-Filename": "x.exe"})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
