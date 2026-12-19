"""M87 双层录制与历史读取回归。"""
from dataclasses import replace
import json

import pytest

from satellite_debug_tool.core.production.fixture_session import FixtureSessionRecorder
from satellite_debug_tool.core.production.fixture_telemetry import FixtureAttitudeSample, FixtureAttitudeSource
from satellite_debug_tool.core.production.ms6222_protocol import Ms6222StreamParser
from satellite_debug_tool.io.data_importer import DataImporter
from satellite_debug_tool.io.data_recorder import DataRecorder
from satellite_debug_tool.tests.test_fixture_session import _profile, _command
from satellite_debug_tool.tests.test_ms6222_protocol import _ins_frame, _gnss_frame


def test_shared_stream(tmp_path):
    recorder = FixtureSessionRecorder(_profile(), root=tmp_path)
    folder = recorder.start()
    recorder.record("commands", "sent", _command())
    frames = Ms6222StreamParser().feed(_ins_frame() + _gnss_frame(v2=True))
    for frame in frames:
        recorder.record_ms_frame(frame)
    assert recorder.complete(conclusion="PASS", notes="").status == "complete"
    assert (folder / "ms6222.bin").is_file()
    assert (folder / "platform_commands.bin").is_file()
    assert not (folder / "ms6222.raw.bin").exists()
    assert not list(folder.glob("*.csv"))
    assert not list(folder.glob("*commands.jsonl"))
    from satellite_debug_tool.core.production.fixture_binary import iter_ms
    ins, gnss = iter_ms(folder)
    for event, frame in zip((ins, gnss), frames):
        for name in ("gps_week", "gps_ms", "time_state"):
            assert event[name] == getattr(frame.record, name)
        assert event["host_wall_time_ns"] == frame.host_wall_time_ns
    assert ins["yaw_deg"] == frames[0].record.yaw_deg
    assert gnss["latitude_deg"] == frames[1].record.latitude_deg


def test_multidevice_ms_binary(tmp_path):
    sample = FixtureAttitudeSample(FixtureAttitudeSource.MS6222_RELATIVE, 123, 456, 1., 2., 3.,
                                   calibration_id="calibration-xyz", quality={"gnss_state": 1, "yaw_std_deg": 0.012})
    events = [sample.metadata_event(), {"event": "offline"},
              replace(sample, source=FixtureAttitudeSource.MS6222_TRUE_HEADING, roll_deg=None,
                      pitch_deg=None).metadata_event(),
              replace(sample, valid=False, invalid_reason="quality", calibration_id="changed").metadata_event()]
    recorders = [DataRecorder(tmp_path / f"{i}.sdb", format_version=3) for i in range(4)]
    for recorder in recorders:
        assert recorder.start()
    for event in events:
        for recorder in recorders:
            assert recorder.write_metadata_event(event)
    for recorder in recorders:
        assert recorder.stop()
    for path in tmp_path.glob("*.sdb"):
        assert path.read_bytes().count(b"calibration-xyz") == 1
        for _ in range(2):
            sdb = DataImporter.open_sdb(path)
            assert list(sdb.metadata_events) == events
            assert sample.sample_id.encode() not in sdb.index_path.read_bytes()


@pytest.mark.parametrize("enabled", [False, True])
def test_serial_chunks_before_parsing_survive_reconnect(tmp_path, qapplication_session, enabled):
    from collections import deque
    from satellite_debug_tool.core.production.fixture_binary import iter_ms, verify_session
    from satellite_debug_tool.core.production.ms6222_worker import Ms6222SerialWorker
    from satellite_debug_tool.tests.test_ms6222_worker import _FakeSerial, _wait_until

    good = _ins_frame()
    bad = good[:-1] + bytes([good[-1] ^ 1])
    inputs = [b"noise" + bad + good * 2 + good[:32], good[:40] + good + good[:7]]
    recorder = FixtureSessionRecorder(_profile(), root=tmp_path, raw_enabled=enabled)
    folder = recorder.start()
    for data in inputs:
        device = _FakeSerial()
        device._chunks = deque([data[:11], data[11:52], data[52:]])
        worker = Ms6222SerialWorker("TEST", serial_factory=lambda **kwargs: device)
        worker.set_raw_sink(recorder.record_raw)
        frames = []
        worker.frames_received.connect(frames.extend)
        worker.start()
        try:
            assert _wait_until(qapplication_session, lambda: not device._chunks and bool(frames))
        finally:
            worker.stop()
            assert worker.wait(2000)
            qapplication_session.processEvents()
        for frame in frames:
            recorder.record_ms_frame(frame)
    result = recorder.complete(conclusion="PASS", notes="")
    assert result.status == "complete"
    binary = verify_session(folder, require_reference=True)["binary"]
    assert binary["counts"]["ins"] == 3
    assert any(row.get("error") == "crc_mismatch" for row in iter_ms(folder))
    raw = folder / "ms6222.raw.bin"
    assert raw.exists() == enabled
    if enabled:
        assert raw.read_bytes() == b"".join(inputs)
        assert [item["offset"] for item in binary["segments"]] == [0, len(inputs[0])]
        assert binary["raw_bytes"] == sum(map(len, inputs))
        raw.write_bytes(raw.read_bytes()[1:])
        with pytest.raises(ValueError, match="SHA-256"):
            verify_session(folder)


def test_export_boundaries_and_cancel(tmp_path):
    from satellite_debug_tool.core.production.fixture_analysis import TimedAttitude
    from satellite_debug_tool.core.production.fixture_session import (
        export_comparison_csv, session_comparisons, create_fixture_session_zip,
    )
    from satellite_debug_tool.tests.test_fixture_session import _calibration, _submit_target, _submit_measurement
    import zipfile

    recorder = FixtureSessionRecorder(_profile(), root=tmp_path)
    folder = recorder.start()
    cal = _calibration(recorder.profile)
    recorder.set_calibration(cal)
    recorder.set_calibration(replace(cal, calibration_id="revision", zero_offsets_deg=(1., 0., 0.)), start_ns=16)
    for stamp in (0, 10, 20, 30):
        _submit_target(recorder, TimedAttitude(stamp, 0., 0., 0.))
    recorder.record_hold(TimedAttitude(40, 0., 0., 0.))
    for stamp in (5, 15, 25, 35):
        _submit_measurement(recorder, TimedAttitude(stamp, 1., 0., 0.))
    sample = recorder.generate_comparison_sample(calibration=cal, max_target_gap_s=.5)
    assert [v.monotonic_ns for v in sample] == [5, 25, 35]
    assert [v.error_angle_deg for v in sample] == pytest.approx([1., 0., 0.])
    recorder.complete(conclusion="PASS", notes="")
    manifest = (folder / "manifest.json").read_bytes()
    assert tuple(session_comparisons(folder)) == sample
    with zipfile.ZipFile(create_fixture_session_zip(folder)) as archive:
        assert not any(name.endswith(".csv") for name in archive.namelist())
    target = tmp_path / "out.csv"
    target.write_bytes(b"previous")
    with pytest.raises(InterruptedError):
        export_comparison_csv(folder, target, lambda: True)
    assert not list(tmp_path.glob("*.tmp"))
    assert target.read_bytes() == b"previous"
    assert export_comparison_csv(folder, target) == len(sample)
    assert manifest == (folder / "manifest.json").read_bytes()
    legacy = tmp_path / "old"
    legacy.mkdir()
    (legacy / "manifest.json").write_text(json.dumps({"schema_version": 1}))
    (legacy / "attitude_comparison.csv").write_bytes(target.read_bytes())
    assert tuple(session_comparisons(legacy)) == sample
    (folder / "ms6222.bin").write_bytes(b"broken")
    with pytest.raises(ValueError, match="SHA-256"):
        export_comparison_csv(folder, target)
    assert target.read_bytes() == (legacy / "attitude_comparison.csv").read_bytes()


def test_feedback_and_delayed_command(tmp_path):
    from satellite_debug_tool.core.motion_platform import (
        DirectMotionPlatformController, MotionPlatformError, build_position_frame, parse_feedback_frame,
    )
    from satellite_debug_tool.core.motion_platform.models import TrajectoryPointTiming
    from satellite_debug_tool.core.production.fixture_binary import iter_feedback, iter_commands
    from satellite_debug_tool.tests.test_motion_platform_component import _feedback_frame
    recorder = FixtureSessionRecorder(_profile(), root=tmp_path)
    folder = recorder.start()
    ctrl = DirectMotionPlatformController(recorder.profile.to_motion_config(), recorder=recorder)
    frames = [_feedback_frame(sequence=50, controller_time=900), _feedback_frame(sequence=1, controller_time=1)]
    ctrl.process_feedback(parse_feedback_frame(frames[0]), raw_frame=frames[0])
    generation = ctrl.mark_trajectory_active(lambda: None)
    ctrl.process_feedback(parse_feedback_frame(frames[1]), raw_frame=frames[1])
    timing = TrajectoryPointTiming("active", 1, 2, 3, 4, 6)
    cmd = build_position_frame(50, (123,)*6)
    with pytest.raises(MotionPlatformError, match="restarted"):
        ctrl.accept_external_trajectory_send(
            ctrl.config.center_pose, target_pulses=(123,)*6, frame=cmd, duration_ms=50,
            sent_monotonic_ns=5, generation=generation, timing=timing)
    assert recorder.complete(conclusion="FAIL", notes="").status == "complete"
    assert [row["raw"] for row in iter_feedback(folder)] == frames
    sent, = iter_commands(folder)
    assert sent.target_eligible is False
    assert sent.timing == timing and sent.raw_command == cmd and sent.target_pulses == (123,)*6
    damaged = folder / "platform_feedback.bin"
    damaged.write_bytes(damaged.read_bytes()[:-1])
    with pytest.raises(ValueError, match="truncated"):
        list(iter_feedback(folder))


def test_vehicle_hash_and_policy(tmp_path):
    from satellite_debug_tool.core.production.ms6222_debug import Ms6222SessionRecorder
    from satellite_debug_tool.core.production.stage_aggregation import _complete_reference_sessions
    recorder = Ms6222SessionRecorder(port="TEST", root=tmp_path / "fixtures/vehicle_reference")
    folder = recorder.start()
    recorder.record_frame(Ms6222StreamParser().feed(_ins_frame())[0])
    assert recorder.complete(conclusion="PASS", notes="", statistics=None).status == "complete"
    paths = [f.relative_to(tmp_path).as_posix() for f in folder.iterdir()]
    assert _complete_reference_sessions(tmp_path, paths) == (folder.name,)
    (folder / "ms6222.bin").unlink()
    assert _complete_reference_sessions(tmp_path, paths) == ()


@pytest.mark.parametrize("change", ["version", "reference", "crc", "length"])
def test_bad_sdb_record_rejected(tmp_path, change):
    import struct
    import zlib
    from satellite_debug_tool.io.data_importer import SdbFormatError
    from satellite_debug_tool.io.sdb_schema import iter_record_envelopes, SDB_RECORD_MS_SAMPLE

    path = tmp_path / "broken.sdb"
    writer = DataRecorder(path, format_version=3)
    assert writer.start()
    sample = FixtureAttitudeSample(FixtureAttitudeSource.MS6222_RELATIVE, 1, 2, 1., 2., 3.)
    assert writer.write_metadata_event(sample.metadata_event())
    assert writer.stop()
    data = bytearray(path.read_bytes())
    with path.open("rb") as file:
        row = next(r for r in iter_record_envelopes(file, start_offset=26+struct.unpack_from("<I", data, 14)[0],
                                                     end_offset=len(data)-4) if r.record_type == SDB_RECORD_MS_SAMPLE)
    start = row.payload_offset
    end = start + row.payload_length
    if change == "length":
        struct.pack_into("<I", data, start-4, len(data))
    elif change == "crc":
        data[end-1] ^= 1
    else:
        data[start + int(change == "reference")] = 42
        struct.pack_into("<I", data, end-4, zlib.crc32(data[start:end-4]))
    path.write_bytes(data)
    with pytest.raises(SdbFormatError):
        DataImporter.open_sdb(path)


def test_raw_switch_session_and_restart(qapplication_session, tmp_path):
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.production.fixture_runtime import FixtureRuntime
    from satellite_debug_tool.ui.settings_dialog import SettingsDialog
    runtime = FixtureRuntime()
    settings = Settings(config_directory=tmp_path / "settings")
    dialog = SettingsDialog(settings, reference_lease=runtime.reference_lease)
    assert not dialog._save_ms_raw.isChecked()
    active = FixtureSessionRecorder(_profile(), root=tmp_path, raw_enabled=runtime.reference_lease.record_raw)
    folder = active.start()
    dialog._save_ms_raw.setChecked(True)
    dialog._on_accept()
    assert runtime.reference_lease.record_raw
    assert not active.binary.raw_enabled
    active.complete(conclusion="INCONCLUSIVE", notes="")
    assert not (folder / "ms6222.raw.bin").exists()
    assert FixtureSessionRecorder(_profile(), raw_enabled=runtime.reference_lease.record_raw).binary.raw_enabled
    assert not FixtureRuntime().reference_lease.record_raw
    dialog.deleteLater()


def test_missing_requested_raw_marks_incomplete(tmp_path):
    recorder = FixtureSessionRecorder(_profile(), root=tmp_path, raw_enabled=True)
    recorder.start()
    recorder.record_ms_frame(Ms6222StreamParser().feed(_ins_frame())[0])
    assert recorder.complete(conclusion="PASS", notes="").status == "incomplete"
    assert recorder.writer_error


def test_versioned_session_report_archive(tmp_path):
    import zipfile
    from satellite_debug_tool.core.production.fixture_analysis import TimedAttitude
    from satellite_debug_tool.core.production.report_analysis import _load_fixture_comparison
    from satellite_debug_tool.core.production.reporting import ProductionReportService, ReportBranding
    from satellite_debug_tool.tests.test_fixture_session import _calibration, _submit_target, _submit_measurement
    from satellite_debug_tool.tests.test_production_reporting import _terminal_batch, _write_valid_device_sdb, AttemptStatus
    store, output, serial = _terminal_batch(tmp_path, (AttemptStatus.PASS,))
    try:
        _write_valid_device_sdb(output, serial)
        recorder = FixtureSessionRecorder(_profile(), root=output / "fixtures")
        folder = recorder.start()
        _submit_target(recorder, TimedAttitude(10, 0., 0., 0.))
        _submit_target(recorder, TimedAttitude(20, 0., 0., 0.))
        _submit_measurement(recorder, TimedAttitude(15, 1., 0., 0.))
        recorder.set_calibration(_calibration(recorder.profile))
        recorder.freeze_comparison(.5)
        recorder.complete(conclusion="INCONCLUSIVE", notes="")
        assert _load_fixture_comparison(output, 100) == [(115, pytest.approx(1.))]
        service = ProductionReportService(store, batch_output_dir=output, report_root=tmp_path / "reports",
                                          branding=ReportBranding())
        artifact = service.archive_device("BATCH-01", serial)
        with zipfile.ZipFile(artifact.evidence_path) as archive:
            names = archive.namelist()
            assert sum(name.endswith("/ms6222.bin") for name in names) == 1
            assert not any(name.endswith(("/attitude_comparison.csv", "ms6222_raw.jsonl", "ms6222.raw.bin"))
                           for name in names)
        (folder / "ms6222.bin").unlink()
        assert service._build_snapshot("BATCH-01", serial)["data_quality"]["state"] == "INCOMPLETE"
    finally:
        store.close()


def test_legacy_json_and_binary_mix_in_order(tmp_path):
    from satellite_debug_tool.io.sdb_schema import SDB_RECORD_METADATA
    from satellite_debug_tool.tests.test_fixture_attitude_playback import _sample
    sample = _sample(FixtureAttitudeSource.MS6222_RELATIVE, 300)
    old = _sample(FixtureAttitudeSource.MS6222_TRUE_HEADING, 200).metadata_event()
    path = tmp_path / "mixed.sdb"
    writer = DataRecorder(path, format_version=3)
    assert writer.start()
    writer._queue.put((SDB_RECORD_METADATA, 200, json.dumps(old).encode(), 1))
    assert writer.write_metadata_event(sample.metadata_event(), host_timestamp_ns=300)
    assert writer.stop()
    sdb = DataImporter.open_sdb(path)
    assert list(sdb.metadata_events) == [old, sample.metadata_event()]
    sdb.index_path.write_text(json.dumps({"schema_version": 1}))
    assert DataImporter.open_sdb(path).metadata_events[-1] == sample.metadata_event()
    assert json.loads(sdb.index_path.read_text())["schema_version"] == 2


def test_shared_full_rate_is_independent_of_device_lifetimes(tmp_path):
    from satellite_debug_tool.core.production.fixture_analysis import TimedAttitude, iter_attitude_comparisons
    from satellite_debug_tool.core.production.fixture_binary import iter_ms
    from satellite_debug_tool.core.production.fixture_telemetry import FixtureTelemetryBus
    from satellite_debug_tool.tests.test_fixture_session import _calibration, _submit_target

    fixture = FixtureSessionRecorder(_profile(), root=tmp_path)
    folder = fixture.start()
    recorders = [DataRecorder(tmp_path / f"device-{i}.sdb", format_version=3) for i in range(4)]
    bus = FixtureTelemetryBus()
    frame, = Ms6222StreamParser().feed(_ins_frame())
    targets = [TimedAttitude(i*50_000_000, float(i), 0., 0.) for i in range(6)]
    for target in targets:
        _submit_target(fixture, target)
    measurements = []
    for recorder in recorders:
        assert recorder.start()
    for i in range(40):
        stamp = (i+1)*5_000_000
        record = replace(frame.record, gps_week=2401 + i//20, gps_ms=(604799900 + i*5) % 604800000)
        fixture.record_ms_frame(replace(frame, record=record, host_monotonic_ns=stamp))
        measurements.append(TimedAttitude(stamp, record.roll_deg, record.pitch_deg, record.yaw_deg))
        sample = FixtureAttitudeSample(FixtureAttitudeSource.MS6222_RELATIVE, stamp, stamp+4,
                                       *measurements[-1].values())
        if bus.publish(sample):
            for recorder in recorders[i//10:]:
                assert recorder.write_metadata_event(sample.metadata_event())
        if i % 10 == 9:
            assert recorders[i//10].stop()
    cal = _calibration(fixture.profile)
    expected = tuple(iter_attitude_comparisons(targets, measurements, calibration=cal))
    assert fixture.generate_comparison_sample(calibration=cal, max_target_gap_s=.5) == expected
    assert fixture.complete(conclusion="INCONCLUSIVE", notes="").status == "complete"
    assert len(list(tmp_path.rglob("ms6222.bin"))) == 1
    rows = list(iter_ms(folder))
    assert len(rows) == len(expected) == 40
    assert rows[19]["gps_week"] == 2401 and rows[20]["gps_week"] == 2402
    assert rows[20]["gps_ms"] == 0
    files = [DataImporter.open_sdb(rec.filepath) for rec in recorders]
    assert [len(f.metadata_events) for f in files] == [3, 5, 8, 10]
    assert len({f.metadata_events[0]["sample_id"] for f in files}) == 1


def test_full_queue_drops_context_and_sample_together(tmp_path, monkeypatch):
    import threading

    writer = DataRecorder(tmp_path / "slow.sdb", queue_size=1, format_version=3)
    release, busy = threading.Event(), threading.Event()
    write = writer._write_v3_record

    def slow_write(kind, stamp, payload):
        if not busy.is_set():
            busy.set()
            assert release.wait(5)
        write(kind, stamp, payload)

    monkeypatch.setattr(writer, "_write_v3_record", slow_write)
    sample = FixtureAttitudeSample(FixtureAttitudeSource.MS6222_RELATIVE, 1, 2, 1., 2., 3.,
                                   calibration_id="first")
    assert writer.start()
    try:
        assert writer.write_metadata_event(sample.metadata_event())
        assert busy.wait(2)
        assert writer.write_metadata_event(replace(sample, calibration_id="pending").metadata_event())
        assert not writer.write_metadata_event(replace(sample, calibration_id="dropped").metadata_event())
        assert writer.request_stop()
    finally:
        release.set()
        assert writer.stop()
    sdb = DataImporter.open_sdb(writer.filepath)
    assert sdb.quality["dropped_chunks"] == 2
    assert not sdb.quality["complete"]
    assert list(sdb.metadata_events) == [sample.metadata_event()]
    assert b"pending\"" not in writer.filepath.read_bytes()


def test_sdb_disk_failure_marks_quality(tmp_path, monkeypatch):
    from satellite_debug_tool.io.sdb_schema import SDB_RECORD_MS_SAMPLE

    writer = DataRecorder(tmp_path / "disk.sdb", format_version=3)
    write = writer._write_v3_record

    def failed_write(kind, stamp, payload):
        if kind == SDB_RECORD_MS_SAMPLE:
            raise OSError("injected failure")
        write(kind, stamp, payload)

    monkeypatch.setattr(writer, "_write_v3_record", failed_write)
    assert writer.start()
    sample = FixtureAttitudeSample(FixtureAttitudeSource.MS6222_TRUE_HEADING, 2, 3, yaw_deg=0.)
    assert writer.write_metadata_event(sample.metadata_event())
    assert not writer.stop()
    sdb = DataImporter.open_sdb(writer.filepath)
    assert not sdb.quality["complete"] and not sdb.metadata_events


def test_recalculation_matches_static_dynamic_and_csv(tmp_path):
    import csv
    import math
    from satellite_debug_tool.core.production.fixture_analysis import (
        TimedAttitude, iter_attitude_comparisons, compute_static_metrics, compute_dynamic_metrics,
    )
    from satellite_debug_tool.core.production.fixture_session import export_comparison_csv
    from satellite_debug_tool.tests.test_fixture_session import _calibration, _submit_target, _submit_measurement

    fixture = FixtureSessionRecorder(_profile(), root=tmp_path)
    folder = fixture.start()
    calibration = _calibration(fixture.profile)
    targets = [TimedAttitude(i*50_000_000, 5*math.sin(i/8), math.cos(i/10), 7*math.sin(i/13))
               for i in range(201)]
    measurements = [TimedAttitude(i*5_000_000, 5*math.sin(i/80-.02), math.cos(i/100-.01), 7*math.sin(i/130))
                    for i in range(2000)]
    for target in targets:
        _submit_target(fixture, target)
    for measurement in measurements:
        _submit_measurement(fixture, measurement)
    expected = tuple(iter_attitude_comparisons(targets, measurements, calibration=calibration))
    actual = fixture.generate_comparison_sample(calibration=calibration, max_target_gap_s=0.5)
    assert actual == expected
    assert compute_static_metrics(actual) == compute_static_metrics(expected)
    for axis in ("roll", "pitch", "yaw"):
        assert compute_dynamic_metrics(actual, primary_axis=axis) == compute_dynamic_metrics(expected, primary_axis=axis)
    assert fixture.complete(conclusion="PASS", notes="").status == "complete"
    output = tmp_path / "detail.csv"
    assert export_comparison_csv(folder, output) == len(expected)
    with output.open(newline="", encoding="utf-8") as stream:
        for row, baseline in zip(csv.DictReader(stream), expected, strict=True):
            assert row == {key: str(value) for key, value in vars(baseline).items()}


@pytest.mark.parametrize("reason", ["标定", "目标", "测量", "重叠"])
def test_export_explains_missing_inputs(tmp_path, reason):
    from satellite_debug_tool.core.production.fixture_analysis import TimedAttitude
    from satellite_debug_tool.core.production.fixture_session import export_comparison_csv, FixtureSessionError
    from satellite_debug_tool.tests.test_fixture_session import _calibration, _submit_target, _submit_measurement

    fixture = FixtureSessionRecorder(_profile(), root=tmp_path)
    folder = fixture.start()
    if reason != "目标":
        _submit_target(fixture, TimedAttitude(1, 0., 0., 0.))
        _submit_target(fixture, TimedAttitude(3, 0., 0., 0.))
    if reason != "测量":
        _submit_measurement(fixture, TimedAttitude(4, 1., 0., 0.))
    if reason != "标定":
        fixture.set_calibration(_calibration(fixture.profile))
        fixture.freeze_comparison(0.5)
    fixture.complete(conclusion="INCONCLUSIVE", notes="")
    with pytest.raises(FixtureSessionError, match=reason):
        export_comparison_csv(folder, tmp_path / "errors.csv")
    assert not (tmp_path / "errors.csv").exists()


def test_short_feedback_write_is_reported(tmp_path, monkeypatch):
    from satellite_debug_tool.tests.test_motion_platform_component import _feedback_frame
    fixture = FixtureSessionRecorder(_profile(), root=tmp_path)
    fixture.start()
    stream = fixture.binary._streams["platform_feedback.bin"]
    monkeypatch.setattr(stream, "write", lambda data: len(data)-1)
    fixture.record("feedback", "received", dict(raw=_feedback_frame(), received_ns=2, generation=1, interval_ns=None))
    assert fixture.complete(conclusion="PASS", notes="").status == "incomplete"
    assert "short fixture evidence write" in fixture.writer_error
