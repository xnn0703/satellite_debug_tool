"""独立进程中的运动平台 UDP 时间线发送器。"""

from __future__ import annotations

import os
import select
import socket
import sys
import time
from typing import Sequence


# Darwin sys/event.h，EVFILT_TIMER 使用纳秒单位，尽量减少定时器合并。
_NOTE_NSECONDS = 0x04
_NOTE_CRITICAL = 0x20
_TIMELINE_CLOCK_NS = time.perf_counter_ns


def _wait_for_slot(timer, deadline_ns: int) -> None:
    """有界等待到当前点的单调截止时间，末段避免再次休眠。"""
    guard_ns = 500_000 if timer is not None else 1_000_000
    delay = deadline_ns - _TIMELINE_CLOCK_NS() - guard_ns
    if delay > 0:
        if timer is None:
            time.sleep(delay / 1e9)
        else:
            alarm = select.kevent(
                1, filter=select.KQ_FILTER_TIMER,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=_NOTE_NSECONDS | _NOTE_CRITICAL, data=delay,
            )
            events = timer.control([alarm], 1, delay / 1e9 + 0.1)
            if not events or events[0].flags & select.KQ_EV_ERROR:
                raise OSError("motion timeline timer failed")
    while _TIMELINE_CLOCK_NS() < deadline_ns:
        pass


def _begin_windows_timer_resolution():
    """为 Windows 50 ms 时间线提供稳定的毫秒级休眠粒度。"""

    if os.name != "nt":
        return None
    import ctypes

    winmm = ctypes.WinDLL("winmm")
    if winmm.timeBeginPeriod(1) != 0:
        raise OSError("timeBeginPeriod(1) failed")
    return winmm


def run_timeline_process(
    transport: socket.socket,
    endpoint: tuple[str, int],
    finite_frames: tuple[bytes, ...],
    prefix_frames: tuple[bytes, ...],
    periodic_frames: tuple[bytes, ...],
    intended_points: int | None,
    period_ns: int,
    config,
    trajectory,
    command_duration_ms: int,
    stop_signal,
    soft_center_signal,
    event_queue,
    cancel_signal=None,
) -> None:
    """按单调时钟发送预编译帧；所有业务状态仍由父进程拥有。"""

    program_mode = "normal"
    fade_points = ()
    normal_index = 0
    fade_index = 0
    last_sent_ns: int | None = None
    winmm = timer = None
    try:
        winmm = _begin_windows_timer_resolution()
        if sys.platform == "darwin":
            timer = select.kqueue()
        next_deadline_ns = _TIMELINE_CLOCK_NS()
        while True:
            deadline_ns = next_deadline_ns
            _wait_for_slot(timer, deadline_ns)
            wake_ns = _TIMELINE_CLOCK_NS()
            if cancel_signal is not None and cancel_signal.is_set():
                event_queue.put(("cancelled", normal_index, fade_index))
                return
            if stop_signal.is_set():
                event_queue.put(("stopped", normal_index, fade_index))
                return
            if program_mode == "normal" and soft_center_signal.is_set():
                from .trajectory import _compile_fade_points

                fade_points = _compile_fade_points(
                    config,
                    trajectory,
                    start_elapsed_s=normal_index * trajectory.sample_period_ms / 1000.0,
                    duration_ms=command_duration_ms,
                )
                program_mode = "fade"

            if program_mode == "normal":
                if intended_points is not None and normal_index >= intended_points:
                    event_queue.put(("finished", normal_index, fade_index))
                    return
                frame = _normal_frame(
                    normal_index,
                    finite_frames,
                    prefix_frames,
                    periodic_frames,
                )
                point_index = normal_index
            else:
                if fade_index >= len(fade_points):
                    event_queue.put(("soft_complete", normal_index, fade_index))
                    return
                fade_point = fade_points[fade_index]
                frame = fade_point.frame
                point_index = fade_index

            # 反馈线程直接撤销发送许可，不等待父进程排空逐点回报。
            if cancel_signal is not None and cancel_signal.is_set():
                event_queue.put(("cancelled", normal_index, fade_index))
                return
            if stop_signal.is_set():
                event_queue.put(("stopped", normal_index, fade_index))
                return
            now_ns = _TIMELINE_CLOCK_NS()
            size = transport.sendto(frame, endpoint)
            if size != len(frame):
                event_queue.put(("error", "controller datagram was not sent completely"))
                return
            sent_ns = _TIMELINE_CLOCK_NS()
            if last_sent_ns is not None and sent_ns - last_sent_ns >= 2 * period_ns:
                event_queue.put(("timing_fault", program_mode, point_index, sent_ns - deadline_ns))
            last_sent_ns = sent_ns
            # 迟到后以本次真实发送时刻重建相位，禁止为追赶旧绝对时间轴而连续突发。
            next_deadline_ns = sent_ns + int(period_ns)
            event_queue.put(
                (
                    "sent",
                    program_mode,
                    point_index,
                    sent_ns,
                    now_ns - deadline_ns,
                    fade_point if program_mode == "fade" else None,
                    wake_ns,
                    now_ns,
                )
            )
            if program_mode == "normal":
                normal_index += 1
            else:
                fade_index += 1
    except BaseException as exc:
        event_queue.put(("error", f"{type(exc).__name__}: {exc}"))
    finally:
        if timer is not None:
            timer.close()
        if winmm is not None:
            winmm.timeEndPeriod(1)
        transport.close()


def _normal_frame(
    index: int,
    finite_frames: Sequence[bytes],
    prefix_frames: Sequence[bytes],
    periodic_frames: Sequence[bytes],
) -> bytes:
    if finite_frames:
        return finite_frames[index]
    if index < len(prefix_frames):
        return prefix_frames[index]
    return periodic_frames[(index - len(prefix_frames)) % len(periodic_frames)]


__all__ = ["run_timeline_process"]
