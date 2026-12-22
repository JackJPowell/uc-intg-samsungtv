"""SmartThings user-owned app migration and callback regression tests."""

import asyncio
import importlib.util
import json
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from ucapi import (
    AbortDriverSetup,
    DriverSetupRequest,
    IntegrationSetupError,
    RequestUserInput,
    SetupError,
    UserDataResponse,
    sensor,
)
from ucapi_framework import (
    BaseConfigManager,
    BaseIntegrationDriver,
    DeviceReconfigurationError,
    DeviceReconfigurationResult,
    DiscoveredDevice,
    OAuthCallbackOptions,
    OAuthCallbackResult,
)

from const import SMARTTHINGS_REDIRECT_URI, SamsungConfig
from sensor import SmartThingsMigrationSensor
from tv import SamsungTv

spec = importlib.util.spec_from_file_location(
    "samsung_setup", Path(__file__).resolve().parents[1] / "intg-samsungtv/setup.py"
)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


def tv(identifier="tv", **kwargs):
    return SamsungConfig(identifier, identifier, "local", "192.0.2.1", **kwargs)


class SetupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.existing = tv(
            smartthings_access_token="expired",
            smartthings_refresh_token="expired-refresh",
            smartthings_worker_url="https://old.example",
            smartthings_token_expires=1,
        )
        self.config = MagicMock()
        self.devices = [self.existing]
        self.config.all.side_effect = lambda: iter(self.devices)
        self.config.get.side_effect = lambda identifier: next(
            (entry for entry in self.devices if entry.identifier == identifier), None
        )
        self.config.contains.side_effect = lambda identifier: any(
            entry.identifier == identifier for entry in self.devices
        )
        self.config.commit_updates.return_value = True
        self.driver = MagicMock()
        self.driver._shutting_down = False
        self.driver._pending_setup_task = None
        self.driver.oauth_callbacks = OAuthCallbackOptions(integration_name="Samsung TV")
        self.driver.reconfigure_devices = AsyncMock(return_value=DeviceReconfigurationResult(committed=True))
        self.flow = setup.SamsungSetupFlow(self.config, driver=self.driver)
        self.flow._await_setup_completion = AsyncMock()
        self.sessions = []
        session_patch = patch("ucapi_framework.setup.OAuthCallbackSession", side_effect=self.new_session)
        session_patch.start()
        self.addCleanup(session_patch.stop)
        sleep_patch = patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def new_session(self, options):
        session = MagicMock()
        session.start = AsyncMock()
        session.close = AsyncMock()
        session.state = "relay-state"
        session.redirect_uri = SMARTTHINGS_REDIRECT_URI
        session.status = "pending"
        session.result = None
        self.sessions.append(session)
        return session

    async def respond(self, **values):
        return await self.flow.handle_driver_setup(UserDataResponse(values))

    async def start_add(self, enabled=True):
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        await self.respond(action="add")
        return await self.respond(enable_smartthings=str(enabled).lower())

    def provisioner(self):
        async def provision(pat):
            self.flow._app_credentials = {
                "smartthings_client_id": "client",
                "smartthings_client_secret": "secret",
                "smartthings_app_id": "app",
            }

        self.flow._provision_app = AsyncMock(side_effect=provision)

    async def authorize_new(self):
        await self.start_add()
        self.provisioner()
        await self.respond(password="temporary-pat")
        self.flow.handle_oauth_response = AsyncMock(
            return_value={
                **self.flow._app_credentials,
                "smartthings_access_token": "new",
                "smartthings_refresh_token": "refresh",
                "smartthings_worker_url": None,
            }
        )
        self.sessions[-1].status = "received"
        self.sessions[-1].result = OAuthCallbackResult(state="relay-state", code="code")
        return await self.respond(oauth_action="continue")

    async def test_initial_setup_offers_smartthings_before_discovery(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(False, {}))
        screen = await self.respond(restore_from_backup="false")
        self.assertIn("enable_smartthings", [field["id"] for field in screen.settings])
        self.assertEqual(self.sessions, [])
        screen = await self.respond(enable_smartthings="false")
        self.assertIn("address", [field["id"] for field in screen.settings])
        self.assertNotIn("enable_smartthings", [field["id"] for field in screen.settings])
        self.assertEqual(self.sessions, [])

    async def test_new_tv_opt_out_has_no_cloud_fields_or_listener(self):
        await self.start_add(enabled=False)
        self.flow.query_device = AsyncMock(return_value=tv("new-tv"))
        result = await self.respond(address="192.0.2.1")
        self.assertEqual(type(result).__name__, "SetupComplete")
        saved = self.config.add_or_update.call_args.args[0]
        self.assertFalse(saved.smartthings_legacy_credentials)
        self.assertIsNone(saved.smartthings_access_token)
        self.assertEqual(self.sessions, [])

    async def test_legacy_oauth_action_prompts_for_pat_without_starting_listener(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        screen = await self.respond(action="oauth", choice="tv")
        self.assertEqual(screen.settings[1]["id"], "password")
        self.assertEqual(screen.settings[1]["field"], {"password": {"value": ""}})
        self.assertEqual(self.sessions, [])
        self.config.update.assert_not_called()

    async def test_migrated_tv_reuses_its_own_app_and_new_tv_provisions_separately(self):
        self.existing.smartthings_worker_url = None
        self.existing.smartthings_client_id = "existing-client"
        self.existing.smartthings_client_secret = "existing-secret"
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        await self.respond(action="oauth", choice="tv")
        self.assertEqual(self.flow._app_credentials["smartthings_client_id"], "existing-client")
        self.assertIn("existing-client", self.flow.oauth_authorization_url)
        await self.flow.handle_driver_setup(AbortDriverSetup(IntegrationSetupError.OTHER))
        screen = await self.start_add()
        self.assertEqual(screen.settings[1]["id"], "password")
        self.assertEqual(self.flow._app_credentials, {})

    async def test_provision_registers_public_callback_and_does_not_save_pat(self):
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        client = MagicMock()
        client.create_app = AsyncMock(
            return_value=SimpleNamespace(client_id="client", client_secret="secret", app_id="app")
        )
        with (
            patch.object(setup.aiohttp, "ClientSession", return_value=session),
            patch.object(setup, "SmartThings", return_value=client),
        ):
            await self.flow._provision_app("temporary-pat")
        self.assertEqual(client.create_app.call_args.kwargs["redirect_uris"], [SMARTTHINGS_REDIRECT_URI])
        self.assertEqual(client.create_app.call_args.kwargs["scopes"], ["r:devices:*", "x:devices:*"])
        self.assertNotIn("temporary-pat", str(self.flow._app_credentials))
        self.config.update.assert_not_called()

    async def test_pat_is_removed_from_framework_form_data_on_provisioning_failure(self):
        await self.start_add()
        self.flow._provision_app = AsyncMock(side_effect=RuntimeError("secret details"))
        msg = UserDataResponse({"password": "temporary-pat"})
        screen = await self.flow.handle_driver_setup(msg)
        self.assertNotIn("password", msg.input_values)
        self.assertNotIn("password", self.flow._pre_discovery_data)
        self.assertNotIn("secret details", str(screen))
        self.assertEqual(self.sessions, [])
        self.config.add_or_update.assert_not_called()
        self.provisioner()
        await self.respond(password="replacement-pat")
        self.assertEqual(len(self.sessions), 1)

    async def test_authorization_url_preserves_relay_state_and_callback(self):
        self.flow._app_credentials = {"smartthings_client_id": "client"}
        url = await self.flow.get_oauth_authorization_url(
            SimpleNamespace(state="relay-state", redirect_uri=SMARTTHINGS_REDIRECT_URI)
        )
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["redirect_uri"], [SMARTTHINGS_REDIRECT_URI])
        self.assertEqual(query["state"], ["relay-state"])
        self.assertNotIn("client_secret", query)

    async def test_pending_and_denied_callbacks_never_exchange_or_discover(self):
        await self.start_add()
        self.provisioner()
        await self.respond(password="temporary-pat")
        self.flow.handle_oauth_response = AsyncMock()
        self.flow.query_device = AsyncMock()
        await self.respond(oauth_action="continue")
        session = self.sessions[-1]
        session.status = "denied"
        session.result = OAuthCallbackResult(state="relay-state", error="access_denied")
        screen = await self.respond(oauth_action="continue")
        self.assertIn("denied", str(screen))
        self.flow.handle_oauth_response.assert_not_awaited()
        self.flow.query_device.assert_not_awaited()
        self.config.add_or_update.assert_not_called()

    async def test_samsung_callback_errors_show_safe_diagnostics_without_exchanging(self):
        await self.start_add()
        self.provisioner()
        await self.respond(password="temporary-pat")
        self.flow.handle_oauth_response = AsyncMock()
        session = self.sessions[-1]
        session.status = "denied"
        for provider_error, displayed_error in (
            ("invalid_request", "invalid_request"),
            ("invalid_scope", "invalid_scope"),
            ("access_denied", "access_denied"),
            ("sensitive-provider-value", "unrecognized_error"),
        ):
            with self.subTest(provider_error=provider_error):
                session.result = OAuthCallbackResult(state="relay-state", error=provider_error)
                with self.assertLogs(setup._LOG, level="WARNING") as logs:
                    screen = await self.respond(oauth_action="continue")
                self.assertIn(displayed_error, str(screen))
                self.assertIn(displayed_error, " ".join(logs.output))
                self.assertNotIn("sensitive-provider-value", str(screen))
                self.assertNotIn("sensitive-provider-value", " ".join(logs.output))
                self.assertNotIn("relay-state", str(screen))
        self.flow.handle_oauth_response.assert_not_awaited()
        self.config.add_or_update.assert_not_called()

    async def test_success_exchanges_once_before_discovery_and_saves_only_after_selection(self):
        screen = await self.authorize_new()
        self.assertIn("address", [field["id"] for field in screen.settings])
        self.config.add_or_update.assert_not_called()
        self.assertNotIn("password", self.flow._pre_discovery_data)
        self.flow.query_device = AsyncMock(return_value=tv("new-tv"))
        result = await self.respond(address="192.0.2.1")
        self.assertEqual(type(result).__name__, "SetupComplete")
        saved = self.config.add_or_update.call_args.args[0]
        self.assertEqual(saved.smartthings_access_token, "new")
        self.assertEqual(saved.smartthings_client_id, "client")
        self.assertIsNone(saved.smartthings_worker_url)
        self.assertFalse(saved.smartthings_legacy_credentials)
        self.flow.handle_oauth_response.assert_awaited_once()
        self.sessions[-1].close.assert_awaited()
        self.assertIsNone(self.flow.oauth_data)
        self.assertEqual(self.flow._app_credentials, {})

    async def test_exchange_failure_requires_restart_without_reprovisioning(self):
        await self.start_add()
        self.provisioner()
        await self.respond(password="temporary-pat")
        self.sessions[-1].status = "received"
        self.sessions[-1].result = OAuthCallbackResult(state="relay-state", code="code")
        self.flow.handle_oauth_response = AsyncMock(side_effect=RuntimeError("secret details"))
        for _ in range(2):
            await self.respond(oauth_action="continue")
        self.flow.handle_oauth_response.assert_awaited_once()
        self.assertNotIn("secret details", self.flow.oauth_error)
        self.assertEqual(self.existing.smartthings_access_token, "expired")
        await self.respond(oauth_action="restart")
        self.assertEqual(len(self.sessions), 2)
        self.flow._provision_app.assert_awaited_once()
        self.assertIsNone(self.flow.oauth_error)

    async def test_discovery_runs_after_authorization_and_selection_saves_tokens(self):
        discovered = DiscoveredDevice("new-tv", "TV", "192.0.2.2")
        self.flow.discovery = MagicMock(devices=[discovered])
        self.flow.discover_devices = AsyncMock(return_value=[discovered])
        await self.authorize_new()
        self.flow.discover_devices.assert_awaited_once()
        self.config.add_or_update.assert_not_called()
        self.flow.query_device = AsyncMock(return_value=tv("new-tv"))

        result = await self.respond(choice="new-tv")

        self.assertEqual(type(result).__name__, "SetupComplete")
        self.flow.query_device.assert_awaited_once_with({"address": "192.0.2.2"})
        saved = self.config.add_or_update.call_args.args[0]
        self.assertEqual(saved.smartthings_access_token, "new")
        self.flow.handle_oauth_response.assert_awaited_once()

    async def test_managed_continuation_preserves_pending_tv_through_retry_and_confirmation(self):
        # Exercise beta 11's later-entry route without changing Samsung's normal order.
        self.flow.requires_oauth = AsyncMock(return_value=False)
        self.flow.get_pre_discovery_screen = AsyncMock(return_value=None)
        pending = tv("new-tv")
        self.flow.query_device = AsyncMock(return_value=pending)
        self.flow.prepare_oauth = AsyncMock(wraps=self.flow.prepare_oauth)
        tokens = {"smartthings_access_token": "new", "smartthings_refresh_token": "refresh"}

        async def attach_credentials(oauth_data):
            self.assertIs(self.flow.pending_device_config, pending)
            for key, value in oauth_data.items():
                setattr(self.flow.pending_device_config, key, value)
            return RequestUserInput({"en": "Confirm TV"}, [])

        completed = AsyncMock(side_effect=attach_credentials)

        async def authorize(device_config, previous_input):
            return await self.flow.enter_oauth(on_complete=completed)

        self.flow.get_additional_configuration_screen = AsyncMock(side_effect=authorize)
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        # Starting a setup clears the integration's temporary app credentials.
        self.flow._app_credentials = {"smartthings_client_id": "client", "smartthings_client_secret": "secret"}
        await self.respond(action="add")
        await self.respond(address="192.0.2.1")
        self.assertIs(self.flow.pending_device_config, pending)
        prepared = self.flow.prepare_oauth.call_args.args[0]
        self.assertEqual(prepared, pending)
        self.assertIsNot(prepared, pending)
        self.flow.handle_oauth_response = AsyncMock(side_effect=[RuntimeError("exchange failed"), tokens])
        self.sessions[-1].status = "received"
        self.sessions[-1].result = OAuthCallbackResult(state="relay-state", code="first-code")

        await self.respond(oauth_action="continue")
        await self.respond(oauth_action="continue")
        self.assertIs(self.flow.pending_device_config, pending)
        completed.assert_not_awaited()
        self.config.add_or_update.assert_not_called()
        self.assertEqual(self.flow.handle_oauth_response.await_count, 1)

        await self.respond(oauth_action="restart")
        self.assertIs(self.flow.pending_device_config, pending)
        self.sessions[-1].status = "received"
        self.sessions[-1].result = OAuthCallbackResult(state="relay-state", code="second-code")
        screen = await self.respond(oauth_action="continue")
        self.assertEqual(screen.title, {"en": "Confirm TV"})
        completed.assert_awaited_once_with(tokens)
        self.config.add_or_update.assert_not_called()

        self.flow.handle_additional_configuration_response = AsyncMock(return_value=None)
        result = await self.respond(confirm="true")
        self.assertEqual(type(result).__name__, "SetupComplete")
        saved = self.config.add_or_update.call_args.args[0]
        self.assertEqual(saved.identifier, "new-tv")
        self.assertEqual(saved.smartthings_access_token, "new")
        self.assertEqual(self.flow.handle_oauth_response.await_count, 2)
        completed.assert_awaited_once()
        self.assertIsNone(self.flow.pending_device_config)
        self.assertIsNone(self.flow.oauth_session)

    async def test_abort_after_authorization_discards_unsaved_credentials(self):
        await self.authorize_new()
        await self.flow.handle_driver_setup(AbortDriverSetup(IntegrationSetupError.OTHER))
        self.config.add_or_update.assert_not_called()
        self.driver.reconfigure_devices.assert_not_awaited()
        self.assertEqual(self.flow._app_credentials, {})
        self.assertIsNone(self.flow.oauth_data)
        self.assertIsNone(self.flow.oauth_session)
        self.assertEqual(self.flow._pre_discovery_data, {})

    async def test_discovery_failure_does_not_save_authorized_credentials(self):
        await self.authorize_new()
        self.flow.query_device = AsyncMock(return_value=SetupError(IntegrationSetupError.NOT_FOUND))
        result = await self.respond(address="192.0.2.1")
        self.assertIsInstance(result, SetupError)
        self.config.add_or_update.assert_not_called()
        self.assertIsNone(self.flow.oauth_data)
        self.assertEqual(self.flow._app_credentials, {})

    async def test_legacy_migration_provisions_and_commits_without_local_setup(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        await self.respond(action="oauth", choice="tv")
        self.flow._provision_app = AsyncMock(side_effect=RuntimeError("secret details"))
        screen = await self.respond(password="bad-pat")
        self.assertNotIn("secret details", str(screen))
        self.provisioner()
        await self.respond(password="temporary-pat")
        self.flow.query_device = AsyncMock()
        self.flow.handle_oauth_response = AsyncMock(
            return_value={
                **self.flow._app_credentials,
                "smartthings_access_token": "new",
                "smartthings_refresh_token": "refresh",
                "smartthings_worker_url": None,
            }
        )
        session = self.sessions[-1]
        session.status = "received"
        session.result = OAuthCallbackResult(state="relay-state", code="code")

        async def reconfigure(ids, *, commit, restart):
            self.assertEqual(ids, ["tv"])
            self.assertTrue(restart)
            self.assertTrue(commit())
            return DeviceReconfigurationResult(committed=True, applied=("tv",))

        self.driver.reconfigure_devices.side_effect = reconfigure
        result = await self.respond(oauth_action="continue")
        self.assertEqual(type(result).__name__, "SetupComplete")
        saved = self.config.commit_updates.call_args.args[0][0]
        self.assertEqual(saved.token, "local")
        self.assertEqual(saved.smartthings_access_token, "new")
        self.assertFalse(saved.smartthings_legacy_credentials)
        self.assertEqual(self.existing.smartthings_access_token, "expired")
        self.flow.query_device.assert_not_awaited()
        self.config.add_or_update.assert_not_called()
        self.config.remove.assert_not_called()

    async def test_oauth_action_requires_a_selected_tv(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        screen = await self.respond(action="oauth", choice="unknown")
        self.assertIn("Select a TV", str(screen))
        self.assertEqual(self.sessions, [])

    async def test_legacy_sign_in_restart_reuses_the_new_app(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        await self.respond(action="oauth", choice="tv")
        self.provisioner()
        await self.respond(password="temporary-pat")

        await self.respond(oauth_action="restart")

        self.flow._provision_app.assert_awaited_once_with("temporary-pat")
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(self.flow._provisioning_pat, "")
        self.config.commit_updates.assert_not_called()

    async def test_abort_cancels_legacy_provisioning_and_discards_the_pat(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        await self.respond(action="oauth", choice="tv")
        entered = asyncio.Event()

        async def provision(pat):
            entered.set()
            await asyncio.Event().wait()

        self.flow._provision_app = AsyncMock(side_effect=provision)
        task = asyncio.create_task(self.respond(password="temporary-pat"))
        await entered.wait()

        await self.flow.handle_driver_setup(AbortDriverSetup(IntegrationSetupError.OTHER))

        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.flow._provisioning_pat, "")
        self.assertEqual(self.flow._app_credentials, {})
        self.assertIsNone(self.flow.oauth_session)
        self.config.commit_updates.assert_not_called()
        # The abort leaves the framework ready for a new attempt.
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))

    async def test_ordinary_update_preserves_cloud_credentials_without_oauth(self):
        for own_app in (False, True):
            with self.subTest(own_app=own_app):
                if own_app:
                    self.existing.smartthings_worker_url = None
                    self.existing.smartthings_client_id = "client"
                    self.existing.smartthings_client_secret = "secret"
                await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
                screen = await self.respond(action="update", choice="tv")
                self.assertIn("disable_smartthings", [field["id"] for field in screen.settings])
                await self.respond(disable_smartthings="false")
                self.flow.query_device = AsyncMock(return_value=tv())
                result = await self.respond(address="192.0.2.2")
                self.assertEqual(type(result).__name__, "SetupComplete")
                saved = self.config.add_or_update.call_args.args[0]
                for field, value in asdict(self.existing).items():
                    if field.startswith("smartthings_"):
                        self.assertEqual(getattr(saved, field), value)
                self.assertEqual(self.sessions, [])

    async def test_ordinary_update_can_remove_cloud_credentials(self):
        await self.flow.handle_driver_setup(DriverSetupRequest(True, {}))
        await self.respond(action="update", choice="tv")
        await self.respond(disable_smartthings="true")
        self.flow.query_device = AsyncMock(return_value=replace(self.existing))
        result = await self.respond(address="192.0.2.1")
        self.assertEqual(type(result).__name__, "SetupComplete")
        saved = self.config.add_or_update.call_args.args[0]
        self.assertEqual(saved.token, "local")
        for field, value in asdict(saved).items():
            if field.startswith("smartthings_"):
                self.assertIsNone(value)
        self.assertFalse(saved.supports_power_on_by_ocf)
        self.assertEqual(self.existing.smartthings_access_token, "expired")
        self.assertEqual(self.sessions, [])

    async def test_sensor_detects_legacy_without_tv_connection(self):
        device = SamsungTv(self.existing)
        entity = SmartThingsMigrationSensor(self.existing, device)
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], "Action required")
        entity.update = MagicMock(side_effect=lambda attributes, **kwargs: entity.attributes.update(attributes))
        device._device_config = tv()
        await entity.sync_state()
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], "Not configured")
        device.device_config.smartthings_client_id = "client"
        device.device_config.smartthings_client_secret = "secret"
        device.device_config.smartthings_access_token = "new"
        await entity.sync_state()
        self.assertEqual(entity.attributes[sensor.Attributes.VALUE], "Configured")

    async def test_legacy_runtime_never_initializes_or_refreshes_cloud_client(self):
        device = SamsungTv(self.existing)
        with patch("tv.aiohttp.ClientSession") as session:
            await device._init_smartthings_client()
            await device._refresh_smartthings_token()
        session.assert_not_called()
        self.assertEqual(device.smartthings_connection_status, "action_required")

    def test_legacy_detection_includes_partial_old_configuration(self):
        for fields in (
            {"smartthings_access_token": "old"},
            {"smartthings_refresh_token": "old"},
            {"smartthings_token_expires": 1},
            {"smartthings_worker_url": "old"},
        ):
            self.assertTrue(tv(**fields).smartthings_legacy_credentials)
        self.assertFalse(tv().smartthings_legacy_credentials)

    async def test_setup_discloses_samsung_payment_and_is_optional(self):
        screen = await self.flow.get_pre_discovery_screen()
        checkbox = next(field for field in screen.settings if field["id"] == "enable_smartthings")
        self.assertFalse(checkbox["field"]["checkbox"]["value"])
        self.assertIn("$5/month paid to Samsung", str(screen.settings))

    async def test_query_device_rejects_invalid_metadata(self):
        for metadata in (
            {},
            {"device": None},
            {"device": []},
            {"device": {}},
            {"device": {"name": 42}},
            {"device": {"name": "TV"}},
            {"id": None, "device": {"name": "TV"}},
            {"id": 42, "device": {"name": "TV"}},
        ):
            with (
                self.subTest(metadata=metadata),
                patch.object(self.flow, "_get_setup_device_info", new_callable=AsyncMock, return_value=metadata),
            ):
                self.flow._add_mode = False
                result = await self.flow.query_device({"address": "192.0.2.1"})
                self.assertIsInstance(result, SetupError)

    async def test_query_device_preserves_valid_metadata(self):
        metadata = {
            "id": "tv-id",
            "device": {"name": "[TV] Living &quot;Room&quot;", "wifiMac": "AA:BB:CC:DD:EE:FF", "PowerState": "on"},
        }
        self.devices.append(tv("tv-id"))
        with patch.object(self.flow, "_get_setup_device_info", new_callable=AsyncMock, return_value=metadata):
            self.flow._add_mode = False
            result = await self.flow.query_device({"address": "192.0.2.1"})
        self.assertIsInstance(result, SamsungConfig)
        self.assertEqual(result.identifier, "tv-id")
        self.assertEqual(result.name, 'Living "Room"')
        self.assertEqual(result.mac_address, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(result.token, "local")
        self.assertTrue(result.reports_power_state)

    async def test_off_tv_keeps_authorization_but_does_not_save_until_a_valid_response(self):
        await self.authorize_new()
        metadata = {"id": "new-tv", "device": {"name": "[TV] Living Room", "wifiMac": "AA:BB:CC:DD:EE:FF"}}
        self.flow._get_setup_device_info = AsyncMock(
            side_effect=[TimeoutError(), setup.HttpApiError("TV unreachable"), metadata]
        )
        for _ in range(2):
            screen = await self.respond(address="192.0.2.1")
            self.assertIsInstance(screen, RequestUserInput)
            self.assertEqual(screen.settings[1]["field"]["text"]["value"], "192.0.2.1")
            self.assertIn("Turn the TV on", str(screen))
            self.assertIn("SmartThings sign-in is retained", str(screen))
            self.assertEqual(self.flow.oauth_data["smartthings_access_token"], "new")
            self.config.add_or_update.assert_not_called()
            self.config.remove.assert_not_called()
            self.driver.reconfigure_devices.assert_not_awaited()

        result = await self.respond(address="192.0.2.1")

        self.assertEqual(type(result).__name__, "SetupComplete")
        self.flow.handle_oauth_response.assert_awaited_once()
        self.config.add_or_update.assert_called_once()
        saved = self.config.add_or_update.call_args.args[0]
        self.assertEqual(saved.identifier, "new-tv")
        self.assertEqual(saved.smartthings_access_token, "new")

    async def test_discovered_tv_timeout_can_retry_with_manual_address(self):
        discovered = DiscoveredDevice("new-tv", "TV", "192.0.2.1")
        self.flow.discovery = MagicMock(devices=[discovered])
        self.flow.discover_devices = AsyncMock(return_value=[discovered])
        await self.authorize_new()
        self.flow._get_setup_device_info = AsyncMock(side_effect=TimeoutError())

        screen = await self.respond(choice="new-tv")
        self.assertIsInstance(screen, RequestUserInput)
        self.config.add_or_update.assert_not_called()

        self.flow._get_setup_device_info.side_effect = None
        self.flow._get_setup_device_info.return_value = {"id": "new-tv", "device": {"name": "TV"}}
        result = await self.respond(address="192.0.2.2")
        self.assertEqual(type(result).__name__, "SetupComplete")
        saved = self.config.add_or_update.call_args.args[0]
        self.assertEqual(saved.address, "192.0.2.2")
        self.assertEqual(saved.smartthings_access_token, "new")
        self.flow.handle_oauth_response.assert_awaited_once()

    async def test_async_setup_probe_closes_http_session_on_response_or_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                metadata = {"id": "new-tv", "device": {"name": "TV"}}
                session = MagicMock()
                session.__aenter__.return_value = session
                response = session.request.return_value.__aenter__.return_value
                response.text = AsyncMock(return_value=json.dumps(metadata))
                entered = asyncio.Event()

                async def wait_for_response():
                    entered.set()
                    await asyncio.Event().wait()

                with patch.object(setup.aiohttp, "ClientSession", return_value=session):
                    if cancel:
                        response.text.side_effect = wait_for_response
                        task = asyncio.create_task(self.flow._get_setup_device_info("192.0.2.1"))
                        await entered.wait()
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        self.assertEqual(await self.flow._get_setup_device_info("192.0.2.1"), metadata)
                session.__aexit__.assert_awaited_once()

    async def test_failed_oauth_update_commit_does_not_mutate_selected_config(self):
        self.flow._selected_config_id = "tv"
        self.driver.reconfigure_devices = AsyncMock(side_effect=RuntimeError("save failed"))
        with self.assertRaises(RuntimeError):
            await self.flow.save_oauth_configuration({"smartthings_access_token": "replacement"})
        self.assertEqual(self.existing.smartthings_access_token, "expired")


class OAuthApplicationTests(unittest.IsolatedAsyncioTestCase):
    """Validate beta 11's apply helper with real framework storage and lifecycle."""

    async def test_apply_persists_selected_tv_and_separates_save_from_runtime_failure(self):
        for failure in (None, "save", "apply"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                config = BaseConfigManager(directory, config_class=SamsungConfig)
                original = tv("tv", smartthings_access_token="old")
                other = tv("other", smartthings_access_token="other-token")
                config.add_or_update(original)
                config.add_or_update(other)
                before = (Path(directory) / "config.json").read_bytes()
                driver = BaseIntegrationDriver(device_class=SamsungTv, entity_classes=[])
                driver.config_manager = config
                # No Remote subscriptions: apply locally without opening connections.
                driver._subscriptions_suspended = True
                device = SamsungTv(config.get("tv"), config_manager=config, driver=driver)
                driver._device_instances["tv"] = device
                flow = setup.SamsungSetupFlow(config, driver=driver)
                flow._selected_config_id = "tv"
                if failure == "apply":
                    device.apply_configuration = AsyncMock(side_effect=RuntimeError("client update failed"))
                fail_save = (
                    patch("ucapi_framework.config.os.replace", side_effect=OSError("save failed"))
                    if failure == "save"
                    else nullcontext()
                )
                credentials = {
                    "smartthings_access_token": "new",
                    "smartthings_refresh_token": "rotated",
                    "smartthings_client_id": "client",
                    "smartthings_client_secret": "secret",
                }
                with fail_save:
                    if failure == "save":
                        with self.assertRaises(DeviceReconfigurationError):
                            await flow.save_oauth_configuration(credentials)
                    elif failure == "apply":
                        with self.assertLogs(setup._LOG, level="WARNING") as logs:
                            await flow.save_oauth_configuration(credentials)
                        self.assertIn("authorization saved", " ".join(logs.output))
                    else:
                        await flow.save_oauth_configuration(credentials)

                reloaded = BaseConfigManager(directory, config_class=SamsungConfig)
                expected = "old" if failure == "save" else "new"
                self.assertEqual(config.get("tv").smartthings_access_token, expected)
                self.assertEqual(reloaded.get("tv").smartthings_access_token, expected)
                self.assertEqual(reloaded.get("other"), other)
                self.assertEqual(original.smartthings_access_token, "old")
                self.assertEqual(reloaded.get("tv").token, "local")
                if failure == "save":
                    self.assertEqual((Path(directory) / "config.json").read_bytes(), before)
                elif failure is None:
                    self.assertEqual(device.device_config.smartthings_access_token, "new")
                await device.disconnect()
