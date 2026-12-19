"""Registered product policy and capability-derived customer service state."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional

from satellite_debug_tool.core.protocol import (
    SERVICE_CAPABILITY_MANUAL_GEO,
    SERVICE_CAPABILITY_RF_CONTROLS,
    SERVICE_CAPABILITY_MANUAL_RX_BEAM,
    SERVICE_CAPABILITY_MANUAL_TX_BEAM,
    SERVICE_CAPABILITY_RX_ARRAY_SWITCH,
    SERVICE_CAPABILITY_TX_ARRAY_SWITCH,
    SERVICE_CAPABILITY_WEAK_SCAN,
    SERVICE_CAPABILITY_BEAM_POINTING,
    SERVICE_CAPABILITY_TX_PA,
    SERVICE_FEATURE_DEVICE_MOUNT,
    SERVICE_FEATURE_MANUAL_GEO,
    ServiceCapabilities,
)


@dataclass(frozen=True)
class CustomerProductPolicy:
    """One explicit product compatibility contract for a hardware type."""

    hardware_type: str
    product_identity: str
    supported_service_protocols: frozenset[int]
    customer_ota_product: Optional[str] = None
    production_recipe_product: Optional[str] = None


@dataclass(frozen=True)
class CustomerServiceState:
    """Positive customer-service facts computed by the Product/Session domain."""

    hardware_type: str = ""
    customer_service_supported: bool = False
    customer_service_ready: bool = False
    rf_control_ready: bool = False
    rf_step_mhz: Optional[int] = None
    mount_configuration_ready: bool = False
    manual_geo_control_ready: bool = False
    manual_geo_direct_apply_ready: bool = False
    rf_controls_ready: bool = False
    manual_rx_beam_ready: bool = False
    manual_tx_beam_ready: bool = False
    rx_array_switch_ready: bool = False
    tx_array_switch_ready: bool = False
    weak_scan_supported: bool = False
    beam_pointing_supported: bool = False
    tx_pa_supported: bool = False


_CUSTOMER_PRODUCT_POLICIES = {
    # AFD01 v2-v8 use the same envelope; v8 adds typed device-mount control.
    "afd01": CustomerProductPolicy(
        "afd01",
        "AFD01",
        frozenset(range(2, 9)),
        customer_ota_product="AFD01",
        production_recipe_product="afd01",
    ),
    # New shipments retain the original AFD01 hardware layout with a distinct identity.
    "afd01a": CustomerProductPolicy(
        "afd01a",
        "AFD01A",
        frozenset({8}),
        customer_ota_product="AFD01A",
        production_recipe_product="afd01a",
    ),
    "afd01b2": CustomerProductPolicy(
        "afd01b2",
        "AFD01B2",
        frozenset({8}),
        customer_ota_product="AFD01B2",
        production_recipe_product="afd01b2",
    ),
    # AFD01C is a separate product/firmware identity introduced at protocol v8.
    "afd01c": CustomerProductPolicy(
        "afd01c",
        "AFD01C",
        frozenset({8}),
        customer_ota_product="AFD01C",
        production_recipe_product="afd01c",
    ),
    # AFD01D has its own firmware, OTA, recipe, and model identity at protocol v8.
    "afd01d": CustomerProductPolicy(
        "afd01d",
        "AFD01D",
        frozenset({8}),
        customer_ota_product="AFD01D",
        production_recipe_product="afd01d",
    ),
    "ufd45": CustomerProductPolicy(
        "ufd45", "UFD45", frozenset({9, 10, 11}), customer_ota_product="UFD45"
    ),
    # ESA01 is introduced with the complete v6 Product Service contract.
    "esa01": CustomerProductPolicy("esa01", "ESA01", frozenset({6})),
}


def customer_product_policy(hardware_type: Optional[str]) -> Optional[CustomerProductPolicy]:
    """Return the registered policy only; unknown hardware is never inferred."""

    if not isinstance(hardware_type, str):
        return None
    return _CUSTOMER_PRODUCT_POLICIES.get(hardware_type.strip().lower())


def production_product_policy(hardware_type: Optional[str]) -> Optional[CustomerProductPolicy]:
    """Return an explicitly production-registered product policy."""

    policy = customer_product_policy(hardware_type)
    if policy is None or policy.production_recipe_product is None:
        return None
    return policy


def production_product_policies() -> tuple[CustomerProductPolicy, ...]:
    """Return the registered production products in display order."""

    return tuple(
        policy
        for policy in _CUSTOMER_PRODUCT_POLICIES.values()
        if policy.production_recipe_product is not None
    )


def production_recipe_product_policy(
    product: Optional[str],
) -> Optional[CustomerProductPolicy]:
    """Return the production policy registered for a recipe product name."""

    if not isinstance(product, str):
        return None
    normalized = product.strip().lower()
    matches = tuple(
        policy
        for policy in _CUSTOMER_PRODUCT_POLICIES.values()
        if policy.production_recipe_product
        and policy.production_recipe_product.lower() == normalized
    )
    return matches[0] if len(matches) == 1 else None


def customer_ota_product_policy(
    product_identity: Optional[str],
) -> Optional[CustomerProductPolicy]:
    """Return the one registered OTA policy for an exact signed product name."""

    if not isinstance(product_identity, str):
        return None
    normalized = product_identity.strip().lower()
    matches = tuple(
        policy
        for policy in _CUSTOMER_PRODUCT_POLICIES.values()
        if policy.customer_ota_product
        and policy.customer_ota_product.lower() == normalized
    )
    return matches[0] if len(matches) == 1 else None


def product_identity_matches(
    policy: Optional[CustomerProductPolicy],
    product_identity: Optional[str],
) -> bool:
    """Require the device-declared product identity to match the registered type."""

    if policy is None or not isinstance(product_identity, str):
        return False
    return product_identity.strip().lower() == policy.product_identity.lower()


def customer_service_state(
    *,
    hardware_type: Optional[str],
    product_identity: Optional[str],
    service_protocol: Optional[int],
    capabilities: Optional[ServiceCapabilities],
    connected: bool,
    telemetry_ready: bool,
) -> CustomerServiceState:
    """Resolve support and RF readiness from registered, device-proved facts."""

    normalized_type = hardware_type.strip().lower() if isinstance(hardware_type, str) else ""
    policy = customer_product_policy(normalized_type)
    service_supported = (
        policy is not None
        and product_identity_matches(policy, product_identity)
        and service_protocol is not None
        and int(service_protocol) in policy.supported_service_protocols
    )
    service_ready = bool(service_supported and connected and telemetry_ready)
    manual_geo_ready = (
        service_ready
        and normalized_type == "ufd45"
        and capabilities is not None
        and bool(capabilities.valid_mask & SERVICE_CAPABILITY_MANUAL_GEO)
        and bool(capabilities.feature_flags & SERVICE_FEATURE_MANUAL_GEO)
    )
    rf_control_mask = (
        capabilities.valid_mask
        if service_ready
        and capabilities is not None
        and (normalized_type.startswith("afd01") or (normalized_type == "ufd45" and service_protocol == 11))
        else 0
    )
    actual_mode = bool(rf_control_mask & SERVICE_CAPABILITY_RF_CONTROLS)
    pointing = bool(rf_control_mask & SERVICE_CAPABILITY_BEAM_POINTING)
    return CustomerServiceState(
        hardware_type=normalized_type,
        customer_service_supported=service_supported,
        customer_service_ready=service_ready,
        weak_scan_supported=bool(
            service_supported and (normalized_type.startswith("afd01") or normalized_type == "ufd45")
            and capabilities is not None
            and capabilities.valid_mask & SERVICE_CAPABILITY_WEAK_SCAN
        ),
        rf_control_ready=service_ready and _rf_capabilities_ready(capabilities),
        # AFD01 变频器和阵面使用整数 MHz。0x24 只声明频率范围，步进来自产品合同。
        rf_step_mhz=1 if service_supported and normalized_type.startswith("afd01") else None,
        mount_configuration_ready=(
            service_ready
            and int(service_protocol or 0) >= 8
            and capabilities is not None
            and bool(capabilities.feature_flags & SERVICE_FEATURE_DEVICE_MOUNT)
        ),
        manual_geo_control_ready=manual_geo_ready,
        manual_geo_direct_apply_ready=manual_geo_ready and service_protocol in (10, 11),
        rf_controls_ready=actual_mode,
        beam_pointing_supported=pointing,
        tx_pa_supported=(
            pointing and actual_mode and normalized_type in {"afd01b2", "afd01c", "afd01d"}
            and bool(rf_control_mask & SERVICE_CAPABILITY_TX_PA)
        ),
        manual_rx_beam_ready=actual_mode and bool(rf_control_mask & SERVICE_CAPABILITY_MANUAL_RX_BEAM),
        manual_tx_beam_ready=actual_mode and bool(rf_control_mask & SERVICE_CAPABILITY_MANUAL_TX_BEAM),
        rx_array_switch_ready=actual_mode and bool(rf_control_mask & SERVICE_CAPABILITY_RX_ARRAY_SWITCH),
        tx_array_switch_ready=actual_mode and bool(rf_control_mask & SERVICE_CAPABILITY_TX_ARRAY_SWITCH),
    )


def _rf_capabilities_ready(capabilities: Optional[ServiceCapabilities]) -> bool:
    if capabilities is None:
        return False
    # bit0..5 prove RX/TX ranges, polarization values, and independent RX/TX
    # polarization. The feature flag alone is not authoritative without bit5.
    if capabilities.valid_mask & 0x3F != 0x3F:
        return False
    if not (capabilities.feature_flags & 0x01):
        return False
    bounds = (
        capabilities.rx_frequency_min_mhz,
        capabilities.rx_frequency_max_mhz,
        capabilities.tx_frequency_min_mhz,
        capabilities.tx_frequency_max_mhz,
    )
    if not all(math.isfinite(float(value)) for value in bounds):
        return False
    if capabilities.rx_frequency_min_mhz > capabilities.rx_frequency_max_mhz:
        return False
    if capabilities.tx_frequency_min_mhz > capabilities.tx_frequency_max_mhz:
        return False
    return bool(int(capabilities.polarization_mask) & 0x0F)
