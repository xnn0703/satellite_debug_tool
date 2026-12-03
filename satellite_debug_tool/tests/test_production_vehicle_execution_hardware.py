"""车辆工况使用独立参考和操作员证据，并按本次窗口结算。"""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QObject, Signal
import pytest

from satellite_debug_tool.core.production.configuration import ReferenceSensorProfile
from satellite_debug_tool.core.production.execution import ProductionExecution
from satellite_debug_tool.core.production.fixture_runtime import FixtureRuntime
from satellite_debug_tool.core.production.ms6222_protocol import (
    Ms6222FrameEnvelope,
    Ms6222FrameType,
    Ms6222InsRecord,
    Ms6222ParserStatistics,
)
from satellite_debug_tool.core.production.ms6222_worker import Ms6222WorkerStatistics
from satellite_debug_tool.core.production.power_supply import (
    PowerActionResult,
    PowerEvidenceLevel,
    PowerMeasurement,
    PowerSupplyState,
)
from satellite_debug_tool.core.production.recipe import ProductionRecipe
from satellite_debug_tool.core.production.result_store import ProductionResultStore
from satellite_debug_tool.core.production.tracking_criteria import TrackingCriteriaPolicy
from satellite_debug_tool.core.production.vehicle_execution_hardware import (
    VehicleExecutionHardware,
    VehicleOperatorAction,
    VehicleReferenceCalibration,
)
from satellite_debug_tool.core.protocol import ServiceFastState
from satellite_debug_tool.tests.test_production_recipe import valid_recipe


class _Worker(QObject):
    frame_received = Signal(object)
    invalid_frame_received = Signal(object)
    connection_changed = Signal(bool, str)
    error_occurred = Signal(str)

    def __init__(self, port: str, *, baudrate: int, parent=None) -> None:
        super().__init__(parent)
        self.port = port
        self.running = False

    def start(self) -> None:
        self.running = True
        self.connection_changed.emit(True, self.port)

    def stop(self) -> None:
        self.running = False

    def wait(self, _milliseconds: int) -> bool:
        return not self.running

    def statistics(self) -> Ms6222WorkerStatistics:
        return Ms6222WorkerStatistics(Ms6222ParserStatistics(), False, 0.0, 0.0, 0.0, 0.0, 0.0)


class _Core(QObject):
    record_received = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.generation = 1
        self.product_store = SimpleNamespace(telemetry_epoch=1)


class _Session:
    serial_number = "AFD01B2-001"
    device_uid = "003500263133510D38363433"
    runtime = None

    def __init__(self) -> None:
        self.core = _Core()
        self.online = True
        self.capture_ready = True
        self.last_seen_monotonic_ns = 0
        self.recovery_markers = []

    def is_online(self, *, now_monotonic_ns=None) -> bool:
        return self.online

    def prepare_capture_after_power_cycle(self, time_ns: int) -> None:
        self.recovery_markers.append(time_ns)
        self.capture_ready = False


class _VehicleBench:
    def __init__(self, path: Path, items: tuple[str, ...]) -> None:
        recipe_data = valid_recipe(duration_s=10)
        recipe_data["tests"] = {item: {"enabled": True, "duration_s": 10} for item in items}
        recipe_data["duration_policy"]["tracking_criteria"] = replace(
            TrackingCriteriaPolicy(), acquisition_timeout_s=4, acquisition_stable_s=1,
            recovery_stable_s=1, maximum_sample_gap_s=1,
        ).to_payload()
        recipe = ProductionRecipe.from_mapping(recipe_data)
        self.store = ProductionResultStore(path / "batch.sqlite3")
        self.store.create_batch("vehicle-run", recipe, operator="测试", output_dir=path)
        self.session = _Session()
        self.store.register_device(
            "vehicle-run", serial_number=self.session.serial_number, slot=1,
            hardware_type="AFD01B2", device_uid=self.session.device_uid,
        )
        self.store.start_batch("vehicle-run", (self.session.serial_number,), items)
        self.clock_ns = 100_000_000_000
        self.execution = ProductionExecution(
            self.store, "vehicle-run", recipe, SimpleNamespace(), (self.session,),
            clock=lambda: self.clock_ns / 1e9,
        )
        self.reference = ReferenceSensorProfile(
            "vehicle-ms", 1, "车载参考", "ms6222_serial_v1",
            "vehicle-reference-test", 460800, "car", calibration_id="vehicle-alignment",
        )
        self.runtime = FixtureRuntime()
        self.owner = VehicleExecutionHardware(
            self.execution, self.runtime, self.reference,
            VehicleReferenceCalibration("vehicle-alignment", (0.0, 0.0, 0.0), 10.0), path,
            worker_factory=_Worker, clock_ns=lambda: self.clock_ns,
        )
        self.owner.start()
        self.worker = self.owner._worker
        self.execution.start()

    def advance(self, *, speed_m_s: float = 5.0, has_reference: bool = True) -> None:
        self.clock_ns += 250_000_000
        if has_reference:
            self.worker.frame_received.emit(self.reference_frame(speed_m_s))
        if self.session.online:
            self.session.last_seen_monotonic_ns = self.clock_ns
            self.session.core.record_received.emit(ServiceFastState(
                schema=1, timestamp=self.clock_ns // 1_000_000, valid_mask=0xFFFF,
                control_mode=1, tracking_phase=3, locked=True, navigation_state=3,
                gnss_fix=2, tx_enabled=False, roll_deg=0.0, pitch_deg=0.0, yaw_deg=10.0,
                beam_az_deg=0.0, beam_el_deg=0.0, snr_db=8.0,
            ))
        self.execution.tick()

    def reference_frame(self, speed_m_s: float) -> Ms6222FrameEnvelope:
        record = Ms6222InsRecord(
            gps_week=1, gps_ms=2, message_sequence=3, time_state=1, gnss_state=3, fix_type=2,
            ekf_state=1, latitude_deg=0, longitude_deg=0, altitude_m=0, height_m=0,
            velocity_n_m_s=speed_m_s, velocity_e_m_s=0, velocity_u_m_s=0,
            roll_deg=0, pitch_deg=0, yaw_deg=0, latitude_std=1, longitude_std=1, altitude_std=1,
            velocity_n_std=0.3, velocity_e_std=0.3, velocity_u_std=0.3,
            roll_std_deg=0.1, pitch_std_deg=0.1, yaw_std_deg=0.1,
        )
        return Ms6222FrameEnvelope(
            Ms6222FrameType.INSPVAXB, b"ins", self.clock_ns,
            self.clock_ns + 1_000_000_000_000, True, 1, record,
        )

    def finish_current_window(self, *, speed_m_s: float = 5.0) -> None:
        deadline_ns = round(self.execution.run.observation_deadline * 1e9)
        for _ in range(max(0, (deadline_ns - self.clock_ns + 249_999_999) // 250_000_000)):
            self.advance(speed_m_s=speed_m_s)

    def next_action(self, action: VehicleOperatorAction) -> None:
        self.clock_ns += 1
        self.owner.record_operator_action(action)

    def close(self) -> None:
        try:
            self.owner.close()
            self.execution.stop()
        finally:
            self.store.close()


@pytest.mark.parametrize("measured_power", [False, True])
def test_independent_vehicle_finishes_both_items_and_reacquires_after_power(tmp_path, measured_power):
    test = _VehicleBench(tmp_path, ("locked_drive", "power_on_drive"))
    try:
        assert test.runtime.reference_owner == "batch:vehicle-run"
        assert test.runtime.motion_owner == ""
        assert test.owner.expected_operator_action is None
        for _ in range(6):
            test.advance()
        assert test.owner.reference_angles(test.clock_ns) == pytest.approx((0.0, 0.0, 10.0))
        assert test.owner.expected_operator_action is VehicleOperatorAction.DRIVING_STARTED
        test.next_action(VehicleOperatorAction.DRIVING_STARTED)
        test.finish_current_window()
        test.advance()
        assert test.owner.expected_operator_action is VehicleOperatorAction.POWER_OFF
        test.next_action(VehicleOperatorAction.POWER_OFF)
        test.next_action(VehicleOperatorAction.DRIVING_STARTED)
        assert test.owner.expected_operator_action is None
        test.session.online = False
        test.advance()
        assert test.owner.expected_operator_action is VehicleOperatorAction.POWER_ON
        if measured_power:
            test.clock_ns += 1
            receipt = PowerActionResult(
                PowerSupplyState.ON_CONFIRMED, PowerEvidenceLevel.VOLTAGE_CONFIRMED,
                True, PowerMeasurement(24.0, 0.5), 0, 0, False,
            )
            test.owner.record_power_transition(VehicleOperatorAction.POWER_ON, test.clock_ns, receipt)
        else:
            test.next_action(VehicleOperatorAction.POWER_ON)
        assert test.session.recovery_markers == [test.clock_ns]
        assert test.execution.run.observation_started_at is None
        test.session.online = True
        test.advance()
        assert test.execution.run.observation_started_at is None
        test.session.capture_ready = True
        test.advance()
        test.finish_current_window()
        rows = {item["test_id"]: item for item in test.store.list_attempts("vehicle-run")}
        assert (rows["locked_drive"]["status"], rows["power_on_drive"]["status"]) == ("pass", "pass")
        assert rows["locked_drive"]["result_json"]["fixture_finish"]["motion"]["first_motion_source"] == "ms6222_ins"
        power_result = rows["power_on_drive"]["result_json"]
        fixture = power_result["fixture_finish"]
        assert fixture["physical_power_on_monotonic_ns"] == (
            test.session.recovery_markers[0] if measured_power else None
        )
        assert fixture["devices_offline_monotonic_ns"].keys() == {test.session.serial_number}
        assert fixture["devices_online_monotonic_ns"].keys() == {test.session.serial_number}
        assert fixture["captures_restored_monotonic_ns"].keys() == {test.session.serial_number}
        assert power_result["tracking_criteria"]["power_on_time_source"] == (
            "physical_readback" if measured_power else "physical_power_on_pending"
        )
    finally:
        test.close()
    assert test.runtime.reference_owner == ""
    assert len(tuple(tmp_path.glob("fixtures/vehicle_reference/*/raw_frames.jsonl"))) == 1


def test_deadline_preserves_quality_when_motion_and_reference_are_missing(tmp_path):
    test = _VehicleBench(tmp_path, ("locked_drive",))
    try:
        for _ in range(6):
            test.advance(speed_m_s=0.0)
        test.next_action(VehicleOperatorAction.DRIVING_STARTED)
        for _ in range(8):
            test.advance(speed_m_s=0.0, has_reference=False)
        assert test.owner.reference_ready() == (False, "Waiting for fresh MS-6222 reference")
        test.finish_current_window(speed_m_s=0.0)
        row, = test.store.list_attempts("vehicle-run")
        assert row["status"] == "incomplete"
        assert set(row["result_json"]["tracking_criteria"]["quality_reasons"]) == {
            "attitude_reference_missing", "vehicle_motion_evidence_missing",
        }
    finally:
        test.close()


def test_reference_writer_failure_preserves_events_and_partial_archive(tmp_path):
    test = _VehicleBench(tmp_path, ("locked_drive",))
    try:
        test.advance()
        recorder = test.owner._recorder
        recorder._writer_error = "fixture recorder write failed"
        test.owner.close()
        assert test.runtime.reference_owner == ""
        event = next(
            event for event in test.store.list_events("vehicle-run")
            if event["event_type"] == "vehicle_reference_finished"
        )["payload_json"]
        assert event["status"] == "incomplete"
        assert event["reason"] == "fixture recorder write failed"
        assert (tmp_path / event["reference_path"] / "raw_frames.jsonl").is_file()
    finally:
        test.close()
