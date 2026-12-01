"""Registered product RF controls require exact ACK and applied readback."""

from __future__ import annotations

from dataclasses import replace
import time

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from satellite_debug_tool.core.product import ControlMode
from satellite_debug_tool.core.profile import ProfileStore
from satellite_debug_tool.i18n import tr
from satellite_debug_tool.core.protocol import (
    CmdType,
    ManualGeoConfig,
    ManualGeoMode,
    MetaInfo,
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
    build_service_set_array_enabled,
    build_service_set_control_mode,
    build_service_set_manual_beam,
)
from satellite_debug_tool.core.session import DeviceSessionCore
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


@pytest.mark.parametrize("hardware_type", ("afd01", "ufd45"))
def test_pointing_parameters_follow_capability_and_beam_requires_actual_manual_mode(app, hardware_type: str) -> None:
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
        view._rx_freq.setValue(19800.5)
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
    store.feed(ServiceControlResponse(1, request_id, op, 0, 0, 0, 0, 0, 0, 0, False))
    if ufd45:
        config = ManualGeoConfig(134.0, 11404500, 9750, 0, ManualGeoMode.DVB, 19000000)
        store.feed(ServiceManualGeoStatus(1, 2, request_id, config, 20, True, False, False, False))
    else:
        store.feed(ServiceSlowState(1, 2, 0xFF, 31.8, 118.8, 10.0, 19800.5, 29798.0, 2, 3, False))
    store.feed(auto)
    assert view._pending is None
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

    QTest.qWait(1070)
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


def test_ufd45_v9_target_source_readback_expires(app) -> None:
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

    QTest.qWait(350)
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


def test_array_switch_requires_fresh_readback(app) -> None:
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

    QTest.qWait(1070)
    assert not switch.isEnabled()
    assert not switch.isChecked()
    switch.click()
    assert not live.sent

    store.feed(replace(report, timestamp=3))
    assert switch.isEnabled()
    assert switch.isChecked()
    view.deactivate_view()
