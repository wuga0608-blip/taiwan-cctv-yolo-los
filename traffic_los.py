"""Image-based traffic observations and Taiwan urban arterial LOS calculations."""

from collections import deque
from dataclasses import dataclass, field
from math import hypot, isfinite
from statistics import mean


LOS_THRESHOLDS = ((0.80, "A"), (0.60, "B"), (0.50, "C"), (0.40, "D"), (0.20, "E"), (0, "F"))
MOTOR_VEHICLES = frozenset(("car", "motorcycle", "bus", "truck"))
CURB_STOP_SECONDS = 5.0


@dataclass(frozen=True)
class RoadView:
    """Normalized positions of the travel-lane boundaries at two image gates."""

    upper: float = 0.28
    lower: float = 0.84
    upper_left: float = 0.0
    upper_right: float = 1.0
    lower_left: float = 0.0
    lower_right: float = 1.0
    distance_m: float = 0.0
    speed_limit: float = 0.0
    cycle_seconds: float = 0.0
    covers_study_segment: bool = False
    segment_name: str = ""

    def __post_init__(self) -> None:
        if not (
            0.02 <= self.upper < self.lower <= 0.98
            and self.lower - self.upper >= 0.05
            and 0 <= self.upper_left < self.upper_right <= 1
            and 0 <= self.lower_left < self.lower_right <= 1
        ):
            raise ValueError("請確認上下量測線相距至少 5%，且左右車道邊界順序正確。")
        if not all(isfinite(value) and value >= 0 for value in (self.distance_m, self.speed_limit, self.cycle_seconds)):
            raise ValueError("路段長度、速限與號誌週期須為有效的正數，留空代表尚未量測。")

    def bounds(self, y: float) -> tuple[float, float]:
        fraction = max(0.0, min(1.0, (y - self.upper) / (self.lower - self.upper)))
        left = self.upper_left + fraction * (self.lower_left - self.upper_left)
        right = self.upper_right + fraction * (self.lower_right - self.upper_right)
        return left, right

    def on_road(self, x: float, y: float) -> bool:
        left, right = self.bounds(y)
        return left <= x <= right


# Initial image-only lane boundaries for the user's current west-facing view.
FUCHIEN_CAMERA_SUFFIX = "/7e8d489e"
FUCHIEN_VIEW = RoadView(0.40, 0.76, 0.51, 0.88, 0.25, 0.90)


@dataclass
class MotionEvidence:
    points: deque = field(default_factory=lambda: deque(maxlen=90))
    anchor: tuple[float, float, float] | None = None
    speed: float = 0.0
    velocity: tuple[float, float] | None = None

    def update(self, stamp: float, x: float, y: float, height: float) -> None:
        if self.anchor is None or hypot(x - self.anchor[1], y - self.anchor[2]) > max(3, height * 0.12):
            self.anchor = (stamp, x, y)
        self.points.append((stamp, x, y, height))
        self.velocity = None
        self.speed = 0.0
        for earlier, old_x, old_y, old_height in reversed(self.points):
            duration = stamp - earlier
            if duration >= 0.35:
                if duration <= 1.2:
                    self.velocity = ((x - old_x) / duration, (y - old_y) / duration)
                    self.speed = hypot(*self.velocity) / max(1.0, (height + old_height) / 2)
                break

    def stationary(self, stamp: float) -> bool:
        return self.anchor is not None and stamp - self.anchor[0] >= CURB_STOP_SECONDS

    def clearly_moved(self, height: float) -> bool:
        if len(self.points) < 2:
            return False
        _, x, y, _ = self.points[-1]
        return any(hypot(x - old_x, y - old_y) >= max(6, height * 0.35)
                   for _, old_x, old_y, _ in self.points)


def shares_motorcycle(person, motorcycle, person_motion: MotionEvidence, motor_motion: MotionEvidence) -> bool:
    """Check lower-body overlap and common movement before treating a person as a rider."""
    px1, py1, px2, py2 = person
    mx1, my1, mx2, my2 = motorcycle
    width = mx2 - mx1
    height = my2 - my1
    if width <= 0 or height <= 0 or person_motion.velocity is None or motor_motion.velocity is None:
        return False
    midpoint = (px1 + px2) / 2
    if not (mx1 - width * 0.1 <= midpoint <= mx2 + width * 0.1 and my1 <= py2 <= my2 + height * 0.2):
        return False
    overlap = max(0, min(px2, mx2) - max(px1, mx1)) * max(0, min(py2, my2) - max(py1, my1))
    rider_area = max(1, (px2 - px1) * (py2 - py1))
    vx, vy = person_motion.velocity
    mx, my = motor_motion.velocity
    return (
        overlap / rider_area >= 0.18
        and hypot(mx, my) >= max(4, height * 0.20)
        and vx * mx + vy * my > 0
        and hypot(vx - mx, vy - my) <= max(12, 0.6 * hypot(mx, my))
    )


@dataclass
class SegmentPass:
    """Match two gate crossings on the same unbroken in-lane track."""

    last: tuple[float, float] | None = None
    start: tuple[str, float, float] | None = None

    def observe(self, stamp: float, y: float, view: RoadView) -> tuple[str, float] | None:
        previous = self.last
        self.last = (stamp, y)
        if previous is None or stamp <= previous[0]:
            return None
        old_stamp, old_y = previous
        if stamp - old_stamp > 1.8:
            self.start = None
            return None
        if y == old_y:
            return None
        direction = "down" if old_y < y else "up"
        next_gates = (view.upper, view.lower) if direction == "down" else (view.lower, view.upper)
        for index, gate in enumerate(next_gates):
            if not (old_y < gate <= y if direction == "down" else y <= gate < old_y):
                continue
            crossing = old_stamp + (stamp - old_stamp) * (gate - old_y) / (y - old_y)
            if index == 0:
                self.start = (direction, crossing, stamp)
            elif self.start and self.start[0] == direction:
                elapsed = crossing - self.start[1]
                separate_observation = self.start[2] < stamp
                self.start = None
                if elapsed > 0 and separate_observation:
                    return direction, elapsed
            else:
                self.start = None
        return None


def arterial_los(distance_m: float, speed_limit: float, seconds: list[float]) -> tuple[float, float, str]:
    """Apply table 16.12 of Taiwan's 2022 Highway Capacity Manual."""
    if not all(isfinite(value) and value > 0 for value in (distance_m, speed_limit)):
        raise ValueError("路段長度與速限須為正數。")
    if not seconds or not all(isfinite(value) and value > 0 for value in seconds):
        raise ValueError("請輸入有效的路段旅行時間樣本。")
    return arterial_los_from_average(distance_m, speed_limit, mean(seconds))


def arterial_los_from_average(distance_m: float, speed_limit: float, mean_seconds: float) -> tuple[float, float, str]:
    if not all(isfinite(value) and value > 0 for value in (distance_m, speed_limit, mean_seconds)):
        raise ValueError("路段長度、速限與平均旅行時間須為正數。")
    speed = 3.6 * distance_m / mean_seconds
    ratio = speed / speed_limit
    grade = next(letter for threshold, letter in LOS_THRESHOLDS if ratio >= threshold)
    return speed, ratio, grade


def road_view_lines(view: RoadView, width: int, height: int) -> list:
    """Returns the two gates and the two travel-lane edges in image pixels."""
    gates = [
        ((round(width * left), round(height * y)), (round(width * right), round(height * y)))
        for y in (view.upper, view.lower)
        for left, right in (view.bounds(y),)
    ]
    return [*gates, *zip(*gates)]


def describe_los(view: RoadView, summary: dict) -> tuple[str, list[tuple]]:
    """Report qualifying status and direction-specific results from observed samples only."""
    seconds = summary.get("observed_seconds", 0.0)
    approximate_cycles = seconds / view.cycle_seconds if view.cycle_seconds else 0.0
    if not view.distance_m or not view.speed_limit:
        status = "尚待校正｜請設定線間實測距離及路段速限。"
    elif not view.covers_study_segment or not view.segment_name.strip():
        status = "僅顯示線間速率｜請確認畫面涵蓋命名路段及停等範圍。"
    elif not view.cycle_seconds:
        status = "尚待校正｜請設定觀測路段中的最長號誌週期。"
    elif approximate_cycles < 10:
        status = f"觀測中｜有效時長相當於 {approximate_cycles:.1f} 個最長號誌週期，需累積至少 10 個。"
    else:
        status = f"已達觀測時長｜約 {approximate_cycles:.1f} 個週期，請確認取樣分布涵蓋各燈相。"
    qualifies = (
        view.covers_study_segment and bool(view.segment_name.strip())
        and view.distance_m > 0 and view.speed_limit > 0 and approximate_cycles >= 10
    )
    rows = []
    for direction, label in (("up", "下 → 上"), ("down", "上 → 下")):
        n, total = summary.get(direction, (0, 0))
        average = total / n if n else 0
        speed = 3.6 * view.distance_m / average if n and view.distance_m else None
        ratio = speed / view.speed_limit if speed is not None and view.speed_limit else None
        grade = arterial_los_from_average(view.distance_m, view.speed_limit, average)[2] if qualifies and n else "—"
        rows.append((label, n, f"{average:.1f}" if n else "—",
                     f"{speed:.1f}" if speed is not None else "—",
                     f"{ratio:.3f}" if ratio is not None else "—", grade))
    return status, rows
