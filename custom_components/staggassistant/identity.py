"""Shared config-entry identity helpers for StaggAssistant.

These helpers are used by the config flow, repairs flow, and the automatic
IP-healing logic.  Keeping them in a standalone module avoids importing the
config-flow module from runtime code.
"""
from __future__ import annotations

import ipaddress
from typing import Any

from .const import (
    CONF_BLE_ADDRESS,
    CONF_DEVICE_ID,
    CONF_FIRMWARE_VERSION,
    CONF_IP_ADDRESS,
    CONF_WIFI_MAC,
    DOMAIN,
)
from .kettle_discovery import normalize_mac


def _looks_like_ip(value: str | None) -> bool:
    """Return True if a unique id looks like an IPv4 address."""
    try:
        return ipaddress.ip_address(str(value)).version == 4
    except (TypeError, ValueError):
        return False


def _stable_id_from_ip(ip: str) -> str:
    """Return the legacy IP-derived stable identifier."""
    return str(ip).replace(".", "_")


def _stable_id_from_mac(mac: str | None, ip: str) -> str:
    """Return a stable identifier based on the Wi-Fi MAC when available."""
    if mac:
        return str(mac).replace(":", "_").lower()
    return _stable_id_from_ip(ip)


def _entry_conflicts(
    hass: Any,
    ip: str | None = None,
    wifi_mac: str | None = None,
    ble_address: str | None = None,
    unique_id: str | None = None,
    exclude_entry_id: str | None = None,
) -> Any | None:
    """Return an existing entry that already represents this kettle."""
    wifi_mac = normalize_mac(wifi_mac)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == exclude_entry_id:
            continue
        if unique_id and entry.unique_id == unique_id:
            return entry
        data = entry.data or {}
        if ip and data.get(CONF_IP_ADDRESS) == ip:
            return entry
        if wifi_mac and normalize_mac(data.get(CONF_WIFI_MAC)) == wifi_mac:
            return entry
        if wifi_mac and data.get(CONF_DEVICE_ID) == wifi_mac.replace(":", "_").lower():
            return entry
        if ble_address and data.get(CONF_BLE_ADDRESS) == ble_address:
            return entry
    return None


def _build_updated_entry_data(
    entry: Any,
    ip: str,
    wifi_mac: str | None = None,
    ble_address: str | None = None,
    firmware: str | None = None,
) -> dict[str, Any]:
    """Build updated config entry data while preserving entity identity."""
    data = dict(entry.data or {})
    data[CONF_IP_ADDRESS] = ip
    if wifi_mac:
        data[CONF_WIFI_MAC] = wifi_mac
    if ble_address:
        data[CONF_BLE_ADDRESS] = ble_address
    if firmware:
        data[CONF_FIRMWARE_VERSION] = firmware
    if CONF_DEVICE_ID not in data:
        # Preserve the entity identity associated with the current entry.
        old_ip = (entry.data or {}).get(CONF_IP_ADDRESS) or ip
        data[CONF_DEVICE_ID] = _stable_id_from_ip(str(old_ip))
    return data


def _unique_id_for_update(
    entry: Any, fallback: str, wifi_mac: str | None
) -> str:
    """Choose a stable config-entry unique id while keeping MACs when known."""
    if wifi_mac:
        return wifi_mac
    current = entry.unique_id
    # Keep an existing non-IP unique id (for example a MAC).
    if current and not _looks_like_ip(str(current)):
        return str(current)
    return fallback
