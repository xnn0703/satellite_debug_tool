"""PSW 和 iperf 的 stdio 工具。"""
from __future__ import annotations

from typing import Any, Literal
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import StrictInt, StrictFloat

from satellite_debug_tool.ops_mcp.client import call


def register(mcp: FastMCP) -> None:
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)

    @mcp.tool(annotations=read)
    def power_status(endpoint: str, instance: str | None = None) -> dict[str, Any]:
        """Read the PSW monitor, configured setpoints, actual output, device_id and last action outcome."""
        return call("power_status", dict(endpoint=endpoint), instance=instance)

    @mcp.tool(annotations=write)
    def power_connect(endpoint: str, device_id: str, host: str, voltage_set_v: StrictFloat,
                      current_set_a: StrictFloat, instance: str | None = None) -> dict[str, Any]:
        """Save the PSW80-27 IPv4 and desired setpoints and start monitoring on TCP 2268.
        Use power_status to verify identity before preparing or enabling output.
        """
        return call("power_connect", dict(endpoint=endpoint, device_id=device_id, host=host,
                    voltage_set_v=voltage_set_v, current_set_a=current_set_a), instance=instance)

    @mcp.tool(annotations=write)
    def power_action(endpoint: str, device_id: str, host: str, generation: StrictInt, supply_serial: str,
                     action: Literal["read", "prepare", "enable", "disable", "release_local"],
                     instance: str | None = None) -> dict[str, Any]:
        """Submit ONE authorized action to the exact supply from power_status. Prepare applies limits
        with output OFF. Verify action_id and last_outcome before enabling. Release returns panel control.
        """
        return call("power_action", dict(endpoint=endpoint, device_id=device_id, host=host, generation=generation,
                    supply_serial=supply_serial, action=action), instance=instance)

    @mcp.tool(annotations=read)
    def iperf_status(endpoint: str, instance: str | None = None) -> dict[str, Any]:
        """Read saved network settings, local addresses, device_id, UL/DL metrics and result directory."""
        return call("iperf_status", dict(endpoint=endpoint), instance=instance)

    @mcp.tool(annotations=write)
    def iperf_configure(endpoint: str, device_id: str, server: str, local_host: str, duration_seconds: StrictInt,
                        protocol: Literal["udp", "tcp"] = "udp", direction: Literal["ul", "dl", "both"] = "both",
                        ul_port: StrictInt = 5201, dl_port: StrictInt = 5202, ul_rate: str = "491K",
                        dl_rate: str = "200K", instance: str | None = None) -> dict[str, Any]:
        """Save a client profile. Use IPv4 addresses, a local interface from iperf_status, and zero
        seconds only for an explicitly authorized continuous test. Uses the host's selected iperf3.
        """
        return call("iperf_configure", dict(endpoint=endpoint, device_id=device_id, server=server,
                    local_host=local_host, duration_seconds=duration_seconds, protocol=protocol,
                    direction=direction, ul_port=ul_port, dl_port=dl_port, ul_rate=ul_rate, dl_rate=dl_rate),
                    instance=instance)

    @mcp.tool(annotations=write)
    def iperf_start(endpoint: str, device_id: str, configuration_id: str,
                    instance: str | None = None) -> dict[str, Any]:
        """Start authorized network traffic with the exact reviewed configuration_id."""
        return call("iperf_start", dict(endpoint=endpoint, device_id=device_id,
                    configuration_id=configuration_id), instance=instance)

    @mcp.tool(annotations=write)
    def iperf_stop(endpoint: str, device_id: str, session_id: str, instance: str | None = None) -> dict[str, Any]:
        """Stop the matching test. Check iperf_status for final metrics and result directory."""
        return call("iperf_stop", dict(endpoint=endpoint, device_id=device_id, session_id=session_id), instance=instance)
