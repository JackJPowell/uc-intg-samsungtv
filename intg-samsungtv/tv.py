"""
This module implements the Samsung TV communication of the Remote Two integration driver.

"""

import asyncio
import contextlib
import json
import logging
import ssl
import time
from asyncio import AbstractEventLoop
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import aiohttp
import certifi
import wakeonlan
from pysmartthings import Capability, Command, Device, SmartThings, SmartThingsAuthenticationFailedError
from samsungtvws import SamsungTVWS
from samsungtvws.async_remote import SamsungTVWSAsyncRemote
from samsungtvws.async_rest import SamsungTVAsyncRest
from samsungtvws.event import ED_INSTALLED_APP_EVENT, parse_installed_app
from samsungtvws.exceptions import HttpApiError
from samsungtvws.remote import ChannelEmitCommand, SendRemoteKey
from ucapi.media_player import Attributes as MediaAttr
from ucapi.media_player import States as MediaStates
from ucapi.select import States as SelectStates
from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, ExternalClientDevice
from ucapi_framework.helpers import SelectAttributes

from const import SamsungConfig

_LOG = logging.getLogger(__name__)


class SamsungTv(ExternalClientDevice):
    """Representing an Samsung TV Device."""

    def __init__(
        self,
        device_config: SamsungConfig,
        loop: AbstractEventLoop | None = None,
        config_manager: BaseConfigManager[SamsungConfig] | None = None,
        driver: BaseIntegrationDriver | None = None,
    ) -> None:
        """Create instance."""
        super().__init__(
            device_config,
            loop,
            enable_watchdog=False,
            max_reconnect_attempts=None,
            config_manager=config_manager,
            driver=driver,
        )
        self._mac_address: str = device_config.mac_address or ""
        self._app_list: dict[str, str] = {}
        self._input_source_map: dict[str, str] = {}
        self._input_source_labels: dict[str, str] = {}
        self._end_of_power_off: datetime | None = None
        self._end_of_power_on: datetime | None = None
        self._active_source: str = ""
        self._power_on_task: asyncio.Task | None = None
        self._smartthings_power_on_task: asyncio.Task | None = None
        self._power_on_timer: asyncio.TimerHandle | None = None
        self._power_command_lock = asyncio.Lock()
        self._power_state: MediaStates | None = None
        self._device_uuid: str | None = None  # TV's UUID from REST API (duid)
        self._muted: bool | None = None  # Mute state from SmartThings
        self._volume: int | None = None  # Volume level from SmartThings
        self._media_title: str | None = None  # Current channel/media title from SmartThings

        # SmartThings Cloud API client (optional - for features like input source)
        self._smartthings_api: SmartThings | None = None
        self._smartthings_session: aiohttp.ClientSession | None = None
        self._smartthings_device_id: str | None = None
        self._smartthings_connection_status = "unknown" if device_config.smartthings_access_token else "not_configured"
        self._last_smartthings_poll: datetime | None = None
        self._smartthings_capabilities: set[str] = set()

    @property
    def identifier(self) -> str:
        """Return the device identifier."""
        if not self._device_config.identifier:
            raise ValueError("Instance not initialized, no identifier available")
        return self._device_config.identifier

    @property
    def log_id(self) -> str:
        """Return a log identifier."""
        return self._device_config.name if self._device_config.name else self._device_config.identifier

    @property
    def name(self) -> str:
        """Return the device name."""
        return self._device_config.name

    @property
    def address(self) -> str | None:
        """Return the optional device address."""
        return self._device_config.address

    @property
    def state(self) -> MediaStates | None:
        """Return the device state."""
        if self.power_on_in_progress:
            return MediaStates.ON
        if self._power_state is None:
            return MediaStates.OFF
        return self._power_state

    def check_client_connected(self) -> bool:
        """
        Check if the external client (SamsungTVWSAsyncRemote) is connected.

        Note: Network connection does NOT always indicate power state.
        - Frame TVs maintain connection even when off (in art mode)
        - Older TVs maintain connection for ~65 seconds after power off
        Use get_power_state() or the state property for actual power status.
        """
        return self._client is not None and self._client.is_alive()

    @property
    def source_list(self) -> list[str]:
        """Return a list of available input sources."""
        sources: list[str] = []
        seen: set[str] = set()

        def add_source(name: str) -> None:
            if name and name not in seen:
                sources.append(name)
                seen.add(name)

        # Prefer canonical SmartThings-mapped display labels
        if self._input_source_labels:
            if "dtv" in self._input_source_labels:
                add_source(self._input_source_labels["dtv"])
            else:
                add_source("TV")

            for source_id in sorted(self._input_source_labels.keys()):
                if source_id == "dtv":
                    continue
                add_source(self._input_source_labels[source_id])
        else:
            add_source("TV")
            for source in ["HDMI", "HDMI1", "HDMI2", "HDMI3", "HDMI4"]:
                add_source(source)

        # Add installed apps if available
        if self._app_list:
            for app_name in sorted(self._app_list.keys()):
                add_source(app_name)

        return sources

    @property
    def source(self) -> str:
        """Return the current input source."""
        return self._active_source

    @property
    def volume(self) -> int | None:
        """Return the current volume level (0-100)."""
        return self._volume

    @property
    def muted(self) -> bool | None:
        """Return the current mute state."""
        return self._muted

    @property
    def media_title(self) -> str | None:
        """Return the current media/channel title."""
        return self._media_title

    @property
    def smartthings_connection_status(self) -> str:
        """Return SmartThings connection status verified during client setup."""
        return self._smartthings_connection_status

    @property
    def app_list(self) -> dict[str, str]:
        """Return the dict of installed apps {name: appId}."""
        return self._app_list

    def get_select_attributes(self) -> Any:
        """Return current select attributes for the app-list select entity."""

        state = SelectStates.ON if self._power_state == MediaStates.ON else SelectStates.UNAVAILABLE
        # Match _active_source against app list keys case-insensitively so that
        # SmartThings casing (e.g. "netflix") maps to display names (e.g. "Netflix").
        app_list_lower = {k.lower(): k for k in self._app_list}
        matched_name = app_list_lower.get(self._active_source.lower(), "")

        return SelectAttributes(
            STATE=state,
            CURRENT_OPTION=matched_name,
            OPTIONS=sorted(self._app_list.keys()),
        )

    def _build_input_display_label(self, source_id: str, friendly_name: str) -> str:
        """Build display label for a SmartThings input source."""
        source_id = source_id.strip()
        friendly_name = friendly_name.strip()

        if source_id.lower() == "dtv":
            return "TV"

        if (
            friendly_name
            and friendly_name.lower() != source_id.lower()
            and not friendly_name.lower().startswith("unknown")
        ):
            return f"{source_id} - {friendly_name}"

        return source_id

    def _set_smartthings_input_mappings(self, source_map_list: list[dict[str, Any]]) -> None:
        """Build SmartThings input source mappings."""
        input_source_map: dict[str, str] = {}
        input_source_labels: dict[str, str] = {}

        for source_obj in source_map_list:
            source_id = str(source_obj.get("id", "")).strip()
            friendly_name = str(source_obj.get("name", "")).strip()

            if not source_id:
                continue

            display_label = self._build_input_display_label(source_id, friendly_name)

            # Canonical display label for this source id
            input_source_labels[source_id] = display_label

            # Main selectable display label
            input_source_map[display_label] = source_id

            # Backward-compatible aliases, but not shown separately in source_list
            input_source_map[source_id] = source_id

            if source_id.lower() == "dtv":
                input_source_map["TV"] = source_id
                input_source_map["dtv"] = source_id

            if friendly_name:
                input_source_map[friendly_name] = source_id

        self._input_source_map = input_source_map
        self._input_source_labels = input_source_labels

    def _resolve_source_id(self, source_name: str) -> str:
        """Resolve a UI/display source name to the actual source id."""
        if not source_name:
            return source_name

        resolved = self._input_source_map.get(source_name, source_name)

        if isinstance(resolved, str) and resolved.lower() == "tv":
            return "dtv"

        return resolved

    async def select_option(self, app_name: str) -> bool:
        """Select an input source or launch an app by name and return True on success."""
        source_id = self._resolve_source_id(app_name)

        # SmartThings-friendly input mapping
        if source_id in self._input_source_labels or app_name in self._input_source_map:
            try:
                ok = await self.set_input_source_smartthings(source_id)
                if ok:
                    # Optimistically update active source so the select entity reflects
                    # the selection immediately, before SmartThings confirms it.
                    self._active_source = self._input_source_labels.get(source_id, app_name)
                    self.push_update()
                return ok
            except Exception as ex:  # pylint: disable=broad-exception-caught
                _LOG.error(
                    "[%s] Failed to switch input '%s' (%s): %s",
                    self.log_id,
                    app_name,
                    source_id,
                    ex,
                )
                return False

        # These sources are advertised even without SmartThings. Keep the
        # local key fallback reachable instead of treating them as unknown apps.
        if source_id.lower() in {"dtv", "hdmi", "hdmi1", "hdmi2", "hdmi3", "hdmi4"}:
            return await self._set_input_source_key_fallback(source_id)

        if app_name not in self._app_list:
            _LOG.warning("[%s] Unknown app/input '%s' in select_option", self.log_id, app_name)
            return False
        try:
            await self.launch_app(app_name=app_name)
            # Optimistically update active source so the select entity reflects
            # the selection immediately, before SmartThings confirms it.
            self._active_source = app_name
            self.push_update()
            return True
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Failed to launch app '%s': %s", self.log_id, app_name, ex)
            return False

    @property
    def attributes(self) -> dict[str, Any]:
        """Return the device attributes."""
        updated_data: dict[str, Any] = {
            MediaAttr.STATE: self.state,
        }
        if self.source_list:
            updated_data[MediaAttr.SOURCE_LIST] = self.source_list
        if self.source:
            updated_data[MediaAttr.SOURCE] = self.source
        return updated_data

    @property
    def power_off_in_progress(self) -> bool:
        """Return if power off has been recently requested."""
        return self._end_of_power_off is not None and self._end_of_power_off > datetime.now(UTC)

    @property
    def power_on_in_progress(self) -> bool:
        """Return if power on has been recently requested."""
        return (self._end_of_power_on is not None and self._end_of_power_on > datetime.now(UTC)) or (
            self._power_on_task is not None and not self._power_on_task.done()
        )

    @property
    def power_state(self) -> MediaStates | None:
        """Return the current power state."""
        if self.power_on_in_progress:
            return MediaStates.ON
        if self._power_state is None:
            return MediaStates.OFF
        return self._power_state

    @property
    def timeout(self) -> int:
        """Return the timeout for the connection."""
        if self._device_config.token == "":
            return 30
        return 3

    async def create_client(self) -> SamsungTVWSAsyncRemote:
        """
        Create the Samsung TV WebSocket client instance.

        Called by base class when connecting.
        """
        _LOG.debug("[%s] Creating client for %s", self.log_id, self._device_config.address)
        return SamsungTVWSAsyncRemote(
            host=self._device_config.address,
            port=8002,
            key_press_delay=0.1,
            token=self._device_config.token,
            name="Unfolded Circle Remote",
            timeout=self.timeout,
        )

    async def connect_client(self) -> None:
        """
        Connect and set up the Samsung TV client.

        Called by base class after create_client().
        Note: We don't raise exceptions here because a TV that doesn't respond
        is simply OFF, not in an error state. The watchdog will keep trying.
        """
        try:
            await self._client.start_listening(self.handle_remote_event)
        except Exception as err:  # pylint: disable=broad-exception-caught
            _LOG.debug("[%s] Could not connect (TV likely off): %s", self.log_id, err)
            self._power_state = MediaStates.OFF
            self.push_update()
            return

        # Update token if it changed during connection
        if self._client.token and self._client.token != self._device_config.token:
            _LOG.debug("[%s] Token updated", self.log_id)
            self._device_config.token = self._client.token
            if self._config_manager:
                self._config_manager.update(self._device_config)

        # Verify connection - if not alive, TV is just off
        if not self._client.is_alive():
            _LOG.debug("[%s] Connection not alive, TV is off", self.log_id)
            self._power_state = MediaStates.OFF
            self.push_update()
            return

        # Get initial state
        self.get_power_state()

        # Get device UUID from REST API for SmartThings matching
        device_info = self.get_device_info()
        if device_info and "device" in device_info:
            duid = device_info["device"].get("duid")
            if duid:
                # Extract UUID from "uuid:919b18c4-1db7-4f71-8230-fd62c3b92413" format
                self._device_uuid = duid.replace("uuid:", "")
                _LOG.debug("[%s] Extracted device UUID: %s", self.log_id, self._device_uuid)

        # Initialize SmartThings API client first if OAuth token is configured
        # This allows SmartThings to be used as fallback when fetching app list
        if self._device_config.smartthings_access_token and not self._smartthings_api:
            await self._init_smartthings_client()

        # SmartThings initialization verifies both API access and that this TV
        # is registered. Notify the status sensor without waiting for a poll.
        # This also publishes the not_configured status after reconnecting.
        self.push_update()

        await asyncio.sleep(1)
        await self._update_app_list()

        # Query SmartThings for initial status if configured
        if self._smartthings_api and self._smartthings_device_id:
            # Debug: Print all available SmartThings attributes
            await self.debug_smartthings_all_attributes()
            # Normal status query
            await self.query_smartthings_status_direct(emit=True)

    async def _init_smartthings_client(self) -> None:
        """
        Initialize SmartThings API client and discover the TV device.

        Called during connect_client if SmartThings OAuth token is configured.
        Automatically refreshes tokens aggressively for battery-powered devices.
        """
        if not self._device_config.smartthings_access_token:
            # No SmartThings authentication configured
            self._smartthings_connection_status = "not_configured"
            return

        # Aggressive token refresh strategy for battery-powered devices
        # Refresh if token expires within 12 hours (50% of 24hr token lifetime)
        # This ensures we refresh whenever the device is awake
        if self._device_config.smartthings_token_expires:
            time_until_expiry = self._device_config.smartthings_token_expires - time.time()
            if time_until_expiry <= 43200:  # 12 hours in seconds
                _LOG.info(
                    "[%s] SmartThings OAuth token expires in %.1f hours, refreshing proactively",
                    self.log_id,
                    time_until_expiry / 3600,
                )
                await self._refresh_smartthings_token()

        token = self._device_config.smartthings_access_token

        try:
            # Create aiohttp session for SmartThings API with certifi CA bundle
            # Uses up-to-date Mozilla CA bundle which includes GTS Root R4
            ssl_context = ssl.create_default_context(cafile=certifi.where())
            connector = aiohttp.TCPConnector(ssl=ssl_context)
            if self._smartthings_session:
                await self._smartthings_session.close()
            self._smartthings_session = aiohttp.ClientSession(connector=connector)
            self._smartthings_api = SmartThings(session=self._smartthings_session)
            self._smartthings_api.authenticate(token)
            _LOG.debug("[%s] SmartThings API client initialized", self.log_id)  # Discover the device in SmartThings
            if await self._discover_smartthings_device():
                self._smartthings_connection_status = "connected"
            else:
                # A successful API client is not sufficient: the configured TV
                # must also be visible in the user's SmartThings device list.
                self._smartthings_connection_status = "device_not_found"
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.warning("[%s] Failed to initialize SmartThings client: %s", self.log_id, ex)
            self._smartthings_api = None
            self._smartthings_device_id = None
            self._smartthings_connection_status = "disconnected"
            if self._smartthings_session:
                await self._smartthings_session.close()
                self._smartthings_session = None

    async def _refresh_smartthings_token(self) -> None:
        """
        Refresh SmartThings OAuth access token using refresh token via worker.

        Updates the device config with new access token and expiration time.
        """
        if not self._device_config.smartthings_refresh_token:
            _LOG.error("[%s] Cannot refresh token: no refresh token available", self.log_id)
            return

        try:
            # Use certifi CA bundle for SSL verification
            ssl_context = ssl.create_default_context(cafile=certifi.where())
            connector = aiohttp.TCPConnector(ssl=ssl_context)
            async with aiohttp.ClientSession(connector=connector) as session:
                # Use Cloudflare Worker to refresh token (keeps client credentials secure)
                data = {
                    "refresh_token": self._device_config.smartthings_refresh_token,
                }

                async with session.post(
                    # Use the worker URL assigned during setup so each user always
                    # hits their own sub-worker (which holds the matching client credentials).
                    # Fall back to the coordinator for configs created before multi-worker support.
                    f"{self._device_config.smartthings_worker_url or 'https://smartthings.jackattack51.workers.dev'}/refresh",
                    json=data,
                    headers={"Content-Type": "application/json"},
                ) as response:
                    response_text = await response.text()
                    if response.status != 200:
                        _LOG.error(
                            "[%s] Failed to refresh SmartThings token (status %d): %s",
                            self.log_id,
                            response.status,
                            response_text,
                        )
                        return

                    token_data = await response.json()
                    access_token = token_data.get("access_token")
                    refresh_token = token_data.get("refresh_token")
                    expires_in = token_data.get("expires_in", 86400)  # Default 24 hours

                    if not access_token:
                        _LOG.error("[%s] No access token in refresh response", self.log_id)
                        return

                    # Update device config with new tokens
                    self._device_config.smartthings_access_token = access_token
                    if self._smartthings_api:
                        self._smartthings_api.authenticate(access_token)
                    if refresh_token:
                        # New refresh token may be provided
                        self._device_config.smartthings_refresh_token = refresh_token
                    self._device_config.smartthings_token_expires = int(time.time()) + expires_in

                    # Save updated config
                    if self._config_manager:
                        self._config_manager.update(self._device_config)

                    _LOG.info(
                        "[%s] Successfully refreshed SmartThings OAuth token (expires in %d seconds)",
                        self.log_id,
                        expires_in,
                    )

        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Error refreshing SmartThings token: %s", self.log_id, ex)

    async def disconnect_client(self) -> None:
        """
        Disconnect the Samsung TV client.

        Called by base class during disconnect.
        """
        if self._client:
            await self._client.close()

        # The integration owns the certifi-configured aiohttp session.
        if self._smartthings_session:
            await self._smartthings_session.close()
            self._smartthings_session = None

        # Clean up SmartThings client
        if self._smartthings_api:
            self._smartthings_api = None
            self._smartthings_device_id = None
            self._input_source_map = {}
            self._input_source_labels = {}

    async def disconnect(self) -> None:
        """
        Disconnect from Samsung.

        Override base class to emit OFF state instead of DISCONNECTED.
        For a TV, disconnecting means it's off, not unavailable.
        """
        _LOG.debug("[%s] Disconnecting from device", self.log_id)
        await self._cancel_power_on()

        # Disconnect the client
        if self._client:
            with contextlib.suppress(Exception):
                await self.disconnect_client()
            self._client = None

        self._is_connected = False
        self._power_state = MediaStates.OFF

        # Notify entities of OFF state
        self.push_update()
        _LOG.debug("[%s] Disconnected", self.log_id)

    async def close(self) -> None:
        """Close the connection."""
        await self._cancel_power_on()

        # Close connection
        if self._client:
            await self._client.close()
            self._client = None

    async def _cancel_power_on(self) -> None:
        """Cancel an obsolete wake when powering off or closing the device."""
        if self._power_on_timer:
            self._power_on_timer.cancel()
            self._power_on_timer = None
        self._end_of_power_on = None
        if self._power_on_task and not self._power_on_task.done():
            self._power_on_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._power_on_task
        self._power_on_task = None
        if self._smartthings_power_on_task and not self._smartthings_power_on_task.done():
            self._smartthings_power_on_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._smartthings_power_on_task
        self._smartthings_power_on_task = None

    async def check_connection_and_reconnect(self) -> None:
        """Check if the connection is alive and reconnect if not."""
        if self._client is None:
            _LOG.debug("[%s] Client is None, connecting", self.log_id)
            await self.connect()
            return

        if not self._client.is_alive():
            _LOG.debug("[%s] Connection lost, reconnecting", self.log_id)
            with contextlib.suppress(Exception):
                await self._client.close()
            self._client = None
            await self.connect()

    async def _process_update(self, data: dict[str, Any]) -> None:  # pylint: disable=too-many-branches
        """Process device state updates."""
        _LOG.debug("[%s] Process update", self.log_id)
        update: dict[str, Any] = {}

        # We only update device state (playing, paused, etc) if the power state is On
        # otherwise we'll set the state to Off in the polling method
        if hasattr(data, "device_state"):
            self._state = data.device_state
            update[MediaAttr.STATE] = data.device_state
        else:
            _LOG.debug("[%s] No device_state in update data", self.log_id)

    async def _update_app_list(self) -> None:
        """Update the list of installed applications."""
        _LOG.debug("[%s] Updating app list", self.log_id)

        try:
            if self._client and self._client.is_alive():
                # Request app list - this returns the parsed list directly
                app_list = await self._client.app_list()

                if app_list:
                    # Successfully got app list from the async method
                    _LOG.debug(
                        "[%s] Retrieved %d apps via app_list()",
                        self.log_id,
                        len(app_list),
                    )
                    # Convert list to dict format
                    self._app_list = {app["name"]: app["appId"] for app in app_list}
                elif not self._app_list:
                    # Fallback: try the alternative command-based method
                    _LOG.debug(
                        "[%s] app_list() returned None, trying alternative method",
                        self.log_id,
                    )
                    await self._get_app_list_via_remote()

            # Log result
            if self._app_list:
                _LOG.debug(
                    "[%s] App list updated with %d apps",
                    self.log_id,
                    len(self._app_list),
                )
            else:
                _LOG.warning("[%s] No apps found in app list", self.log_id)
                # Try SmartThings as fallback if enabled
                if self._smartthings_api:
                    _LOG.debug(
                        "[%s] Attempting to retrieve source list from SmartThings",
                        self.log_id,
                    )
                    smartthings_sources = await self._get_smartthings_source_list()
                    if smartthings_sources:
                        _LOG.debug(
                            "[%s] Adding %d sources from SmartThings to app list",
                            self.log_id,
                            len(smartthings_sources),
                        )
                        # Merge SmartThings sources into _app_list so they persist
                        # and are included in the source_list property
                        self._app_list.update(smartthings_sources)

        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.exception("[%s] Error updating app list: %s", self.log_id, ex)

        # Notify entities of updated source list
        _LOG.debug(
            "[%s] Pushing source list update with %d items",
            self.log_id,
            len(self.source_list),
        )
        self.push_update()

    async def _get_app_list_via_remote(self) -> dict[str, str]:
        if not self.is_connected:
            return {}
        try:
            app_list = await self._client.send_command(ChannelEmitCommand.get_installed_app())
            if app_list is None:
                return {}
        except Exception:  # pylint: disable=broad-exception-caught
            _LOG.exception("[%s] App list: remote error", self.log_id)
            return {}
        return {}

    async def launch_app(self, app_id: str | None = None, app_name: str | None = None) -> None:
        """Launch an app on the TV."""
        if self.power_off_in_progress:
            _LOG.debug("[%s] TV is powering off, not sending launch_app command", self.log_id)
            return
        if app_name:
            resolved_source = self._resolve_source_id(app_name)

            # SmartThings-friendly input mapping takes priority when available
            if app_name in self._input_source_map or resolved_source in self._input_source_labels:
                await self.set_input_source_smartthings(resolved_source)
                return

            if app_name == "TV":
                await self.send_key("KEY_TV")
                return
            elif app_name in ["HDMI", "HDMI1", "HDMI2", "HDMI3", "HDMI4"]:
                # Try SmartThings API first for HDMI inputs (local API doesn't support this)
                if self._smartthings_api and self._smartthings_device_id:
                    _LOG.debug(
                        "[%s] Using SmartThings API for HDMI input: %s",
                        self.log_id,
                        app_name,
                    )
                    success = await self.set_input_source_smartthings(resolved_source)
                    if success:
                        return
                    _LOG.warning(
                        "[%s] SmartThings failed for %s, falling back to KEY command",
                        self.log_id,
                        app_name,
                    )

                # Fallback to local KEY commands (may not work on all models)
                if app_name == "HDMI":
                    await self.send_key("KEY_HDMI")
                elif app_name == "HDMI1":
                    await self.send_key("KEY_HDMI1")
                elif app_name == "HDMI2":
                    await self.send_key("KEY_HDMI2")
                elif app_name == "HDMI3":
                    await self.send_key("KEY_HDMI3")
                elif app_name == "HDMI4":
                    await self.send_key("KEY_HDMI4")
                return
            else:
                # Get app_id from app list, with error handling
                app_id = self._app_list.get(app_name)
                if app_id is None:
                    _LOG.warning(
                        "[%s] App '%s' not found in app list, cannot launch",
                        self.log_id,
                        app_name,
                    )
                    return

        if app_id is None:
            _LOG.error("[%s] No app_id provided to launch_app", self.log_id)
            return

        async with aiohttp.ClientSession() as session:
            with contextlib.suppress(HttpApiError):
                rest_api = SamsungTVAsyncRest(host=self._device_config.address, port=8002, session=session)
                await rest_api.rest_app_run(app_id)

        # Query SmartThings for updated source after launching app
        if self._smartthings_api:
            await asyncio.sleep(1)  # Give app time to launch
            await self.query_smartthings_status_direct(emit=True)

    async def send_key(self, key: str, **kwargs: Any) -> None:
        """Send a key to the TV."""
        hold_time = kwargs.get("hold_time", None)  # in ms
        query_status = kwargs.get("query_status", True)  # Whether to query SmartThings after
        await self.check_connection_and_reconnect()
        if self._client is not None and self._client.is_alive():
            hold_time = float(hold_time / 1000) if hold_time else None
            if hold_time:
                await self._client.send_command(SendRemoteKey.hold(key, hold_time))
            else:
                await self._client.send_command(SendRemoteKey.click(key))

            # Query SmartThings status after volume/playback/mute keys for status updates
            if (
                query_status
                and self._smartthings_api
                and key
                in [
                    "KEY_VOLUP",
                    "KEY_VOLDOWN",
                    "KEY_MUTE",
                    "KEY_PLAY",
                    "KEY_PAUSE",
                    "KEY_STOP",
                    "KEY_PLAYPAUSE",
                    "KEY_FF",
                    "KEY_REWIND",
                ]
            ):
                # Small delay for TV to process command
                await asyncio.sleep(0.3)
                await self.query_smartthings_status_direct(emit=True)
            return
        _LOG.error(
            "[%s] Cannot send key '%s', TV is not connected (_client: %s)",
            self.log_id,
            key,
            self._client is not None,
        )

    async def toggle_power(self, power: bool | None = None) -> None:
        """Serialize power requests so overlapping activities cannot send two toggles."""
        async with self._power_command_lock:
            await self._toggle_power(power)

    async def _toggle_power(self, power: bool | None = None) -> None:
        """
        Handle power state change.

        Frame TVs maintain network connection even when off/in standby, so we use
        REST API to determine actual power state. Older TVs use network connection.
        """
        if self.power_off_in_progress and power is False:
            _LOG.debug("[%s] Already powering off, ignoring repeated off command", self.log_id)
            return

        if self.power_on_in_progress:
            if power is True:
                _LOG.debug("[%s] Already powering on, ignoring repeated on command", self.log_id)
                return
            # An opposite request (including Toggle) supersedes the wake now.
            # Stop WOL/cloud work before it can undo the new Off request.
            power = False

        # Determine target power state
        if power is None:
            self.get_power_state(emit=False)
            power = self.power_off_in_progress or self._power_state in [MediaStates.OFF, MediaStates.STANDBY]

        if power:
            # === POWER ON ===
            await self._handle_power_on()
        else:
            # === POWER OFF ===
            await self._cancel_power_on()
            await self._handle_power_off()

        self.push_update()

    async def _handle_power_on(self) -> None:
        """Handle turning the TV on."""
        if self.power_on_in_progress:
            return
        # Preserve the shutdown grace while reading: a lingering socket must not
        # be mistaken for an already awake TV when reversing a recent shutdown.
        reversing_shutdown = self.power_off_in_progress
        self.get_power_state(emit=False)
        if self._power_state == MediaStates.ON:
            self._end_of_power_off = None
            _LOG.debug("[%s] Device is already fully ON", self.log_id)
            return

        # Remember the On target while waking so repeated On requests cannot
        # toggle twice on a lagging observation. Off/Toggle can interrupt it.
        self._end_of_power_on = datetime.now(UTC) + timedelta(seconds=17)
        if self._power_on_timer:
            self._power_on_timer.cancel()
        self._power_on_timer = asyncio.get_running_loop().call_later(17, self._finish_power_on)
        if reversing_shutdown:
            # The API may still accept keys before the TV can wake via WOL.
            # Keep the grace active during reconciliation so a lingering socket
            # on older TVs is not mistaken for proof that the screen is On.
            await self.check_connection_and_reconnect()
            self.get_power_state(emit=False)
            if self._power_state != MediaStates.ON and self.check_client_connected():
                await self.send_key("KEY_POWER")
            self._end_of_power_off = None
        elif self._power_state == MediaStates.STANDBY:
            if await self._send_power_key_if_state(MediaStates.STANDBY):
                self._power_state = MediaStates.ON
                return
            if self._power_state == MediaStates.ON:
                return

        # Keep the existing WOL fallback after shutdown cancellation.
        if self._smartthings_api and not reversing_shutdown:
            self._smartthings_power_on_task = asyncio.create_task(self.power_on_smartthings())
        _LOG.debug("[%s] Initiating Wake-on-LAN", self.log_id)
        self._power_on_task = asyncio.create_task(self.power_on_wol())

    def _finish_power_on(self) -> None:
        """Publish a fresh observation when the startup guard expires."""
        if self._power_on_task and not self._power_on_task.done():
            self._power_on_timer = asyncio.get_running_loop().call_later(1, self._finish_power_on)
            return
        self._power_on_timer = None
        self._end_of_power_on = None
        self.get_power_state()

    async def _send_power_key_if_state(self, expected: MediaStates) -> bool:
        """Reconcile state after reconnecting before sending a power toggle."""
        await self.check_connection_and_reconnect()
        self.get_power_state(emit=False)
        if self._power_state != expected or not self.check_client_connected():
            _LOG.debug("[%s] Skipping power toggle after state reconciliation", self.log_id)
            return False
        await self.send_key("KEY_POWER")
        return True

    async def _handle_power_off(self) -> None:
        """Handle turning the TV off."""
        self.get_power_state(emit=False)
        if self._power_state in (MediaStates.OFF, MediaStates.STANDBY):
            _LOG.debug("[%s] Device is already off or in standby", self.log_id)
            return
        # Use SmartThings if available for more reliable power off
        if self._smartthings_api and self._smartthings_device_id:
            _LOG.debug("[%s] Using SmartThings to turn off", self.log_id)
            success = await self.power_off_smartthings()
            if not success:
                # Fallback to KEY_POWER if SmartThings fails
                _LOG.warning("[%s] SmartThings power off failed, using KEY_POWER", self.log_id)
                if not await self._send_power_key_if_state(MediaStates.ON):
                    return
        else:
            _LOG.debug("[%s] Sending KEY_POWER to turn off", self.log_id)
            if not await self._send_power_key_if_state(MediaStates.ON):
                return

        if self.device_config.supports_art_mode:
            # Frame TVs with art mode - power off enters art mode/standby
            # These typically transition to standby quickly (REST API will report "standby")
            _LOG.debug("[%s] Frame TV: will enter art mode/standby", self.log_id)
            self._end_of_power_off = datetime.now(UTC) + timedelta(seconds=5)
            self._power_state = MediaStates.STANDBY
        else:
            # Regular TVs - power off fully, but network connection can take
            # up to 65 seconds to drop. REST API should report "off" immediately though.
            _LOG.debug(
                "[%s] Regular TV: entering power off (network may stay alive briefly)",
                self.log_id,
            )
            self._end_of_power_off = datetime.now(UTC) + timedelta(seconds=65)
            self._power_state = MediaStates.OFF

    async def power_on_wol(self) -> None:
        """
        Power on the TV using Wake-on-LAN.

        Sends magic packets and waits for the TV to respond.
        Uses REST API to check actual power state (works for all Samsung TVs).
        """
        _LOG.debug("[%s] Starting Wake-on-LAN sequence", self.log_id)

        for i in range(8):
            _LOG.debug("[%s] Sending magic packet (%s/8)", self.log_id, i + 1)
            wakeonlan.wake(self._device_config.mac_address)
            await asyncio.sleep(2)

            # Check if TV has powered on
            await self.check_connection_and_reconnect()

            # Check actual power state via REST API (works for all TVs)
            self.get_power_state()
            if self._power_state == MediaStates.ON:
                _LOG.debug("[%s] TV powered on successfully (state: ON)", self.log_id)
                break
            else:
                _LOG.debug(
                    "[%s] TV not fully on yet (state: %s)",
                    self.log_id,
                    self._power_state,
                )

        # Final state check
        self.get_power_state()
        if self._power_state != MediaStates.ON:
            _LOG.warning(
                "[%s] Unable to wake TV after 8 attempts (final state: %s)",
                self.log_id,
                self._power_state,
            )

        if self._power_on_task is asyncio.current_task():
            self._power_on_task = None
        # A failed wake can report OFF immediately. A successful wake keeps the
        # On target briefly to deduplicate requests on lagging observations.
        if self._power_state != MediaStates.ON:
            self._end_of_power_on = None
            if self._power_on_timer:
                self._power_on_timer.cancel()
                self._power_on_timer = None
        self.push_update()

    def get_power_state(self, *, emit: bool = True) -> None:
        """
        Return the power status of the device.

        REST API works for all Samsung TVs, but only TVs with reports_power_state=True
        actually report their power state. For others, fall back to network state.
        """
        if self.device_config.reports_power_state:
            # This TV is configured to report power state via REST API
            # Query the REST API for actual power state
            device_info = self.get_device_info()
            power_state = device_info.get("device", {}).get("PowerState", None)

            if power_state:
                # REST API successfully returned power state
                match power_state:
                    case "on":
                        self._power_state = MediaStates.ON
                        _LOG.debug("[%s] REST API reports: ON", self.log_id)
                    case "standby":
                        self._power_state = MediaStates.STANDBY
                        _LOG.debug(
                            "[%s] REST API reports: STANDBY (art mode/quick-start)",
                            self.log_id,
                        )
                    case "off":
                        self._power_state = MediaStates.OFF
                        _LOG.debug("[%s] REST API reports: OFF", self.log_id)
                    case _:
                        # Unknown power state from REST API
                        self._power_state = MediaStates.OFF
                        _LOG.debug(
                            "[%s] REST API reports unknown state: %s (assuming OFF)",
                            self.log_id,
                            power_state,
                        )
            else:
                # REST API should report power state but didn't - TV likely completely off
                _LOG.debug(
                    "[%s] REST API failed to return power state - TV likely OFF",
                    self.log_id,
                )
                self._power_state = MediaStates.OFF
        else:
            # This TV doesn't report power state via REST API
            # Fall back to network connection state with grace period handling
            client = self._client

            if client is not None and client.is_alive():
                if self.power_off_in_progress:
                    # User just requested power off, but network connection is still alive
                    # (can take up to 65 seconds for older TVs to drop connection)
                    # This grace period prevents false "on" state during shutdown
                    self._power_state = MediaStates.OFF
                    _LOG.debug("[%s] Network alive but in power-off grace period", self.log_id)
                else:
                    self._power_state = MediaStates.ON
                    _LOG.debug(
                        "[%s] Network connection alive and no power-off pending - assuming ON",
                        self.log_id,
                    )
            else:
                _LOG.debug("[%s] Network connection not alive - TV is OFF", self.log_id)
                self._power_state = MediaStates.OFF

        if emit:
            self.push_update()

    def handle_remote_event(self, event: str, response: Any) -> None:
        """Handle remote events."""
        if event == ED_INSTALLED_APP_EVENT:
            apps = {
                app["name"]: app["appId"]
                for app in sorted(
                    parse_installed_app(response),
                    key=lambda app: cast(str, app["name"]),
                )
            }
            self._app_list = apps
            _LOG.debug("[%s] Installed apps updated via event: %d apps", self.log_id, len(apps))

            # Notify entities of updated app list
            self.push_update()

    def get_device_info(self) -> dict[str, Any]:
        """Get REST info from the TV."""
        rest = None
        try:
            rest = RestTV(self.device_config)
            info = rest.tv.rest_device_info()
            _LOG.debug("[%s] REST info: %s", self.log_id, info)
            return info
        except Exception:  # pylint: disable=broad-exception-caught
            _LOG.debug("[%s] Unable to retrieve rest info. TV may be offline", self.log_id)
            return {"device": {"PowerState": "off"}}
        finally:
            if rest:
                rest.close()

    def get_art_info(self) -> dict[str, Any]:
        """Get ART info from the TV."""
        rest = None
        try:
            rest = RestTV(self.device_config)

            supported = rest.tv.art().supported()
            _LOG.debug("[%s] Art Supported: %s", self.log_id, supported)
            if supported:
                _LOG.debug("[%s] Art Current: %s", self.log_id, rest.tv.art().get_current())
                _LOG.debug("[%s] Art Available: %s", self.log_id, rest.tv.art().available())
                _LOG.debug("[%s] Art Mode: %s", self.log_id, rest.tv.art().get_artmode())
            return {"supported": supported}
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.debug(
                "[%s] Unable to retrieve art info. TV may be offline: %s",
                self.log_id,
                ex,
            )
            return {"supported": False}
        finally:
            if rest:
                rest.close()

    async def _discover_smartthings_device(self) -> bool:
        """Find this TV by UUID, MAC address, or its configured name."""
        if not self._smartthings_api:
            return False
        if not self._device_config.mac_address:
            _LOG.warning("[%s] Cannot discover SmartThings device: MAC address not available", self.log_id)
            return False

        try:
            # The typed 4.x Device model omits deviceNetworkId. Keep the raw
            # response for the existing MAC/UUID matching behavior.
            pages = await self._smartthings_api.get_raw_devices()
            devices = [device for page in pages for device in page.get("items", [])]
            mac_normalized = self._device_config.mac_address.replace(":", "").upper()
            matched_device = None
            match_method = None
            for device in devices:
                device_id = device.get("deviceId", "")
                device_mac = (device.get("deviceNetworkId") or "").replace(":", "").upper()
                device_label = device.get("label") or ""
                if self._device_uuid:
                    uuid_lower = self._device_uuid.lower()
                    if uuid_lower in device_id.lower() or uuid_lower in device_mac.lower():
                        matched_device = device
                        match_method = "UUID"
                        break
                if device_mac and device_mac == mac_normalized:
                    matched_device = device
                    match_method = "MAC address"
                    break
                if device_label and device_label.replace("[TV] ", "").strip() == self._device_config.name:
                    matched_device = device
                    match_method = "name"
                    # Keep looking for the stronger UUID or MAC match.

            if not matched_device:
                _LOG.warning("[%s] SmartThings device not found", self.log_id)
                return False
            self._smartthings_device_id = matched_device["deviceId"]
            _LOG.info(
                "[%s] Found SmartThings device via %s (ID: %s)", self.log_id, match_method, self._smartthings_device_id
            )
            capabilities = [
                capability["id"]
                for component in matched_device.get("components", [])
                for capability in component.get("capabilities", [])
            ]
            _LOG.debug("[%s] SmartThings device capabilities: %s", self.log_id, capabilities)
            return True
        except SmartThingsAuthenticationFailedError:
            _LOG.warning("[%s] SmartThings authentication failed; refreshing token", self.log_id)
            await self._refresh_smartthings_token()
            return False
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Error discovering SmartThings device: %s", self.log_id, ex)
            return False

    async def _get_smartthings_device(self) -> Device | None:
        """
        Get the SmartThings device object.

        Returns the device object if available, None otherwise.
        Handles API availability check, device discovery, and device lookup.
        """
        if not self._smartthings_api:
            return None

        if not self._smartthings_device_id:
            _LOG.debug(
                "[%s] No SmartThings device ID cached, attempting discovery",
                self.log_id,
            )
            if not await self._discover_smartthings_device():
                return None

        try:
            devices = await self._smartthings_api.get_devices()
            _LOG.debug(
                "[%s] Looking for SmartThings device ID: %s among %d devices",
                self.log_id,
                self._smartthings_device_id,
                len(devices),
            )

            device = next((d for d in devices if d.device_id == self._smartthings_device_id), None)

            if not device:
                _LOG.warning(
                    "[%s] SmartThings device ID %s not found in device list",
                    self.log_id,
                    self._smartthings_device_id,
                )
                # Log all available devices to help diagnose
                _LOG.debug("[%s] Available SmartThings devices:", self.log_id)
                for dev in devices:
                    _LOG.debug(
                        "  - ID: %s, Label: %s, Type: %s",
                        dev.device_id,
                        getattr(dev, "label", "N/A"),
                        getattr(dev, "type", "N/A"),
                    )

                # Try re-discovering in case the device ID changed
                _LOG.info("[%s] Attempting to re-discover SmartThings device", self.log_id)
                self._smartthings_device_id = None
                if await self._discover_smartthings_device():
                    # Discovery mutates the cached ID; discard the earlier None narrowing.
                    rediscovered_id = cast(str | None, self._smartthings_device_id)
                    # Retry lookup with a fresh device list and the new ID.
                    devices = await self._smartthings_api.get_devices()
                    device = next(
                        (d for d in devices if d.device_id == rediscovered_id),
                        None,
                    )
                    if device:
                        _LOG.info(
                            "[%s] Successfully found device after re-discovery",
                            self.log_id,
                        )
                        return device

                _LOG.error(
                    "[%s] SmartThings device not found even after re-discovery",
                    self.log_id,
                )
                return None

            _LOG.debug(
                "[%s] Found SmartThings device: %s",
                self.log_id,
                getattr(device, "label", self._smartthings_device_id),
            )
            return device
        except SmartThingsAuthenticationFailedError:
            _LOG.warning("[%s] SmartThings authentication failed; refreshing token and retrying", self.log_id)
            await self._refresh_smartthings_token()
            try:
                devices = await self._smartthings_api.get_devices()
                return next((d for d in devices if d.device_id == self._smartthings_device_id), None)
            except Exception as retry_ex:  # pylint: disable=broad-exception-caught
                _LOG.error("[%s] Failed to get device after token refresh: %s", self.log_id, retry_ex)
                return None
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Error getting SmartThings device: %s", self.log_id, ex)
            return None

    async def _get_smartthings_source_list(self) -> dict[str, str] | None:
        """
        Retrieve supported input sources from SmartThings using direct REST API.

        Returns a dict of source names to IDs if available, None otherwise.
        This can be used as a fallback when local API fails to provide sources.
        Format matches _app_list: {"Source Name": "source_id"}
        """
        if not self._device_config.smartthings_access_token or not self._smartthings_device_id:
            return None

        # Use query_smartthings_status_direct with emit=False to just get data
        # This populates _app_list with sources
        await self.query_smartthings_status_direct(emit=False)

        # Return the current app_list which was updated by the query
        # Return None if no sources were found
        if self._app_list:
            _LOG.debug(
                "[%s] Retrieved %d sources from SmartThings",
                self.log_id,
                len(self._app_list),
            )
            return self._app_list.copy()

        return None

    async def debug_smartthings_all_attributes(self) -> None:
        """
        Debug method to query and print all SmartThings attributes.

        Queries the raw SmartThings API and prints every attribute available
        for debugging and discovery purposes.
        """
        if not self._device_config.smartthings_access_token or not self._smartthings_device_id:
            _LOG.warning("[%s] SmartThings not configured for debug query", self.log_id)
            return

        try:
            # SmartThings API endpoint for device states
            API_BASEURL = "https://api.smartthings.com/v1"
            API_DEVICE_STATUS = f"{API_BASEURL}/devices/{self._smartthings_device_id}/states"

            # Prepare headers
            headers = {
                "Authorization": f"Bearer {self._device_config.smartthings_access_token}",
                "Content-Type": "application/json",
            }

            # Use certifi CA bundle for SSL verification
            ssl_context = ssl.create_default_context(cafile=certifi.where())
            connector = aiohttp.TCPConnector(ssl=ssl_context)

            async with (
                aiohttp.ClientSession(connector=connector) as session,
                session.get(API_DEVICE_STATUS, headers=headers) as resp,
            ):
                if resp.status != 200:
                    _LOG.warning(
                        "[%s] SmartThings API debug query returned status %d",
                        self.log_id,
                        resp.status,
                    )
                    return

                data = await resp.json()

                _LOG.info(
                    "[%s] ========== SmartThings Debug: All Attributes ==========",
                    self.log_id,
                )

                # Iterate through all components
                for component_name, component_data in data.items():
                    _LOG.info("[%s] Component: %s", self.log_id, component_name)

                    if isinstance(component_data, dict):
                        # Iterate through all attributes in this component
                        for attr_name, attr_value in component_data.items():
                            _LOG.info("[%s]   Attribute: %s", self.log_id, attr_name)
                            _LOG.info("[%s]     Raw Value: %s", self.log_id, attr_value)

                            # If it's a dict with 'value', show the parsed value too
                            if isinstance(attr_value, dict) and "value" in attr_value:
                                _LOG.info(
                                    "[%s]     Extracted Value: %s",
                                    self.log_id,
                                    attr_value.get("value"),
                                )

                                # Try to parse JSON strings
                                value_str = attr_value.get("value")
                                if isinstance(value_str, str) and value_str.startswith(("[", "{")):
                                    try:
                                        parsed = json.loads(value_str)
                                        _LOG.info(
                                            "[%s]     Parsed JSON: %s",
                                            self.log_id,
                                            parsed,
                                        )
                                    except json.JSONDecodeError, TypeError:
                                        pass

                            _LOG.info("[%s]   ---", self.log_id)
                    else:
                        _LOG.info("[%s]   Data: %s", self.log_id, component_data)

                _LOG.info("[%s] ========== End SmartThings Debug ==========", self.log_id)

        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.error(
                "[%s] Error in SmartThings debug query: %s",
                self.log_id,
                ex,
            )

    async def query_smartthings_status_direct(self, emit: bool = True) -> dict[str, Any]:
        """
        Query SmartThings status using direct REST API.

        Uses the raw REST API instead of pysmartthings library for more reliable
        data access. Returns a dict with MediaAttr keys ready to emit.

        Args:
            emit: If True, emit updates via events. If False, only return data.

        Returns:
            Dictionary with status updates (volume, mute, source, etc.)
        """
        update: dict[str, Any] = {}

        if not self._device_config.smartthings_access_token or not self._smartthings_device_id:
            return update

        try:
            # SmartThings API endpoint for device states
            API_BASEURL = "https://api.smartthings.com/v1"
            API_DEVICE_STATUS = f"{API_BASEURL}/devices/{self._smartthings_device_id}/states"

            # Prepare headers
            headers = {
                "Authorization": f"Bearer {self._device_config.smartthings_access_token}",
                "Content-Type": "application/json",
            }

            # Use certifi CA bundle for SSL verification
            ssl_context = ssl.create_default_context(cafile=certifi.where())
            connector = aiohttp.TCPConnector(ssl=ssl_context)

            async with (
                aiohttp.ClientSession(connector=connector) as session,
                session.get(API_DEVICE_STATUS, headers=headers) as resp,
            ):
                if resp.status != 200:
                    _LOG.warning(
                        "[%s] SmartThings API returned status %d",
                        self.log_id,
                        resp.status,
                    )
                    return update

                data = await resp.json()
                main_component = data.get("main", {})

                # Volume (already in percentage 0-100)
                if "volume" in main_component:
                    volume_obj = main_component["volume"]
                    volume = int(volume_obj.get("value", 0))
                    self._volume = volume
                    update[MediaAttr.VOLUME] = volume
                    _LOG.debug("[%s] SmartThings volume: %d", self.log_id, volume)

                # Mute status
                if "mute" in main_component:
                    mute_state = main_component["mute"].get("value")
                    is_muted = mute_state == "muted"
                    self._muted = is_muted
                    update[MediaAttr.MUTED] = is_muted
                    _LOG.debug("[%s] SmartThings muted: %s", self.log_id, is_muted)

                # TV channel - build media title from channel info
                tv_channel = None
                channel_name = None

                if "tvChannel" in main_component:
                    tv_channel = main_component["tvChannel"].get("value", "").strip()

                if "tvChannelName" in main_component:
                    channel_name = main_component["tvChannelName"].get("value", "").strip()

                # Build channel string for media title if watching TV
                if tv_channel or channel_name:
                    channel_parts = []
                    if tv_channel:
                        channel_parts.append(tv_channel)
                    if channel_name:
                        channel_parts.append(channel_name)
                    if channel_parts:
                        self._media_title = " - ".join(channel_parts)
                        update[MediaAttr.MEDIA_TITLE] = self._media_title
                        _LOG.debug(
                            "[%s] SmartThings channel: %s",
                            self.log_id,
                            self._media_title,
                        )

                # Parse supported input sources / apps from SmartThings
                all_apps: dict[str, str] = {}

                if "supportedInputSources" in main_component:
                    sources_str = main_component["supportedInputSources"].get("value", "[]")
                    try:
                        sources_list = json.loads(sources_str) if isinstance(sources_str, str) else sources_str
                        if isinstance(sources_list, list):
                            for source in sources_list:
                                if not source:
                                    continue

                                source_name = str(source).strip()
                                if not source_name:
                                    continue

                                # HDMI-style sources are handled via supportedInputSourcesMap
                                if source_name.upper().startswith("HDMI") or source_name.upper() == "TV":
                                    continue

                                all_apps[source_name] = source_name
                            _LOG.debug(
                                "[%s] SmartThings found %d app sources",
                                self.log_id,
                                len(all_apps),
                            )
                    except (json.JSONDecodeError, TypeError) as ex:
                        _LOG.debug(
                            "[%s] Could not parse supportedInputSources: %s",
                            self.log_id,
                            ex,
                        )
                # Get HDMI inputs from supportedInputSourcesMap which contains
                # the friendly names configured on the TV (e.g. "HDMI2" -> "Sky Q").
                # These are used to build the SmartThings source mapping.
                if "supportedInputSourcesMap" in main_component:
                    sources_map_str = main_component["supportedInputSourcesMap"].get("value", "[]")
                    try:
                        sources_map = (
                            json.loads(sources_map_str) if isinstance(sources_map_str, str) else sources_map_str
                        )
                        if isinstance(sources_map, list):
                            self._set_smartthings_input_mappings(sources_map)
                            _LOG.debug(
                                "[%s] SmartThings found %d input sources from map",
                                self.log_id,
                                len(sources_map),
                            )
                    except (json.JSONDecodeError, TypeError) as ex:
                        _LOG.debug(
                            "[%s] Could not parse supportedInputSourcesMap: %s",
                            self.log_id,
                            ex,
                        )

                # Update app list with non-input app sources only
                if all_apps:
                    self._app_list.update(all_apps)
                    _LOG.debug(
                        "[%s] SmartThings added %d app sources to app_list (total: %d)",
                        self.log_id,
                        len(all_apps),
                        len(self._app_list),
                    )

                # Current input source
                if "inputSource" in main_component:
                    current_source = main_component["inputSource"].get("value")
                    if current_source:
                        current_source = str(current_source)
                        self._active_source = self._input_source_labels.get(current_source, current_source)
                        update[MediaAttr.SOURCE] = self._active_source
                        _LOG.debug(
                            "[%s] SmartThings source: %s",
                            self.log_id,
                            self._active_source,
                        )

                # If we updated sources, include refreshed SOURCE_LIST in update
                if self.source_list:
                    update[MediaAttr.SOURCE_LIST] = self.source_list
                    _LOG.debug(
                        "[%s] SmartThings updated source list (%d total sources)",
                        self.log_id,
                        len(self.source_list),
                    )
                    _LOG.debug(
                        "[%s] Remote should see SOURCE_LIST=%s",
                        self.log_id,
                        self.source_list,
                    )

                # Notify entities if requested
                if emit and update:
                    self.push_update()

                return update

        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.warning(
                "[%s] Error querying SmartThings status: %s",
                self.log_id,
                ex,
            )
            return update

    async def _execute_smartthings_command(
        self,
        device: Device,
        capability: Capability,
        command: Command,
        arguments: list[Any] | None = None,
    ) -> None:
        """Send an existing TV command through the pysmartthings 4.x client."""
        if self._smartthings_api is None:
            raise RuntimeError("SmartThings client is not initialized")
        await self._smartthings_api.execute_device_command(
            device.device_id, capability, command, component="main", argument=arguments
        )

    async def set_input_source_smartthings(self, source: str) -> bool:
        """
        Set input source using SmartThings Cloud API with KEY command fallback.

        Tries the standard 'mediaInputSource' capability first, then the
        Samsung-specific 'samsungvd.mediaInputSource' capability. If both
        fail (e.g. 409 Conflict), falls back to local KEY commands.

        Note: TV must be powered on and network-connected for SmartThings
        to reach it. Use WOL if needed before calling this.
        """
        # Ensure TV is awake (SmartThings needs network connection)
        if self._power_state != MediaStates.ON:
            _LOG.debug("[%s] TV is off, waking via WOL before SmartThings command", self.log_id)
            await self.toggle_power(True)
            # Wait for TV to fully wake up
            await asyncio.sleep(3)

        device = await self._get_smartthings_device()
        if not device:
            _LOG.warning(
                "[%s] SmartThings device unavailable, falling back to KEY command for '%s'",
                self.log_id,
                source,
            )
            return await self._set_input_source_key_fallback(source)

        # Try standard capability first, then Samsung-specific.
        # 'mediaInputSource' is the SmartThings standard; 'samsungvd.mediaInputSource'
        # is Samsung-specific and may return 409 on some models/firmware.
        for capability in (Capability.MEDIA_INPUT_SOURCE, Capability.SAMSUNG_VD_MEDIA_INPUT_SOURCE):
            try:
                await self._execute_smartthings_command(device, capability, Command.SET_INPUT_SOURCE, [source])
                _LOG.debug(
                    "[%s] SmartThings: Set input source to %s via %s",
                    self.log_id,
                    source,
                    capability,
                )
                self._active_source = self._input_source_labels.get(source, source)

                # Query status to confirm and get any other updates
                await asyncio.sleep(0.5)
                await self.query_smartthings_status_direct(emit=True)

                return True
            except Exception as ex:  # pylint: disable=broad-exception-caught
                _LOG.warning(
                    "[%s] SmartThings capability '%s' failed for source '%s': %s",
                    self.log_id,
                    capability,
                    source,
                    ex,
                )

        # Both SmartThings capabilities failed — fall back to KEY commands
        _LOG.warning(
            "[%s] All SmartThings attempts failed for '%s', falling back to KEY command",
            self.log_id,
            source,
        )
        return await self._set_input_source_key_fallback(source)

    async def _set_input_source_key_fallback(self, source: str) -> bool:
        """Send a local KEY command to switch input source."""
        key_map = {
            "dtv": "KEY_TV",
            "tv": "KEY_TV",
            "hdmi": "KEY_HDMI",
            "hdmi1": "KEY_HDMI1",
            "hdmi2": "KEY_HDMI2",
            "hdmi3": "KEY_HDMI3",
            "hdmi4": "KEY_HDMI4",
        }
        key = key_map.get(source.lower())
        if not key:
            _LOG.warning("[%s] No KEY fallback available for source '%s'", self.log_id, source)
            return False
        _LOG.debug("[%s] KEY fallback: sending %s for source '%s'", self.log_id, key, source)
        await self.send_key(key)
        self._active_source = self._input_source_labels.get(source, source)
        self.push_update()
        return True

    async def power_on_smartthings(self) -> bool:
        """
        Power on the TV using SmartThings Cloud API.

        Attempts to use SmartThings to power on the TV. Some Samsung TVs support
        network-based power on via SmartThings, others don't. This method tries
        regardless - if it fails, WOL will be used as fallback.

        Returns True if successful, False otherwise.
        """
        device = await self._get_smartthings_device()
        if not device:
            _LOG.debug("[%s] SmartThings device not available for power on", self.log_id)
            return False

        try:
            # Use the switch capability to turn on
            await self._execute_smartthings_command(device, Capability.SWITCH, Command.ON)
            _LOG.info("[%s] SmartThings: Power on command sent successfully", self.log_id)
            return True
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.debug(
                "[%s] SmartThings power on failed (TV may not support it): %s",
                self.log_id,
                ex,
            )
            return False

    async def power_off_smartthings(self) -> bool:
        """
        Power off the TV using SmartThings Cloud API.

        Returns True if successful, False otherwise.
        """
        device = await self._get_smartthings_device()
        if not device:
            return False

        try:
            # Use the switch capability to turn off
            await self._execute_smartthings_command(device, Capability.SWITCH, Command.OFF)
            _LOG.info("[%s] SmartThings: Powered off TV", self.log_id)
            return True
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Error powering off via SmartThings: %s", self.log_id, ex)
            return False

    async def set_volume(self, volume: int) -> bool:
        """Set absolute volume through SmartThings, which supports values from 0 to 100."""
        if type(volume) is not int or not 0 <= volume <= 100:
            return False
        device = await self._get_smartthings_device()
        if device is None:
            return False
        try:
            await self._execute_smartthings_command(device, Capability.AUDIO_VOLUME, Command.SET_VOLUME, [volume])
            await asyncio.sleep(0.3)
            await self.query_smartthings_status_direct(emit=True)
            return True
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.warning("[%s] Failed to set volume: %s", self.log_id, ex)
            return False

    async def mute_toggle(self) -> bool:
        """
        Toggle mute using local control, then query SmartThings for updated state.

        Uses KEY_MUTE for fast response, SmartThings query updates the actual state.

        Returns True if successful, False otherwise.
        """
        # Use local KEY_MUTE for instant response
        await self.send_key("KEY_MUTE")
        return True

    async def send_smartthings_command(self, command: str, query_after: bool = False, delay: float = 0.5) -> bool:
        """
        Send a media control command via SmartThings API.

        Args:
            command: The command name (e.g., 'channel_up', 'play', 'pause')
            query_after: Whether to query status after the command
            delay: Seconds to wait before querying status (if query_after is True)

        Returns:
            True if successful, False otherwise
        """
        device = await self._get_smartthings_device()
        if not device:
            return False

        try:
            match command:
                case "channel_up":
                    await self._execute_smartthings_command(device, Capability.TV_CHANNEL, Command.CHANNEL_UP)
                    _LOG.debug("[%s] SmartThings: Channel up", self.log_id)
                case "channel_down":
                    await self._execute_smartthings_command(device, Capability.TV_CHANNEL, Command.CHANNEL_DOWN)
                    _LOG.debug("[%s] SmartThings: Channel down", self.log_id)
                case "volume_up":
                    await self._execute_smartthings_command(device, Capability.AUDIO_VOLUME, Command.VOLUME_UP)
                    _LOG.debug("[%s] SmartThings: Volume up", self.log_id)
                case "volume_down":
                    await self._execute_smartthings_command(device, Capability.AUDIO_VOLUME, Command.VOLUME_DOWN)
                    _LOG.debug("[%s] SmartThings: Volume down", self.log_id)
                case "mute":
                    await self._execute_smartthings_command(device, Capability.AUDIO_MUTE, Command.MUTE)
                    _LOG.debug("[%s] SmartThings: Mute", self.log_id)
                case "unmute":
                    await self._execute_smartthings_command(device, Capability.AUDIO_MUTE, Command.UNMUTE)
                    _LOG.debug("[%s] SmartThings: Unmute", self.log_id)
                case "play":
                    await self._execute_smartthings_command(device, Capability.MEDIA_PLAYBACK, Command.PLAY)
                    _LOG.debug("[%s] SmartThings: Play", self.log_id)
                case "pause":
                    await self._execute_smartthings_command(device, Capability.MEDIA_PLAYBACK, Command.PAUSE)
                    _LOG.debug("[%s] SmartThings: Pause", self.log_id)
                case "stop":
                    await self._execute_smartthings_command(device, Capability.MEDIA_PLAYBACK, Command.STOP)
                    _LOG.debug("[%s] SmartThings: Stop", self.log_id)
                case "fast_forward":
                    await self._execute_smartthings_command(device, Capability.MEDIA_PLAYBACK, Command.FAST_FORWARD)
                    _LOG.debug("[%s] SmartThings: Fast forward", self.log_id)
                case "rewind":
                    await self._execute_smartthings_command(device, Capability.MEDIA_PLAYBACK, Command.REWIND)
                    _LOG.debug("[%s] SmartThings: Rewind", self.log_id)
                case "menu" | "tools":
                    # Try using the samsungvd.remoteControl capability with sendKey command
                    # Samsung's sendKey wire command is absent from the 4.x enum.
                    await self._execute_smartthings_command(
                        device, Capability.SAMSUNG_VD_REMOTE_CONTROL, cast(Command, "sendKey"), ["TOOLS"]
                    )
                    _LOG.debug("[%s] SmartThings: Sent TOOLS key", self.log_id)
                case _:
                    _LOG.warning("[%s] Unknown SmartThings command: %s", self.log_id, command)
                    return False

            # Query status to get updated info if requested
            if query_after:
                await asyncio.sleep(delay)
                await self.query_smartthings_status_direct(emit=True)

            return True
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Error sending %s via SmartThings: %s", self.log_id, command, ex)
            return False

    async def channel_up_smartthings(self) -> bool:
        """Send channel up command via SmartThings API."""
        return await self.send_smartthings_command("channel_up", query_after=True)

    async def channel_down_smartthings(self) -> bool:
        """Send channel down command via SmartThings API."""
        return await self.send_smartthings_command("channel_down", query_after=True)

    async def fast_forward_smartthings(self) -> bool:
        """Send fast forward command via SmartThings API."""
        return await self.send_smartthings_command("fast_forward")

    async def rewind_smartthings(self) -> bool:
        """Send rewind command via SmartThings API."""
        return await self.send_smartthings_command("rewind")

    async def send_menu_smartthings(self) -> bool:
        """Send menu/tools command via SmartThings API."""
        return await self.send_smartthings_command("menu")

    def toggle_art_mode(self, state: bool) -> None:
        """Toggle ART mode on the TV."""
        rest = None
        try:
            rest = RestTV(self.device_config)

            supported = rest.tv.art().supported()
            _LOG.debug("[%s] Art Supported: %s", self.log_id, supported)
            if state:
                rest.tv.art().set_artmode(True)
            else:
                rest.tv.art().set_artmode(False)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            _LOG.debug(
                "[%s] Unable to set art mode. TV may be offline: %s",
                self.log_id,
                ex,
            )
        finally:
            if rest:
                rest.close()


class RestTV:
    """Representing an Samsung TV Device with REST API."""

    def __init__(
        self,
        device_config: SamsungConfig,
    ) -> None:
        """Create instance."""
        self.tv = SamsungTVWS(
            device_config.address,
            port=8002,
            timeout=2,
            name="Unfolded Circle",
        )

    def close(self) -> None:
        """Close the REST API connection."""
        self.tv.close()
