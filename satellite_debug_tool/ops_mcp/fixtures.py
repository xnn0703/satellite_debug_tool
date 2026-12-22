"""运维夹具接口。连接、记录、运动与收尾均由已有工作区及其租约管理。"""
from __future__ import annotations

from dataclasses import asdict, replace
from math import isfinite
from uuid import uuid4

from PySide6.QtCore import QObject, QThreadPool, Signal, Slot

from satellite_debug_tool.core.motion_platform import SineAxis, SineTrajectory, solve_actuator_targets
from satellite_debug_tool.core.motion_platform.lingjing_protocol import RUNNING_SYSTEM_STATE
from satellite_debug_tool.core.production import FixtureSessionConclusion, Ms6222Conclusion
from satellite_debug_tool.core.tcp_shell.transport import list_serial_ports

READ = {"ms6222_ports", "ms6222_status", "motion_profiles", "motion_status"}
WRITE = {
    "ms6222_connect", "ms6222_disconnect", "ms6222_capture_start", "ms6222_capture_stop",
    "motion_connect", "motion_disconnect", "motion_pose", "motion_center",
    "motion_preflight", "motion_run", "motion_soft_stop",
}
_SAFETY = {"area_clear", "emergency_stop_available", "fixture_secured"}


def _keys(params: dict, *required: str, optional: tuple = ()) -> None:
    if set(required) - params.keys() or params.keys() - set(required) - set(optional):
        raise ValueError("invalid_fixture_parameters")


def _number(value: object, low: float, high: float) -> float:
    if type(value) not in (int, float) or not low <= value <= high or not isfinite(value):
        raise ValueError("invalid_motion_value")
    return float(value)


def _axis(params: dict | None) -> SineAxis:
    if params is None:
        return SineAxis(0, 0, enabled=False)
    if not isinstance(params, dict):
        raise ValueError("invalid_motion_axis")
    _keys(params, "amplitude_deg", "frequency_hz", optional=("phase_deg",))
    return SineAxis(
        _number(params["amplitude_deg"], 0, 180), _number(params["frequency_hz"], 0, 10),
        _number(params.get("phase_deg", 0), -360, 360),
    )


def _trajectory(params: dict, z_mm: float) -> SineTrajectory:
    _keys(params, "session_id", "ramp_in_s", "steady_duration_s", "ramp_out_s",
          optional=("roll", "pitch", "yaw"))
    trajectory = SineTrajectory(
        ramp_in_s=_number(params["ramp_in_s"], 0, 600),
        steady_duration_s=_number(params["steady_duration_s"], 0.1, 600),
        ramp_out_s=_number(params["ramp_out_s"], 0.1, 600),
        roll=_axis(params.get("roll")), pitch=_axis(params.get("pitch")), yaw=_axis(params.get("yaw")),
        work_z_mm=z_mm, profile_id="mcp-" + uuid4().hex,
    )
    if trajectory.total_duration_s > 600:
        raise ValueError("trajectory_duration_exceeded")
    trajectory.validate()
    return trajectory


def _json(value):
    if isinstance(value, float) and not isfinite(value):
        return None
    if isinstance(value, (tuple, list)):
        return [_json(item) for item in value]
    if isinstance(value, dict):
        return {key: _json(item) for key, item in value.items()}
    return value


class Handler(QObject):
    _compiled = Signal(str, object, str)

    def __init__(self, window) -> None:
        super().__init__()
        self.window = window
        self.runtime = window._fixture_runtime
        self._ms_handle = None
        self._capture = None
        self._closing = False
        self._session_id = ""
        self._session_dir = ""
        self._control = None
        self._error = ""
        self._action = {}
        self._plan = {}
        self._checked = None
        self._compiled.connect(self._on_compiled)

    @property
    def _ms(self):
        return getattr(self.window._production, "_ms6222_debug", None)

    @property
    def _motion(self):
        return getattr(self.window._customer._fixture_dialog, "workspace", None)

    def serial_port_in_use(self, port: str) -> bool:
        pages = (self._motion, getattr(self.window._production, "_fixture_debug", None))
        workers = [getattr(self._ms, "_worker", None), *(getattr(page, "_ms_worker", None) for page in pages)]
        known = {worker.port for worker in workers if worker is not None}
        # 批次独占租约时，运行时可能尚未发布端口。
        return port in known or bool(self.runtime.reference_owner and not known)

    def shutdown(self) -> bool:
        # 工作区保留自己的退出确认和清理逻辑，MCP 不主动结束人工会话。
        return self._plan.get("state") != "checking" and not (
            self._owns_motion() and (self._motion._control_busy or self._pending()
                                     or (self._control.request_pending and self._control.isRunning()))
        )

    def dispatch(self, method: str, params: dict) -> dict:
        if method not in READ | WRITE:
            raise ValueError("unknown_method")
        if method in READ:
            _keys(params)
        try:
            if method.startswith("ms6222_"):
                return _json(self._reference(method, params))
            return _json(self._platform(method, params))
        except (OSError, RuntimeError) as exc:
            if method.startswith("motion_"):
                self._error = str(exc)
            raise ValueError("fixture_request_failed") from exc

    def _owns_reference(self) -> bool:
        page = self._ms
        return bool(page and page._worker and self._ms_handle is not None
                    and page._lease_handle == self._ms_handle and self.runtime.reference_lease.held_by(self._ms_handle))

    def _ms_status(self) -> dict:
        page = self._ms
        worker = page._worker if page else None
        owned = self._owns_reference()
        capture = "idle"
        if page:
            capture = ("recording" if page.session_active else "finalizing" if page._finalizer
                       else page.capture_result or "idle")
        return dict(
            owner=self.runtime.reference_owner, connection_id=self._ms_handle.token if owned else None,
            port=worker.port if worker else None, opening=bool(worker and not page._connected and not page.last_error
                                                           and not (owned and self._closing)),
            connected=bool(worker and page._connected), closing=owned and self._closing,
            attitude=asdict(self.runtime.telemetry.reference_readout()),
            statistics=asdict(page._latest_statistics) if worker and page._latest_statistics else None,
            capture=capture, capture_id=self._capture.session_id if owned and self._capture
            and page._recorder is self._capture else None,
            evidence_dir=str(page._session_path) if page and page._session_path else None,
            last_error=page.last_error if page else "",
        )

    def _reference(self, method: str, p: dict) -> dict:
        if method == "ms6222_ports":
            return dict(ports=sorted(set(list_serial_ports())), owner=self.runtime.reference_owner)
        if method == "ms6222_status":
            return self._ms_status()
        if method == "ms6222_connect":
            _keys(p, "port")
            port = p["port"]
            if not isinstance(port, str) or not port or port not in list_serial_ports():
                raise ValueError("unknown_serial_port")
            server = self.window._mcp_server
            if self.window._customer.shell_dialog_open() or (
                server and server.shell_active() and server.shell.target.get("port") == port
            ):
                raise ValueError("shell_busy")
            if self.runtime.reference_owner:
                raise ValueError("ms6222_busy")
            page = self.window._ensure_production_workspace()._ensure_ms6222_debug()
            if page.connection_active or page.session_active or page._finalizer:
                raise ValueError("ms6222_busy")
            page.connect_port(port)
            if page._worker is None:
                raise ValueError("ms6222_connect_failed")
            self._ms_handle = page._lease_handle
            self._closing = False
            self._capture = None
            return self._ms_status()

        page = self._ms
        if not self._owns_reference() or p.get("connection_id") != self._ms_handle.token:
            raise ValueError("ms6222_connection_mismatch")
        if self._closing or page._finalizer:
            raise ValueError("ms6222_busy")
        if method == "ms6222_capture_stop":
            _keys(p, "connection_id", "capture_id")
            if self._capture is None or page._recorder is not self._capture or p["capture_id"] != self._capture.session_id:
                raise ValueError("ms6222_capture_mismatch")
            page._finish_capture(conclusion=Ms6222Conclusion.INCONCLUSIVE)
        else:
            _keys(p, "connection_id")
            if page.session_active:
                raise ValueError("ms6222_capture_active")
            if method == "ms6222_disconnect":
                self._closing = True
                page._worker.stop()
            else:
                if not page._connected:
                    raise ValueError("ms6222_not_connected")
                page._start_capture(operator="MCP")
                self._capture = page._recorder
                if self._capture is None:
                    raise ValueError("ms6222_capture_failed")
        return self._ms_status()

    def _owns_motion(self) -> bool:
        page = self._motion
        return bool(page and page.session_active and self._control is not None
                    and page._control is self._control and page._control_session_id == self._session_id)

    def _pending(self) -> bool:
        return self._action.get("state") in {"submitted", "running", "stopping"}

    def _motion_status(self) -> dict:
        page = self._motion
        if not page or not page.session_active:
            page = getattr(self.window._production, "_fixture_debug", None)
        control = page._control if page else None
        snapshot = control.controller.snapshot if control else None
        owned = self._owns_motion()
        result = getattr(self._motion, "last_session_result", None)
        return dict(
            owner=self.runtime.motion_owner, session_id=self._session_id if owned else None,
            profile_id=page.profile.profile_id if control else None,
            feedback=asdict(snapshot) if snapshot else None,
            busy=bool(control and (page._control_busy or control.request_pending or (owned and self._pending()))),
            finalizing=bool(page and (page._finish_after_control or page._finalizer)),
            safety_confirmed=bool(control and all(check.isChecked() for check in page._safety_checks)),
            evidence_dir=self._session_dir or None,
            evidence_status=result[1] if result and result[0] == self._session_id else None,
            action=self._action, preflight=self._plan if owned else {},
            last_error=(result[2] if result and result[0] == self._session_id and result[2]
                        else (page.control_error if owned and page.control_error else self._error)),
        )

    def _platform(self, method: str, p: dict) -> dict:
        if method == "motion_status":
            return self._motion_status()
        if method == "motion_profiles":
            page = self._motion
            selected = (page.profile.profile_id if page and page.profile
                        else self.window._settings.get("production.fixture_profile_id", ""))
            return dict(selected=selected, profiles=[
                dict(profile_id=x.profile_id, sha256=x.sha256, revision=x.revision, model_id=x.model_id,
                     controller_ipv4=x.controller_ipv4, command_port=x.command_port, local_ipv4=x.local_ipv4,
                     feedback_port=x.feedback_port, center_pose=asdict(x.center_pose),
                     minimum_duration_ms=x.minimum_duration_ms,
                     limits={key: asdict(limit) for key, limit in x.axis_limits.items()})
                for x in self.runtime.profile_store.list_profiles()
            ])
        if method == "motion_connect":
            return self._connect(p)
        if not self._owns_motion() or p.get("session_id") != self._session_id:
            raise ValueError("motion_session_mismatch")
        page = self._motion
        if page._finish_after_control or page._finalizer:
            raise ValueError("motion_finalizing")
        if method == "motion_soft_stop":
            _keys(p, "session_id", "request_id")
            if (self._action.get("method") != "motion_run" or self._action.get("state") != "running"
                    or self._action["request_id"] != p["request_id"] or page._soft_center_requested):
                raise ValueError("motion_request_mismatch")
            page._stop_sequence(request_id=p["request_id"])
            if not page._soft_center_requested:
                raise ValueError("motion_stop_unavailable")
            self._action["state"] = "stopping"
            return self._motion_status()
        if (self._pending() or page._control_busy or self._control.request_pending
                or page._geo_active or page._outer_loop.active
                or page._guided_calibration or page._qualification_start_pending
                or (page._qualification and page._qualification.active) or self._plan.get("state") == "checking"):
            raise ValueError("motion_busy")
        if method == "motion_disconnect":
            _keys(p, "session_id")
            page._begin_session_finish(conclusion=FixtureSessionConclusion.INCONCLUSIVE, notes="MCP")
            self._checked = None
            return self._motion_status()
        if not all(check.isChecked() for check in page._safety_checks):
            raise ValueError("motion_safety_required")
        control = page._require_control()
        snapshot = control.controller.snapshot
        if method == "motion_run":
            _keys(p, "session_id", "fingerprint")
            checked = self._checked
            if (not checked or p["fingerprint"] != checked.fingerprint
                    or snapshot.generation != self._plan["generation"]):
                raise ValueError("motion_preflight_mismatch")
        if (not snapshot.ready or snapshot.feedback_age_ms is None
                or not 0 <= snapshot.feedback_age_ms <= control.controller.config.feedback_fresh_ms
                or snapshot.system_state != RUNNING_SYSTEM_STATE or snapshot.servo_error_codes != (0,) * 6):
            raise ValueError("motion_feedback_unavailable")
        if method == "motion_preflight":
            self._checked = None
            self._plan = {}
            trajectory = _trajectory(p, page.profile.center_pose.z_mm)
            self._plan = dict(state="checking", generation=snapshot.generation, trajectory=asdict(trajectory))
            session_id = self._session_id

            def compile_plan() -> None:
                try:
                    checked = control.preflight_trajectory(trajectory)
                except Exception as exc:
                    self._compiled.emit(session_id, None, str(exc))
                else:
                    self._compiled.emit(session_id, checked, "")

            QThreadPool.globalInstance().start(compile_plan)
            return self._motion_status()
        if method == "motion_run":
            request_id = control.submit_trajectory(checked.trajectory, preflight=checked)
            self._plan["state"] = "submitted"
        else:
            axes = ("roll_deg", "pitch_deg", "yaw_deg") if method == "motion_pose" else ()
            _keys(p, "session_id", "duration_ms", *axes)
            duration = p["duration_ms"]
            if type(duration) is not int or not page.profile.minimum_duration_ms <= duration <= 600000:
                raise ValueError("invalid_motion_duration")
            if axes:
                pose = replace(page.profile.center_pose, **{name: _number(p[name], -180, 180) for name in axes})
                solve_actuator_targets(control.controller.config, pose)
                request_id = control.submit_pose(pose, total_duration_ms=duration)
            else:
                request_id = control.submit_center(duration_ms=duration)
            self._plan = {}
        self._checked = None
        self._error = ""
        self._action = dict(method=method, request_id=request_id, state="submitted")
        return self._motion_status()

    def _connect(self, p: dict) -> dict:
        _keys(p, "profile_id", "sha256", *_SAFETY)
        if any(p[name] is not True for name in _SAFETY):
            raise ValueError("motion_safety_required")
        if self.runtime.motion_owner or self._plan.get("state") == "checking":
            raise ValueError("motion_busy")
        if not any(x.profile_id == p["profile_id"] and x.sha256 == p["sha256"]
                   for x in self.runtime.profile_store.list_profiles()):
            raise ValueError("motion_profile_mismatch")
        self.window._customer.open_fixture_dialog()
        page = self._motion
        if not page or not page.profile or page.profile.profile_id != p["profile_id"] or page.profile.sha256 != p["sha256"]:
            raise ValueError("motion_profile_mismatch")
        self._session_dir = str(page.start_agent_session(**{key: p[key] for key in _SAFETY}))
        self._session_id = page._control_session_id
        self._error = ""
        self._action = {}
        self._checked = None
        self._plan = {}
        self._control = page._control
        self._control.request_started.connect(self._started)
        self._control.request_finished.connect(self._finished)
        self._control.request_failed.connect(self._failed)
        self._control.evidence_failed.connect(self._evidence_failed)
        self._control.soft_center_phase_changed.connect(self._phase)
        return self._motion_status()

    @Slot(str, object, str)
    def _on_compiled(self, session_id, checked, error) -> None:
        if not self._owns_motion() or self._session_id != session_id or checked is None:
            self._plan = dict(state="failed", error=error or "motion_session_changed")
            return
        self._checked = checked
        self._plan.update(state="ready", fingerprint=checked.fingerprint, limiting_axis=checked.limiting_axis,
                          minimum_extension_mm=checked.minimum_extension_mm,
                          minimum_remaining_extension_mm=checked.minimum_remaining_extension_mm)

    @Slot(str, str)
    def _started(self, request_id: str, kind: str) -> None:
        if self.sender() == self._control and request_id == self._action.get("request_id"):
            self._action["state"] = "running"

    @Slot(str, object)
    def _finished(self, request_id: str, result) -> None:
        if self.sender() == self._control and request_id == self._action.get("request_id"):
            self._action.update(state="finished", result=asdict(result))

    @Slot(str)
    def _phase(self, phase: str) -> None:
        if self.sender() == self._control and self._pending():
            self._action["phase"] = phase

    @Slot(str, str)
    def _failed(self, request_id: str, details: str) -> None:
        if self.sender() == self._control:
            if not request_id:
                self._error = details
            elif request_id == self._action.get("request_id"):
                self._action.update(state="failed", error=details)

    @Slot(str)
    def _evidence_failed(self, details: str) -> None:
        if self.sender() == self._control:
            self._error = details
            if self._pending():
                self._action.update(state="failed", error=details)
