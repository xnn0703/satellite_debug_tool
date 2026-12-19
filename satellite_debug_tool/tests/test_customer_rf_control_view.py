"""Registered product RF controls require exact ACK and applied readback."""

from __future__ import annotations

from dataclasses import replace
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDoubleSpinBox, QLabel, QPushButton, QSpinBox

from satellite_debug_tool.core.comm import EndpointDatagram, UdpEndpointBroker
from satellite_debug_tool.core.product import ControlMode
from satellite_debug_tool.core.product.service_store import PRODUCT_FAST_STATE_STALE_SECONDS
from satellite_debug_tool.core.product.support_policy import _CUSTOMER_PRODUCT_POLICIES
from satellite_debug_tool.core.profile import ProfileStore
from satellite_debug_tool.i18n import tr
from satellite_debug_tool.core.protocol import (
    CmdType,
    ManualGeoConfig,
    ManualGeoMode,
    MetaInfo,
    SERVICE_CAPABILITY_BEAM_POINTING,
    SERVICE_CAPABILITY_TX_PA,
    BeamWrite,
    ServiceBeamPointing,
    build_service_set_tx_pa,
    SERVICE_CAPABILITY_MANUAL_GEO,
    SERVICE_CAPABILITY_MANUAL_RX_BEAM,
    SERVICE_CAPABILITY_MANUAL_TX_BEAM,
    SERVICE_CAPABILITY_RF_CONTROLS,
    SERVICE_CAPABILITY_RX_ARRAY_SWITCH,
    SERVICE_CAPABILITY_TX_ARRAY_SWITCH,
    SERVICE_FEATURE_MANUAL_GEO,
    ServiceCapabilities,
    ServiceControlOp,
    ServiceControlResponse,
    ServiceFastState,
    ServiceIdentity,
    ServiceManualGeoStatus,
    ServiceResultCode,
    ServiceRfActuation,
    ServiceSlowState,
    build_service_apply_manual_geo,
    build_service_apply_rf,
    build_frame,
    build_service_set_array_enabled,
    build_service_set_control_mode,
    build_service_set_manual_beam,
)
from satellite_debug_tool.core.session import (
    CustomerAttachmentScope,
    DeviceSessionCore,
    EndpointSessionDirectory,
    SessionRecorderKind,
)
from satellite_debug_tool.ui.customer_rf_control_view import CustomerRfControlView


class _LiveDouble(QObject):
    connection_state_changed = Signal(bool)

    def __init__(self, *, hardware_type: str = "afd01") -> None:
        super().__init__()
        self._profiles = ProfileStore()
        self._hardware_type = hardware_type
        self._profiles.apply_meta(MetaInfo(2, "0.0.130", hardware_type, "AFD01-TEST"))
        self._session = DeviceSessionCore(profile_store=self._profiles)
        self._products = self._session.product_store
        self.sent: list[bytes] = []
        self._session.attach_transport(self, self.send_product_frame)

    def profile_store(self):
        return self._profiles

    def product_store(self):
        return self._products

    def session_core(self):
        return self._session

    def customer_service_state(self):
        return self._session.customer_service_state()

    def is_connected(self):
        return True

    def send_product_frame(self, frame: bytes):
        self.sent.append(frame)
        return True


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _seed_service(
    live: _LiveDouble,
    *,
    manual: bool = False,
    service_protocol: int = 2,
    capabilities_valid_mask: int = 0xFF,
    feature_flags: int = 0x03,
) -> None:
    live._products.feed(
        ServiceIdentity(
            1,
            1,
            0x17,
            live._hardware_type.upper(),
            "AFD01-TEST",
            "0.0.130",
            "",
            service_protocol,
        )
    )
    live._products.feed(
        ServiceCapabilities(
            1,
            1,
            capabilities_valid_mask,
            17700.0,
            21200.0,
            27500.0,
            31000.0,
            0x0C,
            feature_flags,
            0x01,
        )
    )
    live._products.feed(
        ServiceFastState(
            1, 1, 0xFFF, 1 if manual else 0, 0, False, 3, 3, False,
            0.0, 0.0, 0.0, 0.0, 0.0, 15.0,
        )
    )
    live._products.feed(
        ServiceSlowState(1, 1, 0xFF, 31.8, 118.8, 10.0, 19798.0, 29798.0, 2, 3, False)
    )


@pytest.fixture
def rf_sample_time(monkeypatch) -> None:
    """同一批模拟回报的编辑和事务断言使用固定时刻，报告过期另由专用用例推进。"""
    from satellite_debug_tool.core.product import service_store
    from satellite_debug_tool.ui import customer_rf_control_view

    received = time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: received)
    monkeypatch.setattr(service_store, "time", clock)
    monkeypatch.setattr(customer_rf_control_view, "time", clock)


def _deliver_readback_timeout(view: CustomerRfControlView, deadline: float, monkeypatch) -> None:
    from satellite_debug_tool.core.product import service_store
    from satellite_debug_tool.ui import customer_rf_control_view

    assert view._readback_expiry.isActive()
    with monkeypatch.context() as clock:
        now = SimpleNamespace(monotonic=lambda: deadline)
        clock.setattr(service_store, "time", now)
        clock.setattr(customer_rf_control_view, "time", now)
        view._readback_expiry.timeout.emit()


def test_manual_controls_wait_for_manual_readback(app) -> None:
    live = _LiveDouble()
    view = CustomerRfControlView(live)
    _seed_service(live, manual=False)
    view.activate_view()

    assert view._auto_btn.isChecked()
    assert view._parameter_title.text() == tr("Pointing parameters")
    assert view._array_title.text() == tr("Array switches")
    assert view._mode_title.text() == tr("Beam pointing")
    assert view._auto_btn.text() == tr("Automatic mode")
    assert view._manual_btn.text() == tr("Manual mode")
    assert not view._rx_freq.isEnabled()
    assert all(not switch.isEnabled() for switch in view._array_switches)
    assert view._manual_geo_band.isHidden()

    view.deactivate_view()
    live._products.feed(
        ServiceFastState(
            1, 2, 0xFFF, 1, 0, False, 3, 3, False,
            0.0, 0.0, 0.0, 0.0, 0.0, 15.0,
        )
    )

    assert view._auto_btn.isChecked()
    assert not view._rx_freq.isEnabled()
    view.activate_view()
    assert view._manual_btn.isChecked()
    assert view._rx_freq.isEnabled()
    assert not view._rx_polar.model().item(0).isEnabled()
    assert not view._rx_polar.model().item(1).isEnabled()
    assert view._rx_polar.model().item(2).isEnabled()
    assert view._rx_polar.model().item(3).isEnabled()


def _type_during_telemetry(
    live: _LiveDouble, field: QDoubleSpinBox | QSpinBox, draft: str, report: ServiceSlowState | ServiceManualGeoStatus,
) -> None:
    assert field.isEnabled()
    field.setFocus()
    field.selectAll()
    original = field.value()
    for index, digit in enumerate(draft, 1):
        QTest.keyClicks(field.lineEdit(), digit)
        assert live.product_store().feed(replace(report, timestamp=report.timestamp + index))
        assert field.cleanText() == draft[:index]
        assert field.lineEdit().cursorPosition() == index
        assert field.value() == original
    assert not live.sent


@pytest.mark.parametrize(
    ("hardware_type", "protocol"),
    [
        (product, version)
        for product, policy in _CUSTOMER_PRODUCT_POLICIES.items()
        if product != "ufd45"
        for version in sorted(policy.supported_service_protocols)
    ],
)
@pytest.mark.parametrize(
    ("field_name", "draft", "rx", "tx"),
    [
        ("_rx_freq", "19800.000", 19800.0, 29956.0),
        ("_tx_freq", "29700.000", 19968.0, 29700.0),
    ],
)
@pytest.mark.usefixtures("rf_sample_time")
def test_frequency_edit_survives_telemetry_until_applied(
    app, hardware_type: str, protocol: int, field_name: str, draft: str, rx: float, tx: float,
) -> None:
    live = _LiveDouble(hardware_type=hardware_type)
    if hardware_type == "esa01":
        if field_name == "_rx_freq":
            draft, rx = "19800.125", 19800.125
        else:
            draft, tx = "29700.625", 29700.625
    direct = protocol == 8
    _seed_service(
        live, service_protocol=protocol, manual=not direct,
        capabilities_valid_mask=0xFF | SERVICE_CAPABILITY_RF_CONTROLS if direct else 0xFF,
    )
    store = live.product_store()
    view = CustomerRfControlView(live)
    view.show()
    view.activate_view()
    try:
        report = ServiceSlowState(1, 2, 0xFF, 31.8, 118.8, 10.0, 19968.0, 29956.0, 3, 2, False)
        assert store.feed(report)
        field = getattr(view, field_name)
        original = field.value()
        _type_during_telemetry(live, field, draft, report)

        changed = replace(report, timestamp=20, rx_frequency_mhz=19969.0, tx_frequency_mhz=29957.0)
        assert store.feed(changed)
        assert "19969.000" in view._rf_readback.text()
        assert "29957.000" in view._rf_readback.text()
        assert field.cleanText() == draft
        assert not live.sent
        # macOS 点击按钮时编辑框可继续持有焦点，直接应用必须读取当前文本。
        view._apply_rf_btn.click()
        request_id = view._pending.request_id
        assert live.sent == [build_service_apply_rf(request_id, rx, tx, 3, 2)]
        store.feed(ServiceControlResponse(1, request_id, ServiceControlOp.APPLY_RF, 0, 0x1E, 0, rx, tx, 3, 2, False))
        assert store.feed(replace(changed, timestamp=21))
        assert view._pending is not None
        assert field.value() == float(draft)
        assert store.feed(replace(report, timestamp=22, rx_frequency_mhz=rx, tx_frequency_mhz=tx))
        assert view._pending is None
        assert store.feed(replace(report, timestamp=23))
        assert field.value() == original
    finally:
        view.close()


@pytest.mark.parametrize("hardware_type", ("afd01c", "ufd45"))
@pytest.mark.usefixtures("rf_sample_time")
def test_apply_preserves_partial_frequency_without_sending_previous_value(app, hardware_type: str) -> None:
    live = _LiveDouble(hardware_type=hardware_type)
    geo = hardware_type == "ufd45"
    _seed_service(
        live, manual=True, service_protocol=11 if geo else 8,
        capabilities_valid_mask=SERVICE_CAPABILITY_MANUAL_GEO | SERVICE_CAPABILITY_RF_CONTROLS if geo else 0xFF,
        feature_flags=SERVICE_FEATURE_MANUAL_GEO if geo else 0x03,
    )
    view = CustomerRfControlView(live)
    view.show()
    view.activate_view()
    try:
        if geo:
            config = ManualGeoConfig(134, 11404500, 9750, 0, ManualGeoMode.DVB, 19000000, 0, 0, 14000000, 12800)
            live.product_store().feed(ServiceManualGeoStatus(1, 2, 4, config, 20, True, True, True, False, True))
        field = view._geo_tx_rf if geo else view._tx_freq
        apply = view._geo_apply if geo else view._apply_rf_btn
        view.activateWindow()
        field.setFocus()
        app.processEvents()
        assert field.hasFocus()
        field.selectAll()
        draft = "14" if geo else "29"
        QTest.keyClicks(field.lineEdit(), draft)
        QTest.mouseClick(apply, Qt.MouseButton.LeftButton)
        assert not live.sent
        assert field.cleanText() == draft
        assert view._transaction_state.text() == tr("Invalid request")
    finally:
        view.close()


@pytest.mark.parametrize("hardware_type", ("afd01", "ufd45"))
def test_pointing_parameters_follow_capability_and_beam_requires_actual_manual_mode(
    app, hardware_type: str, monkeypatch,
) -> None:
    live = _LiveDouble(hardware_type=hardware_type)
    view = CustomerRfControlView(live)
    caps = (
        SERVICE_CAPABILITY_RF_CONTROLS | SERVICE_CAPABILITY_MANUAL_RX_BEAM
        | SERVICE_CAPABILITY_MANUAL_TX_BEAM | SERVICE_CAPABILITY_RX_ARRAY_SWITCH | SERVICE_CAPABILITY_TX_ARRAY_SWITCH
    )
    ufd45 = hardware_type == "ufd45"
    _seed_service(
        live, service_protocol=11 if ufd45 else 8,
        capabilities_valid_mask=caps | (SERVICE_CAPABILITY_MANUAL_GEO if ufd45 else 0xFF),
        feature_flags=SERVICE_FEATURE_MANUAL_GEO if ufd45 else 0x03,
    )
    view.activate_view()
    store = live.product_store()
    auto = ServiceFastState(1, 2, 0xFFF, 0, 0, False, 3, 3, False, 0, 0, 0, 0, 0, 15)
    if ufd45:
        store.feed(ServiceManualGeoStatus(1, 1, 0, None, 0, False, False, False, False))
        view._geo_lon.setValue(134.0)
        view._geo_rf.setValue(11404.5)
        view._geo_symbol.setValue(19000)
    else:
        view._rx_freq.setValue(19800.0)
    apply = view._geo_apply if ufd45 else view._apply_rf_btn

    assert view._auto_btn.isChecked()
    assert apply.isEnabled()
    assert not view._beam_apply.isEnabled()
    assert not view._beam_theta.isEnabled()
    assert not view._beam_phi.isEnabled()
    assert not view._beam_role.isEnabled()
    assert view._beam_theta.minimum() == (-70 if ufd45 else 0)
    assert view._beam_phi.minimum() == (-360 if ufd45 else 0)
    assert all(not switch.isEnabled() for switch in view._array_switches)
    store.feed(ServiceRfActuation(2, 0x03, 0, 0, 0, 0))
    assert all(switch.isEnabled() for switch in view._array_switches)

    apply.click()
    request_id = view._pending.request_id
    op = ServiceControlOp.APPLY_MANUAL_GEO if ufd45 else ServiceControlOp.APPLY_RF
    assert len(live.sent) == 1
    assert live.sent[-1][11] == op
    store.feed(ServiceControlResponse(1, request_id, op, 0, 0 if ufd45 else 0x1E, 0, 0, 0, 0, 0, False))
    assert view._pending is not None
    if ufd45:
        config = ManualGeoConfig(134.0, 11404500, 9750, 0, ManualGeoMode.DVB, 19000000)
        store.feed(ServiceManualGeoStatus(1, 2, request_id, config, 20, True, False, False, False))
    else:
        store.feed(ServiceSlowState(1, 2, 0xFF, 31.8, 118.8, 10.0, 19800.0, 29798.0, 2, 3, False))
    store.feed(auto)
    assert view._pending is None
    assert view._transaction_state.property("result") == "ok"
    assert view._auto_btn.isChecked()
    assert not view._beam_apply.isEnabled()

    view._manual_btn.click()
    request_id = view._pending.request_id
    assert live.sent[-1] == build_service_set_control_mode(request_id, 1)
    store.feed(ServiceControlResponse(1, request_id, ServiceControlOp.SET_CONTROL_MODE, 0, 1, 1, 0, 0, 0, 0, False))
    assert view._auto_btn.isChecked()
    assert not view._beam_apply.isEnabled()
    store.feed(replace(auto, timestamp=3, control_mode=1))
    assert view._manual_btn.isChecked()
    assert view._pending is None
    assert apply.isEnabled()
    assert view._beam_apply.isEnabled()
    assert view._beam_role.model().item(0).isEnabled()
    assert view._beam_role.model().item(1).isEnabled()

    received = view._last_snapshot.operation.control_mode.received_monotonic_s
    assert received is not None
    _deliver_readback_timeout(view, received + PRODUCT_FAST_STATE_STALE_SECONDS, monkeypatch)
    assert not view._manual_btn.isChecked()
    assert not view._beam_apply.isEnabled()
    assert apply.isEnabled()
    view.deactivate_view()


@pytest.mark.parametrize(("hardware_type", "service_protocol"), (("afd01c", 8), ("ufd45", 11)))
@pytest.mark.parametrize("role", (0, 1))
def test_array_switches_use_role_specific_owner_commands(app, hardware_type: str, service_protocol: int, role: int) -> None:
    live = _LiveDouble(hardware_type=hardware_type)
    view = CustomerRfControlView(live)
    _seed_service(
        live,
        service_protocol=service_protocol,
        capabilities_valid_mask=(
            SERVICE_CAPABILITY_RF_CONTROLS | SERVICE_CAPABILITY_RX_ARRAY_SWITCH | SERVICE_CAPABILITY_TX_ARRAY_SWITCH
        ),
    )
    view.activate_view()
    store = live.product_store()
    switch = view._array_switches[role]
    other_switch = view._array_switches[1 - role]
    role_bit = 1 << role
    assert view._array_band.layout().count() == 2
    assert set(view._array_band.findChildren(QPushButton)) == {switch, other_switch}
    assert switch.isCheckable()
    assert not switch.isEnabled()
    switch.click()
    assert not live.sent

    store.feed(ServiceRfActuation(2, role_bit, 0, 0, 0, 0))
    assert switch.isEnabled()
    assert not other_switch.isEnabled()
    assert not switch.isChecked()

    report = ServiceRfActuation(3, 0x03, 0, 0, 0, 0)
    store.feed(report)
    assert [label.text() for label in view._array_band.findChildren(QLabel)] == [
        tr("Array switches"), tr("RX array"), tr("TX array"),
    ]
    assert other_switch.isEnabled()
    switch.click()
    request_id = view._pending.request_id
    operation = ServiceControlOp.SET_ARRAY_ENABLED
    assert live.sent == [build_service_set_array_enabled(request_id, role, True)]
    assert not switch.isChecked()
    assert not switch.isEnabled()
    assert not other_switch.isEnabled()
    store.feed(ServiceControlResponse(1, request_id, operation, 0, 0, 0, 0, 0, 0, 0, False))
    assert view._pending is not None
    assert not switch.isChecked()
    other_request = request_id % 0xFFFFFFFF + 1
    store.feed(replace(report, timestamp=4, request_id=other_request, operation=operation))
    assert view._pending is not None
    assert not switch.isChecked()
    store.feed(replace(report, timestamp=5, request_id=request_id, operation=operation, array_enabled_mask=role_bit))
    assert view._pending is None
    assert view._transaction_state.text() == tr("Command written to array")
    assert switch.isChecked()
    assert not other_switch.isChecked()

    switch.click()
    request_id = view._pending.request_id
    assert live.sent[-1] == build_service_set_array_enabled(request_id, role, False)
    assert switch.isChecked()
    store.feed(ServiceControlResponse(1, request_id, operation, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(replace(
        report, timestamp=6, request_id=request_id, operation=operation, array_enabled_mask=role_bit,
        result_code=ServiceResultCode.INTERNAL_ERROR,
    ))
    assert view._pending is None
    assert view._transaction_state.text() == tr("Device internal error")
    assert switch.isEnabled()
    assert switch.isChecked()

    switch.click()
    request_id = view._pending.request_id
    assert live.sent[-1] == build_service_set_array_enabled(request_id, role, False)
    store.feed(ServiceControlResponse(1, request_id, operation, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(replace(report, timestamp=7, request_id=request_id, operation=operation))
    assert view._pending is None
    assert view._transaction_state.text() == tr("Command written to array")
    assert not switch.isChecked()

    store.feed(replace(report, timestamp=8, array_enabled_mask=role_bit))
    assert switch.isChecked()
    view.deactivate_view()


def test_ufd45_manual_beam_waits_for_correlated_owner_completion(app) -> None:
    live = _LiveDouble(hardware_type="ufd45")
    view = CustomerRfControlView(live)
    _seed_service(
        live, manual=True, service_protocol=11,
        capabilities_valid_mask=SERVICE_CAPABILITY_RF_CONTROLS | SERVICE_CAPABILITY_MANUAL_TX_BEAM,
    )
    view.activate_view()
    store = live.product_store()
    report = ServiceRfActuation(2, 0, 0, 0, 0, 0)
    store.feed(report)
    view._beam_role.setCurrentIndex(view._beam_role.findData(1))
    view._beam_theta.setValue(-32.25)
    view._beam_phi.setValue(-286.5)
    view._beam_apply.click()
    request_id = view._pending.request_id
    operation = ServiceControlOp.SET_MANUAL_BEAM
    assert live.sent[-1] == build_service_set_manual_beam(request_id, 1, -32.25, -286.5)
    store.feed(ServiceControlResponse(1, request_id, operation, 0, 0, 0, 0, 0, 0, 0, False))
    assert view._pending is not None
    store.feed(replace(report, timestamp=3, request_id=request_id, operation=operation))
    assert view._pending is None
    assert view._transaction_state.text() == tr("Command written to array")
    view.deactivate_view()


def test_ufd45_detects_manual_geo_controls_and_reads_back_the_receiver(app) -> None:
    live = _LiveDouble(hardware_type="ufd45")
    view = CustomerRfControlView(live)
    view.activate_view()
    assert view._manual_geo_band.isHidden()

    _seed_service(live, service_protocol=9)
    assert not view._manual_geo_band.isHidden()
    assert not view._mode_band.isHidden()
    assert not view._auto_btn.isEnabled()
    assert not view._manual_btn.isEnabled()
    assert view._legacy_rf_form.isHidden()
    assert not view._geo_apply.isEnabled()

    live._products.feed(
        ServiceCapabilities(
            1, 2, SERVICE_CAPABILITY_MANUAL_GEO, 0, 0, 0, 0, 0, SERVICE_FEATURE_MANUAL_GEO, 0,
        )
    )
    live._products.feed(ServiceManualGeoStatus(1, 2, 0, None, 0, False, False, False, False))
    assert view._mode_title.text() == tr("Beam pointing")
    assert not view._auto_btn.isChecked()
    assert not view._manual_btn.isChecked()
    assert not view._auto_btn.isEnabled()
    assert not view._manual_btn.isEnabled()
    assert not view._geo_apply.isEnabled()
    live._products.feed(ServiceFastState(1, 3, 1, 1, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))
    assert not view._manual_btn.isChecked()
    assert view._geo_apply.isEnabled()
    assert view._geo_search.isHidden()
    assert view._geo_roll.isHidden()
    assert view._geo_tx_section.isHidden()
    view._geo_mode.setCurrentIndex(view._geo_mode.findData(ManualGeoMode.BEACON))
    assert view._geo_symbol.isHidden()
    assert not view._geo_search.isHidden()
    view._geo_mode.setCurrentIndex(view._geo_mode.findData(ManualGeoMode.DETECTOR))
    assert not view._geo_symbol.isHidden()
    assert not view._geo_search.isHidden()
    assert not view._geo_roll.isHidden()

    view._geo_lon.setValue(134)
    view._geo_rf.setValue(11000)
    assert view._geo_symbol.text() == "100 ksym/s"
    view._geo_symbol.setValue(20000.001)
    assert view._geo_symbol.text() == "20000.001 ksym/s"
    assert view._geo_if.text() == tr("Calculated IF {value:.3f} MHz", value=1250)
    view._geo_tx_option.setChecked(True)
    view._geo_tx_modem.setCurrentIndex(view._geo_tx_modem.findData(1))
    assert not view._geo_tx_section.isHidden()
    view._geo_tx_lo.setCurrentIndex(view._geo_tx_lo.findData(13050))
    assert view._geo_tx_rf.minimum() == 14000.0
    assert view._geo_tx_rf.maximum() == 15249.999
    view._geo_tx_lo.setCurrentIndex(view._geo_tx_lo.findData(12800))
    view._geo_apply.click()
    request_id = view._pending.request_id
    config = ManualGeoConfig(
        134, 11000000, 9750, 0, ManualGeoMode.DETECTOR, 20000001, 200, 35, 14000000, 12800, 1,
    )
    assert live.sent[-1] == build_service_apply_manual_geo(request_id, config)
    assert len(live.sent) == 1
    assert not view._geo_apply.isEnabled()

    live._products.feed(
        ServiceControlResponse(1, request_id, ServiceControlOp.APPLY_MANUAL_GEO, 0, 0, 0, 0, 0, 0, 0, False)
    )
    assert view._transaction_state.text() == tr("Command accepted; waiting for applied-value readback")
    live._products.feed(ServiceManualGeoStatus(1, 4, request_id, config, 20, True, True, False, False))
    assert view._transaction_state.text() == tr("Command accepted; waiting for applied-value readback")
    assert tr("Waiting for BUC readback") in view._geo_evidence.text()
    live._products.feed(ServiceManualGeoStatus(1, 5, request_id, config, 20, True, True, False, False, True))
    assert view._transaction_state.text() == tr("Applied values confirmed by device")
    assert tr("Symbol rate {rate} ksym/s", rate="20000.001") in view._geo_readback.text()
    assert tr("RX beam sent") in view._geo_evidence.text()
    assert tr("Waiting for valid signal") in view._geo_evidence.text()
    assert tr("Report period {period} ms", period=20) in view._geo_evidence.text()
    assert tr("BUC settings confirmed") in view._geo_evidence.text()
    assert view._geo_apply.isEnabled()

    live._products.feed(ServiceFastState(1, 6, 1, 0, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))
    assert not view._auto_btn.isChecked()
    assert not view._geo_apply.isEnabled()
    assert not view._manual_geo_band.isHidden()

    live._products.feed(ServiceManualGeoStatus(1, 6, 0, None, 0, False, False, False, False))
    assert view._geo_readback.text() == tr("No active manual GEO target")
    assert view._geo_evidence.text() == ""


def test_ufd45_v10_applies_geo_directly_from_baseband_source(app) -> None:
    live = _LiveDouble(hardware_type="ufd45")
    _seed_service(
        live,
        service_protocol=10,
        capabilities_valid_mask=SERVICE_CAPABILITY_MANUAL_GEO,
        feature_flags=SERVICE_FEATURE_MANUAL_GEO,
    )
    view = CustomerRfControlView(live)
    view.activate_view()
    assert not view._manual_geo_band.isHidden()
    assert not view._auto_btn.isChecked()
    assert view._geo_apply.isEnabled()
    assert view._geo_rf.isEnabled()
    assert view._geo_tx_option.isEnabled()

    live._products.feed(ServiceManualGeoStatus(1, 2, 0, None, 0, False, False, False, False))
    view._geo_lon.setValue(134)
    view._geo_rf.setValue(11404.5)
    view._geo_symbol.setValue(19000)
    view._geo_apply.click()
    request_id = view._pending.request_id
    config = ManualGeoConfig(134, 11404500, 9750, 0, ManualGeoMode.DVB, 19000000, 0, 0)
    assert live.sent == [build_service_apply_manual_geo(request_id, config)]
    assert not view._auto_btn.isChecked()

    live._products.feed(
        ServiceControlResponse(1, request_id, ServiceControlOp.APPLY_MANUAL_GEO, 0, 0, 0, 0, 0, 0, 0, False)
    )
    live._products.feed(ServiceFastState(1, 3, 1, 0, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))
    assert view._pending is not None
    live._products.feed(ServiceManualGeoStatus(1, 3, request_id, config, 20, True, False, False, False))
    assert view._pending is None
    assert view._transaction_state.text() == tr("Applied values confirmed by device")
    assert not view._auto_btn.isChecked()

    live._products.feed(ServiceFastState(1, 4, 1, 1, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))
    assert not view._manual_btn.isChecked()


@pytest.mark.parametrize("protocol", sorted(_CUSTOMER_PRODUCT_POLICIES["ufd45"].supported_service_protocols))
@pytest.mark.parametrize(
    ("field_name", "draft", "expected"),
    [
        ("_geo_lon", "135", {"sat_lon_deg": 135}),
        ("_geo_rf", "11405.5", {"rx_rf_khz": 11405500}),
        ("_geo_symbol", "19500", {"symbol_rate_sps": 19500000}),
        ("_geo_search", "210", {"search_khz": 210}),
        ("_geo_roll", "32", {"roll_percent": 32}),
        ("_geo_tx_rf", "14001", {"tx_rf_khz": 14001000}),
    ],
)
def test_ufd45_geo_telemetry_preserves_uncommitted_number(
    app, protocol: int, field_name: str, draft: str, expected: dict[str, int],
) -> None:
    live = _LiveDouble(hardware_type="ufd45")
    _seed_service(
        live, service_protocol=protocol, manual=protocol == 9,
        capabilities_valid_mask=SERVICE_CAPABILITY_MANUAL_GEO | (SERVICE_CAPABILITY_RF_CONTROLS if protocol == 11 else 0),
        feature_flags=SERVICE_FEATURE_MANUAL_GEO,
    )
    view = CustomerRfControlView(live)
    view.show()
    view.activate_view()
    try:
        store = live.product_store()
        config = ManualGeoConfig(
            134, 11404500, 9750, 0, ManualGeoMode.DETECTOR, 19000000, 200, 35,
            14000000, 12800, 0,
        )
        previous = ServiceManualGeoStatus(1, 2, 4, config, 20, True, True, True, False, True)
        assert store.feed(previous)
        field = getattr(view, field_name)
        original = field.value()
        _type_during_telemetry(live, field, draft, replace(previous, locked=True))
        assert tr("Tracking locked") in view._geo_evidence.text()
        view._geo_apply.click()
        request_id = view._pending.request_id
        target = replace(config, **expected)
        assert live.sent == [build_service_apply_manual_geo(request_id, target)]
        store.feed(ServiceControlResponse(1, request_id, ServiceControlOp.APPLY_MANUAL_GEO, 0, 0, 0, 0, 0, 0, 0, False))
        assert view._pending is not None
        assert store.feed(replace(previous, timestamp=20, request_id=request_id, config=target))
        assert view._pending is None
        assert store.feed(replace(previous, timestamp=21))
        assert field.value() == original
    finally:
        view.close()


@pytest.mark.usefixtures("rf_sample_time")
def test_ufd45_rf_view_applies_new_geo_while_customer_recorder_is_ready(app, monkeypatch) -> None:
    endpoint = ("192.168.1.45", 4004)
    sent: list[bytes] = []
    broker = UdpEndpointBroker(local_port=0)
    monkeypatch.setattr(broker, "start_broker", lambda: True)
    monkeypatch.setattr(broker, "send_to", lambda _endpoint, frame: not sent.append(bytes(frame)))
    directory = EndpointSessionDirectory(broker)
    attachment = directory.acquire_customer_attachment(
        endpoint, "customer-rf", CustomerAttachmentScope(endpoint, 1)
    )
    runtime = attachment.runtime
    meta = bytes([2])
    for value in (b"0.0.130", b"ufd45", b"AFD01-TEST"):
        meta += bytes([len(value)]) + value
    runtime.feed_datagram(EndpointDatagram(endpoint, build_frame(CmdType.META_INFO, meta), 1, 1_000_000_000))
    live = _LiveDouble(hardware_type="ufd45")
    live._session = runtime.core
    live._products = runtime.core.product_store
    _seed_service(
        live, manual=True, service_protocol=11,
        capabilities_valid_mask=(
            SERVICE_CAPABILITY_MANUAL_GEO | SERVICE_CAPABILITY_RF_CONTROLS
            | SERVICE_CAPABILITY_MANUAL_RX_BEAM | SERVICE_CAPABILITY_RX_ARRAY_SWITCH
        ),
        feature_flags=SERVICE_FEATURE_MANUAL_GEO,
    )
    view = CustomerRfControlView(live, operation_gateway_factory=attachment.new_operation_gateway)
    store = live.product_store()
    runtime.feed_decoded_datagram(
        EndpointDatagram(endpoint, b"UFD45 Product identity", 2, 1_010_000_000),
        (ServiceIdentity(1, 1, 0x17, "UFD45", "AFD01-TEST", "0.0.130", "", 11),),
    )
    config = ManualGeoConfig(134, 11404500, 9750, 0, ManualGeoMode.DVB, 19000000, 0, 0)
    assert store.feed(ServiceManualGeoStatus(1, 2, 17, config, 20, True, True, True, True))
    assert store.feed(ServiceRfActuation(2, 0x01, 0x01, 0, 0, 0))
    view.activate_view()
    assert view._geo_apply.isEnabled()
    assert view._auto_btn.isEnabled()
    assert view._beam_apply.isEnabled()
    assert view._array_switches[0].isEnabled()
    recorder = attachment.new_operation_gateway().acquire_recorder(
        object(), kind=SessionRecorderKind.CUSTOMER_RECORDING,
    )
    assert recorder is not None
    try:
        assert not view._geo_apply.isEnabled()
        assert not view._auto_btn.isEnabled()
        assert not view._beam_apply.isEnabled()
        recorder.set_ufd45_rf_ready(True)
        assert view._geo_apply.isEnabled()
        assert view._auto_btn.isEnabled()
        assert view._beam_apply.isEnabled()
        assert not view._array_switches[0].isEnabled()
        view._geo_lon.setValue(135)
        view._geo_apply.click()
        request_id = view._pending.request_id
        updated = replace(config, sat_lon_deg=135)
        assert sent[-1] == build_service_apply_manual_geo(request_id, updated)
        assert not view._geo_apply.isEnabled()
        assert not view._auto_btn.isEnabled()
        assert not view._beam_apply.isEnabled()
        store.feed(
            ServiceControlResponse(1, request_id, ServiceControlOp.APPLY_MANUAL_GEO, 0, 0, 0, 0, 0, 0, 0, False)
        )
        store.feed(ServiceManualGeoStatus(1, 3, request_id, updated, 20, True, True, True, True))
        assert view._pending is None
        assert view._geo_apply.isEnabled()
        assert runtime.recorder_count == 1

        mode = ServiceFastState(1, 2, 1, 0, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0)
        for button, mode_code, timestamp in ((view._auto_btn, 0, 2), (view._manual_btn, 1, 3)):
            button.click()
            mode_id = view._pending.request_id
            assert sent[-1] == build_service_set_control_mode(mode_id, mode_code)
            store.feed(ServiceControlResponse(
                1, mode_id, ServiceControlOp.SET_CONTROL_MODE, 0, 1, mode_code,
                0, 0, 0, 0, False,
            ))
            assert not view._beam_apply.isEnabled()
            assert store.feed(replace(mode, timestamp=timestamp, control_mode=mode_code))
            assert view._pending is None
            assert view._beam_apply.isEnabled() == (mode_code == 1)

        beam_ids = []
        for timestamp, theta, phi in ((3, -32.25, -286.5), (4, 14.0, 123.5)):
            view._beam_theta.setValue(theta)
            view._beam_phi.setValue(phi)
            view._beam_apply.click()
            beam_id = view._pending.request_id
            beam_ids.append(beam_id)
            assert sent[-1] == build_service_set_manual_beam(beam_id, 0, theta, phi)
            store.feed(ServiceControlResponse(
                1, beam_id, ServiceControlOp.SET_MANUAL_BEAM, 0, 0, 0,
                0, 0, 0, 0, False,
            ))
            assert view._pending is not None
            assert not view._beam_apply.isEnabled()
            assert store.feed(ServiceRfActuation(
                timestamp, 0x01, 0x01, beam_id, ServiceControlOp.SET_MANUAL_BEAM, 0,
            ))
            assert view._pending is None
            assert view._beam_apply.isEnabled()
            assert runtime.recorder_count == 1
        assert beam_ids[0] != beam_ids[1]

        recorder.set_ufd45_rf_ready(False)
        assert not view._geo_apply.isEnabled()
        assert not view._auto_btn.isEnabled()
        assert not view._beam_apply.isEnabled()
    finally:
        recorder.release()
        attachment.release()
        broker.stop_broker()
        view.close()


def test_ufd45_v9_target_source_readback_expires(app, monkeypatch) -> None:
    live = _LiveDouble(hardware_type="ufd45")
    _seed_service(
        live, manual=True, service_protocol=9,
        capabilities_valid_mask=SERVICE_CAPABILITY_MANUAL_GEO, feature_flags=SERVICE_FEATURE_MANUAL_GEO,
    )
    view = CustomerRfControlView(live)
    view.activate_view()
    store = live.product_store()
    report = ServiceFastState(1, 2, 1, 1, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0)
    assert store.feed(report, received_monotonic=time.monotonic() - 0.75)
    assert not view._manual_btn.isChecked()
    assert not view._auto_btn.isEnabled()
    assert view._geo_apply.isEnabled()
    assert not store.feed(report)

    received = view._last_snapshot.operation.control_mode.received_monotonic_s
    assert received is not None
    _deliver_readback_timeout(view, received + PRODUCT_FAST_STATE_STALE_SECONDS, monkeypatch)
    assert not view._manual_btn.isChecked()
    assert not view._auto_btn.isChecked()
    assert not view._manual_btn.isEnabled()
    assert not view._auto_btn.isEnabled()
    assert not view._geo_apply.isEnabled()
    view.deactivate_view()

@pytest.mark.parametrize("hardware_type", ("afd01a", "afd01b2", "afd01d"))
def test_new_afd01_variant_rf_controls_follow_registered_service(
    app, hardware_type: str
) -> None:
    live = _LiveDouble(hardware_type=hardware_type)
    _seed_service(live, manual=True, service_protocol=8)
    view = CustomerRfControlView(live)
    view.activate_view()
    assert live.customer_service_state().customer_service_ready
    assert view._rx_freq.isEnabled()
    assert view._tx_freq.isEnabled()


def test_identity_and_capabilities_do_not_claim_control_service_online(app) -> None:
    live = _LiveDouble()
    live._products.feed(
        ServiceIdentity(1, 1, 0x17, "AFD01", "AFD01-TEST", "0.0.130", "", 2)
    )
    live._products.feed(
        ServiceCapabilities(
            1, 1, 0xFF, 17700.0, 21200.0, 27500.0, 31000.0, 0x0C, 0x03, 0x01
        )
    )

    view = CustomerRfControlView(live)
    view.activate_view()

    assert view._service_state.text() == "等待产品服务"
    assert not view._service_state.property("online")
    assert not view._auto_btn.isEnabled()
    assert not view._manual_btn.isEnabled()


def test_mode_request_requires_matching_response_and_readback(app) -> None:
    live = _LiveDouble()
    _seed_service(live, manual=False)
    view = CustomerRfControlView(live)
    view.activate_view()

    view._request_mode(ControlMode.MANUAL)
    assert view._pending is not None
    request_id = view._pending.request_id
    assert live.sent[-1][3] == CmdType.SERVICE_CONTROL_REQUEST
    assert live.sent[-1][11] == ServiceControlOp.SET_CONTROL_MODE

    live._products.feed(
        ServiceControlResponse(
            1, request_id + 1, ServiceControlOp.SET_CONTROL_MODE, 0, 1,
            1, 19798.0, 29798.0, 2, 3, False,
        )
    )
    assert view._pending is not None

    live._products.feed(
        ServiceControlResponse(
            1, request_id, ServiceControlOp.SET_CONTROL_MODE, 0, 1,
            1, 19798.0, 29798.0, 2, 3, False,
        )
    )
    assert view._pending is not None
    assert view._pending.response_received

    live._products.feed(
        ServiceFastState(
            1, 3, 0xFFF, 1, 0, False, 3, 3, False,
            0.0, 0.0, 0.0, 0.0, 0.0, 15.0,
        )
    )
    assert view._pending is None
    assert view._transaction_state.property("result") == "ok"


@pytest.mark.parametrize(
    ("hardware_type", "service_protocol", "supported"),
    (
        ("afd01", 2, True),
        ("afd01", 6, True),
        ("afd01c", 8, True),
        ("afd01c", 7, False),
        ("afd01d", 8, True),
        ("afd01d", 7, False),
        ("esa01", 6, True),
        ("unknown-terminal", 6, False),
    ),
)
def test_rf_controls_follow_registered_customer_product_policy(
    app,
    hardware_type: str,
    service_protocol: int,
    supported: bool,
) -> None:
    live = _LiveDouble(hardware_type=hardware_type)
    _seed_service(live, manual=True, service_protocol=service_protocol)
    view = CustomerRfControlView(live)
    view.activate_view()

    assert live.customer_service_state().customer_service_supported is supported
    assert view._service_state.property("online") is supported
    assert view._rx_freq.isEnabled() is supported
    assert view._tx_freq.isEnabled() is supported


@pytest.mark.parametrize(
    ("capabilities_valid_mask", "feature_flags", "reason"),
    (
        (0xDF, 0x03, "RF control unavailable: independent RX/TX polarization capability is unavailable"),
        (0xFF, 0x02, "RF control unavailable: device does not support independent RX/TX polarization"),
    ),
)
def test_rf_controls_require_independent_polarization_capability(
    app,
    capabilities_valid_mask: int,
    feature_flags: int,
    reason: str,
) -> None:
    live = _LiveDouble()
    _seed_service(
        live,
        manual=True,
        service_protocol=6,
        capabilities_valid_mask=capabilities_valid_mask,
        feature_flags=feature_flags,
    )
    view = CustomerRfControlView(live)
    view.activate_view()

    assert not live.customer_service_state().rf_control_ready
    assert not view._rx_freq.isEnabled()
    assert not view._apply_rf_btn.isEnabled()
    assert view._range_hint.text() == tr(reason)


def test_pending_array_switch_is_cancelled_on_device_scope_change(app) -> None:
    live = _LiveDouble()
    view = CustomerRfControlView(live)
    _seed_service(
        live,
        service_protocol=8,
        capabilities_valid_mask=SERVICE_CAPABILITY_RF_CONTROLS | SERVICE_CAPABILITY_TX_ARRAY_SWITCH,
    )
    view.activate_view()
    live.product_store().feed(ServiceRfActuation(2, 0x02, 0x02, 0, 0, 0))
    view._array_switches[1].click()
    request_id = view._pending.request_id
    assert live.sent == [build_service_set_array_enabled(request_id, 1, False)]

    live.session_core().begin_connection(
        endpoint=("192.168.1.99", 4004),
        transport=live,
        sender=live.send_product_frame,
        handshake_enabled=False,
    )
    view.refresh()
    assert view._pending is None
    assert not view._array_switches[1].isEnabled()
    assert view._transaction_state.text() == tr("Operation cancelled because the device session changed")


def test_array_switch_requires_fresh_readback(app, monkeypatch) -> None:
    live = _LiveDouble()
    view = CustomerRfControlView(live)
    _seed_service(
        live,
        service_protocol=8,
        capabilities_valid_mask=SERVICE_CAPABILITY_RF_CONTROLS | SERVICE_CAPABILITY_TX_ARRAY_SWITCH,
    )
    view.activate_view()
    store = live.product_store()
    report = ServiceRfActuation(2, 0x02, 0x02, 0, 0, 0)
    assert store.feed(report, received_monotonic=time.monotonic() - 2.0)
    switch = view._array_switches[1]
    assert switch.isEnabled()
    assert switch.isChecked()

    expires = store.rf_actuation_expiry_monotonic_s
    assert expires is not None
    _deliver_readback_timeout(view, expires, monkeypatch)
    assert not switch.isEnabled()
    assert not switch.isChecked()
    switch.click()
    assert not live.sent

    store.feed(replace(report, timestamp=3))
    assert switch.isEnabled()
    assert switch.isChecked()
    view.deactivate_view()


def _pointing_view(model: str = "afd01c", manual: bool = True):
    live = _LiveDouble(hardware_type=model)
    view = CustomerRfControlView(live)
    _seed_service(
        live, manual=manual, service_protocol=11 if model == "ufd45" else 8,
        capabilities_valid_mask=(
            SERVICE_CAPABILITY_BEAM_POINTING | SERVICE_CAPABILITY_TX_PA | SERVICE_CAPABILITY_RF_CONTROLS
            | SERVICE_CAPABILITY_TX_ARRAY_SWITCH | SERVICE_CAPABILITY_RX_ARRAY_SWITCH
            | SERVICE_CAPABILITY_MANUAL_RX_BEAM | SERVICE_CAPABILITY_MANUAL_TX_BEAM | 0xFF
        ),
    )
    view.activate_view()
    store = live.product_store()
    store.feed(ServiceRfActuation(2, 3, 3, 0, 0, 0))
    report = ServiceBeamPointing(
        1, 100, BeamWrite(32, 10.0, 0.0), BeamWrite(33, -12.5 if model == "ufd45" else 12.5, 2.0),
        0, False, 70, 0, 0, ServiceResultCode.ACCEPTED,
    )
    assert store.feed(report)
    return live, view, store, report


@pytest.mark.parametrize("model", ["afd01", "afd01a", "afd01b2", "afd01c", "afd01d", "ufd45"])
@pytest.mark.parametrize("manual", [False, True])
def test_independent_pointing_and_pa_capabilities(app, model, manual):
    live, view, store, report = _pointing_view(model, manual)
    rx, tx = view._beam_readbacks
    assert not rx.isHidden() and not tx.isHidden()
    assert "10.00°" in rx.text() and "0.00°" in rx.text()
    assert ("-12.50°" if model == "ufd45" else "12.50°") in tx.text() and "2.00°" in tx.text()
    if model in {"afd01b2", "afd01c", "afd01d"}:
        assert view._pa_switch.isEnabled() is manual
        if not manual:
            assert not view._controller.request_tx_pa(True)
            assert not view._controller.request_tx_pa(False)
    else:
        assert view._pa_switch is None
        assert not view._controller.request_tx_pa(True)
    view._beam_role.setCurrentIndex(1)
    view._beam_theta.setValue(5.25)
    view._tx_freq.setValue(29250.125)
    view._tx_freq.lineEdit().setCursorPosition(3)
    previous = rx.text()
    assert store.feed(replace(report, timestamp=101, tx=None, disabled_mask=2))
    assert tx.text().endswith(tr("Array off")) and rx.text() == previous
    assert store.feed(replace(report, timestamp=102, tx=None))
    assert tx.text().endswith("—") and rx.text() == previous
    assert store.feed(replace(report, timestamp=103, rx=None))
    assert rx.text().endswith("—") and "12.50°" in tx.text()
    assert view._beam_theta.value() == 5.25
    if model != "ufd45":
        assert view._tx_freq.value() == 29250.125 and view._tx_freq.lineEdit().cursorPosition() == 3
    assert not live.sent


def test_pa_requires_new_matching_info_after_write(app):
    live, view, store, report = _pointing_view()
    view._pa_switch.click()
    pending = view._pending
    assert pending and pending.operation == ServiceControlOp.SET_TX_PA
    rid = pending.request_id
    assert live.sent == [build_service_set_tx_pa(rid, True)]
    assert not view._pa_switch.isChecked() and not view._array_switches[1].isEnabled()
    store.feed(ServiceControlResponse(1, rid, 10, 0, 0, 0, 0, 0, 0, 0, False))
    assert view._pending.response_received
    final = replace(report, timestamp=110, pa_enabled=True, pa_info_ms=108, pa_request_id=rid, pa_done_ms=104)
    store.feed(replace(final, timestamp=104, pa_request_id=rid % 0xFFFFFFFF + 1, pa_info_ms=104))
    assert not view._pending.pa_written
    store.feed(replace(final, timestamp=105, pa_done_ms=90, pa_info_ms=91))
    assert not view._pending.pa_written
    store.feed(replace(final, timestamp=106, pa_enabled=None, pa_info_ms=0))
    assert view._pending.pa_written
    assert "PA_EN" in view._transaction_state.text()
    for timestamp, info, enabled in [(107, 70, True), (108, 104, True), (109, 107, False)]:
        store.feed(replace(final, timestamp=timestamp, pa_info_ms=info, pa_enabled=enabled))
        assert view._pending is not None
    store.feed(final)
    assert view._pending is None and view._pa_switch.isChecked()
    assert view._transaction_state.text() == tr("Array reports PA on")
    assert len(live.sent) == 1


@pytest.mark.parametrize("failure", ["ack", "write", "timeout", "withdraw"])
def test_pa_unconfirmed_result_releases_transaction(app, failure):
    live, view, store, report = _pointing_view()
    view._pa_switch.click()
    rid = view._pending.request_id
    store.feed(ServiceControlResponse(1, rid, 10, 3 if failure == "ack" else 0, 0, 0, 0, 0, 0, 0, False))
    if failure == "write":
        store.feed(replace(report, timestamp=120, pa_request_id=rid, pa_done_ms=110,
                           pa_result=ServiceResultCode.INTERNAL_ERROR))
    elif failure == "timeout":
        view._controller._on_timeout()
    elif failure == "withdraw":
        caps = store.capabilities_record
        store.feed(replace(caps, valid_mask=caps.valid_mask & ~SERVICE_CAPABILITY_TX_PA))
        assert view._pa_switch.isHidden() and view._pa_off.isHidden()
    assert view._pending is None and view._controller.transaction_available
    assert view._transaction_state.property("result") == "error"
    assert not view._pa_switch.isChecked() and len(live.sent) == 1


def test_pa_off_remains_explicit_with_unknown_feedback_and_closed_array(app):
    live, view, store, report = _pointing_view()
    store.feed(ServiceRfActuation(3, 3, 1, 0, 0, 0))
    assert not view._controller.request_tx_pa(True)
    store.feed(replace(report, timestamp=101, pa_enabled=None, pa_info_ms=0, disabled_mask=2, tx=None))
    assert view._pa_switch.isHidden() and view._pa_off.isEnabled()
    view._pa_off.click()
    rid = view._pending.request_id
    assert live.sent == [build_service_set_tx_pa(rid, False)]
    store.feed(ServiceControlResponse(1, rid, 10, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(replace(report, timestamp=110, pa_request_id=rid, pa_info_ms=109, pa_done_ms=107))
    assert view._pending is None and view._transaction_state.text() == tr("Array reports PA off")


def test_pointing_freshness_epoch_and_identity(app):
    live, view, store, report = _pointing_view()
    rx, tx = view._beam_readbacks
    assert not store.feed(report)
    assert not store.feed(replace(report, timestamp=99))
    assert store.feed(replace(report, timestamp=120), received_monotonic=time.monotonic() - 2)
    assert rx.property("stale") and "10.00°" in rx.text()
    assert view._pa_switch.isHidden() and not view._controller.request_tx_pa(True)
    store.begin_telemetry_epoch()
    assert store.beam_pointing.value is None
    assert store.feed(replace(report, timestamp=0xFFFFFFF0))
    assert store.feed(replace(report, timestamp=1))
    store.invalidate_presence_reports()
    assert store.beam_pointing.value is None and rx.isHidden() and view._pa_switch.isHidden()
    assert not store.feed(report)
    _seed_service(live, manual=True, service_protocol=8, capabilities_valid_mask=0x3FFFF)
    assert store.feed(report)
    store.feed(ServiceIdentity(1, 2, 0x17, "AFD01C", "NEW", "0.0.143", "", 8))
    assert store.beam_pointing.value is None and store.rf_actuation_record is None and tx.isHidden()
    assert not store.feed(report)


def test_pa_transaction_interlocks_and_auto_takeover(app):
    live, view, store, report = _pointing_view()
    lease = object()
    assert live.session_core().try_acquire_device_transaction(lease)
    try:
        assert not view._controller.request_tx_pa(True)
        assert not live.sent
    finally:
        assert live.session_core().release_device_transaction(lease)
    fast = ServiceFastState(1, 2, 0xFFF, 1, 0, False, 3, 3, True, 0., 0., 0., 0., 0., 15.)
    store.feed(fast)
    assert not view._pa_switch.isEnabled() and not view._controller.request_tx_pa(True)
    assert not live.sent
    store.feed(replace(fast, timestamp=3, tx_enabled=False))
    view._pa_switch.click()
    rid = view._pending.request_id
    store.feed(ServiceControlResponse(1, rid, 10, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(ServiceFastState(1, 4, 0xFFF, 0, 0, False, 3, 3, False, 0., 0., 0., 0., 0., 15.))
    store.feed(replace(report, timestamp=115, pa_enabled=True, pa_info_ms=114, pa_done_ms=110, pa_request_id=rid))
    assert view._pending is None and view._transaction_state.property("result") == "error"
    assert view._pa_switch.isChecked() and not view._pa_switch.isEnabled()
    assert len(live.sent) == 1


def test_pa_array_enable_is_independent_and_pa_time_wraps(app):
    live, view, store, report = _pointing_view()
    store.feed(ServiceRfActuation(3, 3, 1, 0, 0, 0))
    view._array_switches[1].click()
    rid = view._pending.request_id
    store.feed(ServiceControlResponse(1, rid, 8, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(ServiceRfActuation(4, 3, 3, rid, 8, 0))
    assert live.sent == [build_service_set_array_enabled(rid, 1, True)]
    assert view._pending is None and not view._pa_switch.isChecked()
    assert store.feed(replace(report, timestamp=0x80000000, pa_info_ms=0x7FFFFFF0))
    assert store.feed(replace(report, timestamp=0xFFFFFFF0, pa_info_ms=0xFFFFFFE0))
    view._pa_switch.click()
    rid = view._pending.request_id
    store.feed(ServiceControlResponse(1, rid, 10, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(replace(report, timestamp=3, pa_enabled=True, pa_info_ms=2, pa_done_ms=0xFFFFFFFF, pa_request_id=rid))
    assert view._pending is None and view._transaction_state.text() == tr("Array reports PA on")


@pytest.mark.parametrize("model", ["afd01", "afd01a", "afd01b2", "afd01c", "afd01d"])
@pytest.mark.parametrize("field_name, draft", [("_rx_freq", "19967.500"), ("_tx_freq", "29250.125")])
@pytest.mark.usefixtures("rf_sample_time")
def test_afd01_frequency_step_keeps_fractional_draft_local(app, model, field_name, draft):
    live = _LiveDouble(hardware_type=model)
    view = CustomerRfControlView(live)
    view.activate_view()
    _seed_service(live, manual=True, service_protocol=8, capabilities_valid_mask=0xFF | SERVICE_CAPABILITY_RF_CONTROLS)
    field = getattr(view, field_name)
    report = ServiceSlowState(1, 2, 0xFF, 31.8, 118.8, 10.0, 19967.0, 29250.0, 3, 2, False)
    _type_during_telemetry(live, field, draft, report)
    view._apply_rf_btn.click()
    assert not live.sent and view._pending is None
    assert tr("Minimum step {step} MHz", step=1) in view._range_hint.text()
    assert "1 MHz" in view._transaction_state.text()
    assert live.product_store().feed(replace(report, timestamp=30))
    assert field.value() == float(draft)
    assert view._apply_rf_btn.isEnabled()
    field.setValue(19968 if field_name == "_rx_freq" else 29251)
    view._apply_rf_btn.click()
    assert len(live.sent) == 1 and view._pending is not None


@pytest.mark.parametrize("model, version", [("esa01", 6), ("ufd45", 11)])
def test_afd01_frequency_step_hint_is_scoped_to_product(app, model, version):
    live = _LiveDouble(hardware_type=model)
    _seed_service(live, manual=True, service_protocol=version)
    view = CustomerRfControlView(live)
    view.activate_view()
    assert tr("Minimum step {step} MHz", step=1) not in view._range_hint.text()
    assert live.customer_service_state().rf_step_mhz is None
