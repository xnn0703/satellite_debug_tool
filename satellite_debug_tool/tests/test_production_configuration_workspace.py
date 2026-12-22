"""M19-A.4 visual batch configuration and exact-count gate tests."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import time

from satellite_debug_tool.core.production import (
    FleetDatagram,
    GwInstekPswAdapter,
    PowerSupplyProfile,
    ReferenceSensorProfile,
    FixtureCalibration,
    FixtureCalibrationStore,
    FixtureProfileStore,
    ProductTestTemplate,
    ProductionConfigurationStore,
    StationProfile,
    fixture_model_preset,
    ProductionPowerWorker,
    FixtureRuntimeState,
    psw80_27_validation_policy,
    PowerSupplyConfig,
)
from satellite_debug_tool.tests.test_power_supply_debug_workspace import (
    ScriptedTransport,
    _direct_enable_script,
)
from satellite_debug_tool.tests.test_production_fleet import _identity


def _catalog(path: Path) -> ProductionConfigurationStore:
    fixture_root = path.parent / f"{path.stem}-fixture-profiles"
    calibration_root = path.parent / f"{path.stem}-fixture-calibrations"
    profile_store = FixtureProfileStore(fixture_root)
    calibration_store = FixtureCalibrationStore(calibration_root)
    motion = replace(
        fixture_model_preset("lingjing-a6-200mm").create_profile("motion-main"),
        calibration_id="MS6222-CAL-TEST-0001",
    )
    profile_store.save(motion)
    calibration_store.save(FixtureCalibration(
        calibration_id=motion.calibration_id,
        profile_id=motion.profile_id,
        profile_sha256=motion.sha256,
        created_utc=datetime.now(timezone.utc).isoformat(),
        sensor_axis_for_logical=("roll", "pitch", "yaw"),
        logical_signs=(1, 1, 1),
        zero_offsets_deg=(0.0, 0.0, 0.0),
        response_matrix=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        cross_coupling_ratio=(0.0, 0.0, 0.0),
        static_noise_std_deg=(0.01, 0.01, 0.01),
        sample_coverage_ratio=1.0,
        confirmed=True,
    ))
    store = ProductionConfigurationStore(
        path,
        fixture_profile_store=profile_store,
        calibration_store=calibration_store,
    )
    product = ProductTestTemplate(
        template_id="afd01c-standard",
        revision=1,
        display_name="AFD01C 标准测试",
        product="afd01c",
        supply_voltage_v=12.0,
        per_device_current_a=8.0,
        expected={
            "main_firmware": {"match": "optional", "value": ""},
            "parameters": {},
        },
        tests={"firmware_verification": {"enabled": True}},
        duration_policy={
            "minimum_effective_observation_s": 3600,
            "convergence_is_outside_observation": True,
            "report_first_last_window_s": 300,
        },
    )
    power = PowerSupplyProfile(
        profile_id="psw-main",
        revision=1,
        display_name="主线 PSW80-27",
        driver_id="gwinstek_psw80_27",
        host="192.168.1.108",
        port=2268,
        manufacturer="GW-INSTEK",
        model="PSW 80-27",
        serial_number="GER120143",
        rated_voltage_v=80,
        rated_current_a=27,
        rated_power_w=720,
    )
    station = StationProfile(
        station_profile_id="line-1",
        revision=1,
        display_name="一号工位",
        power_profile_id="psw-main",
        motion_profile_id="motion-main",
        reference_profile_id="ms6222-main",
        branch_count=4,
        branch_current_a=10,
    )
    reference = ReferenceSensorProfile(
        profile_id="ms6222-main",
        revision=1,
        display_name="MS-6222 主参考",
        driver_id="ms6222_serial_v1",
        serial_port="COM7",
        baud_rate=460800,
        installation_id="ms6222-main-installation",
        calibration_id=motion.calibration_id,
    )
    store.save_catalog([product], [power], [station], [reference])
    return store


def _settings(tmp_path: Path, monkeypatch):
    from satellite_debug_tool.core.config import Settings

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    settings.set("production.discovery_cidr", "127.0.0.1/32")
    return settings


def _confirm_fixture_preflight(workspace) -> None:
    workspace._fixture_runtime.set_state(
        "motion", FixtureRuntimeState.READY, "controller feedback confirmed"
    )
    workspace._fixture_runtime.set_state(
        "reference", FixtureRuntimeState.READY, "valid MS-6222 frames"
    )


def _mark_analysis_capture_ready(workspace) -> None:
    """数量门禁用例越过由 M50 独立覆盖的完整采集门禁。"""

    from satellite_debug_tool.core.production.fleet import ProductionCaptureState

    for session in workspace._fleet.sessions():
        if not session.recording_armed:
            continue
        session._capture_confirmed = True
        session._capture_data_observed = True
        session._capture_state = ProductionCaptureState.READY
        session._capture_error = ""
    workspace._update_start_gate()


def test_product_template_picker_lists_registered_production_products(
    qapplication_session, tmp_path: Path
) -> None:
    from satellite_debug_tool.ui.production_configuration_dialog import ProductionConfigurationDialog

    dialog = ProductionConfigurationDialog(
        store=ProductionConfigurationStore(tmp_path / "configuration.json")
    )
    choices = {
        dialog._product_type.itemData(index): dialog._product_type.itemText(index)
        for index in range(dialog._product_type.count())
    }
    assert choices == {
        "afd01": "AFD01",
        "afd01a": "AFD01A",
        "afd01b2": "AFD01B2",
        "afd01c": "AFD01C",
        "afd01d": "AFD01D",
    }
    dialog.close()


def test_m54_editor_preserves_independent_durations_rules_and_extensions(qapplication_session, tmp_path):
    from satellite_debug_tool.ui.production_configuration_dialog import ProductionConfigurationDialog
    store = _catalog(tmp_path / "configuration.json")
    products, powers, references, stations = store.load_full_catalog()
    source = replace(products[0], tests={
        "static_acquisition": {"enabled": True, "duration_s": 1800, "customer_note": "keep"},
        "locked_rocking": {"enabled": True, "duration_s": 3600},
    })
    store.save_catalog([source], powers, stations, references)
    dialog = ProductionConfigurationDialog(store=store)
    try:
        dialog._product_select.setCurrentIndex(dialog._product_select.findData(source.template_id))
        assert dialog._test_durations["static_acquisition"].value() == 1800
        assert dialog._test_durations["locked_rocking"].value() == 3600
        assert dialog._criteria_spins["acquisition_timeout_s"].value() == 300
        assert dialog._criteria_spins["interruption_ratio_max"].value() == 0.5
        dialog._product_revision.setValue(2)
        dialog._test_durations["locked_rocking"].setValue(2700)
        dialog._criteria_spins["interruption_max_s"].setValue(1.5)
        dialog._save_product()
        saved = store.load_full_catalog()[0][0]
        assert saved.tests["static_acquisition"]["duration_s"] == 1800
        assert saved.tests["locked_rocking"]["duration_s"] == 2700
        assert saved.tests["static_acquisition"]["customer_note"] == "keep"
        assert saved.duration_policy["tracking_criteria"]["interruption_max_s"] == 1.5
        assert saved.duration_policy["tracking_criteria"]["interruption_ratio_max"] == 0.005
        assert saved.duration_policy["window_includes_acquisition"] is True
        assert "minimum_effective_observation_s" not in saved.duration_policy
        assert "convergence_is_outside_observation" not in saved.duration_policy
        dialog._new_product()
        assert dialog._criteria_spins["interruption_max_s"].value() == 2
        assert set(widget.value() for widget in dialog._test_durations.values()) == {1800}
    finally:
        dialog.close()
        dialog.deleteLater()
        qapplication_session.processEvents()


def test_visual_selection_generates_afd01c_times_two_snapshot(
    qapplication_session,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    store = _catalog(tmp_path / "production_configuration.json")
    workspace = ProductionWorkspace(
        _settings(tmp_path, monkeypatch),
        configuration_store=store,
    )
    workspace._device_count_spin.setValue(2)
    workspace._batch_id_edit.setText("AFD01C-TWO")
    workspace._operator_edit.setText("operator-a")
    workspace._output_edit.setText(str(tmp_path / "output"))

    assert "AFD01C × 2" in workspace._configuration_summary.text()
    assert "12 V / 16 A / 192 W" in workspace._configuration_summary.text()
    batch = workspace.create_batch()

    assert batch["recipe_id"] == "afd01c-standard-R1"
    recipe = json.loads(
        (workspace.batch_output_dir / "recipe.json").read_text(encoding="utf-8")
    )
    snapshot = json.loads(
        (workspace.batch_output_dir / "production_configuration.json").read_text(
            encoding="utf-8"
        )
    )
    assert recipe["target_device_count"] == 2
    assert snapshot["combined_supply"] == {
        "current_a": 16.0,
        "power_w": 192.0,
        "voltage_v": 12.0,
    }
    assert snapshot["sha256"] == recipe["resolved_configuration_sha256"]
    assert not workspace._product_template_combo.isEnabled()
    assert not workspace._station_profile_combo.isEnabled()
    workspace.close()
    workspace.deleteLater()
    qapplication_session.processEvents()


def test_afd01c_times_two_requires_exactly_two_ready_devices(
    qapplication_session,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    workspace = ProductionWorkspace(
        _settings(tmp_path, monkeypatch),
        configuration_store=_catalog(tmp_path / "production_configuration.json"),
    )
    workspace._device_count_spin.setValue(2)
    workspace._batch_id_edit.setText("AFD01C-GATE")
    workspace._operator_edit.setText("operator-a")
    workspace._output_edit.setText(str(tmp_path / "output"))
    workspace.create_batch()
    _confirm_fixture_preflight(workspace)

    def add(index: int) -> None:
        workspace._fleet._on_datagram(
            FleetDatagram(
                endpoint=(f"127.0.0.{index}", 4004),
                data=_identity(
                    f"AFD01C-{index}",
                    model="AFD01C",
                    service_protocol=8,
                ),
                wall_time_ns=time.time_ns(),
                monotonic_ns=time.monotonic_ns(),
            )
        )
        qapplication_session.processEvents()

    add(1)
    _mark_analysis_capture_ready(workspace)
    # 准备电源允许设备离线；参与者冻结继续严格执行数量准入。
    assert workspace._start_button.isEnabled()
    assert workspace._evaluate_start_gate()[1]
    add(2)
    _mark_analysis_capture_ready(workspace)
    assert workspace._start_button.isEnabled()
    assert not workspace._evaluate_start_gate()[1]
    add(3)
    _mark_analysis_capture_ready(workspace)
    assert workspace._start_button.isEnabled()
    assert workspace._evaluate_start_gate()[1]
    workspace.close()
    workspace.deleteLater()
    qapplication_session.processEvents()


def test_settings_dialog_exposes_production_configuration_manager(
    qapplication_session,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.ui.settings_dialog import SettingsDialog

    dialog = SettingsDialog(_settings(tmp_path, monkeypatch))
    assert dialog._btn_production_configurations.isEnabled()
    assert dialog._btn_production_configurations.text()
    dialog.close()
    dialog.deleteLater()
    qapplication_session.processEvents()


def test_configuration_manager_creates_product_and_power_profiles(
    qapplication_session,
    tmp_path: Path,
) -> None:
    from satellite_debug_tool.ui.production_configuration_dialog import (
        ProductionConfigurationDialog,
    )

    store = ProductionConfigurationStore(tmp_path / "catalog.json")
    dialog = ProductionConfigurationDialog(store=store)
    dialog._new_product()
    dialog._product_id.setText("afd01c-standard")
    dialog._product_name.setText("AFD01C 标准测试")
    dialog._product_type.setCurrentIndex(dialog._product_type.findData("afd01c"))
    dialog._product_voltage.setValue(12.0)
    dialog._product_current.setValue(8.0)
    dialog._save_product()

    dialog._new_power()
    dialog._power_id.setText("psw-main")
    dialog._power_name.setText("主线 PSW80-27")
    dialog._power_host.setText("192.168.1.108")
    dialog._power_serial.setText("GER120143")
    dialog._save_power()

    products, powers, stations = store.load_catalog()
    assert [(item.product, item.supply_voltage_v, item.per_device_current_a) for item in products] == [
        ("afd01c", 12.0, 8.0)
    ]
    assert [(item.model, item.host, item.serial_number) for item in powers] == [
        ("PSW 80-27", "192.168.1.108", "GER120143")
    ]
    assert stations == ()
    dialog.close()
    dialog.deleteLater()
    qapplication_session.processEvents()


def test_configuration_manager_exposes_motion_reference_and_station_bindings(
    qapplication_session,
    tmp_path: Path,
) -> None:
    from satellite_debug_tool.ui.production_configuration_dialog import (
        ProductionConfigurationDialog,
    )

    store = _catalog(tmp_path / "catalog.json")
    dialog = ProductionConfigurationDialog(store=store)

    assert dialog._motion_select.currentData() == "motion-main"
    assert dialog._motion_controller_host.text() == "192.168.15.201"
    assert dialog._motion_command_port.value() == 7408
    assert dialog._motion_local_host.text() == "192.168.15.101"
    assert dialog._motion_feedback_port.value() == 8410
    assert dialog._reference_select.currentData() == "ms6222-main"
    assert dialog._reference_port.currentText() == "COM7"
    assert dialog._reference_baud.value() == 460800
    assert dialog._station_motion.currentData() == "motion-main"
    assert dialog._station_reference.currentData() == "ms6222-main"
    dialog.close()
    dialog.deleteLater()
    qapplication_session.processEvents()


def test_legacy_ms6222_port_migrates_once_to_reference_profile(
    qapplication_session,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.ui.production_configuration_dialog import (
        ProductionConfigurationDialog,
    )

    store = _catalog(tmp_path / "catalog.json")
    products, powers, _references, stations = store.load_full_catalog()
    store.save_catalog(products, powers, stations, [])
    settings = _settings(tmp_path / "settings-home", monkeypatch)
    settings.set("production.ms6222_port", "COM11")
    settings.set("config_migrations.production_fixture_profiles_v2", False)

    dialog = ProductionConfigurationDialog(store=store, settings=settings)

    _products, _powers, references, _stations = store.load_full_catalog()
    assert [(item.profile_id, item.serial_port) for item in references] == [
        ("ms6222-main", "COM11")
    ]
    assert settings.get("config_migrations.production_fixture_profiles_v2") is True
    dialog.close()
    dialog.deleteLater()
    qapplication_session.processEvents()


def test_formal_power_worker_confirms_on_then_verified_off(
    qapplication_session,
) -> None:
    script = _direct_enable_script() + [
        ("OUTP 0", None),
        ("OUTP?", "0"),
        ("MEAS:ALL?", "0.02,0.00"),
        ("STAT:OPER:COND?", "0"),
        ("STAT:QUES:COND?", "0"),
        ("OUTP:PROT:TRIP?", "0"),
    ]
    transport = ScriptedTransport(script)
    policy = psw80_27_validation_policy(14.0, 2.0)
    config = PowerSupplyConfig(
        host="192.168.1.108",
        expected_serial="PSW1234",
        voltage_set_v=14.0,
        current_set_a=2.0,
        voltage_setpoint_tolerance_v=policy.voltage_setpoint_tolerance_v,
        current_setpoint_tolerance_a=policy.current_setpoint_tolerance_a,
        output_voltage_min_v=policy.output_voltage_min_v,
        output_voltage_max_v=policy.output_voltage_max_v,
        off_voltage_max_v=policy.off_voltage_max_v,
    )
    worker = ProductionPowerWorker(
        config,
        adapter_factory=lambda supplied: GwInstekPswAdapter(
            supplied,
            transport_factory=lambda _config: transport,
        ),
    )
    ready = []
    stopped = []
    failed = []
    worker.power_ready.connect(lambda *args: ready.append(args))
    worker.power_stopped.connect(lambda *args: stopped.append(args))
    worker.power_failed.connect(lambda *args: failed.append(args))
    worker.start()

    deadline = time.monotonic() + 3.0
    while not ready and time.monotonic() < deadline:
        qapplication_session.processEvents()
        time.sleep(0.005)
    assert ready
    assert not failed
    assert transport.commands.count("OUTP 1") == 1

    worker.request_verified_off()
    deadline = time.monotonic() + 3.0
    while not stopped and time.monotonic() < deadline:
        qapplication_session.processEvents()
        time.sleep(0.005)
    assert stopped
    assert not failed
    assert worker.wait(1000)
    assert not transport.script
    worker.deleteLater()
    qapplication_session.processEvents()


def test_visual_batch_start_uses_selected_power_profile_and_exact_participants(
    qapplication_session,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import BatchStatus
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    transport = ScriptedTransport(
        [
            ("*IDN?", "GW-INSTEK,PSW 80-27,GER120143,1.70"),
            ("OUTP 0", None),
            ("OUTP?", "0"),
            ("MEAS:ALL?", "0.00,0.00"),
            ("SOUR:VOLT 12", None),
            ("SOUR:CURR 16", None),
            ("*OPC?", "1"),
            ("SOUR:VOLT?", "12.000"),
            ("SOUR:CURR?", "16.000"),
            ("SYST:ERR?", '0,"No error"'),
            ("STAT:OPER:COND?", "0"),
            ("STAT:QUES:COND?", "0"),
            ("OUTP:PROT:TRIP?", "0"),
            ("OUTP?", "0"),
            ("MEAS:ALL?", "0.00,0.00"),
            ("STAT:OPER:COND?", "0"),
            ("STAT:QUES:COND?", "0"),
            ("OUTP:PROT:TRIP?", "0"),
            ("SOUR:VOLT?", "12.000"),
            ("SOUR:CURR?", "16.000"),
            ("OUTP 1", None),
            ("OUTP?", "1"),
            ("MEAS:ALL?", "12.005,4.00"),
            ("STAT:OPER:COND?", "256"),
            ("STAT:QUES:COND?", "0"),
            ("OUTP:PROT:TRIP?", "0"),
            ("OUTP 0", None),
            ("OUTP?", "0"),
            ("MEAS:ALL?", "0.02,0.00"),
            ("STAT:OPER:COND?", "0"),
            ("STAT:QUES:COND?", "0"),
            ("OUTP:PROT:TRIP?", "0"),
        ]
    )
    workspace = ProductionWorkspace(
        _settings(tmp_path, monkeypatch),
        configuration_store=_catalog(tmp_path / "production_configuration.json"),
        production_power_adapter_factory=lambda config: GwInstekPswAdapter(
            config,
            transport_factory=lambda _config: transport,
        ),
    )
    workspace._device_count_spin.setValue(2)
    workspace._batch_id_edit.setText("AFD01C-POWERED")
    workspace._operator_edit.setText("operator-a")
    workspace._output_edit.setText(str(tmp_path / "output"))
    workspace.create_batch()
    _confirm_fixture_preflight(workspace)
    for index in (1, 2):
        workspace._fleet._on_datagram(
            FleetDatagram(
                endpoint=(f"127.0.0.{index}", 4004),
                data=_identity(
                    f"AFD01C-{index}",
                    model="AFD01C",
                    service_protocol=8,
                ),
                wall_time_ns=time.time_ns(),
                monotonic_ns=time.monotonic_ns(),
            )
        )
    qapplication_session.processEvents()
    _mark_analysis_capture_ready(workspace)
    assert workspace._start_button.isEnabled()

    workspace._on_start_batch()
    deadline = time.monotonic() + 3.0
    while (
        workspace.batch["status"] != BatchStatus.RUNNING.value
        and time.monotonic() < deadline
    ):
        qapplication_session.processEvents()
        time.sleep(0.005)
    assert workspace.batch["status"] == BatchStatus.RUNNING.value
    assert workspace._participant_serials == ("AFD01C-1", "AFD01C-2")
    assert (workspace.batch_output_dir / "power_supply_records.jsonl").is_file()

    workspace._on_abort_batch()
    deadline = time.monotonic() + 3.0
    while (
        workspace.batch["status"] != BatchStatus.ABORTED.value
        and time.monotonic() < deadline
    ):
        qapplication_session.processEvents()
        time.sleep(0.005)
    assert workspace.batch["status"] == BatchStatus.ABORTED.value
    deadline = time.monotonic() + 5
    while workspace.archive_active and time.monotonic() < deadline:
        qapplication_session.processEvents()
        time.sleep(.005)
    assert not workspace.archive_active
    summary = json.loads(
        (workspace.batch_output_dir / "power_supply_summary.json").read_text(
            encoding="utf-8"
        )
    )
    assert summary["status"] == "off_confirmed"
    assert not transport.script
    workspace.close()
    workspace.deleteLater()
    qapplication_session.processEvents()


def test_power_preparation_starts_with_offline_devices_and_ready_batch_can_abort(
    qapplication_session, tmp_path, monkeypatch,
):
    from PySide6.QtCore import QObject, Signal
    from satellite_debug_tool.ui import production_workspace as module

    class PowerWorker(QObject):
        power_ready = Signal(object, object, object, str)
        power_failed = Signal(str, object, str)
        power_stopped = Signal(object, object, str)
        output_changed = Signal(bool, object, object, str)
        finished = Signal()
        action_id = 'TEST-PWR'

        def __init__(self, config, *, parent=None, **kwargs):
            super().__init__(parent)
            self.started = False
            self.off_requested = False

        def start(self):
            self.started = True

        def request_verified_off(self):
            self.off_requested = True

        def isRunning(self):
            return False

        def wait(self, timeout):
            return True

    monkeypatch.setattr(module, 'ProductionPowerWorker', PowerWorker)
    workspace = module.ProductionWorkspace(
        _settings(tmp_path, monkeypatch),
        configuration_store=_catalog(tmp_path / 'catalog.json'),
    )
    workspace._batch_id_edit.setText('OFFLINE-POWER')
    workspace._operator_edit.setText('operator')
    workspace._output_edit.setText(str(tmp_path / 'output'))
    workspace.create_batch()
    _confirm_fixture_preflight(workspace)
    assert workspace._evaluate_start_gate()[1]
    workspace._begin_powered_batch_start()
    worker = workspace._production_power_worker
    assert worker.started
    workspace._preparation.confirm_power()
    assert workspace.batch['status'] == 'ready'
    assert '准入' in workspace._execution_summary.text() or 'admission' in workspace._execution_summary.text()
    workspace.abort_batch()
    assert worker.off_requested
    assert workspace.batch['status'] == 'ready'
    worker.power_stopped.emit(None, (), worker.action_id)
    worker.finished.emit()
    deadline = time.monotonic() + 3
    while workspace.batch['status'] != 'aborted' and time.monotonic() < deadline:
        qapplication_session.processEvents()
        time.sleep(.005)
    assert workspace.batch['status'] == 'aborted'
    deadline = time.monotonic() + 3
    while workspace.archive_active and time.monotonic() < deadline:
        qapplication_session.processEvents()
        time.sleep(.005)
    assert not workspace.archive_active
    workspace.close()
    workspace.deleteLater()
    from PySide6.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapplication_session.processEvents()


def test_batch_creation_accepts_cached_device_with_power_off(qapplication_session, tmp_path, monkeypatch):
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace
    workspace = ProductionWorkspace(
        _settings(tmp_path, monkeypatch), configuration_store=_catalog(tmp_path / 'catalog.json'),
    )
    workspace._fleet._on_datagram(FleetDatagram(
        endpoint=('127.0.0.1', 4004),
        data=_identity('OFFLINE-AFD01C', model='AFD01C', service_protocol=8),
        wall_time_ns=time.time_ns(), monotonic_ns=time.monotonic_ns(),
    ))
    session = workspace._fleet.sessions()[0]
    session.runtime.refresh_presence(now_monotonic=time.monotonic() + 10)
    assert session.runtime.identity_authorization_scope is None
    workspace._batch_id_edit.setText('CREATE-WHILE-OFF')
    workspace._operator_edit.setText('operator')
    workspace._output_edit.setText(str(tmp_path / 'output'))
    workspace._on_create_batch()
    assert workspace.batch['status'] == 'ready'
    assert not workspace._evaluate_start_gate(require_devices=False)[1]
    assert workspace._start_button.isEnabled()  # 工位 CONFIGURED 即可进入自动准备。
    assert not session.recording_armed
    assert (workspace.batch_output_dir / 'batch.sqlite3').is_file()
    assert (workspace.batch_output_dir / 'recipe.json').is_file()
    assert not (workspace.batch_output_dir / '_staging').exists()
    workspace.close()
    workspace.deleteLater()
    from PySide6.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapplication_session.processEvents()
