"""Samsung cleanup and entity availability through the framework lifecycle."""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from ucapi.media_player import Attributes, States
from ucapi_framework import BaseIntegrationDriver, DeviceEvents

from const import SamsungConfig
from media_player import SamsungMediaPlayer
from remote import SamsungRemote
from tv import SamsungTv


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = SamsungConfig("tv", "TV", "token", "192.0.2.1")
        self.tv = SamsungTv(self.config)
        self.client = MagicMock()
        self.client.close = AsyncMock()
        self.tv._client = self.client

    async def asyncTearDown(self):
        await self.tv.disconnect()

    async def test_disconnect_marks_entities_unavailable_without_changing_power(self):
        driver = BaseIntegrationDriver(device_class=SamsungTv, entity_classes=[], command_buffering=False)
        entities = [SamsungMediaPlayer(self.config, self.tv), SamsungRemote(self.config, self.tv)]
        for entity in entities:
            entity._api = driver.api
            driver.api.configured_entities.add(entity)
        self.tv.events.on(DeviceEvents.DISCONNECTED, driver.on_device_disconnected)
        self.tv.push_update = MagicMock(wraps=self.tv.push_update)

        for state in (States.ON, States.OFF, States.STANDBY):
            with self.subTest(last_observed_power=state):
                self.tv._client = self.client
                self.tv._power_state = state
                for entity in entities:
                    await entity.sync_state()

                await self.tv.disconnect()
                await self.tv.events.wait_for_complete()

                self.assertFalse(self.tv.is_connected)
                self.assertIsNone(self.tv._client)
                self.assertEqual(self.tv._power_state, state)
                self.tv.push_update.assert_not_called()
                for entity in entities:
                    self.assertEqual(entity.attributes[Attributes.STATE], States.UNAVAILABLE)

        # A new observation after reconnection restores the reported power state.
        self.tv._client = self.client
        self.tv._power_state = States.ON
        self.tv.push_update()
        await self.tv.events.wait_for_complete()
        for entity in entities:
            self.assertEqual(entity.attributes[Attributes.STATE], States.ON)

    async def test_close_cleans_cloud_resources_without_a_local_client(self):
        self.tv._client = None
        session = MagicMock(close=AsyncMock())
        self.tv._smartthings_session = session
        self.tv._smartthings_api = MagicMock()
        self.tv._smartthings_device_id = "cloud-tv"
        self.tv._input_source_map = {"HDMI2": "HDMI2"}
        self.tv._input_source_labels = {"HDMI2": "Console"}

        await self.tv.close()
        await self.tv.close()

        session.close.assert_awaited_once()
        self.assertIsNone(self.tv._smartthings_session)
        self.assertIsNone(self.tv._smartthings_api)
        self.assertIsNone(self.tv._smartthings_device_id)
        self.assertEqual(self.tv._input_source_map, {})
        self.assertEqual(self.tv._input_source_labels, {})

    async def test_transport_failure_does_not_skip_wake_or_cloud_cleanup(self):
        self.client.close.side_effect = RuntimeError("Transport already closed")
        session = MagicMock(close=AsyncMock())
        self.tv._smartthings_session = session
        wake = asyncio.create_task(asyncio.Event().wait())
        cloud_wake = asyncio.create_task(asyncio.Event().wait())
        timer = asyncio.get_running_loop().call_later(60, self.tv._finish_power_on)
        self.tv._power_on_task = wake
        self.tv._smartthings_power_on_task = cloud_wake
        self.tv._power_on_timer = timer
        self.tv._end_of_power_on = datetime.now(UTC) + timedelta(seconds=60)

        await self.tv.disconnect()

        self.assertTrue(wake.cancelled())
        self.assertTrue(cloud_wake.cancelled())
        self.assertTrue(timer.cancelled())
        self.assertIsNone(self.tv._power_on_task)
        self.assertIsNone(self.tv._smartthings_power_on_task)
        self.assertIsNone(self.tv._power_on_timer)
        self.assertIsNone(self.tv._end_of_power_on)
        self.assertIsNone(self.tv._client)
        session.close.assert_awaited_once()

    async def test_disconnect_cancels_in_progress_connection(self):
        connecting = asyncio.Event()

        async def connect_client():
            connecting.set()
            await asyncio.Event().wait()

        self.tv._client = None
        self.tv.create_client = AsyncMock(return_value=self.client)
        self.tv.connect_client = connect_client
        task = asyncio.create_task(self.tv.connect())
        await connecting.wait()

        await asyncio.wait_for(self.tv.disconnect(), timeout=1)

        with self.assertRaises(asyncio.CancelledError):
            await task
        self.client.close.assert_awaited_once()
        self.assertIsNone(self.tv._client)
        self.assertFalse(self.tv.is_connected)
