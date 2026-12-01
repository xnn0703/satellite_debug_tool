"""Focused Orbit/TLE wire codec, paging store, and popup lifecycle tests."""

from __future__ import annotations

import struct
import time

import pytest
from PySide6.QtWidgets import QApplication

from satellite_debug_tool.core.data import OrbitStore
from satellite_debug_tool.core.protocol import (
    CmdType,
    CodecError,
    FrameReceiverV2,
    OrbitCapabilitiesReport,
    OrbitCatalogReport,
    OrbitCurrentReport,
    OrbitSkyReport,
    OrbitOperation,
    OrbitPassPage,
    OrbitPredictionAccepted,
    OrbitPredictionPage,
    OrbitStatus,
    OrbitStatusReport,
    ORBIT_UPLOAD_CHUNK_MAX,
    OrbitUploadProgress,
    build_frame,
    build_orbit_capabilities,
    build_orbit_catalog,
    build_orbit_current,
    build_orbit_sky_snapshot,
    build_orbit_predict,
    build_orbit_prediction_page,
    build_orbit_select,
    build_orbit_upload_begin,
    build_orbit_upload_chunk,
    build_orbit_upload_end,
    decode_orbit_report,
)
from satellite_debug_tool.ui.orbit_widget import OrbitWidget
from satellite_debug_tool.core.config import Settings
from satellite_debug_tool.ui.live_view import LiveView


def _header(operation: OrbitOperation, request_id: int = 7, status: OrbitStatus = OrbitStatus.OK) -> bytes:
    return struct.pack("<BBBI", 1, int(operation), int(status), request_id)


def test_orbit_request_wire_payloads_are_little_endian_and_bounded():
    frames = (
        build_orbit_capabilities(0x12345678),
        build_orbit_catalog(1, 2),
        build_orbit_current(2, 25544, 3),
        build_orbit_sky_snapshot(2, 42, 1),
        build_orbit_predict(3, 25544, 3600, 30, 5.0),
        build_orbit_prediction_page(4, 9, 2),
        build_orbit_select(5, 25544),
        build_orbit_upload_begin(6, 123, 0x89ABCDEF),
        build_orbit_upload_chunk(6, 0, b"abc"),
        build_orbit_upload_end(6),
    )
    assert all(frame[3] == CmdType.ORBIT_REQUEST for frame in frames)
    assert frames[0][6:12] == bytes.fromhex("010178563412")
    assert frames[1][6:14] == bytes.fromhex("0103010000000200")
    assert frames[3][6:18] == bytes.fromhex("010c020000002a0000000100")


def test_orbit_upload_chunk_keeps_legacy_1012_byte_limit():
    assert ORBIT_UPLOAD_CHUNK_MAX == 1012

    frame = build_orbit_upload_chunk(6, 0, b"\x5A" * 1012)
    assert int.from_bytes(frame[4:6], "little") == 1024

    with pytest.raises(CodecError, match="1012"):
        build_orbit_upload_chunk(6, 0, b"\x5A" * 1013)


def test_decode_capability_catalog_and_current_reports():
    capabilities = decode_orbit_report(
        _header(OrbitOperation.CAPABILITIES)
        + struct.pack("<IHIIHHf", 7, 128, 65536, 86400, 5, 4096, 7.0)
    )
    assert isinstance(capabilities, OrbitCapabilitiesReport)
    assert capabilities.max_catalog_entries == 128

    name = "ISS".encode()
    source = "/tle/tle.txt".encode()
    catalog = decode_orbit_report(
        _header(OrbitOperation.CATALOG)
        + struct.pack("<IHHBBBBIII", 4, 1, 0, 1, 0, 0, 1, 2, 3, 4)
        + struct.pack("<IIBB", 25544, 1723939200, len(name), len(source))
        + name
        + source
    )
    assert isinstance(catalog, OrbitCatalogReport)
    assert catalog.entries[0].norad_id == 25544
    assert catalog.invalid_records == 2

    current = decode_orbit_report(
        _header(OrbitOperation.CURRENT)
        + struct.pack("<IHHB", 4, 1, 0, 1)
        + struct.pack("<IQ7fB", 25544, 1723939200123, 1.0, 2.0, 400000.0, 90.0, 45.0, 700000.0, 2.5, 2)
    )
    assert isinstance(current, OrbitCurrentReport)
    assert current.samples[0].visible is True
    assert current.samples[0].stale is False


def _sky_report(
    *, snapshot_id: int = 42, page: int = 0, total: int = 1, norad_id: int = 25544,
    norad_ids: tuple[int, ...] | None = None,
    request_id: int = 7,
) -> OrbitSkyReport:
    ids = (norad_id,) if norad_ids is None else norad_ids
    fixed = struct.pack(
        "<IIQHHB6fbBIB",
        snapshot_id,
        4,
        1723939200123,
        total,
        page,
        len(ids),
        70.0,
        60.0,
        1.0,
        2.0,
        3.0,
        4.0,
        -1,
        0,
        25544,
        0,
    )
    items = b"".join(
        struct.pack(
            "<I9fB",
            item_id,
            1.0,
            2.0,
            400000.0,
            90.0,
            45.0,
            700000.0,
            120.0,
            30.0,
            2.5,
            30 if item_id == 25544 else 14,
        )
        for item_id in ids
    )
    report = decode_orbit_report(
        _header(OrbitOperation.SKY_SNAPSHOT, request_id=request_id) + fixed + items
    )
    assert isinstance(report, OrbitSkyReport)
    return report


def test_decode_array_sky_snapshot_contract():
    report = _sky_report()

    assert report.snapshot_id == 42
    assert report.hard_offaxis_limit_deg == pytest.approx(70.0)
    assert report.azimuth_direction == -1
    assert report.samples[0].array_azimuth_deg == pytest.approx(120.0)
    assert report.samples[0].in_hard_envelope
    assert report.samples[0].active_target


def test_store_replaces_array_sky_only_after_complete_snapshot():
    store = OrbitStore()
    first = _sky_report(snapshot_id=50, page=0, total=17, norad_ids=tuple(range(1, 17)))
    second = _sky_report(snapshot_id=50, page=1, total=17, norad_id=17)

    store.feed(first)
    assert store.sky_snapshot() is None
    store.feed(second)
    assert store.sky_snapshot() is not None
    assert [item.norad_id for item in store.sky_samples()] == list(range(1, 18))
    assert len(store.sky_trail(1)) == 1

    store.feed(_sky_report(snapshot_id=49, page=0, total=1, norad_id=3))
    assert [item.norad_id for item in store.sky_samples()] == list(range(1, 18))


def test_live_view_serializes_shared_sky_pages_for_all_consumers(monkeypatch):
    app = QApplication.instance() or QApplication([])
    view = LiveView(Settings())
    sent = []
    monkeypatch.setattr(
        view,
        "_send_control_frame",
        lambda frame, **_kwargs: sent.append(frame) or True,
    )
    view._is_connected = True
    view._orbit_store.feed(
        OrbitCapabilitiesReport(
            1,
            OrbitOperation.CAPABILITIES,
            OrbitStatus.OK,
            1,
            15,
            128,
            65536,
            86400,
            5,
            4096,
            7.0,
        )
    )
    view._orbit_sky_consumers.add("customer_overview")
    view._orbit_sky_consumers.add("orbit_popup")

    assert view.request_orbit_sky_refresh()
    assert not view.request_orbit_sky_refresh()
    assert len(sent) == 1
    first_request_id = struct.unpack_from("<I", sent[0], 8)[0]
    view._orbit_store.feed(
        _sky_report(
            snapshot_id=60,
            page=0,
            total=17,
            norad_ids=tuple(range(1, 17)),
            request_id=first_request_id,
        )
    )
    assert len(sent) == 2
    assert sent[-1][6:18] == bytes.fromhex("010c020000003c0000000100")
    second_request_id = struct.unpack_from("<I", sent[1], 8)[0]
    view._orbit_store.feed(
        _sky_report(snapshot_id=60, page=1, total=17, norad_id=17, request_id=second_request_id)
    )
    assert not view._orbit_sky_request_active
    assert [item.norad_id for item in view._orbit_store.sky_samples()] == list(range(1, 18))
    view.close()
    app.processEvents()


def test_live_view_recovers_a_timed_out_sky_request(monkeypatch):
    app = QApplication.instance() or QApplication([])
    view = LiveView(Settings())
    sent = []
    now = [100.0]
    monkeypatch.setattr(
        view,
        "_send_control_frame",
        lambda frame, **_kwargs: sent.append(frame) or True,
    )
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    view._is_connected = True
    view._orbit_store.feed(
        OrbitCapabilitiesReport(
            1,
            OrbitOperation.CAPABILITIES,
            OrbitStatus.OK,
            1,
            15,
            128,
            65536,
            86400,
            5,
            4096,
            7.0,
        )
    )
    view._orbit_sky_consumers.add("customer_overview")

    assert view.request_orbit_sky_refresh()
    now[0] += 3.1
    assert view.request_orbit_sky_refresh()
    assert len(sent) == 2
    assert view._orbit_sky_request_active
    view.close()
    app.processEvents()


def test_store_keeps_only_twenty_seconds_of_array_sky_trails():
    store = OrbitStore()
    base = _sky_report(snapshot_id=70)
    for snapshot_id, utc_ms in ((70, 100_000), (71, 110_000), (72, 131_000)):
        store.feed(
            OrbitSkyReport(
                base.version,
                base.operation,
                base.status,
                base.request_id,
                snapshot_id,
                base.generation,
                utc_ms,
                base.total_entries,
                base.page,
                base.hard_offaxis_limit_deg,
                base.recommended_offaxis_limit_deg,
                base.mount_yaw_deg,
                base.mount_pitch_deg,
                base.mount_roll_deg,
                base.azimuth_zero_offset_deg,
                base.azimuth_direction,
                base.second_angle_type,
                base.active_target_id,
                base.profile_characterized,
                base.samples,
            )
        )
    assert [point.utc_unix_ms for point in store.sky_trail(25544)] == [131_000]


def test_decode_prediction_sample_pass_and_upload_reports():
    accepted = decode_orbit_report(
        _header(OrbitOperation.PREDICT_SUBMIT)
        + struct.pack("<IIIQIH4fB", 11, 4, 25544, 1723939200123, 3600, 30, 5.0, 31.2, 121.5, 8.0, 1)
    )
    assert isinstance(accepted, OrbitPredictionAccepted)
    assert accepted.assumption_flags == 1
    assert accepted.station_latitude_deg == pytest.approx(31.2)

    samples = decode_orbit_report(
        _header(OrbitOperation.PREDICT_PAGE)
        + struct.pack("<BIHIHB", 0, 11, 0, 4, 1, 1)
        + struct.pack("<Q7fB", 1723939200123, 1.0, 2.0, 400000.0, 90.0, 45.0, 700000.0, 2.5, 3)
    )
    assert isinstance(samples, OrbitPredictionPage)
    assert samples.samples[0].stale and samples.samples[0].visible

    passes = decode_orbit_report(
        _header(OrbitOperation.PREDICT_PAGE)
        + struct.pack("<BIHIHB", 1, 12, 0, 4, 1, 1)
        + struct.pack("<IQQQfB", 25544, 1000, 2000, 1500, 55.0, 1)
    )
    assert isinstance(passes, OrbitPassPage)
    assert passes.passes[0].has_pass

    progress = decode_orbit_report(
        _header(OrbitOperation.UPLOAD_CHUNK, request_id=8) + struct.pack("<I", 768)
    )
    assert isinstance(progress, OrbitUploadProgress)
    assert progress.acknowledged_size == 768
    failure = decode_orbit_report(
        _header(OrbitOperation.UPLOAD_END, request_id=8, status=OrbitStatus.CRC_ERROR)
    )
    assert isinstance(failure, OrbitStatusReport)


def test_receiver_rejects_truncated_orbit_payload_without_losing_next_frame():
    bad = build_frame(CmdType.ORBIT_REPORT, _header(OrbitOperation.CURRENT) + b"\x00")
    good_payload = _header(OrbitOperation.SCAN)
    records = FrameReceiverV2().feed(bad + build_frame(CmdType.ORBIT_REPORT, good_payload))
    assert len(records) == 1
    assert isinstance(records[0], OrbitStatusReport)


def test_store_merges_pages_and_invalidates_prediction_on_generation_change():
    store = OrbitStore()
    accepted = decode_orbit_report(
        _header(OrbitOperation.PREDICT_SUBMIT)
        + struct.pack("<IIIQIH4fB", 11, 4, 25544, 1000, 60, 5, 0.0, 0.0, 0.0, 0.0, 1)
    )
    store.feed(accepted)
    assert store.prediction_job is not None
    for page, norad in ((1, 2), (0, 1)):
        name = f"SAT-{norad}".encode()
        payload = (
            _header(OrbitOperation.CATALOG)
            + struct.pack("<IHHBBBBIII", 4, 2, page, 1, 0, 0, 1, 0, 0, 0)
            + struct.pack("<IIBB", norad, 100, len(name), 1)
            + name
            + b"x"
        )
        store.feed(decode_orbit_report(payload))
    assert [item.norad_id for item in store.catalog_snapshot().entries] == [1, 2]
    store.feed(
        decode_orbit_report(
            _header(OrbitOperation.CATALOG)
            + struct.pack("<IHHBBBBIII", 5, 0, 0, 0, 0, 0, 1, 0, 0, 0)
        )
    )
    assert store.prediction_job is None
    assert store.catalog_snapshot().generation == 5


def test_store_drops_late_catalog_current_and_prediction_generations():
    store = OrbitStore()

    def catalog(generation: int, request_id: int) -> OrbitCatalogReport:
        return decode_orbit_report(
            _header(OrbitOperation.CATALOG, request_id=request_id)
            + struct.pack("<IHHBBBBIII", generation, 0, 0, 0, 0, 0, 1, 0, 0, 0)
        )

    store.feed(catalog(8, 1))
    store.feed(catalog(9, 2))
    store.feed(catalog(8, 1))
    assert store.catalog_snapshot().generation == 9

    stale_current = decode_orbit_report(
        _header(OrbitOperation.CURRENT, request_id=3)
        + struct.pack("<IHHB", 8, 0, 0, 0)
    )
    store.feed(stale_current)
    assert store.current_total == 0

    accepted = decode_orbit_report(
        _header(OrbitOperation.PREDICT_SUBMIT, request_id=4)
        + struct.pack("<IIIQIH4fB", 21, 9, 25544, 1000, 60, 5, 0.0, 0.0, 0.0, 0.0, 1)
    )
    store.feed(accepted)
    wrong_generation_page = decode_orbit_report(
        _header(OrbitOperation.PREDICT_PAGE, request_id=5)
        + struct.pack("<BIHIHB", 0, 21, 0, 8, 1, 0)
    )
    store.feed(wrong_generation_page)
    assert store.prediction_total == 0


def test_popup_stops_refresh_timer_when_hidden(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    sent = []
    counter = iter(range(1, 100))
    widget = OrbitWidget(OrbitStore(), lambda frame: sent.append(frame) or True, counter.__next__, lambda: True)
    widget.show()
    app.processEvents()
    assert widget._refresh_timer.isActive()
    assert sent and sent[0][3] == CmdType.ORBIT_REQUEST
    widget.hide()
    app.processEvents()
    assert not widget._refresh_timer.isActive()


def test_orbit_widget_predict_uses_selected_controls_once(qapplication_session):
    sent: list[bytes] = []
    counter = iter(range(1, 100))
    widget = OrbitWidget(
        OrbitStore(),
        lambda frame: sent.append(frame) or True,
        counter.__next__,
        lambda: True,
    )
    widget._target_combo.addItem("ISS · 25544", 25544)
    widget._target_combo.setCurrentIndex(1)
    widget._horizon.setValue(7200)
    widget._step.setValue(60)
    widget._prediction_min_el.setValue(10.0)

    widget._predict()

    assert sent == [build_orbit_predict(1, 25544, 7200, 60, 10.0)]
    widget.deleteLater()


def test_ufd45_current_reports_selected_source_and_geo_selection():
    for bits, origin in ((2, None), (6, "desktop"), (10, "modem")):
        report = decode_orbit_report(
            _header(OrbitOperation.CURRENT)
            + struct.pack("<IHHB", 4, 1, 0, 1)
            + struct.pack("<IQ7fB", 25544, 1723939200123, 1.0, 2.0, 400000.0, 90.0, 45.0, 700000.0, 2.5, bits)
        )
        assert report.samples[0].visible
        assert report.samples[0].active_source == origin
    assert build_orbit_select(5, 0)[6:16] == bytes.fromhex("01070500000000000000")


def test_orbit_widget_uses_one_scoped_lease_through_matching_upload_acks(qapplication_session, monkeypatch):
    from satellite_debug_tool.core.session import SessionOperationClass

    class Gateway:
        def __init__(self):
            self.active_owner = None
            self.sent = []
            self.contexts = []
            self.admitted = True

        def try_acquire_operation(self, owner, *, purpose):
            if self.active_owner is not None or not self.admitted:
                return False
            self.active_owner = owner
            return True

        def update_operation_context(self, owner, *, request_id, target_facts):
            assert owner is self.active_owner
            self.contexts.append((request_id, dict(target_facts)))
            return True

        def send(self, frame, *, operation):
            assert self.active_owner is not None
            assert operation is SessionOperationClass.MUTATING
            self.sent.append(frame)
            return True

        def release_operation(self, owner):
            assert owner is self.active_owner
            self.active_owner = None
            return True

    view = LiveView(Settings())
    gateway = Gateway()
    reads = []
    monkeypatch.setattr(view, "new_operation_gateway", lambda: gateway)
    monkeypatch.setattr(view, "_send_control_frame", lambda frame, *, operation: reads.append(operation) or True)
    view._is_connected = True
    store = view.orbit_store()
    store.feed(OrbitCapabilitiesReport(1, OrbitOperation.CAPABILITIES, OrbitStatus.OK, 1, 7, 32, 65536, 86400, 5, 4096, 7.0))
    widget = OrbitWidget(
        store, view._send_orbit_query, view.next_product_request_id, view.is_connected,
        send_mutation=view._send_orbit_mutation, select_target=view.select_orbit_tracking_target,
    )
    view.orbit_mutation_timeout.connect(widget.on_mutation_timeout)
    widget.request_catalog()
    assert reads == [SessionOperationClass.READ_ONLY_QUERY]

    gateway.admitted = False
    assert not view.select_orbit_tracking_target(25544)
    assert not gateway.sent
    gateway.admitted = True
    data = b"a" * 900
    widget._start_upload(data)
    request = widget._upload_request_id
    assert gateway.contexts[-1][0] == request
    assert gateway.contexts[-1][1]["size"] == 900
    assert gateway.active_owner is not None
    assert not view.select_orbit_tracking_target(25544)
    assert len(gateway.sent) == 1

    def progress(op, offset):
        store.feed(OrbitUploadProgress(1, op, OrbitStatus.OK, request, offset))

    progress(OrbitOperation.UPLOAD_BEGIN, 0)
    assert len(gateway.sent) == 1
    progress(OrbitOperation.UPLOAD_BEGIN, len(data))
    assert gateway.sent[-1] == build_orbit_upload_chunk(request, 0, data[:768])
    progress(OrbitOperation.UPLOAD_CHUNK, 999)
    assert len(gateway.sent) == 2
    progress(OrbitOperation.UPLOAD_CHUNK, 768)
    assert gateway.sent[-1] == build_orbit_upload_chunk(request, 768, data[768:])
    progress(OrbitOperation.UPLOAD_CHUNK, 900)
    assert gateway.sent[-1] == build_orbit_upload_end(request)
    store.feed(OrbitStatusReport(1, OrbitOperation.UPLOAD_END, OrbitStatus.OK, request - 1))
    assert gateway.active_owner is not None
    store.feed(OrbitStatusReport(1, OrbitOperation.UPLOAD_END, OrbitStatus.OK, request))
    assert gateway.active_owner is None
    assert widget._upload_data is None

    widget._start_upload(data)
    view._on_orbit_mutation_timeout()
    assert gateway.sent[-1][7] == OrbitOperation.UPLOAD_ABORT
    assert gateway.active_owner is None and widget._upload_data is None

    assert view.select_orbit_tracking_target(25544)
    store.clear()
    assert gateway.active_owner is None
    widget.deleteLater()
    view.close()


def test_engineering_session_keeps_all_channels_in_ufd45_data_report(qapplication_session):
    from satellite_debug_tool.core.protocol import ChannelSample, DataReport
    from satellite_debug_tool.core.session import DeviceSessionCore

    session = DeviceSessionCore()
    session.apply_records((DataReport(100, [ChannelSample(i, float(i)) for i in range(31)]),))
    assert len(session.data_store.get_all_channels()) == 31
    assert session.data_store.get_channel_by_id(30).get_values()[-1] == 30


def test_ufd45_predict_uses_first_catalog_satellite_and_rejects_empty_catalog(qapplication_session):
    from satellite_debug_tool.core.protocol import OrbitCatalogEntry

    sent: list[bytes] = []
    store = OrbitStore()
    counter = iter(range(1, 100))
    widget = OrbitWidget(
        store, lambda frame: sent.append(frame) or True, counter.__next__, lambda: True,
        geo_supported=lambda: True,
    )
    assert widget._target_combo.count() == 0
    assert not widget._predict_btn.isEnabled()
    widget._predict()
    assert not sent

    store.feed(OrbitCatalogReport(
        1, OrbitOperation.CATALOG, OrbitStatus.OK, 6, 1, 1, 0, False, False, True, 0, 0, 0,
        (OrbitCatalogEntry(25544, 1723939200, "ISS", "tle.txt"),),
    ))
    assert widget._target_combo.count() == 1
    assert widget._target_combo.currentData() == 25544
    assert widget._predict_btn.isEnabled()
    widget._predict()
    assert sent == [build_orbit_predict(1, 25544, 3600, 30, 0.0)]
    widget.deleteLater()


def _rich_catalog(request_id, generation, total, page, entries):
    rows = b"".join(
        struct.pack("<IQB", entry.norad_id, entry.epoch_us, len(entry.name))
        + entry.name.encode("ascii") + entry.line1.encode("ascii") + entry.line2.encode("ascii")
        for entry in entries
    )
    return decode_orbit_report(
        _header(OrbitOperation.CATALOG_SYNC, request_id)
        + struct.pack("<IHHBBBBIII", generation, total, page, len(entries), 0, 0, 1, 0, 0, 0)
        + rows
    )


def _active_target(request_id, entry, *, source=1):
    return decode_orbit_report(
        _header(OrbitOperation.ACTIVE_TARGET, request_id)
        + struct.pack("<IIQQBBfff", 10, entry.norad_id, entry.epoch_us, 1780000000000,
                      source, 3, 280.0, 12.4, 490000.0)
    )


@pytest.fixture
def seeded_orbits(tmp_path, qapplication_session):
    from types import SimpleNamespace

    from satellite_debug_tool.core.orbit_catalog import OrbitLibrary

    library = OrbitLibrary(path=tmp_path / "orbit.sqlite3", credential_store=SimpleNamespace(load=lambda: None))
    return library


def test_enhanced_orbit_wire_is_bounded_and_preserves_raw_tle(seeded_orbits):
    from satellite_debug_tool.core.protocol import (
        OrbitUploadMode, build_orbit_active_target, build_orbit_catalog_sync, build_orbit_delete,
    )

    def payload(frame):
        return frame[6:6 + int.from_bytes(frame[4:6], "little")]

    entry = seeded_orbits.entries()[0]
    assert payload(build_orbit_catalog_sync(0x10203040, 3)) == bytes.fromhex("010d403020100300")
    assert payload(build_orbit_active_target(0x10203040)) == bytes.fromhex("010e40302010")
    assert payload(build_orbit_delete(0x10203040, 42, (45863, 52224))) == (
        bytes.fromhex("010f40302010") + struct.pack("<IBII", 42, 2, 45863, 52224)
    )
    assert build_orbit_upload_begin(7, 123, 456, OrbitUploadMode.REPLACE) == build_orbit_upload_begin(7, 123, 456)
    for mode in (OrbitUploadMode.UPSERT, OrbitUploadMode.EXISTING_ONLY):
        assert payload(build_orbit_upload_begin(7, 123, 456, mode)) == (
            bytes.fromhex("010807000000") + struct.pack("<IIB", 123, 456, mode)
        )
    with pytest.raises(CodecError):
        build_orbit_delete(7, 42, (45863, 45863))
    with pytest.raises(CodecError, match="invalid page size"):
        _rich_catalog(7, 42, 4, 0, (entry,))

    assert _rich_catalog(7, 42, 1, 0, (entry,)).entries[0].line1 == entry.line1
    assert _rich_catalog(7, 42, 1, 0, (entry,)).entries[0].epoch_unix_us == entry.epoch_us
    active = _active_target(8, entry, source=2)
    assert active.is_tle and active.view_valid and active.norad_id == entry.norad_id and active.source == 2
    stale = decode_orbit_report(_header(OrbitOperation.DELETE, 9, OrbitStatus.STALE_GENERATION))
    assert stale.status == OrbitStatus.STALE_GENERATION


def test_enhanced_catalog_publishes_only_complete_requested_generation(seeded_orbits):
    entries = seeded_orbits.entries()[:4]
    store = OrbitStore()
    store.expect_catalog_page(10, 0)
    store.feed(_rich_catalog(9, 4294967295, 1, 0, entries[:1]))
    assert not store.catalog_snapshot().complete
    store.feed(_rich_catalog(10, 1, 4, 0, entries[:3]))
    assert store.catalog_snapshot().entries == ()
    store.expect_catalog_page(10, 1)
    store.feed(_rich_catalog(10, 2, 4, 1, entries[3:]))
    assert store.catalog_snapshot().entries == ()
    store.expect_catalog_page(11, 0)
    store.feed(_rich_catalog(11, 2, 4, 0, entries[:3]))
    store.expect_catalog_page(11, 1)
    store.feed(_rich_catalog(11, 2, 4, 1, entries[3:]))
    assert store.catalog_snapshot().complete and store.catalog_snapshot().request_id == 11
    assert len(store.catalog_snapshot().entries) == 4

    store.expect_active_target(13)
    store.feed(_active_target(12, entries[0]))
    assert store.active_target is None
    current = _active_target(13, entries[1], source=2)
    store.feed(current)
    store.expect_catalog_page(14, 0)
    store.feed(_rich_catalog(14, 3, 0, 0, ()))
    assert store.active_target is current
    store.clear()
    store.feed(current)
    assert store.active_target is None


def test_enhanced_upload_lost_ack_rechecks_catalog_and_select_uses_fresh_active_target(
    monkeypatch, seeded_orbits,
):
    from types import SimpleNamespace

    from satellite_debug_tool.core.orbit_catalog import encode_tle
    from satellite_debug_tool.core.protocol import OrbitUploadMode
    from satellite_debug_tool.core.session import SessionOperationClass

    sent = []
    read = []
    complete = []
    entry = seeded_orbits.entries()[0]
    scoped_device = SimpleNamespace(endpoint=("192.168.0.2", 4004), immutable_identity_facts=(("uid", "UFD45"),))
    scope = scoped_device, object()
    locked = []

    def acquire(owner, *, purpose):
        if locked:
            return False
        locked.append(owner)
        return True

    def release(owner):
        assert locked.pop() is owner

    def send(frame, *, operation):
        assert locked and operation is SessionOperationClass.MUTATING
        sent.append(frame)
        return True

    gateway = SimpleNamespace(
        try_acquire_operation=acquire, release_operation=release, send=send,
        update_operation_context=lambda *args, **kwargs: True,
    )
    view = LiveView(Settings(), defer_presentation=True)
    view._orbit_library = seeded_orbits
    view._is_connected = True
    monkeypatch.setattr(view, "_orbit_scope", lambda: scope)
    monkeypatch.setattr(view, "new_operation_gateway", lambda: gateway)
    monkeypatch.setattr(view, "_send_orbit_query", lambda frame: read.append(frame) or True)
    view.orbit_catalog_write_finished.connect(complete.append)
    store = view.orbit_store()
    store.feed(OrbitCapabilitiesReport(1, OrbitOperation.CAPABILITIES, OrbitStatus.OK, 1, 23, 32, 8192, 86400, 5, 4096, 7.0))

    def request_id(frame):
        return int.from_bytes(frame[8:12], "little")

    try:
        store.feed(_rich_catalog(request_id(read[-1]), 1, 0, 0, ()))
        assert view.orbit_catalog_write_available()
        assert view.write_orbit_library_entries((entry,), OrbitUploadMode.UPSERT)
        assert sent[-1][7] == OrbitOperation.UPLOAD_BEGIN
        assert sent[-1][20] == OrbitUploadMode.UPSERT
        transaction = request_id(sent[-1])
        size = len(encode_tle((entry,)))
        store.feed(OrbitUploadProgress(1, OrbitOperation.UPLOAD_BEGIN, OrbitStatus.OK, transaction, size))
        assert sent[-1][7] == OrbitOperation.UPLOAD_CHUNK
        store.feed(OrbitUploadProgress(1, OrbitOperation.UPLOAD_CHUNK, OrbitStatus.OK, transaction, size))
        assert sent[-1][7] == OrbitOperation.UPLOAD_END
        assert not view.delete_orbit_catalog_entries(1, (entry.norad_id,))

        # The lost END acknowledgement triggers a read before the firmware commit.
        view._on_orbit_mutation_timeout()
        first = request_id(read[-1])
        store.feed(_rich_catalog(first, 1, 0, 0, ()))
        assert locked and not complete
        view._orbit_catalog_tick()
        second = request_id(read[-1])
        assert second != first
        store.feed(_rich_catalog(second, 2, 1, 0, (entry,)))
        assert not locked and complete == [True]

        assert view._request_orbit_active_target()
        previous = request_id(read[-1])
        assert view.select_orbit_tracking_target(entry.norad_id)
        select = request_id(sent[-1])
        store.feed(_active_target(previous, entry))
        assert locked and store.active_target is None
        store.feed(OrbitStatusReport(1, OrbitOperation.SELECT, OrbitStatus.OK, select))
        matching = request_id(read[-1])
        store.feed(_active_target(matching, entry, source=2))
        assert locked and store.active_target.source == 2
        view._orbit_catalog_tick()
        store.feed(_active_target(request_id(read[-1]), entry))
        assert complete == [True, True] and not locked

        assert view.delete_orbit_catalog_entries(2, (entry.norad_id,))
        delete = request_id(sent[-1])
        store.feed(OrbitStatusReport(1, OrbitOperation.DELETE, OrbitStatus.OK, delete))
        fresh = request_id(read[-1])
        store.feed(_rich_catalog(second, 3, 0, 0, ()))
        assert locked
        store.feed(_rich_catalog(fresh, 3, 0, 0, ()))
        assert not locked and complete == [True, True, True]
        assert store.active_target.norad_id == entry.norad_id

        assert view.write_orbit_library_entries((entry,), OrbitUploadMode.UPSERT)
        store.clear()
        assert not locked and view._orbit_device_key is None
        store.feed(_rich_catalog(fresh, 99, 0, 0, ()))
        assert not store.catalog_snapshot().complete
    finally:
        view.shutdown()
        view.close()


def test_orbit_local_paste_and_view_are_available_offline(seeded_orbits, qapplication_session):
    from satellite_debug_tool.core.orbit_catalog import encode_tle

    entries = seeded_orbits.entries()
    sent = []
    widget = OrbitWidget(OrbitStore(), sent.append, lambda: 1, lambda: False, library=seeded_orbits)
    widget.show()
    qapplication_session.processEvents()
    try:
        assert widget._tabs.currentWidget() is widget._local_tab
        assert widget._paste_btn.isEnabled() and widget._import_btn.isEnabled()
        widget._local_table.selectRow(0)
        assert widget._view_local_tle_btn.isEnabled()
        assert not widget._send_local_btn.isEnabled()
        widget._accept_local_text(encode_tle(entries[:1]).decode("ascii"), single=True)
        assert widget._local_table.rowCount() == len(entries)
        assert sent == []
    finally:
        widget.close()


def test_orbit_chinasat_26_display_resolves_catalog_aliases(seeded_orbits, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from satellite_debug_tool.core.orbit_catalog import OrbitLibrary, encode_tle

    entry = next(entry for entry in seeded_orbits.entries() if entry.norad_id == 55686)
    cached = replace(entry, name="ZHONGXING26")
    seed_path = tmp_path / "older_seed.tle"
    seed_path.write_bytes(encode_tle((cached,)))
    library = OrbitLibrary(path=tmp_path / "older_cache.sqlite3", seed_path=seed_path,
                           credential_store=SimpleNamespace(load=lambda: None))
    store = OrbitStore()
    widget = OrbitWidget(store, lambda _frame: True, lambda: 1, lambda: True, library=library)
    try:
        store.expect_catalog_page(7, 0)
        store.feed(_rich_catalog(7, 1, 1, 0, (replace(entry, name="ZHONGXING-26"),)))
        assert widget._local_table.item(0, 1).text() == "CHINASAT-26"
        assert widget._catalog_table.item(0, 1).text() == "CHINASAT-26"
        index = widget._target_combo.findData(55686)
        assert widget._target_combo.itemText(index) == "CHINASAT-26 · 55686"
        assert store.catalog_snapshot().entries[0].line1 == entry.line1
    finally:
        widget.close()
