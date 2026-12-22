"""自动化批次复用 ProductionWorkspace；离线回放独占一个可取消的临时查询缓存。"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from inspect import signature
import math
from pathlib import Path
import re
import sqlite3
from threading import Event
from typing import Any
from uuid import uuid4

from satellite_debug_tool.core.playback.loader import (
    PlaybackLoadResult, build_customer_playback, build_engineering_playback,
)
from satellite_debug_tool.core.product.playback_projection import CUSTOMER_CHANNEL_SPECS
from satellite_debug_tool.core.production.configuration import ProductionConfigurationStore
from satellite_debug_tool.core.production.recipe import production_test_stage
from satellite_debug_tool.core.production.result_store import scan_suspended_batches
from satellite_debug_tool.core.production.storage import resolve_production_storage
from satellite_debug_tool.core.profile import ProfileStore
from satellite_debug_tool.io.sdb_schema import SDB_MAGIC


READ = frozenset({
    "batch_catalog", "batch_status", "batch_suspended",
    "playback_status", "playback_window",
})
WRITE = frozenset({
    "batch_create", "batch_start", "batch_abort", "batch_resume", "batch_start_vehicle",
    "batch_vehicle_event", "batch_retry_archive", "batch_next", "playback_open", "playback_close",
})


def _text(value: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value or not value.isprintable():
        raise ValueError("invalid_params")
    return value


def _brief(row: dict) -> dict:
    return {k: v for k, v in row.items() if not k.endswith("_json")}


def _playback_info(result: PlaybackLoadResult) -> dict:
    summary = result.provider.summary
    names = {}
    if result.source == "debug_v2":
        if result.profile:
            store = ProfileStore(cache=None)
            hw = store.import_dict(result.profile)
            names = {c.channel_id: (c.name, c.unit) for c in store.get_channels(hw)}
    else:
        names = {int(c.channel): (c.source_name, c.unit) for c in CUSTOMER_CHANNEL_SPECS}
    metadata = result.sdb.metadata
    identity = result.latest_identity
    recorded = metadata.get("identity")
    device = {k: str(v)[:128] for k, v in recorded.items()
              if k in {"model", "serial_number", "main_firmware"} and isinstance(v, str)
              } if isinstance(recorded, dict) else {}
    if identity:
        device.update(model=identity.model, serial_number=identity.serial_number,
                      main_firmware=identity.main_firmware)
    device["hardware_type"] = result.source_hw_type or str(metadata.get("hardware_type") or "")[:128]
    endpoint = metadata.get("endpoint")
    if isinstance(endpoint, dict):
        device["endpoint"] = f"{endpoint.get('ip', '')}:{endpoint.get('port', '')}"[:128]
    return {
        "state": "ready", "file": str(result.path), "sdb_version": result.sdb.version,
        "source": result.source, "device": device, "report_count": summary.report_count,
        "first_ms": summary.first_timestamp_ms, "last_ms": summary.last_timestamp_ms,
        "channels": [
            {"channel_id": key, "samples": count, "name": names.get(key, ("", ""))[0][:128],
             "unit": names.get(key, ("", ""))[1][:32]}
            for key, count in sorted(summary.channel_counts.items())
        ],
    }


class Handler:
    def __init__(self, window: Any) -> None:
        self.window = window
        self._load: Future[PlaybackLoadResult] | None = None
        self._cancel = Event()
        self._playback_id = ""

    def dispatch(self, method: str, params: dict) -> dict:
        if method not in READ | WRITE:
            raise ValueError("unknown_method")
        operation = getattr(self, method)
        try:
            signature(operation).bind(**params)
        except TypeError as exc:
            raise ValueError("invalid_params") from exc
        try:
            return operation(**params)
        except (RuntimeError, OSError, sqlite3.Error) as exc:
            raise ValueError(str(exc)) from exc

    def batch_catalog(self, template_id: str | None = None) -> dict:
        workspace = self.window._production
        fixture = self.window._fixture_runtime
        store = workspace._configuration_store if workspace else ProductionConfigurationStore(
            fixture_profile_store=fixture.profile_store, calibration_store=fixture.calibration_store,
        )
        products = store.load_effective_product_templates()
        if template_id is not None:
            for item in products:
                if item.template_id == template_id:
                    return {"template": item.to_payload(), "sha256": item.sha256}
            raise ValueError("unknown_template")
        _, powers, references, stations = store.load_full_catalog()
        return {
            "templates": [
                dict(template_id=p.template_id, revision=p.revision, product=p.product,
                     display_name=p.display_name, stage=production_test_stage(p.tests),
                     voltage_v=p.supply_voltage_v, current_a=p.per_device_current_a)
                for p in products
            ],
            "stations": [item.to_payload() for item in stations],
            "references": [item.to_payload() for item in references],
            "power_supplies": [item.to_payload() for item in powers],
        }

    def batch_suspended(self) -> dict:
        storage = resolve_production_storage(self.window._settings)
        root = storage.root.parent if storage.mode == "follow_recording" else storage.root
        return {"batches": scan_suspended_batches(root)}

    def batch_status(self, include_recipe: bool = False) -> dict:
        if type(include_recipe) is not bool:
            raise ValueError("invalid_params")
        workspace = self.window._production
        if workspace is None or workspace.batch is None:
            return {"batch": None}
        batch = workspace.batch
        batch_id = batch["batch_id"]
        store = workspace.result_store
        config = workspace._resolved_configuration
        recipe = workspace.recipe
        expected = getattr(workspace._execution_hardware, "expected_operator_action", None)
        result = {
            "batch": _brief(batch), "output_dir": str(workspace.batch_output_dir),
            "configuration_sha256": config.sha256 if config else None,
            "recipe_sha256": recipe.sha256, "stage": recipe.stage, "product": recipe.product,
            "device_count": recipe.target_device_count,
            "preparation": workspace._preparation.state.value,
            "abort_state": workspace._abort_coordinator.state.value,
            "abort_error": workspace._abort_coordinator.error,
            "fixture_owners": workspace._fixture_runtime.ownership_snapshot(),
            "fixtures": [asdict(workspace._fixture_runtime.fact(name))
                         for name in ("motion", "reference", "power", "vehicle")],
            "archive_active": workspace._archive_worker is not None or workspace._abort_archive is not None,
            "archive_retry_required": workspace._archive_retry_required,
            "identity_checks": dict(workspace._identity_checks),
            "expected_operator_action": expected.value if expected else None,
            "devices": [_brief(row) for row in store.list_devices(batch_id)],
            "attempts": [_brief(row) for row in store.list_attempts(batch_id)],
            "artifacts": [_brief(row) for row in store.list_report_artifacts(batch_id)],
            "sessions": [
                dict(endpoint=f"{s.endpoint[0]}:{s.endpoint[1]}", serial_number=s.serial_number,
                     uid=s.device_uid, online=s.is_online(), identity=s.state.value,
                     capture=s.capture_state.value, recording=s.recording_armed)
                for s in (workspace._fleet.sessions() if workspace._fleet else ())
            ],
        }
        if workspace._execution:
            result["progress"] = asdict(workspace._execution.run.progress)
        if batch["status"] in {"ready", "suspended"}:
            result["admission_detail"] = workspace._evaluate_start_gate()[1]
        if include_recipe:
            result["recipe"] = recipe.payload
            result["configuration"] = config.to_snapshot() if config else None
        return result

    def _check_entry(self) -> None:
        window = self.window
        if window._settings.device_configuration_blocked or window._settings.read_only_recovery:
            raise ValueError("configuration_recovery")
        if window.production_entry_blocked:
            raise ValueError("customer_power_or_network_busy")
        production = window._production
        if (window._fixture_runtime.motion_owner or window._fixture_runtime.reference_owner
                or (production and production._power_debug and production._power_debug.session_active)):
            raise ValueError("fixture_busy")
        if window._customer.shell_dialog_open() or (window._mcp_server and window._mcp_server.manual_shell_blocked()):
            raise ValueError("shell_or_upgrade_busy")

    def _current(self, batch_id: str):
        workspace = self.window._production
        if workspace is None or not workspace.batch or workspace.batch["batch_id"] != batch_id:
            raise ValueError("batch_mismatch")
        return workspace

    def batch_create(
        self, batch_id: str, operator: str, template_id: str, device_count: int,
        station_id: str = "", reference_id: str = "",
    ) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", _text(batch_id)):
            raise ValueError("invalid_batch_id")
        if type(device_count) is not int or not 1 <= device_count <= 4:
            raise ValueError("invalid_device_count")
        _text(operator)
        _text(template_id)
        if not isinstance(station_id, str) or not isinstance(reference_id, str) or bool(station_id) == bool(reference_id):
            raise ValueError("batch_profile_invalid")
        self._check_entry()
        workspace = self.window._ensure_production_workspace()
        workspace.create_configured_batch(
            batch_id=batch_id, operator=operator, template_id=template_id,
            device_count=device_count, station_id=station_id, reference_id=reference_id,
        )
        return self.batch_status()

    def batch_resume(self, batch_id: str, output_dir: str) -> dict:
        self._check_entry()
        path = Path(_text(output_dir))
        if not any(item["batch_id"] == batch_id and item["output_dir"] == output_dir
                   for item in self.batch_suspended()["batches"]):
            raise ValueError("suspended_batch_mismatch")
        if path.is_symlink() or not (path / "batch.sqlite3").is_file() or (path / "batch.sqlite3").is_symlink():
            raise ValueError("batch_directory_invalid")
        workspace = self.window._ensure_production_workspace()
        if workspace.batch:
            raise ValueError("batch_active")
        if not workspace.activate():
            raise ValueError("batch_discovery_failed")
        workspace.resume_batch(path, batch_id)
        return self.batch_status()

    def _launch(self, batch_id: str, configuration_sha256: str, *, vehicle: bool) -> dict:
        workspace = self._current(batch_id)
        self._check_entry()
        expected = "suspended" if vehicle else "ready"
        if (workspace.batch["status"] != expected or workspace._batch_cleanup_active()
                or workspace._production_power_worker is not None or workspace._abort_coordinator.state.value != "idle"):
            raise ValueError("batch_busy")
        config = workspace._resolved_configuration
        if config is None or config.sha256 != configuration_sha256:
            raise ValueError("configuration_mismatch")
        if vehicle:
            if not workspace.vehicle_gate_ready():
                raise ValueError("vehicle_identity_pending")
            workspace.prepare_vehicle_stage(interactive=False)
        else:
            workspace.start_batch(interactive=False)
        return self.batch_status()

    def batch_start(self, batch_id: str, configuration_sha256: str) -> dict:
        return self._launch(batch_id, configuration_sha256, vehicle=False)

    def batch_start_vehicle(self, batch_id: str, configuration_sha256: str) -> dict:
        return self._launch(batch_id, configuration_sha256, vehicle=True)

    def batch_vehicle_event(self, batch_id: str, event: str) -> dict:
        workspace = self._current(batch_id)
        hardware = workspace._execution_hardware
        expected = getattr(hardware, "expected_operator_action", None)
        if (workspace.batch["status"] != "running" or workspace._batch_cleanup_active()
                or expected is None or expected.value != event):
            raise ValueError("vehicle_event_mismatch")
        hardware.record_operator_action(expected)
        return self.batch_status()

    def batch_abort(self, batch_id: str) -> dict:
        self._current(batch_id).abort_batch()
        return self.batch_status()

    def batch_retry_archive(self, batch_id: str) -> dict:
        workspace = self._current(batch_id)
        if not workspace._archive_retry_required or workspace._batch_cleanup_active():
            raise ValueError("archive_retry_unavailable")
        workspace._on_complete_batch()
        return self.batch_status()

    def batch_next(self, batch_id: str) -> dict:
        workspace = self._current(batch_id)
        if (workspace.batch["status"] not in {"completed", "incomplete", "aborted", "suspended"}
                or workspace._batch_cleanup_active() or workspace._archive_retry_required):
            raise ValueError("batch_busy")
        workspace._prepare_next_batch()
        if workspace.batch:
            raise ValueError("batch_release_pending")
        return self.batch_status()

    def playback_open(self, path: str, view: str = "customer") -> dict:
        if self._load is not None:
            raise ValueError("playback_busy")
        if view not in ("customer", "engineering"):
            raise ValueError("invalid_view")
        source = Path(_text(path))
        if (not source.is_absolute() or source.is_symlink() or source.suffix.lower() != ".sdb"
                or not source.is_file()):
            raise ValueError("invalid_sdb")
        with source.open("rb") as stream:
            if stream.read(len(SDB_MAGIC)) != SDB_MAGIC:
                raise ValueError("invalid_sdb")
        self._cancel = Event()
        build = build_customer_playback if view == "customer" else build_engineering_playback
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-playback")
        try:
            self._load = executor.submit(build, source, cancelled=self._cancel.is_set)
        finally:
            executor.shutdown(wait=False)
        self._playback_id = uuid4().hex
        return {"state": "loading", "playback_id": self._playback_id}

    def _check_playback(self, playback_id: str) -> Future[PlaybackLoadResult]:
        if not self._load or self._playback_id != playback_id:
            raise ValueError("playback_mismatch")
        return self._load

    def playback_status(self, playback_id: str) -> dict:
        task = self._check_playback(playback_id)
        if self._cancel.is_set():
            return {"playback_id": playback_id, "state": "closing"}
        if not task.done():
            return {"playback_id": playback_id, "state": "loading"}
        if task.exception():
            return {"playback_id": playback_id, "state": "failed", "reason": str(task.exception())[:256]}
        return {"playback_id": playback_id, **_playback_info(task.result())}

    def playback_window(
        self, playback_id: str, channel_id: int, start_ms: float, end_ms: float,
        limit: int = 512, cursor: str = "",
    ) -> dict:
        task = self._check_playback(playback_id)
        if self._cancel.is_set() or not task.done() or task.exception():
            raise ValueError("playback_unavailable")
        if (type(channel_id) is not int or type(limit) is not int or not isinstance(cursor, str)
                or any(type(x) not in (int, float) or not -2**53 < x < 2**53 or not math.isfinite(x)
                       for x in (start_ms, end_ms)) or start_ms > end_ms):
            raise ValueError("invalid_playback_query")
        page = task.result().provider.sample_page(channel_id, start_ms, end_ms, limit=limit, cursor=cursor)
        return {"playback_id": playback_id, "channel_id": channel_id, **page}

    def playback_close(self, playback_id: str) -> dict:
        task = self._check_playback(playback_id)
        self._cancel.set()
        if not task.done():
            return {"playback_id": playback_id, "state": "closing"}
        if not task.exception():
            task.result().close()
        self._load = None
        return {"playback_id": playback_id, "state": "closed"}

    def shutdown(self) -> bool:
        return self._load is None or self.playback_close(self._playback_id)["state"] == "closed"
