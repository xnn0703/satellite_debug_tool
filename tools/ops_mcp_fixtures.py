"""运维 MCP 夹具工具声明。stdio 进程只转发类型化参数。"""
from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, StrictBool, StrictFloat, StrictInt

from satellite_debug_tool.ops_mcp.client import call


class Axis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amplitude_deg: StrictFloat
    frequency_hz: StrictFloat
    phase_deg: StrictFloat = 0.0


_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
_MOVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=_READ)
    def ms6222_ports(instance: str | None = None) -> dict[str, Any]:
        """Enumerate local serial ports without opening them. Confirm which one is the MS-6222."""
        return call("ms6222_ports", {}, instance=instance)

    @mcp.tool(annotations=_READ)
    def ms6222_status(instance: str | None = None) -> dict[str, Any]:
        """Read MS-6222 lease, serial status, attitude (roll, pitch, yaw degrees), rates and evidence state."""
        return call("ms6222_status", {}, instance=instance)

    @mcp.tool(annotations=_WRITE)
    def ms6222_connect(port: str, instance: str | None = None) -> dict[str, Any]:
        """Open the requested enumerated MS-6222 port. Wait for connected in ms6222_status."""
        return call("ms6222_connect", dict(port=port), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def ms6222_disconnect(connection_id: str, instance: str | None = None) -> dict[str, Any]:
        """Release an MCP serial connection after capture finalization. Check ms6222_status."""
        return call("ms6222_disconnect", dict(connection_id=connection_id), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def ms6222_capture_start(connection_id: str, instance: str | None = None) -> dict[str, Any]:
        """Start independent full-rate MS-6222 evidence capture on this MCP connection."""
        return call("ms6222_capture_start", dict(connection_id=connection_id), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def ms6222_capture_stop(connection_id: str, capture_id: str, instance: str | None = None) -> dict[str, Any]:
        """Finalize this MS-6222 recording without judging accuracy. Check ms6222_status for the result."""
        return call("ms6222_capture_stop", dict(connection_id=connection_id, capture_id=capture_id), instance=instance)

    @mcp.tool(annotations=_READ)
    def motion_profiles(instance: str | None = None) -> dict[str, Any]:
        """List saved workstation profiles with model, endpoints, digest, center and travel limits."""
        return call("motion_profiles", {}, instance=instance)

    @mcp.tool(annotations=_READ)
    def motion_status(instance: str | None = None) -> dict[str, Any]:
        """Read platform ownership, controller feedback, preflight, last MCP request and evidence state."""
        return call("motion_status", {}, instance=instance)

    @mcp.tool(annotations=_WRITE)
    def motion_connect(profile_id: str, sha256: str, area_clear: StrictBool, emergency_stop_available: StrictBool,
                       fixture_secured: StrictBool, instance: str | None = None) -> dict[str, Any]:
        """Open the selected platform session. Require explicit onsite confirmation for all three safety
        conditions. Never infer them. Check controller feedback with motion_status before commanding motion.
        """
        return call("motion_connect", dict(profile_id=profile_id, sha256=sha256, area_clear=area_clear,
                                          emergency_stop_available=emergency_stop_available,
                                          fixture_secured=fixture_secured), instance=instance)

    @mcp.tool(annotations=_MOVE)
    def motion_pose(session_id: str, roll_deg: StrictFloat, pitch_deg: StrictFloat, yaw_deg: StrictFloat,
                    duration_ms: StrictInt, instance: str | None = None) -> dict[str, Any]:
        """Move hardware to this absolute FRD pose only on explicit request. Verify feedback via motion_status."""
        return call("motion_pose", dict(session_id=session_id, roll_deg=roll_deg, pitch_deg=pitch_deg,
                                        yaw_deg=yaw_deg, duration_ms=duration_ms), instance=instance)

    @mcp.tool(annotations=_MOVE)
    def motion_center(session_id: str, duration_ms: StrictInt, instance: str | None = None) -> dict[str, Any]:
        """Move hardware to the model center only on explicit request. Verify feedback via motion_status."""
        return call("motion_center", dict(session_id=session_id, duration_ms=duration_ms), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def motion_preflight(session_id: str, ramp_in_s: StrictFloat, steady_duration_s: StrictFloat,
                         ramp_out_s: StrictFloat, roll: Axis | None = None, pitch: Axis | None = None,
                         yaw: Axis | None = None, instance: str | None = None) -> dict[str, Any]:
        """Compile a finite sine trajectory up to 600 seconds total without moving hardware.
        Supply one or more axes. Check motion_status.preflight for the single-use fingerprint.
        """
        return call("motion_preflight", dict(
            session_id=session_id, ramp_in_s=ramp_in_s, steady_duration_s=steady_duration_s, ramp_out_s=ramp_out_s,
            roll=roll.model_dump() if roll else None, pitch=pitch.model_dump() if pitch else None,
            yaw=yaw.model_dump() if yaw else None,
        ), instance=instance)

    @mcp.tool(annotations=_MOVE)
    def motion_run(session_id: str, fingerprint: str, instance: str | None = None) -> dict[str, Any]:
        """Run the exact preflighted physical trajectory only on explicit request. Monitor motion_status."""
        return call("motion_run", dict(session_id=session_id, fingerprint=fingerprint), instance=instance)

    @mcp.tool(annotations=_MOVE)
    def motion_soft_stop(session_id: str, request_id: str, instance: str | None = None) -> dict[str, Any]:
        """Request gradual fade and centering for this running MCP trajectory. Unsafe motion requires
        the physical emergency stop. Monitor feedback via motion_status.
        """
        return call("motion_soft_stop", dict(session_id=session_id, request_id=request_id), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def motion_disconnect(session_id: str, instance: str | None = None) -> dict[str, Any]:
        """Close an idle MCP platform session and finalize its evidence. Check motion_status."""
        return call("motion_disconnect", dict(session_id=session_id), instance=instance)
