"""离线使用真实工作区、租约和记录器，串口与控制器只注入测试替身。"""
import gc
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal

from satellite_debug_tool.core.config import Settings
from satellite_debug_tool.core.production import (
    FixtureCalibrationStore,
    FixtureProfileStore,
    FixtureRuntime,
    fixture_model_preset,
)
from satellite_debug_tool.ops_mcp.fixtures import Handler, READ
from satellite_debug_tool.tests.motion_fakes import ConfirmedMotionController
from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace
from satellite_debug_tool.ui.ms6222_debug_workspace import Ms6222DebugWorkspace


class _Serial(QObject):
    frames_received = Signal(tuple)
    statistics_changed = Signal(object)
    connection_changed = Signal(bool, str)
    error_occurred = Signal(str)
    finished = Signal()

    def __init__(self, port, parent):
        super().__init__(parent)
        self.port = port

    def start(self):
        pass

    def stop(self):
        self.connection_changed.emit(False, self.port)
        self.finished.emit()

    def wait(self, ms):
        return True


def _wait(app, ready):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        app.processEvents()
        if ready():
            return
        time.sleep(0.005)
    pytest.fail("fixture signal timeout")


@pytest.fixture()
def api(tmp_path, monkeypatch, qapplication_session):
    # 上一用例的窗口闭包只能由 GUI 线程回收，避免 MS 归档线程触发 Qt 对象析构。
    gc.collect()
    qapplication_session.processEvents()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: [SimpleNamespace(device="COM7")])
    runtime = FixtureRuntime(profile_store=FixtureProfileStore(tmp_path / "profiles"),
                             calibration_store=FixtureCalibrationStore(tmp_path / "calibrations"))
    settings = Settings()
    profile = fixture_model_preset("lingjing-a6-200mm").create_profile("fixture-ui")
    runtime.profile_store.save(profile)
    settings.set("production.fixture_profile_id", profile.profile_id)
    production = SimpleNamespace(_ms6222_debug=None, _fixture_debug=None)
    customer = SimpleNamespace(_fixture_dialog=None, shell_dialog_open=lambda: False)
    server = SimpleNamespace(shell_active=lambda: False)
    window = SimpleNamespace(_fixture_runtime=runtime, _settings=settings, _customer=customer,
                             _production=None, _mcp_server=server)
    commands = []

    def reference():
        production._ms6222_debug = Ms6222DebugWorkspace(
            settings, runtime.reference_lease, telemetry=runtime.telemetry,
            worker_factory=_Serial, session_root=tmp_path / "reference",
        )
        return production._ms6222_debug

    def ensure_production():
        window._production = production
        production._ensure_ms6222_debug = reference
        return production

    def open_dialog():
        if not customer._fixture_dialog:
            customer._fixture_dialog = SimpleNamespace(workspace=FixtureDebugWorkspace(
                settings, runtime.fixture_lease, fixture_runtime=runtime, profile_store=runtime.profile_store,
                calibration_store=runtime.calibration_store, telemetry=runtime.telemetry,
                reference_lease=runtime.reference_lease, session_root=tmp_path / "motion", customer_mode=True,
                controller_factory=lambda p: ConfirmedMotionController(p.to_motion_config(), commands),
            ))

    customer.open_fixture_dialog = open_dialog
    window._ensure_production_workspace = ensure_production
    handler = Handler(window)

    def invoke(method, **params):
        result = handler.dispatch(method, params)
        assert not result.keys() & {"error", "mode", "instance", "version"}
        return json.loads(json.dumps(result, allow_nan=False))

    yield SimpleNamespace(call=invoke, window=window, runtime=runtime, handler=handler, commands=commands,
                          wait=lambda ready: _wait(qapplication_session, ready))
    # 先排空本轮信号，只销毁本用例创建的页面，不提前删除其他 Qt 定时器的接收者。
    from PySide6.QtCore import QEvent
    for page in (customer._fixture_dialog.workspace if customer._fixture_dialog else None, production._ms6222_debug):
        if page is not None:
            if isinstance(page, FixtureDebugWorkspace):
                page.shutdown()
            assert page.close()
            qapplication_session.processEvents()
            page.deleteLater()
            qapplication_session.sendPostedEvents(page, QEvent.Type.DeferredDelete)
    customer._fixture_dialog = None
    production._ms6222_debug = None
    window._production = None
    gc.collect()
    qapplication_session.processEvents()


def test_read_only_and_busy_owners(api):
    for method in READ:
        api.call(method)
        with pytest.raises(ValueError, match="invalid_fixture_parameters"):
            api.call(method, unknown=1)
    assert not api.window._customer._fixture_dialog and not api.window._production
    reference = api.runtime.reference_lease.acquire("batch")
    motion = api.runtime.fixture_lease.acquire("batch")
    with pytest.raises(ValueError, match="ms6222_busy"):
        api.call("ms6222_connect", port="COM7")
    with pytest.raises(ValueError, match="motion_busy"):
        _connect(api)
    assert api.handler.serial_port_in_use("COM7")
    assert not api.commands
    api.runtime.reference_lease.release(reference)
    api.runtime.fixture_lease.release(motion)


def test_shell_port_interlocks(api):
    server = api.window._mcp_server
    server.shell_active = lambda: True
    server.shell = SimpleNamespace(target={"transport": "serial", "port": "COM7"})
    with pytest.raises(ValueError, match="shell_busy"):
        api.call("ms6222_connect", port="COM7")
    with pytest.raises(ValueError, match="unknown_serial_port"):
        api.call("ms6222_connect", port="COM99")
    server.shell_active = lambda: False
    api.window._customer.shell_dialog_open = lambda: True
    with pytest.raises(ValueError, match="shell_busy"):
        api.call("ms6222_connect", port="COM7")
    assert not api.window._production


def test_ms6222_evidence(api):
    result = api.call("ms6222_connect", port="COM7")
    assert result["opening"] and not result["connected"]
    connection = dict(connection_id=result["connection_id"])
    assert api.handler.serial_port_in_use("COM7") and not api.handler.serial_port_in_use("COM9")
    with pytest.raises(ValueError, match="ms6222_not_connected"):
        api.call("ms6222_capture_start", **connection)
    worker = api.window._production._ms6222_debug._worker
    worker.connection_changed.emit(True, worker.port)
    api.runtime.telemetry.publish_reference_attitude(host_monotonic_ns=time.monotonic_ns(), roll_deg=1,
                                                    pitch_deg=2, yaw_deg=3, gnss_state=1)
    assert api.call("ms6222_status")["attitude"] == {"status": "valid", "angles": [1, 2, 3]}
    with pytest.raises(ValueError, match="ms6222_connection_mismatch"):
        api.call("ms6222_disconnect", connection_id="manual")
    start = api.call("ms6222_capture_start", **connection)
    assert start["capture"] == "recording"
    with pytest.raises(ValueError, match="ms6222_capture_active"):
        api.call("ms6222_disconnect", **connection)
    with pytest.raises(ValueError, match="ms6222_capture_mismatch"):
        api.call("ms6222_capture_stop", capture_id="other", **connection)
    stop = api.call("ms6222_capture_stop", capture_id=start["capture_id"], **connection)
    assert stop["capture"] == "finalizing"
    api.wait(lambda: api.call("ms6222_status")["capture"] in {"complete", "incomplete"})
    path = Path(start["evidence_dir"])
    assert json.loads((path / "configuration.json").read_text())["port"] == "COM7"
    assert json.loads((path / "summary.json").read_text())["conclusion"] == "INCONCLUSIVE"
    assert not api.call("ms6222_disconnect", **connection)["connected"]
    assert not api.runtime.reference_owner


def _connect(api, **override):
    profiles = api.call("motion_profiles")
    profile = profiles["profiles"][0]
    args = dict(profile_id=profile["profile_id"], sha256=profile["sha256"], area_clear=True,
                emergency_stop_available=True, fixture_secured=True)
    args.update(override)
    return api.call("motion_connect", **args)["session_id"]


def test_motion_profile_feedback_and_evidence(api):
    for value in (False, 1, "true"):
        with pytest.raises(ValueError, match="motion_safety_required"):
            _connect(api, area_clear=value)
    with pytest.raises(ValueError, match="motion_profile_mismatch"):
        _connect(api, sha256="stale")
    assert not api.window._customer._fixture_dialog
    session = _connect(api)
    with pytest.raises(ValueError, match="motion_session_mismatch"):
        api.call("motion_center", session_id="stale", duration_ms=1000)
    controller = api.handler._control.controller
    initial = controller.snapshot
    controller.snapshot = replace(initial, feedback_age_ms=99999)
    with pytest.raises(ValueError, match="motion_feedback_unavailable"):
        api.call("motion_center", session_id=session, duration_ms=1000)
    controller.snapshot = initial
    with pytest.raises(ValueError, match="fixture_request_failed"):
        api.call("motion_pose", session_id=session, duration_ms=1000, roll_deg=90, pitch_deg=0, yaw_deg=0)
    assert not api.commands
    pose = api.call("motion_pose", session_id=session, duration_ms=1000, roll_deg=1, pitch_deg=0, yaw_deg=0)
    assert pose["action"]["state"] == "submitted"
    with pytest.raises(ValueError, match="motion_busy"):
        api.call("motion_disconnect", session_id=session)
    api.wait(lambda: api.call("motion_status")["action"]["state"] == "finished")
    assert api.call("motion_status")["action"]["result"]["target_guard_passed"]
    api.call("motion_center", session_id=session, duration_ms=1000)
    api.wait(lambda: api.call("motion_status")["action"]["state"] == "finished")
    assert len(api.commands) == 2
    api.call("motion_disconnect", session_id=session)
    api.wait(lambda: not api.runtime.motion_owner)
    assert api.call("motion_status")["evidence_status"] in {"complete", "incomplete"}


def test_motion_preflight_run_and_soft_center(api):
    session = _connect(api)
    params = dict(session_id=session, ramp_in_s=1.0, steady_duration_s=1.0, ramp_out_s=1.0,
                  roll=dict(amplitude_deg=0.5, frequency_hz=0.1))
    for bad in (None, False, float("nan"), 999):
        with pytest.raises(ValueError):
            api.call("motion_preflight", **dict(params, steady_duration_s=bad))
    with pytest.raises(ValueError, match="motion_preflight_mismatch"):
        api.call("motion_run", session_id=session, fingerprint="bad")
    api.call("motion_preflight", **params)
    api.wait(lambda: api.call("motion_status")["preflight"]["state"] != "checking")
    plan = api.call("motion_status")["preflight"]
    assert plan["state"] == "ready", plan
    assert not api.commands
    with pytest.raises(ValueError, match="motion_preflight_mismatch"):
        api.call("motion_run", session_id=session, fingerprint="wrong")
    start = api.call("motion_run", session_id=session, fingerprint=plan["fingerprint"])
    assert not api.handler.shutdown()
    api.wait(lambda: api.call("motion_status")["action"]["state"] == "running" and api.commands)
    with pytest.raises(ValueError, match="motion_request_mismatch"):
        api.call("motion_soft_stop", session_id=session, request_id="manual")
    api.call("motion_soft_stop", session_id=session, request_id=start["action"]["request_id"])
    api.wait(lambda: api.call("motion_status")["action"]["state"] == "finished")
    assert api.call("motion_status")["action"]["result"]["center_confirmed"]
    with pytest.raises(ValueError, match="motion_preflight_mismatch"):
        api.call("motion_run", session_id=session, fingerprint=plan["fingerprint"])
    api.call("motion_disconnect", session_id=session)
    api.wait(lambda: not api.runtime.motion_owner)
    assert api.handler.shutdown()


def test_network_precheck_and_connection_failure(api, monkeypatch):
    def reject(profile):
        raise RuntimeError("motion_network_busy")

    api.runtime.network = SimpleNamespace(require_ready=reject)
    with pytest.raises(ValueError, match="fixture_request_failed"):
        _connect(api)
    assert api.call("motion_status")["last_error"] == "motion_network_busy"
    assert not api.runtime.motion_owner and not api.commands

    def failed_connect(self):
        raise RuntimeError("feedback missing")

    api.runtime.network = None
    monkeypatch.setattr(ConfirmedMotionController, "connect", failed_connect)
    session = _connect(api)
    api.wait(lambda: api.call("motion_status")["last_error"] == "feedback missing")
    api.call("motion_disconnect", session_id=session)
    api.wait(lambda: not api.runtime.motion_owner)


def test_serial_open_failure_releases_lease(api):
    api.call("ms6222_connect", port="COM7")
    worker = api.window._production._ms6222_debug._worker
    worker.error_occurred.emit("port failure")
    worker.finished.emit()
    status = api.call("ms6222_status")
    assert "port failure" in status["last_error"]
    assert not status["connected"] and not status["connection_id"]
    assert not api.handler.serial_port_in_use("COM7")


def test_manual_capture_keeps_ownership(api):
    connection = api.call("ms6222_connect", port="COM7")["connection_id"]
    page = api.window._production._ms6222_debug
    page._worker.connection_changed.emit(True, "COM7")
    page._start_capture()
    with pytest.raises(ValueError, match="ms6222_capture_mismatch"):
        api.call("ms6222_capture_stop", connection_id=connection, capture_id=page._recorder.session_id)
    assert not api.call("ms6222_status")["capture_id"]
    page._finish_capture()
    api.wait(lambda: page._finalizer is None)
    api.call("ms6222_disconnect", connection_id=connection)
