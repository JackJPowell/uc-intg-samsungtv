#!/usr/bin/env python3
"""
This module implements a Remote Two integration driver for Samsung TV devices.

:copyright: (c) 2023-2024 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio

from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, OAuthCallbackOptions, get_config_path

from const import SamsungConfig
from discover import SamsungTVDiscovery
from media_player import SamsungMediaPlayer
from remote import SamsungRemote
from select_entity import SamsungAppSelect
from sensor import SmartThingsConnectionSensor, SmartThingsMigrationSensor
from setup import SamsungSetupFlow
from tv import SamsungTv


async def main() -> None:
    """Start the Remote Two integration driver."""
    BaseIntegrationDriver.configure_logging()

    driver: BaseIntegrationDriver[SamsungTv, SamsungConfig] = BaseIntegrationDriver(
        device_class=SamsungTv,
        oauth_callbacks=OAuthCallbackOptions(integration_name="Samsung TV"),
        entity_classes=[
            SamsungMediaPlayer,
            SamsungRemote,
            SamsungAppSelect,
            SmartThingsConnectionSensor,
            SmartThingsMigrationSensor,
        ],
    )

    driver.config_manager = BaseConfigManager(
        get_config_path(driver.api.config_dir_path),
        driver.on_device_added,
        driver.on_device_removed,
        config_class=SamsungConfig,
    )

    try:
        await driver.register_all_device_instances()
        discovery = SamsungTVDiscovery(timeout=2, search_pattern="Samsung")
        setup_handler = SamsungSetupFlow.create_handler(driver, discovery)
        await driver.api.init("driver.json", setup_handler)
        await driver.run()
    finally:
        await driver.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
