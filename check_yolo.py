"""Exercise the catalog, database, and Tk workflow with isolated local inputs."""

import datetime as dt
import io
import json
import os
import sqlite3
import time
import tempfile
import tkinter as tk
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import cv2
import numpy as np
from torch import tensor

from cctv_catalog import decode_rows, resolve_district
from taiwan_cctv_yolo_system import TaiwanCCTVFetcher, TaiwanCCTVYoloApp, TrafficDatabase, YOLOTrafficAnalyzer


class Boxes:
    def __init__(self, detections: list[tuple[int, int, int]]) -> None:
        self.id = tensor([track_id for track_id, _, _ in detections])
        self.cls = tensor([category for _, category, _ in detections])
        self.conf = tensor([0.8 for _ in detections])
        self.xyxy = tensor([[5, y - 28, 30, y] for _, _, y in detections])

    def __len__(self) -> int:
        return len(self.id)


def check_local_report(app, tmp: Path):
    """Drive the scheduled worker, real crossing logic and final writer without a network."""
    import taiwan_cctv_yolo_system as gui

    app.report_toggle.invoke()
    assert app.var_local_report.get() and not app.var_sched_save_snap.get()
    app.report_toggle.invoke()
    camera = TaiwanCCTVFetcher._city_cameras("臺南市", [{"url": gui.FUCHIEN_URL}])[0]
    start = 1800000000
    folder = tmp / "local"
    for scenario in ("empty", "zero", "cross", "stale", "frozen", "error", "early", "short"):
        obs = gui.LocalObservation(start, start + 60)
        session = gui.MonitoringSession(123, camera, "schedule", "", 5, False, False, 1,
                                        str(folder), 1, observation=obs, road_view=gui.RoadView(),
                                        line_ratio=0.5, earliest_frame_ts=start - 1)
        seen = []

        def track(frame, **kwargs):
            seen.append(int(frame[0, 0, 0]))
            if scenario == "error":
                raise ValueError("invalid frame")
            if scenario != "cross" or len(seen) > 7:
                return []
            y = (35, 40, 48, 58, 62, 70, 72)[len(seen) - 1]
            return [SimpleNamespace(boxes=Boxes([(1, 2, y)]))]

        analyzer = YOLOTrafficAnalyzer.__new__(YOLOTrafficAnalyzer)
        analyzer.model = SimpleNamespace(track=track)
        analyzer.reset_state()
        stamps = iter(range(2, 59) if scenario == "short" else range(-1, 61))

        def snapshot(newer_than):
            i = next(stamps, None)
            if i is None or scenario == "empty":
                session.stopped_at = start + (59 if scenario == "early" else 60)
                session.stop_event.set()
                return None, 0, "reconnecting" if scenario == "empty" else "connected", "", "", False
            if scenario == "stale" and i == 30:
                return None, start + i, "stale", "", "", True
            frame = np.full((100, 100, 3), 0 if scenario == "frozen" else i % 256, np.uint8)
            return frame, start + i, "connected", "", "", True

        session.stream_reader = SimpleNamespace(get_snapshot=snapshot, can_display=lambda _: True,
                                                stop=lambda **kw: None)
        previous = set(folder.glob("*"))
        clock = SimpleNamespace(time=lambda: start, monotonic=time.monotonic, time_ns=time.time_ns)
        with patch.object(app, "_ensure_yolo_loaded_in_worker", return_value=analyzer), \
                patch.object(app, "db"), patch.object(gui, "time", clock), \
                patch.object(session.stop_event, "wait"):
            app._monitoring_loop(session)
        assert session.finalized_event.is_set() and not session.cleanup_error
        path, = set(folder.glob("*")) - previous
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["schema"] == "fuchien.line.v1" and report["camera"] == gui.FUCHIEN_URL
        assert report["los"] == {"up": None, "down": None}
        if scenario in ("zero", "cross"):
            assert seen == list(range(60)) and report["valid_seconds"] == 59
            assert report["state"] == "observed" and report["counts"]["car"] == int(scenario == "cross")
            assert report["directions"]["vehicles_down"] == int(scenario == "cross")
        else:
            assert report["counts"] is None and report["directions"] is None
            if scenario == "frozen":
                assert seen == [0] and report["duplicates"] == 59
            if scenario == "stale":
                assert 30 not in seen and report["valid_seconds"] == 57
            if scenario == "short":
                assert report["state"] == "insufficient" and report["valid_seconds"] == 56
            if scenario == "empty":
                assert not seen and report["state"] == "no_frames"


def check_direction_counts(tmp: Path) -> None:
    analyzer = YOLOTrafficAnalyzer.__new__(YOLOTrafficAnalyzer)
    boxes = Boxes([])
    analyzer.model = SimpleNamespace(track=lambda *_args, **_kwargs: [SimpleNamespace(boxes=boxes)])
    analyzer.reset_state()
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    stamp = 0.0

    def feed(detections: list[tuple[int, int, int]]) -> dict:
        nonlocal boxes, stamp
        boxes = Boxes(detections)
        stamp += 0.2
        return analyzer.process_frame(frame, line_ratio=0.5, frame_timestamp=stamp)[1]

    # Vehicle A goes down, vehicle B goes up, pedestrian goes up. A momentary
    # motorcycle label and a stationary detection around the line must not add counts.
    for index, (down, up, jitter) in enumerate(zip(
        (35, 40, 48, 58, 62, 70, 72),
        (71, 66, 52, 44, 38, 36, 34),
        (49, 51, 50, 53, 48, 52, 50),
    )):
        totals = feed([(1, 3 if index == 4 else 2, down), (2, 7, up),
                       (3, 0, up), (4, 2, jitter)])
    for _ in range(4):
        totals = feed([])
    assert (totals["car"], totals["truck"], totals["person"], totals["motorcycle"]) == (1, 1, 1, 0), totals
    assert (totals["vehicles_up"], totals["vehicles_down"], totals["person_up"], totals["person_down"]) == (1, 1, 1, 0)
    assert (totals["truck_up"], totals["car_down"]) == (1, 1)
    for y in (40, 35, 65, 70):
        totals = feed([(1, 2, y)])
    assert (totals["car"], totals["car_up"], totals["car_down"]) == (2, 1, 1)
    interval = analyzer.pop_interval_counts()
    assert interval["vehicles_up"] == 2 and analyzer.pop_interval_counts()["vehicles_up"] == 0
    analyzer.reset_tracking()
    for y in (70, 70):
        totals = feed([(1, 2, y)])
    assert totals["car"] == 2, "Discontinuity cannot create an artificial crossing"

    file = tmp / "legacy.db"
    TrafficDatabase(str(file))
    start = dt.datetime(2026, 12, 5, 12, 0, 0)
    stop = start + dt.timedelta(seconds=10)
    with closing(sqlite3.connect(file)) as connection, connection:
        for column in ("vehicles_up", "vehicles_down", "person_up", "person_down"):
            connection.execute(f"ALTER TABLE interval_stats DROP COLUMN {column}")
        connection.execute(
            """INSERT INTO interval_stats
               (record_date, record_hour, start_time, end_time, camera_id, camera_name, car, total_vehicles)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (start.date().isoformat(), "12:00", str(start), str(stop), "demo", "測試路口", 3, 3),
        )
    migrated = TrafficDatabase(str(file))
    migrated.insert_interval_record(stop, stop + dt.timedelta(seconds=5), "demo", "測試路口", interval)
    day = start.date().isoformat()
    rows = migrated.query_summary(day, day, group_by="raw", include_directions=True)
    assert rows[0][10:] == (2, 1, 1, 0) and rows[1][10:] == (None, None, None, None)
    grouped = migrated.query_summary(day, day, group_by="hour", include_directions=True)
    assert grouped[0][8:] == (6, 1, 2, 1, 1, 0)
    csv_path = tmp / "directions.csv"
    migrated.export_csv(rows, str(csv_path))
    assert "車輛 下→上" in csv_path.read_text(encoding="utf-8-sig")


def run() -> None:
    with tempfile.TemporaryDirectory() as path:
        tmp = Path(path)
        check_direction_counts(tmp)
        clip = tmp / "fixture.mp4"
        writer = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"mp4v"), 12, (640, 360))
        assert writer.isOpened()
        for _ in range(48):
            writer.write(np.zeros((360, 640, 3), dtype=np.uint8))
        writer.release()
        data = [
            {"Location": "大同路一段與法華街口西桿(向西)", "wgsx": "120.211108",
             "wgsy": "22.984683", "url": "https://trafficvideo3.tainan.gov.tw/cf1d895e"},
            {"Location": "歸仁區 大武路二段與高鐵一路口東桿(向西)", "wgsx": "",
             "wgsy": "", "url": "https://trafficvideo3.tainan.gov.tw/7be4f24d"},
        ]
        assert resolve_district("臺南市", "", "120.183817", "22.963643") == "南區"
        rows = decode_rows(json.dumps({"data": data + data[:1]}).encode(), "json")
        cameras = TaiwanCCTVFetcher._city_cameras("臺南市", rows)
        assert len(cameras) == 2 and cameras[1].district == "歸仁區"
        assert cameras[0].district and set(cameras[0].sections) == {"大同路一段", "法華街"}
        fragment = ("<pre>" + json.dumps(data, ensure_ascii=False) + "</pre>").encode()
        assert decode_rows(fragment, "html") == data
        csv = "CCTVID,RoadName,VideoStreamURL\n1,仁愛路,https://example.test/1"
        assert decode_rows(csv.encode("cp950"), "csv")[0]["RoadName"] == "仁愛路"
        xml = b"<CCTVs><CCTV><CCTVID>1</CCTVID><VideoStreamURL>https://example.test/1</VideoStreamURL></CCTV></CCTVs>"
        assert decode_rows(xml, "xml")[0]["CCTVID"] == "1"
        ods = io.BytesIO()
        with ZipFile(ods, "w") as file:
            file.writestr("content.xml", """
                <table:table xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
                    xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
                    <table:table-row><table:table-cell><text:p>VideoStreamURL</text:p></table:table-cell></table:table-row>
                    <table:table-row><table:table-cell><text:p>https://example.test/1</text:p></table:table-cell></table:table-row>
                </table:table>""")
        assert decode_rows(ods.getvalue(), "ods")[0]["VideoStreamURL"] == "https://example.test/1"
        mock_cache = tmp / "catalog.json"
        fetcher = TaiwanCCTVFetcher(str(mock_cache))
        with patch("taiwan_cctv_yolo_system.requests.get") as get:
            response = get.return_value.__enter__.return_value
            response.content = json.dumps(data).encode()
            assert fetcher.fetch_city("臺南市")[0] == 2
            response.content = b"[]"
            assert fetcher.fetch_city("臺南市")[0] == 0
        assert len(TaiwanCCTVFetcher(str(mock_cache)).cameras) == 2

        root = tk.Tk()
        app = TaiwanCCTVYoloApp(root, str(tmp / "test.db"), str(mock_cache))
        check_local_report(app, tmp)
        app.var_model_path.set(os.environ.get("CCTV_TEST_MODEL_PATH", "yolo11n.pt"))
        root.update()
        panel = app.video_container.master
        root.geometry("1120x720")
        root.update()
        for shape in ((360, 640), (480, 640), (640, 360)):
            app._render_frame_to_label(np.zeros((*shape, 3), np.uint8))
            root.update()
            for card in next(item for item in panel.winfo_children() if len(item.winfo_children()) == 7).winfo_children():
                assert card.winfo_ismapped() and card.winfo_y() + card.winfo_height() <= card.master.winfo_height()
            assert app._latest_photo.width() <= app.video_canvas.winfo_width()
            assert app._latest_photo.height() <= app.video_canvas.winfo_height()

        app.var_source_filter.set("臺南市")
        app._camera_filter_changed(0)
        app.var_district.set(cameras[0].district)
        app._camera_filter_changed(1)
        app.var_road.set("法華街")
        app._refresh_camera_tree()
        assert len(app.cam_tree.get_children()) == 1

        assert app.var_hist_group.get() == "raw"
        started = dt.datetime.combine(dt.date.today(), dt.time(23, 59, 58))
        ended = started + dt.timedelta(seconds=4)
        for _ in range(2):
            app.db.insert_interval_record(started, ended, "test", "測試鏡頭", {"car": 3}, "live")
        app._refresh_history_table()
        assert len(app.hist_tree.get_children()) == 2
        first, second = app.hist_tree.get_children()
        assert first != second and "23:59:58" in app.hist_tree.item(first, "values")[1]
        assert ended.date().isoformat() in app.hist_tree.item(first, "values")[1]
        app.hist_tree.selection_set(first)
        with patch("taiwan_cctv_yolo_system.messagebox.askyesno", return_value=False):
            app._delete_selected_history()
        assert len(app.hist_tree.get_children()) == 2
        with patch("taiwan_cctv_yolo_system.messagebox.askyesno", return_value=True):
            app._delete_selected_history()
        assert app.hist_tree.get_children() == (second,) and app._last_hist_rows[0][8] == 3

        app.var_manual_url.set(str(clip))
        app._apply_manual_url()
        app._open_preview(app.selected_camera)
        reader = app.preview_reader
        errors = []

        def wait_for(description, condition, callback, timeout):
            deadline = time.monotonic() + timeout

            def execute():
                try:
                    if condition():
                        callback()
                    elif time.monotonic() >= deadline:
                        raise AssertionError(f"{description}: {app.var_stream_status.get()}")
                    else:
                        root.after(50, execute)
                except Exception as exc:
                    errors.append(exc)
                    app._on_closing()

            root.after(50, execute)

        def preview_ready() -> None:
            assert app.var_stream_status.get() == "預覽中"
            assert app.var_cnt_vehicle_total.get() == "—" and app.analyzer is None
            rows = app.db.query_summary(started.date().isoformat(), ended.date().isoformat(), group_by="raw")
            assert len(rows) == 1
            app._start_live_monitoring()
            assert app.current_session.stream_reader is reader
            wait_for("YOLO did not publish a result", lambda: app.var_stream_status.get() == "辨識中", begin_stop, 60)

        def begin_stop() -> None:
            assert app.current_session.has_analyzed_frame
            assert app.var_cnt_vehicle_total.get() == "0"
            assert app.var_directions["vehicles"].get() == "↑ 0  ↓ 0"
            app._stop_monitoring_manual()
            wait_for("Preview did not resume after statistics stopped",
                     lambda: app.current_session is None and app.var_stream_status.get() == "預覽中",
                     verify_stopped, 15)

        def verify_stopped() -> None:
            assert app.preview_reader is reader and app.var_stream_status.get() == "預覽中"
            assert app.var_cnt_vehicle_total.get() == "—"
            rows = app.db.query_summary(started.date().isoformat(), ended.date().isoformat(), group_by="raw")
            assert len(rows) == 2
            app._on_closing()

        wait_for("Local preview did not open", lambda: app.var_stream_status.get() == "預覽中", preview_ready, 15)
        root.mainloop()
        if errors:
            raise errors[0]
    print("Catalog, responsive layout, preview/YOLO transition, and SQLite deletion passed.")


if __name__ == "__main__":
    run()
