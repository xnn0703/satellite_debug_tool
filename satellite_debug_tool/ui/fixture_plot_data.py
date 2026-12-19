"""仅在用户打开实时曲线后维护的有界姿态显示数据。"""

from __future__ import annotations

from collections import deque
from itertools import groupby

import numpy as np

from satellite_debug_tool.core.production.fixture_analysis import TimedAttitude, iter_attitude_comparisons

PLOT_WINDOW_SECONDS = 60
_BUCKET_NS = 250_000_000
_CAPACITY = PLOT_WINDOW_SECONDS * 1_000_000_000 // _BUCKET_NS
_GAP_NS = 100_000_000
_MAX_PAIR_NS = 500_000_000


class Envelope:
    """每段按轴保存两个极值，携带真实时间和连续区间编号。"""

    def __init__(self) -> None:
        self._ids = np.full(_CAPACITY, -1, dtype=np.int64)
        self._points = np.empty((_CAPACITY, 3, 2, 3), dtype=float)
        self._segment = 0
        self._last_ns = -1

    def break_line(self) -> None:
        self._segment += 1

    def add(self, elapsed_ns: int, sample: TimedAttitude) -> None:
        if elapsed_ns < 0 or elapsed_ns < self._last_ns:
            return
        if elapsed_ns - self._last_ns > _GAP_NS or not sample.valid:
            self._segment += 1
        self._last_ns = elapsed_ns
        if not sample.valid:
            return
        bucket = elapsed_ns // _BUCKET_NS
        index = bucket % _CAPACITY
        first = self._ids[index] != bucket
        self._ids[index] = bucket
        row = self._points[index]
        seconds = elapsed_ns / 1e9
        for axis, value in enumerate(sample.values()):
            pair = row[axis]
            if first or value < pair[0, 1]:
                pair[0] = (seconds, value, self._segment)
            if first or value >= pair[1, 1]:
                pair[1] = (seconds, value, self._segment)

    def series(self, elapsed_ns: int) -> list[tuple[np.ndarray, np.ndarray]]:
        last = elapsed_ns // _BUCKET_NS
        ids = np.arange(max(0, last - _CAPACITY + 1), last + 1)
        indices = ids % _CAPACITY
        points = self._points[indices[self._ids[indices] == ids]]
        reverse = points[:, :, 0, 0] > points[:, :, 1, 0]
        points[reverse] = points[reverse, ::-1, :]
        result = []
        for axis in range(3):
            x, y, segment = points[:, axis].reshape(-1, 3).T
            gaps = np.flatnonzero(np.diff(segment)) + 1
            if gaps.size:
                x = np.insert(x, gaps, x[gaps])
                y = np.insert(y, gaps, np.nan)
            result.append((x, y))
        return result


class FixturePlotData:
    """独立绘图时基。误差只比较本次开图后能由相邻目标包围的测量。"""

    def __init__(self, origin_ns: int) -> None:
        self.origin_ns = origin_ns
        self.latest_ns = origin_ns
        self._accept_after_ns = origin_ns
        self.streams = {name: Envelope() for name in ("target", "measured", "error")}
        self.dirty = False
        self._targets: deque[TimedAttitude] = deque(maxlen=32)
        self._pending: deque[TimedAttitude] = deque(maxlen=128)

    def resume(self, now_ns: int) -> None:
        self._accept_after_ns = now_ns
        self.latest_ns = now_ns
        self._targets.clear()
        self._pending.clear()
        for stream in self.streams.values():
            stream.break_line()
        self.dirty = True

    def append(self, name: str, sample: TimedAttitude, *, calibrated: bool) -> None:
        stamp = sample.monotonic_ns
        if stamp < self._accept_after_ns:
            return
        self.latest_ns = max(self.latest_ns, stamp)
        self.streams[name].add(stamp - self.origin_ns, sample)
        self.dirty = True
        if not calibrated:
            return
        if name == "target":
            self._targets.append(sample)
        else:
            self._pending.append(sample)
        if len(self._targets) < 2 or not self._pending:
            return
        # 目标与测量由不同线程交付。等到右侧目标出现，再消费这个区间一次。
        ready = []
        while self._pending and self._pending[0].monotonic_ns < self._targets[-1].monotonic_ns:
            ready.append(self._pending.popleft())
        if not ready:
            return
        while len(self._targets) > 2 and self._targets[1].monotonic_ns <= ready[0].monotonic_ns:
            self._targets.popleft()
        errors = self.streams["error"]
        for valid, samples in groupby(ready, key=lambda point: point.valid):
            if not valid:
                errors.break_line()
                continue
            for item in iter_attitude_comparisons(self._targets, samples, max_target_gap_s=_MAX_PAIR_NS / 1e9):
                error = TimedAttitude(
                    item.monotonic_ns, item.error_roll_deg, item.error_pitch_deg, item.error_yaw_deg,
                )
                errors.add(item.monotonic_ns - self.origin_ns, error)
