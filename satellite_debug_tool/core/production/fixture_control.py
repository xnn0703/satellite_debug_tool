"""夹具页面的运动平台组件线程适配层。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import multiprocessing
import queue
import threading
import time
from typing import Callable, Optional
import uuid

from PySide6.QtCore import QThread, Signal, Slot

from satellite_debug_tool.core.motion_platform import (
    DirectMotionPlatformController,
    MotionActionResult,
    MotionCommandEvent,
    MotionPlatformError,
    MotionPlatformSnapshot,
    MotionPlatformState,
    MotionTrajectoryRunner,
    PlatformPose,
    SineTrajectory,
    SoftCenterPhase,
    TrajectoryPreflightResult,
)
from satellite_debug_tool.core.motion_platform.lingjing_protocol import RUNNING_SYSTEM_STATE
from .fixture_profile import WorkstationFixtureProfile
from .fixture_session import FixtureSessionError, FixtureSessionRecorder


class FixtureControlRequestType(str, Enum):
    ABSOLUTE_POSE = "absolute_pose"
    TRAJECTORY = "trajectory"
    CENTER = "center"
    HOME = "home"
    SHUTDOWN = "shutdown"


@dataclass(frozen=True)
class GeoMotionAuthorization:
    start: MotionActionResult
    execute_before_ns: int
    cancelled: threading.Event


@dataclass(frozen=True)
class FixtureControlRequest:
    request_id: str
    request_type: FixtureControlRequestType
    duration_ms: int = 0
    trajectory: Optional[SineTrajectory] = None
    trajectory_preflight: Optional[TrajectoryPreflightResult] = None
    target_pose: Optional[PlatformPose] = None
    geo_authorization: GeoMotionAuthorization | None = None


ControllerFactory = Callable[[WorkstationFixtureProfile], DirectMotionPlatformController]


class FixtureControlWorker(QThread):
    request_started = Signal(str, str)
    send_result = Signal(object, str, int)
    request_finished = Signal(str, object)
    request_failed = Signal(str, str)
    evidence_failed = Signal(str)
    busy_changed = Signal(bool)
    snapshot_changed = Signal(object)
    connected = Signal()
    soft_center_phase_changed = Signal(str)

    def __init__(
        self,
        profile: WorkstationFixtureProfile,
        *,
        controller_factory: Optional[ControllerFactory] = None,
        recorder: Optional[FixtureSessionRecorder] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        profile.validate()
        factory = controller_factory or (
            lambda selected: DirectMotionPlatformController(
                selected.to_motion_config(), recorder=recorder
            )
        )
        self._controller = factory(profile)
        self._controller.add_command_callback(self._handle_command)
        self._controller.add_snapshot_callback(self._handle_snapshot)
        self._queue: queue.Queue[FixtureControlRequest] = queue.Queue(maxsize=16)
        self._shutdown_event = threading.Event()
        self._current_stop_event = threading.Event()
        self._current_soft_center_event = threading.Event()
        self._active_request: Optional[FixtureControlRequest] = None
        self._recorder = recorder
        self._sequence = 0
        self._preflight_confirmed = False
        self._evidence_ready = True
        self._evidence_lock = threading.Lock()

    @property
    def controller(self) -> DirectMotionPlatformController:
        return self._controller

    @property
    def preflight_confirmed(self) -> bool:
        return self._preflight_confirmed

    @property
    def evidence_ready(self) -> bool:
        return self._evidence_ready

    @property
    def request_pending(self) -> bool:
        """覆盖提交至 busy_changed 到达主线程前的窗口。"""
        with self._queue.mutex:
            return self._queue.unfinished_tasks > 0

    def confirm_preflight(self) -> None:
        if self.isRunning():
            raise MotionPlatformError("preflight must be confirmed before starting control")
        self._preflight_confirmed = True

    def clear_preflight(self) -> None:
        self._preflight_confirmed = False

    def preflight_trajectory(self, trajectory: SineTrajectory) -> TrajectoryPreflightResult:
        return MotionTrajectoryRunner(self._controller).preflight(trajectory)

    def submit_trajectory(
        self,
        trajectory: SineTrajectory,
        *,
        preflight: TrajectoryPreflightResult | None = None,
    ) -> str:
        checked = preflight or self.preflight_trajectory(trajectory)
        if checked.trajectory != trajectory:
            raise MotionPlatformError("trajectory preflight result does not match submitted profile")
        return self._submit(FixtureControlRequest(
            uuid.uuid4().hex,
            FixtureControlRequestType.TRAJECTORY,
            trajectory=trajectory,
            trajectory_preflight=checked,
        ))

    def submit_pose(
        self, pose: PlatformPose, *, total_duration_ms: int,
        geo_authorization: GeoMotionAuthorization | None = None,
    ) -> str:
        return self._submit(FixtureControlRequest(
            uuid.uuid4().hex,
            FixtureControlRequestType.ABSOLUTE_POSE,
            duration_ms=int(total_duration_ms),
            target_pose=pose,
            geo_authorization=geo_authorization,
        ))

    def require_confirmed_start(self, result: MotionActionResult) -> None:
        snapshot = self._controller.snapshot
        config = self._controller.config
        guard = (
            config.target_guard_mm * config.geometry.pulses_per_extension_mm
            * config.geometry.electronic_gear_ratio
        )
        if not (
            result.successful and result.target_pose is not None
            and snapshot.ready and snapshot.generation == result.generation
            and snapshot.system_state == RUNNING_SYSTEM_STATE
            and len(snapshot.servo_error_codes) == 6 and all(code == 0 for code in snapshot.servo_error_codes)
            and snapshot.feedback_age_ms is not None
            and 0 <= snapshot.feedback_age_ms <= config.feedback_fresh_ms
            and len(snapshot.actual_pulses) == len(result.target_pulses) == 6
            and all(abs(a - b) <= guard for a, b in zip(snapshot.actual_pulses, result.target_pulses))
        ):
            raise MotionPlatformError("GEO motion requires fresh feedback at the confirmed start pose")

    def submit_center(self, *, duration_ms: int) -> str:
        return self._submit(FixtureControlRequest(
            uuid.uuid4().hex,
            FixtureControlRequestType.CENTER,
            duration_ms=int(duration_ms),
        ))

    def submit_home(self) -> str:
        return self._submit(FixtureControlRequest(uuid.uuid4().hex, FixtureControlRequestType.HOME))

    def submit_reset(self, *, duration_ms: int, explicit_confirmation: bool) -> str:
        if not explicit_confirmation:
            raise MotionPlatformError("home requires explicit confirmation")
        return self.submit_home()

    def _submit(self, request: FixtureControlRequest) -> str:
        if not self._preflight_confirmed:
            raise MotionPlatformError("fixture control preflight is not confirmed")
        if not self._evidence_ready:
            raise MotionPlatformError("fixture evidence recording has failed")
        if not self.isRunning():
            raise MotionPlatformError("fixture control worker is not running")
        if self._controller.snapshot.state != MotionPlatformState.READY:
            raise MotionPlatformError(
                f"motion platform is not ready: {self._controller.snapshot.state.value}"
            )
        try:
            self._queue.put_nowait(request)
        except queue.Full as exc:
            raise MotionPlatformError("fixture control queue is full") from exc
        return request.request_id

    @Slot()
    def stop_sequence(self) -> None:
        self._current_stop_event.set()
        retained_shutdown: Optional[FixtureControlRequest] = None
        while True:
            try:
                request = self._queue.get_nowait()
            except queue.Empty:
                break
            self._queue.task_done()
            if request.request_type == FixtureControlRequestType.SHUTDOWN:
                retained_shutdown = request
        if retained_shutdown is not None:
            self._queue.put_nowait(retained_shutdown)

    @Slot()
    def request_soft_center(self, *, request_id: str = "") -> None:
        """请求当前轨迹按冻结渐出参数减幅并反馈确认回正。"""

        # 先取得本条轨迹的事件，防止线程完成后误停下一条人工轨迹。
        event = self._current_soft_center_event
        request = self._active_request
        if (request is None or request.request_type != FixtureControlRequestType.TRAJECTORY
                or (request_id and request.request_id != request_id)):
            raise MotionPlatformError("soft center requires an active trajectory")
        event.set()

    @Slot()
    def shutdown(self) -> None:
        self._shutdown_event.set()
        self.stop_sequence()
        try:
            self._queue.put_nowait(FixtureControlRequest(
                uuid.uuid4().hex,
                FixtureControlRequestType.SHUTDOWN,
            ))
        except queue.Full:
            pass

    def run(self) -> None:
        try:
            self._controller.connect()
            self._process_requests()
        except FixtureSessionError as exc:
            self._fail_evidence(str(exc))
        except Exception as exc:
            self.request_failed.emit("", str(exc))
        finally:
            try:
                self._controller.close()
            except FixtureSessionError as exc:
                self._fail_evidence(str(exc))
            except OSError as exc:
                self.request_failed.emit("", str(exc))

    def _process_requests(self) -> None:
        self.connected.emit()
        self.snapshot_changed.emit(self._controller.snapshot)
        while not self._shutdown_event.is_set():
            try:
                request = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if request.request_type == FixtureControlRequestType.SHUTDOWN:
                self._queue.task_done()
                break
            if request.request_type == FixtureControlRequestType.TRAJECTORY:
                # UI 可以独立通知发送进程，逐点证据排队期间也可停止。
                context = multiprocessing.get_context("spawn")
                self._current_stop_event = context.Event()
                self._current_soft_center_event = context.Event()
            if self._shutdown_event.is_set():
                self._queue.task_done()
                break
            self._active_request = request
            self.busy_changed.emit(True)
            self.request_started.emit(request.request_id, request.request_type.value)
            try:
                result = self._execute(request)
            except FixtureSessionError as exc:
                self._fail_evidence(str(exc))
            except Exception as exc:
                self.request_failed.emit(request.request_id, str(exc))
                self._record_control_failure(request, str(exc))
            else:
                self.request_finished.emit(request.request_id, result)
            finally:
                self._active_request = None
                self._queue.task_done()
                self.busy_changed.emit(False)

    def _execute(self, request: FixtureControlRequest):
        if request.request_type == FixtureControlRequestType.ABSOLUTE_POSE:
            if request.target_pose is None:
                raise MotionPlatformError("absolute pose request has no target")
            authorization = request.geo_authorization
            if authorization is None:
                return self._controller.move_to(
                    request.target_pose, duration_ms=request.duration_ms, action="absolute_pose",
                )

            def guard() -> None:
                self.require_confirmed_start(authorization.start)
                if authorization.cancelled.is_set() or time.monotonic_ns() > authorization.execute_before_ns:
                    raise MotionPlatformError("GEO motion authorization has expired")

            return self._controller.move_to(
                request.target_pose, duration_ms=request.duration_ms, action="geo_alignment",
                start_guard=guard,
            )
        if request.request_type == FixtureControlRequestType.CENTER:
            return self._controller.recover_to_center(duration_ms=request.duration_ms)
        if request.request_type == FixtureControlRequestType.HOME:
            return self._controller.home()
        if request.request_type == FixtureControlRequestType.TRAJECTORY:
            if request.trajectory is None:
                raise MotionPlatformError("trajectory request has no profile")
            return MotionTrajectoryRunner(self._controller).run(
                request.trajectory,
                stop_event=self._current_stop_event,
                soft_center_event=self._current_soft_center_event,
                soft_center_phase_callback=self._publish_soft_center_phase,
                preflight=request.trajectory_preflight,
            )
        raise MotionPlatformError("unsupported fixture control request")

    def _publish_soft_center_phase(self, phase: SoftCenterPhase) -> None:
        self.soft_center_phase_changed.emit(phase.value)

    def _handle_snapshot(self, snapshot: MotionPlatformSnapshot) -> None:
        self.snapshot_changed.emit(snapshot)
        if snapshot.state == MotionPlatformState.FAULT and self._recorder is not None:
            error = self._recorder.writer_error
            if error:
                self._fail_evidence(error)

    def _handle_command(self, event: MotionCommandEvent) -> None:
        self._sequence += 1
        self.send_result.emit(event, event.action, self._sequence)

    def _record_control_failure(self, request: FixtureControlRequest, details: str) -> None:
        if self._recorder is None or not self._evidence_ready:
            return
        try:
            self._recorder.record_event(
                "control_failed",
                details,
                details={"request_id": request.request_id, "request_type": request.request_type.value},
            )
        except Exception as exc:
            self._fail_evidence(str(exc))

    def _fail_evidence(self, details: str) -> None:
        # 反馈线程与控制线程都可能首先遇到同一记录故障。
        with self._evidence_lock:
            if not self._evidence_ready:
                return
            self._evidence_ready = False
            self._shutdown_event.set()
            self._current_stop_event.set()
        self.evidence_failed.emit(str(details))


__all__ = ["ControllerFactory", "FixtureControlRequest", "FixtureControlRequestType", "FixtureControlWorker"]
