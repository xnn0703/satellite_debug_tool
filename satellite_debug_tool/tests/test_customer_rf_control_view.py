"""Registered product RF controls require exact ACK and applied readback."""

from __future__ import annotations

from dataclasses import replace
import time

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from satellite_debug_tool.core.product import ControlMode
from satellite_debug_tool.core.profile import ProfileStore
from satellite_debug_tool.i18n import tr
from satellite_debug_tool.core.protocol import (
    CmdType,
    ManualGeoConfig,
    ManualGeoMode,
    MetaInfo,
    SERVICE_CAPABILITY_MANUAL_GEO,
    SERVICE_FEATURE_MANUAL_GEO,
    ServiceCapabilities,
    ServiceControlOp,
    ServiceControlResponse,
    ServiceFastState,
    ServiceIdentity,
    ServiceManualGeoStatus,
    ServiceSlowState,
    build_service_apply_manual_geo,
    build_service_set_control_mode,
    build_service_set_manual_geo_tx,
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
    _seed_service(live, manual=False)
    view = CustomerRfControlView(live)
    view.activate_view()

    assert view._auto_btn.isChecked()
    assert not view._rx_freq.isEnabled()
    assert not view._tx_enable.isEnabled()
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
    assert view._tx_enable.isEnabled()
    assert not view._rx_polar.model().item(0).isEnabled()
    assert not view._rx_polar.model().item(1).isEnabled()
    assert view._rx_polar.model().item(2).isEnabled()
    assert view._rx_polar.model().item(3).isEnabled()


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
    assert view._legacy_rf_bands[-1].isHidden()
    assert not view._geo_apply.isEnabled()

    live._products.feed(
        ServiceCapabilities(
            1, 2, SERVICE_CAPABILITY_MANUAL_GEO, 0, 0, 0, 0, 0, SERVICE_FEATURE_MANUAL_GEO, 0,
        )
    )
    live._products.feed(ServiceManualGeoStatus(1, 2, 0, None, 0, False, False, False, False))
    assert not view._mode_band.isHidden()
    assert view._auto_btn.isChecked()
    assert not view._auto_btn.isEnabled()
    assert view._manual_btn.isEnabled()
    assert not view._geo_apply.isEnabled()
    view._manual_btn.click()
    mode_request = view._pending.request_id
    assert live.sent == [build_service_set_control_mode(mode_request, 1)]
    live._products.feed(
        ServiceControlResponse(1, mode_request, ServiceControlOp.SET_CONTROL_MODE, 0, 1, 1, 0, 0, 0, 0, False)
    )
    assert view._auto_btn.isChecked()
    assert not view._auto_btn.isEnabled()
    assert not view._manual_btn.isEnabled()
    assert not view._geo_apply.isEnabled()
    live._products.feed(ServiceFastState(1, 3, 1, 1, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))
    assert view._manual_btn.isChecked()
    assert not view._manual_btn.isEnabled()
    assert view._auto_btn.isEnabled()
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
    assert len(live.sent) == 2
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

    view._auto_btn.click()
    mode_request = view._pending.request_id
    assert live.sent[-1] == build_service_set_control_mode(mode_request, 0)
    assert not view._geo_apply.isEnabled()
    live._products.feed(
        ServiceControlResponse(1, mode_request, ServiceControlOp.SET_CONTROL_MODE, 0, 1, 0, 0, 0, 0, 0, False)
    )
    assert view._manual_btn.isChecked()
    assert not view._geo_apply.isEnabled()
    live._products.feed(ServiceFastState(1, 6, 1, 0, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))
    assert view._auto_btn.isChecked()
    assert not view._geo_apply.isEnabled()
    assert not view._geo_tx_enable.isEnabled()
    assert not view._geo_tx_disable.isEnabled()
    assert not view._manual_geo_band.isHidden()

    live._products.feed(ServiceManualGeoStatus(1, 6, 0, None, 0, False, False, False, False))
    assert view._geo_readback.text() == tr("No active manual GEO target")
    assert view._geo_evidence.text() == ""
    assert view._geo_tx_output.isHidden()
    assert not view._geo_tx_enable.isEnabled()
    assert not view._geo_tx_disable.isEnabled()


def test_ufd45_mode_controls_expire_when_fast_readback_stops(app) -> None:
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
    assert view._manual_btn.isChecked()
    assert view._auto_btn.isEnabled()
    assert view._geo_apply.isEnabled()
    assert not store.feed(report)

    QTest.qWait(350)
    assert not view._manual_btn.isChecked()
    assert not view._auto_btn.isChecked()
    assert not view._manual_btn.isEnabled()
    assert not view._auto_btn.isEnabled()
    assert not view._geo_apply.isEnabled()
    view.deactivate_view()


def test_ufd45_tx_actions_require_current_target_and_physical_readback(app, monkeypatch) -> None:
    live = _LiveDouble(hardware_type="ufd45")
    _seed_service(
        live, manual=True, service_protocol=9,
        capabilities_valid_mask=SERVICE_CAPABILITY_MANUAL_GEO,
        feature_flags=SERVICE_FEATURE_MANUAL_GEO,
    )
    view = CustomerRfControlView(live)
    view.activate_view()
    store = live.product_store()
    config = ManualGeoConfig(
        134, 11000000, 9750, 0, ManualGeoMode.DVB, 20000000,
        tx_rf_khz=14000000, tx_lo_mhz=12800,
    )
    record = ServiceManualGeoStatus(
        1, 10, 21, config, 20, True, True, True, False, tx_applied=True, tx_state_valid=True,
    )
    store.feed(record)
    assert not view._geo_tx_enable.isEnabled()
    assert view._geo_tx_disable.isEnabled()
    store.feed(replace(record, timestamp=11, locked=True))
    assert view._geo_tx_enable.isEnabled()

    def switch_target_during_confirmation(*_args):
        store.feed(replace(record, timestamp=12, request_id=22, locked=True))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "warning", switch_target_during_confirmation)
    view._geo_tx_enable.click()
    assert not live.sent

    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Yes)
    record = replace(record, timestamp=12, request_id=22, locked=True)
    view._geo_tx_enable.click()
    request = view._pending.request_id
    assert live.sent == [build_service_set_manual_geo_tx(request, 22, True)]
    assert not view._geo_tx_enable.isEnabled()
    assert not view._geo_tx_disable.isEnabled()
    store.feed(ServiceControlResponse(1, request, ServiceControlOp.SET_TX_ENABLE, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(replace(record, timestamp=13, tx_requested=True))
    assert view._pending is not None
    assert tr("TX enable requested") in view._geo_tx_state.text()
    assert tr("BUC reports TX disabled") in view._geo_tx_state.text()
    store.feed(replace(record, timestamp=14, tx_requested=True, tx_enabled=True))
    assert view._pending is None
    assert view._transaction_state.text() == tr("BUC reports TX enabled")

    view._geo_lon.setValue(128.5)
    record = replace(record, timestamp=15, locked=False, tx_requested=True, tx_enabled=True)
    store.feed(record)
    assert not view._geo_tx_enable.isEnabled()
    assert view._geo_tx_disable.isEnabled()
    view._geo_tx_disable.click()
    request = view._pending.request_id
    assert live.sent[-1] == build_service_set_manual_geo_tx(request, 22, False)
    store.feed(ServiceControlResponse(1, request, ServiceControlOp.SET_TX_ENABLE, 0, 0, 0, 0, 0, 0, 0, False))
    store.feed(replace(record, timestamp=16, tx_requested=False, tx_enabled=False, tx_state_valid=False))
    assert view._pending is not None
    store.feed(replace(record, timestamp=17, tx_requested=False, tx_enabled=False, tx_state_valid=True))
    assert view._pending is None
    assert view._transaction_state.text() == tr("BUC reports TX disabled")
    assert view._geo_lon.value() == 128.5

    store.feed(replace(
        record, timestamp=18, request_id=23, config=replace(config, tx_rf_khz=0, tx_lo_mhz=0),
        locked=True, tx_applied=False, tx_requested=False, tx_enabled=False,
    ))
    assert not view._geo_tx_enable.isEnabled()
    assert view._geo_tx_disable.isEnabled()

    store.feed(ServiceCapabilities(1, 19, 0, 0, 0, 0, 0, 0, 0, 0))
    assert view._geo_tx_output.isHidden()
    assert not view._geo_tx_enable.isEnabled()
    assert not view._geo_tx_disable.isEnabled()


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
    assert view._tx_enable.isEnabled()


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
    assert view._tx_enable.isEnabled() is supported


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


def test_tx_confirmation_is_rejected_when_connection_changes_in_dialog(
    app,
    monkeypatch,
) -> None:
    live = _LiveDouble()
    _seed_service(live, manual=True)
    view = CustomerRfControlView(live)
    view.activate_view()
    sent_before_confirmation = tuple(live.sent)

    def change_connection(*_args, **_kwargs):
        live.session_core().begin_connection(
            endpoint=("192.168.1.99", 4004),
            transport=live,
            sender=live.send_product_frame,
            handshake_enabled=False,
        )
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "warning", change_connection)

    view._tx_enable.click()

    assert tuple(live.sent) == sent_before_confirmation
    assert not view._tx_enable.isChecked()
    assert view._transaction_state.text() == tr(
        "Operation cancelled because the device session changed"
    )


def test_tx_disable_is_bound_to_the_current_device_scope(app) -> None:
    live = _LiveDouble()
    _seed_service(live, manual=True)
    live._products.feed(
        ServiceFastState(
            1, 2, 0xFFF, 1, 0, False, 3, 3, True,
            0.0, 0.0, 0.0, 0.0, 0.0, 15.0,
        )
    )
    view = CustomerRfControlView(live)
    view.activate_view()

    assert view._tx_enable.isChecked()
    sent_before = len(live.sent)
    view._request_tx(False)

    assert len(live.sent) == sent_before + 1
    assert live.sent[-1][11] == ServiceControlOp.SET_TX_ENABLE
