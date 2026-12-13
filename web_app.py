"""Serve the live camera dashboard and its Python inference engine on Windows."""

import argparse
import base64
import datetime as dt
import json
import logging
import os
import re
import shutil
import signal
import threading
import time
import webbrowser
from dataclasses import asdict
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import isfinite
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import cv2

from cctv_catalog import CATALOG_SOURCES, UNKNOWN_DISTRICT, UNKNOWN_ROAD
from taiwan_cctv_yolo_system import (
    TARGET_CLASSES,
    TRACK_GAP_SECONDS,
    CameraInfo,
    SmartStreamReader,
    TaiwanCCTVFetcher,
    TrafficDatabase,
    YOLOTrafficAnalyzer,
)
from traffic_los import FUCHIEN_CAMERA_SUFFIX, FUCHIEN_VIEW, RoadView, describe_los, road_view_lines


ROOT = Path(__file__).resolve().parent
FUCHIEN_PREVIEW = "https://trafficvideo.tainan.gov.tw" + FUCHIEN_CAMERA_SUFFIX
GEOMETRY = ("upper", "lower", "upper_left", "upper_right", "lower_left", "lower_right")
MEASUREMENTS = ("distance_m", "speed_limit", "cycle_seconds")
COUNT_LABELS = {"vehicles": "車輛合計", **{info["key"]: info["zh"] for info in TARGET_CLASSES.values()}}
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}
LOG = logging.getLogger(__name__)
BUILD_SHA_PATH = ROOT / "build-sha"
BUILD_SHA = BUILD_SHA_PATH.read_text(encoding="ascii").strip() if BUILD_SHA_PATH.is_file() else "unknown"
if not re.fullmatch(r"[0-9a-f]{40}", BUILD_SHA):
    BUILD_SHA = "unknown"


def camera_key(camera: CameraInfo) -> str:
    """Match the desktop application's per-camera URL key."""
    return sha256(camera.best_url.encode("utf-8")).hexdigest()


def parse_settings(body: dict) -> tuple[RoadView, float]:
    """Validate a calibration before changing the active session."""
    def number(key: str, default: float | None = None) -> float:
        value = body.get(key, default)
        if type(value) not in (int, float) or not isfinite(value):
            raise ValueError("請輸入有效數值。")
        return float(value)

    line = number("line")
    if not 10 <= line <= 90:
        raise ValueError("計數線位置需介於 10% 至 90%。")
    name = body.get("segment_name", "")
    scope = body.get("covers_study_segment", False)
    if not isinstance(name, str) or len(name) > 200 or type(scope) is not bool:
        raise ValueError("路段名稱或畫面範圍無效。")
    geometry = {key: number(key) / 100 for key in GEOMETRY}
    measurements = {key: number(key, 0) for key in MEASUREMENTS}
    view = RoadView(**geometry, **measurements, segment_name=name.strip(), covers_study_segment=scope)
    return view, line / 100


class Dashboard:
    """Own one selected camera and one inference run, shared by local tabs."""

    def __init__(self, fetcher: TaiwanCCTVFetcher, database: TrafficDatabase, model_path: str):
        self.fetcher = fetcher
        self.database = database
        self.model_path = model_path
        self.lock = threading.RLock()
        self.camera: CameraInfo | None = None
        self.reader: SmartStreamReader | None = None
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.analyzer: YOLOTrafficAnalyzer | None = None
        self.view = RoadView()
        self.line = 0.6
        self.state = "idle"
        self.error = ""
        self.catalog_message = ""
        self.catalog_busy = False
        self.revision = 0
        self.analyzed = None
        self.counts: dict = {}
        self.summary: dict = {}
        self.last_result = None

    def catalog(self) -> dict:
        """Expose only labels and opaque identifiers to the browser."""
        with self.lock:
            cameras = [
                dict(id=camera_key(cam), city=cam.city or cam.source,
                     district=cam.district or UNKNOWN_DISTRICT,
                     roads=cam.sections or (cam.road_name or UNKNOWN_ROAD,), name=cam.display_name)
                for cam in self.fetcher.cameras if cam.best_url
            ]
            return dict(cameras=list({row["id"]: row for row in cameras}.values()),
                        cities=list(CATALOG_SOURCES))

    def refresh(self, city: str) -> None:
        """Refresh a supported official catalog without blocking HTTP requests."""
        if not isinstance(city, str) or city not in CATALOG_SOURCES:
            raise ValueError("請選擇支援更新的縣市。")
        with self.lock:
            if self.catalog_busy:
                raise ValueError("已在更新公開目錄。")
            self.catalog_busy = True
            self.catalog_message = f"正在更新 {city} 公開目錄…"
        threading.Thread(target=self._refresh_city, args=(city,), daemon=True).start()

    def _refresh_city(self, city: str) -> None:
        try:
            _, message = self.fetcher.fetch_city(city)
        except Exception:
            LOG.exception("Catalog update failed")
            message = "更新失敗，已保留目前目錄。"
        with self.lock:
            self.catalog_message = message
            self.catalog_busy = False

    def select(self, key: str) -> None:
        """Switch the preview while keeping the model stopped."""
        with self.lock:
            if self.worker is not None:
                raise ValueError("請先停止統計並等待結算。")
            camera = next((cam for cam in self.fetcher.cameras if cam.best_url and camera_key(cam) == key), None)
            if camera is None:
                raise ValueError("請從公開目錄選取鏡頭。")
            if self.camera and camera_key(self.camera) == key:
                return
            url = urlsplit(camera.best_url)
            default_view = FUCHIEN_VIEW if (url.hostname, url.path) == (
                "trafficvideo.tainan.gov.tw", FUCHIEN_CAMERA_SUFFIX) else RoadView()
            view = self.database.load_road_view(key) or default_view
            previous = self.database.load_los_result(key)
            reader = SmartStreamReader(camera.best_url, camera.image_url)
            reader.start()
            old_reader = self.reader
            self.camera, self.reader, self.view = camera, reader, view
            self.state, self.error = "preview", ""
            self.counts, self.summary, self.analyzed = {}, {}, None
            self.last_result = previous
            self.revision += 1
        if old_reader:
            threading.Thread(target=old_reader.stop, daemon=True).start()

    def configure(self, body: dict, *, start: bool = False) -> None:
        """Save calibration, then optionally launch a new counting run."""
        view, line = parse_settings(body)
        with self.lock:
            if self.camera is None or camera_key(self.camera) != body.get("camera"):
                raise ValueError("請先開啟要校正的鏡頭。")
            if self.worker is not None:
                raise ValueError("請先停止統計並等待結算。")
            self.database.save_road_view(camera_key(self.camera), view)
            self.view, self.line = view, line
            self.error = ""
            self.revision += 1
            if not start:
                return
            self.counts, self.summary, self.analyzed = {}, {}, None
            self.state = "starting"
            self.stop_event.clear()
            self.worker = threading.Thread(target=self._run, daemon=True)
            self.worker.start()

    def stop(self) -> None:
        """Request an orderly stop and keep displaying the chosen camera."""
        with self.lock:
            if self.worker is not None:
                self.state = "stopping"
                self.stop_event.set()

    def _run(self) -> None:
        assert self.reader is not None and self.camera is not None
        reader, camera, view, line = self.reader, self.camera, self.view, self.line
        stamp = reader.get_snapshot(copy_frame=False)[1]
        has_frame = False
        interrupted = False
        error = ""
        try:
            if self.analyzer is None:
                self.analyzer = YOLOTrafficAnalyzer(self.model_path)
            analyzer = self.analyzer
            analyzer.reset_state()
            while not self.stop_event.is_set():
                frame, next_stamp, stream, _, _, _ = reader.get_snapshot(newer_than=stamp)
                if stream != "connected":
                    interrupted = True
                if frame is None or stream != "connected":
                    self.stop_event.wait(0.05)
                    continue
                if has_frame and (interrupted or next_stamp - stamp > TRACK_GAP_SECONDS):
                    analyzer.reset_tracking()
                stamp, interrupted = next_stamp, False
                annotated, counts = analyzer.process_frame(frame, line_ratio=line,
                                                           road_view=view, frame_timestamp=stamp)
                with self.lock:
                    has_frame = True
                    self.counts = counts
                    self.summary = analyzer.travel_summary()
                    self.analyzed = (stamp, annotated)
                    if self.state != "stopping":
                        self.state = "counting"
        except Exception:
            LOG.exception("YOLO inference failed")
            error = "YOLO 無法執行。請檢查 Python 套件或模型權重，再重新開始。"
        with self.lock:
            if has_frame and self.analyzer is not None:
                self.analyzer.finish_pending_people()
                self.counts.update(self.analyzer.total_counts)
                self.counts.update(self.analyzer.direction_totals)
                end = dt.datetime.now()
                try:
                    self.database.save_los_result(camera_key(camera), end, view, self.summary)
                    self.last_result = (end.isoformat(timespec="seconds"), view, self.summary)
                except Exception:
                    LOG.exception("LOS result could not be saved")
                    error = error or "本次結果仍可查看，但無法儲存至本機。"
            self.state, self.error = "preview", error
            self.analyzed, self.worker = None, None
            self.revision += 1

    def status(self) -> dict:
        """Return stream state, two-way counts and qualifying LOS results."""
        with self.lock:
            stream, message = "idle", "請選擇鏡頭"
            age = None
            if self.reader:
                _, stamp, stream, message, error, _ = self.reader.get_snapshot(copy_frame=False)
                if error and error not in message:
                    message = f"{message}｜{error}"
                if stamp:
                    age = round(max(0, time.time() - stamp), 1)
            view, summary, observation = self.view, self.summary, ""
            if not summary and self.state == "preview" and self.last_result:
                observation, view, summary = self.last_result
            los, rows = describe_los(view, summary)
            counts = [
                [label, *(self.counts.get(f"{key}_{direction}", 0) if self.counts else None
                          for direction in ("up", "down"))]
                for key, label in COUNT_LABELS.items()
            ]
            return dict(camera=camera_key(self.camera) if self.camera else None,
                        direct_preview=FUCHIEN_PREVIEW if self.camera and self.camera.best_url == FUCHIEN_PREVIEW else None,
                        name=self.camera.display_name if self.camera else "", state=self.state,
                        stream=stream, stream_message=message, age=age, error=self.error,
                        counts=counts, parked=self.counts.get("parked_now"), los=los, rows=rows,
                        observation=observation, seconds=round(summary.get("observed_seconds", 0)),
                        view=asdict(self.view), line=round(self.line * 100, 2),
                        catalog_busy=self.catalog_busy, catalog_message=self.catalog_message)

    def jpeg(self, after: str) -> tuple[str, bytes | None]:
        """Encode the latest available frame, skipping duplicate frames."""
        with self.lock:
            if not self.reader:
                return "", None
            reader = self.reader
            revision, view, line = self.revision, self.view, self.line
            raw = self.analyzed is None or not reader.can_display(self.analyzed[0])
            if raw:
                _, stamp, stream, _, _, _ = reader.get_snapshot(copy_frame=False)
                if stream != "connected" or f"{revision}:raw:{stamp}" == after:
                    return "", None
                frame, stamp, _, _, _, _ = reader.get_snapshot()
                key = f"{revision}:raw:{stamp}"
            else:
                stamp, frame = self.analyzed
                key = f"{revision}:yolo:{stamp}"
                if key == after:
                    return "", None
        if frame is None:
            return "", None
        height, width = frame.shape[:2]
        if raw:
            for first, second in road_view_lines(view, width, height):
                cv2.line(frame, first, second, (255, 190, 60), 2)
            y = round(line * height)
            cv2.line(frame, (0, y), (width - 1, y), (40, 210, 250), 2)
        if width > 1280:
            frame = cv2.resize(frame, (1280, round(height * 1280 / width)), interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 78])
        with self.lock:
            if not ok or self.reader is not reader or self.revision != revision or not reader.can_display(stamp):
                return "", None
        return key, encoded.tobytes()

    def close(self) -> None:
        """Release stream and inference resources on shutdown."""
        self.stop()
        if self.reader:
            self.reader.stop()
        if self.worker:
            self.worker.join()


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, port: int, dashboard: Dashboard, public_origin: str = "", password: str = ""):
        origin = urlsplit(public_origin)
        if public_origin and (
            origin.scheme != "https" or not origin.hostname or origin.netloc != origin.hostname
            or origin.path or origin.query or origin.fragment or len(password) < 24
            or not password.isascii()
        ):
            raise ValueError("雲端模式需要 HTTPS 網址，以及至少 24 個 ASCII 字元的密碼。")
        self.dashboard = dashboard
        self.public = bool(public_origin)
        super().__init__(("0.0.0.0" if self.public else "127.0.0.1", port), Handler)
        self.host = origin.netloc if self.public else f"127.0.0.1:{self.server_port}"
        self.origin = public_origin if self.public else f"http://{self.host}"
        self.authorization = b"Basic " + base64.b64encode(f"operator:{password}".encode()) if self.public else b""


class Handler(BaseHTTPRequestHandler):
    server: DashboardServer

    def log_message(self, _format: str, *args: object) -> None:
        pass

    def _send(self, status: int, data: bytes = b"", mime: str = "text/plain", **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         f"default-src 'self'; img-src 'self' blob: {FUCHIEN_PREVIEW}; frame-ancestors 'none'; base-uri 'none'")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if data:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _json(self, data: dict, status: int = 200) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _authorized(self, *, write: bool = False) -> bool:
        origin = self.headers.get("Origin")
        if (self.headers.get("Host") != self.server.host or origin not in (None, self.server.origin)
            or (write and self.server.public and origin != self.server.origin)):
            self._send(403)
            return False
        if self.server.public:
            value = self.headers.get("Authorization", "").encode("latin-1")
            if not compare_digest(value, self.server.authorization):
                self._send(401, **{"WWW-Authenticate": 'Basic realm="CCTV Dashboard", charset="UTF-8"'})
                return False
        return True

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/healthz":
            self._send(200, b"ok", **{"X-Build-Sha": BUILD_SHA})
            return
        if not self._authorized():
            return
        dashboard = self.server.dashboard
        if url.path in ASSETS:
            name, mime = ASSETS[url.path]
            self._send(200, (ROOT / "web" / name).read_bytes(), mime)
        elif url.path == "/api/catalog":
            self._json(dashboard.catalog())
        elif url.path == "/api/status":
            self._json(dashboard.status())
        elif url.path == "/api/frame":
            key, jpeg = dashboard.jpeg(parse_qs(url.query).get("after", [""])[0])
            if jpeg is None:
                self._send(204)
            else:
                self._send(200, jpeg, "image/jpeg", **{"X-Frame-Key": key})
        else:
            self._send(404)

    def do_POST(self) -> None:
        if not self._authorized(write=True):
            return
        if self.headers.get_content_type() != "application/json":
            self._send(403)
            return
        dashboard = self.server.dashboard
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:
                raise ValueError("請求大小無效。")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("請求格式無效。")
            if self.path == "/api/select":
                dashboard.select(body.get("camera"))
            elif self.path == "/api/refresh":
                dashboard.refresh(body.get("city"))
            elif self.path in ("/api/start", "/api/calibrate"):
                dashboard.configure(body, start=self.path == "/api/start")
            elif self.path == "/api/stop":
                dashboard.stop()
            else:
                self._send(404)
                return
            self._json(dashboard.status())
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
        except Exception:
            LOG.exception("Dashboard action failed")
            self._json({"error": "操作失敗，請檢查本機服務記錄。"}, 500)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the CCTV web dashboard on this computer.")
    parser.add_argument("--port", type=int, default=os.environ.get("PORT", 8765))
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("CCTV_DATA_DIR", ROOT / "web_data")))
    parser.add_argument("--import-catalog", type=Path, help="Copy an existing trusted desktop catalog on first launch.")
    parser.add_argument("--model", default=os.environ.get("CCTV_MODEL_PATH", "yolo11n.pt"))
    parser.add_argument("--open", action="store_true", help="Open the local dashboard in the default browser.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    public_origin = os.environ.get("CCTV_PUBLIC_ORIGIN", "")
    if os.environ.get("CCTV_REQUIRE_CLOUD_AUTH") == "1" and not public_origin:
        parser.error("請先設定 CCTV_PUBLIC_ORIGIN。")
    args.data_dir.mkdir(parents=True, exist_ok=True)
    cache = args.data_dir / "taiwan_cctv_cache.json"
    if args.import_catalog and not cache.exists():
        shutil.copyfile(args.import_catalog, cache)
    dashboard = Dashboard(TaiwanCCTVFetcher(str(cache)),
                          TrafficDatabase(str(args.data_dir / "traffic_stats.db")), args.model)
    with DashboardServer(args.port, dashboard, public_origin, os.environ.get("CCTV_OPERATOR_PASSWORD", "")) as server:
        url = f"{server.origin}/"
        print(f"Dashboard: {url}", flush=True)
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            dashboard.close()


if __name__ == "__main__":
    main()
