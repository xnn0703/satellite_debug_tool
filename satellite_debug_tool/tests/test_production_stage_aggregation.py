"""Regression coverage for independent batch aggregation and read-only evidence."""

from __future__ import annotations

from itertools import count
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

from docx import Document
import pytest
from PySide6.QtWidgets import QFileDialog, QInputDialog

from satellite_debug_tool.core.production import AttemptStatus, BatchStatus, ProductionRecipe, ProductionResultStore
from satellite_debug_tool.core.production import result_store as result_store_module
from satellite_debug_tool.core.production.archive import ARCHIVE_INDEX_NAME, ARCHIVE_SCHEMA
from satellite_debug_tool.core.production.stage_aggregation import (
    AttemptSelection,
    StageAggregationError,
    export_stage_summary,
    load_stage_batch,
    summarize_stage_batches,
)
from satellite_debug_tool.io.data_recorder import DataRecorder
from satellite_debug_tool.io.sdb_schema import SDB_VERSION_V3
from satellite_debug_tool.tests.test_production_fleet import _controller, _datagram, _hardware_identity, _identity
from satellite_debug_tool.tests.test_production_recipe import valid_recipe
from satellite_debug_tool.ui.production_stage_aggregation_dialog import ProductionStageAggregationDialog


_UID = "003500263133510D38363433"
_UID_WORDS = (0x00350026, 0x3133510D, 0x38363433)
_OTHER_UID = "111111112222222233333333"


@pytest.fixture(autouse=True)
def archive_observation_clock(monkeypatch):
    # Persist a positive observation window without relying on clock resolution.
    # Only the result store uses this clock; recorder and fleet retain real time.
    ticks = count(1_000_000_000, 1_000_000_000)
    monkeypatch.setattr(result_store_module, "time", SimpleNamespace(monotonic_ns=ticks.__next__))


def _capture(path: Path, *frames: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    recorder = DataRecorder(path, format_version=SDB_VERSION_V3)
    assert recorder.start()
    for frame in frames:
        assert recorder.write_frame(frame)
    assert recorder.stop()


def _batch(
    directory: Path, test_id: str, *, serial: str = "TERM-01", uid: str = _UID,
    outcome: AttemptStatus = AttemptStatus.PASS, orphan: bool = False,
    stage: str = "", archive_index: bool = False, leave_open: bool = False,
) -> ProductionResultStore:
    directory.mkdir(parents=True)
    payload = valid_recipe()
    payload["tests"] = {test_id: {"enabled": True}}
    recipe = ProductionRecipe.from_mapping(payload)
    batch_id = "BATCH-20261102-081953"
    store = ProductionResultStore(directory / "batch.sqlite3")
    batch = store.create_batch(batch_id, recipe, operator="Tester", output_dir=directory, stage=stage)
    if orphan:
        store.transition_batch(batch_id, BatchStatus.ABORTED)
        _capture(
            directory / "devices" / uid / "evidence" / "capture.sdb",
            _hardware_identity(_UID_WORDS),
            _identity(""),
        )
    else:
        store.register_device(batch_id, serial_number=serial, device_uid=uid, slot=1)
        store.start_batch(batch_id, (serial,), (test_id,))
        attempt_id = store.list_attempts(batch_id)[0]["attempt_id"]
        result = {"data_quality": "COMPLETE"}
        if test_id in {"locked_drive", "power_on_drive"}:
            result["fixture_finish"] = {"reference_session": "ms6222-run"}
            reference = directory / "fixtures" / "vehicle_reference" / "ms6222-run"
            reference.mkdir(parents=True)
            (reference / "summary.json").write_text(json.dumps({
                "status": "complete", "counts": {"valid": 30},
            }), encoding="utf-8")
            (reference / "raw_frames.jsonl").write_text('{"valid":true}\n', encoding="utf-8")
            (reference / "parsed_frames.csv").write_text("frame_type,record_json\n", encoding="utf-8")
        for status in (
            AttemptStatus.WAITING_PREREQUISITE, AttemptStatus.ARMED, AttemptStatus.RUNNING,
            AttemptStatus.ANALYZING, outcome,
        ):
            store.transition_attempt(
                attempt_id, status, result=result if status == outcome else None,
            )
        batch = store.transition_batch(batch_id, BatchStatus.COMPLETED)
        _capture(directory / "devices" / serial / "evidence" / "capture.sdb", _identity(serial))
    if archive_index:
        source_id = store.list_events(batch_id)[0]["payload_json"]["source_id"]
        report_path = directory / "reports" / "renamed.docx"
        report_path.parent.mkdir()
        Document().save(report_path)
        (directory / ARCHIVE_INDEX_NAME).write_text(json.dumps({
            "schema": ARCHIVE_SCHEMA,
            "schema_version": 1,
            "source_id": source_id,
            "batch_id": batch_id,
            "stage": stage,
            "database_path": "batch.sqlite3",
            "status": batch["status"],
            "devices": [{
                "serial_number": serial,
                "device_uid": uid,
                "document_path": "reports/renamed.docx",
                "sdb_paths": [f"devices/{serial}/evidence/capture.sdb"],
            }],
        }), encoding="utf-8")
    if not leave_open:
        store.close()
    return store


def test_separate_computers_and_same_display_id_are_joined_by_device_identity(tmp_path):
    fixed, vehicle = tmp_path / "pc-a", tmp_path / "pc-b"
    _batch(fixed, "static_acquisition", stage="fixed", archive_index=True)
    _batch(vehicle, "locked_drive", stage="vehicle", archive_index=True)
    moved = tmp_path / "moved-vehicle"
    shutil.copytree(vehicle, moved)

    selected = [load_stage_batch(path) for path in (fixed, vehicle, moved)]
    assert len({batch.batch_id for batch in selected}) == 1
    assert selected[1].source_id == selected[2].source_id != selected[0].source_id
    summary = summarize_stage_batches(selected)
    assert len(summary.sources) == 2
    device, = summary.devices
    assert (device.serial_number, device.device_uids) == ("TERM-01", (_UID,))
    assert (device.fixed_verdict, device.vehicle_verdict, device.overall_verdict) == ("pass", "pass", "pass")
    assert selected[2].devices[0].document_path == "reports/renamed.docx"

    docx_path, index_path = export_stage_summary(summary, tmp_path / "export", project_id="P2")
    exported = json.loads(index_path.read_text(encoding="utf-8"))
    assert exported["project_id"] == "P2"
    assert exported["devices"][0]["cells"][0]["decision"]["source_id"] == selected[0].source_id
    assert (index_path.parent / exported["sources"][0]["directory"] / "batch.sqlite3").is_file()
    assert Document(docx_path).tables[0].cell(1, 3).text == "合格"
    with pytest.raises(StageAggregationError, match="outside"):
        export_stage_summary(summary, fixed / "export")


def test_twenty_devices_are_joined_after_independent_groups_are_reassigned(tmp_path):
    parts = {
        device: (f"TERM-{device:02}", (0x12345678, 0x90ABCDEF, device))
        for device in range(1, 21)
    }
    serials = {serial for serial, _words in parts.values()}
    grouped = {
        "fixed": [list(range(start, start + 4)) for start in range(1, 21, 4)],
        "vehicle": [list(range(start, 21, 5))[::-1] for start in range(1, 6)],
    }
    expected = {}
    batches = []
    for stage, groups in grouped.items():
        test_id = "static_acquisition" if stage == "fixed" else "locked_drive"
        payload = valid_recipe()
        payload["tests"] = {test_id: {"enabled": True}}
        recipe = ProductionRecipe.from_mapping(payload)
        drive = stage == "vehicle"
        for index, group in enumerate(groups, 1):
            batch_id = f"BATCH-{index:02}"
            directory = tmp_path / stage / batch_id
            directory.mkdir(parents=True)
            fleet = _controller()
            store = ProductionResultStore(directory / "batch.sqlite3")
            try:
                store.create_batch(batch_id, recipe, operator=f"PC-{stage}", output_dir=directory, stage=stage)
                raw_by_endpoint = {}
                for slot, device in enumerate(group, 1):
                    serial, uid_words = parts[device]
                    uid = "".join(f"{word:08X}" for word in uid_words)
                    evidence = directory / "devices" / serial / "evidence" / f"slot-{slot}.sdb"
                    expected[stage, serial] = batch_id, uid, evidence
                    endpoint = (f"192.168.1.{slot + (40 if drive else 10)}", 4004)
                    raw_by_endpoint[endpoint] = _identity(serial) + _hardware_identity(uid_words)
                    fleet.inject_datagram(_datagram(endpoint, raw_by_endpoint[endpoint], slot))
                sessions = fleet.sessions()
                assert len(sessions) == 4
                for session in sessions:
                    store.register_device(
                        batch_id, serial_number=session.serial_number, device_uid=session.device_uid, slot=session.slot,
                        endpoint_ip=session.endpoint[0], endpoint_port=session.endpoint[1],
                    )
                    evidence = Path("devices", session.serial_number, "evidence", f"slot-{session.slot}.sdb")
                    _capture(directory / evidence, raw_by_endpoint[session.endpoint])
                store.start_batch(batch_id, tuple(session.serial_number for session in sessions), (test_id,))
                result = {"data_quality": "COMPLETE"}
                if drive:
                    result["fixture_finish"] = {"reference_session": "ms6222-run"}
                    reference = directory / "fixtures" / "vehicle_reference" / "ms6222-run"
                    reference.mkdir(parents=True)
                    (reference / "summary.json").write_text('{"status":"complete","counts":{"valid":30}}', encoding="utf-8")
                    (reference / "raw_frames.jsonl").write_text('{"valid":true}\n', encoding="utf-8")
                    (reference / "parsed_frames.csv").write_text("frame_type,record_json\n", encoding="utf-8")
                for attempt in store.list_attempts(batch_id):
                    for status in (
                        AttemptStatus.WAITING_PREREQUISITE, AttemptStatus.ARMED, AttemptStatus.RUNNING,
                        AttemptStatus.ANALYZING, AttemptStatus.PASS,
                    ):
                        store.transition_attempt(
                            attempt["attempt_id"], status, result=result if status == AttemptStatus.PASS else None,
                        )
                store.transition_batch(batch_id, BatchStatus.COMPLETED)
            finally:
                store.close()
                fleet.stop()
            batches.append(load_stage_batch(directory))

    summary = summarize_stage_batches(batches)
    assert len(summary.sources) == len({batch.source_id for batch in summary.sources}) == 10
    assert len({batch.batch_id for batch in summary.sources}) == 5
    assert len(summary.devices) == 20
    assert {device.serial_number for device in summary.devices} == serials
    sources_by_id = {batch.source_id: batch for batch in summary.sources}
    located = set()
    for device in summary.devices:
        assert device.overall_verdict == "pass"
        assert {cell.stage for cell in device.cells} == {"fixed", "vehicle"}
        for cell in device.cells:
            candidate, = cell.candidates
            assert candidate == cell.decision
            batch_id, uid, evidence = expected[cell.stage, device.serial_number]
            assert candidate.batch_id == batch_id
            assert device.device_uids == (uid,)
            assert candidate.attempt.serial_number == candidate.device.serial_number == device.serial_number
            relative, = candidate.device.sdb_paths
            assert sources_by_id[candidate.source_id].directory / relative == evidence
            assert evidence.is_file()
            located.add(evidence)
    assert len(located) == 40


def test_duplicate_attempt_requires_explicit_selection_and_keeps_both(tmp_path):
    for name, verdict in (("first", AttemptStatus.FAIL), ("repeat", AttemptStatus.PASS)):
        _batch(tmp_path / name, "static_acquisition", outcome=verdict)
    _batch(tmp_path / "ride", "locked_drive")
    batches = [load_stage_batch(tmp_path / name) for name in ("first", "repeat", "ride")]
    device = summarize_stage_batches(batches).devices[0]
    assert device.overall_verdict == "selection_required"
    cell = device.cells[0]
    candidates_by_source = {candidate.source_id: candidate for candidate in cell.candidates}
    assert {key: candidate.verdict for key, candidate in candidates_by_source.items()} == {
        batches[0].source_id: "fail", batches[1].source_id: "pass",
    }
    chosen = candidates_by_source[batches[1].source_id]
    key = ("TERM-01", "fixed", "static_acquisition")
    selection = AttemptSelection(chosen.source_id, chosen.attempt.attempt_id, "Replacement run accepted", "2026-11-02T00:20:00Z")
    resolved = summarize_stage_batches(batches, selections={key: selection}).devices[0]
    assert resolved.overall_verdict == "pass"
    assert resolved.cells[0].selection == selection
    assert len(resolved.cells[0].candidates) == 2


@pytest.mark.parametrize(
    "other_serial,other_uid",
    [("TERM-02", _UID), ("TERM-01", _OTHER_UID)],
)
def test_conflicts_are_visible_in_both_identity_directions(tmp_path, other_serial, other_uid):
    _batch(tmp_path / "fixed", "static_acquisition")
    _batch(tmp_path / "vehicle", "locked_drive", serial=other_serial, uid=other_uid)
    summary = summarize_stage_batches([load_stage_batch(tmp_path / name) for name in ("fixed", "vehicle")])
    assert all(item.identity_status == item.overall_verdict == "identity_conflict" for item in summary.devices)


def test_orphan_uid_recording_attaches_to_known_serial_as_evidence_only(tmp_path):
    aborted, completed = tmp_path / "aborted", tmp_path / "completed"
    _batch(aborted, "static_acquisition", orphan=True)
    _batch(completed, "locked_drive")
    before = {path.relative_to(aborted): path.read_bytes() for path in aborted.rglob("*") if path.is_file()}
    summary = summarize_stage_batches([load_stage_batch(aborted), load_stage_batch(completed)])
    after = {path.relative_to(aborted): path.read_bytes() for path in aborted.rglob("*") if path.is_file()}
    assert before == after
    orphan, = summary.recordings
    assert orphan["archive_status"] == "aborted"
    assert orphan["associated_serial_number"] == "TERM-01"
    assert orphan["device_uids"] == (_UID,)
    assert not next(batch for batch in summary.sources if batch.directory == aborted.resolve()).attempts
    assert summary.devices[0].fixed_verdict == "missing"
    assert summary.devices[0].overall_verdict == "missing"


def test_open_wal_archive_and_missing_evidence_preserve_source(tmp_path):
    archive = tmp_path / "source"
    store = _batch(archive, "static_acquisition", leave_open=True)
    try:
        capture = next(archive.rglob("*.sdb"))
        capture.unlink()
        before = {(path.name, path.read_bytes()) for path in archive.glob("batch.sqlite3*")}
        source = load_stage_batch(archive)
        after = {(path.name, path.read_bytes()) for path in archive.glob("batch.sqlite3*")}
        assert before == after
        assert source.attempts[0].status == "pass"
        assert summarize_stage_batches([source]).devices[0].fixed_verdict == "incomplete"
    finally:
        store.close()


def test_reading_unfinished_batch_leaves_database_unchanged(tmp_path):
    archive = tmp_path / "ready"
    archive.mkdir()
    store = ProductionResultStore(archive / "batch.sqlite3")
    store.create_batch("BATCH", ProductionRecipe.from_mapping(valid_recipe()), operator="Tester", output_dir=archive)
    store.close()
    before = {path.name: path.read_bytes() for path in archive.iterdir()}
    with pytest.raises(StageAggregationError, match="Finish the selected batch"):
        load_stage_batch(archive)
    assert before == {path.name: path.read_bytes() for path in archive.iterdir()}


def test_vehicle_reference_missing_after_archive_move_blocks_aggregate_pass(tmp_path):
    source = tmp_path / "source"
    _batch(source, "locked_drive", stage="vehicle", archive_index=True)
    (source / "fixtures" / "vehicle_reference" / "ms6222-run" / "raw_frames.jsonl").unlink()
    device = summarize_stage_batches([load_stage_batch(source)]).devices[0]
    assert device.vehicle_verdict == "incomplete"
    assert device.cells[0].decision.evidence_issues == ("vehicle_reference_missing",)


def test_zero_length_observation_cannot_support_a_passing_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(result_store_module, "time", SimpleNamespace(monotonic_ns=lambda: 1_000_000_000))
    source = tmp_path / "source"
    _batch(source, "static_acquisition", stage="fixed")
    device, = summarize_stage_batches([load_stage_batch(source)]).devices
    assert device.fixed_verdict == "incomplete"
    assert device.cells[0].decision.evidence_issues == ("observation_window_missing",)


def test_summary_dialog_selects_an_attempt_without_editing_device_identity(tmp_path, monkeypatch):
    for name in ("first", "repeat"):
        _batch(tmp_path / name, "static_acquisition")
    sources = [load_stage_batch(tmp_path / name) for name in ("first", "repeat")]
    dialog = ProductionStageAggregationDialog()
    try:
        dialog._batches.update((source.source_id, source) for source in sources)
        dialog._render()
        assert dialog._devices.rowCount() == 1
        assert dialog._devices.item(0, 0).text() == "TERM-01"
        assert dialog._attempts.rowCount() == 1
        selector = dialog._attempts.cellWidget(0, 3)
        monkeypatch.setattr(QInputDialog, "getText", lambda *_args: ("Accepted repeat", True))
        selection_index = selector.findData(f"{sources[1].source_id}/{sources[1].attempts[0].attempt_id}")
        assert selection_index >= 0
        selector.setCurrentIndex(selection_index)
        selector.activated.emit(selection_index)
        adopted = dialog._selections["TERM-01", "fixed", "static_acquisition"]
        assert adopted.source_id == sources[1].source_id
        assert adopted.reason == "Accepted repeat"
    finally:
        dialog.close()


def test_summary_dialog_imports_archive_and_exports_on_demand(tmp_path, monkeypatch, qapplication_session):
    source = tmp_path / "source"
    _batch(source, "static_acquisition", stage="fixed")
    output = tmp_path / "export"
    locations = iter((str(source), str(output)))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: next(locations))
    dialog = ProductionStageAggregationDialog()
    try:
        dialog._choose_archive()
        assert dialog._reader.wait(3000)
        qapplication_session.processEvents()
        assert dialog._reader is None
        assert dialog._devices.rowCount() == 1
        assert dialog._export.isEnabled()
        dialog._write_summary()
        assert len(list(output.glob("*/*.docx"))) == 1
        assert len(list(output.glob("*/stage_summary_index.json"))) == 1
    finally:
        dialog.close()
