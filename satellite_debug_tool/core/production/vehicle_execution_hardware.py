"""车载工况的操作与参考证据。车载阶段不占用台架运动租约。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from .fixture_analysis import (
    _euler_zyx_quaternion,
    _quat_multiply,
    _quaternion_to_euler_zyx,
)
from .fixture_runtime import FixtureRuntime, FixtureRuntimeState
from .fixture_telemetry import FixtureAttitudeSample, FixtureAttitudeSource
from .ms6222_debug import Ms6222Conclusion, Ms6222SessionRecorder
from .ms6222_protocol import Ms6222FrameEnvelope, Ms6222GnssRecord, Ms6222InsRecord
from .ms6222_worker import Ms6222SerialWorker
from .power_supply import PowerActionResult, PowerEvidenceLevel, PowerSupplyState

if TYPE_CHECKING:
    from .configuration import ReferenceSensorProfile
    from .execution import ProductionExecution


class VehicleOperatorAction(str, Enum):
    DRIVING_STARTED = "driving_started"
    POWER_OFF = "power_off"
    POWER_ON = "power_on"


@dataclass(frozen=True)
class VehicleReferenceCalibration:
    """终端到 MS-6222 的固定安装旋转及统一真北航向修正。"""

    calibration_id: str
    terminal_to_sensor_rpy_deg: tuple[float, float, float]
    heading_offset_deg: float = 0.0

    def __post_init__(self) -> None:
        if not str(self.calibration_id).strip():
            raise ValueError("Vehicle reference calibration ID is required")
        angles = self.terminal_to_sensor_rpy_deg
        if len(angles) != 3 or any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or abs(value) > 180.0
            for value in (*angles, self.heading_offset_deg)
        ):
            raise ValueError("Vehicle reference calibration requires finite angles within ±180 degrees")

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> VehicleReferenceCalibration:
        angles = payload.get("terminal_to_sensor_rpy_deg")
        if not isinstance(angles, (list, tuple)) or len(angles) != 3:
            raise ValueError("Vehicle reference calibration requires terminal-to-sensor roll, pitch and yaw")
        return cls(
            str(payload.get("calibration_id") or "").strip(),
            (angles[0], angles[1], angles[2]),
            payload.get("heading_offset_deg", 0.0),
        )

    def to_payload(self) -> dict[str, object]:
        return {
            "calibration_id": self.calibration_id,
            "terminal_to_sensor_rpy_deg": list(self.terminal_to_sensor_rpy_deg),
            "heading_offset_deg": self.heading_offset_deg,
        }

    def apply(self, sensor_rpy_deg: Sequence[float]) -> tuple[float, float, float]:
        sensor = _euler_zyx_quaternion(*sensor_rpy_deg)
        mounting = _euler_zyx_quaternion(*self.terminal_to_sensor_rpy_deg)
        north = _euler_zyx_quaternion(0.0, 0.0, self.heading_offset_deg)
        return _quaternion_to_euler_zyx(_quat_multiply(north, _quat_multiply(sensor, mounting)))


@dataclass
class _MotionEvidence:
    confirmed_at_ns: int | None = None
    confirmed_source: str = ""
    first_sample_ns: int | None = None
    last_sample_ns: int | None = None
    sample_count: int = 0
    maximum_speed_m_s: float | None = None

    def record(
        self, timestamp_ns: int, source: str, north: float, east: float,
        std_north: float, std_east: float,
    ) -> None:
        if not all(math.isfinite(value) for value in (north, east, std_north, std_east)):
            return
        if std_north <= 0 or std_east <= 0:
            return
        speed = math.hypot(north, east)
        if self.first_sample_ns is None:
            self.first_sample_ns = timestamp_ns
        self.last_sample_ns = timestamp_ns
        self.sample_count += 1
        if self.maximum_speed_m_s is None or speed > self.maximum_speed_m_s:
            self.maximum_speed_m_s = speed
        if self.confirmed_at_ns is None and speed > math.hypot(std_north, std_east):
            self.confirmed_at_ns = timestamp_ns
            self.confirmed_source = source

    def to_payload(self) -> dict[str, object]:
        return {
            "first_sample_monotonic_ns": self.first_sample_ns,
            "last_sample_monotonic_ns": self.last_sample_ns,
            "sample_count": self.sample_count,
            "max_horizontal_speed_m_s": self.maximum_speed_m_s,
            "first_motion_monotonic_ns": self.confirmed_at_ns,
            "first_motion_source": self.confirmed_source,
        }


class VehicleExecutionHardware(QObject):
    """车辆操作证据、独立 MS-6222 会话和观察窗口的收尾入口。"""

    operator_action_changed = Signal(object)

    def __init__(
        self, execution: ProductionExecution, runtime: FixtureRuntime, reference_profile: ReferenceSensorProfile,
        calibration: VehicleReferenceCalibration, output_dir: Path, *,
        parent=None, worker_factory: Callable[..., Ms6222SerialWorker] = Ms6222SerialWorker,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        super().__init__(parent)
        if reference_profile.calibration_id != calibration.calibration_id:
            raise ValueError("Vehicle reference profile and mounting calibration IDs differ")
        self.execution = execution
        self.runtime = runtime
        self.reference_profile = reference_profile
        self.calibration = calibration
        self.output_dir = Path(output_dir)
        self._worker_factory = worker_factory
        self._clock_ns = clock_ns
        self._raw_enabled = runtime.reference_lease.record_raw
        self._reference_lease = None
        self._worker = None
        self._recorder: Ms6222SessionRecorder | None = None
        self._reference_connected = False
        self._reference: FixtureAttitudeSample | None = None
        self._reference_reason = "Waiting for valid MS-6222 reference"
        self._closed = False
        self._quiesced = False
        self._test_id = ""
        self._action: VehicleOperatorAction | None = None
        self._emitted_action: VehicleOperatorAction | None = None
        self._markers: dict[VehicleOperatorAction, dict[str, object]] = {}
        self._offline: dict[str, int] = {}
        self._online: dict[str, int] = {}
        self._capture: dict[str, int] = {}
        self._motion = _MotionEvidence()
        self._handling_power = False
        self._power_submitted = False
        self._reference_deadline = QTimer(self)
        self._reference_deadline.setSingleShot(True)
        self._reference_deadline.timeout.connect(self._reference_timed_out)

        execution.hardware_requested.connect(self.prepare)
        execution.observation_complete.connect(self.finish)
        execution.motion_precondition_changed.connect(self._emit_action)
        execution.changed.connect(self._execution_changed)
        execution.fixture_ready = self._observation_ready
        execution.preparation_reason = self.preparation_reason
        execution.reference_angles = self.reference_angles

    def start(self) -> None:
        if self._closed or self._reference_lease is not None:
            raise RuntimeError("Vehicle reference owner is not available to start")
        profile = self.reference_profile
        self._reference_lease = self.runtime.reference_lease.acquire(f"batch:{self.execution.batch_id}")
        try:
            recorder = Ms6222SessionRecorder(
                port=profile.serial_port, notes=json.dumps(self.calibration.to_payload()),
                root=self.output_dir / "fixtures" / "vehicle_reference", raw_enabled=self._raw_enabled,
            )
            recorder.start()
            self._recorder = recorder
            self._record("vehicle_reference_started", {
                "port": profile.serial_port,
                "profile_id": profile.profile_id,
                "configured_serial_number": profile.serial_number,
                "calibration": self.calibration.to_payload(),
                "reference_path": recorder.session_dir.relative_to(self.output_dir).as_posix(),
            })
            worker = self._worker_factory(profile.serial_port, baudrate=profile.baud_rate, parent=self)
            self._worker = worker
            if recorder.binary.raw_enabled:
                worker.set_raw_sink(recorder.record_raw)
            worker.frames_received.connect(self._reference_frames)
            worker.connection_changed.connect(self._connection_changed)
            worker.error_occurred.connect(self._reference_error)
            self.runtime.set_state("reference", FixtureRuntimeState.CONNECTING, profile.serial_port)
            self._reference_deadline.start(math.ceil(self.execution.policy.acquisition_timeout_s * 1000))
            worker.start()
        except (RuntimeError, ValueError, OSError):
            self.quiesce()
            self.close()
            raise

    @property
    def expected_operator_action(self) -> VehicleOperatorAction | None:
        if self._quiesced or self._action is None:
            return None
        before_run = not self._markers
        if before_run and not self.reference_ready()[0]:
            return None
        if (
            self._test_id == "locked_drive"
            and self._action is VehicleOperatorAction.DRIVING_STARTED
            and not self.execution.vehicle_start_ready()
        ):
            return None
        if (
            self._action is VehicleOperatorAction.POWER_ON
            and self._offline.keys() != self.execution.sessions.keys()
        ):
            return None
        return self._action

    def reference_ready(self) -> tuple[bool, str]:
        if self.reference_angles(self._clock_ns()) is not None:
            return True, ""
        if self._reference is not None and self._reference.valid:
            return False, "Waiting for fresh MS-6222 reference"
        return False, self._reference_reason

    def _observation_ready(self) -> tuple[bool, str]:
        # 开窗后由逐帧判据记录参考缺口，保留固定观察时段和已确认的性能结果。
        if self.execution.run.observation_started_at is not None:
            return True, ""
        return self.reference_ready()

    def preparation_reason(self) -> str:
        ready, reason = self.reference_ready()
        if not ready:
            return reason
        if self._test_id == "locked_drive" and not self.execution.vehicle_start_ready():
            return "Waiting for initial acquisition confirmation"
        return "Waiting for vehicle operator confirmation"

    def reference_angles(self, now_ns: int) -> tuple[float, float, float] | None:
        sample = self._reference
        if not self._reference_connected or sample is None or not sample.valid:
            return None
        age_ns = int(now_ns) - sample.host_monotonic_ns
        if not 0 <= age_ns <= self.reference_profile.freshness_timeout_s * 1e9:
            return None
        return sample.roll_deg, sample.pitch_deg, sample.yaw_deg

    @Slot(object)
    def prepare(self, request) -> None:
        if self._quiesced:
            return
        self._test_id = str(request.test_id)
        self._markers.clear()
        self._offline.clear()
        self._online.clear()
        self._capture.clear()
        self._motion = _MotionEvidence()
        self._power_submitted = False
        if self._test_id == "locked_drive":
            self._action = VehicleOperatorAction.DRIVING_STARTED
        elif self._test_id == "power_on_drive":
            self._action = VehicleOperatorAction.POWER_OFF
        else:
            self.execution.fail(f"Unsupported vehicle scenario: {self._test_id}")
            return
        self.runtime.set_state("vehicle", FixtureRuntimeState.CONFIGURED, "Waiting for vehicle operator confirmation")
        self._emit_action()

    def record_operator_action(self, action: VehicleOperatorAction | str) -> None:
        self._accept_action(VehicleOperatorAction(action), self._clock_ns(), "operator", {})

    def record_power_transition(
        self, action: VehicleOperatorAction | str, observed_monotonic_ns: int, evidence: PowerActionResult,
    ) -> None:
        action = VehicleOperatorAction(action)
        enabled = action is VehicleOperatorAction.POWER_ON
        states = (
            (PowerSupplyState.ON_CONFIRMED,) if enabled
            else (PowerSupplyState.OFF_CONFIRMED, PowerSupplyState.READY_OFF)
        )
        level = PowerEvidenceLevel.VOLTAGE_CONFIRMED if enabled else PowerEvidenceLevel.OUTPUT_STATE_CONFIRMED
        if (
            action not in {VehicleOperatorAction.POWER_OFF, VehicleOperatorAction.POWER_ON}
            or not isinstance(evidence, PowerActionResult)
            or evidence.state not in states or evidence.evidence_level is not level
            or evidence.output_enabled is not enabled
            or evidence.protection_tripped or evidence.questionable_condition
            or not math.isfinite(evidence.measurement.voltage_v)
        ):
            raise ValueError("Measured vehicle power transition requires a matching verified OFF/ON receipt")
        self._accept_action(action, observed_monotonic_ns, "measured_power", asdict(evidence))

    def _accept_action(
        self, action: VehicleOperatorAction, timestamp_ns: int, source: str, evidence: Mapping[str, Any],
    ) -> None:
        if action is not self.expected_operator_action:
            raise ValueError("Vehicle operator action is not ready")
        previous = max((int(item["host_monotonic_ns"]) for item in self._markers.values()), default=0)
        if not previous < timestamp_ns <= self._clock_ns():
            raise ValueError("Vehicle operator actions require ordered observations")
        marker = {
            "action": action.value,
            "source": source,
            "host_monotonic_ns": timestamp_ns,
            "evidence": dict(evidence),
        }
        self._record("vehicle_operator_action", marker, timestamp_ns=timestamp_ns)
        self._markers[action] = marker
        if action is VehicleOperatorAction.POWER_OFF:
            self._action = VehicleOperatorAction.DRIVING_STARTED
            self.execution.prepare_power_cycle()
        elif action is VehicleOperatorAction.DRIVING_STARTED and self._test_id == "power_on_drive":
            self._action = VehicleOperatorAction.POWER_ON
        elif action is VehicleOperatorAction.DRIVING_STARTED:
            self._action = None
            self.runtime.set_state("vehicle", FixtureRuntimeState.RUNNING, "Vehicle start marked by operator")
            self.execution.confirm_hardware(self._test_id, self._window_evidence())
        else:
            self._action = None
            self._prepare_power_recovery(timestamp_ns)
        self._emit_action()

    def _prepare_power_recovery(self, timestamp_ns: int) -> None:
        self._handling_power = True
        try:
            for session in self.execution.sessions.values():
                session.prepare_capture_after_power_cycle(timestamp_ns)
        except (RuntimeError, ValueError, OSError) as exc:
            self.execution.fail(str(exc))
        finally:
            self._handling_power = False
        self._try_power_recovery()

    def _try_power_recovery(self) -> None:
        power_on = self._markers.get(VehicleOperatorAction.POWER_ON)
        if self._quiesced or self._handling_power or power_on is None or self._power_submitted:
            return
        self._handling_power = True
        try:
            boundary_ns = int(power_on["host_monotonic_ns"])
            now_ns = self._clock_ns()
            for serial, session in self.execution.sessions.items():
                runtime_time = session.runtime.last_valid_record_at if session.runtime is not None else None
                recent_record_ns = (
                    int(runtime_time * 1e9) if runtime_time is not None
                    else session.last_seen_monotonic_ns
                )
                if recent_record_ns <= boundary_ns or not session.is_online(now_monotonic_ns=now_ns):
                    continue
                if serial not in self._online:
                    self._online[serial] = recent_record_ns
                    self._record("vehicle_device_online", {"serial_number": serial}, timestamp_ns=recent_record_ns)
                if session.capture_ready and serial not in self._capture:
                    self._capture[serial] = now_ns
                    self._record("vehicle_capture_restored", {"serial_number": serial}, timestamp_ns=now_ns)
            reference_ready, _reason = self.reference_ready()
            if (
                self._capture.keys() == self.execution.sessions.keys()
                and reference_ready and self._reference.host_monotonic_ns > boundary_ns
                and all(session.capture_ready and session.is_online(now_monotonic_ns=now_ns)
                        for session in self.execution.sessions.values())
            ):
                self._power_submitted = True
                self.runtime.set_state("vehicle", FixtureRuntimeState.RUNNING, "Vehicle capture restored")
                self.execution.confirm_hardware(self._test_id, self._window_evidence())
        finally:
            self._handling_power = False

    def _observe_power_offline(self) -> None:
        if VehicleOperatorAction.POWER_OFF not in self._markers or VehicleOperatorAction.POWER_ON in self._markers:
            return
        now_ns = self._clock_ns()
        for serial, session in self.execution.sessions.items():
            if serial not in self._offline and not session.is_online(now_monotonic_ns=now_ns):
                self._offline[serial] = now_ns
                self._record("vehicle_device_offline", {"serial_number": serial}, timestamp_ns=now_ns)

    def _window_evidence(self) -> dict[str, object]:
        evidence = {
            "vehicle_start": self._markers[VehicleOperatorAction.DRIVING_STARTED],
            "reference_session": self._recorder.session_id if self._recorder is not None else "",
            "reference_calibration_id": self.calibration.calibration_id,
        }
        if self._test_id == "power_on_drive":
            power_on = self._markers[VehicleOperatorAction.POWER_ON]
            timestamp_ns = int(power_on["host_monotonic_ns"])
            evidence.update({
                "power_off": self._markers[VehicleOperatorAction.POWER_OFF],
                "output": power_on,
                "power_restored_monotonic_ns": timestamp_ns,
                "physical_power_on_monotonic_ns": timestamp_ns if power_on["source"] == "measured_power" else None,
                "power_on_time_source": power_on["source"],
                "devices_offline_monotonic_ns": dict(self._offline),
                "devices_online_monotonic_ns": dict(self._online),
                "captures_restored_monotonic_ns": dict(self._capture),
            })
        return evidence

    @Slot(str)
    def finish(self, test_id: str) -> None:
        if self._quiesced or test_id != self._test_id:
            return
        try:
            motion = self._motion.to_payload()
            quality = [] if self._motion.confirmed_at_ns is not None else ["vehicle_motion_evidence_missing"]
            self._record("vehicle_observation_finished", {
                "motion": motion,
                "quality_reasons": quality,
            })
            self.execution.finish_observation({
                **self._window_evidence(), "motion": motion, "quality_reasons": quality,
            })
        except (RuntimeError, ValueError, OSError) as exc:
            self.execution.fail(str(exc))

    @Slot(object)
    def _execution_changed(self, _progress) -> None:
        if self._quiesced:
            return
        try:
            self._observe_power_offline()
            self._try_power_recovery()
            reference_ready, reason = self.reference_ready()
            if self._reference_connected and not reference_ready:
                self.runtime.set_state("reference", FixtureRuntimeState.CONNECTED, reason)
                if self.execution.run.observation_started_at is None and not self._reference_deadline.isActive():
                    self._reference_deadline.start(math.ceil(self.execution.policy.acquisition_timeout_s * 1000))
            self._emit_action()
        except (RuntimeError, ValueError, OSError) as exc:
            self.execution.fail(str(exc))

    @Slot()
    def _emit_action(self) -> None:
        action = self.expected_operator_action
        if action is not self._emitted_action:
            self._emitted_action = action
            self.operator_action_changed.emit(action)

    @Slot(bool, str)
    def _connection_changed(self, connected: bool, port: str) -> None:
        if self._quiesced:
            return
        self._reference = None
        self._reference_connected = connected
        self._reference_reason = "Waiting for valid MS-6222 reference" if connected else "MS-6222 reference disconnected"
        state = FixtureRuntimeState.CONNECTED if connected else FixtureRuntimeState.FAULT
        self.runtime.set_state("reference", state, port)
        try:
            self._record("vehicle_reference_connection", {"connected": connected, "port": port})
        except RuntimeError as exc:
            self.execution.fail(str(exc))
            return
        if not connected:
            self.execution.fail(self._reference_reason)
        self._emit_action()

    @Slot(str)
    def _reference_error(self, reason: str) -> None:
        if self._quiesced:
            return
        self._reference_connected = False
        self._reference_reason = reason
        self.runtime.set_state("reference", FixtureRuntimeState.FAULT, reason)
        try:
            self._record("vehicle_reference_error", {"reason": reason})
        finally:
            self.execution.fail(reason)

    @Slot()
    def _reference_timed_out(self) -> None:
        ready, reason = self.reference_ready()
        if not self._quiesced and not ready:
            self._reference_error(reason)

    @Slot(object)
    def _reference_frames(self, frames: tuple) -> None:
        source = self.sender()
        for frame in frames:
            if source is not self._worker:
                return
            self._reference_frame(frame)

    def _reference_frame(self, envelope: Ms6222FrameEnvelope) -> None:
        if self._quiesced or not self._reference_connected:
            return
        try:
            self._apply_reference_frame(envelope)
        except (RuntimeError, ValueError, OSError) as exc:
            self._reference_error(str(exc))

    def _apply_reference_frame(self, envelope: Ms6222FrameEnvelope) -> None:
        record = envelope.record
        if envelope.valid:
            self._record_motion(envelope)
        if not isinstance(record, Ms6222InsRecord):
            self._recorder.record_frame(envelope)
            return
        now_ns = envelope.host_monotonic_ns
        if self._reference is not None and now_ns < self._reference.host_monotonic_ns:
            self._recorder.record_frame(envelope, eligible=False)
            return
        raw_angles = (record.roll_deg, record.pitch_deg, record.yaw_deg)
        uncertainties = (record.roll_std_deg, record.pitch_std_deg, record.yaw_std_deg)
        valid = (
            envelope.valid and record.gnss_state in {1, 3}
            and all(math.isfinite(angle) for angle in raw_angles)
            and all(math.isfinite(value) and 0 <= value <= self.reference_profile.max_attitude_std_deg
                    for value in uncertainties)
        )
        self._recorder.record_frame(envelope, eligible=valid)
        roll, pitch, yaw = self.calibration.apply(raw_angles) if valid else (None, None, None)
        self._reference_reason = "" if valid else "Waiting for valid MS-6222 reference"
        self._reference = FixtureAttitudeSample(
            source=FixtureAttitudeSource.MS6222_TRUE_HEADING,
            host_monotonic_ns=now_ns, host_wall_time_ns=envelope.host_wall_time_ns,
            roll_deg=roll, pitch_deg=pitch, yaw_deg=yaw, valid=valid,
            invalid_reason="" if valid else "reference_quality_invalid",
            quality={"coordinate_frame": "terminal_frd_true_north"},
            fixture_profile_id=self.reference_profile.profile_id,
            calibration_id=self.calibration.calibration_id,
            control_session_id=self._recorder.session_id,
        )
        self.runtime.telemetry.publish(self._reference)
        if self.reference_ready()[0]:
            self._reference_deadline.stop()
            self.runtime.set_state("reference", FixtureRuntimeState.READY, self.calibration.calibration_id)
        else:
            self.runtime.set_state("reference", FixtureRuntimeState.CONNECTED, self._reference_reason)
        self._try_power_recovery()
        self._emit_action()

    def _record_motion(self, envelope: Ms6222FrameEnvelope) -> None:
        started = self.execution.run.observation_started_at
        deadline = self.execution.run.observation_deadline
        stamp = envelope.host_monotonic_ns
        if started is None or deadline is None or not started * 1e9 <= stamp <= deadline * 1e9:
            return
        record = envelope.record
        if isinstance(record, Ms6222GnssRecord) and 1 <= record.fix_sign <= 7:
            self._motion.record(
                stamp, "ms6222_gnss", record.velocity_n_m_s, record.velocity_e_m_s,
                record.velocity_n_std, record.velocity_e_std,
            )
        elif isinstance(record, Ms6222InsRecord) and record.gnss_state in {1, 3}:
            self._motion.record(
                stamp, "ms6222_ins", record.velocity_n_m_s, record.velocity_e_m_s,
                record.velocity_n_std, record.velocity_e_std,
            )

    def _record(
        self, event_type: str, evidence: Mapping[str, Any], *, timestamp_ns: int | None = None,
    ) -> None:
        payload = {"test_id": self._test_id, **evidence}
        if timestamp_ns is not None:
            payload["observed_monotonic_ns"] = timestamp_ns
        try:
            self.execution.store.record_event(self.execution.batch_id, event_type, payload)
        except sqlite3.Error as exc:
            raise RuntimeError(f"Vehicle evidence event could not be saved: {event_type}") from exc

    def quiesce(self) -> None:
        self._quiesced = True
        self._reference_deadline.stop()
        self._emit_action()

    def close(self) -> None:
        if self._closed:
            return
        self.quiesce()
        worker = self._worker
        if worker is not None:
            worker.stop()
            if not worker.wait(2000):
                raise RuntimeError("Vehicle MS-6222 worker is still stopping")
            worker.deleteLater()
            self._worker = None
        self.runtime.reference_lease.release(self._reference_lease)
        self._reference_lease = None
        self._reference_connected = False
        self._closed = True
        self.runtime.set_state("reference", FixtureRuntimeState.CONFIGURED, self.reference_profile.serial_port)
        self.runtime.set_state("vehicle", FixtureRuntimeState.CONFIGURED, "")
        recorder = self._recorder
        if recorder is not None:
            summary: dict[str, object] = {
                "reference_path": recorder.session_dir.relative_to(self.output_dir).as_posix(),
            }
            try:
                result = recorder.complete(
                    conclusion=Ms6222Conclusion.INCONCLUSIVE,
                    notes="Vehicle reference evidence; device verdicts are stored in batch attempts",
                    statistics=None if worker is None else worker.statistics(),
                )
                summary.update(status=result.status, reason=recorder.writer_error)
            except (RuntimeError, OSError, ValueError) as exc:
                summary.update(status="incomplete", reason=str(exc))
            self._record("vehicle_reference_finished", summary)
