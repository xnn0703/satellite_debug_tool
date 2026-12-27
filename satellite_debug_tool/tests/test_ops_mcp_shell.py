"""M89 设备 Shell 准入、因果边界和生命周期。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication
import pytest

from satellite_debug_tool.ops_mcp import protocol, shell
from satellite_debug_tool.ops_mcp.mode import McpMode
from satellite_debug_tool.ops_mcp.server import OpsServer
from satellite_debug_tool.core.tcp_shell.transport import ShellLinkError


def wait(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return
        time.sleep(.002)
    pytest.fail("Shell event deadline exceeded")


@pytest.fixture
def host(tmp_path, request):
    root = tempfile.TemporaryDirectory(dir=None if os.name == "nt" else "/tmp")
    request.addfinalizer(root.cleanup)
    device = SimpleNamespace(endpoint=("127.0.0.1", 4004), key="127.0.0.1:4004",
                             operation_busy=False, identity_conflict=False, recording_active=False)
    directory = SimpleNamespace(devices=lambda: (device,), manual=False, configuration_blocked=False,
                                attachment=lambda endpoint: None)
    server = OpsServer(directory, mode=McpMode.FULL, root=Path(root.name), shell_root=tmp_path / "logs",
                       manual_open=lambda: directory.manual)
    try:
        yield server
    finally:
        server.close()


def submit(host, method, **params):
    results = []
    data = protocol.encode(dict(version=protocol.VERSION, method=method, params=params, instance=host.instance))
    error = host._dispatch(data, results.append)
    if error is not None:
        results.append(error)
    return results


def run(host, method, **params):
    results = submit(host, method, **params)
    wait(lambda: results)
    assert len(results) == 1
    return results[0]


@pytest.fixture
def listener():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(2)
        yield server


def connect(host, listener):
    result = run(host, "shell_connect", endpoint="127.0.0.1:4004", tcp_port=listener.getsockname()[1])
    assert result["state"] == "connected"
    peer, _ = listener.accept()
    peer.settimeout(2)
    return result["session_id"], peer


@pytest.mark.parametrize("value", ["", "  ", "x\n", "x\ry", "abc\0", "abc\t", "a\x1b[B", "x\u2028y",
                                   " rb ", "RB file", "YModem", "x; ymodem", "x && 'rb'", "x"*513, {}])
def test_reject_non_command_or_transfer(value):
    with pytest.raises(ValueError):
        shell.validate_command(value)


def test_user_edition_and_read_only_flag(tmp_path):
    proc = subprocess.run([sys.executable, "-m", "satellite_debug_tool.main_user", "--mcp-shell"],
                          capture_output=True, text=True, timeout=20)
    assert proc.returncode and "User edition supports customer features only" in proc.stderr
    readonly = OpsServer(None, mode=McpMode.OFF, root=tmp_path)
    try:
        for method in shell.METHODS:
            assert run(readonly, method)["error"] == "shell_disabled"
    finally:
        readonly.close()


def test_targets_and_exclusion(host, listener):
    endpoint = "127.0.0.1:4004"
    assert run(host, "shell_connect", endpoint="127.0.0.2:4004")["error"] == "unknown_endpoint"
    assert run(host, "shell_connect", endpoint=endpoint, tcp_port=True)["error"] == "invalid_tcp_port"
    assert run(host, "shell_connect", endpoint=endpoint, serial_port="COM9")["error"] == "invalid_serial_target"
    host.directory.manual = True
    assert run(host, "shell_connect", endpoint=endpoint)["error"] == "shell_busy"
    host.directory.manual = False
    device = host.directory.devices()[0]
    device.identity_conflict = True
    assert run(host, "shell_connect", endpoint=endpoint)["error"] == "identity_conflict"
    device.identity_conflict = False
    token, peer = connect(host, listener)
    with peer:
        assert run(host, "shell_connect", endpoint=endpoint)["error"] == "shell_busy"
        assert run(host, "shell_disconnect", session_id="old")["error"] == "unknown_shell_session"
        device.operation_busy = True
        assert run(host, "shell_execute", session_id=token, request_id=1, command="help")["error"] == "device_busy"
        assert run(host, "shell_disconnect", session_id=token)["state"] == "closed"
        assert peer.recv(8) == b""
    device.operation_busy = False
    other, peer = connect(host, listener)
    with peer:
        assert token != other
        assert run(host, "shell_read", session_id=token)["error"] == "unknown_shell_session"
        assert run(host, "shell_disconnect", session_id=token)["error"] == "unknown_shell_session"
        assert host.shell_active()


def test_execute_stream_and_evidence(host, listener, tmp_path):
    token, peer = connect(host, listener)
    with peer:
        peer.sendall(b"banner\r\n")
        wait(lambda: host.shell._end == 8)
        params = dict(session_id=token, request_id=1, command="ota status", capture_ms=200)
        result = submit(host, "shell_execute", **params)
        assert peer.recv(128) == b"ota status\r"
        assert run(host, "shell_execute", **params)["error"] == "shell_busy"
        peer.sendall(b"ota status\r\n")
        wait(lambda: result)
        assert result[0]["device_result"] == "unconfirmed"
        assert result[0]["write_status"] == "written" and result[0]["output"] == "ota status\r\n"
        assert result[0]["cursor"] == 8
        assert run(host, "shell_execute", **params) == result[0]
        conflict = {**params, "command": "help"}
        assert run(host, "shell_execute", **conflict)["error"] == "request_conflict"
        params.update(command="查询", request_id=2, capture_ms=20)
        silent = run(host, "shell_execute", **params)
        assert silent["write_status"] == "written" and silent["output"] == ""
        assert peer.recv(128) == "查询\r".encode()
        cursor = silent["next_cursor"]
        data = "结果".encode()
        peer.sendall(data[:2])
        wait(lambda: host.shell._end == cursor + 2)
        assert run(host, "shell_read", session_id=token, cursor=cursor)["next_cursor"] == cursor
        peer.sendall(data[2:])
        wait(lambda: host.shell._end == cursor + len(data))
        output = run(host, "shell_read", session_id=token, cursor=cursor)
        assert output["output"] == "结果"
        assert run(host, "shell_read", session_id=token, cursor=cursor) == output
        assert run(host, "shell_execute", **conflict)["error"] == "unexpected_request_id"
        assert run(host, "shell_disconnect", session_id=token)["state"] == "closed"
        assert not host.shell_active()
    log, = (tmp_path / "logs").iterdir()
    lines = [json.loads(line) for line in (log / "transcript.jsonl").read_text().splitlines()]
    assert [bytes.fromhex(r["hex"]) for r in lines if r["direction"] == "tx"] == [b"ota status\r", "查询\r".encode()]
    assert json.loads((log / "manifest.json").read_text())["status"] == "complete"


def test_peer_closed_keeps_bounded_tail(host, listener, monkeypatch):
    monkeypatch.setattr(shell, "_CAPACITY", 12)
    token, peer = connect(host, listener)
    with peer:
        peer.sendall(b"old-data" + b"hello world!")
    wait(lambda: not host.shell_active())
    result = run(host, "shell_read", session_id=token)
    assert result["output"] == "hello world!" and result["dropped_bytes"] == 8
    assert result["next_cursor"] == 20 and result["close_reason"] == "peer-closed"
    assert run(host, "shell_execute", session_id=token, command="help", request_id=1)["error"] == "shell_disconnected"


def test_connect_failure_releases_slot(host):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        result = run(host, "shell_connect", endpoint="127.0.0.1:4004", tcp_port=sock.getsockname()[1])
    assert result["error"].startswith("connect_failed") and not host.shell_active()


def test_serial_link_write_and_failure(host, monkeypatch):
    from satellite_debug_tool.core.tcp_shell import worker

    class SerialPeer:
        label = "COM7@921600"
        data = b""
        sent = []
        closed = False

        def open(self):
            pass

        def close(self):
            self.closed = True

        def recv(self, timeout_s):
            time.sleep(.004)
            data, self.data = self.data, b""
            return data

        def send(self, data):
            self.sent.append(data)
            if len(self.sent) == 2:
                raise ShellLinkError("write fault")
            self.data = b"serial response"

    peer = SerialPeer()
    monkeypatch.setattr(shell, "list_serial_ports", lambda: ["COM7"])
    monkeypatch.setattr(worker, "create_link", lambda target, **kwargs: peer)
    assert run(host, "shell_connect", serial_port="COM8")["error"] == "unknown_serial_port"
    assert run(host, "shell_connect", serial_port="COM7", baudrate=0)["error"] == "invalid_baudrate"
    connected = run(host, "shell_connect", serial_port="COM7", baudrate=921600)
    assert connected["target"] == dict(transport="serial", port="COM7", baudrate=921600)
    params = dict(session_id=connected["session_id"], command="help", capture_ms=80)
    assert run(host, "shell_execute", request_id=1, **params)["output"] == "serial response"
    failed = run(host, "shell_execute", request_id=2, **params)
    assert failed["write_status"] == "failed" and failed["write_error"] == "write fault"
    wait(lambda: not host.shell_active())
    assert peer.sent == [b"help\r"] * 2 and peer.closed


def test_session_idle_and_server_close(host, listener, monkeypatch):
    monkeypatch.setattr(shell, "_IDLE_MS", 100)
    _, peer = connect(host, listener)
    with peer:
        wait(lambda: not host.shell_active())
        assert peer.recv(16) == b""
    _, peer = connect(host, listener)
    with peer:
        host.close()
        assert not host.shell_active()
        assert peer.recv(16) == b""


def test_manual_shell_and_agent_exclude_each_other(tmp_path, listener, monkeypatch):
    import os
    import tempfile
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.ui.main_window import MainWindow

    with tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else None) as root:
        monkeypatch.setattr(protocol, "registry_dir", lambda: Path(root))
        settings = Settings(config_directory=tmp_path)
        settings.set("customer.devices", [{"ip": "127.0.0.1", "port": 4004}])
        window = MainWindow(settings=settings)
        window.start_mcp(McpMode.FULL)
        server = window._mcp_server
        try:
            dialog = window._customer.open_tcp_shell_dialog()
            assert run(server, "shell_connect", endpoint="127.0.0.1:4004")["error"] == "shell_busy"
            assert dialog.close()
            wait(lambda: not window._customer.shell_dialog_open())
            token, peer = connect(server, listener)
            with peer:
                assert window._customer.open_tcp_shell_dialog() is None
                assert not window._customer.shell_dialog_open()
                assert run(server, "shell_disconnect", session_id=token)["state"] == "closed"
            assert window._customer.open_tcp_shell_dialog().close()
        finally:
            assert window.close()
            window.deleteLater()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX pseudo-terminal")
def test_serial_pty_roundtrip(host, monkeypatch):
    import fcntl
    import os
    import pty
    import select
    import serial.serialposix as posix

    ioctl = fcntl.ioctl

    def terminal_ioctl(fd, request, *args):
        if request in (posix.TIOCMBIC, posix.TIOCMBIS):
            return 0  # PTY 没有硬件 DTR/RTS。
        return ioctl(fd, request, *args)

    monkeypatch.setattr(fcntl, "ioctl", terminal_ioctl)
    master, slave = pty.openpty()
    try:
        port = os.ttyname(slave)
        monkeypatch.setattr(shell, "list_serial_ports", lambda: [port])
        connected = run(host, "shell_connect", serial_port=port)
        assert connected["target"]["baudrate"] == 115200 and connected["evidence_id"]
        token = connected["session_id"]
        pending = submit(host, "shell_execute", session_id=token, command="help", request_id=1)
        assert select.select([master], [], [], 2)[0]
        assert os.read(master, 80) == b"help\r"
        os.write(master, b"simulated serial reply\r\n")
        wait(lambda: pending)
        assert pending[0]["output"] == "simulated serial reply\r\n"
        assert run(host, "shell_disconnect", session_id=token)["state"] == "closed"
    finally:
        os.close(master)
        os.close(slave)
