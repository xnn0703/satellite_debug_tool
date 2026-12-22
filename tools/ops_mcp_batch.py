"""运维版自动化批次和 SDB 回放工具。"""
from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import StrictInt

from satellite_debug_tool.ops_mcp.client import call

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)
_CACHE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=_READ)
    def batch_catalog(template_id: str | None = None, instance: str | None = None) -> dict[str, Any]:
        """List production templates, stations, power and reference profiles or inspect one template."""
        return call("batch_catalog", dict(template_id=template_id), instance=instance)

    @mcp.tool(annotations=_READ)
    def batch_status(include_recipe: bool = False, instance: str | None = None) -> dict[str, Any]:
        """Read current batch participants, progress, attempts and report paths. Inspect frozen recipe before start."""
        return call("batch_status", dict(include_recipe=include_recipe), instance=instance)

    @mcp.tool(annotations=_READ)
    def batch_suspended(instance: str | None = None) -> dict[str, Any]:
        """List suspended batches in the production storage directory."""
        return call("batch_suspended", {}, instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_create(
        batch_id: str, operator: str, template_id: str, device_count: StrictInt,
        station_id: str = "", reference_id: str = "", instance: str | None = None,
    ) -> dict[str, Any]:
        """Create a formal batch for 1-4 devices, start discovery and arm evidence capture.
        Supply station_id for bench or reference_id for vehicle-only. Requires explicit approval.
        """
        return call("batch_create", dict(batch_id=batch_id, operator=operator, template_id=template_id,
                                         device_count=device_count, station_id=station_id,
                                         reference_id=reference_id), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_start(batch_id: str, configuration_sha256: str, instance: str | None = None) -> dict[str, Any]:
        """Start the explicitly approved frozen batch. May apply power, motion, firmware and parameters.
        Check batch_status(include_recipe=True) first. Poll status for admission and automatic archive.
        """
        return call("batch_start", dict(batch_id=batch_id, configuration_sha256=configuration_sha256),
                    instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_resume(batch_id: str, output_dir: str, instance: str | None = None) -> dict[str, Any]:
        """Adopt a suspended batch selected from batch_suspended for identity verification."""
        return call("batch_resume", dict(batch_id=batch_id, output_dir=output_dir), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_start_vehicle(batch_id: str, configuration_sha256: str, instance: str | None = None) -> dict[str, Any]:
        """Begin the explicitly approved vehicle stage of a suspended batch after identity verification."""
        return call("batch_start_vehicle", dict(batch_id=batch_id, configuration_sha256=configuration_sha256),
                    instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_vehicle_event(
        batch_id: str, event: Literal["driving_started", "power_off", "power_on"], instance: str | None = None,
    ) -> dict[str, Any]:
        """Record only an event explicitly reported by the operator. Never infer it from expected_operator_action."""
        return call("batch_vehicle_event", dict(batch_id=batch_id, event=event), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_abort(batch_id: str, instance: str | None = None) -> dict[str, Any]:
        """Request controlled abort and cleanup. Poll batch_status. Physical emergency stop remains independent."""
        return call("batch_abort", dict(batch_id=batch_id), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_retry_archive(batch_id: str, instance: str | None = None) -> dict[str, Any]:
        """Retry report creation after batch_status indicates archive_retry_required."""
        return call("batch_retry_archive", dict(batch_id=batch_id), instance=instance)

    @mcp.tool(annotations=_WRITE)
    def batch_next(batch_id: str, instance: str | None = None) -> dict[str, Any]:
        """Release a finished or suspended batch from the workspace, retaining its files."""
        return call("batch_next", dict(batch_id=batch_id), instance=instance)

    @mcp.tool(annotations=_CACHE)
    def playback_open(
        path: str, view: Literal["customer", "engineering"] = "customer", instance: str | None = None,
    ) -> dict[str, Any]:
        """Build a local replay cache for an absolute .sdb path. Poll playback_status and release with playback_close."""
        return call("playback_open", dict(path=path, view=view), instance=instance)

    @mcp.tool(annotations=_READ)
    def playback_status(playback_id: str, instance: str | None = None) -> dict[str, Any]:
        """Read load state, recorded device, projected time range in ms, channel IDs, units and sample counts."""
        return call("playback_status", dict(playback_id=playback_id), instance=instance)

    @mcp.tool(annotations=_READ)
    def playback_window(
        playback_id: str, channel_id: StrictInt, start_ms: float, end_ms: float,
        limit: StrictInt = 512, cursor: str = "", instance: str | None = None,
    ) -> dict[str, Any]:
        """Read up to 1024 [time_ms, value] pairs in an inclusive replay window. Null denotes a gap.
        Pass next_cursor to continue the same query.
        """
        return call("playback_window", dict(playback_id=playback_id, channel_id=channel_id,
                                            start_ms=start_ms, end_ms=end_ms, limit=limit, cursor=cursor),
                    instance=instance)

    @mcp.tool(annotations=_CACHE)
    def playback_close(playback_id: str, instance: str | None = None) -> dict[str, Any]:
        """Cancel loading and release the local replay cache. Repeat while closing."""
        return call("playback_close", dict(playback_id=playback_id), instance=instance)
