"""Canonical validation for device identity evidence."""

from __future__ import annotations

import re


_IDENTITY_PLACEHOLDERS = frozenset({
    "",
    "-",
    "--",
    "n/a",
    "na",
    "none",
    "null",
    "unknown",
    "unsupported",
    "not supported",
    "afd01-dev",
    "afd01a-dev",
    "afd01b2-dev",
    "afd01c-dev",
    "afd01d-dev",
    "esa01-dev",
    "不支持",
    "未配置",
    "待配置",
})


_AFD01_PROTOTYPE_MODELS = frozenset({"AFD01A", "AFD01B2", "AFD01C", "AFD01D"})


def device_model_label(model: str, serial_number: str | None) -> str:
    """Project an AFD01 prototype label from the firmware's complete serial number."""
    canonical_model = model.strip().upper()
    if canonical_model in _AFD01_PROTOTYPE_MODELS and serial_number:
        label = f"{canonical_model}-T"
        prefix = f"{label}-"
        if serial_number.startswith(prefix):
            suffix = serial_number[len(prefix):]
            if re.fullmatch(r"[0-9]{4}(?:0[1-9]|1[0-2])N[0-9]{3}", suffix) and suffix[-3:] != "000":
                return label
    return model


def verified_identity_text(value: object) -> str:
    """Return a usable immutable identity fact or an empty string."""

    text = str(value or "").strip()
    return "" if text.casefold() in _IDENTITY_PLACEHOLDERS else text


def verified_device_uid(value: object) -> str:
    """Return a non-zero device UID in canonical comparison form."""

    text = verified_identity_text(value).upper()
    compact = "".join(character for character in text if character not in " :-")
    if not compact or set(compact) == {"0"}:
        return ""
    return compact


__all__ = ["device_model_label", "verified_device_uid", "verified_identity_text"]
