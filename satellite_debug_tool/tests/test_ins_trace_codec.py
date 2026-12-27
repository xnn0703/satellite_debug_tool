"""INS工程流的字节合同：原始单位、精度、身份和SDB持久化。"""
from __future__ import annotations

import math
import struct

import pytest

from satellite_debug_tool.core.protocol import (
    CmdType, FrameReceiverV2, InsTraceRecord, build_frame, decode_ins_trace,
)
from satellite_debug_tool.core.protocol.codec_v2 import CodecError
from satellite_debug_tool.io.data_importer import DataImporter
from satellite_debug_tool.io.data_recorder import DataRecorder, SDB_VERSION_V3


def _header(kind: int, flags: int = 0) -> bytes:
    return struct.pack("<4BIIQQI", 1, kind, 3, 1, 0x12345678, 0x23456789,
                       0x0102030405060708, 0x1112131415161718, flags)


def test_imu_delta_wire_keeps_dt_and_increment_units():
    data = _header(1, 1) + struct.pack("<BBH8f", 1, 3, 7, .01, 25, .1, -.2, .3, 1, -2, 3)
    record = decode_ins_trace(data)
    assert record.kind == 1
    assert record.seq == 0x12345678
    assert record.timestamp_us == 0x0102030405060708
    assert record.received_timestamp_us == 0x1112131415161718
    assert record.values["sample_type"] == 1
    assert record.values["dt_s"] == pytest.approx(.01)
    assert record.values["delta_ang_rad"] == pytest.approx((.1, -.2, .3))
    assert "gyro_rad_s" not in record.values
    rate = bytearray(data)
    rate[32] = 0
    rate_record = decode_ins_trace(bytes(rate))
    assert rate_record.values["gyro_rad_s"] == pytest.approx((.1, -.2, .3))


@pytest.mark.parametrize("mode", [0, 1])
@pytest.mark.parametrize("input_result", range(5))
def test_imu_schema2_keeps_original_input_and_separate_time_labels(mode, input_result):
    legacy = _header(1, 1) + struct.pack("<BBH8f", mode, 3, 7, .01, 25, .1, -.2, .3, 1, -2, 3)
    driver_us = 0x2122232425262728
    filter_us = 0x3132333435363738
    payload = b"\2" + legacy[1:] + struct.pack("<QQB3s", driver_us, filter_us, input_result, bytes(3))
    assert len(payload) == 88
    assert payload[1:68] == legacy[1:]
    original = decode_ins_trace(legacy)
    record = decode_ins_trace(payload)
    assert record.schema == 2
    assert (record.kind, record.source, record.health, record.seq, record.source_seq, record.timestamp_us,
            record.received_timestamp_us, record.flags) == (
        original.kind, original.source, original.health, original.seq, original.source_seq, original.timestamp_us,
        original.received_timestamp_us, original.flags)
    assert record.values == {**original.values, "driver_received_timestamp_us": driver_us,
                             "filter_input_timestamp_us": filter_us, "input_result": input_result}
    assert "driver_received_timestamp_us" not in original.values


def test_imu_schema2_invalid_contract_is_rejected():
    payload = b"\2" + (_header(1) + struct.pack("<BBH8f", 1, 3, 7, .01, 25, *range(6)))[1:]
    payload += struct.pack("<QQB3s", 2000, 3000, 4, bytes(3))
    invalid_payloads = [payload[:-1], payload + b"\0", payload[:68], b"\1" + payload[1:],
                        b"\3" + payload[1:], payload[:28] + struct.pack("<I", 2) + payload[32:],
                        payload[:32] + b"\2" + payload[33:]]
    invalid_payloads.extend(payload[:84] + bytes([result]) + payload[85:] for result in (5, 255))
    for offset in range(85, 88):
        invalid_payloads.append(payload[:offset] + b"\1" + payload[offset + 1:])
    for invalid in invalid_payloads:
        with pytest.raises(CodecError):
            decode_ins_trace(invalid)
    for kind, length in ((3, 196), (4, 80), (5, 192), (6, 120), (7, 56), (8, 76), (9, 96)):
        with pytest.raises(CodecError, match="unsupported schema or kind"):
            decode_ins_trace(b"\2" + _header(kind)[1:] + bytes(length - 32))


def test_gnss_float64_and_invalid_edge_are_preserved():
    data = _header(2, 4) + struct.pack("<dd12f4B", 31.1234567890123, 121.234567890123,
        *range(12), 2, 3, 4, 18)
    record = decode_ins_trace(data)
    assert record.values["lat_deg"] == 31.1234567890123
    assert record.values["lon_deg"] == 121.234567890123
    assert record.flags == 4
    assert record.values["vel_n_ms"] == 4
    assert record.values["num_svs"] == 18


def test_gnss_schema2_keeps_epoch_identity_and_per_packet_fusion_result():
    """GNSS schema2(164B)：名义融合时间、包身份与逐包准入/融合结果按冻结布局解出。"""
    legacy = _header(2, 4) + struct.pack("<dd12f4B", 31.1234567890123, 121.234567890123,
        *range(12), 2, 3, 4, 18)
    header = bytearray(legacy)
    struct.pack_into("<I", header, 8, 7)  # schema2 头部 source_seq 与新增段一致
    tail = struct.pack("<IQHBBdIfQIIBBBB4BQ", 7, 1517000, 2400, 1, 3, 100.5, 8, -0.004241,
                       1499000, 0b1011011111, 3, 0, 0, 0x05, 0x05, 1, 2, 3, 4, 1700000)
    payload = b"\2" + bytes(header[1:]) + tail
    assert len(payload) == 164
    original = decode_ins_trace(legacy)
    record = decode_ins_trace(payload)
    assert record.schema == 2 and record.source_seq == 7
    assert record.values["lat_deg"] == original.values["lat_deg"]
    assert record.values["driver_received_timestamp_us"] == 1517000
    assert record.values["gps_week"] == 2400
    assert record.values["gps_tow_s"] == pytest.approx(100.5)
    assert record.values["time_quality"] == 1
    assert record.values["processing_stage"] == 3
    assert record.values["velocity_type"] == 8
    assert record.values["velocity_latency_s"] == pytest.approx(-0.004241)
    assert record.values["pre_filter_state_us"] == 1499000
    assert record.values["pv_result_flags"] == 0b1011011111
    assert record.values["filter_time_reject_count"] == 3
    assert record.values["group_attempted_mask"] == 0x05
    assert record.values["group_accepted_mask"] == 0x05
    assert record.values["group_status"] == (1, 2, 3, 4)
    assert record.values["processing_complete_us"] == 1700000
    for invalid in (payload[:-1], payload + b"\0", payload[:115] + b"\4" + payload[116:],
                    payload[:100] + struct.pack("<I", 9) + payload[104:]):
        with pytest.raises(CodecError):
            decode_ins_trace(invalid)


def test_filter_and_assisted_direction_have_separate_time():
    data = _header(3, 3) + struct.pack("<23f7I12BQI3f4Bf", *range(23),
        123, 4, 5, 6, 7, 8, 17, *range(12), 900000, 7, -4, .5, 0, 2, 1, 1, 0, -12.5)
    assert len(data) == 196
    record = decode_ins_trace(data)
    assert record.values["gyro_bias_dps"] == (7, 8, 9)
    assert record.values["zaru_update_count"] == 123
    assert record.values["trace_dropped_records"] == 17
    assert record.values["direction_timestamp_us"] == 900000
    assert record.values["longitudinal_m_s"] == -4
    assert record.values["external_assisted"] is True
    assert record.values["yaw_correction_sum_deg"] == -12.5


def test_rf_ack_and_nonfinite_fault_evidence_are_preserved():
    data = _header(4, 1) + struct.pack("<3I4B7fI", 8, 5, 1900, 1, 2, 0, 0,
        .2, .01, float("nan"), .1, 90, 30, 10, 17)
    record = decode_ins_trace(data)
    assert record.values["target_generation"] == 8
    assert record.values["authority_epoch"] == 5
    assert record.values["rf_measurement_timestamp_ms"] == 1900
    assert record.values["source_command_seq"] == record.source_seq
    assert record.values["internal_shadow_correction_sequence"] == 17
    assert math.isnan(record.values["innovation_rad"])
    assert record.flags & 2 == 0  # 影子ACK不表示影响当前业务姿态。


def test_update_groups_gain_and_numeric_status_are_preserved():
    groups = b"".join(struct.pack("<I3f2I4B", 100 + i, .5 + i, 2, .2, 7, 8, 1, 0, 3, 0) for i in range(4))
    data = _header(5, 7) + groups + struct.pack("<6f4I4BI", .5, .1, 2.5, 3, .2, .05,
        9, 10, 11, 12, 1, 2, 3, 4, 17)
    assert len(data) == 192
    record = decode_ins_trace(data)
    assert record.values["gnss_groups"][2]["nis"] == 2.5
    assert record.values["effective_gyro_bias_gain_max"] == pytest.approx(.1)
    assert record.values["numeric_fault_count"] == 9
    assert record.values["yaw_correction_seq"] == 17


@pytest.mark.parametrize("kind,length", [(1, 68), (2, 100), (3, 196), (4, 80), (5, 192)])
def test_invalid_lengths_schema_and_flags_are_rejected(kind, length):
    data = _header(kind) + bytes(length - 32)
    for invalid in (data[:-1], data + b"\0", b"\2" + data[1:], data[:28] + struct.pack("<I", 0x80000000) + data[32:]):
        with pytest.raises(CodecError):
            decode_ins_trace(invalid)


def test_framing_chunk_split_and_sdb_round_trip(tmp_path):
    payload = _header(1) + struct.pack("<BBH8f", 0, 0, 0, .005, 25, 1, 2, 3, 4, 5, 6)
    frame = build_frame(CmdType.INS_TRACE, payload)
    receiver = FrameReceiverV2()
    assert receiver.feed(frame[:19]) == []
    result = receiver.feed(frame[19:])
    assert len(result) == 1 and isinstance(result[0], InsTraceRecord)
    assert receiver.crc_errors == 0
    path = tmp_path / "trace.sdb"
    recorder = DataRecorder(path, format_version=SDB_VERSION_V3)
    assert recorder.start()
    assert recorder.write_frame(frame[:19], host_timestamp_ns=10)
    assert recorder.write_frame(frame[19:], host_timestamp_ns=20)
    recorder.stop()
    sdb = DataImporter.open_sdb(path)
    records = list(sdb.iter_timed_records())
    assert len(records) == 1
    assert records[0][1] == result[0]
    assert sdb.quality["complete"]
    # 工程流具有多个测量时钟，不进入业务回放的单一U32显示轴。
    from satellite_debug_tool.core.session.telemetry_clock import TelemetryClock
    from satellite_debug_tool.core.playback.loader import build_engineering_playback
    from satellite_debug_tool.core.product.service_store import ProductServiceStore
    assert TelemetryClock.timestamp(result[0]) is None
    assert ProductServiceStore().feed(result[0]) is False
    playback = build_engineering_playback(path)
    playback.close()


def test_imu_schema1_schema2_mixed_sdb_preserves_time_and_results(tmp_path):
    legacy = _header(1, 1) + struct.pack("<BBH8f", 1, 3, 7, .01, 25, .1, -.2, .3, 1, -2, 3)
    payloads = [legacy] + [b"\2" + legacy[1:] + struct.pack("<QQB3s", 2000000, 3000000, result, bytes(3))
                           for result in range(5)]
    stream = b"".join(build_frame(CmdType.INS_TRACE, payload) for payload in payloads)
    path = tmp_path / "imu_time_labels.sdb"
    recorder = DataRecorder(path, format_version=SDB_VERSION_V3)
    assert recorder.start()
    receiver = FrameReceiverV2()
    decoded = []
    for offset in range(0, len(stream), 19):
        chunk = stream[offset:offset + 19]
        decoded.extend(receiver.feed(chunk))
        assert recorder.write_frame(chunk, host_timestamp_ns=offset + 1)
    recorder.stop()
    assert receiver.crc_errors == 0
    assert decoded == [decode_ins_trace(payload) for payload in payloads]
    assert [record.schema for record in decoded] == [1, 2, 2, 2, 2, 2]
    assert [record.values["input_result"] for record in decoded[1:]] == list(range(5))
    sdb = DataImporter.open_sdb(path)
    assert [record for _, record in sdb.iter_timed_records()] == decoded
    assert sdb.quality["complete"]


def _rf_header(kind, flags=0, source_seq=0):
    return struct.pack("<4BIIQQI", 1, kind, 0, 0, 123, source_seq, 1000, 2000, flags)


def _rf_vectors():
    return [
        (_rf_header(6, 255) + struct.pack("<7I12fIfB3s", *range(1, 8), *range(11, 23), 31, 32, 33, bytes(3)),
         {**dict(zip(("pose_arrival_ms", "target_timestamp_ms", "target_sequence", "target_id", "pose_authority_epoch", "internal_shadow_timestamp_ms", "relative_yaw_timestamp_ms"), range(1, 8))),
          **dict(zip(("heading_deg", "pitch_deg", "roll_deg", "gyro_x_dps", "gyro_y_dps", "gyro_z_dps", "relative_yaw_deg", "internal_shadow_roll_deg", "internal_shadow_pitch_deg", "internal_shadow_rp_std_deg", "target_azimuth_deg", "target_elevation_deg"), range(11, 23))),
          "correction_sequence": 31, "correction_sum_deg": 32, "motion_state": 33}),
        (_rf_header(7, 63) + struct.pack("<I4fI", 1, 2, 3, 4, 5, 6),
         dict(zip(("owner_timestamp_ms", "raw_snr_db", "normalized_snr_db", "scan_loss_db", "tracking_metric_db", "trace_dropped_records"), range(1, 7)))),
        (_rf_header(8, 3) + struct.pack("<5I5fB3s", *range(1, 11), 11, bytes(3)),
         dict(zip(("epoch", "source_pose_timestamp_ms", "source_pose_sequence", "source_target_timestamp_ms", "source_target_sequence", "azimuth_deg", "second_angle_deg", "offaxis_deg", "probe_azimuth_deg", "probe_second_angle_deg", "probe_phase"), range(1, 12)))),
        (_rf_header(9, 15, 456) + struct.pack("<10I4B5f", *range(1, 11), 11, 12, 13, 1, *range(15, 20)),
         {**dict(zip(("command_timestamp", "command_source_timestamp", "command_imu_timestamp", "command_rx_ms", "tracking_epoch", "coalesced_count", "rx_send_start_ms", "rx_send_done_ms", "tx_send_start_ms", "tx_send_done_ms", "source", "beam_type", "tracking_probe_phase", "evidence", "command_scan_loss_db", "tracking_probe_az_deg"), (*range(1, 14), 1, 15, 16))), "rx_angle": (17, 18, 19)}),
    ]


@pytest.mark.parametrize("payload,expected", _rf_vectors())
def test_rf_diagnostic_wire_fields_and_validation(payload, expected):
    record = decode_ins_trace(payload)
    assert record.values == expected
    assert (record.schema, record.source, record.health, record.seq, record.timestamp_us, record.received_timestamp_us) == (1, 0, 0, 123, 1000, 2000)
    assert record.source_seq == (456 if record.kind == 9 else 0)
    assert record.flags == {6: 255, 7: 63, 8: 3, 9: 15}[record.kind]
    for invalid in (payload[:-1], payload + b"\0", payload[:28] + struct.pack("<I", 0x80000000) + payload[32:], payload[:2] + b"\1" + payload[3:], payload[:3] + b"\1" + payload[4:]):
        with pytest.raises(CodecError):
            decode_ins_trace(invalid)
    if record.kind != 9:
        with pytest.raises(CodecError):
            decode_ins_trace(payload[:8] + struct.pack("<I", 1) + payload[12:])
    if record.kind in (6, 8):
        with pytest.raises(CodecError):
            decode_ins_trace(payload[:-1] + b"\1")


def test_rf_diagnostic_nan_and_failed_send():
    snr = bytearray(_rf_vectors()[1][0])
    struct.pack_into("<f", snr, 36, float("nan"))
    assert math.isnan(decode_ins_trace(bytes(snr)).values["raw_snr_db"])
    status = bytearray(_rf_vectors()[3][0])
    status[75] = 0
    assert decode_ins_trace(bytes(status)).values["evidence"] == 0
    status[75] = 2
    with pytest.raises(CodecError):
        decode_ins_trace(bytes(status))


def test_rf_diagnostics_sdb_chunk_round_trip(tmp_path):
    payloads = [item[0] for item in _rf_vectors()]
    stream = b"".join(build_frame(CmdType.INS_TRACE, payload) for payload in payloads)
    path = tmp_path / "rf.sdb"
    recorder = DataRecorder(path, format_version=SDB_VERSION_V3)
    assert recorder.start()
    receiver = FrameReceiverV2()
    decoded = []
    for offset in range(0, len(stream), 19):
        chunk = stream[offset:offset + 19]
        decoded.extend(receiver.feed(chunk))
        assert recorder.write_frame(chunk, host_timestamp_ns=offset + 1)
    recorder.stop()
    assert [record.values for record in decoded] == [expected for _, expected in _rf_vectors()]
    sdb = DataImporter.open_sdb(path)
    assert [record for _, record in sdb.iter_timed_records()] == decoded
    assert sdb.quality["complete"]


def _yaw_feedback(flags: int = 31) -> bytes:
    return _rf_header(10, flags, 42) + struct.pack(
        "<IffI11fI", 7, -2, .25, 3, -6, -30, 88, 359, 10, 1, 11.5, 5, 3.75, 3, 2.25, 111)


def _modem_snr(bits: int, model: int = 1, seq: int = 18, dropped: int = 3) -> bytes:
    header = struct.pack("<4BIIQQI", 1, 11, 0, 0, seq, 0, 2000, 2199, 0)
    return header + struct.pack("<IIIBBH", bits, 0 if bits == 0xff800000 else bits, dropped, model, 0xa5, 0)


@pytest.mark.parametrize("model", [1, 2])
@pytest.mark.parametrize("bits", [0x41280000, 0xc0200000, 0, 0x80000000, 0xff800000])
def test_modem_wire_snr_before_mapping(bits: int, model: int) -> None:
    record = decode_ins_trace(_modem_snr(bits, model))
    values = record.values
    assert record.seq == 18 and record.source_seq == 0
    assert values["modem_model"] == model and values["indicator"] == 0xa5
    assert values["wire_snr_bits"] == bits
    assert struct.pack("<f", values["wire_snr_db"]) == struct.pack("<I", bits)
    assert struct.pack("<f", values["dal_snr_db"]) == struct.pack("<I", 0 if bits == 0xff800000 else bits)


@pytest.mark.parametrize("flags", [0, 1, 2, 3, 5, 13, 31, 32, 33, 34, 35])
def test_yaw_feedback_exposes_only_observed_stages(flags: int) -> None:
    record = decode_ins_trace(_yaw_feedback(flags))
    v = record.values
    assert record.seq == 123 and record.source_seq == v["yaw_correction_sequence"] == 42
    assert (v["tracking_epoch"], v["applied_error_deg"], v["actual_gain"], v["trace_dropped_records"]) == (7, -2, .25, 3)
    assert [v[k] for k in ("ins_accepted", "tracking_settled", "rebase_attempted", "geometry_valid",
                           "rebase_applied", "shadow")] == [bool(flags & (1 << i)) for i in range(6)]
    assert ("pose_sequence" in v) == bool(flags & 4)
    assert ("old_trim_az_deg" in v) == bool(flags & 8)
    assert ("new_trim_second_deg" in v) == bool(flags & 16)
    if flags == 31:
        assert (v["pose_sequence"], v["roll_deg"], v["pitch_deg"], v["yaw_deg"]) == (111, -6, -30, 88)
        assert v["new_trim_az_deg"] == math.remainder(v["old_az_deg"] - v["new_az_deg"] + v["old_trim_az_deg"], 360) == 3
        assert v["new_trim_second_deg"] == v["old_second_deg"] - v["new_second_deg"] + v["old_trim_second_deg"] == 2.25


def test_invalid_release_trace_contract() -> None:
    modem = _modem_snr(0)
    for payload in (modem, _yaw_feedback()):
        for invalid in (payload[:-1], payload + b"\0", b"\2" + payload[1:], payload[:2] + b"\1" + payload[3:],
                        payload[:3] + b"\1" + payload[4:], payload[:28] + b"\x40" + payload[29:]):
            with pytest.raises(CodecError):
                decode_ins_trace(invalid)
    for invalid in (modem[:-1] + b"\1", modem[:8] + b"\1" + modem[9:], _modem_snr(0, 0), _modem_snr(0, 3),
                    modem[:28] + b"\1" + modem[29:], *(_yaw_feedback(f) for f in (4, 7, 8, 15, 16, 29, 63))):
        with pytest.raises(CodecError):
            decode_ins_trace(invalid)


def test_release_sdb_yaw_pair_and_modem_gap(tmp_path) -> None:
    # 授权代次、命令号、修正前序号各自独立。末尾单边记录须原样保留。
    def observation(seq: int) -> bytes:
        return (struct.pack("<4BIIQQI", 1, 4, 4, 1, seq, 700, 900, 1025, 3)
                + struct.pack("<3I4B7fI", 17, 45, 1, 1, 2, 0, 0, 1, 2, 3, math.radians(-2), 5, 6, 7, 41))

    payloads = [observation(123), _modem_snr(0xff800000), _yaw_feedback(),
                _modem_snr(0, seq=20, dropped=4), observation(124), _el_trace()]
    stream = b"".join(build_frame(CmdType.INS_TRACE, p) for p in payloads)
    path = tmp_path / "release.sdb"
    recorder = DataRecorder(path, format_version=SDB_VERSION_V3)
    assert recorder.start()
    for offset in range(0, len(stream), 17):
        assert recorder.write_frame(stream[offset:offset + 17], host_timestamp_ns=offset + 1)
    recorder.stop()
    sdb = DataImporter.open_sdb(path)
    records = [r for _, r in sdb.iter_timed_records()]
    assert sdb.quality["complete"] and records == [decode_ins_trace(p) for p in payloads]
    obs, first, ack, last, orphan, trial = records
    assert trial.values["grad_second_db_per_deg"] == -1.0
    assert obs.seq == ack.seq != orphan.seq
    assert obs.received_timestamp_us // 1000 == ack.timestamp_us // 1000
    assert obs.values["internal_shadow_correction_sequence"] == 41 and ack.source_seq == 42
    assert math.degrees(obs.values["applied_rad"]) == pytest.approx(ack.values["applied_error_deg"])
    assert last.seq - first.seq == 2 and last.values["trace_dropped_records"] - first.values["trace_dropped_records"] == 1
    assert first.values["dal_snr_db"] == last.values["dal_snr_db"] == 0
    assert first.values["wire_snr_db"] == -math.inf and last.values["wire_snr_db"] == 0


def _el_trace(flags: int = 3, event: int = 5, result: int = 0, mask: int = 15) -> bytes:
    return _rf_header(12, flags) + struct.pack(
        "<II4B11f", 7, 2, event, result, mask, 0, 11, 11, 10, 11.5, .75, 0, -1, 1, 2, 1, 1.875)


def test_static_el_round_and_control() -> None:
    record = decode_ins_trace(_el_trace())
    assert record.values["round_valid"] and record.values["minus_second_db"] == 11.5
    assert record.values["old_trim_second_deg"] == 2 and record.values["new_trim_second_deg"] == 1.875
    missing = decode_ins_trace(_el_trace(mask=11)).values
    assert not missing["round_valid"] and "plus_second_db" not in missing and "grad_second_db_per_deg" not in missing
    assert "grad_second_db_per_deg" not in decode_ins_trace(_el_trace(flags=1)).values
    assert not decode_ins_trace(_el_trace(flags=7)).values["round_valid"]
    for event, flags, result in ((1, 1, 0), (2, 0, 3), (2, 1, 0), (3, 0, 0), (4, 0, 0)):
        values = decode_ins_trace(_el_trace(flags, event, result, 0)).values
        assert values["el_enabled"] == bool(flags) and values["el_result"] == result
        assert "phase_mask" not in values and ("old_trim_second_deg" in values) == (event != 4)
    p = _el_trace()
    for bad in (p[:-1], p + b"x", p[:43] + b"x" + p[44:], p[:44] + bytes(4) + p[48:],
                _el_trace(8), _el_trace(0), _el_trace(mask=16), _el_trace(event=6), _el_trace(result=1),
                _el_trace(1, 2, 3, 0), _el_trace(1, 4, 0, 0), _el_trace(3, 1, 0, 0)):
        with pytest.raises(CodecError):
            decode_ins_trace(bad)


def _scan_point(flags: int = 11, stage: int = 1, decision: int = 5,
                index: int = 3, count: int = 175) -> bytes:
    sampled = decision in (2, 3, 4, 5)
    scored = decision in (4, 5)
    return _rf_header(13, flags) + struct.pack(
        "<7I4B7f", 42, 8, index, count, 0, 567 if sampled else 0, 0,
        stage, decision, 0, 0, -7.5, 12 if sampled and decision != 2 else 0,
        1.25 if sampled else 0, 1.5 if scored and flags & 2 else 0, 13.5 if scored else 0,
        -7.5 if flags & 8 else 0, 13.5 if flags & 8 else 0)


def test_scan_point_presence_and_sdb_chunks(tmp_path) -> None:
    samples = [
        _scan_point(0, 2, 1), _scan_point(1, 2, 1), _scan_point(1, 1, 2), _scan_point(3, 1, 3),
        _scan_point(), _scan_point(13, 2, 4, 16, 17), _scan_point(0, 1, 6, 174), _scan_point(3, 1, 6),
    ]
    samples[5] = samples[5][:48] + struct.pack("<3I", 123, 568, 456) + samples[5][60:]
    records = [decode_ins_trace(p) for p in samples]
    assert records[5].values["first_send_ms"] == 123 and records[5].values["snr_timestamp_ms"] == 456
    assert records[4].values == {
        "tracking_epoch": 42, "trace_dropped_records": 8, "point_index": 3, "point_count": 175,
        "first_send_ms": 0, "snr_sequence": 567, "snr_timestamp_ms": 0, "scan_stage": 1,
        "decision": 5, "yaw_deg": -7.5, "raw_snr_db": 12, "scan_loss_db": 1.25,
        "effective_loss_db": 1.5, "score_db": 13.5, "peak_yaw_deg": -7.5, "peak_score_db": 13.5,
        "written": True, "aligned": True, "complete": False, "has_peak": True,
    }
    assert records[2].values["raw_snr_db"] == 0
    assert records[5].values["complete"] and records[5].values["scan_stage"] == 2
    for record in records:
        v = record.values
        assert ("first_send_ms" in v) == v["written"]
        assert ("snr_sequence" in v) == (2 <= v["decision"] <= 5)
        assert ("score_db" in v) == (v["decision"] in (4, 5))
        assert ("effective_loss_db" in v) == (v["aligned"] and "score_db" in v)
        assert ("peak_score_db" in v) == v["has_peak"]

    stream = b"".join(build_frame(CmdType.INS_TRACE, p) for p in samples)
    path = tmp_path / "scan.sdb"
    recorder = DataRecorder(path, format_version=SDB_VERSION_V3)
    assert recorder.start()
    for offset in range(0, len(stream), 17):
        assert recorder.write_frame(stream[offset:offset + 17], host_timestamp_ns=offset + 1)
    recorder.stop()
    sdb = DataImporter.open_sdb(path)
    assert sdb.quality["complete"] and [r for _, r in sdb.iter_timed_records()] == records


def test_scan_point_invalid_contract() -> None:
    sample = _scan_point()
    skip = _scan_point(0, 2, 1)
    invalid = [
        sample[:-1], sample + b"x", b"\2" + sample[1:], sample[:4] + bytes(4) + sample[8:],
        sample[:52] + bytes(4) + sample[56:], _scan_point(27), _scan_point(stage=0), _scan_point(stage=3), _scan_point(decision=0),
        _scan_point(decision=7), _scan_point(index=175), _scan_point(count=0),
        _scan_point(10), _scan_point(1, 1, 3), _scan_point(11, 2, 4), _scan_point(3, 1, 5),
        _scan_point(1, 2, 6), _scan_point(9, 1, 6), _scan_point(5, 1, 6, 174),
        _scan_point(index=174), _scan_point(15),
    ]
    for offset in (2, 3, 8, 12, 62, 63):
        invalid.append(sample[:offset] + b"\1" + sample[offset + 1:])
    for offset in (48, 52, 56, 68, 72, 76, 80, 84, 88):
        invalid.append(skip[:offset] + b"\1" + skip[offset + 1:])
    for offset in range(64, 92, 4):
        invalid.append(sample[:offset] + struct.pack("<f", math.inf) + sample[offset + 4:])
    for p in invalid:
        with pytest.raises(CodecError):
            decode_ins_trace(p)
