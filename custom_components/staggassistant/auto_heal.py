"""Automatic IP rediscovery for an unreachable Stagg kettle."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant

from .const import CONF_BLE_ADDRESS, CONF_WIFI_MAC, DOMAIN
from .kettle_discovery import (
    KettleNetworkInfo,
    async_lookup_arp_mac,
    async_resolve_ip_via_arp_macs,
    async_resolve_kettle,
    async_validate_kettle,
    find_single_kettle_ble,
    normalize_mac,
)

_LOGGER = logging.getLogger(__name__)


async def _first_valid_ip(
    hass: HomeAssistant,
    ips: list[str],
    *,
    wifi_mac: str | None = None,
    ble_address: str | None = None,
    skip_ip: str | None = None,
) -> KettleNetworkInfo | None:
    """Validate candidate IPs and return the first one that is a kettle."""
    for ip in ips:
        if skip_ip and ip == skip_ip:
            continue
        if await async_validate_kettle(hass, ip) is None:
            return KettleNetworkInfo(
                ip=ip,
                wifi_mac=wifi_mac,
                ble_address=ble_address,
                method="arp",
            )
    return None


async def async_resolve_entry_ip(
    hass: HomeAssistant, entry: Any, current_ip: str | None
) -> KettleNetworkInfo | None:
    """Resolve the current IP of a configured kettle.

    Resolution is intentionally ordered from most to least specific:

    1. Read the address directly from the stored BLE device.
    2. Match a stored Wi-Fi MAC against the local ARP table.
    3. Learn the MAC from the old IP's ARP entry, then match that.
    4. If this is the only Stagg kettle, use the only visible BLE kettle.

    Every returned address has already been validated over HTTP.
    """
    data = entry.data or {}
    ble_address = data.get(CONF_BLE_ADDRESS)
    wifi_mac = normalize_mac(data.get(CONF_WIFI_MAC))

    if ble_address:
        resolved = await async_resolve_kettle(hass, str(ble_address))
        if resolved is not None:
            return resolved

    known_macs: set[str] = {wifi_mac} if wifi_mac else set()
    if known_macs:
        candidates = await async_resolve_ip_via_arp_macs(hass, known_macs)
        resolved = await _first_valid_ip(
            hass, candidates, wifi_mac=wifi_mac, skip_ip=current_ip
        )
        if resolved is not None:
            return resolved

    if current_ip:
        learned = await async_lookup_arp_mac(hass, str(current_ip))
        if learned and learned not in known_macs:
            known_macs.add(learned)
            candidates = await async_resolve_ip_via_arp_macs(hass, {learned})
            resolved = await _first_valid_ip(
                hass, candidates, wifi_mac=learned, skip_ip=current_ip
            )
            if resolved is not None:
                return resolved

    # Last resort for legacy/manual entries with no stored identity.  Only
    # guess when there is exactly one Stagg entry and exactly one visible
    # kettle, so multi-kettle setups are never cross-wired.
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
    except Exception:
        entries = []
    others = [other for other in entries if other.entry_id != entry.entry_id]
    if not others:
        device = find_single_kettle_ble(hass)
        if device is not None:
            _LOGGER.debug(
                "Auto-heal falling back to the only visible BLE kettle %s",
                device.address,
            )
            resolved = await async_resolve_kettle(hass, device.address)
            if resolved is not None:
                if not resolved.ble_address:
                    resolved.ble_address = device.address
                if not resolved.name:
                    resolved.name = device.name
                return resolved

    return None
