"""四个回环 UDP 端点共用运维实例，UDP 在 broker 截断，TCP 只接入本机监听器。"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import socket
import time

import pytest

from satellite_debug_tool.core.comm import EndpointDatagram
from satellite_debug_tool.core.protocol import ServiceControlOp, ServiceControlResponse
from satellite_debug_tool.ops_mcp.server import OpsServer
from satellite_debug_tool.tests.test_customer_capture_epoch import _caps, _reboot
from satellite_debug_tool.tests.test_ops_mcp_device import EP, TARGET, _fast, _identity, host
from satellite_debug_tool.tests.test_ops_mcp_recording_shell import _uid, server
from satellite_debug_tool.tests.test_ops_mcp_shell import run


def _track(server: OpsServer, endpoint: tuple[str, int]) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        key = f"{endpoint[0]}:{endpoint[1]}"
        result = run(server, "shell_connect", endpoint=key, tcp_port=listener.getsockname()[1])
        assert result.get("state") == "connected", result
        assert server.shell.endpoint == endpoint
        session = result["session_id"]
        peer, _ = listener.accept()
        with peer:
            peer.settimeout(2)
            reply = run(server, "shell_execute", session_id=session, request_id=1,
                        command="track ls", capture_ms=0)
            assert reply["write_status"] == "written" and reply["device_result"] == "unconfirmed"
            assert run(server, "shell_disconnect", session_id=session)["state"] == "closed"
            with peer.makefile("rb") as wire:
                assert wire.read() == b"track ls\r"


@pytest.mark.parametrize("stop_waiting", [True, False])
def test_reboot_isolated_from_three_other_full_recordings(
    server, host, tmp_path: Path, qapplication_session, stop_waiting: bool,
) -> None:
    directory = server.directory
    factory = server.controls.window._customer_bundle_factory
    for index in range(1, 4):
        directory.add((EP[0], EP[1] + index), select=False)

    def feed(endpoint, *records) -> None:
        datagram = EndpointDatagram(endpoint, repr(records).encode(), time.time_ns(), time.monotonic_ns())
        directory.attachment(endpoint).runtime.feed_decoded_datagram(datagram, records)

    def ack(endpoint) -> None:
        rid = factory.bundle(endpoint).live._capture_pending_id
        assert rid is not None
        feed(endpoint, ServiceControlResponse(1, rid, ServiceControlOp.SET_CAPTURE_PROFILE,
                                               0, 64, 0, 0, 0, 0, 0, False))

    targets = {}
    for index, device in enumerate(directory.devices()):
        endpoint = device.endpoint
        if endpoint != EP:
            assert factory.bundle(endpoint).binding.attach()
        sn = TARGET["serial_number"] if endpoint == EP else f"M93-{index:03}"
        targets[endpoint] = dict(endpoint=device.key, serial_number=sn)
        feed(endpoint, replace(host.meta, device_sn=sn), replace(_identity(600000), serial_number=sn),
             replace(_uid(600000), uid_words=(1, 2, index + 3)),
             replace(_caps(), timestamp=600000), _fast(600000, 0))
        start = run(server, "recording_start", **targets[endpoint], path=str(tmp_path / f"{sn}.sdb"))
        assert start.get("capture_stage") == "negotiating_full", start
    for endpoint in targets:
        ack(endpoint)

    def stages() -> list[str]:
        return [run(server, "recording_status", endpoint=t["endpoint"])["capture_stage"]
                for t in targets.values()]

    assert stages() == ["full"] * 4
    _reboot(host)
    assert stages() == ["waiting_device", "full", "full", "full"]
    if stop_waiting:
        frames = len(host.sent)
        wrong = dict(targets[EP], serial_number="M93-WRONG")
        assert run(server, "recording_stop", **wrong)["error"] == "device_identity_unavailable"
        stop = run(server, "recording_stop", **targets[EP])
        assert stop.get("stop_result") == "closed", stop
        assert len(host.sent) == frames
    for endpoint in targets:
        if endpoint != EP:
            feed(endpoint, _fast(600050, 0))
            _track(server, endpoint)
    assert stages() == ["idle" if stop_waiting else "waiting_device", "full", "full", "full"]
    if not stop_waiting:
        host.feed(host.meta, _identity(1250), _caps(), _uid(1250), _fast(1250, 0))
        qapplication_session.processEvents()
        assert stages() == ["negotiating_full", "full", "full", "full"]
        ack(EP)
        assert stages() == ["full"] * 4
        _track(server, EP)
    for endpoint, target in targets.items():
        if endpoint != EP or not stop_waiting:
            assert run(server, "recording_stop", **target)["state"] == "restoring"
            ack(endpoint)
        assert run(server, "recording_status", endpoint=target["endpoint"])["stop_result"] == "closed"
        assert (tmp_path / f"{target['serial_number']}.sdb").stat().st_size > 0
