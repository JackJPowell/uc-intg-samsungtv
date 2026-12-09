"""Regression coverage for input selection, discrete power and held keys.

:license: Mozilla Public License Version 2.0, see LICENSE for more details.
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


class ControlTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the public entity commands against a device with mocked transports."""

    async def asyncSetUp(self):
        self.config = SamsungConfig("tv", "TV", "token", "192.0.2.1", mac_address="AA:BB:CC:DD:EE:FF")
        self.tv = SamsungTv(self.config, loop=asyncio.get_running_loop())
        self.tv.push_update = MagicMock()
        self.tv.send_key = AsyncMock()
        self.player = SamsungMediaPlayer(self.config, self.tv)
        self.remote = SamsungRemote(self.config, self.tv)

    async def asyncTearDown(self):
        await self.tv.close()

    async def test_local_sources_reach_key_fallback(self):
        for source, key in (("HDMI", "KEY_HDMI"), ("HDMI2", "KEY_HDMI2"), ("TV", "KEY_TV")):
            with self.subTest(source=source):
                self.tv.send_key.reset_mock()
                result = await self.player.media_player_cmd_handler(
                    self.player, media_player.Commands.SELECT_SOURCE, {"source": source}, None
                )
                self.assertEqual(result, StatusCodes.OK)
                self.tv.send_key.assert_awaited_once_with(key)

    async def test_unknown_source_is_rejected(self):
        self.assertFalse(await self.tv.select_option("unknown"))
        self.tv.send_key.assert_not_awaited()

    async def test_mapped_source_keeps_smartthings_routing(self):
        self.tv._input_source_map = {"HDMI2 - Console": "HDMI2"}
        self.tv._input_source_labels = {"HDMI2": "HDMI2 - Console"}
        with patch.object(self.tv, "set_input_source_smartthings", new_callable=AsyncMock, return_value=True) as send:
            self.assertTrue(await self.tv.select_option("HDMI2 - Console"))
        send.assert_awaited_once_with("HDMI2")

    async def test_repeated_off_during_shutdown_does_not_wake(self):
        self.tv._power_state = States.OFF
        self.tv._end_of_power_off = datetime.now(UTC) + timedelta(seconds=65)
        with patch.object(self.tv, "power_on_wol", new_callable=AsyncMock) as wake:
            await self.tv.toggle_power(False)
            if self.tv._power_on_task:
                await self.tv._power_on_task
        self.tv.send_key.assert_not_awaited()
        wake.assert_not_awaited()
        self.assertEqual(self.tv.state, States.OFF)

    async def test_off_when_already_off_does_not_toggle(self):
        self.tv._power_state = States.OFF
        await self.tv.toggle_power(False)
        self.tv.send_key.assert_not_awaited()

    async def test_concurrent_off_commands_send_only_once(self):
        self.tv._power_state = States.ON
        self.tv._client = MagicMock()
        self.tv._client.is_alive.return_value = True
        self.tv._client.close = AsyncMock()

        async def send(*args, **kwargs):
            await asyncio.sleep(0)

        self.tv.send_key.side_effect = send
        await asyncio.gather(self.tv.toggle_power(False), self.tv.toggle_power(False))
        self.tv.send_key.assert_awaited_once_with("KEY_POWER")

    async def test_remote_discrete_power_returns_success(self):
        with patch.object(self.tv, "toggle_power", new_callable=AsyncMock) as power:
            result = await self.remote.handle_command(Commands.ON)
        self.assertEqual(result, StatusCodes.OK)
        power.assert_awaited_once_with(True)

    async def test_explicit_playback_holds_use_local_press_release(self):
        self.tv.send_smartthings_command = AsyncMock(return_value=True)
        for command, key in (("fast_forward", "KEY_FF"), ("rewind", "KEY_REWIND")):
            with self.subTest(command=command):
                self.tv.send_key.reset_mock()
                result = await self.remote.handle_command(Commands.SEND_CMD, {"command": command, "hold": 800})
                self.assertEqual(result, StatusCodes.OK)
                self.tv.send_key.assert_awaited_once_with(key, hold_time=800)
        self.tv.send_smartthings_command.assert_not_awaited()

    async def test_volume_slider_reaches_device(self):
        with patch.object(self.tv, "set_volume", new_callable=AsyncMock, return_value=True) as volume:
            result = await self.player.media_player_cmd_handler(
                self.player, media_player.Commands.VOLUME, {"volume": 25}, None
            )
        self.assertEqual(result, StatusCodes.OK)
        volume.assert_awaited_once_with(25)

    async def test_playback_clicks_keep_smartthings_routing(self):
        self.tv.send_smartthings_command = AsyncMock(return_value=True)
        await self.remote.handle_command(Commands.SEND_CMD, {"command": "fast_forward"})
        self.tv.send_smartthings_command.assert_awaited_once_with("fast_forward")
        self.tv.send_key.assert_not_awaited()

    async def test_volume_commands_reject_invalid_or_unavailable_values(self):
        for value in (None, -1, 101, True, "25", 25.5):
            with self.subTest(value=value):
                result = await self.player.media_player_cmd_handler(
                    self.player, media_player.Commands.VOLUME, {"volume": value}, None
                )
                self.assertEqual(result, StatusCodes.BAD_REQUEST)
        result = await self.player.media_player_cmd_handler(
            self.player, media_player.Commands.VOLUME, {"volume": 25}, None
        )
        self.assertEqual(result, StatusCodes.SERVICE_UNAVAILABLE)
        result = await self.remote.command(Commands.SEND_CMD, {"command": "volume", "volume": 25}, websocket=None)
        self.assertEqual(result, StatusCodes.SERVICE_UNAVAILABLE)

    async def test_on_when_already_on_does_not_toggle(self):
        self.tv._power_state = States.ON
        self.tv._client = MagicMock()
        self.tv._client.is_alive.return_value = True
        self.tv._client.close = AsyncMock()
        await self.tv.toggle_power(True)
        self.tv.send_key.assert_not_awaited()

    async def test_power_on_during_shutdown_still_wakes(self):
        self.tv._power_state = States.OFF
        self.tv._end_of_power_off = datetime.now(UTC) + timedelta(seconds=65)
        self.tv._client = MagicMock()
        self.tv._client.is_alive.return_value = True
        self.tv._client.close = AsyncMock()
        with patch.object(self.tv, "power_on_wol", new_callable=AsyncMock) as wake:
            await self.tv.toggle_power(True)
            await self.tv._power_on_task
        self.assertEqual(self.tv.state, States.ON)
        wake.assert_awaited_once()
        self.tv.send_key.assert_awaited_once_with("KEY_POWER")
        self.assertTrue(self.tv.power_on_in_progress)

    def configure_rest_power(self, state):
        self.config.reports_power_state = True
        self.tv.get_device_info = MagicMock(return_value={"device": {"PowerState": state}})
        self.tv._client = MagicMock()
        self.tv._client.is_alive.return_value = True
        self.tv._client.close = AsyncMock()

    async def test_standby_wake_deduplicates_on_but_allows_immediate_off(self):
        self.configure_rest_power("standby")
        self.tv.check_connection_and_reconnect = AsyncMock()
        await self.tv.toggle_power(True)
        self.tv.get_power_state()  # Lagging standby observation.
        await self.tv.toggle_power(True)
        self.tv.send_key.assert_awaited_once_with("KEY_POWER")
        self.tv.get_device_info.return_value = {"device": {"PowerState": "on"}}
        await self.tv.toggle_power(False)
        self.assertEqual(self.tv.send_key.await_count, 2)
        self.assertFalse(self.tv.power_on_in_progress)
        self.assertEqual(self.tv.state, States.OFF)

    async def test_external_shutdown_restart_uses_fresh_state(self):
        self.configure_rest_power("off")
        self.tv._power_state = States.ON  # Cached before external shutdown.
        with patch.object(self.tv, "power_on_wol", new_callable=AsyncMock) as wake:
            await self.tv.toggle_power(True)
            await self.tv._power_on_task
        wake.assert_awaited_once()
        self.tv.send_key.assert_not_awaited()
        self.tv.get_device_info.return_value = {"device": {"PowerState": "on"}}
        self.tv.check_connection_and_reconnect = AsyncMock()
        await self.tv.toggle_power(False)  # No wait for the startup deadline.
        self.tv.send_key.assert_awaited_once_with("KEY_POWER")
        self.assertEqual(self.tv.state, States.OFF)

    async def test_off_rechecks_state_after_reconnect(self):
        self.configure_rest_power("on")

        async def reconnect():
            self.tv.get_device_info.return_value = {"device": {"PowerState": "off"}}

        self.tv.check_connection_and_reconnect = AsyncMock(side_effect=reconnect)
        await self.tv.toggle_power(False)
        self.tv.send_key.assert_not_awaited()
        self.assertFalse(self.tv.power_off_in_progress)
        self.assertEqual(self.tv.state, States.OFF)

    async def test_standby_reconnect_finding_on_does_not_toggle(self):
        self.configure_rest_power("standby")

        async def reconnect():
            self.tv.get_device_info.return_value = {"device": {"PowerState": "on"}}

        self.tv.check_connection_and_reconnect = AsyncMock(side_effect=reconnect)
        await self.tv.toggle_power(True)
        self.tv.send_key.assert_not_awaited()
        self.assertIsNone(self.tv._power_on_task)

    async def test_rest_on_clears_shutdown_grace_without_toggle(self):
        self.configure_rest_power("on")
        self.tv._end_of_power_off = datetime.now(UTC) + timedelta(seconds=65)
        await self.tv.toggle_power(True)
        self.tv.send_key.assert_not_awaited()
        self.assertFalse(self.tv.power_off_in_progress)
        self.assertIsNone(self.tv._power_on_task)

    async def test_successful_wol_keeps_guard_and_failed_wol_releases_it(self):
        for physical_state in ("on", "off"):
            with self.subTest(physical_state=physical_state):
                self.configure_rest_power(physical_state)
                self.tv._end_of_power_on = datetime.now(UTC) + timedelta(seconds=17)
                self.tv.check_connection_and_reconnect = AsyncMock()
                with patch("tv.wakeonlan.wake") as wake, patch("tv.asyncio.sleep", new_callable=AsyncMock):
                    await self.tv.power_on_wol()
                self.assertEqual(wake.call_count, 1 if physical_state == "on" else 8)
                self.assertEqual(self.tv.power_on_in_progress, physical_state == "on")
                self.assertEqual(self.tv.state, States.ON if physical_state == "on" else States.OFF)

    async def test_guard_expiry_refreshes_state_and_allows_off(self):
        self.configure_rest_power("standby")
        self.tv.check_connection_and_reconnect = AsyncMock()
        await self.tv.toggle_power(True)
        timer = self.tv._power_on_timer
        self.tv.get_device_info.return_value = {"device": {"PowerState": "on"}}
        callback = timer._callback
        timer.cancel()  # Run the deadline callback without waiting 17 seconds.
        self.tv.push_update.reset_mock()
        callback()
        self.tv.push_update.assert_called_once()
        self.assertFalse(self.tv.power_on_in_progress)
        self.tv.send_key.reset_mock()
        await self.tv.toggle_power(False)
        self.tv.send_key.assert_awaited_once_with("KEY_POWER")
        self.assertTrue(self.tv.power_off_in_progress)

    async def test_frame_restart_during_shutdown_preserves_standby_key(self):
        self.configure_rest_power("standby")
        self.config.supports_art_mode = True
        self.tv._end_of_power_off = datetime.now(UTC) + timedelta(seconds=5)
        self.tv.check_connection_and_reconnect = AsyncMock()
        with patch.object(self.tv, "power_on_wol", new_callable=AsyncMock):
            await self.tv.toggle_power(True)
            await self.tv._power_on_task
        self.tv.send_key.assert_awaited_once_with("KEY_POWER")
        self.assertTrue(self.tv.power_on_in_progress)
        self.assertFalse(self.tv.power_off_in_progress)

    async def test_close_cancels_wake_and_guard(self):
        self.configure_rest_power("off")
        wake_started = asyncio.Event()

        async def wake():
            wake_started.set()
            await asyncio.Event().wait()

        with patch.object(self.tv, "power_on_wol", side_effect=wake):
            await self.tv.toggle_power(True)
            await wake_started.wait()
            task, timer = self.tv._power_on_task, self.tv._power_on_timer
            await self.tv.close()
        self.assertTrue(task.cancelled())
        self.assertTrue(timer.cancelled())
        self.assertFalse(self.tv.power_on_in_progress)

    async def test_off_cancels_active_wol_and_cloud_wake_immediately(self):
        self.configure_rest_power("off")
        self.tv._smartthings_api = MagicMock()
        wol_started, cloud_started = asyncio.Event(), asyncio.Event()

        async def wol():
            wol_started.set()
            await asyncio.Event().wait()

        async def cloud():
            cloud_started.set()
            await asyncio.Event().wait()

        with (
            patch.object(self.tv, "power_on_wol", side_effect=wol),
            patch.object(self.tv, "power_on_smartthings", side_effect=cloud),
        ):
            await self.tv.toggle_power(True)
            await wol_started.wait()
            await cloud_started.wait()
            wol_task, cloud_task = self.tv._power_on_task, self.tv._smartthings_power_on_task
            await self.tv.toggle_power(False)
        self.assertTrue(wol_task.cancelled())
        self.assertTrue(cloud_task.cancelled())
        self.assertFalse(self.tv.power_on_in_progress)
        self.assertEqual(self.tv.state, States.OFF)
        self.tv.send_key.assert_not_awaited()

    async def test_smartthings_off_failure_rechecks_before_local_fallback(self):
        self.configure_rest_power("on")
        self.tv._smartthings_api = MagicMock()
        self.tv._smartthings_device_id = "tv"

        async def cloud_off():
            # The command may have reached the TV despite an error response.
            self.tv.get_device_info.return_value = {"device": {"PowerState": "off"}}
            return False

        self.tv.power_off_smartthings = AsyncMock(side_effect=cloud_off)
        self.tv.check_connection_and_reconnect = AsyncMock()
        await self.tv.toggle_power(False)
        self.tv.power_off_smartthings.assert_awaited_once()
        self.tv.send_key.assert_not_awaited()

    async def test_on_off_on_during_grace_periods_needs_no_timer_wait(self):
        self.configure_rest_power("standby")
        self.tv.check_connection_and_reconnect = AsyncMock()
        await self.tv.toggle_power(True)
        self.tv.get_device_info.return_value = {"device": {"PowerState": "on"}}
        await self.tv.toggle_power(False)
        self.assertTrue(self.tv.power_off_in_progress)
        self.tv.get_device_info.return_value = {"device": {"PowerState": "off"}}
        with patch.object(self.tv, "power_on_wol", new_callable=AsyncMock):
            await self.tv.toggle_power(True)
            await self.tv._power_on_task
        self.assertEqual(self.tv.send_key.await_count, 3)
        self.assertEqual(self.tv.state, States.ON)
        self.assertFalse(self.tv.power_off_in_progress)

    async def test_toggle_during_startup_turns_off_without_waiting(self):
        self.configure_rest_power("standby")
        self.tv.check_connection_and_reconnect = AsyncMock()
        await self.tv.toggle_power(True)
        self.tv.get_device_info.return_value = {"device": {"PowerState": "on"}}
        await self.tv.toggle_power()
        self.assertEqual(self.tv.send_key.await_count, 2)
        self.assertEqual(self.tv.state, States.OFF)

    async def test_shutdown_reconnect_finding_on_does_not_toggle(self):
        self.configure_rest_power("off")
        self.tv._end_of_power_off = datetime.now(UTC) + timedelta(seconds=65)

        async def reconnect():
            self.tv.get_device_info.return_value = {"device": {"PowerState": "on"}}

        self.tv.check_connection_and_reconnect = AsyncMock(side_effect=reconnect)
        with patch.object(self.tv, "power_on_wol", new_callable=AsyncMock):
            await self.tv.toggle_power(True)
            await self.tv._power_on_task
        self.tv.send_key.assert_not_awaited()

    async def test_hold_duration_is_converted_to_seconds(self):
        from samsungtvws.remote import SendRemoteKey

        self.tv.send_key = SamsungTv.send_key.__get__(self.tv)
        self.tv._client = MagicMock()
        self.tv._client.send_command = AsyncMock()
        self.tv._client.close = AsyncMock()
        with (
            patch.object(self.tv, "check_connection_and_reconnect", new_callable=AsyncMock),
            patch("tv.SendRemoteKey.hold", wraps=SendRemoteKey.hold) as hold,
        ):
            await self.tv.send_key("KEY_FF", hold_time=800)
        hold.assert_called_once_with("KEY_FF", 0.8)
        self.tv._client.send_command.assert_awaited_once()
