"""Camera-stream integration checks using only an isolated loopback MJPEG server."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import urlopen

import cv2
import numpy as np

from taiwan_cctv_yolo_system import CameraInfo, SmartStreamReader
from web_app import Dashboard, DashboardServer, camera_key


class FastReader(SmartStreamReader):
    """Use short test-only timing; production limits are unchanged."""

    INITIAL_BACKOFF = 0.35
    MAX_BACKOFF = 0.7
    HTTP_READ_TIMEOUT = 1.0
    FIRST_FRAME_TIMEOUT = 0.6
    MAX_FRAME_AGE = 0.4

    def frame_age_limit(self) -> float:
        return self.MAX_FRAME_AGE


def wait_for(predicate, seconds=3.0):
    """Wait for a condition rather than depending on fixed scheduling delays."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timely stream condition was not met")


@contextmanager
def serving(server):
    """Start a test server on its own thread, then close it reliably."""
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.gate = threading.Event()
        self.attempts = 0
        self.dashboard = Dashboard(None, None, "")
        self.addCleanup(self.dashboard.close)
        self.reader = None
        fixture = self

        class Source(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path == "/html" or (self.path == "/html-once" and fixture.attempts == 0):
                    fixture.attempts += 1
                    body = b"<html>not a camera</html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                if self.path in {"/drip", "/silent"}:
                    while not fixture.gate.wait(0.04):
                        if self.path == "/drip":
                            try:
                                self.wfile.write(b"x")
                            except OSError:
                                break
                    return

                fixture.attempts += 1
                shade = 20 if fixture.attempts == 1 else 210
                try:
                    self.send_jpeg(shade)
                    if self.path == "/hold" or fixture.attempts == 1:
                        fixture.gate.wait(3)
                    else:
                        while not fixture.gate.wait(0.08):
                            self.send_jpeg(shade)
                except OSError:
                    return

            def send_jpeg(self, shade):
                ok, buffer = cv2.imencode(".jpg", np.full((24, 24, 3), shade, np.uint8))
                assert ok
                jpeg = buffer.tobytes()
                part = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg)
                self.wfile.write(part + jpeg + b"\r\n")

        self.source = self.enterContext(serving(ThreadingHTTPServer(("127.0.0.1", 0), Source)))
        self.addCleanup(self.gate.set)
        self.web = self.enterContext(serving(
            DashboardServer(0, self.dashboard)))
        self.addCleanup(lambda: self.reader.stop() if self.reader else None)

    def start(self, path):
        self.reader = FastReader(self.source + path)
        self.dashboard.reader = self.reader
        self.reader.start()
        return self.reader

    def api_frame(self, after=""):
        with urlopen(self.web + "/api/frame?after=" + after, timeout=1) as response:
            return response.status, response.headers.get("X-Frame-Key"), response.read()

    def test_first_frame_without_a_second_frame(self):
        reader = self.start("/hold")
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "connected", 0.8)
        code, key, jpeg = self.api_frame()
        self.assertEqual(code, 200)
        self.assertTrue(jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9"))
        self.assertEqual(self.api_frame(key)[0], 204)

    def test_stale_raw_and_annotation_then_reconnect(self):
        reader = self.start("/recover")
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "connected")
        frame, stamp, *_ = reader.get_snapshot()
        self.dashboard.analyzed = stamp, frame
        self.assertIn(":yolo:", self.api_frame()[1])
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "stale")
        self.assertIsNone(reader.get_snapshot()[0])
        self.assertEqual(self.api_frame()[0], 204)
        self.dashboard.analyzed = None
        self.assertEqual(self.api_frame()[0], 204)
        self.dashboard.analyzed = stamp, frame
        wait_for(lambda: "串流讀取逾時" in reader.get_snapshot(copy_frame=False)[4])
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "connected")
        code, key, jpeg = self.api_frame()
        self.assertEqual(code, 200)
        self.assertIn(":raw:", key)
        self.assertGreater(cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)[2, 2].mean(), 150)

    def test_http_200_html_is_not_a_frame(self):
        reader = self.start("/html")
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "source_unavailable")
        self.assertIn("text/html", reader.get_snapshot(copy_frame=False)[4])
        self.assertEqual(self.api_frame()[0], 204)

    def test_html_then_valid_stream_recovers_without_switching_cameras(self):
        reader = self.start("/html-once")
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "source_unavailable")
        self.assertEqual(self.api_frame()[0], 204)
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "connected")
        self.assertEqual(self.api_frame()[0], 200)
        self.assertEqual(reader.get_snapshot(copy_frame=False)[4], "")

    def test_first_frame_deadline_when_source_drips_invalid_bytes(self):
        reader = self.start("/drip")
        wait_for(lambda: reader.get_snapshot(copy_frame=False)[2] == "reconnecting", 0.9)
        self.assertIn("首幀等待逾時", reader.get_snapshot(copy_frame=False)[4])

    def test_stop_and_switch_do_not_expose_previous_camera(self):
        old_cam = CameraInfo("old", "test", "Old", "", "", self.source + "/hold", "")
        new_cam = CameraInfo("new", "test", "New", "", "", self.source + "/silent", "")
        self.dashboard.fetcher = SimpleNamespace(cameras=[old_cam, new_cam])
        self.dashboard.database = SimpleNamespace(load_road_view=lambda _: None,
                                                  load_los_result=lambda _: None)
        with patch("web_app.SmartStreamReader", FastReader):
            self.dashboard.select(camera_key(old_cam))
            old = self.dashboard.reader
            wait_for(lambda: old.get_snapshot(copy_frame=False)[2] == "connected")
            frame, stamp, *_ = old.get_snapshot()
            self.dashboard.analyzed = stamp, frame
            self.assertEqual(self.api_frame()[0], 200)
            started = time.monotonic()
            self.dashboard.select(camera_key(new_cam))
            self.assertLess(time.monotonic() - started, 0.25)
        self.reader = new = self.dashboard.reader
        self.assertIsNot(old, new)
        self.assertEqual(self.api_frame()[0], 204)
        wait_for(lambda: old.get_snapshot(copy_frame=False)[2] == "stopped")
        self.assertIsNone(old.get_snapshot()[0])
        wait_for(lambda: not old.is_alive())
        wait_for(lambda: new.get_snapshot(copy_frame=False)[2] == "reconnecting")
        self.assertIn("首幀讀取逾時", new.get_snapshot(copy_frame=False)[4])



if __name__ == "__main__":
    unittest.main()
