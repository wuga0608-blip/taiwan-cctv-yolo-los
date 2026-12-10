"""Verify LOS inputs, motion rules, park separation and storage without production data."""

import datetime as dt
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import numpy as np
from torch import tensor

from taiwan_cctv_yolo_system import TrafficDatabase, YOLOTrafficAnalyzer
from traffic_los import FUCHIEN_VIEW, MotionEvidence, RoadView, arterial_los, describe_los, shares_motorcycle


class Boxes:
    def __init__(self, rows):
        self.id = tensor([n[0] for n in rows])
        self.cls = tensor([n[1] for n in rows])
        self.conf = tensor([n[2] for n in rows])
        self.xyxy = tensor([n[3] for n in rows])

    def __len__(self):
        return len(self.id)


def run() -> None:
    # Sample duration includes time spent stopped inside the monitored segment.
    road = RoadView(0.28, 0.84, 0.20, 0.85, 0.20, 0.85, 120, 50, 90, True, "測試路段")
    analyzer = YOLOTrafficAnalyzer.__new__(YOLOTrafficAnalyzer)
    boxes = Boxes([])
    observed_thresholds = []

    def track(_frame, **kwargs):
        observed_thresholds.append(kwargs["conf"])
        return [SimpleNamespace(boxes=boxes)]

    analyzer.model = SimpleNamespace(track=track)
    analyzer.reset_state()
    frame = np.zeros((100, 120, 3), dtype=np.uint8)

    # Fast mixed motorcycle/person predictions still contain multiple motorcycle detections.
    # Vehicle 10 is stationary in the curb area, while vehicle 20 waits in the travel lane.
    bottoms = [15, 24, 36, 48, 48, 48, 48, 48, 48, 48, 48, 55, 68, 79, 86, 92]
    for i, bottom in enumerate(bottoms):
        motor_bottom = min(99, 10 + i * 14)
        category, score = (3, 0.28) if i in {0, 1, 4} else (0, 0.39)
        boxes = Boxes([
            (10, 2, 0.8, [2, 42, 14, 57]),
            (20, 2, 0.8, [52, bottom - 12, 67, bottom]),
            (30, category, score, [67, motor_bottom - 13, 78, motor_bottom]),
        ])
        _, totals = analyzer.process_frame(frame, road_view=road, frame_timestamp=float(i) / 2)
    assert observed_thresholds[0] < 0.35
    assert totals["parked_now"] == 1 and totals["car"] == 1, totals
    count, elapsed = totals["travel_summary"]["down"]
    assert count >= 1 and elapsed > 5.0, totals
    assert totals["travel_summary"]["up"] == (0, 0.0)

    analyzer.reset_state()
    for i, bottom in enumerate((20, 30, 42, 57, 69, 80)):
        category, score = (3, 0.28) if i in {0, 2} else (0, 0.41)
        boxes = Boxes([
            (31, category, score, [50, bottom - 20, 64, bottom]),
            (32, 0, 0.41, [85, bottom - 20, 99, bottom]),
        ])
        _, totals = analyzer.process_frame(frame, line_ratio=0.5, road_view=road, frame_timestamp=i * 0.15)
    boxes = Boxes([])
    _, totals = analyzer.process_frame(frame, line_ratio=0.5, road_view=road, frame_timestamp=1.8)
    assert (totals["motorcycle"], totals["person"], totals["review_count"]) == (1, 0, 1), totals

    # A confirmed rider carries the existing vehicle ID across a body occlusion.
    # Vehicle, rider and an independent pedestrian cross the line in each direction.
    for count_mode in ("line", "unique_id"):
        for direction in ("up", "down"):
            analyzer.reset_state()
            positions = (15, 22, 29, 35, 42, 49, 58, 65, 76, 85, 92)
            if direction == "up":
                positions = tuple(100 - position for position in positions)
            for i, bottom in enumerate(positions):
                rows = [
                    (41, 0, 0.8, [47, bottom - 25, 63, bottom - 3]),
                    (42, 0, 0.8, [88, bottom - 40, 105, bottom]),
                    (43, 3, 0.8, [3, 40, 15, 60]),
                ]
                if i not in (5, 6, 7):
                    rows.append((40, 3, 0.8, [41, bottom - 13, 68, bottom]))
                boxes = Boxes(rows)
                _, totals = analyzer.process_frame(frame, count_mode=count_mode, line_ratio=0.5,
                                                    road_view=road, frame_timestamp=i * 0.2)
            boxes = Boxes([(43, 3, 0.8, [3, 40, 15, 60])])
            _, totals = analyzer.process_frame(frame, count_mode=count_mode, line_ratio=0.5,
                                                road_view=road, frame_timestamp=6)
            assert totals["parked_now"] == 1, totals
            assert (totals["motorcycle"], totals["person"], totals["review_count"]) == (1, 1, 0), totals
            if count_mode == "line":
                assert totals[f"motorcycle_{direction}"] == totals[f"person_{direction}"] == 1, totals
            assert totals["travel_summary"][direction][0] == 1, totals

    p, m = MotionEvidence(), MotionEvidence()
    for i in range(4):
        p.update(i * 0.2, 55, 35 + i * 6, 30)
        m.update(i * 0.2, 56, 39 + i * 6, 18)
    assert shares_motorcycle((49, 24, 62, 53), (43, 39, 66, 57), p, m)
    stationary = MotionEvidence()
    stationary.update(0.0, 56, 57, 18)
    stationary.update(0.5, 56, 57, 18)
    assert not shares_motorcycle((49, 24, 62, 53), (43, 39, 66, 57), p, stationary)

    assert arterial_los(100, 50, [9, 9])[2] == "A"
    assert arterial_los(100, 50, [12, 12])[2] == "B"
    assert arterial_los(100, 50, [14.4, 14.4])[2] == "C"
    assert arterial_los(100, 50, [18, 18])[2] == "D"
    assert arterial_los(100, 50, [36, 36])[2] == "E"
    assert arterial_los(100, 50, [60, 60])[2] == "F"
    summary = {"up": (3, 36), "down": (2, 36), "observed_seconds": 900}
    assert describe_los(road, summary)[1][0][-1] == "B"
    assert describe_los(road, {**summary, "observed_seconds": 800})[1][0][-1] == "—"
    assert describe_los(replace(road, covers_study_segment=False), summary)[1][0][-1] == "—"
    assert describe_los(FUCHIEN_VIEW, summary)[1][0][-1] == "—"
    with TemporaryDirectory() as folder:
        db = TrafficDatabase(str(Path(folder) / "isolated.db"))
        db.save_road_view("camera", road)
        assert db.load_road_view("camera") == road
        db.save_los_result("camera", dt.datetime(2026, 12, 5, 18), road, summary)
        _, persisted_view, persisted_summary = db.load_los_result("camera")
        assert describe_los(persisted_view, persisted_summary) == describe_los(road, summary)
    print("Parking, rider association, segment timing, Taiwan LOS thresholds and persistence passed.")


if __name__ == "__main__":
    run()
