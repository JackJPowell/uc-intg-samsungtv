"""Exercise the pysmartthings 4.x client with mocked HTTP, without network access."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from pysmartthings import SmartThings
from ucapi.media_player import States

from const import SamsungConfig
from tv import SamsungTv


def device_payload(identifier="cloud-tv", **values):
    """Build a minimal SmartThings device response with legacy matching metadata."""
    return {
        "deviceId": identifier,
        "name": "Samsung TV",
        "label": "[TV] Living Room",
        "locationId": "location",
        "type": "OCF",
        "components": [],
        "deviceNetworkId": "AABBCCDDEEFF",
        **values,
    }


def response(payload, status=200):
    """Create an aiohttp response consumed by the real library."""
    result = MagicMock()
    result.status = status
    result.text = AsyncMock(return_value=json.dumps(payload))
    result.json = AsyncMock(return_value=payload)
    result.__aenter__ = AsyncMock(return_value=result)
    result.__aexit__ = AsyncMock(return_value=False)
    return result


class SmartThingsTests(unittest.IsolatedAsyncioTestCase):
    """Check discovery, wire commands, authentication and session ownership."""

    async def asyncSetUp(self):
        self.config = SamsungConfig(
            "tv",
            "Living Room",
            "local-token",
            "192.0.2.1",
            mac_address="AA:BB:CC:DD:EE:FF",
            smartthings_access_token="old-token",
            smartthings_refresh_token="refresh-token",
            smartthings_client_id="client-id",
            smartthings_client_secret="client-secret",
        )
        self.tv = SamsungTv(self.config, loop=asyncio.get_running_loop(), config_manager=MagicMock())
        self.session = MagicMock(spec=aiohttp.ClientSession)
        self.session.headers = {}
        self.session.request = AsyncMock()
        self.session.close = AsyncMock()
        self.api = SmartThings(session=self.session)
        self.api.authenticate("old-token")
        self.tv._smartthings_api = self.api
        self.tv._smartthings_device_id = "cloud-tv"
        self.devices = {"items": [device_payload()]}

    async def test_discovery_prefers_mac_over_name(self):
        self.session.request.return_value = response(
            {
                "items": [
                    device_payload("wrong-tv", deviceNetworkId="112233445566"),
                    device_payload("correct-tv", label="Different name"),
                ]
            }
        )
        self.assertTrue(await self.tv._discover_smartthings_device())
        self.assertEqual(self.tv._smartthings_device_id, "correct-tv")

    async def test_discovery_matches_uuid_and_falls_back_to_name(self):
        for uuid, payload in (
            ("tv-uuid", device_payload("prefix-tv-uuid", label="Different name", deviceNetworkId="")),
            (None, device_payload("named-tv", deviceNetworkId="")),
        ):
            with self.subTest(uuid=uuid):
                self.tv._device_uuid = uuid
                self.session.request.return_value = response({"items": [payload]})
                self.assertTrue(await self.tv._discover_smartthings_device())
                self.assertEqual(self.tv._smartthings_device_id, payload["deviceId"])

    async def test_discovery_searches_all_pages(self):
        self.session.request.side_effect = [
            response(
                {"items": [], "_links": {"next": {"href": "https://api.smartthings.com/v1/devices?max=1&page=2"}}}
            ),
            response(self.devices),
        ]
        self.assertTrue(await self.tv._discover_smartthings_device())
        self.assertEqual(self.tv._smartthings_device_id, "cloud-tv")
        self.assertEqual(self.session.request.call_args.kwargs["params"], {"max": 1, "page": 2})

    async def test_device_lookup_refetches_after_rediscovery(self):
        updated = {"items": [device_payload("new-id")]}
        self.session.request.side_effect = [response({"items": []}), response(updated), response(updated)]
        device = await self.tv._get_smartthings_device()
        self.assertIsNotNone(device)
        self.assertEqual(device.device_id, "new-id")

    async def test_command_failure_returns_false(self):
        self.session.request.side_effect = [response(self.devices), response({}, 500)]
        self.assertFalse(await self.tv.send_smartthings_command("play"))

    async def test_command_wire_payloads(self):
        cases = [
            ("channel_up", "tvChannel", "channelUp"),
            ("channel_down", "tvChannel", "channelDown"),
            ("volume_up", "audioVolume", "volumeUp"),
            ("volume_down", "audioVolume", "volumeDown"),
            ("mute", "audioMute", "mute"),
            ("unmute", "audioMute", "unmute"),
            ("play", "mediaPlayback", "play"),
            ("pause", "mediaPlayback", "pause"),
            ("stop", "mediaPlayback", "stop"),
            ("fast_forward", "mediaPlayback", "fastForward"),
            ("rewind", "mediaPlayback", "rewind"),
            ("menu", "samsungvd.remoteControl", "sendKey"),
            ("tools", "samsungvd.remoteControl", "sendKey"),
        ]
        for name, capability, command in cases:
            with self.subTest(command=name):
                self.session.request.side_effect = [response(self.devices), response({})]
                self.assertTrue(await self.tv.send_smartthings_command(name))
                call = self.session.request.call_args
                self.assertEqual(call.args[0], "POST")
                self.assertEqual(call.args[1].path, "/v1/devices/cloud-tv/commands")
                expected = {"component": "main", "capability": capability, "command": command}
                if name in ("menu", "tools"):
                    expected["arguments"] = ["TOOLS"]
                self.assertEqual(call.kwargs["json"], {"commands": [expected]})

    async def test_power_commands(self):
        for method, command in ((self.tv.power_on_smartthings, "on"), (self.tv.power_off_smartthings, "off")):
            self.session.request.side_effect = [response(self.devices), response({})]
            self.assertTrue(await method())
            self.assertEqual(
                self.session.request.call_args.kwargs["json"],
                {"commands": [{"component": "main", "capability": "switch", "command": command}]},
            )

    async def test_input_source_falls_back_to_samsung_capability(self):
        self.tv._power_state = States.ON
        conflict = {"requestId": "request", "error": {"code": "Conflict", "message": "Unavailable", "details": []}}
        self.session.request.side_effect = [response(self.devices), response(conflict, 409), response({})]
        with (
            patch("tv.asyncio.sleep", new_callable=AsyncMock),
            patch.object(self.tv, "query_smartthings_status_direct", new_callable=AsyncMock),
        ):
            self.assertTrue(await self.tv.set_input_source_smartthings("HDMI2"))
        self.assertEqual(
            self.session.request.call_args.kwargs["json"],
            {
                "commands": [
                    {
                        "component": "main",
                        "capability": "samsungvd.mediaInputSource",
                        "command": "setInputSource",
                        "arguments": ["HDMI2"],
                    }
                ]
            },
        )

    async def test_input_source_falls_back_to_local_key(self):
        self.tv._power_state = States.ON
        self.session.request.side_effect = [response(self.devices), response({}, 500), response({}, 500)]
        with patch.object(self.tv, "send_key", new_callable=AsyncMock) as send, patch.object(self.tv, "push_update"):
            self.assertTrue(await self.tv.set_input_source_smartthings("HDMI2"))
        send.assert_awaited_once_with("KEY_HDMI2")

    async def test_authentication_failure_refreshes_existing_client_and_retries(self):
        self.session.request.side_effect = [response({}, 401), response(self.devices)]
        worker = MagicMock()
        worker.__aenter__ = AsyncMock(return_value=worker)
        worker.__aexit__ = AsyncMock(return_value=False)
        worker.post.return_value = response(
            {"access_token": "new-token", "refresh_token": "rotated", "expires_in": 86400}
        )
        with patch("tv.aiohttp.TCPConnector"), patch("tv.aiohttp.ClientSession", return_value=worker):
            device = await self.tv._get_smartthings_device()
        self.assertIsNotNone(device)
        self.assertEqual(device.device_id, "cloud-tv")
        self.assertIs(self.tv._smartthings_api, self.api)
        self.assertEqual(self.session.request.call_args.kwargs["headers"]["Authorization"], "Bearer new-token")
        self.assertEqual(self.config.smartthings_refresh_token, "rotated")
        self.tv._config_manager.update.assert_called_once_with(self.config)
        self.assertEqual(worker.post.call_args.args[0], "https://api.smartthings.com/oauth/token")
        self.assertEqual(worker.post.call_args.kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(
            worker.post.call_args.kwargs["headers"]["Authorization"],
            aiohttp.encode_basic_auth("client-id", "client-secret"),
        )

    async def test_discovery_handles_new_authentication_exception(self):
        self.session.request.return_value = response({}, 401)
        with patch.object(self.tv, "_refresh_smartthings_token", new_callable=AsyncMock) as refresh:
            self.assertFalse(await self.tv._discover_smartthings_device())
        refresh.assert_awaited_once()

    async def test_client_initialization_and_owned_session_cleanup(self):
        self.session.request.return_value = response(self.devices)
        with patch("tv.aiohttp.TCPConnector"), patch("tv.aiohttp.ClientSession", return_value=self.session):
            await self.tv._init_smartthings_client()
        self.assertEqual(self.tv.smartthings_connection_status, "connected")
        self.assertEqual(self.session.request.call_args.kwargs["headers"]["Authorization"], "Bearer old-token")
        await self.tv.disconnect()
        self.session.close.assert_awaited_once()
        self.assertIsNone(self.tv._smartthings_api)
        self.assertIsNone(self.tv._smartthings_session)

    async def test_failed_initialization_closes_owned_session(self):
        with (
            patch("tv.aiohttp.TCPConnector"),
            patch("tv.aiohttp.ClientSession", return_value=self.session),
            patch("tv.SmartThings", side_effect=RuntimeError("initialization failed")),
        ):
            await self.tv._init_smartthings_client()
        self.assertEqual(self.tv.smartthings_connection_status, "disconnected")
        self.session.close.assert_awaited_once()
        self.assertIsNone(self.tv._smartthings_session)

    async def test_absolute_volume_wire_payload_and_refresh(self):
        self.session.request.side_effect = [response(self.devices), response({})]
        with (
            patch("tv.asyncio.sleep", new_callable=AsyncMock),
            patch.object(self.tv, "query_smartthings_status_direct", new_callable=AsyncMock) as query,
        ):
            self.assertTrue(await self.tv.set_volume(25))
        self.assertEqual(
            self.session.request.call_args.kwargs["json"],
            {
                "commands": [
                    {"component": "main", "capability": "audioVolume", "command": "setVolume", "arguments": [25]}
                ]
            },
        )
        query.assert_awaited_once_with(emit=True)

    async def test_absolute_volume_failure_is_reported(self):
        self.session.request.side_effect = [response(self.devices), response({}, 500)]
        self.assertFalse(await self.tv.set_volume(25))
