"""Detect official-remote power changes without sending integration commands."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from ucapi.media_player import Attributes, States
from ucapi_framework import BaseIntegrationDriver, DeviceEvents

from const import SamsungConfig
from media_player import SamsungMediaPlayer
from remote import SamsungRemote
from tv import SamsungTv

_SLEEP = asyncio.sleep


class PassivePowerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.power = "off"
        self.clients = []
        self.fail_next_read = False
        self.config = SamsungConfig("tv", "TV", "token", "192.0.2.1", reports_power_state=True)
        self.tv = SamsungTv(self.config)
        self.assertEqual(self.tv._poll_interval, 10)
        self.tv._poll_interval = 0.01
        self.tv.create_client = AsyncMock(side_effect=self.create_client)
        self.tv.get_device_info = MagicMock(side_effect=self.device_info)
        self.tv._get_power_device_info = AsyncMock(side_effect=self.device_info)
        self.tv._update_app_list = AsyncMock()
        self.driver = BaseIntegrationDriver(device_class=SamsungTv, entity_classes=[SamsungMediaPlayer, SamsungRemote])
        self.entities = self.driver.create_entities(self.config, self.tv)
        for entity in self.entities:
            self.driver.api.configured_entities.add(entity)
        self.tv.events.on(DeviceEvents.DISCONNECTED, self.driver.on_device_disconnected)
        self.tv.events.on(DeviceEvents.ERROR, self.driver.on_device_connection_error)

        async def sleep(seconds):
            # Skip startup's app-list delay while exercising real monitor timing.
            await _SLEEP(0 if seconds == 1 else seconds)

        sleep_patch = patch("tv.asyncio.sleep", side_effect=sleep)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)
        wake_patch = patch("tv.wakeonlan.wake")
        self.wake = wake_patch.start()
        self.addCleanup(wake_patch.stop)

    async def asyncTearDown(self):
        await self.tv.disconnect()
        await self.tv.events.wait_for_complete()
        self.wake.assert_not_called()
        for client in self.clients:
            client.send_command.assert_not_awaited()

    def device_info(self):
        if self.fail_next_read:
            self.fail_next_read = False
            raise RuntimeError("Temporary read failure")
        return {"device": {"PowerState": self.power}}

    def create_client(self):
        client = MagicMock()
        client.connected = False
        client.token = "token"
        client.is_alive.side_effect = lambda: client.connected
        client.send_command = AsyncMock()

        async def listen(callback):
            if self.power == "off":
                raise TimeoutError("TV is off")
            client.connected = True

        async def close():
            client.connected = False

        client.start_listening = AsyncMock(side_effect=listen)
        client.close = AsyncMock(side_effect=close)
        self.clients.append(client)
        return client

    async def wait_for_state(self, state):
        async with asyncio.timeout(1):
            while self.entities[0].attributes[Attributes.STATE] != state:
                await _SLEEP(0.005)
        await self.tv.events.wait_for_complete()

    async def test_external_power_on_recovers_from_off_at_initial_connection(self):
        await self.tv.connect()
        await self.wait_for_state(States.OFF)
        self.power = "on"

        await self.wait_for_state(States.ON)

        self.assertTrue(self.tv.check_client_connected())
        self.assertGreaterEqual(self.tv.create_client.await_count, 2)
        self.assertFalse(self.tv._poll_task.done())
        self.assertEqual(self.entities[1].attributes[Attributes.STATE], States.ON)

    async def test_power_changes_are_detected_when_socket_stays_connected(self):
        self.power = "on"
        await self.tv.connect()
        await self.wait_for_state(States.ON)
        client = self.tv._client

        for power, state in (("off", States.OFF), ("standby", States.STANDBY), ("on", States.ON)):
            self.power = power
            await self.wait_for_state(state)
            self.assertTrue(client.is_alive())
            self.assertIs(self.tv._client, client)
        self.tv.create_client.assert_awaited_once()

    async def test_legacy_tv_recovers_and_detects_socket_loss(self):
        self.config.reports_power_state = False
        await self.tv.connect()
        await self.wait_for_state(States.OFF)
        self.power = "on"
        await self.wait_for_state(States.ON)

        self.power = "off"
        self.tv._client.connected = False
        await self.wait_for_state(States.OFF)

    async def test_unreachable_tv_stays_off_across_repeated_socket_failures(self):
        self.config.reports_power_state = False
        disconnected = MagicMock()
        connected = MagicMock()
        self.tv.events.on(DeviceEvents.DISCONNECTED, disconnected)
        self.tv.events.on(DeviceEvents.CONNECTED, connected)
        store = self.driver.api.configured_entities
        with patch.object(store, "update_attributes", wraps=store.update_attributes) as publish:
            await self.tv.connect()
            await self.wait_for_state(States.OFF)
            async with asyncio.timeout(1):
                while self.tv.create_client.await_count < 3:
                    await _SLEEP(0.005)
            await self.tv.events.wait_for_complete()

            self.assertTrue(self.tv.is_connected)  # Monitoring is active.
            self.assertFalse(self.tv.check_client_connected())  # The TV is asleep.
            connected.assert_called_once_with("tv")
            disconnected.assert_not_called()
            states = [
                call.args[1][Attributes.STATE] for call in publish.call_args_list if Attributes.STATE in call.args[1]
            ]
            self.assertTrue(states)
            self.assertEqual(set(states), {States.OFF})

    async def test_disconnect_stops_detection_and_reconnect_starts_a_new_monitor(self):
        self.power = "on"
        await self.tv.connect()
        await self.wait_for_state(States.ON)
        monitor = self.tv._poll_task

        await self.tv.disconnect()
        await self.tv.events.wait_for_complete()
        self.assertTrue(monitor.done())
        self.assertIsNone(self.tv._poll_task)
        reads = self.tv._get_power_device_info.await_count
        await _SLEEP(0.03)
        self.assertEqual(self.tv._get_power_device_info.await_count, reads)
        self.assertEqual(self.entities[0].attributes[Attributes.STATE], States.UNAVAILABLE)

        await self.tv.connect()
        await self.wait_for_state(States.ON)
        self.assertIsNot(self.tv._poll_task, monitor)

    async def test_one_failed_read_does_not_stop_detection(self):
        self.power = "on"
        await self.tv.connect()
        await self.wait_for_state(States.ON)
        self.fail_next_read = True
        self.power = "off"

        await self.wait_for_state(States.OFF)

        self.assertFalse(self.tv._poll_task.done())

    async def test_disconnect_cancels_an_in_progress_passive_read(self):
        self.power = "on"
        await self.tv.connect()
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def read():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.tv._get_power_device_info.side_effect = read
        await entered.wait()
        await asyncio.wait_for(self.tv.disconnect(), timeout=1)
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(self.tv._poll_task)

    async def test_socket_recovery_does_not_cancel_a_pending_wake(self):
        await self.tv.connect()
        wake = asyncio.create_task(asyncio.Event().wait())
        self.tv._power_on_task = wake
        self.power = "on"

        await self.wait_for_state(States.ON)
        async with asyncio.timeout(1):
            while not self.tv.check_client_connected():
                await _SLEEP(0.005)

        self.assertFalse(wake.done())
        self.assertIs(self.tv._power_on_task, wake)

    async def test_async_power_read_uses_the_sdk_and_closes_its_session(self):
        for unreachable in (False, True):
            with self.subTest(unreachable=unreachable):
                session = MagicMock()
                session.__aenter__.return_value = session
                response = session.request.return_value.__aenter__.return_value
                response.text = AsyncMock(return_value='{"device": {"PowerState": "on"}}')
                if unreachable:
                    session.request.side_effect = TimeoutError("TV is offline")

                with patch("tv.aiohttp.ClientSession", return_value=session):
                    info = await SamsungTv._get_power_device_info(self.tv)

                self.assertEqual(info["device"]["PowerState"], "off" if unreachable else "on")
                session.__aexit__.assert_awaited_once()
