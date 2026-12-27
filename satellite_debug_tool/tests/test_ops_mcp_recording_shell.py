"""在同一运维实例中验证录制、设备代次和回环 TCP Shell 的准入。"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace

import pytest

from satellite_debug_tool.core.product.models import Availability
from satellite_debug_tool.core.protocol import ServiceHardwareIdentity
from satellite_debug_tool.ops_mcp.mode import McpMode
from satellite_debug_tool.ops_mcp.server import OpsServer
from satellite_debug_tool.tests.test_customer_capture_epoch import _ack, _caps, _reboot
from satellite_debug_tool.tests.test_ops_mcp_device import KEY, TARGET, _fast, _identity, _mount, host
from satellite_debug_tool.tests.test_ops_mcp_shell import connect, listener, run


def _uid(stamp: int) -> ServiceHardwareIdentity:
    return ServiceHardwareIdentity(1, stamp, 1, (1, 2, 3), bytes(6), 0)


@pytest.fixture
def server(host, tmp_path):
    window = host.call.__self__._window
    with tempfile.TemporaryDirectory(dir=None if os.name == "nt" else "/tmp") as root:
        ops = OpsServer(window._customer_devices, mode=McpMode.FULL, root=Path(root),
                        shell_root=tmp_path / "shell")
        ops.controls.window = window
        window._mcp_server = ops
        try:
            yield ops
        finally:
            ops.close()
            live = host.bundle.live
            if live.is_recording():
                live.stop_customer_recording()
            if live._capture_pending_id is not None:
                _ack(host, live._capture_pending_id)


def _start(server, host, tmp_path):
    host.feed(_fast(600000, 0), _mount(600000), _uid(600000))
    result = run(server, "recording_start", **TARGET, path=str(tmp_path / "trial.sdb"))
    assert result["capture_stage"] == "negotiating_full"


def test_only_confirmed_recording_can_share_tcp(server, host, tmp_path, listener, monkeypatch):
    _start(server, host, tmp_path)
    target = dict(KEY, tcp_port=listener.getsockname()[1])
    assert run(server, "shell_connect", **target)["error"] == "device_busy"
    _ack(host, host.bundle.live._capture_pending_id)
    assert run(server, "recording_status", **KEY)["operation_busy"]
    assert run(server, "maintenance_set_weak_scan", **TARGET, enabled=True)["error"] == "device_busy"
    token, peer = connect(server, listener)
    with peer:
        args = dict(session_id=token, request_id=1, command="track ls", capture_ms=10)
        with monkeypatch.context() as patch:
            patch.setattr(server, "_manual_open", lambda: True)
            assert run(server, "shell_execute", **args)["error"] == "shell_busy"
        with monkeypatch.context() as patch:
            patch.setattr(host.bundle, "_iperf_controller", SimpleNamespace(active=True))
            assert run(server, "shell_execute", **args)["error"] == "device_busy"
        with monkeypatch.context() as patch:
            patch.setattr(host.runtime.core.product_store, "fast_availability", lambda now: Availability.STALE)
            assert run(server, "shell_execute", **args)["error"] == "device_busy"
        with monkeypatch.context() as patch:
            patch.setattr(host.bundle, "_power_monitor", SimpleNamespace(action_pending=True))
            assert run(server, "shell_execute", **args)["error"] == "device_busy"
        with monkeypatch.context() as patch:
            patch.setattr(host.bundle.live._recorder, "_is_recording", False)
            assert run(server, "shell_execute", **args)["error"] == "device_busy"
        with monkeypatch.context() as patch:
            patch.setattr(host.bundle.live._recorder, "_dropped", 1)
            assert run(server, "shell_execute", **args)["error"] == "device_busy"
        assert run(server, "shell_execute", **args)["write_status"] == "written"
        assert peer.recv(64) == b"track ls\r"
        assert run(server, "shell_disconnect", session_id=token)["state"] == "closed"
    assert run(server, "recording_stop", **TARGET)["state"] == "restoring"
    assert run(server, "shell_connect", **target)["error"] == "device_busy"
    _ack(host, host.bundle.live._capture_pending_id)
    assert run(server, "recording_status", **KEY)["stop_result"] == "closed"
    token, peer = connect(server, listener)
    with peer:
        result = run(server, "recording_start", **TARGET, path=str(tmp_path / "second.sdb"))
        assert result["error"] == "shell_busy"
        assert run(server, "shell_disconnect", session_id=token)["state"] == "closed"


def test_recording_requires_uid_and_same_instance(server, host, listener, tmp_path):
    target = dict(KEY, tcp_port=listener.getsockname()[1])
    # 重启后产品仓库仍保留旧 UID，必须等待本代硬件标识。
    host.feed(_fast(600000, 0), _uid(600000))
    _reboot(host)
    host.feed(host.meta, _identity(1250), _caps(), _fast(1250, 0))
    run(server, "recording_start", **TARGET, path=str(tmp_path / "sn.sdb"))
    _ack(host, host.bundle.live._capture_pending_id)
    assert run(server, "shell_connect", **target)["error"] == "device_busy"
    host.feed(_uid(1251))
    token, peer = connect(server, listener)
    with peer:
        assert run(server, "shell_disconnect", session_id=token)["state"] == "closed"
    run(server, "recording_stop", **TARGET)
    _ack(host, host.bundle.live._capture_pending_id)
    assert host.bundle.live.start_customer_recording(tmp_path / "manual.sdb")
    _ack(host, host.bundle.live._capture_pending_id)
    assert run(server, "shell_connect", **target)["error"] == "device_busy"


def test_reboot_once_and_old_shell_cannot_resume(server, host, listener, tmp_path, qapplication_session):
    _start(server, host, tmp_path)
    _ack(host, host.bundle.live._capture_pending_id)
    token, peer = connect(server, listener)
    with peer:
        args = dict(session_id=token, request_id=1, command="reboot", capture_ms=10)
        result = run(server, "shell_execute", **args)
        assert result["write_status"] == "written" and result["device_result"] == "unconfirmed"
        assert peer.recv(64) == b"reboot\r"
        _reboot(host)
        assert run(server, "shell_execute", **args) == result
        attempt = dict(args, request_id=2, command="track ls")
        assert run(server, "shell_execute", **attempt)["error"] == "device_busy"
        host.feed(host.meta, _identity(1250), _caps(), _uid(1250), _fast(1250, 0))
        qapplication_session.processEvents()
        _ack(host, host.bundle.live._capture_pending_id)
        assert run(server, "recording_status", **KEY)["capture_stage"] == "full"
        assert run(server, "shell_execute", **attempt)["error"] == "shell_disconnected"
        assert run(server, "shell_disconnect", session_id=token)["state"] == "closed"
        assert peer.recv(64) == b""
    new_token, peer = connect(server, listener)
    with peer:
        assert token != new_token
        assert run(server, "shell_disconnect", session_id=new_token)["state"] == "closed"


@pytest.mark.parametrize("host", ["ufd45"], indirect=True)
def test_ufd45_v11_released_operation_still_allows_shell(server, host, tmp_path, listener):
    host.feed(replace(_identity(1250), model="UFD45", protocol_version=11), _caps(), _fast(1250, 0))
    run(server, "recording_start", **TARGET, path=str(tmp_path / "ufd.sdb"))
    _ack(host, host.bundle.live._capture_pending_id)
    status = run(server, "recording_status", **KEY)
    assert status["capture_stage"] == "full" and not status["operation_busy"]
    token, peer = connect(server, listener)
    with peer:
        assert run(server, "shell_disconnect", session_id=token)["state"] == "closed"


def test_replacement_cannot_take_ownership_of_waiting_file(server, host, tmp_path):
    _start(server, host, tmp_path)
    _ack(host, host.bundle.live._capture_pending_id)
    _reboot(host)
    host.feed(replace(host.meta, device_sn="OTHER"), replace(_identity(1250), serial_number="OTHER"), _caps())
    assert run(server, "recording_status", **KEY)["capture_stage"] == "waiting_device"
    sent = len(host.sent)
    assert "error" in run(server, "recording_stop", **KEY, serial_number="OTHER")
    assert run(server, "recording_stop", **TARGET)["stop_result"] == "closed"
    assert len(host.sent) == sent


def test_same_path_reused_by_manual_recording_stays_private(server, host, tmp_path, listener):
    _start(server, host, tmp_path)
    live = host.bundle.live
    _ack(host, live._capture_pending_id)
    assert live.stop_customer_recording()
    _ack(host, live._capture_pending_id)
    path = tmp_path / "trial.sdb"
    path.rename(tmp_path / "old.sdb")
    assert live.start_customer_recording(path)
    _ack(host, live._capture_pending_id)
    assert run(server, "recording_status", **KEY)["path"] == str(path)
    assert run(server, "shell_connect", **KEY, tcp_port=listener.getsockname()[1])["error"] == "device_busy"
