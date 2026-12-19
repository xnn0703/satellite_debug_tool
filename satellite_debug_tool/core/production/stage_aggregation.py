"""Read finished production archives and correlate independent test stages."""

from __future__ import annotations


from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any, Iterator, Mapping, Sequence

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt

from satellite_debug_tool.core.product.identity import verified_device_uid, verified_identity_text
from satellite_debug_tool.core.protocol.frame_v2 import ServiceHardwareIdentity, ServiceIdentity
from satellite_debug_tool.io.data_importer import DataImporter

from .archive import ARCHIVE_INDEX_NAME, ARCHIVE_SCHEMA, sanitize_path_component
from .fixture_binary import verify_session
from .models import AttemptStatus, BatchStatus
from .presentation import TEST_ORDER


_STAGE_TESTS = {
    "static_acquisition": "fixed",
    "locked_rocking": "fixed",
    "power_on_rocking": "fixed",
    "locked_drive": "vehicle",
    "power_on_drive": "vehicle",
}
STAGES = ("fixed", "vehicle")
_FINISHED_BATCHES = {status.value for status in (BatchStatus.COMPLETED, BatchStatus.ABORTED, BatchStatus.INCOMPLETE)}
_TEST_LABELS = {
    "static_acquisition": "静置搜星",
    "locked_rocking": "锁定后摇摆",
    "power_on_rocking": "摇摆中上电",
    "locked_drive": "锁定后行驶",
    "power_on_drive": "行驶中上电",
}
_STATUS_LABELS = {
    "pass": "合格",
    "fail": "失败",
    "incomplete": "证据不足",
    "aborted": "中止",
    "skipped": "已跳过",
    "missing": "缺项",
    "selection_required": "待选用",
    "identity_conflict": "身份冲突",
    "identity_pending": "身份待确认",
}


class StageAggregationError(ValueError):
    """The archive or selection cannot support a traceable summary."""


@dataclass(frozen=True)
class ArchiveDevice:
    serial_number: str
    device_uid: str
    sdb_paths: tuple[str, ...]
    document_path: str = ""
    evidence_path: str = ""
    manifest_path: str = ""
    report_data_quality: str = ""
    missing_sdb_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ArchiveAttempt:
    attempt_id: int
    serial_number: str
    stage: str
    test_id: str
    ordinal: int
    status: str
    started_monotonic_ns: int | None
    ended_monotonic_ns: int | None
    result: dict[str, Any]


@dataclass(frozen=True)
class UnassignedRecording:
    path: str
    serial_numbers: tuple[str, ...]
    device_uids: tuple[str, ...]
    issue: str


@dataclass(frozen=True)
class StageBatch:
    directory: Path
    database_path: str
    source_id: str
    batch_id: str
    stage: str
    project_id: str
    source_host: str
    status: str
    created_utc: str
    finished_utc: str
    recipe_sha256: str
    trace_paths: tuple[str, ...]
    reference_paths: tuple[str, ...]
    complete_reference_sessions: tuple[str, ...]
    required_tests: tuple[tuple[str, str], ...]
    devices: tuple[ArchiveDevice, ...]
    attempts: tuple[ArchiveAttempt, ...]
    unassigned_recordings: tuple[UnassignedRecording, ...]


@dataclass(frozen=True)
class AttemptSelection:
    source_id: str
    attempt_id: int
    reason: str
    selected_utc: str


@dataclass(frozen=True)
class StageCandidate:
    source_id: str
    batch_id: str
    finished_utc: str
    attempt: ArchiveAttempt
    device: ArchiveDevice
    verdict: str
    evidence_issues: tuple[str, ...]


@dataclass(frozen=True)
class StageCell:
    stage: str
    test_id: str
    candidates: tuple[StageCandidate, ...]
    selection: AttemptSelection | None
    decision: StageCandidate | None
    verdict: str


@dataclass(frozen=True)
class DeviceStageSummary:
    serial_number: str
    device_uids: tuple[str, ...]
    identity_status: str
    cells: tuple[StageCell, ...]
    fixed_verdict: str
    vehicle_verdict: str
    overall_verdict: str


@dataclass(frozen=True)
class StageSummary:
    sources: tuple[StageBatch, ...]
    devices: tuple[DeviceStageSummary, ...]
    recordings: tuple[dict[str, Any], ...]


def _data_object(raw: object) -> dict[str, Any]:
    value = json.loads(raw) if isinstance(raw, str) and raw else raw
    return value if isinstance(value, dict) else {}


def _relative_file(root: Path, raw: object, *, legacy_report: bool = False) -> str:
    if not raw:
        return ""
    value = PurePosixPath(str(raw).replace("\\", "/"))
    if legacy_report and "reports" in value.parts:
        report_start = len(value.parts) - 1 - value.parts[::-1].index("reports")
        value = PurePosixPath(*value.parts[report_start:])
    path = (root / value.as_posix()).resolve()
    return path.relative_to(root).as_posix() if path.is_relative_to(root) and path.is_file() else ""


def _metadata(root: Path) -> dict[str, Any]:
    if not (root / ARCHIVE_INDEX_NAME).is_file():
        return {}
    path = _relative_file(root, ARCHIVE_INDEX_NAME)
    if not path:
        raise StageAggregationError("The archive index must be inside the archive directory.")
    index = _data_object((root / path).read_text(encoding="utf-8"))
    if index.get("schema") != ARCHIVE_SCHEMA or index.get("schema_version") != 1:
        raise StageAggregationError("Unknown production archive index format.")
    return index


def _version(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_size, stat.st_mtime_ns


@contextmanager
def _open_batch_database(database: Path) -> Iterator[sqlite3.Connection]:
    # Immutable direct reads avoid SQLite creating WAL or SHM sidecars on the
    # archive. An existing WAL is copied so committed data remains visible.
    wal = database.with_name(database.name + "-wal")
    versions = _version(database), _version(wal)
    with TemporaryDirectory(prefix="production-stage-read-") as temporary:
        source = database
        immutable = "&immutable=1"
        if versions[1] and versions[1][0]:
            source = Path(temporary) / database.name
            shutil.copyfile(database, source)
            shutil.copyfile(wal, source.with_name(wal.name))
            immutable = ""
        with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro{immutable}", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            yield connection
        if versions != (_version(database), _version(wal)):
            raise StageAggregationError("The selected batch changed while it was being read. Finish archiving first.")


def _report_rows(connection: sqlite3.Connection, batch_id: str) -> tuple[dict, dict]:
    tables = {
        row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('report_artifacts', 'report_snapshots')"
        )
    }
    artifacts, snapshots = {}, {}
    if "report_artifacts" in tables:
        for item in connection.execute(
            "SELECT * FROM report_artifacts WHERE batch_id=? ORDER BY version", (batch_id,)
        ):
            if item["status"] in {"generated_v1", "reviewed_v2"}:
                artifacts[item["serial_number"]] = dict(item)
    if "report_snapshots" in tables:
        for item in connection.execute(
            "SELECT serial_number, snapshot_json FROM report_snapshots WHERE batch_id=?", (batch_id,)
        ):
            quality = _data_object(item["snapshot_json"]).get("data_quality") or {}
            snapshots[item["serial_number"]] = str(quality.get("state", "")).upper()
    return artifacts, snapshots


def _load_recording(root: Path, relative: str) -> UnassignedRecording:
    serials, uids = set(), set()
    try:
        capture = DataImporter.open_sdb(root / relative, write_index=False)
        for record in capture.iter_records():
            if isinstance(record, ServiceIdentity) and record.valid_mask & 2:
                serials.add(verified_identity_text(record.serial_number))
            elif isinstance(record, ServiceHardwareIdentity) and record.valid_mask & 1:
                uids.add(verified_device_uid(record.device_uid))
    except (OSError, ValueError, EOFError):
        return UnassignedRecording(relative, (), (), "unreadable_recording")
    serials.discard("")
    uids.discard("")
    return UnassignedRecording(relative, tuple(sorted(serials)), tuple(sorted(uids)), "")


def _archive_device(
    root: Path, row: Mapping[str, Any], device_index: Mapping[str, Any],
    artifact: Mapping[str, Any], report_quality: str,
) -> ArchiveDevice:
    serial = verified_identity_text(row["serial_number"])
    uid = verified_device_uid(row.get("device_uid"))
    # The DB freezes the device identity. An unrelated index row cannot attach
    # another device's recording to a passing attempt.
    if verified_device_uid(device_index.get("device_uid")) != uid:
        device_index = {}
    device_dir = (root / "devices" / serial / "evidence").resolve()
    device_paths = tuple(device_dir.glob("*.sdb")) if device_dir.is_relative_to(root) else ()
    known_paths = device_index.get("sdb_paths", [])
    missing_paths = tuple(str(item) for item in known_paths if not _relative_file(root, item))
    paths = {
        _relative_file(root, item)
        for item in (*known_paths, *device_paths)
    }
    report_paths = [
        _relative_file(root, artifact.get(field), legacy_report=True)
        or _relative_file(root, device_index.get(field))
        for field in ("document_path", "evidence_path", "manifest_path")
    ]
    return ArchiveDevice(serial, uid, tuple(sorted(paths - {""})), *report_paths, report_quality, missing_paths)


def _requirements(
    batch: Mapping[str, Any], explicit_stage: str, attempts: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, str], ...]:
    recipe = _data_object(batch.get("recipe_json"))
    enabled = {
        test_id for test_id, item in (recipe.get("tests") or {}).items()
        if isinstance(item, dict) and item.get("enabled")
    }
    actual = {str(item["test_id"]) for item in attempts}
    tests = enabled | actual
    requirements = {
        (stage, test_id)
        for test_id in tests
        if (stage := _STAGE_TESTS.get(test_id))
        and (not explicit_stage or explicit_stage == stage)
    }
    # Include other configured tests when a batch has one known phase.
    if explicit_stage:
        requirements.update(
            (explicit_stage, test_id)
            for test_id in enabled - _STAGE_TESTS.keys()
            if any(item["test_id"] == test_id and item["status"] != AttemptStatus.SKIPPED.value for item in attempts)
        )
    return tuple(sorted(requirements, key=lambda value: (
        STAGES.index(value[0]), TEST_ORDER.index(value[1]) if value[1] in TEST_ORDER else len(TEST_ORDER), value[1],
    )))


def _legacy_source_id(batch: Mapping[str, Any]) -> str:
    creation = [batch.get(field) for field in (
        "batch_id", "created_utc", "recipe_sha256", "operator", "output_dir",
    )]
    digest = hashlib.sha256(json.dumps(creation, ensure_ascii=False).encode("utf-8"))
    return f"legacy:{digest.hexdigest()}"


def _complete_reference_sessions(root: Path, reference_paths: Sequence[str]) -> tuple[str, ...]:
    present = set(reference_paths)
    complete = []
    for path in reference_paths:
        directory = PurePosixPath(path).parent
        if directory.parent.as_posix() != "fixtures/vehicle_reference" or not path.endswith("/summary.json"):
            continue
        raw = f"{directory.as_posix()}/raw_frames.jsonl"
        parsed = f"{directory.as_posix()}/parsed_frames.csv"
        try:
            info = _data_object((root / path).read_text(encoding="utf-8"))
            if info.get("schema_version", 1) != 1:
                manifest = verify_session(root / directory, require_reference=True)
                if manifest["schema"] == "satellite.ms6222-debug-session":
                    complete.append(directory.name)
                continue
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue
        if raw in present and parsed in present:
            try:
                frame_count = int((info.get("counts") or {}).get("valid", 0))
            except (ValueError, AttributeError, TypeError):
                continue
            if info.get("status") == "complete" and frame_count > 0:
                complete.append(directory.name)
    return tuple(sorted(complete))


def _load_stage_batch(root: Path) -> StageBatch:
    index = _metadata(root)
    database_path = _relative_file(root, index.get("database_path") or "batch.sqlite3")
    if not database_path:
        raise StageAggregationError("The batch database was not found inside the selected archive.")
    with _open_batch_database(root / database_path) as connection:
        batches = connection.execute("SELECT * FROM batches ORDER BY batch_id").fetchall()
        if len(batches) != 1:
            raise StageAggregationError("The archive must contain one production batch.")
        batch = dict(batches[0])
        batch_id = batch["batch_id"]
        if batch["status"] not in _FINISHED_BATCHES:
            raise StageAggregationError("Finish the selected batch before adding it to a summary.")
        if index and index.get("batch_id") != batch_id:
            raise StageAggregationError("The archive index and database refer to different batches.")
        created = connection.execute(
            "SELECT payload_json FROM events WHERE batch_id=? AND event_type='batch_created' ORDER BY event_id LIMIT 1",
            (batch_id,),
        ).fetchone()
        metadata = _data_object(created["payload_json"]) if created is not None else {}
        for field in ("stage", "source_id"):
            if metadata.get(field) and index.get(field) and metadata[field] != index[field]:
                raise StageAggregationError("The archive index and database identify different batch sources.")
        stage = str(metadata.get("stage") or index.get("stage") or "")
        if stage and stage not in STAGES:
            raise StageAggregationError("The archive declares an unknown test stage.")
        source_id = str(metadata.get("source_id") or index.get("source_id") or _legacy_source_id(batch))
        devices = [
            dict(row) for row in connection.execute(
                "SELECT * FROM devices WHERE batch_id=? AND status='participant' ORDER BY serial_number", (batch_id,)
            )
        ]
        attempts = [
            dict(row) for row in connection.execute(
                "SELECT * FROM attempts WHERE batch_id=? ORDER BY attempt_id", (batch_id,)
            )
        ]
        artifacts, snapshots = _report_rows(connection, batch_id)

    indexed_devices = {item["serial_number"]: item for item in index.get("devices", [])}
    reports = tuple(
        _archive_device(
            root, row, indexed_devices.get(row["serial_number"], {}),
            artifacts.get(row["serial_number"], {}), snapshots.get(row["serial_number"], ""),
        )
        for row in devices if verified_identity_text(row["serial_number"])
    )
    report_serials = {report.serial_number for report in reports}
    attempts = [item for item in attempts if item["serial_number"] in report_serials]
    required_tests = _requirements(batch, stage, attempts)
    known_stages = {item[0] for item in required_tests}
    inferred_stage = next(iter(known_stages)) if len(known_stages) == 1 else ""
    attempt_records = tuple(
        ArchiveAttempt(
            item["attempt_id"], item["serial_number"],
            _STAGE_TESTS.get(item["test_id"], stage or inferred_stage),
            item["test_id"], item["ordinal"], item["status"],
            item["started_monotonic_ns"], item["ended_monotonic_ns"],
            _data_object(item.get("result_json")),
        )
        for item in attempts
    )
    if stage and any(item.stage != stage for item in attempt_records):
        raise StageAggregationError("The batch contains an attempt from a different test stage.")
    assigned_paths = {path for report in reports for path in report.sdb_paths}
    recording_candidates = {
        relative for path in (*root.glob("devices/*/evidence/*.sdb"), *root.glob("_staging/*.sdb"))
        if (relative := _relative_file(root, path))
    }
    orphans = tuple(_load_recording(root, path) for path in sorted(recording_candidates - assigned_paths))
    indexed_reference = [
        _relative_file(root, path) for path in index.get("fixture_paths", [])
    ]
    reference = indexed_reference + [
        _relative_file(root, path) for path in (root / "fixtures").rglob("*") if path.is_file()
    ]
    reference_paths = tuple(sorted(set(reference) - {""}))
    trace = [
        _relative_file(root, index.get(key)) for key in ("configuration_path", "recipe_path")
    ] + [_relative_file(root, path) for path in index.get("log_paths", [])]
    trace.extend(
        _relative_file(root, path) for path in (
            ARCHIVE_INDEX_NAME, "production_configuration.json", "recipe.json",
        )
    )
    return StageBatch(
        root, database_path, source_id, str(batch_id), stage or inferred_stage,
        str(index.get("project_id") or metadata.get("project_id") or ""),
        str(index.get("source_host") or metadata.get("station") or ""),
        str(batch["status"]), str(batch["created_utc"]), str(batch["finished_utc"] or ""),
        str(batch["recipe_sha256"]), tuple(sorted(set(trace) - {""})),
        reference_paths, _complete_reference_sessions(root, reference_paths), required_tests,
        reports, attempt_records, orphans,
    )


def load_stage_batch(directory: str | Path) -> StageBatch:
    """Read one finished archive. SQLite and SDB artifacts remain read-only."""
    try:
        return _load_stage_batch(Path(directory).expanduser().resolve())
    except StageAggregationError:
        raise
    except (OSError, ValueError, KeyError, AttributeError, TypeError, sqlite3.Error) as exc:
        raise StageAggregationError(f"Cannot read production archive: {exc}") from exc


def _attempt_verdict(
    attempt: ArchiveAttempt, device: ArchiveDevice, batch: StageBatch,
) -> tuple[str, tuple[str, ...]]:
    status = attempt.status
    if status != AttemptStatus.PASS.value:
        return (status if status in _STATUS_LABELS else "incomplete"), ()
    issues = []
    quality = str(attempt.result.get("data_quality", "")).upper()
    quality_states = {quality, device.report_data_quality}
    if "COMPLETE" not in quality_states or "INCOMPLETE" in quality_states:
        issues.append("recording_quality_incomplete")
    if not device.sdb_paths or device.missing_sdb_paths:
        issues.append("recording_files_missing")
    if (attempt.started_monotonic_ns is None or attempt.ended_monotonic_ns is None
            or attempt.ended_monotonic_ns <= attempt.started_monotonic_ns):
        issues.append("observation_window_missing")
    if attempt.stage == "vehicle":
        session = _data_object(attempt.result.get("fixture_finish")).get("reference_session")
        if session not in batch.complete_reference_sessions:
            issues.append("vehicle_reference_missing")
    return ("incomplete" if issues else "pass"), tuple(issues)


def _verdict(values: Sequence[str]) -> str:
    for state in (
        "identity_conflict", "identity_pending", "fail", "selection_required", "incomplete", "aborted", "missing",
    ):
        if state in values:
            return state
    if values and all(value == "pass" for value in values):
        return "pass"
    return "incomplete" if values else "missing"


def _unique_sources(batches: Sequence[StageBatch]) -> tuple[StageBatch, ...]:
    sources: dict[str, StageBatch] = {}
    for batch in batches:
        previous = sources.get(batch.source_id)
        if previous is None:
            sources[batch.source_id] = batch
        elif replace(previous, directory=batch.directory) != batch:
            raise StageAggregationError("Different archive contents use the same production source ID.")
    return tuple(sorted(sources.values(), key=lambda batch: (batch.created_utc, batch.source_id)))


def _recording_reference(
    batch: StageBatch, item: UnassignedRecording,
    serial_to_uids: Mapping[str, set[str]], uid_to_serials: Mapping[str, set[str]],
) -> dict[str, Any]:
    serials = set(item.serial_numbers)
    for uid in item.device_uids:
        serials.update(uid_to_serials.get(uid, ()))
    serial = next(iter(serials)) if len(serials) == 1 else ""
    actual = set(item.device_uids)
    registered = serial_to_uids.get(serial, set())
    conflict = len(serials) > 1 or len(actual) > 1 or len(registered | actual) > 1
    known_identity = bool(serial and actual and registered and actual == registered)
    return {
        **asdict(item),
        "source_id": batch.source_id,
        "archive_status": batch.status,
        "associated_serial_number": serial if known_identity and not conflict else "",
        "identity_status": "identity_conflict" if conflict else "verified" if known_identity else "identity_pending",
    }


def summarize_stage_batches(
    batches: Sequence[StageBatch], *,
    selections: Mapping[tuple[str, str, str], AttemptSelection] | None = None,
) -> StageSummary:
    """Project both stages by SN and UID. Repeated attempts require an explicit choice."""
    sources = _unique_sources(batches)
    requirements = sorted(
        {requirement for batch in sources for requirement in batch.required_tests},
        key=lambda value: (
            STAGES.index(value[0]), TEST_ORDER.index(value[1]) if value[1] in TEST_ORDER else len(TEST_ORDER),
            value[1],
        ),
    )
    options: dict[tuple[str, str, str], list[StageCandidate]] = defaultdict(list)
    serial_to_uids: dict[str, set[str]] = defaultdict(set)
    uid_to_serials: dict[str, set[str]] = defaultdict(set)
    missing_uid = set()
    for batch in sources:
        devices = {item.serial_number: item for item in batch.devices}
        for serial, device in devices.items():
            uids = serial_to_uids[serial]
            if device.device_uid:
                uids.add(device.device_uid)
                uid_to_serials[device.device_uid].add(serial)
            else:
                missing_uid.add(serial)
        for attempt in batch.attempts:
            device = devices[attempt.serial_number]
            verdict, evidence_issues = _attempt_verdict(attempt, device, batch)
            options[(attempt.serial_number, attempt.stage, attempt.test_id)].append(
                StageCandidate(
                    batch.source_id, batch.batch_id, batch.finished_utc, attempt, device,
                    verdict, evidence_issues,
                )
            )

    devices_summary = []
    for serial, uids in sorted(serial_to_uids.items()):
        conflict = len(uids) > 1 or any(len(uid_to_serials[uid]) > 1 for uid in uids)
        identity = "identity_conflict" if conflict else "identity_pending" if serial in missing_uid else "verified"
        cells = []
        for stage, test_id in requirements:
            key = serial, stage, test_id
            candidates = tuple(options.get(key, ()))
            selection = (selections or {}).get(key)
            if selection is not None:
                decision = next((
                    item for item in candidates
                    if item.source_id == selection.source_id and item.attempt.attempt_id == selection.attempt_id
                ), None)
                if decision is None or not selection.reason.strip() or not selection.selected_utc:
                    raise StageAggregationError("The selected attempt or its justification is missing.")
            else:
                decision = candidates[0] if len(candidates) == 1 else None
            verdict = decision.verdict if decision else "selection_required" if candidates else "missing"
            if identity != "verified":
                verdict = identity
            cells.append(StageCell(stage, test_id, candidates, selection, decision, verdict))
        fixed = _verdict([cell.verdict for cell in cells if cell.stage == "fixed"])
        vehicle = _verdict([cell.verdict for cell in cells if cell.stage == "vehicle"])
        overall = identity if identity != "verified" else _verdict([fixed, vehicle])
        devices_summary.append(DeviceStageSummary(serial, tuple(sorted(uids)), identity, tuple(cells), fixed, vehicle, overall))
    recordings = tuple(
        _recording_reference(batch, item, serial_to_uids, uid_to_serials)
        for batch in sources for item in batch.unassigned_recordings
    )
    return StageSummary(sources, tuple(devices_summary), recordings)


def _source_path(source: Path, destination: Path) -> str:
    try:
        return Path(os.path.relpath(source, destination)).as_posix()
    except ValueError:
        return source.as_posix()


def export_stage_summary(
    summary: StageSummary, output_dir: str | Path, *, project_id: str = "",
) -> tuple[Path, Path]:
    """Write a new DOCX and source index in one uniquely named output folder."""
    if not summary.sources:
        raise StageAggregationError("Add at least one finished archive before exporting.")
    root = Path(output_dir).expanduser().resolve()
    if any(root.is_relative_to(source.directory) for source in summary.sources):
        raise StageAggregationError("Choose an output folder outside the imported archives.")
    root.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(timezone.utc)
    project = sanitize_path_component(project_id, fallback="阶段测试")
    destination = Path(mkdtemp(prefix=f"{project}_{generated:%Y%m%d-%H%M%S}_", dir=root))
    document_path = destination / "阶段测试汇总.docx"
    index_path = destination / "stage_summary_index.json"
    try:
        document = Document()
        normal = document.styles["Normal"]
        normal.font.size = Pt(10)
        normal.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "Microsoft YaHei")
        document.add_heading("定点与车载测试汇总", level=0)
        if project_id:
            document.add_paragraph(f"项目编号　{project_id}")
        document.add_paragraph(f"汇总时间　{generated.astimezone().isoformat(timespec='seconds')}")
        document.add_paragraph(f"来源批次 {len(summary.sources)} 个，正式参与设备 {len(summary.devices)} 台")
        table = document.add_table(rows=0, cols=4)
        table.style = "Table Grid"
        rows = [("设备 SN", "定点", "动中通", "综合结果")]
        rows.extend((
            device.serial_number, _STATUS_LABELS[device.fixed_verdict],
            _STATUS_LABELS[device.vehicle_verdict], _STATUS_LABELS[device.overall_verdict],
        ) for device in summary.devices)
        for values in rows:
            for cell, value in zip(table.add_row().cells, values):
                cell.text = value
        document.add_heading("逐台工况与来源", level=1)
        labels = {item.source_id: f"来源 {index}" for index, item in enumerate(summary.sources, 1)}
        for device in summary.devices:
            document.add_heading(device.serial_number, level=2)
            if device.device_uids:
                document.add_paragraph(f"硬件 UID　{', '.join(device.device_uids)}")
            for cell in device.cells:
                label = _TEST_LABELS.get(cell.test_id, cell.test_id)
                provenance = (
                    f"　{labels[cell.decision.source_id]}　记录 {cell.decision.attempt.attempt_id}"
                    if cell.decision else ""
                )
                document.add_paragraph(f"{label}　{_STATUS_LABELS[cell.verdict]}{provenance}")
        document.add_heading("证据索引", level=1)
        document.add_paragraph(index_path.name)
        sources = []
        for batch in summary.sources:
            source = {**asdict(batch), "directory": _source_path(batch.directory, destination)}
            source["label"] = labels[batch.source_id]
            sources.append(source)
            document.add_paragraph(f"{source['label']}　{batch.batch_id}　{source['directory']}")
        if summary.recordings:
            document.add_paragraph(f"另存原始录制 {len(summary.recordings)} 份，身份核验及来源见证据索引。")
        document.save(document_path)
        index = {
            "schema": "satellite-debug-tool/production-stage-summary",
            "schema_version": 1,
            "generated_utc": generated.isoformat(timespec="seconds"),
            "project_id": project_id.strip(),
            "sources": sources,
            "devices": [asdict(device) for device in summary.devices],
            "recordings": summary.recordings,
        }
        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(destination)
        raise
    return document_path, index_path
