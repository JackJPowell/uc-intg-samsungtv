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
        await self.tv.toggle_power(True)
        self.tv.send_key.assert_not_awaited()

    async def test_power_on_during_shutdown_still_wakes(self):
        self.tv._power_state = States.OFF
        self.tv._end_of_power_off = datetime.now(UTC) + timedelta(seconds=65)
        with patch.object(self.tv, "power_on_wol", new_callable=AsyncMock) as wake:
            await self.tv.toggle_power(True)
            await self.tv._power_on_task
        self.assertEqual(self.tv.state, States.ON)
        wake.assert_awaited_once()

    async def test_hold_duration_is_converted_to_seconds(self):
        from samsungtvws.remote import SendRemoteKey

        self.tv.send_key = SamsungTv.send_key.__get__(self.tv)
        self.tv._client = MagicMock()
        self.tv._client.send_command = AsyncMock()
        with (
            patch.object(self.tv, "check_connection_and_reconnect", new_callable=AsyncMock),
            patch("tv.SendRemoteKey.hold", wraps=SendRemoteKey.hold) as hold,
        ):
            await self.tv.send_key("KEY_FF", hold_time=800)
        hold.assert_called_once_with("KEY_FF", 0.8)
        self.tv._client.send_command.assert_awaited_once()
