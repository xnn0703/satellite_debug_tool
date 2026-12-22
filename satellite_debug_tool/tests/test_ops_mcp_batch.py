"""M92 使用隔离配置和本地录像，生产入口的发现及硬件启动均替换为观测点。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from satellite_debug_tool.core.product import CustomerPlaybackChannel
from satellite_debug_tool.ops_mcp.batch import Handler, READ, WRITE
from satellite_debug_tool.tests.test_customer_playback_view import _record_v3
from satellite_debug_tool.tests.test_production_configuration_workspace import _catalog, _settings


def test_mcp_playback_local_files_only(tmp_path: Path) -> None:
    handler = Handler(None)
    invalid = tmp_path / "bad.sdb"
    invalid.write_bytes(b"wrong")
    for path in (invalid, tmp_path, "relative.sdb"):
        with pytest.raises(ValueError, match="invalid_sdb"):
            handler.dispatch("playback_open", {"path": str(path)})
    assert {"playback_open", "playback_close"} <= WRITE
    assert {"playback_status", "playback_window"} <= READ
    assert handler.shutdown()


@pytest.mark.parametrize("view", ["customer", "engineering"])
def test_mcp_playback_page(tmp_path: Path, view: str) -> None:
    handler = Handler(None)
    path = tmp_path / "capture.sdb"
    _record_v3(path)
    params = {"path": str(path), "view": view}
    playback_id = handler.dispatch("playback_open", params)["playback_id"]
    with pytest.raises(ValueError, match="playback_busy"):
        handler.dispatch("playback_open", params)
    with pytest.raises(ValueError, match="playback_mismatch"):
        handler.dispatch("playback_close", {"playback_id": "old"})
    cache = handler._load.result(timeout=5).provider.path
    try:
        status = handler.dispatch("playback_status", {"playback_id": playback_id})
        assert status["state"] == "ready" and status["channels"]
        json.dumps(status, allow_nan=False)
        channel_id = int(CustomerPlaybackChannel.SNR) if view == "customer" else 55
        query = dict(playback_id=playback_id, channel_id=channel_id, start_ms=0, end_ms=2100, limit=1)
        page = handler.dispatch("playback_window", query)
        if view == "customer":
            assert status["device"]["serial_number"] == "AFD01-PLAYBACK"
            assert page["samples"] == [[100, 12.5]] and page["next_cursor"]
            page = handler.dispatch("playback_window", dict(query, cursor=page["next_cursor"]))
            assert page["samples"] == [[2100, 18.5]]
        else:
            assert page["samples"] == [[150, 999.0]]
        assert page["next_cursor"] is None
        for invalid in (dict(limit=True), dict(limit=1025), dict(end_ms=-1), dict(start_ms=float("nan")),
                        dict(cursor="bad"), dict(channel_id=-1), dict(extra=1)):
            with pytest.raises(ValueError):
                handler.dispatch("playback_window", {**query, **invalid})
    finally:
        assert handler.dispatch("playback_close", {"playback_id": playback_id})["state"] == "closed"
    assert not cache.exists() and path.is_file() and handler.shutdown()


def test_mcp_batch_reads_leave_workspace_and_home_untouched(tmp_path, monkeypatch) -> None:
    settings = _settings(tmp_path, monkeypatch)
    settings.set("paths.recording_dir", str(tmp_path))
    fixture = SimpleNamespace(profile_store=None, calibration_store=None)
    handler = Handler(SimpleNamespace(_production=None, _settings=settings, _fixture_runtime=fixture))
    before = set(tmp_path.rglob("*"))
    assert handler.dispatch("batch_status", {}) == {"batch": None}
    products = handler.dispatch("batch_catalog", {})["templates"]
    assert products
    key = products[0]["template_id"]
    assert handler.dispatch("batch_catalog", {"template_id": key})["template"]["template_id"] == key
    assert handler.dispatch("batch_suspended", {}) == {"batches": []}
    assert set(tmp_path.rglob("*")) == before


def test_mcp_batch_formal_lifecycle(tmp_path, monkeypatch, qapplication_session) -> None:
    from PySide6.QtCore import QEvent
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    settings = _settings(tmp_path, monkeypatch)
    settings.set("paths.recording_dir", str(tmp_path))
    ws = ProductionWorkspace(settings, configuration_store=_catalog(tmp_path / "config.json"))
    monkeypatch.setattr(ws, "activate", Mock(return_value=True))
    monkeypatch.setattr(ws, "start_batch", Mock())
    window = SimpleNamespace(
        _production=ws, _fixture_runtime=ws._fixture_runtime, _settings=settings,
        _customer=SimpleNamespace(shell_dialog_open=lambda: False), _mcp_server=None,
        production_entry_blocked=True, _ensure_production_workspace=lambda: ws,
    )
    handler = Handler(window)
    params = dict(batch_id="M92-test", template_id="afd01c-standard", station_id="line-1",
                  device_count=1, operator="test")
    try:
        with pytest.raises(ValueError, match="customer_power_or_network_busy"):
            handler.dispatch("batch_create", params)
        window.production_entry_blocked = False
        for invalid in (dict(batch_id="../x"), dict(device_count=True), dict(station_id="unknown"),
                        dict(reference_id="wrong")):
            with pytest.raises(ValueError):
                handler.dispatch("batch_create", {**params, **invalid})
        ws.activate.assert_not_called()
        status = handler.dispatch("batch_create", params)
        assert status["batch"]["status"] == "ready"
        assert not ws._view_active
        assert status["configuration_sha256"] and status["recipe_sha256"]
        details = handler.dispatch("batch_status", {"include_recipe": True})
        assert details["configuration"] and details["recipe"]
        json.dumps(details, allow_nan=False)
        launch = dict(batch_id="M92-test", configuration_sha256=status["configuration_sha256"])
        for invalid in (dict(batch_id="other"), dict(configuration_sha256="stale")):
            with pytest.raises(ValueError):
                handler.dispatch("batch_start", {**launch, **invalid})
        ws.start_batch.assert_not_called()
        handler.dispatch("batch_start", launch)
        ws.start_batch.assert_called_once_with(interactive=False)
        with pytest.raises(ValueError, match="batch_busy"):
            handler.dispatch("batch_start_vehicle", launch)
        with pytest.raises(ValueError, match="batch_busy"):
            handler.dispatch("batch_next", {"batch_id": "M92-test"})
        with pytest.raises(ValueError, match="batch_mismatch"):
            handler.dispatch("batch_abort", {"batch_id": "other"})
        window.production_entry_blocked = True
        status = handler.dispatch("batch_abort", {"batch_id": "M92-test"})
        assert ws._abort_coordinator._cleanup.wait(5000)
        qapplication_session.sendPostedEvents(ws._abort_coordinator, QEvent.Type.MetaCall)
        assert ws._archive_worker.wait(5000)
        assert handler.dispatch("batch_status", {})["archive_active"]
        with pytest.raises(ValueError, match="batch_busy"):
            handler.dispatch("batch_next", {"batch_id": "M92-test"})
        qapplication_session.sendPostedEvents(ws, QEvent.Type.MetaCall)
        status = handler.dispatch("batch_status", {})
        assert status["batch"]["status"] == "aborted"
        assert status["abort_state"] == "aborted" and not status["archive_active"]
        assert handler.dispatch("batch_next", {"batch_id": "M92-test"}) == {"batch": None}
    finally:
        assert ws.shutdown()
        qapplication_session.processEvents()
        ws.deleteLater()
        qapplication_session.sendPostedEvents(ws, QEvent.Type.DeferredDelete)


def test_mcp_playback_close_during_build(tmp_path, monkeypatch) -> None:
    from threading import Event
    from satellite_debug_tool.ops_mcp import batch

    path = tmp_path / "capture.sdb"
    _record_v3(path)
    release = Event()
    loader = batch.build_customer_playback

    def delayed(source, *, cancelled):
        assert release.wait(2)
        assert cancelled()
        return loader(source)

    monkeypatch.setattr(batch, "build_customer_playback", delayed)
    handler = Handler(None)
    playback_id = handler.playback_open(str(path))["playback_id"]
    try:
        assert handler.playback_close(playback_id)["state"] == "closing"
        assert handler.playback_status(playback_id)["state"] == "closing"
        assert not handler.shutdown()
    finally:
        release.set()
    cache = handler._load.result(timeout=5).provider.path
    assert handler.shutdown() and not cache.exists()


def test_mcp_network_preflight_reads_only(tmp_path, monkeypatch) -> None:
    from satellite_debug_tool.core.production.fixture_runtime import FixtureRuntime
    from satellite_debug_tool.core.production.motion_network import CONTROLLER, LOCAL
    from satellite_debug_tool.tests.test_motion_network import AFTER, Fake
    from satellite_debug_tool.ui.motion_network import MotionNetwork

    settings = _settings(tmp_path, monkeypatch)
    settings.set("customer.devices", [{"ip": "192.168.251.12"}])
    runtime = FixtureRuntime()
    adapter = Fake()
    network = MotionNetwork(runtime, settings, adapter)
    profile = SimpleNamespace(local_ipv4=str(LOCAL.ip), controller_ipv4=str(CONTROLLER))
    monkeypatch.setattr(network, "_submit", lambda operation: network._receive(operation()))
    def refused():
        with pytest.raises(RuntimeError, match="motion_network_add"):
            network.require_ready(profile)
    network.inspect_for_action(refused)
    adapter.snapshot = AFTER
    network.inspect_for_action(lambda: network.require_ready(profile))
    with pytest.raises(RuntimeError, match="motion_network_check_required"):
        network.require_ready(profile)
    network.busy = True
    with pytest.raises(ValueError, match="motion_network_busy"):
        network.inspect_for_action(lambda: None)
    assert adapter.calls == ["read", "read"]


def test_mcp_vehicle_identity_and_operator_gates(monkeypatch) -> None:
    from satellite_debug_tool.core.production.vehicle_execution_hardware import VehicleOperatorAction
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    session = Mock(expected_operator_action=VehicleOperatorAction.POWER_ON)
    ws = SimpleNamespace(
        batch={"batch_id": "V", "status": "suspended"}, _abort_coordinator=SimpleNamespace(state=SimpleNamespace(value="idle")),
        _production_power_worker=None, _resolved_configuration=SimpleNamespace(sha256="frozen"),
        _batch_cleanup_active=lambda: False, prepare_vehicle_stage=Mock(),
        _identity_checks={"SN": "pending"}, _registered_serials={"SN"}, _execution_hardware=session,
    )
    ws._batch = ws.batch
    ws.vehicle_gate_ready = lambda: ProductionWorkspace.vehicle_gate_ready(ws)
    handler = Handler(SimpleNamespace(_production=ws))
    monkeypatch.setattr(handler, "_check_entry", lambda: None)
    monkeypatch.setattr(handler, "batch_status", lambda: {})
    with pytest.raises(ValueError, match="vehicle_identity_pending"):
        handler.batch_start_vehicle("V", "frozen")
    ws.prepare_vehicle_stage.assert_not_called()
    ws._identity_checks["SN"] = "consistent"
    handler.batch_start_vehicle("V", "frozen")
    ws.prepare_vehicle_stage.assert_called_once_with(interactive=False)
    ws.batch["status"] = "running"
    with pytest.raises(ValueError, match="vehicle_event_mismatch"):
        handler.batch_vehicle_event("V", "power_off")
    session.record_operator_action.assert_not_called()
    handler.batch_vehicle_event("V", "power_on")
    session.record_operator_action.assert_called_once_with(VehicleOperatorAction.POWER_ON)


def test_mcp_replay_preserves_equal_timestamps_and_null_gaps() -> None:
    from satellite_debug_tool.core.playback.series_provider import PlaybackSeriesProvider
    from satellite_debug_tool.core.protocol import ChannelSample, DataReport

    provider = PlaybackSeriesProvider()
    try:
        for value in (1.0, 2.0, float("nan")):
            provider.append_report(DataReport(500, [ChannelSample(1, value)]))
        provider.begin_epoch()
        provider.append_report(DataReport(501, [ChannelSample(1, 4.0)]))
        provider.finalize()
        first = provider.sample_page(1, 500, 501, limit=1)
        second = provider.sample_page(1, 500, 501, limit=4, cursor=first["next_cursor"])
        assert first["samples"] == [[500, 1.0]]
        assert second == {"samples": [[500, 2.0], [500, None], [500.5, None], [501, 4.0]], "next_cursor": None}
    finally:
        provider.close()
