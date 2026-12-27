"""检查实际 stdio 工具与文档合同。--schema 只检查接口，默认另跑四台 UDP 回环集成。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


async def check_shell(session, instance: str, endpoint: str) -> None:
    requests = []

    async def peer(reader, writer):
        try:
            writer.write(b"device ready\r\n")
            while command := await reader.readuntil(b"\r"):
                requests.append(command)
                writer.write(command + b"\n")
                await writer.drain()
                await asyncio.sleep(.015)
                writer.write("回环输出\r\n".encode())
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async def invoke(method: str, **params) -> dict:
        reply = await session.call_tool(method, dict(instance=instance, **params))
        assert not reply.isError, reply.content
        return reply.structuredContent

    async with await asyncio.start_server(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        connected = await invoke("shell_connect", endpoint=endpoint, tcp_port=port)
        token = connected["session_id"]
        try:
            args = dict(session_id=token, command="ota status", request_id=1)
            result = await invoke("shell_execute", **args)
            assert result["write_status"] == "written" and result["device_result"] == "unconfirmed"
            assert "回环输出" in result["output"] and "device ready" not in result["output"]
            assert await invoke("shell_execute", **args) == result
            history = await invoke("shell_read", session_id=token)
            assert "device ready" in history["output"] and "回环输出" in history["output"]
            assert requests == [b"ota status\r"]
        finally:
            closed = await invoke("shell_disconnect", session_id=token)
            assert closed["state"] == "closed"
        print("Shell connect / execute / replay / read / disconnect PASS")


async def check_recording_shell(session, instance: str, rows: list[dict]) -> None:
    """仅用于本脚本的四台回环模拟器。全量录制并行，单个 Shell 依次连接。"""
    async def invoke(method: str, **params) -> dict:
        reply = await session.call_tool(method, dict(instance=instance, **params))
        assert not reply.isError, reply.content
        return reply.structuredContent

    async def wait_for(endpoint: str, state: str) -> dict:
        deadline = time.monotonic() + 5
        while True:
            status = await invoke("recording_status", endpoint=endpoint)
            if status["state"] == state and (state == "idle" or status["capture_stage"] == "full"):
                return status
            assert time.monotonic() < deadline, status
            await asyncio.sleep(.02)

    targets = [dict(endpoint=row["endpoint"], serial_number=row["identity"]["serial_number"]["value"])
               for row in rows]
    assert len(targets) == 4 and all(t["endpoint"].startswith("127.0.0.1:") for t in targets)
    started = []
    with tempfile.TemporaryDirectory() as folder:
        try:
            for target in targets:
                path = Path(folder) / (target["serial_number"] + ".sdb")
                result = await invoke("recording_start", **target, path=str(path))
                started.append((target, Path(result["path"])))
            for target, path in started:
                status = await wait_for(target["endpoint"], "active")
                assert not status["operation_busy"] and status["capture_result"] == "ack"
                assert path == Path(status["path"])
            for target, _ in started:
                await check_shell(session, instance, target["endpoint"])
        finally:
            for target, _ in started:
                await invoke("recording_stop", **target)
            for target, path in started:
                status = await wait_for(target["endpoint"], "idle")
                assert status["stop_result"] == "closed" and status["dropped_chunks"] == 0, status
                assert status["capture_result"] == "ack" and path.stat().st_size > 0, status
    print("Four simultaneous SDB recordings / TCP Shell / restore PASS")


async def check_tools(instance: str) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(command=sys.executable, args=["-m", "tools.ops_mcp"], cwd=str(ROOT))
    started = time.perf_counter()
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        listing = await session.list_tools()
        catalog = json.loads(subprocess.check_output([
            str(ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")),
            __file__, "--catalog",
        ], cwd=ROOT))
        assert len(listing.tools) == len(catalog)
        assert {t.name: t.annotations.readOnlyHint for t in listing.tools} == catalog
        assert all(t.inputSchema.get("additionalProperties") is False for t in listing.tools)
        invalid = await session.call_tool("get_overview", {"instance": instance, "unexpected": "field"})
        assert invalid.isError and "invalid_params" in str(invalid.content)
        if "--schema" in sys.argv:
            import re
            import jsonschema

            schemas = {t.name: t.inputSchema for t in listing.tools}
            for schema in schemas.values():
                jsonschema.Draft202012Validator.check_schema(schema)
            docs = [ROOT / "doc" / name for name in (
                "ops_mcp_guide.md", "M92_device.md", "M92_fixtures.md", "M92_batch.md",
            )]
            guide = "\n".join(path.read_text(encoding="utf-8") for path in docs)
            examples = re.findall(r"`(\w+)` (?:·|\|) `(\{.*?\})`", guide)
            for name, payload in examples:
                jsonschema.validate(json.loads(payload), schemas[name])
            missing = {name for name in catalog if name not in guide}
            assert not missing, missing
            print(f"PASS {len(catalog)} tools, {len(examples)} examples, unknown fields rejected")
            return

        async def device(method: str, port: int) -> dict:
            reply = await session.call_tool(method, dict(instance=instance, ip="127.0.0.1", port=port))
            assert not reply.isError, reply.content
            return reply.structuredContent

        ports = json.loads(sys.argv[3])
        if "--read-only" in sys.argv:
            denied = await session.call_tool("device_connect", dict(instance=instance, ip="127.0.0.1", port=ports[0]))
            assert denied.isError and "device_management_disabled" in str(denied.content)
        else:
            first = await device("device_configure", ports[0])
            assert first["mode"] == "full" and first["connection_phase"] == "DISCONNECTED"
            assert first["configuration_changed"] and first["active_local_port"] is None
            for index, port in enumerate(ports):
                result = await device("device_connect", port)
                assert result["configuration_changed"] == (index > 0)
                assert result["connection_phase"] == "WAITING" and result["active_local_port"]
                assert not (await device("device_connect", port))["connection_changed"]
            deadline = time.monotonic() + 5
            while True:
                reply = await session.call_tool("get_overview", {"instance": instance})
                assert not reply.isError, reply.content
                if all("snr_db" in d and d["snr_db"]["value"] is not None for d in reply.structuredContent["devices"]):
                    break
                assert time.monotonic() < deadline, reply.content
                await asyncio.sleep(.02)
        times = []
        for index in range(101):
            begin = time.perf_counter()
            reply = await session.call_tool("get_overview", {"instance": instance})
            elapsed = (time.perf_counter() - begin) * 1000
            if index:
                times.append(elapsed)
            else:
                cold_ms = (time.perf_counter() - started) * 1000
            assert not reply.isError, reply.content
            rows = reply.structuredContent["devices"]
            assert [row["snr_db"]["value"] for row in rows] == [9, 10, 11, 12], rows
            assert [row["identity"]["serial_number"]["value"] for row in rows] == [
                f"AFD01C-M88-{n}" for n in range(4)
            ]
        summary = await session.call_tool("get_snr_summary", {"instance": instance})
        assert not summary.isError, summary.content
        assert summary.structuredContent["devices"][0]["snr"]["window_s"] == 60
        assert [row["snr"]["mean_db"] for row in summary.structuredContent["devices"]] == [9, 10, 11, 12]
        invalid = await session.call_tool("get_snr_summary", {"instance": instance, "window_s": 301})
        assert invalid.isError
        times.sort()
        print(json.dumps(dict(cold_ms=round(cold_ms, 2), calls=len(times), failures=0,
                              p50_ms=round(times[49], 2), p95_ms=round(times[94], 2))))
        assert times[94] <= 200
        if "--read-only" not in sys.argv:
            if "--shell" in sys.argv:
                await check_recording_shell(session, instance, rows)
            else:
                await check_shell(session, instance, rows[0]["endpoint"])
            result = await device("device_disconnect", ports[-1])
            assert result["connection_phase"] == "DISCONNECTED" and result["connection_changed"]
            assert not (await device("device_disconnect", ports[-1]))["connection_changed"]
            print("Configure / connect / telemetry / disconnect PASS")
        else:
            disabled = await session.call_tool("shell_connect", dict(instance=instance, endpoint=rows[0]["endpoint"]))
            assert disabled.isError and "shell_disabled" in str(disabled.content)


def check_host(home: str) -> None:
    os.environ.update(HOME=home, USERPROFILE=home, QT_QPA_PLATFORM="offscreen", SATELLITE_UPDATE_CHECK="0")
    sys.path.insert(0, str(ROOT))
    from PySide6.QtWidgets import QApplication
    from scripts.m25_multi_device_soak import _DeviceSpec, _LoopbackDeviceSimulator
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.main import _create_window

    app = QApplication([])
    peers = [_LoopbackDeviceSimulator(_DeviceSpec(i, "afd01c", "AFD01C", 8, f"AFD01C-M88-{i}"), 10)
             for i in range(4)]
    settings = Settings(config_directory=home)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        settings.set("device_udp.local_port", probe.getsockname()[1])
    flags = sys.argv[1:]
    readonly = "--read-only" in flags
    if readonly:
        settings.set("customer.devices", [dict(ip=p.endpoint[0], port=p.endpoint[1]) for p in peers])
        sys.argv.append("--mcp")
    elif "--shell" in flags:
        sys.argv.append("--mcp-shell")
    window = _create_window(settings=settings)
    try:
        devices = window._customer_devices
        if readonly:
            for peer in peers:
                devices.attach(peer.endpoint)
        else:
            assert not devices.devices()
        pending = list(peers)
        ports = json.dumps([p.endpoint[1] for p in peers])
        selected = devices.active_endpoint() if readonly else peers[0].endpoint
        python = ROOT / ".venv-mcp" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        proc = subprocess.Popen([str(python), __file__, "--client", window._mcp_server.instance, ports, *flags], cwd=ROOT)
        deadline = time.monotonic() + 60
        while proc.poll() is None:
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                raise TimeoutError("MCP client")
            app.processEvents()
            for peer in pending.copy():
                if devices.attachment(peer.endpoint):
                    peer.start(window._endpoint_directory.active_local_port)
                    peer.begin_measurement(time.monotonic())
                    pending.remove(peer)
            time.sleep(.001)
        assert proc.returncode == 0
        assert all(not peer.capture_full for peer in peers)
        assert devices.active_endpoint() == selected
        assert window._production is None and window._playback is None
        expected = ["ONLINE"] * 4
        if not readonly:
            expected[-1] = "DISCONNECTED"
            assert len(Settings(config_directory=home).get("customer.devices")) == 4
        assert [d.connection_phase for d in devices.devices()] == expected
    finally:
        for peer in peers:
            peer.stop()
        if not window.close():
            raise RuntimeError("operations window shutdown failed")
        app.processEvents()


if __name__ == "__main__":
    if "--catalog" in sys.argv:
        sys.path.insert(0, str(ROOT))
        from satellite_debug_tool.ops_mcp.controls import Controls
        from satellite_debug_tool.ops_mcp import devices, shell

        read = {"get_overview", "get_snr_summary", "firmware_inspect_package", "firmware_status", "shell_read"}
        write = (devices.METHODS | shell.METHODS | {"firmware_upgrade", "firmware_install_package"}) - read
        for module in Controls.modules():
            assert not (read | write) & (module.READ | module.WRITE)
            read.update(module.READ)
            write.update(module.WRITE)
        assert not read & write
        print(json.dumps({name: name in read for name in read | write}))
    elif "--schema" in sys.argv:
        asyncio.run(check_tools(""))
    elif "--client" in sys.argv:
        asyncio.run(check_tools(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory() as home:
            check_host(home)
