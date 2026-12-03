"""Portable production batch indexes and names for stage-specific artifacts."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
import platform
import re
from tempfile import NamedTemporaryFile
from typing import Any, Iterable, Mapping
from uuid import uuid4

ARCHIVE_INDEX_NAME = "batch_archive_index.json"
ARCHIVE_SCHEMA = "satellite-debug-tool/production-batch-archive"
_STAGE_LABELS = {"fixed": "定点", "vehicle": "动中通"}
_CANONICAL_STAGE_ID = re.compile(r"[A-Z0-9][A-Z0-9_.-]{0,127}")
_WINDOWS_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
})
_INVALID_PATH_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_path_component(value: object, *, fallback: str = "unknown") -> str:
    text = _INVALID_PATH_CHARACTERS.sub("_", str(value or "").strip())
    text = re.sub(r"\s+", "_", text).strip(" ._")
    return text[:128] if text else fallback


def stage_identity_component(identity: str) -> str:
    """Keep standard SNs readable and disambiguate transformed names on every filesystem."""
    if (
        _CANONICAL_STAGE_ID.fullmatch(identity)
        and not identity.endswith(".")
        and identity.split(".", 1)[0] not in _WINDOWS_DEVICE_NAMES
    ):
        return identity
    encoded = identity.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    readable = sanitize_path_component(identity, fallback="identity-pending")
    prefix = readable.encode("utf-8")[:110].decode("utf-8", errors="ignore")
    if prefix.split(".", 1)[0].upper() in _WINDOWS_DEVICE_NAMES:
        prefix = f"SN-{prefix}"
    # "~" keeps this suffix namespace distinct from standard SNs even on case-insensitive filesystems.
    return f"{prefix}~{digest}"


def stage_artifact_basename(identity: str, stage: str, timestamp: datetime) -> str:
    """Use the local timestamp captured by the source computer."""
    return (
        f"{stage_identity_component(identity)}_{_STAGE_LABELS[stage]}_"
        f"{timestamp:%Y%m%d-%H%M%S}"
    )


def _write_json(path: Path, values: Mapping[str, Any]) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(values, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_recording_metadata(path: Path, **metadata: object) -> None:
    _write_json(path.with_suffix(".sdb.json"), metadata)


def _relative_file(root: Path, value: object) -> str:
    if not value:
        return ""
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    try:
        relative = path.resolve().relative_to(root)
    except ValueError:
        return ""
    return relative.as_posix() if path.is_file() else ""


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def read_recording_metadata(path: Path) -> dict[str, Any]:
    return _read_json(path.with_suffix(".sdb.json"))


def write_batch_archive_index(
    batch_output_dir: str | Path,
    *,
    batch: Mapping[str, Any],
    devices: Iterable[Mapping[str, Any]],
    artifacts: Iterable[Any],
    stage: str = "",
    project_id: str = "",
    source_id: str = "",
    station: str = "",
) -> Path:
    """Index closed local artifacts with paths anchored at the archive directory."""
    root = Path(batch_output_dir).resolve()
    target = root / ARCHIVE_INDEX_NAME
    existing = _read_json(target)
    batch_id = str(batch["batch_id"])
    if existing and (existing.get("schema") != ARCHIVE_SCHEMA or existing.get("batch_id") != batch_id):
        raise ValueError("archive index belongs to a different batch")
    existing_source = existing.get("source_id", "")
    if source_id and existing_source and source_id != existing_source:
        raise ValueError("archive index source identity has changed")
    if stage and existing.get("stage") not in ("", None, stage):
        raise ValueError("archive index stage has changed")
    reports = {item.serial_number: item for item in artifacts}
    prior_reports = {item["serial_number"]: item for item in existing.get("devices", ())}
    recordings = []
    for path in sorted(root.rglob("*.sdb")):
        relative = _relative_file(root, path)
        if relative:
            metadata_file = path.with_suffix(".sdb.json")
            metadata = read_recording_metadata(path)
            recordings.append({
                **metadata,
                "path": relative,
                "metadata_path": _relative_file(root, metadata_file),
            })

    participants = []
    for device in devices:
        serial = str(device.get("serial_number") or "")
        uid = str(device.get("device_uid") or "")
        device_directory = f"devices/{serial}/evidence/"
        report = reports.get(serial)
        prior = prior_reports.get(serial, {})
        paths = {
            key: _relative_file(root, getattr(report, key, prior.get(key)))
            for key in ("document_path", "evidence_path", "manifest_path")
        }
        participants.append({
            "serial_number": serial,
            "device_uid": uid,
            "status": device.get("status", ""),
            "automatic_verdict": getattr(report, "automatic_verdict", prior.get("automatic_verdict", "")),
            "final_verdict": getattr(report, "final_verdict", prior.get("final_verdict", "")),
            **paths,
            "sdb_paths": [
                item["path"] for item in recordings
                if (item.get("serial_number") == serial and serial)
                or (item.get("device_uid") == uid and uid)
                or (not item.get("identity_status") and item["path"].startswith(device_directory))
            ],
        })
    paths = {
        label: _relative_file(root, filename)
        for label, filename in {
            "database_path": "batch.sqlite3",
            "configuration_path": "production_configuration.json",
            "recipe_path": "recipe.json",
        }.items()
    }
    fixture = root / "fixtures"
    fixture_paths = [_relative_file(root, path) for path in sorted(fixture.rglob("*"))]
    log_paths = [
        _relative_file(root, path) for path in sorted(root.iterdir())
        if path.suffix in {".jsonl", ".log"}
    ]
    _write_json(target, {
        "schema": ARCHIVE_SCHEMA,
        "schema_version": 1,
        "source_id": existing_source or source_id or str(uuid4()),
        "source_host": existing.get("source_host") or platform.node(),
        "station": station or existing.get("station", ""),
        "batch_id": batch_id,
        "stage": stage or existing.get("stage", ""),
        "project_id": project_id or existing.get("project_id", ""),
        "status": batch.get("status", ""),
        "created_utc": batch.get("created_utc", ""),
        "finished_utc": batch.get("finished_utc", ""),
        **paths,
        "devices": participants,
        "recordings": recordings,
        "fixture_paths": [path for path in fixture_paths if path],
        "log_paths": [path for path in log_paths if path],
    })
    return target
