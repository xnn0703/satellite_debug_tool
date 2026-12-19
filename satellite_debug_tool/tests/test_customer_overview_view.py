"""Customer overview rendering tests."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from satellite_debug_tool.core.data import DataStore, GnssStore, OrbitStore, StateStore
from satellite_debug_tool.core.data.gnss_store import GnssFusionSample
from satellite_debug_tool.core.external_power_monitor import (
    ExternalPowerSample,
    ExternalPowerStore,
)
from satellite_debug_tool.core.production.power_supply import PowerIdentity
from satellite_debug_tool.core.product import (
    Availability,
    CustomerRecordingState,
    ProductServiceStore,
    ProductValue,
)
from satellite_debug_tool.core.profile import ProfileStore
from satellite_debug_tool.core.protocol import (
    ChannelDefEntry,
    ChannelSample,
    DataReport,
    GnssSkyReport,
    GnssSkySatellite,
    MetaInfo,
    MonitorFanMetric,
    MonitorFanStatus,
    MonitorTemperatureId,
    MonitorTemperatureSource,
    OrbitOperation,
    OrbitSkyReport,
    OrbitSkySample,
    OrbitStatus,
    ProfileSemanticCapabilityEntry,
    ProfileSemanticsReport,
    SERVICE_CAPABILITY_MANUAL_GEO,
    SERVICE_FEATURE_MANUAL_GEO,
    ServiceIdentity,
    ServiceComponentHealth,
    ServiceComponentValue,
    ServiceCapabilities,
    ServiceDeviceMonitor,
    ServiceLinkDetail,
    ServiceFastState,
    ServiceMonitorFan,
    ServiceMonitorTemperature,
    ServiceRfLockStatus,
    ServiceRxBeamPolarization,
    ServiceSlowState,
    ServiceTxBeamPolarization,
    StateDefEntry,
    StateEnumItem,
    StateReport,
    StateSample,
)
from satellite_debug_tool.ui.customer_overview_view import (
    CustomerOverviewView,
    combined_polarization,
    format_polarization,
    pll_lock_summary,
)
from satellite_debug_tool.i18n import LANGUAGE_EN_US, LANGUAGE_ZH_CN, get_translation_manager, tr


class _LiveDouble(QObject):
    connection_state_changed = Signal(bool)
    profile_ready = Signal(str)
    recording_state_changed = Signal(bool, str)
    customer_recording_state_changed = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.profiles = ProfileStore()
        self.data = DataStore(max_channels=64)
        self.states = StateStore()
        self.gnss = GnssStore()
        self.orbits = OrbitStore()
        self.products = ProductServiceStore()
        self.connected = True
        self.recording = False
        self.customer_state = CustomerRecordingState.IDLE
        self.connect_kwargs = None
        self.sky_consumers: list[tuple[str, bool]] = []
        self.selected_target = 0
        self.clear_display_calls = 0

    def profile_store(self):
        return self.profiles

    def data_store(self):
        return self.data

    def state_store(self):
        return self.states

    def gnss_store(self):
        return self.gnss

    def gnss_fusion_sample(self) -> GnssFusionSample | None:
        return self.gnss.fusion_sample if self.is_device_online() else None

    def product_store(self):
        return self.products

    def orbit_store(self):
        return self.orbits

    def is_connected(self):
        return self.connected

    def is_recording(self):
        return self.recording

    def customer_recording_state(self):
        return self.customer_state

    def connect_udp(self, *_args, **_kwargs):
        self.connect_kwargs = _kwargs
        self.connected = True
        return True

    def disconnect_device(self):
        self.connected = False

    def toggle_recording(self):
        self.recording = not self.recording

    def toggle_customer_recording(self):
        self.customer_state = (
            CustomerRecordingState.IDLE
            if self.customer_state != CustomerRecordingState.IDLE
            else CustomerRecordingState.ACTIVE
        )
        self.customer_recording_state_changed.emit(self.customer_state.value, "")

    def show_gnss_details(self):
        return None

    def show_gnss_fusion_window(self):
        return None

    def is_device_online(self):
        return self.connected

    def set_orbit_sky_consumer(self, name: str, active: bool):
        self.sky_consumers.append((name, active))

    def select_orbit_tracking_target(self, norad_id: int):
        self.selected_target = norad_id
        return True

    def clear_display_data(self) -> None:
        self.clear_display_calls += 1
        self.data.clear()
        self.states.clear()
        self.gnss.clear()
        self.products.clear_history()


class _SettingsDouble:
    _VALUES = {
        "udp.remote_ip": "192.168.1.12",
        "udp.remote_port": 4004,
        "udp.local_port": 45678,
    }

    def get(self, key: str, default=None):
        return self._VALUES.get(key, default)


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _channel(cid: int, name: str):
    return ChannelDefEntry(cid, 1, 0, 0, name, "", -1000.0, 1000.0)


def test_gnss_sky_entry_follows_current_device_report_support(app):
    live = _LiveDouble()
    live.profiles.apply_meta(MetaInfo(2, "0.0.33", "ufd45", "UFD45-1"))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        view.refresh()
        assert view._gnss_btn.isHidden()
        assert view._gnss_data_btn.isHidden()

        live.profiles.apply_meta(MetaInfo(2, "0.0.131", "afd01d", "AFD01D-1"))
        view.refresh()
        assert view._gnss_btn.isHidden()

        live.profiles.apply_profile_semantics("afd01d", ProfileSemanticsReport(
            table_ver=1,
            capabilities=[ProfileSemanticCapabilityEntry("gnss_sky_report", True)],
        ))
        view.refresh()
        assert not view._gnss_btn.isHidden()
        assert not view._gnss_btn.isEnabled()

        live.profiles.apply_profile_semantics("afd01d", ProfileSemanticsReport(table_ver=2))
        live.gnss.update_sky(GnssSkyReport(
            version=1, timestamp=100, talker="GP", total_visible=1, flags=0,
            satellites=[GnssSkySatellite(11, 40, 83, 38, 7)],
        ))
        view.refresh()
        assert not view._gnss_btn.isHidden()
        assert view._gnss_btn.isEnabled()

        live.gnss.clear()
        live.profiles.apply_meta(MetaInfo(2, "0.0.33", "ufd45", "UFD45-1"))
        view.refresh()
        assert view._gnss_btn.isHidden()
        assert view._gnss_data_btn.isHidden()
    finally:
        view.close()


def test_pending_telemetry_uses_neutral_status_color(app):
    """待确认表示尚无遥测证据，告警由有效异常或明确的回读缺失触发。"""
    live = _LiveDouble()
    live.connected = False
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        view.refresh()
        for key in ("tracking", "lock", "navigation", "tx"):
            assert view._status_values[key].property("status") == "neutral"
    finally:
        view.deleteLater()


def test_customer_overview_renders_afd01_values_and_empty_components(app, monkeypatch):
    live = _LiveDouble()
    live.profiles.apply_meta(MetaInfo(2, "0.0.130", "afd01", "AFD01-0001"))
    live.profiles.apply_channel_define("afd01", 1, [
        _channel(0, "roll"), _channel(1, "pitch"), _channel(2, "yaw"),
        _channel(3, "ant_az"), _channel(4, "ant_el"), _channel(8, "snr"),
        _channel(20, "gps_lat"), _channel(21, "gps_lon"), _channel(22, "gps_alt"),
    ])
    live.profiles.apply_state_define("afd01", 1, [
        StateDefEntry(0, 1, 0, "TRACE_MODE", [StateEnumItem(3, 0, "LOCK")]),
        StateDefEntry(1, 0, 0, "LOCK_FLAG", []),
    ])
    monkeypatch.setattr("satellite_debug_tool.core.data.data_store.time.monotonic", lambda: 10.0)
    monkeypatch.setattr("satellite_debug_tool.core.data.state_store.time.monotonic", lambda: 10.0)
    live.data.update(DataReport(500, [
        ChannelSample(0, 1.0), ChannelSample(1, 2.0), ChannelSample(2, 3.0),
        ChannelSample(3, 120.0), ChannelSample(4, 35.0), ChannelSample(8, 18.5),
        ChannelSample(20, 31.8), ChannelSample(21, 118.8), ChannelSample(22, 12.0),
    ]))
    live.states.update("afd01", StateReport(500, [StateSample(0, 3), StateSample(1, 1)]))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    monkeypatch.setattr("satellite_debug_tool.core.product.legacy_v2.time.monotonic", lambda: 10.5)
    view.refresh()

    assert "afd01" in view._identity_label.text()
    assert "AFD01-0001" in view._identity_label.text()
    assert tuple(view._data_values) == (
        "longitude", "latitude", "altitude", "rx_rf",
        "tx_rf", "rx_lo", "tx_lo", "satellite",
    )
    assert view._snr_readout.value.text() == "18.50 dB"
    assert "118.800" in view._data_values["longitude"].text()
    assert "LOCK" not in view._status_values["tracking"].text()
    assert view._component_details["converter"].text() == (
        f"— · — · — · {tr('Not supported')}"
    )
    assert set(view._component_widgets) == {
        "converter",
        "tx_array",
        "rx_array",
        "external_power",
    }


def test_customer_overview_renders_shared_external_power_and_uses_presenter(app) -> None:
    live = _LiveDouble()
    store = ExternalPowerStore()
    anchors: list[object] = []
    view = CustomerOverviewView(
        live,
        _SettingsDouble(),
        enable_3d=False,
        external_power_store=store,
        external_power_presenter=anchors.append,
    )
    store.apply_sample(
        ExternalPowerSample(
            host_timestamp_ns=1_800_000_000_000_000_000,
            monotonic_ns=1,
            connection_generation=1,
            identity=PowerIdentity(
                "GW-INSTEK", "PSW 80-27", "PSW1234", "1.70", "raw"
            ),
            voltage_v=12.04,
            current_a=1.25,
            power_w=15.05,
            output_enabled=True,
            operation_condition=1,
            questionable_condition=0,
            protection_tripped=False,
        )
    )

    view.refresh()
    view._component_widgets["external_power"].click()

    assert view._component_details["external_power"].text() == (
        f"{tr('Online')} · 12.04 V · 1.250 A · 15.05 W"
    )
    assert anchors == [view._component_widgets["external_power"]]


def test_customer_overview_overlays_array_sky_and_converts_native_beam(app) -> None:
    live = _LiveDouble()
    live.products.feed(
        ServiceFastState(
            1,
            100,
            (1 << 9) | (1 << 10),
            0,
            0,
            False,
            0,
            0,
            False,
            0.0,
            0.0,
            0.0,
            244.0,
            60.0,
            0.0,
        )
    )
    sample = OrbitSkySample(
        25544,
        1.0,
        2.0,
        400000.0,
        90.0,
        45.0,
        700000.0,
        120.0,
        30.0,
        2.5,
        False,
        True,
        True,
        True,
        True,
    )
    live.orbits.feed(
        OrbitSkyReport(
            1,
            OrbitOperation.SKY_SNAPSHOT,
            OrbitStatus.OK,
            7,
            42,
            4,
            1723939200123,
            1,
            0,
            70.0,
            60.0,
            1.0,
            2.0,
            3.0,
            4.0,
            -1,
            1,
            25544,
            False,
            (sample,),
        )
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    assert view._beam_polar._azimuth_deg == pytest.approx(120.0)
    assert view._beam_polar._off_axis_deg == pytest.approx(30.0)
    assert view._beam_polar.satellites()[0].active_target


def test_customer_overview_requests_sky_only_while_active_and_confirms_selection(
    app, monkeypatch
) -> None:
    live = _LiveDouble()
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.activate_view()
    assert live.sky_consumers[-1] == ("customer_overview", True)
    assert view._timer.isActive()

    monkeypatch.setattr(
        "satellite_debug_tool.ui.customer_overview_view.QMessageBox.question",
        lambda *_args, **_kwargs: QMessageBox.Yes,
    )
    view._on_satellite_clicked(25544)
    assert live.selected_target == 25544

    view.deactivate_view()
    assert live.sky_consumers[-1] == ("customer_overview", False)
    assert not view._timer.isActive()


def test_customer_connection_does_not_enable_engineering_debug(app) -> None:
    live = _LiveDouble()
    live.connected = False
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view._toggle_connection()

    assert live.connect_kwargs == {"auto_debug": False}


def test_customer_overview_clear_button_delegates_to_fixed_live_session(app) -> None:
    first = _LiveDouble()
    second = _LiveDouble()
    first_view = CustomerOverviewView(first, _SettingsDouble(), enable_3d=False)
    second_view = CustomerOverviewView(second, _SettingsDouble(), enable_3d=False)

    assert first_view._clear_btn.icon().isNull() is False
    assert first_view._clear_btn.toolTip()
    first_view._clear_btn.click()

    assert first.clear_display_calls == 1
    assert second.clear_display_calls == 0
    assert first.connected is True
    assert first.recording is False


def test_customer_overview_hides_live_clear_button_in_playback(app) -> None:
    view = CustomerOverviewView(
        _LiveDouble(),
        _SettingsDouble(),
        enable_3d=False,
        playback_mode=True,
    )

    assert view._clear_btn.isHidden()


@pytest.mark.parametrize(
    ("model", "serial", "expected_model"),
    [
        ("AFD01A", "AFD01A-T-202609N001", "AFD01A-T"),
        ("AFD01B2", "AFD01B2-T-202609N001", "AFD01B2-T"),
        ("AFD01C", "AFD01C-T-202609N001", "AFD01C-T"),
        ("AFD01D", "AFD01D-T-202609N001", "AFD01D-T"),
        ("AFD01C", "AFD01C-202609N001", "AFD01C"),
        ("AFD01C", "", "AFD01C"),
        ("AFD01C", "AFD01D-T-202609N001", "AFD01C"),
        ("AFD01C", "AFD01C-T-202613N001", "AFD01C"),
        ("AFD01C", "AFD01C-T-202609N000", "AFD01C"),
        ("AFD01C", "AFD01C-T-202609N001-extra", "AFD01C"),
        ("AFD01", "AFD01-T-202609N001", "AFD01"),
    ],
)
def test_product_identity_loads_canonical_cad_and_displays_verified_model(
    app, model: str, serial: str, expected_model: str
) -> None:
    class _AttitudeDouble:
        def __init__(self) -> None:
            self.loaded: list[str] = []

        def try_load_device_model(self, hw_type: str) -> None:
            self.loaded.append(hw_type)

        def update_attitude(self, *_args, **_kwargs) -> None:
            pass

        def update_pointing(self, *_args) -> None:
            pass

    live = _LiveDouble()
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    attitude = _AttitudeDouble()
    view._attitude = attitude
    live.products.feed(
        ServiceIdentity(1, 1, 0x17 if serial else 0x15, model, serial, "0.0.130", "", 8)
    )

    view.refresh()

    assert attitude.loaded == [model.lower()]
    assert view._identity_label.text().startswith(f"{expected_model} | ")
    if serial:
        assert serial in view._identity_label.text()


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (LANGUAGE_ZH_CN, "接收 右旋圆极化 / 发射 左旋圆极化"),
        (LANGUAGE_EN_US, "RX Right circular / TX Left circular"),
    ],
)
def test_customer_overview_shows_independent_rx_tx_polarization(
    app, monkeypatch, language, expected,
) -> None:
    monkeypatch.delenv("SATELLITE_DEBUG_LOCALE", raising=False)
    manager = get_translation_manager()
    original_language = manager.preference
    live = _LiveDouble()
    live.products.feed(
        ServiceIdentity(1, 100, 0x17, "AFD01", "AFD01-0001", "0.0.130", "", 2)
    )
    live.products.feed(
        ServiceSlowState(
            1, 100, (1 << 5) | (1 << 6),
            0.0, 0.0, 0.0, 0.0, 0.0, 3, 2, False,
        )
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    try:
        manager.set_preference(language)
        view.show()
        view.refresh()

        label = view._beam_values["polarization"].value
        assert label.isVisibleTo(view)
        assert view._beam_values["rx_polarization"].isHidden()
        assert view._beam_values["tx_polarization"].isHidden()
        assert label.text() == expected
        for width in (1280, 720):
            view.resize(width, 950)
            app.processEvents()
            content = label.contentsRect()
            flags = label.alignment().value
            if label.wordWrap():
                flags |= Qt.TextFlag.TextWordWrap.value
            text_bounds = label.fontMetrics().boundingRect(content, flags, expected)
            assert text_bounds.width() <= content.width()
            assert label.heightForWidth(label.width()) <= label.height()
    finally:
        view.close()
        manager.set_preference(original_language)


@pytest.mark.parametrize(
    ("code", "angle"),
    [(0, 0), (45, 45), (89, 89), (90, -90), (135, -45), (179, -1), (254, None), (255, None)],
)
def test_ufd45_overview_shows_native_rx_polarization(app, code, angle) -> None:
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "UFD45-0001", "0.0.27", "", 11))
    live.products.feed(
        ServiceSlowState(1, 100, 1 << 5, 0.0, 0.0, 0.0, 0.0, 0.0, 1, 0, False),
        received_monotonic=100.0,
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    rendered = view._beam_values["rx_polarization"]

    view._refresh_data_and_beam(live.products.snapshot(now_monotonic=100.0))
    assert view._beam_values["polarization"].isHidden()
    assert not rendered.isHidden()
    assert not view._beam_values["tx_polarization"].isHidden()
    assert rendered.value.text() == tr("Not supported")

    assert live.products.feed(
        ServiceRxBeamPolarization(1, 101, 0, False, 0), received_monotonic=101.0,
    )
    view._refresh_data_and_beam(live.products.snapshot(now_monotonic=101.0))
    assert rendered.value.text() == tr("Pending")

    assert live.products.feed(
        ServiceRxBeamPolarization(1, 102, 101, True, code), received_monotonic=102.0,
    )
    view._refresh_data_and_beam(live.products.snapshot(now_monotonic=102.0))
    formatted = (
        tr("{angle}° linear", angle=angle)
        if angle is not None
        else format_polarization(2 if code == 254 else 3)
    )
    assert rendered.value.text() == formatted
    assert view._beam_values["tx_polarization"].value.text() == tr("Not supported")
    assert rendered.property("availability") == Availability.VALID.value

    view._refresh_data_and_beam(live.products.snapshot(now_monotonic=120.0))
    assert rendered.value.text() == formatted
    assert not rendered.quality.isHidden()
    assert rendered.property("availability") == Availability.STALE.value


def test_ufd45_overview_shows_tx_polarization_and_rx_waiting_independently(app) -> None:
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "UFD45-0001", "0.0.28", "", 11))
    live.products.feed(ServiceRxBeamPolarization(1, 101, 0, False, 0), received_monotonic=100.0)
    live.products.feed(ServiceTxBeamPolarization(1, 101, 0, False, 0), received_monotonic=100.0)
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    rx = view._beam_values["rx_polarization"]
    tx = view._beam_values["tx_polarization"]

    view._refresh_data_and_beam(live.products.snapshot(now_monotonic=100.0))
    assert rx.title.text() == tr("RX polarization")
    assert tx.title.text() == tr("TX polarization")
    assert rx.value.text() == tx.value.text() == tr("Pending")

    options = (
        (0, tr("{angle}° linear", angle=0)),
        (179, tr("{angle}° linear", angle=-1)),
        (254, format_polarization(2)),
        (255, format_polarization(3)),
    )
    for index, (code, expected) in enumerate(options, start=1):
        now = 100.0 + index / 10.0
        assert live.products.feed(ServiceTxBeamPolarization(1, 101 + index, 100 + index, True, code), received_monotonic=now)
        view._refresh_data_and_beam(live.products.snapshot(now_monotonic=now))
        assert rx.value.text() == tr("Pending")
        assert tx.value.text() == expected


def test_ufd45_overview_renders_navigation_independently_of_product_heading(app) -> None:
    class _AttitudeDouble:
        def update_attitude(self, roll, pitch, yaw, *_channels, **_kwargs):
            self.pose = (roll, pitch, yaw)

        def update_kudp_pointing(self, _current, _trail):
            pass

    live = _LiveDouble()
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    attitude = _AttitudeDouble()
    view._attitude = attitude
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "UFD45-0001", "0.0.28", "", 11))
    live.products.feed(
        ServiceFastState(1, 101, 0x1C8, 0, 3, True, 2, 2, False, -0.5, -2.0, 156.25, 0.0, 0.0, 0.0),
        received_monotonic=101.0,
    )
    snapshot = live.products.snapshot(now_monotonic=101.0)
    view._refresh_status(snapshot)
    view._refresh_model(snapshot)
    navigation = view._status_values["navigation"]
    assert navigation.text() == f"{tr('Navigation')}: {tr('Aligning')}"
    assert navigation.property("status") == "warn"
    assert attitude.pose == (-0.5, -2.0, 156.25)

    live.products.feed(
        ServiceFastState(1, 102, 0x1C8, 0, 3, True, 2, 2, False, -0.5, -2.0, 0.0, 0.0, 0.0, 0.0),
        received_monotonic=102.0,
    )
    view._refresh_model(live.products.snapshot(now_monotonic=102.0))
    assert attitude.pose == (-0.5, -2.0, 0.0)

    live.products.feed(
        ServiceFastState(1, 103, 0xC8, 0, 3, True, 2, 2, False, -0.5, -2.0, 0.0, 0.0, 0.0, 0.0),
        received_monotonic=103.0,
    )
    view._refresh_model(live.products.snapshot(now_monotonic=103.0))
    assert attitude.pose == (-0.5, -2.0, None)

    for timestamp, state, label, style in ((104, 3, "Ready", "ok"), (105, 0, "Unavailable", "warn")):
        assert live.products.feed(
            ServiceFastState(1, timestamp, 0x1C8, 0, 3, True, state, 2, False, -0.5, -2.0, 156.25, 0.0, 0.0, 0.0),
            received_monotonic=float(timestamp),
        )
        snapshot = live.products.snapshot(now_monotonic=float(timestamp))
        view._refresh_status(snapshot)
        view._refresh_model(snapshot)
        assert navigation.text() == f"{tr('Navigation')}: {tr(label)}"
        assert navigation.property("status") == style
        assert attitude.pose == (-0.5, -2.0, 156.25)

    view._refresh_status(live.products.snapshot(now_monotonic=106.1))
    stale_navigation = tr("{value} (stale)", value=tr("Unavailable"))
    assert navigation.text() == f"{tr('Navigation')}: {stale_navigation}"


def test_pll_lock_summary_preserves_each_path_and_availability() -> None:
    summary, status = pll_lock_summary(
        ProductValue.valid(True, 10),
        ProductValue.valid(False, 10),
        ProductValue.valid(True, 10),
    )

    assert summary.value is not None
    assert "CLK ✓" in summary.value
    assert "TX ×" in summary.value
    assert "RX ✓" in summary.value
    assert status == "warn"

    unsupported, status = pll_lock_summary(
        ProductValue.unsupported(),
        ProductValue.unsupported(),
        ProductValue.unsupported(),
    )
    assert unsupported.availability == Availability.UNSUPPORTED
    assert status == "neutral"

    stale, status = pll_lock_summary(
        ProductValue.stale(True, 10),
        ProductValue.valid(True, 10),
        ProductValue.valid(True, 10),
    )
    assert stale.availability == Availability.STALE
    assert status == "neutral"


def test_customer_overview_shows_compact_pll_lock_summary(app) -> None:
    live = _LiveDouble()
    live.products.feed(ServiceRfLockStatus(1, 100, 0x07, 0x05))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    assert "CLK ✓" in view._pll_lock_summary.text()
    assert "TX ×" in view._pll_lock_summary.text()
    assert view._pll_lock_summary.property("status") == "warn"
    assert tuple(view._data_values) == (
        "longitude", "latitude", "altitude", "rx_rf",
        "tx_rf", "rx_lo", "tx_lo", "satellite",
    )


def test_ufd45_overview_distinguishes_pending_tx_from_buc_readback(app) -> None:
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "UFD45-0001", "0.0.30", "", 11))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    def refresh(now):
        snapshot = live.products.snapshot(now_monotonic=now)
        view._refresh_data_and_beam(snapshot)
        view._refresh_status(snapshot)

    refresh(100.0)
    assert view._data_values["tx_rf"].property("availability") == Availability.UNSUPPORTED.value
    assert view._data_values["tx_lo"].property("availability") == Availability.UNSUPPORTED.value

    live.products.feed(ServiceCapabilities(
        1, 101, SERVICE_CAPABILITY_MANUAL_GEO,
        0.0, 0.0, 0.0, 0.0, polarization_mask=0,
        feature_flags=SERVICE_FEATURE_MANUAL_GEO, capture_profile_mask=0,
    ), received_monotonic=101.0)
    refresh(101.0)
    assert view._data_values["tx_rf"].text() == f"{tr('TX RF')}: {tr('Pending')}"
    assert view._data_values["tx_lo"].text() == f"{tr('TX LO')}: {tr('Pending')}"
    assert view._status_values["tx"].text() == f"{tr('TX')}: {tr('Pending')}"
    assert view._pll_lock_summary.property("availability") == Availability.UNSUPPORTED.value

    live.products.feed(ServiceRfLockStatus(1, 102, 0, 0), received_monotonic=102.0)
    refresh(102.0)
    assert view._pll_lock_summary.property("availability") == Availability.PENDING.value

    # A fresh BUC readback supports RF and LO while the BUC remains off and unlocked.
    live.products.feed(ServiceSlowState(
        1, 103, (1 << 4) | (1 << 7),
        0.0, 0.0, 0.0, 0.0, 14125.0, 0, 0, False,
    ), received_monotonic=103.0)
    live.products.feed(ServiceLinkDetail(
        1, 103, 1 << 2, False, 0.0, 13050.0, 1, 0.0, 0, "",
    ), received_monotonic=103.0)
    live.products.feed(ServiceRfLockStatus(1, 103, 0x02, 0), received_monotonic=103.0)
    refresh(103.0)
    assert view._data_values["tx_rf"].text() == f"{tr('TX RF')}: 14125.00 MHz"
    assert view._data_values["tx_lo"].text() == f"{tr('TX LO')}: 13050.00 MHz"
    assert view._status_values["tx"].text() == f"{tr('TX')}: {tr('Off')}"
    assert view._pll_lock_summary.text().endswith("CLK — · TX × · RX —")
    assert view._pll_lock_summary.property("status") == "warn"

    live.products.feed(ServiceRfLockStatus(1, 104, 0x02, 0x02), received_monotonic=104.0)
    refresh(104.0)
    assert view._pll_lock_summary.text().endswith("CLK — · TX ✓ · RX —")

    live.products.feed(ServiceSlowState(
        1, 105, 1 << 7, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, False,
    ), received_monotonic=105.0)
    refresh(105.0)
    assert view._data_values["tx_rf"].text() == f"{tr('TX RF')}: {tr('Pending')}"
    assert "13050.00 MHz" in view._data_values["tx_lo"].text()


def test_polarization_formatter_preserves_future_linear_angle() -> None:
    assert "27.2°" in format_polarization(None, linear_angle_deg=27.25)
    same = combined_polarization(ProductValue.valid(2), ProductValue.valid(2))
    assert same.value == format_polarization(2)
    stale = combined_polarization(ProductValue.stale(0), ProductValue.valid(0))
    assert stale.availability == Availability.STALE


def test_customer_overview_splits_compact_state_and_runtime_data(app) -> None:
    view = CustomerOverviewView(_LiveDouble(), _SettingsDouble(), enable_3d=False)

    assert tuple(view._status_values) == (
        "link", "mode", "tracking", "lock", "navigation", "gnss", "tx", "modem"
    )
    assert view._info_layout.count() == 2
    assert view._status_grid.getItemPosition(
        view._status_grid.indexOf(view._status_values["modem"])
    ) == (1, 3, 1, 1)
    assert view._data_grid.getItemPosition(
        view._data_grid.indexOf(view._data_values["satellite"])
    ) == (1, 3, 1, 1)


def test_customer_overview_keeps_tx_state_separate_from_array_health(app) -> None:
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "AFD01", "TX-TEST", "0.0.130", "", 2))
    live.products.feed(
        ServiceFastState(
            1, 100, 1 << 5, 0, 0, False, 0, 0, True,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        )
    )
    unavailable = ServiceComponentValue(0x01, False, 0.0, 0.0, 0)
    live.products.feed(
        ServiceComponentHealth(1, 100, unavailable, unavailable, unavailable)
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    assert tr("On") in view._status_values["tx"].text()
    assert view._status_values["tx"].property("status") == "ok"
    assert tr("Offline") in view._component_details["tx_array"].text()


def test_customer_overview_distinguishes_supported_tx_from_missing_readback(app) -> None:
    live = _LiveDouble()
    live.products.feed(
        ServiceCapabilities(
            1,
            100,
            0x7F,
            19450.0,
            20270.0,
            28050.0,
            30000.0,
            0x0C,
            0x03,
            0x03,
        )
    )
    live.products.feed(
        ServiceFastState(
            1, 100, 0, 0, 0, False, 0, 0, False,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        )
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    assert tr("Device readback unavailable") in view._status_values["tx"].text()
    assert tr("Not supported") not in view._status_values["tx"].text()
    assert view._status_values["tx"].property("status") == "warn"


def test_stale_success_values_render_as_warning(app) -> None:
    live = _LiveDouble()
    live.products.feed(
        ServiceFastState(
            1, 100, (1 << 1) | (1 << 2) | (1 << 3) | (1 << 5),
            0, 3, True, 3, 0, True,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        ),
        received_monotonic=10.0,
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    snapshot = live.products.snapshot(now_monotonic=12.0)
    view._refresh_status(snapshot)

    stale_marker = tr("{value} (stale)", value="VALUE").replace("VALUE", "")
    for key in ("tracking", "lock", "navigation", "tx"):
        assert view._status_values[key].property("status") != "ok"
        assert stale_marker in view._status_values[key].text()


def test_identity_only_keeps_legacy_snr_history(app, monkeypatch) -> None:
    live = _LiveDouble()
    live.profiles.apply_meta(MetaInfo(2, "0.0.130", "afd01", "AFD01-0001"))
    live.profiles.apply_channel_define("afd01", 1, [_channel(8, "snr")])
    monkeypatch.setattr(
        "satellite_debug_tool.core.data.data_store.time.monotonic",
        lambda: 10.0,
    )
    monkeypatch.setattr(
        "satellite_debug_tool.core.product.legacy_v2.time.monotonic",
        lambda: 10.1,
    )
    live.data.update(DataReport(500, [ChannelSample(8, 18.5)]))
    live.products.feed(
        ServiceIdentity(1, 500, 0x17, "AFD01", "AFD01-0001", "0.0.130", "", 2)
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    times, values = view._snr_curve.getData()
    assert times.tolist() == pytest.approx([0.5])
    assert values.tolist() == pytest.approx([18.5])


def test_unknown_attitude_uses_unavailable_state(app) -> None:
    class _AttitudeDouble:
        def __init__(self) -> None:
            self.unavailable = False

        def update_attitude(self, roll, pitch, yaw, *_channels, **_kwargs) -> None:
            self.unavailable = roll is None and pitch is None and yaw is None

        def update_pointing(self, *_args) -> None:
            pass

        def try_load_device_model(self, _hw_type: str) -> None:
            pass

    live = _LiveDouble()
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    attitude = _AttitudeDouble()
    view._attitude = attitude

    view.refresh()

    assert attitude.unavailable


def test_ufd45_overview_keeps_roll_pitch_and_position_without_yaw(app) -> None:
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "UFD45-0001", "0.0.20", "", 9))
    live.products.feed(
        ServiceFastState(1, 100, 0xD8, 1, 0, False, 2, 2, False, 0.2, -1.2, 0.0, 0.0, 0.0, 0.0)
    )
    live.products.feed(
        ServiceSlowState(1, 100, 0x07, 31.864481, 118.820418, 8.96, 0.0, 0.0, 0, 0, False)
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=True)
    assert view._attitude is not None

    view.refresh()

    assert view._attitude._roll_val_lbl.text() == "0.2°"
    assert view._attitude._pitch_val_lbl.text() == "-1.2°"
    assert view._attitude._yaw_val_lbl.text() == "—"
    assert view._attitude._body.visible()
    assert not view._attitude._nose_arrow.visible()
    assert not view._attitude._axes["x"].visible()
    assert not view._attitude._axes["y"].visible()
    assert view._attitude._body_rot is None
    assert not view._attitude._tilt_preview_lbl.isHidden()
    assert "118.820418 °" in view._data_values["longitude"].text()
    assert "31.864481 °" in view._data_values["latitude"].text()
    assert "8.96 m" in view._data_values["altitude"].text()

    live.products.feed(
        ServiceFastState(1, 200, 0x1D8, 1, 0, False, 3, 2, False, 0.2, -1.2, 144.2, 0.0, 0.0, 0.0)
    )
    live.products.feed(
        ServiceSlowState(1, 200, 0x00, 31.864481, 118.820418, 8.96, 0.0, 0.0, 0, 0, False)
    )
    view.refresh()

    assert view._attitude._yaw_val_lbl.text() == "144.2°"
    assert view._attitude._body.visible()
    assert view._attitude._axes["x"].visible()
    assert view._attitude._axes["y"].visible()
    assert view._attitude._body_rot is not None
    assert view._attitude._tilt_preview_lbl.isHidden()
    assert "118.820418" not in view._data_values["longitude"].text()

    live.products.feed(
        ServiceFastState(1, 300, 0x18, 1, 0, False, 2, 2, False, 0.2, -1.2, 0.0, 0.0, 0.0, 0.0)
    )
    view.refresh()

    assert not view._attitude._body.visible()
    assert view._attitude._roll_val_lbl.text() == "—"
    assert view._attitude._pitch_val_lbl.text() == "—"
    assert view._attitude._tilt_preview_lbl.isHidden()


def test_customer_overview_renders_link_detail_and_satellite_modes(app) -> None:
    live = _LiveDouble()
    live.products.feed(
        ServiceLinkDetail(
            1, 100, 0x3F, True, 18250.0, 28050.0, 2, 0.0, 25544, ""
        )
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    assert tr("Online") in view._status_values["modem"].text()
    assert "18250.00 MHz" in view._data_values["rx_lo"].text()
    assert "NORAD 25544" in view._data_values["satellite"].text()

    live.products.feed(
        ServiceLinkDetail(
            1, 200, 0x1F, False, 19250.0, 29050.0, 1, 125.0, 0, ""
        )
    )
    view.refresh()

    assert tr("Offline") in view._status_values["modem"].text()
    assert "GEO 125.00°E" in view._data_values["satellite"].text()


def test_customer_snr_plot_uses_five_minute_device_uptime_axis(app) -> None:
    live = _LiveDouble()
    live.products.feed(
        ServiceIdentity(1, 1_230_000, 0x17, "AFD01", "AFD01-0001", "0.0.130", "", 2)
    )
    for timestamp, snr in ((1_230_000, 10.0), (1_530_000, 12.0)):
        live.products.feed(
            ServiceFastState(
                1, timestamp, 1 << 11, 0, 0, False, 0, 0, False,
                0.0, 0.0, 0.0, 0.0, 0.0, snr,
            )
        )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    times, values = view._snr_curve.getData()
    assert times.tolist() == pytest.approx([1230.0, 1530.0])
    assert values.tolist() == pytest.approx([10.0, 12.0])
    x_range = view._snr_plot.getViewBox().viewRange()[0]
    assert x_range == pytest.approx([1230.0, 1530.0])


def test_customer_snr_plot_keeps_full_window_for_single_sample(app) -> None:
    live = _LiveDouble()
    live.products.feed(
        ServiceIdentity(1, 1_230_000, 0x17, "AFD01", "AFD01-0001", "0.0.130", "", 3)
    )
    live.products.feed(
        ServiceFastState(
            1, 1_230_000, 1 << 11, 0, 0, False, 0, 0, False,
            0.0, 0.0, 0.0, 0.0, 0.0, 12.4,
        )
    )
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    view.refresh()

    x_range = view._snr_plot.getViewBox().viewRange()[0]
    y_range = view._snr_plot.getViewBox().viewRange()[1]
    assert x_range == pytest.approx([930.0, 1230.0])
    assert y_range == pytest.approx([10.4, 14.4])


def test_customer_overview_density_controls_bottom_band_height(app) -> None:
    view = CustomerOverviewView(_LiveDouble(), _SettingsDouble(), enable_3d=False)

    view._apply_density("regular")
    assert view._signal_panel.height() == 240
    assert view._snr_plot.minimumHeight() == 180
    assert view._component_panel.minimumHeight() == 60

    view._apply_density("compact")
    assert view._signal_panel.height() == 175
    assert view._snr_plot.minimumHeight() == 126
    assert view._component_panel.minimumHeight() == 52

    view._apply_density("dense")
    assert view._signal_panel.height() == 122
    assert view._snr_plot.minimumHeight() == 86
    assert view._component_panel.minimumHeight() == 44
    last = view._status_values["modem"]
    index = view._status_grid.indexOf(last)
    assert view._status_grid.getItemPosition(index) == (1, 3, 1, 1)


@pytest.mark.parametrize(
    ("size", "density"),
    [((900, 620), "dense"), ((1140, 770), "compact"), ((1520, 970), "regular")],
)
def test_signal_card_fits_rendered_value_unit_and_quality(app, size, density):
    from satellite_debug_tool.core.protocol import ReceiverSignalMetric, ReceiverSignalQuality, ServiceReceiverSignal

    for model in ("UFD45", "AFD01C"):
        live = _LiveDouble()
        live.products.feed(ServiceIdentity(1, 100, 0x17, model, "", "0.0.32", "", 11))
        view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
        view.resize(*size)
        view.show()
        try:
            if model == "UFD45":
                live.products.feed(ServiceReceiverSignal(
                    1, 1000, 1, ReceiverSignalMetric.DEMOD_POWER, ReceiverSignalQuality.VALID, 5, -120.0,
                ))
                expected = "-120.00 dBm"
            else:
                live.products.feed(ServiceFastState(
                    1, 1000, 1 << 11, 0, 0, False, 0, 0, False,
                    0.0, 0.0, 0.0, 0.0, 0.0, -12.5,
                ))
                expected = "-12.50 dB"
            view.refresh()
            app.processEvents()
            assert view._density == density
            card = view._snr_readout
            assert card.value.text() == expected
            for label in (card.title, card.value):
                assert label.contentsRect().width() >= label.fontMetrics().horizontalAdvance(label.text())
            assert view._snr_plot.width() > card.width()

            if model == "UFD45":
                live.products.feed(ServiceReceiverSignal(
                    1, 1100, 2, ReceiverSignalMetric.DVB_CNR, ReceiverSignalQuality.UNLOCKED, 5, 0.0,
                ))
                view.refresh()
                app.processEvents()
                assert card.value.text() == "-10.00 dB"
                assert card.quality.text() == tr("Signal unlocked")
                for label in (card.value, card.quality):
                    assert label.contentsRect().width() >= label.fontMetrics().horizontalAdvance(label.text())
        finally:
            view.close()
            view.deleteLater()
            app.processEvents()


def test_customer_overview_component_strip_is_last(app) -> None:
    view = CustomerOverviewView(_LiveDouble(), _SettingsDouble(), enable_3d=False)

    assert view._root_layout.indexOf(view._signal_panel) < view._root_layout.indexOf(
        view._component_panel
    )
    assert view._root_layout.indexOf(view._component_panel) == view._root_layout.count() - 1


def test_customer_record_button_renders_active_stopping_and_restoring_states(app) -> None:
    live = _LiveDouble()
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)

    live.customer_state = CustomerRecordingState.ACTIVE
    live.customer_recording_state_changed.emit("active", "/tmp/support.sdb")
    assert view._record_btn.text() == tr("Stop recording")

    live.customer_state = CustomerRecordingState.STOPPING
    live.customer_recording_state_changed.emit("stopping", "/tmp/support.sdb")
    assert view._record_btn.text() == tr("Stopping")
    assert not view._record_btn.isEnabled()

    live.customer_state = CustomerRecordingState.RESTORING
    live.customer_recording_state_changed.emit("restoring", "/tmp/support.sdb")
    assert view._record_btn.text() == tr("Restoring...")
    assert not view._record_btn.isEnabled()


@pytest.mark.parametrize("enable_external_power", [False, True])
@pytest.mark.parametrize("connected", [False, True])
def test_overview_common_panels_are_visible_with_optional_power(
    app, enable_external_power, connected
) -> None:
    live = _LiveDouble()
    live.connected = connected
    view = CustomerOverviewView(
        live, _SettingsDouble(), enable_3d=False,
        enable_external_power=enable_external_power,
    )
    view.resize(1280, 720)
    view.show()
    try:
        view.refresh()
        app.processEvents()
        for panel in (view._signal_panel, view._component_panel):
            assert view._root_layout.indexOf(panel) >= 0
            assert panel.parentWidget() is view
        assert view._signal_panel.isVisibleTo(view)
        assert view.rect().contains(view._signal_panel.geometry())
        assert view._component_panel.isVisibleTo(view) == enable_external_power
        assert view._root_layout.indexOf(view._component_panel) == view._root_layout.count() - 1
        assert view._snr_plot.isVisibleTo(view)
        power_keys = {"external_power"} if enable_external_power else set()
        assert set(view._component_widgets) == power_keys

        live.products.feed(ServiceIdentity(1, 1000, 0x17, "AFD01", "SNR-TEST", "0.0.130", "", 2))
        live.products.feed(ServiceFastState(
            1, 1000, 1 << 11, 0, 0, False, 0, 0, False,
            0.0, 0.0, 0.0, 0.0, 0.0, 18.5,
        ))
        view.refresh()
        assert view._component_panel.isVisibleTo(view)
        assert set(view._component_widgets) == {"converter", "tx_array", "rx_array"} | power_keys
        times, values = view._snr_curve.getData()
        assert times.tolist() == pytest.approx([1.0])
        assert values.tolist() == pytest.approx([18.5])
    finally:
        view.close()
        view.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("enable_external_power", [False, True])
def test_overview_uses_ufd45_monitoring_cards_and_independent_fan_readouts(
    app, monkeypatch, enable_external_power,
) -> None:
    monkeypatch.setattr("satellite_debug_tool.core.product.service_store.time.monotonic", lambda: 10.0)
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 1000, 0x17, "UFD45", "UFD-TEST", "0.0.33", "", 11))
    view = CustomerOverviewView(
        live, _SettingsDouble(), enable_3d=False,
        enable_external_power=enable_external_power,
    )
    view.resize(1100, 760)
    view.show()
    manager = get_translation_manager()
    original_language = manager.preference
    try:
        power_keys = {"external_power"} if enable_external_power else set()
        assert set(view._component_widgets) == {"waiting"} | power_keys
        assert view._component_details["waiting"].text() == tr("Waiting for monitoring data")

        temperatures = (
            ServiceMonitorTemperature(MonitorTemperatureId.ACU, MonitorTemperatureSource.SOURCE_PENDING, False, 0, 0.0),
            ServiceMonitorTemperature(MonitorTemperatureId.LNB, MonitorTemperatureSource.SAMPLED, True, 1900, -3.5),
            ServiceMonitorTemperature(MonitorTemperatureId.BUC, MonitorTemperatureSource.SAMPLED, False, 0, 0.0),
            ServiceMonitorTemperature(MonitorTemperatureId.ARRAY, MonitorTemperatureSource.PROTOCOL_PENDING, False, 0, 0.0),
        )
        live.products.feed(ServiceDeviceMonitor(1, 2000, temperatures, (
            ServiceMonitorFan(1, MonitorFanMetric.PWM, MonitorFanStatus.DEFAULT_OUTPUT, False, 0, 0),
            ServiceMonitorFan(2, MonitorFanMetric.PWM, MonitorFanStatus.OUTPUT_ERROR, False, 0, 0),
        )))
        view.refresh()
        app.processEvents()

        assert set(view._component_widgets) == {"acu", "lnb", "buc", "array", "fan_1", "fan_2"} | power_keys
        assert view._component_widgets["lnb"].parentWidget() is view._component_widgets["buc"].parentWidget()
        assert view._component_details["acu"].text() == tr("Temperature source pending")
        assert view._component_details["array"].text() == tr("Protocol support pending")
        assert view._component_details["lnb"].text() == "LNB · -3.5 °C"
        assert view._component_details["buc"].text() == f"BUC · {tr('Pending')}"
        assert view._component_widgets["buc"].property("stale") is False
        assert view._component_details["fan_1"].text() == tr("Default output")
        assert view._component_widgets["fan_1"].property("stale") is False
        assert view._component_details["fan_2"].text() == tr("Output error")

        live.products.feed(ServiceDeviceMonitor(1, 2100, temperatures, (
            ServiceMonitorFan(1, MonitorFanMetric.PWM, MonitorFanStatus.READY, True, 2100, 0),
            ServiceMonitorFan(2, MonitorFanMetric.PWM, MonitorFanStatus.READY, True, 2100, 10000),
        )))
        view.refresh()
        assert view._component_names["fan_1"].text() == f"{tr('Fan {index}', index=1)} · PWM"
        assert view._component_names["fan_2"].text() == f"{tr('Fan {index}', index=2)} · PWM"
        assert view._component_details["fan_1"].text() == "0%"
        assert view._component_details["fan_2"].text() == "100%"

        with monkeypatch.context() as locale_env:
            locale_env.delenv("SATELLITE_DEBUG_LOCALE", raising=False)
            for language in (LANGUAGE_EN_US, LANGUAGE_ZH_CN):
                manager.set_preference(language)
                array_pending = "协议待支持" if language == LANGUAGE_ZH_CN else "Protocol support pending"
                assert view._component_details["array"].text() == array_pending
                for width, height, density in ((1280, 920, "regular"), (1100, 740, "compact"), (790, 620, "dense")):
                    view.resize(width, height)
                    app.processEvents()
                    assert view._density == density
                    assert view.rect().contains(view._component_panel.geometry())
                    if density == "dense":
                        assert view._component_columns < len(view._component_cards)
                    for label in view._component_details.values():
                        assert label.isVisibleTo(view)
                        assert label.height() >= label.heightForWidth(label.width())
                assert view._component_details["lnb"].text().endswith("-3.5 °C")
                assert view._component_details["fan_2"].text() == "100%"

        lnb_anchor = view._component_widgets["lnb"]
        converter_card = lnb_anchor.parentWidget()
        live.products.clear()
        view.refresh()
        assert set(view._component_widgets) == power_keys
        QCoreApplication.sendPostedEvents(converter_card, QEvent.Type.DeferredDelete)
        assert lnb_anchor.isHidden()

        live.products.feed(ServiceIdentity(1, 10, 0x17, "UFD45", "UFD-TEST", "0.0.33", "", 11))
        live.products.feed(ServiceDeviceMonitor(1, 50, (
            ServiceMonitorTemperature(MonitorTemperatureId.LNB, MonitorTemperatureSource.SAMPLED, True, 50, 2.0),
        ), ()))
        view.refresh()
        assert view._component_widgets["lnb"] is lnb_anchor
        assert view._component_details["lnb"].text() == "LNB · 2.0 °C"
    finally:
        manager.set_preference(original_language)
        view.close()


def test_afd01_component_blocks_retain_stale_readings_until_next_report(app, monkeypatch):
    now = [10.0]
    monkeypatch.setattr("satellite_debug_tool.core.product.service_store.time.monotonic", lambda: now[0])
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 1000, 0x17, "AFD01B2", "HEALTH-TEST", "0.0.131", "", 8))
    converter = ServiceComponentValue(0x07, True, 0.0, 12.0, 0)
    array = ServiceComponentValue(0x0F, True, 35.0, 24.0, 0x24)
    live.products.feed(ServiceComponentHealth(1, 2000, converter, array, array))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        keys = ("converter", "tx_array", "rx_array")
        anchors = {key: view._component_widgets[key] for key in keys}
        readouts = {
            "converter": f"0.0 °C · 12.0 V · {tr('Not supported')}",
            "tx_array": "35.0 °C · 24.0 V · 0x24",
            "rx_array": "35.0 °C · 24.0 V · 0x24",
        }
        for key, anchor in anchors.items():
            assert view._component_details[key].text() == f"{tr('Online')} · {readouts[key]}"

        now[0] = 13.0
        temperatures = tuple(
            ServiceMonitorTemperature(channel, MonitorTemperatureSource.LEGACY, False, 0, 0.0)
            for channel in (MonitorTemperatureId.CONVERTER, MonitorTemperatureId.TX_ARRAY, MonitorTemperatureId.RX_ARRAY)
        )
        fan = ServiceMonitorFan(1, MonitorFanMetric.RPM, MonitorFanStatus.READY, True, 5000, 1250)
        live.products.feed(ServiceDeviceMonitor(1, 5000, temperatures, (fan,)))
        view.refresh()
        for key, anchor in anchors.items():
            assert view._component_widgets[key] is anchor
            assert view._component_details[key].text() == f"— · {readouts[key]}"
            assert anchor.property("stale") is True
            assert anchor.isEnabled()
        assert view._component_details["fan_1"].text() == "1250 RPM"
        assert view._component_widgets["fan_1"].property("stale") is False
        assert view._component_widgets["external_power"].property("stale") in (None, False)

        live.products.feed(ServiceComponentHealth(1, 5000, converter, array, array))
        view.refresh()
        for key, anchor in anchors.items():
            assert view._component_widgets[key] is anchor
            assert view._component_details[key].text() == f"{tr('Online')} · {readouts[key]}"
            assert anchor.property("stale") is False
    finally:
        view.close()


def test_ufd45_converter_channels_age_and_recover_independently(app, monkeypatch):
    now = [10.0]
    monkeypatch.setattr("satellite_debug_tool.core.product.service_store.time.monotonic", lambda: now[0])
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 1000, 0x17, "UFD45", "CONVERTER-TEST", "0.0.33", "", 11))
    lnb = ServiceMonitorTemperature(MonitorTemperatureId.LNB, MonitorTemperatureSource.SAMPLED, True, 1900, 0.0)
    buc = ServiceMonitorTemperature(MonitorTemperatureId.BUC, MonitorTemperatureSource.SAMPLED, True, 2000, 7.0)
    live.products.feed(ServiceDeviceMonitor(1, 2000, (lnb, buc), ()))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        lnb_anchor = view._component_widgets["lnb"]
        buc_anchor = view._component_widgets["buc"]
        assert lnb_anchor.parentWidget() is buc_anchor.parentWidget()
        assert view._component_details["lnb"].text() == "LNB · 0.0 °C"

        now[0] = 15.0
        buc = ServiceMonitorTemperature(MonitorTemperatureId.BUC, MonitorTemperatureSource.SAMPLED, True, 7000, 8.0)
        live.products.feed(ServiceDeviceMonitor(1, 7000, (lnb, buc), ()))
        view.refresh()
        assert view._component_details["lnb"].text() == "LNB · 0.0 °C"
        assert lnb_anchor.property("stale") is True
        assert lnb_anchor.isEnabled()
        assert view._component_details["buc"].text() == "BUC · 8.0 °C"
        assert buc_anchor.property("stale") is False
        assert lnb_anchor.parentWidget().property("stale") in (None, False)

        manager = get_translation_manager()
        original_language = manager.preference
        try:
            with monkeypatch.context() as locale_env:
                locale_env.delenv("SATELLITE_DEBUG_LOCALE", raising=False)
                for language in (LANGUAGE_EN_US, LANGUAGE_ZH_CN):
                    manager.set_preference(language)
                    assert view._component_details["lnb"].text() == "LNB · 0.0 °C"
                    assert lnb_anchor.accessibleDescription() == tr("{value} (stale)", value="LNB · 0.0 °C")
        finally:
            manager.set_preference(original_language)

        lnb_invalid = ServiceMonitorTemperature(
            MonitorTemperatureId.LNB, MonitorTemperatureSource.SAMPLED, False, 0, 0.0,
        )
        live.products.feed(ServiceDeviceMonitor(1, 7100, (lnb_invalid, buc), ()))
        view.refresh()
        assert view._component_details["lnb"].text() == "LNB · —"
        assert lnb_anchor.property("stale") is True

        lnb_new = ServiceMonitorTemperature(
            MonitorTemperatureId.LNB, MonitorTemperatureSource.SAMPLED, True, 7200, -2.5,
        )
        live.products.feed(ServiceDeviceMonitor(1, 7200, (lnb_new, buc), ()))
        view.refresh()
        assert view._component_widgets["lnb"] is lnb_anchor
        assert view._component_details["lnb"].text() == "LNB · -2.5 °C"
        assert lnb_anchor.property("stale") is False
        assert buc_anchor.property("stale") is False
    finally:
        view.close()


@pytest.mark.parametrize(("model", "metric", "value", "readout", "second_fan"), [
    ("AFD01A", MonitorFanMetric.PWM, 4375, "43.75%", False),
    ("AFD01B2", MonitorFanMetric.RPM, 1250, "1250 RPM", True),
    ("AFD01C", MonitorFanMetric.RPM, 1250, "1250 RPM", False),
    ("AFD01D", MonitorFanMetric.RPM, 1250, "1250 RPM", False),
])
def test_overview_retains_legacy_afd_temperatures_and_displays_each_fan(
    app, monkeypatch, model, metric, value, readout, second_fan,
) -> None:
    now = [10.0]
    monkeypatch.setattr("satellite_debug_tool.core.product.service_store.time.monotonic", lambda: now[0])
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 1000, 0x17, model, "FAN-TEST", "0.0.131", "", 8))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        legacy = {"converter", "tx_array", "rx_array", "external_power"}
        assert set(view._component_widgets) == legacy
        temperatures = tuple(ServiceMonitorTemperature(
            channel, MonitorTemperatureSource.LEGACY, False, 0, 0.0,
        ) for channel in (MonitorTemperatureId.CONVERTER, MonitorTemperatureId.TX_ARRAY, MonitorTemperatureId.RX_ARRAY))
        fans = [ServiceMonitorFan(1, metric, MonitorFanStatus.READY, True, 1900, value)]
        if second_fan:
            fans.append(ServiceMonitorFan(2, metric, MonitorFanStatus.NO_FEEDBACK, False, 0, 0))
        live.products.feed(ServiceDeviceMonitor(1, 2000, temperatures, tuple(fans)))
        view.refresh()

        expected = legacy | ({"fan_1", "fan_2"} if second_fan else {"fan_1"})
        assert set(view._component_widgets) == expected
        metric_name = "FG" if metric is MonitorFanMetric.RPM else "PWM"
        assert view._component_names["fan_1"].text() == f"{tr('Fan {index}', index=1)} · {metric_name}"
        assert view._component_details["fan_1"].text() == readout
        if second_fan:
            assert view._component_details["fan_2"].text() == tr("No tachometer feedback")
        anchor = view._component_widgets["fan_1"]
        now[0] += 4.0
        view.refresh()
        assert view._component_widgets["fan_1"] is anchor
        assert view._component_details["fan_1"].text() == readout
        assert anchor.property("stale") is True
        if second_fan:
            assert view._component_details["fan_2"].text() == tr("No tachometer feedback")

        fans[0] = ServiceMonitorFan(1, metric, MonitorFanStatus.READY, True, 6000, value)
        live.products.feed(ServiceDeviceMonitor(1, 6000, temperatures, tuple(fans)))
        view.refresh()
        assert view._component_widgets["fan_1"] is anchor
        assert view._component_details["fan_1"].text() == readout
        assert anchor.property("stale") is False
    finally:
        view.close()


def test_ufd45_signal_switches_quantity_and_invalid_states_clear_value(app):
    from satellite_debug_tool.core.protocol import ReceiverSignalMetric, ReceiverSignalQuality, ServiceReceiverSignal

    live = _LiveDouble()
    live.profiles.apply_meta(MetaInfo(2, "0.0.1", "ufd45", "UFD45-0001"))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        metric = ReceiverSignalMetric
        quality = ReceiverSignalQuality
        live.products.feed(ServiceReceiverSignal(1, 1000, 1, metric.DVB_CNR, quality.VALID, 5, 21.5))
        view.refresh()
        assert view._snr_readout.value.text() == "21.50 dB"
        assert list(view._snr_curve.yData) == [21.5]

        live.products.feed(ServiceReceiverSignal(1, 1010, 2, metric.DEMOD_POWER, quality.VALID, 5, -71.5))
        view.refresh()
        assert view._snr_readout.value.text() == "-71.50 dBm"
        assert list(view._snr_curve.yData) == [-71.5]

        statuses = (
            (quality.WAITING, tr("Waiting for signal")),
            (quality.UNLOCKED, tr("Signal unlocked")),
            (quality.OFFLINE, tr("Receiver offline")),
            (quality.STALE, tr("Signal stale")),
        )
        for index, (state, label) in enumerate(statuses):
            live.products.feed(ServiceReceiverSignal(1, 1020 + index, 2, metric.DEMOD_POWER, state, 0xFFFF, 0.0))
            view.refresh()
            assert view._snr_readout.quality.text() == label
            assert "-71.50" not in view._snr_readout.value.text()
            assert "0.00 dBm" not in view._snr_readout.value.text()
    finally:
        view.deleteLater()


@pytest.mark.parametrize("service_protocol", (10, 11))
def test_ufd45_overview_accumulates_3d_commands_and_displays_mode(app, service_protocol):
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "", "0.0.24", "", service_protocol))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=True)
    attitude = view._attitude
    assert attitude is not None

    def report(timestamp, az, off_axis, *, mask=0x6C1, manual=False):
        return live.products.feed(ServiceFastState(
            1, timestamp, mask, int(manual), 0, False, 2, 0, False,
            0.0, 0.0, 0.0, az, off_axis, 0.0,
        ))

    try:
        assert report(100, 180.0, 30.0)
        assert report(200, 180.0, 30.0)
        assert report(300, -90.0, -30.0)
        assert not report(250, 94.0, 50.0)
        view.refresh()
        assert len(attitude._trail_line.pos) == 2
        assert attitude._body_rot is None
        # KuDP φ=180° 指向面板前方，φ=-90° 配合负离轴角指向右方。模型坐标 +Y 指向左方。
        front, right = attitude._trail_line.pos / 4.0
        assert front == pytest.approx((0.5, 0.0, 0.8660254), abs=1e-6)
        assert right == pytest.approx((0.0, -0.5, 0.8660254), abs=1e-6)
        assert attitude._ant_line.pos[-1] == pytest.approx(attitude._trail_line.pos[-1])
        assert not attitude._command_trail_lbl.isHidden()
        assert view._beam_polar.has_beam()
        assert view._beam_legend.isHidden()
        assert view._beam_polar._azimuth_deg == 90.0
        assert view._beam_polar._off_axis_deg == 30.0
        assert view._beam_values["beam_el"].value.text().startswith("-30.00")
        mode_label = "Tracking mode" if service_protocol == 11 else "GEO parameter source"
        auto_label = "Automatic" if service_protocol == 11 else "Baseband"
        assert tr(mode_label) in view._status_values["mode"].text()
        assert tr(auto_label) in view._status_values["mode"].text()
        trail = attitude._trail_line.pos.copy()
        view.refresh()
        assert attitude._trail_line.pos == pytest.approx(trail)

        assert report(400, 1.0, 30.0, mask=0x0C1, manual=True)
        view.refresh()
        assert not view._beam_polar.has_beam()
        assert len(attitude._trail_line.pos) == 0
        assert len(attitude._ant_line.pos) == 0
        assert attitude._command_trail_lbl.isHidden()
        manual_label = "Manual" if service_protocol == 11 else "Manual parameters"
        assert tr(manual_label) in view._status_values["mode"].text()

        assert report(500, 90.0, 22.0, manual=True)
        view.refresh()
        assert view._beam_polar.has_beam()
        assert len(attitude._trail_line.pos) == 0
        assert len(attitude._ant_line.pos) == 2
        assert report(1800, 200.0, 30.0)
        view.refresh()
        assert len(attitude._trail_line.pos) == 0
        live.products.begin_telemetry_epoch()
        view.refresh()
        assert not view._beam_polar.has_beam()
        assert len(attitude._ant_line.pos) == 0
    finally:
        view.deleteLater()


def test_ufd45_dvb_baseline_gaps_and_y_range_follow_visible_window(app):
    import math

    from satellite_debug_tool.core.protocol import ReceiverSignalMetric, ReceiverSignalQuality, ServiceReceiverSignal

    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "", "0.0.22", "", 9))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    quality = ReceiverSignalQuality

    def report(timestamp, state, raw, age):
        live.products.feed(ServiceReceiverSignal(1, timestamp, 1, ReceiverSignalMetric.DVB_CNR, state, age, raw))
        view.refresh()

    try:
        report(25000, quality.UNLOCKED, -10.0, 0xffff)
        assert view._snr_readout.value.text() == "—"
        assert view._snr_readout.quality.text() == tr("Signal unlocked")
        assert view._snr_plot.viewRange()[0] == pytest.approx((0.0, 25.0))
        assert view._snr_curve.yData is None or not view._snr_curve.yData.size

        report(25100, quality.UNLOCKED, 0.0, 5)
        assert view._snr_readout.value.text() == "-10.00 dB"
        assert view._snr_readout.quality.text() == tr("Signal unlocked")
        assert view._snr_plot.viewRange()[1] == pytest.approx((-12.0, -8.0))
        report(25500, quality.VALID, 42.0, 100)
        report(26000, quality.UNLOCKED, -10.0, 10)
        report(26100, quality.UNLOCKED, -10.0, 110)
        assert view._snr_curve.yData.tolist() == [-10.0, 42.0, -10.0]
        assert view._snr_plot.viewRange()[1] == pytest.approx((-15.2, 47.2))

        report(26200, quality.WAITING, 0.0, 0xFFFF)
        assert view._snr_readout.value.text() == "—"
        assert math.isnan(view._snr_curve.yData[-1])
        report(26300, quality.OFFLINE, 0.0, 0xFFFF)
        report(26400, quality.STALE, 0.0, 1100)
        assert view._snr_curve.yData.size == 4

        report(329000, quality.UNLOCKED, -10.0, 5)
        assert view._snr_plot.viewRange()[0] == pytest.approx((29.0, 329.0))
        assert view._snr_plot.viewRange()[1] == pytest.approx((-12.0, -8.0))
        assert view._snr_curve.yData.tolist() == [-10.0]
    finally:
        view.deleteLater()


@pytest.mark.parametrize("model,protocol", [("AFD01C", 8), ("UFD45", 11)])
@pytest.mark.parametrize("language", [LANGUAGE_ZH_CN, LANGUAGE_EN_US])
def test_overview_device_time_uses_reported_zone_and_status(app, monkeypatch, model, protocol, language) -> None:
    from satellite_debug_tool.core.protocol import DeviceTimeState, ServiceDeviceTime, SERVICE_CAPABILITY_DEVICE_TIME
    from satellite_debug_tool.ui.styles import palette

    monkeypatch.delenv("SATELLITE_DEBUG_LOCALE", raising=False)
    manager = get_translation_manager()
    previous = manager.preference
    live = _LiveDouble()
    store = live.products
    store.feed(ServiceIdentity(1, 1, 0x17, model, "SN1", "0.0.139", "", protocol))
    store.feed(ServiceCapabilities(1, 1, SERVICE_CAPABILITY_DEVICE_TIME, 0, 0, 0, 0, 0, 0, 0))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        manager.set_preference(language)
        view.show()
        view.refresh()
        colors = palette(view._theme)
        summary = view._time_summary
        assert tr("Waiting for report") in summary.text()
        assert summary.property("status") == "neutral"
        assert view._state_group_layout.count() == view._data_group_layout.count() == 2
        store.feed(ServiceRfLockStatus(1, 100, 0x07, 0x07))
        for tick, (state, utc, offset, zh, en, color, expected) in enumerate([
            (DeviceTimeState.WAITING, 0, 0, "未授时", "Unsynced", "err", "---"),
            (DeviceTimeState.SYNCHRONIZED, 1797474336, 480, "已授时", "Synced", "ok", "2026-12-17 10:25:36"),
            (DeviceTimeState.SYNCHRONIZED, 1797474336, 0, "已授时", "Synced", "ok", "2026-12-17 02:25:36"),
            (DeviceTimeState.HOLDOVER, 1797474336, -300, "保持走时", "Holdover", "warn", "2026-12-16 21:25:36"),
            (DeviceTimeState.ERROR, 0, 0, "时间异常", "Time sync error", "err", "---"),
            (DeviceTimeState.SYNCHRONIZED, 1798732800, 480, "已授时", "Synced", "ok", "2027-01-01 00:00:00"),
        ], 2):
            assert store.feed(ServiceDeviceTime(1, tick, state, utc, offset))
            view.refresh()
            prefix = f"{zh}：" if language == LANGUAGE_ZH_CN else f"{en}: "
            assert summary.text() == f"● {prefix}{expected}"
            assert summary.property("status") == color
            assert summary.palette().windowText().color().name() == colors[color].lower()
            for width, height in [(720, 640), (1280, 950)]:
                view.resize(width, height)
                app.processEvents()
                title, pll = view._data_group_title, view._pll_lock_summary
                for label in (title, summary, pll):
                    assert label.isVisibleTo(view)
                    assert label.contentsRect().width() >= label.fontMetrics().horizontalAdvance(label.text())
                    assert label.geometry().top() <= summary.geometry().center().y() <= label.geometry().bottom()
                assert title.geometry().right() < summary.x() < summary.geometry().right() < pll.x()
        store.feed(ServiceRfLockStatus(1, 101, 0x07, 0x07))
        assert store.feed(ServiceDeviceTime(1, 10, state, utc, offset), received_monotonic=0)
        view.refresh()
        assert summary.property("availability") == "stale"
        assert summary.palette().windowText().color().name() == colors["text_3"].lower()
        assert expected in summary.text()
        assert pll.property("status") == "ok"
        assert store.feed(ServiceDeviceTime(1, 11, state, utc, offset))
        view.refresh()
        assert summary.property("availability") == "valid"
        assert summary.property("status") == "ok"
        store.feed(ServiceCapabilities(1, 12, 0, 0, 0, 0, 0, 0, 0, 0))
        view.refresh()
        assert tr("Not supported") in summary.text()
        assert summary.property("status") == "neutral"
        store.feed(ServiceIdentity(1, 13, 0x17, "ESA01", "SN2", "0.0.1", "", 6))
        view.refresh()
        assert summary.isHidden()
    finally:
        view.close()
        view.deleteLater()
        manager.set_preference(previous)


def test_narrow_overview_reflows_from_wide_card_and_header_minimums(app) -> None:
    """模拟长模式名和较宽的单卡最小尺寸，宽窗缩小时本轮布局即完成分行。"""
    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "S1", "0.0.47", "", 11))
    temperatures = tuple(
        ServiceMonitorTemperature(key, MonitorTemperatureSource.SOURCE_PENDING, False, 0, 0.0)
        for key in (MonitorTemperatureId.ACU, MonitorTemperatureId.LNB, MonitorTemperatureId.ARRAY)
    )
    live.products.feed(ServiceDeviceMonitor(1, 200, temperatures, tuple(
        ServiceMonitorFan(index, MonitorFanMetric.PWM, MonitorFanStatus.READY, True, 200, 100)
        for index in (1, 2)
    )))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False, enable_external_power=False)
    try:
        view.resize(1440, 920)
        view.show()
        view.refresh()
        view._state_group_title.setMinimumWidth(360)
        view._data_group_title.setMinimumWidth(400)
        assert len(view._component_cards) == 5
        for item in view._component_cards:
            item.setMinimumWidth(194)
        app.processEvents()
        for width in (790, 1440):
            view.resize(width, 920)
            app.processEvents()
            left, right = view._state_group_layout.geometry(), view._data_group_layout.geometry()
            if width == 790:
                assert view.width() == width
                assert left.bottom() < right.top()
                assert view._component_columns == 3
            else:
                assert left.right() < right.left()
                assert view._component_columns == 5
            assert view._data_group_title.width() >= 400
    finally:
        view.close()
        view.deleteLater()


def test_overview_reserves_whole_title_row_and_shrinks_from_tall_panels(app) -> None:
    """同时施加比视口宽的授时标题和较高的上一档内容，检查两种尺寸约束。"""
    from satellite_debug_tool.core.protocol import SERVICE_CAPABILITY_DEVICE_TIME

    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 1, 0x17, "UFD45", "S1", "0.0.47", "", 11))
    live.products.feed(ServiceCapabilities(1, 1, SERVICE_CAPABILITY_DEVICE_TIME, 0, 0, 0, 0, 0, 0, 0))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=False)
    try:
        view.resize(1200, 740)
        view.show()
        view.refresh()
        view._data_group_title.setMinimumWidth(140)
        view._time_summary.setMinimumWidth(319)
        view._pll_lock_summary.setMinimumWidth(310)
        view._state_group_title.setMinimumHeight(110)
        view.refresh()
        app.processEvents()
        view.resize(720, 620)
        app.processEvents()
        assert view._density == "dense"
        assert view._time_summary.width() >= 319
        assert view._time_summary.x() > view._data_group_title.geometry().right()
        assert view._pll_lock_summary.x() > view._time_summary.geometry().right()
        assert view._pll_lock_summary.geometry().right() < view._info_layout.parentWidget().width()
    finally:
        view.close()
        view.deleteLater()
