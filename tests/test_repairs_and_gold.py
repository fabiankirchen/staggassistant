"""Tests for Gold-tier repair issues, translated UpdateFailed, and schema validation."""
from __future__ import annotations

from datetime import timedelta
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import tests  # noqa: F401 - installs Home Assistant test stubs
from tests import MockConfigEntry

import voluptuous as vol
from homeassistant.components.repairs import ConfirmRepairFlow
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.staggassistant import async_remove_entry, async_unload_entry
from custom_components.staggassistant.api import (
    StaggConnectionError,
    StaggInvalidResponseError,
    StaggTimeoutError,
)
from custom_components.staggassistant.config_flow import (
    StaggAssistantConfigFlow,
    StaggAssistantOptionsFlow,
)
from custom_components.staggassistant.const import (
    AUTO_REDISCOVERY_COOLDOWN,
    AUTO_REDISCOVERY_FAILURE_THRESHOLD,
    BACKOFF_STEP1_FAILURES,
    BACKOFF_STEP1_SECONDS,
    BACKOFF_STEP2_FAILURES,
    CONF_BLE_ADDRESS,
    CONF_DEVICE_ID,
    CONF_IP_ADDRESS,
    CONF_NAME,
    CONF_SCAN_INTERVAL,
    CONF_WIFI_MAC,
    DOMAIN,
    HEATING_BACKOFF_GRACE_SECONDS,
    ISSUE_KETTLE_UNREACHABLE_PREFIX,
    REPAIR_FAILURE_THRESHOLD,
    REPAIR_MIN_OUTAGE_SECONDS,
    UNREACHABLE_BACKOFF_MAX_SECONDS,
)
from custom_components.staggassistant.coordinator import StaggLinkCoordinator
from custom_components.staggassistant.kettle_discovery import KettleNetworkInfo
from custom_components.staggassistant.repairs import (
    KettleUnreachableRepairFlow,
    async_create_fix_flow,
)


class TestRepairIssuesAndTranslatedErrors(unittest.IsolatedAsyncioTestCase):
    """Test repair issue creation, clearing, fix flow, and UpdateFailed translations."""

    def setUp(self) -> None:
        ir.ISSUES.clear()

    def tearDown(self) -> None:
        ir.ISSUES.clear()

    def _entry(self, entry_id: str = "entry-repair-1") -> MockConfigEntry:
        return MockConfigEntry(
            entry_id=entry_id,
            unique_id="192.0.2.10",
            title="Kitchen Kettle",
            data={
                CONF_IP_ADDRESS: "192.0.2.10",
                CONF_NAME: "Kitchen Kettle",
                CONF_SCAN_INTERVAL: 15,
                CONF_DEVICE_ID: "192_0_2_10",
            },
        )

    async def test_repair_issue_created_after_threshold_and_cleared_on_recovery(
        self,
    ) -> None:
        """Issue appears only after threshold failures AND minimum outage duration, then clears."""
        entry = self._entry()
        coord = StaggLinkCoordinator(
            MagicMock(), "192.0.2.10", 15, storage_key="192_0_2_10", config_entry=entry
        )
        coord._settings_loaded = True
        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggTimeoutError("timeout", translation_key="timeout")
        )

        now = 1000.0
        with patch(
            "custom_components.staggassistant.coordinator.time.monotonic",
            side_effect=lambda: now,
        ):
            # Failures 1..REPAIR_FAILURE_THRESHOLD within a short outage must NOT create an issue
            for _ in range(REPAIR_FAILURE_THRESHOLD):
                with self.assertRaises(UpdateFailed) as ctx:
                    await coord._async_update_data()
                self.assertEqual(ctx.exception.translation_domain, DOMAIN)
                self.assertEqual(ctx.exception.translation_key, "timeout")
                self.assertEqual(
                    ctx.exception.translation_placeholders, {"host": "192.0.2.10"}
                )
                self.assertEqual(ir.ISSUES, {})
                now += 15.0

            # Once minimum outage duration has elapsed, the next failure creates the repair issue
            now = 1000.0 + REPAIR_MIN_OUTAGE_SECONDS + 1.0
            with self.assertRaises(UpdateFailed):
                await coord._async_update_data()

        issue_id = f"{ISSUE_KETTLE_UNREACHABLE_PREFIX}{entry.entry_id}"
        self.assertIn((DOMAIN, issue_id), ir.ISSUES)
        issue = ir.ISSUES[(DOMAIN, issue_id)]
        self.assertTrue(issue["is_fixable"])
        self.assertFalse(issue["is_persistent"])
        self.assertEqual(issue["severity"], ir.IssueSeverity.WARNING)
        self.assertEqual(issue["translation_key"], "kettle_unreachable")
        self.assertEqual(
            issue["translation_placeholders"],
            {"name": "Kitchen Kettle", "ip_address": "192.0.2.10"},
        )
        self.assertEqual(issue["data"], {"entry_id": entry.entry_id})

        # Recovery poll deletes the repair issue, resets counters, and restores base interval
        payload = MagicMock()
        payload.temp_data = {"state": "S_Off", "temp": 25.0, "temp_set": 93.0}
        payload.state_text = None
        payload.settings_text = ""
        coord.client.async_fetch_poll_payload = AsyncMock(return_value=payload)

        data = await coord._async_update_data()
        self.assertEqual(data["temp"], 25.0)
        self.assertEqual(ir.ISSUES, {})
        self.assertEqual(coord._consecutive_failures, 0)
        self.assertIsNone(coord._first_failure_monotonic)
        self.assertEqual(coord.update_interval, timedelta(seconds=15))

    async def test_successful_command_clears_failure_state_and_issue(self) -> None:
        """A successful async_send_command resets failure counters and clears repair issue."""
        entry = self._entry()
        coord = StaggLinkCoordinator(
            MagicMock(), "192.0.2.10", 15, storage_key="192_0_2_10", config_entry=entry
        )
        coord._settings_loaded = True
        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggTimeoutError("timeout")
        )
        now = 1000.0
        with patch(
            "custom_components.staggassistant.coordinator.time.monotonic",
            side_effect=lambda: now,
        ):
            for _ in range(REPAIR_FAILURE_THRESHOLD):
                with self.assertRaises(UpdateFailed):
                    await coord._async_update_data()
            now += REPAIR_MIN_OUTAGE_SECONDS + 1.0
            with self.assertRaises(UpdateFailed):
                await coord._async_update_data()

        issue_id = f"{ISSUE_KETTLE_UNREACHABLE_PREFIX}{entry.entry_id}"
        self.assertIn((DOMAIN, issue_id), ir.ISSUES)

        coord.client.async_send_command = AsyncMock(return_value="OK")
        await coord.async_send_command("ss S_Off")

        self.assertNotIn((DOMAIN, issue_id), ir.ISSUES)
        self.assertEqual(coord._consecutive_failures, 0)
        self.assertIsNone(coord._first_failure_monotonic)
        self.assertEqual(coord.update_interval, timedelta(seconds=15))

    async def test_gentle_polling_backoff_and_recovery(self) -> None:
        """Polling interval stays base for 1..4 failures, steps to 30s at 5, 60s at 10, restores on recovery."""
        entry = self._entry()
        coord = StaggLinkCoordinator(
            MagicMock(), "192.0.2.10", 15, storage_key="192_0_2_10", config_entry=entry
        )
        coord._settings_loaded = True
        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggTimeoutError("timeout")
        )

        now = 100.0
        with patch(
            "custom_components.staggassistant.coordinator.time.monotonic",
            side_effect=lambda: now,
        ):
            for i in range(1, BACKOFF_STEP2_FAILURES + 1):
                with self.assertRaises(UpdateFailed):
                    await coord._async_update_data()
                if i < BACKOFF_STEP1_FAILURES:
                    self.assertEqual(coord.update_interval, timedelta(seconds=15))
                elif i < BACKOFF_STEP2_FAILURES:
                    self.assertEqual(
                        coord.update_interval, timedelta(seconds=BACKOFF_STEP1_SECONDS)
                    )
                else:
                    self.assertEqual(
                        coord.update_interval,
                        timedelta(seconds=UNREACHABLE_BACKOFF_MAX_SECONDS),
                    )
                now += 15.0

        # Updating base interval while failing respects backoff
        coord.set_base_scan_interval(20)
        self.assertEqual(coord._base_scan_interval, 20)
        self.assertEqual(
            coord.update_interval, timedelta(seconds=UNREACHABLE_BACKOFF_MAX_SECONDS)
        )

        # Recovery restores the newly configured base interval
        coord.async_clear_repair_issue()
        self.assertEqual(coord.update_interval, timedelta(seconds=20))

    async def test_heating_grace_keeps_base_interval_and_defers_rediscovery(
        self,
    ) -> None:
        """Active heating dropouts keep base interval and defer BLE rediscovery until grace expires."""
        entry = MockConfigEntry(
            entry_id="entry-heat-1",
            unique_id="02:00:00:aa:bb:cc",
            title="EKG-aa-bb-cc",
            data={
                CONF_IP_ADDRESS: "192.0.2.10",
                CONF_NAME: "EKG-aa-bb-cc",
                CONF_SCAN_INTERVAL: 15,
                CONF_DEVICE_ID: "02_00_00_aa_bb_cc",
                CONF_WIFI_MAC: "02:00:00:aa:bb:cc",
                CONF_BLE_ADDRESS: "02:00:00:00:00:0E",
            },
        )
        hass = MagicMock()
        hass.config_entries.async_entries.return_value = [entry]
        coord = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, storage_key="02_00_00_aa_bb_cc", config_entry=entry
        )
        coord._settings_loaded = True
        coord.data = {"mode": "S_StartupToTempr"}
        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggTimeoutError("timeout")
        )

        now = 2000.0
        with patch(
            "custom_components.staggassistant.coordinator.time.monotonic",
            side_effect=lambda: now,
        ), patch(
            "custom_components.staggassistant.coordinator.async_resolve_kettle",
            AsyncMock(return_value=None),
        ) as mock_resolve:
            for _ in range(BACKOFF_STEP2_FAILURES):
                with self.assertRaises(UpdateFailed):
                    await coord._async_update_data()
                self.assertEqual(coord.update_interval, timedelta(seconds=15))
                mock_resolve.assert_not_awaited()
                now += 15.0

            # Once grace window expires, next failure applies backoff and triggers rediscovery
            now = 2000.0 + HEATING_BACKOFF_GRACE_SECONDS + 1.0
            with self.assertRaises(UpdateFailed):
                await coord._async_update_data()
            self.assertEqual(
                coord.update_interval,
                timedelta(seconds=UNREACHABLE_BACKOFF_MAX_SECONDS),
            )
            mock_resolve.assert_awaited_once_with(hass, "02:00:00:00:00:0E")

    async def test_auto_rediscover_ip_via_ble_updates_entry_and_skips_repair(
        self,
    ) -> None:
        """Repeated failures with ble_address trigger BLE rediscovery, update IP, and skip repair issue."""
        entry = MockConfigEntry(
            entry_id="entry-ble-1",
            unique_id="02:00:00:aa:bb:cc",
            title="EKG-aa-bb-cc",
            data={
                CONF_IP_ADDRESS: "192.0.2.10",
                CONF_NAME: "EKG-aa-bb-cc",
                CONF_SCAN_INTERVAL: 15,
                CONF_DEVICE_ID: "02_00_00_aa_bb_cc",
                CONF_WIFI_MAC: "02:00:00:aa:bb:cc",
                CONF_BLE_ADDRESS: "02:00:00:00:00:0E",
            },
        )
        hass = MagicMock()
        hass.config_entries.async_entries.return_value = [entry]
        coord = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, storage_key="02_00_00_aa_bb_cc", config_entry=entry
        )
        coord._settings_loaded = True
        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggTimeoutError("timeout")
        )

        resolved = KettleNetworkInfo(
            ip="192.0.2.42",
            wifi_mac="02:00:00:aa:bb:cc",
            ble_address="02:00:00:00:00:0E",
            name="EKG-aa-bb-cc",
            firmware="1.2.26",
            method="bluetooth",
        )
        now = 500.0
        with patch(
            "custom_components.staggassistant.coordinator.time.monotonic",
            side_effect=lambda: now,
        ), patch(
            "custom_components.staggassistant.coordinator.async_resolve_kettle",
            AsyncMock(return_value=resolved),
        ) as mock_resolve:
            for _ in range(AUTO_REDISCOVERY_FAILURE_THRESHOLD - 1):
                with self.assertRaises(UpdateFailed):
                    await coord._async_update_data()
                mock_resolve.assert_not_awaited()

            # Triggering threshold resolves new IP and schedules reload without creating repair issue
            with self.assertRaises(UpdateFailed):
                await coord._async_update_data()

        mock_resolve.assert_awaited_once_with(hass, "02:00:00:00:00:0E")
        hass.config_entries.async_update_entry.assert_called_once()
        updated_data = hass.config_entries.async_update_entry.call_args.kwargs["data"]
        self.assertEqual(updated_data[CONF_IP_ADDRESS], "192.0.2.42")
        self.assertEqual(updated_data[CONF_DEVICE_ID], "02_00_00_aa_bb_cc")
        hass.config_entries.async_schedule_reload.assert_called_once_with("entry-ble-1")
        self.assertEqual(ir.ISSUES, {})
        self.assertEqual(coord._consecutive_failures, 0)

    async def test_auto_rediscover_ip_via_arp_respects_cooldown_and_conflicts(
        self,
    ) -> None:
        """ARP fallback resolves changed IP, respects cooldown, and skips conflicting entries."""
        entry = MockConfigEntry(
            entry_id="entry-arp-1",
            unique_id="02:00:00:aa:bb:cc",
            title="EKG-aa-bb-cc",
            data={
                CONF_IP_ADDRESS: "192.0.2.10",
                CONF_NAME: "EKG-aa-bb-cc",
                CONF_SCAN_INTERVAL: 15,
                CONF_DEVICE_ID: "02_00_00_aa_bb_cc",
                CONF_WIFI_MAC: "02:00:00:aa:bb:cc",
            },
        )
        conflict_entry = MockConfigEntry(
            entry_id="entry-conflict",
            unique_id="192.0.2.99",
            data={CONF_IP_ADDRESS: "192.0.2.99"},
        )
        hass = MagicMock()
        hass.config_entries.async_entries.return_value = [entry, conflict_entry]
        coord = StaggLinkCoordinator(
            hass, "192.0.2.10", 15, storage_key="02_00_00_aa_bb_cc", config_entry=entry
        )
        coord._settings_loaded = True
        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggTimeoutError("timeout")
        )

        now = 1000.0
        with patch(
            "custom_components.staggassistant.coordinator.time.monotonic",
            side_effect=lambda: now,
        ), patch(
            "custom_components.staggassistant.coordinator.async_resolve_ip_via_arp",
            AsyncMock(return_value=["192.0.2.99"]),
        ) as mock_arp, patch(
            "custom_components.staggassistant.coordinator.async_validate_kettle",
            AsyncMock(return_value=None),
        ):
            for _ in range(AUTO_REDISCOVERY_FAILURE_THRESHOLD):
                with self.assertRaises(UpdateFailed):
                    await coord._async_update_data()
            mock_arp.assert_awaited_once()
            hass.config_entries.async_update_entry.assert_not_called()

            # Within cooldown: ARP must NOT run again
            now += 30.0
            with self.assertRaises(UpdateFailed):
                await coord._async_update_data()
            mock_arp.assert_awaited_once()

            # After cooldown with non-conflicting IP: entry updates and reloads
            now += AUTO_REDISCOVERY_COOLDOWN + 1.0
            mock_arp.return_value = ["192.0.2.77"]
            with self.assertRaises(UpdateFailed):
                await coord._async_update_data()
            self.assertEqual(mock_arp.await_count, 2)
            hass.config_entries.async_update_entry.assert_called_once()
            self.assertEqual(
                hass.config_entries.async_update_entry.call_args.kwargs["data"][
                    CONF_IP_ADDRESS
                ],
                "192.0.2.77",
            )
            hass.config_entries.async_schedule_reload.assert_called_once_with(
                "entry-arp-1"
            )

    async def test_translated_update_failed_for_connection_and_invalid_response(
        self,
    ) -> None:
        """UpdateFailed raises translated exceptions for connection and response errors."""
        entry = self._entry()
        coord = StaggLinkCoordinator(
            MagicMock(), "192.0.2.10", 15, storage_key="192_0_2_10", config_entry=entry
        )
        coord._settings_loaded = True

        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggConnectionError("refused", translation_key="connection_error")
        )
        with self.assertRaises(UpdateFailed) as conn_ctx:
            await coord._async_update_data()
        self.assertEqual(conn_ctx.exception.translation_domain, DOMAIN)
        self.assertEqual(conn_ctx.exception.translation_key, "connection_error")
        self.assertEqual(
            conn_ctx.exception.translation_placeholders,
            {"host": "192.0.2.10", "error": "refused"},
        )

        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggInvalidResponseError("bad html")
        )
        with self.assertRaises(UpdateFailed) as resp_ctx:
            await coord._async_update_data()
        self.assertEqual(resp_ctx.exception.translation_domain, DOMAIN)
        self.assertEqual(resp_ctx.exception.translation_key, "invalid_response")
        self.assertEqual(
            resp_ctx.exception.translation_placeholders, {"error": "bad html"}
        )

    async def test_unload_and_remove_clean_up_repair_issues(self) -> None:
        """Unloading and removing a config entry deletes active repair issues."""
        entry = self._entry()
        coord = StaggLinkCoordinator(
            MagicMock(), "192.0.2.10", 15, storage_key="192_0_2_10", config_entry=entry
        )
        coord._settings_loaded = True
        coord.client.async_fetch_poll_payload = AsyncMock(
            side_effect=StaggTimeoutError("timeout")
        )
        now = 1000.0
        with patch(
            "custom_components.staggassistant.coordinator.time.monotonic",
            side_effect=lambda: now,
        ):
            for _ in range(REPAIR_FAILURE_THRESHOLD):
                with self.assertRaises(UpdateFailed):
                    await coord._async_update_data()
            now += REPAIR_MIN_OUTAGE_SECONDS + 1.0
            with self.assertRaises(UpdateFailed):
                await coord._async_update_data()

        issue_id = f"{ISSUE_KETTLE_UNREACHABLE_PREFIX}{entry.entry_id}"
        self.assertIn((DOMAIN, issue_id), ir.ISSUES)

        entry.runtime_data = coord
        hass = MagicMock()
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        await async_unload_entry(hass, entry)
        self.assertNotIn((DOMAIN, issue_id), ir.ISSUES)

        # Re-create issue to test async_remove_entry cleanup path directly
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            translation_key="kettle_unreachable",
            data={"entry_id": entry.entry_id},
        )
        with patch("custom_components.staggassistant.Store") as mock_store_cls:
            mock_store_cls.return_value.async_remove = AsyncMock()
            await async_remove_entry(hass, entry)
        self.assertNotIn((DOMAIN, issue_id), ir.ISSUES)

    async def test_repair_fix_flow_updates_ip_preserves_device_id_and_handles_errors(
        self,
    ) -> None:
        """KettleUnreachableRepairFlow validates input, prevents conflicts, and reloads."""
        entry = self._entry()
        other = MockConfigEntry(
            entry_id="entry-other",
            unique_id="192.0.2.99",
            data={CONF_IP_ADDRESS: "192.0.2.99"},
        )
        issue_id = f"{ISSUE_KETTLE_UNREACHABLE_PREFIX}{entry.entry_id}"

        flow = await async_create_fix_flow(
            MagicMock(), issue_id, {"entry_id": entry.entry_id}
        )
        self.assertIsInstance(flow, KettleUnreachableRepairFlow)
        flow.hass.config_entries.async_get_entry.return_value = entry
        flow.hass.config_entries.async_entries.return_value = [entry, other]

        # Initial step shows confirm form with current IP
        form = await flow.async_step_init()
        self.assertEqual(form["type"], "form")
        self.assertEqual(form["step_id"], "confirm")
        self.assertEqual(
            form["description_placeholders"],
            {"name": "Kitchen Kettle", "ip_address": "192.0.2.10"},
        )

        # Invalid host error
        with patch(
            "custom_components.staggassistant.repairs.async_validate_kettle",
            AsyncMock(return_value="invalid_host"),
        ):
            bad_res = await flow.async_step_confirm({CONF_IP_ADDRESS: "127.0.0.1"})
        self.assertEqual(bad_res["errors"], {CONF_IP_ADDRESS: "invalid_host"})

        # Conflict error
        with patch(
            "custom_components.staggassistant.repairs.async_validate_kettle",
            AsyncMock(return_value=None),
        ):
            conflict_res = await flow.async_step_confirm(
                {CONF_IP_ADDRESS: "192.0.2.99"}
            )
        self.assertEqual(conflict_res["errors"], {"base": "already_configured"})

        # Valid new IP updates entry, preserves CONF_DEVICE_ID, and schedules reload
        with patch(
            "custom_components.staggassistant.repairs.async_validate_kettle",
            AsyncMock(return_value=None),
        ):
            ok_res = await flow.async_step_confirm({CONF_IP_ADDRESS: "192.0.2.50"})
        self.assertEqual(ok_res["type"], "create_entry")
        kwargs = flow.hass.config_entries.async_update_entry.call_args.kwargs
        self.assertEqual(kwargs["data"][CONF_IP_ADDRESS], "192.0.2.50")
        self.assertEqual(kwargs["data"][CONF_DEVICE_ID], "192_0_2_10")
        self.assertEqual(kwargs["unique_id"], "192.0.2.50")
        flow.hass.config_entries.async_schedule_reload.assert_called_once_with(
            entry.entry_id
        )

    async def test_repair_flow_missing_entry_and_unknown_issue_fallback(self) -> None:
        """Missing entry closes repair cleanly; unknown issue_id falls back to ConfirmRepairFlow."""
        flow = await async_create_fix_flow(
            MagicMock(), f"{ISSUE_KETTLE_UNREACHABLE_PREFIX}missing", None
        )
        flow.hass.config_entries.async_get_entry.return_value = None
        res = await flow.async_step_confirm()
        self.assertEqual(res["type"], "create_entry")

        fallback = await async_create_fix_flow(MagicMock(), "some_other_issue", None)
        self.assertIsInstance(fallback, ConfirmRepairFlow)


class TestRealSchemaValidation(unittest.IsolatedAsyncioTestCase):
    """Verify config/options flow schemas enforce bounds and required fields via voluptuous."""

    async def test_manual_and_options_schemas_validate_inputs(self) -> None:
        """Schemas reject missing fields or out-of-range scan intervals and accept valid ones."""
        config_flow = StaggAssistantConfigFlow()
        manual_form = await config_flow.async_step_manual()
        manual_schema = manual_form["data_schema"]

        with self.assertRaises(vol.Invalid):
            manual_schema({})
        with self.assertRaises(vol.Invalid):
            manual_schema({CONF_IP_ADDRESS: "192.0.2.10", CONF_SCAN_INTERVAL: 4})
        with self.assertRaises(vol.Invalid):
            manual_schema({CONF_IP_ADDRESS: "192.0.2.10", CONF_SCAN_INTERVAL: 121})

        parsed_manual = manual_schema({CONF_IP_ADDRESS: "192.0.2.10", CONF_SCAN_INTERVAL: "30"})
        self.assertEqual(parsed_manual[CONF_SCAN_INTERVAL], 30)
        self.assertEqual(parsed_manual[CONF_NAME], "Stagg Kettle")

        options_flow = StaggAssistantOptionsFlow()
        options_flow.config_entry = MockConfigEntry(data={CONF_IP_ADDRESS: "192.0.2.10"})
        options_form = await options_flow.async_step_init()
        options_schema = options_form["data_schema"]

        with self.assertRaises(vol.Invalid):
            options_schema({CONF_SCAN_INTERVAL: 2})
        with self.assertRaises(vol.Invalid):
            options_schema({CONF_SCAN_INTERVAL: 180})
        self.assertEqual(options_schema({CONF_SCAN_INTERVAL: "20"})[CONF_SCAN_INTERVAL], 20)


if __name__ == "__main__":
    unittest.main()
