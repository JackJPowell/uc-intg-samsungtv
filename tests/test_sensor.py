"""SmartThings sensor values must be published even when unchanged locally."""

import unittest
from unittest.mock import patch

from ucapi import sensor
from ucapi_framework import BaseIntegrationDriver

from const import SamsungConfig
from sensor import SmartThingsConnectionSensor, SmartThingsMigrationSensor
from tv import SamsungTv


class SensorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = SamsungConfig("tv", "TV", "token", "192.0.2.1")
        self.device = SamsungTv(self.config)
        self.driver = BaseIntegrationDriver(
            device_class=SamsungTv,
            entity_classes=[SmartThingsConnectionSensor, SmartThingsMigrationSensor],
        )
        self.entities = self.driver.create_entities(self.config, self.device)
        for entity in self.entities:
            self.driver.api.configured_entities.add(entity)

    async def test_no_smartthings_publishes_both_readings_on_first_and_repeated_sync(self):
        store = self.driver.api.configured_entities
        with patch.object(store, "update_attributes", wraps=store.update_attributes) as publish:
            for _ in range(2):
                publish.reset_mock()
                self.device.push_update()
                await self.device.events.wait_for_complete()

                self.assertEqual(publish.call_count, 2)
                for entity in self.entities:
                    expected = {
                        sensor.Attributes.STATE: sensor.States.ON,
                        sensor.Attributes.VALUE: "Not configured",
                        sensor.Attributes.UNIT: "",
                    }
                    publish.assert_any_call(entity.id, expected)
                    self.assertEqual(store.get(entity.id).attributes, expected)
                    self.assertEqual(entity.options[sensor.Options.CUSTOM_UNIT], "")
        # Cloud status values remain machine-readable inside the device.
        self.assertEqual(self.device.smartthings_connection_status, "not_configured")

    async def test_setup_status_tracks_configuration_without_a_tv_connection(self):
        entity = self.entities[1]
        for changes, expected in (
            ({"smartthings_access_token": "legacy"}, "Action required"),
            (
                {"smartthings_client_id": "client", "smartthings_client_secret": "secret"},
                "Configured",
            ),
        ):
            for key, value in changes.items():
                setattr(self.config, key, value)
            await entity.sync_state()
            self.assertEqual(entity.attributes[sensor.Attributes.VALUE], expected)
            self.assertEqual(entity.attributes[sensor.Attributes.STATE], sensor.States.ON)
        self.config.clear_smartthings()
        await entity.sync_state()
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], "Not configured")

    async def test_connection_status_formats_provider_results_and_clears_a_stale_unit(self):
        entity = self.entities[0]
        entity.attributes[sensor.Attributes.UNIT] = "status"
        for status, expected in (
            ("connected", "Connected"),
            ("device_not_found", "Device not found"),
            ("disconnected", "Disconnected"),
            ("action_required", "Action required"),
        ):
            self.device._smartthings_connection_status = status
            await entity.sync_state()
            self.assertEqual(entity.attributes[sensor.Attributes.VALUE], expected)
            self.assertEqual(entity.attributes[sensor.Attributes.UNIT], "")
