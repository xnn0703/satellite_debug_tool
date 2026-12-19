"""Fixture engineering session persistence and recovery tests."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import threading
import time

import pytest

from satellite_debug_tool.core.production.fixture_profile import (
    FixtureAxisLimits,
    WorkstationFixtureProfile,
)
from satellite_debug_tool.core.production.fixture_session import (
    FixtureSessionConclusion,
    FixtureSessionError,
    FixtureSessionRecorder,
)
from satellite_debug_tool.core.production.fixture_binary import iter_ms, iter_feedback, iter_commands
from satellite_debug_tool.core.production.fixture_session import export_comparison_csv
from satellite_debug_tool.tests.test_motion_platform_component import _feedback_frame
from satellite_debug_tool.core.production.fixture_analysis import (
    FixtureCalibration,
    TimedAttitude,
)
from satellite_debug_tool.core.motion_platform import (
    MotionCommandEvent,
    PlatformPose,
)
from satellite_debug_tool.core.production.ms6222_protocol import Ms6222StreamParser
from satellite_debug_tool.tests.test_ms6222_protocol import _ins_frame


def _profile() -> WorkstationFixtureProfile:
    limits = FixtureAxisLimits(15.0, 0.5, 30.0, 100.0)
    return WorkstationFixtureProfile(
        profile_id="fixture-a",
        revision=1,
        model_id="lingjing-a6-200mm",
        local_ipv4="192.168.15.101",
        feedback_port=8410,
        controller_ipv4="192.168.15.201",
        command_port=7408,
        center_pose=PlatformPose(0, 0, 0, 0, 0, 100),
        roll_limits=limits,
        pitch_limits=limits,
        yaw_limits=limits,
        calibration_id="engineering-axis-map-1",
    )


def _command() -> MotionCommandEvent:
    pose = PlatformPose(1, 2, 3)
    return MotionCommandEvent(
        action="absolute",
        raw_command=bytes.fromhex("aa55001bc000640000000000000000000000000000000000000000000000fbfb"),
        target_pose=pose,
        target_pulses=(0, 0, 0, 0, 0, 0),
        duration_ms=100,
        monotonic_ns=123,
        generation=1,
    )


def test_complete_session_contains_snapshot_evidence_and_hashes(tmp_path: Path) -> None:
    recorder = FixtureSessionRecorder(
        _profile(), root=tmp_path, session_id="session-complete", operator="operator-a"
    )
    recorder.start()
    recorder.record("commands", "sent", _command())
    recorder.record("feedback", "received", dict(raw=_feedback_frame(), generation=1,
                                                 received_ns=123, interval_ns=None))
    recorder.record("events", "state", {"state": "ready"})
    recorder.record("actions", "completed", {"maximum_error_pulses": 0})
    envelope = next(event for event in Ms6222StreamParser().feed(_ins_frame()) if event.valid)
    recorder.record_ms_frame(envelope)
    recorder.record_event("note", "fixture moved")
    result = recorder.complete(
        conclusion=FixtureSessionConclusion.PASS,
        notes="engineering check",
        summary={"metric": 1.0},
    )
    manifest = json.loads((result.session_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["conclusion"] == "PASS"
    assert manifest["result_class"] == "ENGINEERING_ONLY"
    assert "summary.json" in manifest["file_sha256"]
    assert len(list(iter_ms(result.session_dir))) == 1
    assert (result.session_dir / "platform_commands.bin").is_file()
    assert (result.session_dir / "platform_feedback.bin").is_file()
    assert (result.session_dir / "platform_state_events.jsonl").is_file()
    assert (result.session_dir / "platform_actions.jsonl").is_file()
    assert (result.session_dir / "motion_config.json").is_file()
    feedback, = iter_feedback(result.session_dir)
    assert feedback["raw"] == _feedback_frame()
    assert feedback["received_ns"] == 123
    assert feedback["host_wall_time_ns"] > 0
    summary = json.loads(
        (result.session_dir / "summary.json").read_text(encoding="utf-8")
    )
    assert summary["counts"]["commands"] == 1
    assert not (result.session_dir / "attitude_comparison.csv").exists()
    command, = iter_commands(result.session_dir)
    assert command.raw_command == _command().raw_command
    assert command.target_pose == _command().target_pose


def test_abort_keeps_incomplete_manifest_and_compact_frames(tmp_path: Path) -> None:
    recorder = FixtureSessionRecorder(
        _profile(), root=tmp_path, session_id="session-aborted"
    )
    recorder.start()
    envelope = next(event for event in Ms6222StreamParser().feed(_ins_frame()) if event.valid)
    recorder.record_ms_frame(envelope)
    result = recorder.abort(reason="serial disconnected")
    manifest = json.loads((result.session_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((result.session_dir / "summary.json").read_text(encoding="utf-8"))
    assert result.status == "incomplete"
    assert manifest["status"] == "incomplete"
    assert manifest["conclusion"] == "INCONCLUSIVE"
    assert summary["metrics"]["abort_reason"] == "serial disconnected"
    assert (result.session_dir / "ms6222.bin").stat().st_size > 0


def _calibration(profile: WorkstationFixtureProfile) -> FixtureCalibration:
    return FixtureCalibration(
        calibration_id="MS6222-CAL-STREAMING",
        profile_id=profile.profile_id,
        profile_sha256=profile.sha256,
        created_utc="2026-08-24T00:00:00+00:00",
        sensor_axis_for_logical=("roll", "pitch", "yaw"),
        logical_signs=(1, 1, 1),
        zero_offsets_deg=(0.0, 0.0, 0.0),
        response_matrix=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        cross_coupling_ratio=(0.0, 0.0, 0.0),
        static_noise_std_deg=(0.0, 0.0, 0.0),
        sample_coverage_ratio=1.0,
        confirmed=True,
    )


def _submit_target(recorder, target):
    recorder.record("commands", "sent", replace(_command(), monotonic_ns=target.monotonic_ns,
                                               target_pose=PlatformPose(*target.values())))


def _submit_measurement(recorder, sample):
    frame = Ms6222StreamParser().feed(_ins_frame())[0]
    recorder.record_ms_frame(replace(frame, host_monotonic_ns=sample.monotonic_ns, record=replace(
        frame.record, roll_deg=sample.roll_deg, pitch_deg=sample.pitch_deg, yaw_deg=sample.yaw_deg)))


def test_fixture_comparison_generation_persists_all_and_bounds_metric_sample(
    tmp_path: Path,
) -> None:
    profile = _profile()
    recorder = FixtureSessionRecorder(
        profile,
        root=tmp_path,
        session_id="session-streaming-comparison",
    )
    recorder.start()
    _submit_target(recorder, TimedAttitude(0, 0.0, 0.0, 0.0))
    _submit_target(recorder, TimedAttitude(2_000_000_000, 10.0, 0.0, 0.0))
    for index in range(1000):
        timestamp = (index + 1) * 1_000_000
        _submit_measurement(recorder,
            TimedAttitude(timestamp, timestamp / 2_000_000_000 * 10.0, 0.0, 0.0)
        )

    sample = recorder.generate_comparison_sample(
        calibration=_calibration(profile),
        max_target_gap_s=3.0,
        max_samples=100,
    )
    result = recorder.complete(
        conclusion=FixtureSessionConclusion.PASS,
        notes="bounded sample",
    )

    assert 1 <= len(sample) <= 100
    assert sample[-1].monotonic_ns == 1_000_000_000
    assert not (result.session_dir / "attitude_comparison.csv").exists()
    csv_path = tmp_path / "errors.csv"
    assert export_comparison_csv(result.session_dir, csv_path) == 1000
    comparison_lines = csv_path.read_text().count("\n")
    assert all(abs(row.error_roll_deg) < 1e-8 for row in sample)
    assert comparison_lines == 1001


def test_fixture_queue_overflow_is_explicit_evidence_failure(tmp_path: Path) -> None:
    recorder = FixtureSessionRecorder(
        _profile(),
        root=tmp_path,
        session_id="session-queue-full",
        queue_size=1,
    )
    release_writer = threading.Event()

    def blocked_writer() -> None:
        recorder._ready.set()
        release_writer.wait(timeout=2.0)

    recorder._writer_main = blocked_writer
    recorder.start()
    recorder.record_event("first", "fills queue")
    with pytest.raises(FixtureSessionError, match="queue is full"):
        recorder.record_event("second", "must fail")
    assert recorder.writer_error == "fixture evidence queue is full"
    assert recorder.queue_capacity == 1

    release_writer.set()
    assert recorder._thread is not None
    recorder._thread.join(timeout=2.0)
    result = recorder.abort(reason="queue overflow")
    assert result.status == "incomplete"


def test_fixture_hashing_reads_files_in_chunks(tmp_path: Path, monkeypatch) -> None:
    recorder = FixtureSessionRecorder(
        _profile(),
        root=tmp_path,
        session_id="session-chunked-hash",
    )
    recorder.start()
    recorder.record_event("note", "chunked hashing")
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("fixture hashing must not call Path.read_bytes")
        ),
    )
    result = recorder.complete(
        conclusion=FixtureSessionConclusion.PASS,
        notes="chunked hashing",
    )
    assert result.file_hashes["events.jsonl"]


def test_high_rate_evidence_batches_writes_and_flushes_tail(tmp_path, monkeypatch) -> None:
    import io

    writes = []
    original = Path.open

    class CountWrites(io.FileIO):
        def write(self, data):
            writes.append(len(data))
            return super().write(data)

    def open_file(path, mode="r", *args, **kwargs):
        if path.name != "ms6222.bin" or mode != "wb":
            return original(path, mode, *args, **kwargs)
        size = kwargs.pop("buffering", -1)
        raw = CountWrites(path, mode)
        return io.BufferedWriter(raw, size if size > 1 else io.DEFAULT_BUFFER_SIZE)

    monkeypatch.setattr(Path, "open", open_file)
    recorder = FixtureSessionRecorder(_profile(), root=tmp_path)
    folder = recorder.start()
    frame = next(event for event in Ms6222StreamParser().feed(_ins_frame()) if event.valid)
    raw = folder / "ms6222.bin"
    try:
        for index in range(256):
            recorder.record_ms_frame(replace(frame, host_monotonic_ns=index))
        recorder.flush()
        assert [row["host_monotonic_ns"] for row in iter_ms(folder)] == list(range(256))
        assert not (folder / "ms6222_parsed.csv").exists()
        assert 0 < len(writes) < 64
        size = raw.stat().st_size
        recorder.record_ms_frame(frame)
        deadline = time.monotonic() + 2
        while raw.stat().st_size == size and time.monotonic() < deadline:
            time.sleep(0.01)
        assert raw.stat().st_size > size
        recorder.record_ms_frame(frame)
    finally:
        result = recorder.abort(reason="test shutdown")
    assert len(list(iter_ms(folder))) == 258
    assert result.status == "incomplete"


def test_buffered_write_failure_keeps_original_error_and_incomplete_result(tmp_path, monkeypatch) -> None:
    original = Path.open
    failed = threading.Event()

    def open_file(path, mode="r", *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        if path.name == "platform_feedback.bin" and mode == "wb":
            flush = stream.flush

            def flush_feedback() -> None:
                if failed.is_set():
                    failed.clear()
                    raise OSError("feedback stream write failed")
                flush()

            stream.flush = flush_feedback
        return stream

    monkeypatch.setattr(Path, "open", open_file)
    recorder = FixtureSessionRecorder(_profile(), root=tmp_path)
    session_dir = recorder.start()
    recorder.record("feedback", "received", dict(raw=_feedback_frame(), received_ns=1, generation=1, interval_ns=None))
    failed.set()
    barrier = threading.Event()
    recorder._queue.put(("flush", barrier, time.monotonic_ns()))
    assert barrier.wait(2.0)
    with pytest.raises(FixtureSessionError, match="feedback stream write failed"):
        recorder.flush()
    result = recorder.complete(conclusion=FixtureSessionConclusion.PASS, notes="test")
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert result.status == "incomplete"
    assert result.conclusion is FixtureSessionConclusion.INCONCLUSIVE
    assert summary["writer_error"] == "feedback stream write failed"
