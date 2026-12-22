"""Sensor entities for the Samsung TV integration."""

import logging

from ucapi import EntityTypes, sensor
from ucapi_framework import SensorEntity, create_entity_id

from const import SamsungConfig
from tv import SamsungTv

_LOG = logging.getLogger(__name__)


def _status_label(status: str) -> str:
    """Format internal status codes for display on the Remote."""
    return status.replace("_", " ").capitalize()


class SmartThingsConnectionSensor(SensorEntity):
    """Expose the SmartThings connection verification result."""

    def __init__(self, config_device: SamsungConfig, device: SamsungTv):
        """Initialize the SmartThings connection sensor."""
        self._device = device
        entity_id = create_entity_id(EntityTypes.SENSOR, config_device.identifier, "smartthings_connection")
        super().__init__(
            entity_id,
            "SmartThings Connection",
            features=[],
            attributes={
                sensor.Attributes.STATE: sensor.States.ON,
                sensor.Attributes.VALUE: _status_label(device.smartthings_connection_status),
                sensor.Attributes.UNIT: "",
            },
            device_class=sensor.DeviceClasses.CUSTOM,
            options={sensor.Options.CUSTOM_UNIT: ""},
        )
        self.subscribe_to_device(device)
        _LOG.debug("Created SmartThings connection sensor: %s", entity_id)

    async def sync_state(self) -> None:
        """Publish the status last determined during SmartThings setup."""
        status = self._device.smartthings_connection_status
        self.update(
            {
                sensor.Attributes.STATE: sensor.States.ON,
                sensor.Attributes.VALUE: _status_label(status),
                sensor.Attributes.UNIT: "",
            },
            # The configured store can share our initial attributes. Publish the
            # reading even when unchanged so first sync/resubscription isn't blank.
            force=True,
        )


class SmartThingsMigrationSensor(SensorEntity):
    """Report expired shared-app credentials independently of TV connectivity."""

    def __init__(self, config_device: SamsungConfig, device: SamsungTv):
        self._device = device
        super().__init__(
            create_entity_id(EntityTypes.SENSOR, config_device.identifier, "smartthings_migration"),
            "SmartThings Setup Status",
            features=[],
            attributes={
                sensor.Attributes.STATE: sensor.States.ON,
                sensor.Attributes.VALUE: _status_label(self._status()),
                sensor.Attributes.UNIT: "",
            },
            device_class=sensor.DeviceClasses.CUSTOM,
            options={sensor.Options.CUSTOM_UNIT: ""},
        )
        self.subscribe_to_device(device)

    def _status(self) -> str:
        if self._device.device_config.smartthings_legacy_credentials:
            return "action_required"
        if self._device.device_config.smartthings_access_token:
            return "configured"
        return "not_configured"

    async def sync_state(self) -> None:
        self.update(
            {
                sensor.Attributes.STATE: sensor.States.ON,
                sensor.Attributes.VALUE: _status_label(self._status()),
                sensor.Attributes.UNIT: "",
            },
            force=True,
        )
