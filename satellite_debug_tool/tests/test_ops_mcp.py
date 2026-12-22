"""M88 只读查询、单实例寻址和本机连接合同。"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time

from PySide6.QtNetwork import QLocalSocket
import pytest

from satellite_debug_tool.core.comm import EndpointDatagram, UdpEndpointBroker
from satellite_debug_tool.core.config import Settings
from satellite_debug_tool.core.customer import CustomerDeviceDirectory
from satellite_debug_tool.core.protocol import CmdType, ServiceFastState, ServiceIdentity, build_frame
from satellite_debug_tool.core.session import EndpointSessionDirectory, SessionOperationClass
from satellite_debug_tool.ops_mcp import protocol
from satellite_debug_tool.ops_mcp.client import call
from satellite_debug_tool.ops_mcp.queries import query
from satellite_debug_tool.ops_mcp.mode import McpMode
from satellite_debug_tool.ops_mcp.server import OpsServer


@pytest.fixture
def devices(monkeypatch, tmp_path):
    settings = Settings(config_directory=tmp_path)
    settings.set("customer.devices", [{"ip": f"127.0.0.{n}", "port": 4004} for n in range(1, 5)])
    broker = UdpEndpointBroker(local_port=0)
    frames = []
    monkeypatch.setattr(broker, "start_broker", lambda: True)
    monkeypatch.setattr(broker, "send_to", lambda ep, frame: not frames.append((ep, frame)))
    sessions = EndpointSessionDirectory(broker)
    directory = CustomerDeviceDirectory(settings, sessions)
    try:
        for n, ep in enumerate(directory.endpoints(), 1):
            directory.attach(ep)
            runtime = directory.runtime(ep)
            meta = b"\x02\x031.0\x05afd01\x03SN" + str(n).encode()
            fast = struct.pack("<BII6B6f", 1, 1000, 0xfff, 0, 3, 1, 1, 3, 0, n, 0, 0, 0, 0, n-1)
            data = build_frame(CmdType.META_INFO, meta) + build_frame(CmdType.SERVICE_FAST_STATE, fast)
            runtime.feed_datagram(EndpointDatagram(ep, data, time.time_ns(), time.monotonic_ns()))
            runtime.core.product_store.feed(ServiceIdentity(1, 1000, 0x17, "AFD01", f"SN{n}", "1.0", "", 8))
        yield directory, frames
    finally:
        directory.shutdown()
        sessions.shutdown()


def test_overview_is_passive(devices):
    directory, frames = devices
    directory.select_endpoint(directory.endpoints()[2])
    before = list(frames)
    rows = query(directory, "get_overview", {"fields": ["attitude", "beam", "gnss", "temperature", "fan"]})["devices"]
    assert len(rows) == 4
    for n, row in enumerate(rows, 1):
        assert row["connection_phase"] == "ONLINE"
        assert row["identity"]["serial_number"]["value"] == f"SN{n}"
        assert row["firmware_sources"] == {"debug_firmware": "1.0", "product_firmware": "1.0"}
        assert row["snr_db"]["value"] == n - 1
        assert row["locked"]["value"] is True
        assert row["attitude"]["roll_deg"]["value"] == n
        assert row["beam"]["beam_el_deg"]["value"] == 0
        assert row["gnss"]["latitude_deg"]["availability"] == "unsupported"
        assert len(row["temperature"]) == 3 and row["fan"] == []
    assert frames == before
    assert directory.active_endpoint() == directory.endpoints()[2]


def test_connection_identity_epoch_and_staleness(devices):
    directory, _ = devices
    a, b, c, d = directory.endpoints()
    directory.detach(a)
    other_meta = build_frame(CmdType.META_INFO, b"\x02\x031.0\x05afd01\x03SN9")
    directory.runtime(b).feed_datagram(EndpointDatagram(b, other_meta, time.time_ns(), time.monotonic_ns()))
    store = directory.runtime(c).core.product_store
    store.feed(_fast(2000, 0), received_monotonic=time.monotonic() - 5)
    other = directory.runtime(d).core.product_store
    epoch = other.telemetry_epoch
    other.begin_telemetry_epoch()
    offline, conflict, stale, reset = query(directory, "get_overview", {})["devices"]
    assert offline["connection_phase"] == "DISCONNECTED" and "snr_db" not in offline
    assert conflict["identity_conflict"] and "snr_db" not in conflict
    assert stale["snr_db"]["availability"] == "stale" and stale["snr_db"]["age_ms"] >= 5000
    assert reset["telemetry_epoch"] > epoch
    assert reset["snr_db"]["value"] is None
    assert query(directory, "get_snr_summary", {"window_s": 60})["devices"][3]["snr"]["status"] == "empty"
    directory.attach(a)
    row = query(directory, "get_overview", {"endpoints": [offline["endpoint"]]})["devices"][0]
    assert row["connection_phase"] == "WAITING" and "snr_db" not in row


def _fast(ms: int, snr: float) -> ServiceFastState:
    return ServiceFastState(1, ms, 1 << 11, 0, 0, False, 0, 0, False, 0, 0, 0, 0, 0, snr)


@pytest.mark.parametrize("seconds,count,mean", [(1, 2, 1), (60, 3, 0), (300, 4, 1)])
def test_summary_preserves_device_time_and_gaps(devices, seconds, count, mean):
    directory, _ = devices
    store = directory.runtime(directory.endpoints()[0]).core.product_store
    store.begin_telemetry_epoch()
    for ms, value in [(1000, 4), (241000, -2), (300000, -2), (301000, 4)]:
        store.feed(_fast(ms, value))
    rows = query(directory, "get_snr_summary", {"endpoints": ["127.0.0.1:4004", "127.0.0.9:4004"],
                                                "window_s": seconds})["devices"]
    result = rows[0]["snr"]
    assert result["min_db"] == -2 and result["max_db"] == 4
    assert result["mean_db"] == mean and result["count"] == count
    assert result["min_device_ms"] == (300000 if seconds == 1 else 241000)
    assert result["start_device_ms"] == 301000 - seconds * 1000
    assert result["end_device_ms"] == 301000
    assert rows[1]["error"] == "unknown_endpoint"


@pytest.mark.parametrize("method,params", [
    ("start_recording", {}), ("get_overview", {"fields": ["other"]}),
    ("get_overview", {"endpoints": []}), ("get_overview", {"endpoints": [{}]}),
    ("get_overview", {"write": True}), ("get_overview", {"fields": ["beam", "beam"]}),
    *[("get_snr_summary", {"window_s": v}) for v in (0, 301, True, 1.5, "1", None)],
])
def test_only_valid_queries(method, params):
    with pytest.raises(ValueError):
        query(None, method, params)


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else None) as path:
        yield Path(path)


def test_discovery_and_session_validation(root):
    with pytest.raises(ValueError, match="ops_not_running"):
        protocol.select_instance(root, None)
    disabled = OpsServer(None, root=root, mode=McpMode.OFF)
    with pytest.raises(ValueError, match="mcp_disabled"):
        protocol.select_instance(root, None)
    assert not disabled.server.isListening()
    first = OpsServer(None, root=root, mode=McpMode.READ_ONLY)
    second = OpsServer(None, root=root, mode=McpMode.READ_ONLY)
    try:
        with pytest.raises(ValueError, match="instance_required"):
            protocol.select_instance(root, None)
        assert protocol.select_instance(root, second.instance) == second.instance
        request = dict(instance=second.instance, method="get_overview", params={}, version=protocol.VERSION)
        assert first._dispatch(protocol.encode(request))["error"] == "instance_mismatch"
        request["version"] += 1
        assert second._dispatch(protocol.encode(request))["error"] == "version_mismatch"
    finally:
        for server in (first, second, disabled):
            server.close()
    assert list(root.glob("*.json")) == []


def _exchange(root, request):
    socket = QLocalSocket()
    socket.connectToServer(protocol.address(root, protocol.select_instance(root, None)))
    assert socket.waitForConnected(1000)
    socket.write(request)
    socket.flush()
    assert socket.waitForReadyRead(1000)
    return json.loads(bytes(socket.readAll()))


def test_ipc_roundtrip_and_reconnect(devices, root, qapplication_session):
    directory, _ = devices
    server = OpsServer(directory, mode=McpMode.READ_ONLY, root=root)
    try:
        with ProcessPoolExecutor(max_workers=1) as pool:
            def run(func, *args, **kwargs):
                future = pool.submit(func, *args, **kwargs)
                deadline = time.monotonic() + 4
                while not future.done() and time.monotonic() < deadline:
                    qapplication_session.processEvents()
                    time.sleep(.001)
                return future.result(timeout=1)

            assert run(_exchange, root, b"bad\n")["error"] == "invalid_json"
            assert run(_exchange, root, b"x" * (protocol.MAX_REQUEST + 1))["error"] == "request_too_large"
            for _ in range(2):
                reply = run(call, "get_overview", {}, root=root)
                assert reply["instance"] == server.instance and len(reply["devices"]) == 4
                assert reply["devices"][0]["locked"]["value"] is True
    finally:
        server.close()


def test_summary_anchors_last_finite_sample_and_reports_fast_freshness(devices):
    directory, _ = devices
    store = directory.runtime(directory.endpoints()[0]).core.product_store
    store.feed(_fast(1500, -5.0))
    store.feed(_fast(5000, float("nan")))
    row = query(directory, "get_snr_summary", {"window_s": 1})["devices"][0]
    assert row["snr"]["count"] == 2
    assert row["snr"]["end_device_ms"] == 1500
    assert row["snr"]["current_snr_db"]["availability"] == "non_finite"
    assert row["snr"]["fast_state"] == "valid"
    assert len(store.snr_history(window_s=1)[0]) == 1
    assert store.snr_history(window_s=1)[0][0] == 5.0
    protocol.encode(row)


def test_user_edition_rejects_mcp():
    proc = subprocess.run([sys.executable, "-m", "satellite_debug_tool.main_user", "--mcp"],
                          capture_output=True, text=True, timeout=20)
    assert proc.returncode and "User edition supports customer features only" in proc.stderr


def test_peer_disconnect_releases_connection(devices, root, qapplication_session):
    directory, _ = devices
    server = OpsServer(directory, mode=McpMode.READ_ONLY, root=root)
    client = QLocalSocket()
    try:
        client.connectToServer(protocol.address(root, server.instance))
        assert client.waitForConnected(1000)
        client.write(b'{"version":')
        client.flush()
        deadline = time.monotonic() + 2
        while not server.clients and time.monotonic() < deadline:
            qapplication_session.processEvents()
        assert len(server.clients) == 1
        client.abort()
        while server.clients and time.monotonic() < deadline:
            qapplication_session.processEvents()
        assert not server.clients
        assert all(device.connection_phase == "ONLINE" for device in directory.devices())
    finally:
        server.close()


def test_device_disconnect_protects_live_transaction(devices, root):
    directory, _ = devices
    target = directory.endpoints()[0]
    lease = directory.attachment(target)
    runtime = directory.runtime(target)
    owner = object()
    server = OpsServer(directory, mode=McpMode.DEVICES, root=root)
    try:
        assert runtime.acquire_operation(lease.capability, owner, purpose="rf",
                                         allowed_operations={SessionOperationClass.MUTATING})
        try:
            request = dict(version=protocol.VERSION, instance=server.instance, method="device_disconnect",
                           params=dict(ip=target[0], port=target[1]))
            assert server._dispatch(protocol.encode(request)) == {"error": "disconnect_refused"}
            assert directory.attachment(target) is lease
        finally:
            assert runtime.release_operation(owner)
    finally:
        server.close()
