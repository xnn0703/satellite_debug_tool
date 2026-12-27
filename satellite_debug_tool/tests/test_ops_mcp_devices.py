"""M90 普通启动、权限与设备管理的回归测试。"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QMessageBox

from satellite_debug_tool.core.config import Settings, SettingsSaveError
from satellite_debug_tool.edition import Edition
from satellite_debug_tool.main import _create_window
from satellite_debug_tool.ops_mcp import protocol
from satellite_debug_tool.ops_mcp.mode import McpMode
from satellite_debug_tool.ui.engineering_session_host import ENGINEERING_SERIAL
from satellite_debug_tool.ui.settings_dialog import SettingsDialog, SETTINGS_SCOPE_CUSTOMER


@pytest.fixture
def settings(tmp_path, monkeypatch, qapplication_session):
    # 离线测试没有 app.exec() 主循环。在下一次全局换肤前完成已关闭窗口的销毁。
    qapplication_session.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    with tempfile.TemporaryDirectory(dir=None if os.name == "nt" else "/tmp") as root:
        monkeypatch.setattr(protocol, "registry_dir", lambda: Path(root))
        monkeypatch.setattr(sys, "argv", ["ops"])
        monkeypatch.delenv("SATELLITE_UPDATE_HEALTH_REQUEST", raising=False)
        result = Settings(config_directory=tmp_path)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            result.set("device_udp.local_port", sock.getsockname()[1])
        yield result
        qapplication_session.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def call(window, method, **params):
    server = window._mcp_server
    data = protocol.encode(dict(version=protocol.VERSION, instance=server.instance, method=method, params=params))
    return server._dispatch(data, lambda _: pytest.fail("unexpected asynchronous operation"))


@pytest.fixture
def window(settings):
    host = _create_window(settings=settings)
    try:
        yield host
    finally:
        assert host.close()
        host.deleteLater()


@pytest.mark.parametrize("mode", list(McpMode))
def test_settings_next_launch(settings, tmp_path, mode):
    dialog = SettingsDialog(settings, scope=SETTINGS_SCOPE_CUSTOMER)
    assert dialog._mcp_mode.currentData() == "full"
    dialog._mcp_mode.setCurrentIndex(dialog._mcp_mode.findData(mode.value))
    dialog._on_accept()
    dialog.deleteLater()
    saved = Settings(config_directory=tmp_path)
    assert McpMode.startup(saved, ["--mcp"]) is McpMode.READ_ONLY
    assert McpMode.startup(saved, ["--mcp-shell"]) is McpMode.FULL
    host = _create_window(settings=saved)
    try:
        server = host._mcp_server
        assert server.mode is mode
        assert server.server.isListening() == (mode is not McpMode.OFF)
        if mode is McpMode.OFF:
            with pytest.raises(ValueError, match="mcp_disabled"):
                protocol.select_instance(protocol.registry_dir(), None)
            return
        assert call(host, "get_overview")["mode"] == mode.value
        result = call(host, "device_configure", ip="127.0.0.1")
        if mode is McpMode.READ_ONLY:
            assert result == {"error": "device_management_disabled"}
            assert not host._customer_devices.devices()
        else:
            assert result["endpoint"] == "127.0.0.1:4004"
        if mode is not McpMode.FULL:
            assert call(host, "shell_connect", endpoint="127.0.0.1:4004") == {"error": "shell_disabled"}
    finally:
        assert host.close()
        host.deleteLater()


def test_recovery_and_edition(settings, tmp_path, monkeypatch):
    settings.set("mcp.startup_mode", "unknown")
    assert McpMode.startup(settings, []) is McpMode.OFF
    settings.set("mcp", "malformed")
    assert McpMode.startup(settings, []) is McpMode.OFF
    monkeypatch.setattr(type(settings), "device_configuration_blocked", property(lambda self: True))
    assert McpMode.startup(settings, ["--mcp-shell"]) is McpMode.OFF
    user = Settings(edition=Edition.USER, config_directory=tmp_path / "user")
    dialog = SettingsDialog(user, scope=SETTINGS_SCOPE_CUSTOMER)
    assert not hasattr(dialog, "_mcp_mode")
    dialog.deleteLater()


def test_mode_save_failure_preserves_previous_permission(settings, monkeypatch):
    settings.set("mcp.startup_mode", "off")
    dialog = SettingsDialog(settings)
    dialog._mcp_mode.setCurrentIndex(dialog._mcp_mode.findData("full"))
    def fail():
        raise SettingsSaveError("injected")
    monkeypatch.setattr(settings, "save", fail)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: None)
    dialog._on_accept()
    assert McpMode.saved(settings) is McpMode.OFF
    dialog.deleteLater()


@pytest.mark.parametrize("health", [True, False])
def test_special_startup(settings, monkeypatch, health):
    if health:
        monkeypatch.setenv("SATELLITE_UPDATE_HEALTH_REQUEST", "health")
    else:
        monkeypatch.setattr(sys, "argv", ["ops", "--smoke-test"])
    host = _create_window(settings=settings)
    assert host._mcp_server is None
    assert host.close()
    host.deleteLater()


def test_target_validation_and_capacity(window):
    for ip in ("", "localhost", "::1", "0.0.0.0", "224.0.0.1", "255.255.255.255", 42):
        assert "error" in call(window, "device_connect", ip=ip)
    for port in (0, 65536, True, 1.0, "4004", None):
        assert "error" in call(window, "device_configure", ip="127.0.0.1", port=port)
    assert "error" in call(window, "device_connect", ip="127.0.0.1", local_port=1234)
    assert "error" in call(window, "device_connect", ip="127.0.0.1", previous_endpoint="127.0.0.1:1")
    assert call(window, "device_disconnect", ip="127.0.0.1") == {"error": "unknown_endpoint"}
    assert not window._customer_devices.endpoints()
    for port in (1, 65535, 4004, 4005):
        assert call(window, "device_configure", ip="127.0.0.1", port=port)["configuration_changed"]
    assert call(window, "device_connect", ip="127.0.0.2") == {"error": "device_capacity"}
    assert not call(window, "device_configure", ip="127.0.0.1")["configuration_changed"]
    assert window._customer_devices.active_endpoint() == ("127.0.0.1", 1)


def test_move_preserves_record(window, tmp_path):
    directory = window._customer_devices
    original = call(window, "device_configure", ip="127.0.0.1")
    directory.update_accessories(("127.0.0.1", 4004), iperf={"server": "127.0.0.8"})
    call(window, "device_configure", ip="127.0.0.2")
    assert call(window, "device_configure", ip="127.0.0.2", previous_endpoint=original["endpoint"]) == {
        "error": "endpoint_conflict"}
    assert call(window, "device_configure", ip="127.0.0.3", previous_endpoint="") == {
        "error": "unknown_previous_endpoint"}
    result = call(window, "device_configure", ip="127.0.0.3", port=4999, previous_endpoint=original["endpoint"])
    assert result["configuration_changed"] and result["device_id"] == original["device_id"]
    assert directory.active_endpoint() == ("127.0.0.3", 4999)
    record = Settings(config_directory=tmp_path).get("customer.devices")[0]
    assert (record["ip"], record["port"], record["id"]) == ("127.0.0.3", 4999, original["device_id"])
    assert record["iperf"]["server"] == "127.0.0.8"


def test_commit_and_attachment_failures(window, settings, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise SettingsSaveError("injected")
    with monkeypatch.context() as patch:
        patch.setattr(settings, "save", fail)
        assert call(window, "device_connect", ip="127.0.0.1") == {"error": "configuration_save_failed"}
        assert not window._customer_devices.endpoints()
        assert not settings.get("customer.devices")
    monkeypatch.setattr(window._endpoint_directory, "acquire_customer_attachment", fail)
    result = call(window, "device_connect", ip="127.0.0.1")
    assert result["error"].startswith("connect_failed: configuration retained")
    assert Settings(config_directory=tmp_path).get("customer.devices")[0]["ip"] == "127.0.0.1"
    assert call(window, "get_overview")["devices"][0]["connection_phase"] == "DISCONNECTED"


def test_unselected_attachment_and_guards(window, monkeypatch, tmp_path):
    directory = window._customer_devices
    first = call(window, "device_connect", ip="127.0.0.1")
    target = ("127.0.0.2", 4004)
    result = call(window, "device_connect", ip=target[0])
    assert first["mode"] == "full" and first["local_port"] == result["active_local_port"]
    assert result["configuration_changed"] and result["connection_phase"] == "WAITING"
    assert directory.active_endpoint() == ("127.0.0.1", 4004)
    lease = directory.attachment(target)
    assert not call(window, "device_connect", ip=target[0])["connection_changed"]
    assert directory.attachment(target) is lease
    assert "device_busy" in call(window, "device_configure", ip="127.0.0.3", previous_endpoint=result["endpoint"])["error"]
    live = window._customer_bundle_factory.bundle(target).live
    path = tmp_path / "unselected.sdb"
    assert live.start_customer_recording(path)
    assert directory.active_endpoint() != target
    assert not window._engineering_mode_block_reason(ENGINEERING_SERIAL)
    with monkeypatch.context() as patch:
        patch.setattr(live._recorder, "stop", lambda: False)
        assert call(window, "device_disconnect", ip=target[0]) == {"error": "disconnect_refused"}
        assert live.is_recording() and directory.attachment(target) is lease
    with monkeypatch.context() as patch:
        patch.setattr(window._mcp_server, "shell", SimpleNamespace(active=True, endpoint=target))
        assert call(window, "device_disconnect", ip=target[0]) == {"error": "shell_busy"}
    with monkeypatch.context() as patch:
        patch.setattr(window._customer, "_tcp_shell_dialog", SimpleNamespace(workspace=SimpleNamespace(shell_endpoint=target)))
        assert call(window, "device_disconnect", ip=target[0]) == {"error": "shell_busy"}
    assert directory.attachment(target) is lease
    assert live.is_recording()
    assert call(window, "device_disconnect", ip=target[0])["connection_changed"]
    assert not live.is_recording() and path.is_file()
    assert live.customer_recording_status()["stop_result"] == "closed"
    assert not call(window, "device_disconnect", ip=target[0])["connection_changed"]
    assert directory.attachment(("127.0.0.1", 4004)) is not None
    assert len(directory.endpoints()) == 2


def test_active_mcp_ota_blocks_shutdown_and_manual_shell(window, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(window._mcp_server.firmware, "controller", SimpleNamespace(active=True))
        assert window._customer.open_tcp_shell_dialog() is None
        assert not window.close()
        assert window._mcp_server.server.isListening()
