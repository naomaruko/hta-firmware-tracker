"""Tests for the SiteGround upload and its alert. Local only: a fake FTPS server
and a fake Slack on 127.0.0.1. Run: python3 -m unittest discover -s tests"""
import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import upload_site as up  # noqa: E402
from fake_ftps import FakeFTPS, make_cert  # noqa: E402

PAGE = b"<!doctype html><title>HTA Firmware Tracker</title>new"


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class UploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.certs = tempfile.TemporaryDirectory()
        cls.cert, cls.key = make_cert(cls.certs.name)

    @classmethod
    def tearDownClass(cls):
        cls.certs.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(os.path.realpath(self.tmp.name))
        self.public, self.remote = base / "public", base / "remote"
        (self.remote / "public_html").mkdir(parents=True)
        for name, data in {"index.html": PAGE, "sw.js": b"sw", "favicon.ico": b"ico", "static/app.js": b"js",
                           "static/icons/icon-192.png": b"png"}.items():
            write(self.public / name, data)
        self.server = FakeFTPS(str(self.remote), self.cert, self.key, "u", "pw-secret")
        self.addCleanup(self.server.close)
        self.context = ssl.create_default_context(cafile=self.cert)
        self.lines = []

    def run_upload(self, password="pw-secret", remote_dir="public_html", **kw):
        up.upload(up.site_files(self.public), "localhost", self.server.port, "u", password, remote_dir,
                  context=self.context, out=self.lines.append, **kw)

    def remote_files(self):
        root = self.remote / "public_html"
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())

    def stored(self):
        return [arg for cmd, arg, _ in self.server.log if cmd == "STOR"]

    def test_uploads_the_site_and_robots_over_tls(self):
        self.run_upload()
        self.assertEqual(self.remote_files(), ["favicon.ico", "index.html", "robots.txt", "static/app.js",
                                               "static/icons/icon-192.png", "sw.js"])
        self.assertEqual(self.stored()[-2:], ["sw.js", "index.html"])  # the page goes last
        self.assertTrue(all(tls for cmd, _, tls in self.server.log if cmd in ("USER", "PASS", "STOR")))
        self.run_upload()  # a second run finds its own page and folders already there

    def test_never_sends_htaccess_or_other_dot_files(self):
        for name in (".htaccess", "static/.htaccess", ".DS_Store", ".well-known/x.json"):
            write(self.public / name, b"no")
        write(self.remote / "public_html" / ".htaccess", b"keep me")
        self.run_upload()
        self.assertFalse(any("/." in "/" + n for n in self.stored()))
        self.assertEqual((self.remote / "public_html" / ".htaccess").read_bytes(), b"keep me")

    def test_unexpected_file_type_uploads_nothing(self):
        write(self.public / "notes.txt", b"private")
        with self.assertRaisesRegex(up.UploadError, "notes.txt"):
            self.run_upload()
        self.assertEqual(self.stored(), [])

    def test_refuses_a_folder_holding_another_site(self):
        write(self.remote / "public_html" / "index.html", b"<title>Something else</title>")
        with self.assertRaisesRegex(up.UploadError, "different index.html"):
            self.run_upload()
        self.assertEqual(self.stored(), [])

    def test_missing_web_folder_is_not_created(self):
        with self.assertRaisesRegex(up.UploadError, "no folder"):
            self.run_upload(remote_dir="wrong")
        self.assertFalse((self.remote / "wrong").exists())

    def test_wrong_password_and_bad_certificate(self):
        with self.assertRaises(up.UploadError) as cm:
            self.run_upload(password="nope-secret")
        self.assertNotIn("nope-secret", str(cm.exception))
        self.server.log.clear()
        self.context = ssl.create_default_context()  # doesn't trust the fake's certificate
        with self.assertRaisesRegex(up.UploadError, "did NOT verify"):
            self.run_upload()
        self.assertNotIn("PASS", [cmd for cmd, _, _ in self.server.log])

    def test_check_only_uploads_nothing(self):
        self.run_upload(check_only=True)
        self.assertEqual(self.stored(), [])

    def test_live_check(self):
        files = up.site_files(self.public)
        served = {"https://x/": (200, PAGE), "https://x/sw.js": (200, b"sw")}
        up.verify_live("https://x", files, out=self.lines.append, get=served.get, wait=0)
        for bad in ((200, b"old"), (404, b""), (401, b"")):
            with self.assertRaises(up.UploadError):
                up.verify_live("https://x", files, out=self.lines.append, get=lambda u: bad, wait=0)
        self.lines.clear()
        for unsure in ((None, b""), (202, b"challenge"), (503, b"")):
            up.verify_live("https://x", files, out=self.lines.append, get=lambda u: unsure, wait=0)
        self.assertTrue(all("::warning::" in line for line in self.lines))

    def test_the_committed_site_is_uploadable(self):
        names = [n for n, _ in up.site_files()]
        self.assertIn("index.html", names)
        self.assertIn('content="noindex, nofollow, noarchive"', (up.PUBLIC_DIR / "index.html").read_text())
        self.assertNotIn("Disallow: /", up.ROBOTS.read_text())


class AlertTests(unittest.TestCase):
    def setUp(self):
        got = self.got = []

        class Slack(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))["text"]))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Slack)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def alert(self, *args, **env):
        clean = {"PATH": os.environ["PATH"], "RUN_URL": "https://example.test/run/1", **env}
        return subprocess.run(["bash", str(ROOT / "scripts" / "notify_upload_failed.sh"), *args],
                              env=clean, capture_output=True, text=True)

    def test_posts_only_to_the_private_webhook(self):
        r = self.alert(SLACK_ALERTS_WEBHOOK_URL=self.base + "/private", SLACK_WEBHOOK_URL=self.base + "/main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p for p, _ in self.got], ["/private"])
        self.assertIn("upload to SiteGround failed", self.got[0][1])
        self.assertNotIn("<!channel>", self.got[0][1])

    def test_no_private_webhook_means_no_message_anywhere(self):
        r = self.alert(SLACK_WEBHOOK_URL=self.base + "/main")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.got, [])

    def test_test_message_is_labelled(self):
        self.alert("--test", SLACK_ALERTS_WEBHOOK_URL=self.base + "/private")
        self.assertIn("*TEST*", self.got[0][1])


if __name__ == "__main__":
    unittest.main()
