"""Verify startup failure and cancellation always shut down framework resources."""

import asyncio
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

spec = importlib.util.spec_from_file_location(
    "samsung_driver", Path(__file__).resolve().parents[1] / "intg-samsungtv/driver.py"
)
driver_module = importlib.util.module_from_spec(spec)
# The integration's setup.py must take precedence over third-party setup modules.
setup_spec = importlib.util.spec_from_file_location(
    "setup", Path(__file__).resolve().parents[1] / "intg-samsungtv/setup.py"
)
samsung_setup_module = importlib.util.module_from_spec(setup_spec)
setup_spec.loader.exec_module(samsung_setup_module)
with patch.dict("sys.modules", {"setup": samsung_setup_module}):
    spec.loader.exec_module(driver_module)


class DriverTests(unittest.IsolatedAsyncioTestCase):
    async def test_driver_lifecycle_and_cleanup_on_startup_failure_or_cancellation(self):
        for failure_at in (None, "register", "init", "run"):
            with self.subTest(failure_at=failure_at):
                driver = MagicMock()
                driver.register_all_device_instances = AsyncMock()
                driver.api.init = AsyncMock()
                driver.run = AsyncMock()
                driver.shutdown = AsyncMock()
                parent = MagicMock()
                parent.attach_mock(driver.register_all_device_instances, "register")
                parent.attach_mock(driver.api.init, "initialize")
                parent.attach_mock(driver.run, "run")
                parent.attach_mock(driver.shutdown, "shutdown")
                error = None
                if failure_at == "register":
                    error = RuntimeError("registration failed")
                    driver.register_all_device_instances.side_effect = error
                elif failure_at == "init":
                    error = RuntimeError("API startup failed")
                    driver.api.init.side_effect = error
                elif failure_at == "run":
                    error = asyncio.CancelledError()
                    driver.run.side_effect = error
                with (
                    patch.object(driver_module, "BaseIntegrationDriver", return_value=driver) as factory,
                    patch.object(driver_module, "BaseConfigManager"),
                    patch.object(driver_module, "get_config_path"),
                    patch.object(driver_module, "SamsungTVDiscovery"),
                    patch.object(driver_module.SamsungSetupFlow, "create_handler"),
                ):
                    if error is None:
                        await driver_module.main()
                    else:
                        with self.assertRaises(type(error)):
                            await driver_module.main()
                driver.shutdown.assert_awaited_once()
                factory.configure_logging.assert_called_once()
                self.assertEqual(factory.call_args.kwargs["oauth_callbacks"].integration_name, "Samsung TV")
                calls = [entry[0] for entry in parent.mock_calls]
                self.assertEqual(calls[-1], "shutdown")
                if error is None:
                    self.assertEqual(calls, ["register", "initialize", "run", "shutdown"])
