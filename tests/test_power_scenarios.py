"""Power scenarios against a simulated TV, using real entity and key handlers.

The simulator deliberately separates panel power from API availability and can
ignore WOL until shutdown finishes. It is a model, not a claim about all TVs.
"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from ucapi import StatusCodes, media_player
from ucapi.media_player import States
from ucapi.remote import Commands

from const import SamsungConfig
from media_player import SamsungMediaPlayer
from remote import SamsungRemote
from tv import SamsungTv

_REAL_SLEEP = asyncio.sleep


class SimulatedTv:
    """Model a regular TV that remains API-accessible for 65 seconds after Off."""

    def __init__(self):
        self.panel_on = True
        self.elapsed = 0
        self.listening_until = 0
        self.wol_while_listening = False
        self.wol_enabled = True
        self.power_keys = []
        self.wol_attempts = []

    def is_alive(self):
        return self.panel_on or self.elapsed < self.listening_until

    def external_off(self):
        self.panel_on = False
        self.listening_until = self.elapsed + 65

    def info(self):
        return {"device": {"PowerState": "on" if self.panel_on else "off"}}

    async def send_command(self, command):
        if not self.is_alive():
            raise AssertionError("A key was sent to a simulated TV with no API connection")
        if command.as_dict()["params"]["DataOfCmd"] != "KEY_POWER":
            raise AssertionError("Unexpected non-power key in power scenario")
        self.power_keys.append(self.elapsed)
        if self.panel_on:
            self.external_off()
        else:
            self.panel_on = True

    def wake(self, _mac):
        self.wol_attempts.append(self.elapsed)
        if self.wol_enabled and (not self.is_alive() or self.wol_while_listening):
            self.panel_on = True

    async def sleep(self, seconds):
        self.elapsed += seconds
        await _REAL_SLEEP(0)


class PowerScenarioTests(unittest.IsolatedAsyncioTestCase):
    """Assert physical-model outcomes, not just the driver's optimistic On state."""

    async def asyncSetUp(self):
        self.hardware = SimulatedTv()
        base_time = datetime.now(UTC)
        hardware = self.hardware

        class ScenarioClock(datetime):
            @classmethod
            def now(cls, tz=None):
                current = base_time + timedelta(seconds=hardware.elapsed)
                return current.astimezone(tz) if tz else current.replace(tzinfo=None)

        for patcher in (
            patch("tv.datetime", ScenarioClock),
            patch("tv.asyncio.sleep", side_effect=self.hardware.sleep),
            patch("tv.wakeonlan.wake", side_effect=self.hardware.wake),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        self.config = SamsungConfig("tv", "TV", "token", "192.0.2.1", mac_address="AA:BB:CC:DD:EE:FF")
        self.tv = SamsungTv(self.config, loop=asyncio.get_running_loop())
        self.client = MagicMock()
        self.client.is_alive.side_effect = self.hardware.is_alive
        self.client.close = AsyncMock()
        self.client.send_command = AsyncMock(side_effect=self.hardware.send_command)
        self.tv._client = self.client
        self.tv.get_device_info = MagicMock(side_effect=self.hardware.info)
        self.published = []
        self.tv.push_update = MagicMock(side_effect=lambda: self.published.append(self.tv.state))

        async def connect():
            self.tv._client = self.client
            self.tv.get_power_state()
            return self.hardware.is_alive()

        # Replace connection I/O only; retain the real reconnect, send_key,
        # WOL loop, power transitions and both entity command handlers.
        self.tv.connect = AsyncMock(side_effect=connect)
        self.remote = SamsungRemote(self.config, self.tv)
        self.player = SamsungMediaPlayer(self.config, self.tv)
        self.tv.get_power_state()

    async def asyncTearDown(self):
        await self.tv.close()

    async def command(self, target, entity="remote"):
        if entity == "remote":
            result = await self.remote.handle_command(
                Commands.TOGGLE if target is None else Commands.ON if target else Commands.OFF
            )
        else:
            result = await self.player.media_player_cmd_handler(
                self.player,
                media_player.Commands.TOGGLE if target is None else (
                    media_player.Commands.ON if target else media_player.Commands.OFF
                ),
                None,
                None,
            )
        self.assertEqual(result, StatusCodes.OK)

    async def finish_wake(self):
        task = self.tv._power_on_task
        if task:
            await task

    async def test_shutdown_reversal_wakes_even_when_wol_is_ignored(self):
        for reports_power in (False, True):
            with self.subTest(reports_power=reports_power):
                self.config.reports_power_state = reports_power
                before = len(self.hardware.power_keys)
                await self.command(False)
                self.assertFalse(self.hardware.panel_on)
                self.assertTrue(self.hardware.is_alive())
                self.hardware.elapsed += 1
                await self.command(True)
                await self.finish_wake()
                self.assertTrue(self.hardware.panel_on)
                self.assertTrue(self.tv.power_on_in_progress)
                # One Off key and one immediate shutdown-cancellation key.
                self.assertEqual(len(self.hardware.power_keys) - before, 2)
                self.assertTrue(self.hardware.wol_attempts)
                self.hardware.elapsed += 20
                self.tv.get_power_state()
                self.assertEqual(self.tv.state, States.ON)

    async def test_rapid_reversals_across_remote_and_media_player(self):
        for reports_power in (False, True):
            with self.subTest(reports_power=reports_power):
                self.config.reports_power_state = reports_power
                before = len(self.hardware.power_keys)
                for _ in range(3):
                    await self.command(False, "media_player")
                    self.assertFalse(self.hardware.panel_on)
                    await self.command(True)
                    self.assertTrue(self.hardware.panel_on)
                    # Off can interrupt before even the first WOL iteration.
                await self.command(False)
                self.assertFalse(self.hardware.panel_on)
                self.assertIsNone(self.tv._power_on_task)
                self.assertFalse(self.tv.power_on_in_progress)
                self.assertEqual(len(self.hardware.power_keys) - before, 7)
                await self.command(True)
                await self.finish_wake()
                self.assertTrue(self.hardware.panel_on)

    async def test_duplicate_commands_from_both_entities_do_not_double_toggle(self):
        self.config.reports_power_state = True
        await asyncio.gather(self.command(False), self.command(False, "media_player"))
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(len(self.hardware.power_keys), 1)
        await asyncio.gather(self.command(True), self.command(True, "media_player"))
        await self.finish_wake()
        self.assertTrue(self.hardware.panel_on)
        self.assertEqual(len(self.hardware.power_keys), 2)

    async def test_external_off_cleanup_then_restart_after_socket_closes(self):
        for reports_power in (False, True):
            with self.subTest(reports_power=reports_power):
                self.config.reports_power_state = reports_power
                self.hardware.external_off()
                # Observation is explicitly triggered: the driver has no
                # continuous external-power monitor in this code path.
                self.hardware.elapsed += 66
                self.tv.get_power_state()
                self.assertEqual(self.tv.state, States.OFF)
                before = len(self.hardware.power_keys)
                await self.command(False)  # Activity cleanup while already Off.
                self.assertEqual(len(self.hardware.power_keys), before)
                self.published.clear()
                await self.command(True)
                await self.finish_wake()
                self.assertTrue(self.hardware.panel_on)
                self.assertNotIn(States.OFF, self.published)
                self.assertEqual(len(self.hardware.power_keys), before)

    async def test_external_off_cleanup_rechecks_stale_on_without_toggling(self):
        self.config.reports_power_state = True
        self.hardware.external_off()
        # The driver still remembers On when activity cleanup arrives.
        self.assertEqual(self.tv.state, States.ON)
        await self.command(False, "media_player")
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(self.tv.state, States.OFF)
        self.assertEqual(self.hardware.power_keys, [])
        self.assertFalse(self.tv.power_off_in_progress)

    async def test_external_off_restart_while_listening_if_wol_is_supported(self):
        self.config.reports_power_state = True
        self.hardware.wol_while_listening = True
        self.hardware.external_off()
        self.tv.get_power_state()
        self.assertEqual(self.tv.state, States.OFF)
        await self.command(False)  # Cleanup must not accidentally wake it.
        self.published.clear()
        await self.command(True)
        await self.finish_wake()
        await self.command(True, "media_player")
        self.assertTrue(self.hardware.panel_on)
        self.assertNotIn(States.OFF, self.published)
        self.assertEqual(self.hardware.power_keys, [])
        self.hardware.elapsed += 180
        self.tv.get_power_state()
        self.assertTrue(self.hardware.panel_on)
        self.assertEqual(self.tv.state, States.ON)

    async def test_toggle_interrupts_wake_without_waiting_for_deadline(self):
        await self.command(False)
        await self.command(True)
        await self.command(None)
        self.assertFalse(self.hardware.panel_on)
        self.assertFalse(self.tv.power_on_in_progress)
        self.assertEqual(len(self.hardware.power_keys), 3)
        self.hardware.elapsed += 180
        self.tv.get_power_state()
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(self.tv.state, States.OFF)

    async def test_off_cancels_cold_wake_before_first_packet(self):
        self.config.reports_power_state = True
        self.hardware.external_off()
        self.hardware.elapsed += 66
        self.tv.get_power_state()
        await self.command(True)
        await self.command(False)
        await self.finish_wake()
        self.assertEqual(self.hardware.wol_attempts, [])
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(self.tv.state, States.OFF)

    async def test_off_interrupts_cold_wake_after_first_packet(self):
        self.config.reports_power_state = True
        self.hardware.external_off()
        self.hardware.elapsed += 66
        self.tv.get_power_state()
        await self.command(True)
        await _REAL_SLEEP(0)  # WOL has been sent; its observation is still pending.
        self.assertTrue(self.hardware.panel_on)
        await self.command(False)
        await self.finish_wake()
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(len(self.hardware.wol_attempts), 1)
        self.assertEqual(len(self.hardware.power_keys), 1)
        self.assertEqual(self.tv.state, States.OFF)

    async def test_transient_off_report_after_restart_does_not_end_activity_or_toggle(self):
        self.config.reports_power_state = True
        self.hardware.wol_while_listening = True
        self.hardware.external_off()
        self.tv.get_power_state()
        self.published.clear()
        await self.command(True)
        await self.finish_wake()
        with patch.object(self.tv, "get_device_info", return_value={"device": {"PowerState": "off"}}):
            self.tv.get_power_state()
            await self.command(True, "media_player")
        self.assertTrue(self.hardware.panel_on)
        self.assertNotIn(States.OFF, self.published)
        self.assertEqual(self.hardware.power_keys, [])
        self.hardware.elapsed += 180
        self.tv.get_power_state()
        self.assertEqual(self.tv.state, States.ON)

    async def test_known_limit_external_off_with_live_api_and_ignored_wol(self):
        """Characterize an unresolved case; this is NOT a successful wake test."""
        self.config.reports_power_state = True
        self.hardware.external_off()
        self.tv.get_power_state()
        self.assertEqual(self.tv.state, States.OFF)
        await self.command(False)
        await self.command(True)
        await self.finish_wake()
        self.assertEqual(len(self.hardware.wol_attempts), 8)
        self.assertEqual(self.hardware.power_keys, [])
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(self.tv.state, States.OFF)

    async def test_known_limit_live_socket_cannot_reveal_external_off_without_rest(self):
        """Connectivity alone cannot distinguish a lingering API from screen On."""
        self.hardware.external_off()
        self.tv.get_power_state()
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(self.tv.state, States.ON)
        await self.command(True)
        self.assertFalse(self.hardware.panel_on)
        self.assertEqual(self.hardware.power_keys, [])
        self.assertEqual(self.hardware.wol_attempts, [])

    async def test_known_limit_late_activity_off_is_indistinguishable_from_user_off(self):
        self.config.reports_power_state = True
        await self.command(False)
        await self.command(True)
        await self.finish_wake()
        self.assertTrue(self.hardware.panel_on)
        await self.command(False, "media_player")  # Late activity cleanup.
        self.assertFalse(self.hardware.panel_on)
        self.assertFalse(self.tv.power_on_in_progress)
