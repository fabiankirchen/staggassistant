"""Tests for automatic IP healing and the auto-heal option."""
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import tests  # noqa: F401 - installs Home Assistant test stubs
from tests import MockConfigEntry

from custom_components.staggassistant.auto_heal import async_resolve_entry_ip
from custom_components.staggassistant.config_flow import StaggAssistantConfigFlow
from custom_components.staggassistant.const import (
    CONF_AUTO_HEAL,
    CONF_BLE_ADDRESS,
    CONF_DEVICE_ID,
    CONF_IP_ADDRESS,
    CONF_SCAN_INTERVAL,
    CONF_WIFI_MAC,
)
from custom_components.staggassistant.coordinator import StaggLinkCoordinator
from custom_components.staggassistant.kettle_discovery import KettleNetworkInfo


def _make_hass() -> MagicMock:
    """Build a Home Assistant mock suitable for coordinator tests."""
    hass = MagicMock()
    hass.config.elevation = 0
    hass.config_entries = MagicMock()
    hass.config_entries.async_entries = MagicMock(return_value=[])

    def _create_task(coro: object, **kwargs: object) -> MagicMock:
        # Close the unawaited coroutine so the test process stays warning-free.
        close = getattr(coro, "close", None)
        if close is not None:
            close()
        return MagicMock()

    hass.async_create_task = MagicMock(side_effect=_create_task)
    return hass


def _make_entry(**kwargs: object) -> MockConfigEntry:
    """Return a configured mock entry."""
    data = {
        CONF_IP_ADDRESS: "192.0.2.10",
        CONF_DEVICE_ID: "192_0_2_10",
        CONF_SCAN_INTERVAL: 15,
    }
    data.update(kwargs.pop("data", {}) or {})
    return MockConfigEntry(
        entry_id="entry-1",
        unique_id="192.0.2.10",
        data=data,
        **kwargs,
    )


class TestAutoHealCoordinator(unittest.IsolatedAsyncioTestCase):
    """Test coordinator-triggered automatic rediscovery."""

    async def test_disabled_option_does_not_schedule(self) -> None:
        """Auto-heal disabled means no background task is created."""
        hass = _make_hass()
        entry = _make_entry()
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=False
        )
        coordinator._consecutive_failures = 5

        coordinator._schedule_auto_heal()

        hass.async_create_task.assert_not_called()

    async def test_threshold_and_cooldown(self) -> None:
        """A heal is only scheduled after the threshold and not during cooldown."""
        hass = _make_hass()
        entry = _make_entry()
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )

        coordinator._consecutive_failures = 1
        coordinator._schedule_auto_heal()
        hass.async_create_task.assert_not_called()

        coordinator._consecutive_failures = 2
        coordinator._schedule_auto_heal()
        self.assertEqual(hass.async_create_task.call_count, 1)

        coordinator._consecutive_failures = 5
        coordinator._schedule_auto_heal()
        self.assertEqual(hass.async_create_task.call_count, 1)

    async def test_successful_heal_updates_entry_and_reloads(self) -> None:
        """A resolved new IP updates entry data without changing device_id."""
        hass = _make_hass()
        entry = _make_entry()
        hass.config_entries.async_entries.return_value = [entry]
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )
        resolved = KettleNetworkInfo(
            ip="192.0.2.42",
            wifi_mac="02:00:00:aa:bb:cc",
            ble_address="02:00:00:00:00:0E",
            firmware="1.2.26",
            method="bluetooth",
        )

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_entry_ip",
            AsyncMock(return_value=resolved),
        ):
            await coordinator._async_auto_heal()

        self.assertEqual(coordinator.last_auto_heal_result, "healed")
        hass.config_entries.async_update_entry.assert_called_once()
        kwargs = hass.config_entries.async_update_entry.call_args.kwargs
        self.assertEqual(kwargs["data"][CONF_IP_ADDRESS], "192.0.2.42")
        self.assertEqual(kwargs["data"][CONF_DEVICE_ID], "192_0_2_10")
        self.assertEqual(kwargs["data"][CONF_WIFI_MAC], "02:00:00:aa:bb:cc")
        self.assertEqual(
            kwargs["data"][CONF_BLE_ADDRESS], "02:00:00:00:00:0E"
        )
        self.assertEqual(kwargs["unique_id"], "02:00:00:aa:bb:cc")
        hass.config_entries.async_schedule_reload.assert_called_once_with(
            "entry-1"
        )
        hass.bus.async_fire.assert_called_once()

    async def test_same_ip_does_not_reload(self) -> None:
        """A rediscovered but unchanged IP is a no-op."""
        hass = _make_hass()
        entry = _make_entry()
        hass.config_entries.async_entries.return_value = [entry]
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )
        resolved = KettleNetworkInfo(ip="192.0.2.10", method="bluetooth")

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_entry_ip",
            AsyncMock(return_value=resolved),
        ):
            await coordinator._async_auto_heal()

        self.assertEqual(coordinator.last_auto_heal_result, "unchanged")
        hass.config_entries.async_update_entry.assert_not_called()
        hass.config_entries.async_schedule_reload.assert_not_called()

    async def test_conflict_with_another_entry_is_rejected(self) -> None:
        """A candidate IP already used by another entry is not written."""
        hass = _make_hass()
        entry = _make_entry()
        other = MockConfigEntry(
            entry_id="entry-2",
            data={CONF_IP_ADDRESS: "192.0.2.42"},
        )
        hass.config_entries.async_entries.return_value = [entry, other]
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )
        resolved = KettleNetworkInfo(ip="192.0.2.42", method="arp")

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_entry_ip",
            AsyncMock(return_value=resolved),
        ):
            await coordinator._async_auto_heal()

        self.assertEqual(coordinator.last_auto_heal_result, "conflict")
        hass.config_entries.async_update_entry.assert_not_called()

    async def test_discovery_exception_is_contained(self) -> None:
        """An exception during discovery is logged and does not escape."""
        hass = _make_hass()
        entry = _make_entry()
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_entry_ip",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            await coordinator._async_auto_heal()

        self.assertEqual(coordinator.last_auto_heal_result, "error")
        hass.config_entries.async_update_entry.assert_not_called()

    async def test_not_found_result(self) -> None:
        """No reachable candidate is reported without touching the entry."""
        hass = _make_hass()
        entry = _make_entry()
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_entry_ip",
            AsyncMock(return_value=None),
        ):
            await coordinator._async_auto_heal()

        self.assertEqual(coordinator.last_auto_heal_result, "not_found")
        hass.config_entries.async_update_entry.assert_not_called()

    async def test_stop_prevents_future_heals(self) -> None:
        """Unloading the entry stops any further automatic attempts."""
        hass = _make_hass()
        entry = _make_entry()
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )
        coordinator.async_stop_auto_heal()
        coordinator._consecutive_failures = 5

        coordinator._schedule_auto_heal()

        hass.async_create_task.assert_not_called()
        self.assertEqual(coordinator.auto_heal_attempts, 0)

    async def test_disabled_after_start_skips_entry_update(self) -> None:
        """Disabling the option while a heal runs prevents the update."""
        hass = _make_hass()
        entry = _make_entry()
        hass.config_entries.async_entries.return_value = [entry]
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=False
        )

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_entry_ip",
            AsyncMock(),
        ) as resolve_mock:
            await coordinator._async_auto_heal()

        resolve_mock.assert_not_called()
        hass.config_entries.async_update_entry.assert_not_called()

    async def test_identity_learning_stops_without_arp_entry(self) -> None:
        """No entry update happens when ARP has no MAC for the current IP."""
        hass = _make_hass()
        entry = _make_entry()
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )

        with patch(
            "custom_components.staggassistant.kettle_discovery.async_lookup_arp_mac",
            AsyncMock(return_value=None),
        ):
            await coordinator._async_learn_identity()

        hass.config_entries.async_update_entry.assert_not_called()

    async def test_identity_is_learned_from_arp(self) -> None:
        """A legacy entry learns its Wi-Fi MAC from the ARP table."""
        hass = _make_hass()
        entry = _make_entry()
        coordinator = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, config_entry=entry, auto_heal=True
        )

        with patch(
            "custom_components.staggassistant.kettle_discovery.async_lookup_arp_mac",
            AsyncMock(return_value="02:00:00:aa:bb:cc"),
        ):
            await coordinator._async_learn_identity()

        hass.config_entries.async_update_entry.assert_called_once()
        data = hass.config_entries.async_update_entry.call_args.kwargs["data"]
        self.assertEqual(data[CONF_WIFI_MAC], "02:00:00:aa:bb:cc")


class TestAutoHealResolution(unittest.IsolatedAsyncioTestCase):
    """Test the ordered discovery strategies."""

    async def test_stored_ble_address_is_preferred(self) -> None:
        """A stored BLE address is resolved before ARP."""
        hass = _make_hass()
        entry = MockConfigEntry(
            data={CONF_BLE_ADDRESS: "02:00:00:00:00:0E"}
        )
        resolved = KettleNetworkInfo(
            ip="192.0.2.42", ble_address="02:00:00:00:00:0E"
        )

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_kettle",
            AsyncMock(return_value=resolved),
        ) as resolve_mock:
            result = await async_resolve_entry_ip(hass, entry, "192.0.2.10")

        self.assertIs(result, resolved)
        resolve_mock.assert_awaited_once_with(
            hass, "02:00:00:00:00:0E"
        )

    async def test_stored_wifi_mac_uses_arp(self) -> None:
        """A stored Wi-Fi MAC is matched against ARP and validated."""
        hass = _make_hass()
        entry = MockConfigEntry(
            data={CONF_WIFI_MAC: "02:00:00:aa:bb:cc"}
        )

        with patch(
            "custom_components.staggassistant.auto_heal.async_resolve_ip_via_arp_macs",
            AsyncMock(return_value=["192.0.2.42"]),
        ), patch(
            "custom_components.staggassistant.auto_heal.async_validate_kettle",
            AsyncMock(return_value=None),
        ):
            result = await async_resolve_entry_ip(hass, entry, "192.0.2.10")

        self.assertIsNotNone(result)
        self.assertEqual(result.ip, "192.0.2.42")
        self.assertEqual(result.wifi_mac, "02:00:00:aa:bb:cc")

    async def test_legacy_entry_learns_mac_from_old_ip(self) -> None:
        """Without stored identity, the old IP's ARP MAC is used."""
        hass = _make_hass()
        entry = MockConfigEntry(data={})

        with patch(
            "custom_components.staggassistant.auto_heal.async_lookup_arp_mac",
            AsyncMock(return_value="02:00:00:aa:bb:cc"),
        ), patch(
            "custom_components.staggassistant.auto_heal.async_resolve_ip_via_arp_macs",
            AsyncMock(return_value=["192.0.2.42"]),
        ), patch(
            "custom_components.staggassistant.auto_heal.async_validate_kettle",
            AsyncMock(return_value=None),
        ):
            result = await async_resolve_entry_ip(hass, entry, "192.0.2.10")

        self.assertIsNotNone(result)
        self.assertEqual(result.ip, "192.0.2.42")
        self.assertEqual(result.wifi_mac, "02:00:00:aa:bb:cc")

    async def test_single_kettle_fallback(self) -> None:
        """A legacy entry can use the only visible kettle."""
        hass = _make_hass()
        entry = MockConfigEntry(data={})
        hass.config_entries.async_entries.return_value = [entry]
        device = MagicMock(address="02:00:00:00:00:0E", name="EKG-aa-bb-cc")
        resolved = KettleNetworkInfo(
            ip="192.0.2.42", ble_address="02:00:00:00:00:0E"
        )

        with patch(
            "custom_components.staggassistant.auto_heal.async_lookup_arp_mac",
            AsyncMock(return_value=None),
        ), patch(
            "custom_components.staggassistant.auto_heal.find_single_kettle_ble",
            return_value=device,
        ), patch(
            "custom_components.staggassistant.auto_heal.async_resolve_kettle",
            AsyncMock(return_value=resolved),
        ):
            result = await async_resolve_entry_ip(hass, entry, "192.0.2.10")

        self.assertIs(result, resolved)

    async def test_multiple_entries_disable_fallback(self) -> None:
        """Ambiguous multi-kettle setups are never cross-wired."""
        hass = _make_hass()
        entry = MockConfigEntry(entry_id="entry-1", data={})
        other = MockConfigEntry(entry_id="entry-2", data={})
        hass.config_entries.async_entries.return_value = [entry, other]

        with patch(
            "custom_components.staggassistant.auto_heal.async_lookup_arp_mac",
            AsyncMock(return_value=None),
        ), patch(
            "custom_components.staggassistant.auto_heal.find_single_kettle_ble"
        ) as find_mock:
            result = await async_resolve_entry_ip(hass, entry, "192.0.2.10")

        self.assertIsNone(result)
        find_mock.assert_not_called()


class TestAutoHealOptions(unittest.IsolatedAsyncioTestCase):
    """Test the Options checkbox."""

    async def test_auto_heal_can_be_disabled_and_options_are_preserved(
        self,
    ) -> None:
        """Submitting Options stores the toggle and keeps unknown options."""
        entry = MockConfigEntry(
            data={CONF_IP_ADDRESS: "192.0.2.10", CONF_SCAN_INTERVAL: 15},
            options={CONF_SCAN_INTERVAL: 15, "other_option": "keep"},
        )
        flow = StaggAssistantConfigFlow.async_get_options_flow(entry)
        flow.config_entry = entry

        result = await flow.async_step_init(
            {CONF_SCAN_INTERVAL: 30, CONF_AUTO_HEAL: False}
        )

        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"][CONF_SCAN_INTERVAL], 30)
        self.assertFalse(result["data"][CONF_AUTO_HEAL])
        self.assertEqual(result["data"]["other_option"], "keep")


if __name__ == "__main__":
    unittest.main()
