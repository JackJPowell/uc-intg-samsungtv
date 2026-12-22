"""
Setup flow for Samsung TV integration.

:copyright: (c) 2023-2024 by Jack Powell
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import html
import logging
import re
import ssl
from copy import deepcopy
from dataclasses import fields
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import aiohttp
import certifi
from pysmartthings import SmartThings
from samsungtvws.async_rest import SamsungTVAsyncRest
from samsungtvws.exceptions import HttpApiError
from ucapi import (
    DriverSetupRequest,
    IntegrationSetupError,
    RequestUserInput,
    SetupAction,
    SetupComplete,
    SetupDriver,
    SetupError,
    UserDataResponse,
)
from ucapi_framework import BaseSetupFlow, OAuthCallbackError

from const import (
    SMARTTHINGS_AUTHORIZE_URL,
    SMARTTHINGS_REDIRECT_URI,
    SMARTTHINGS_SCOPES,
    SMARTTHINGS_SETUP_INFO,
    SamsungConfig,
)
from smartthings_auth import exchange_tokens

_LOG = logging.getLogger(__name__)

_OAUTH_FAILURE_HINTS = {
    "access_denied": "Samsung did not grant access. Confirm the account and device access, then restart sign-in.",
    "invalid_request": "Samsung rejected the authorization request. Check the app's registered callback and account settings.",
    "invalid_scope": "Samsung rejected the requested permissions. Check that the app allows the requested scopes.",
    "invalid_client": "Samsung did not recognize the app's client ID.",
    "unauthorized_client": "Samsung did not allow this app to authorize. Check app ownership and your API Developer Plan.",
    "server_error": "Samsung could not complete authorization. Restart sign-in and try again.",
    "temporarily_unavailable": "Samsung authorization is temporarily unavailable. Restart sign-in and try again later.",
}


class SamsungSetupFlow(BaseSetupFlow[SamsungConfig]):
    """Setup flow handler for Samsung TV integration."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the setup flow."""
        super().__init__(*args, **kwargs)
        self._device_info: dict[str, Any] | None = None
        self._app_credentials: dict[str, Any] = {}
        self._needs_app = False
        self._provisioned_for: str | None = None
        self._provisioning_pat = ""
        self._provisioning_error = ""

    def get_manual_entry_form(self) -> RequestUserInput:
        """
        Get the manual entry form for Samsung TV setup.

        :return: RequestUserInput for manual entry
        """
        return RequestUserInput(
            {"en": "Samsung TV Setup"},
            [
                {
                    "id": "info",
                    "label": {
                        "en": "Setup your Samsung TV",
                    },
                    "field": {
                        "label": {
                            "value": {
                                "en": ("Please supply the IP address or Hostname of your Samsung TV."),
                            }
                        }
                    },
                },
                {
                    "field": {"text": {"value": ""}},
                    "id": "address",
                    "label": {
                        "en": "IP Address",
                    },
                },
            ],
        )

    def _clear_app_credentials(self) -> None:
        """Discard provisioning state when an attempt starts or ends."""
        self._app_credentials = {}
        self._needs_app = False
        self._provisioned_for = None
        self._provisioning_pat = ""
        self._provisioning_error = ""

    async def handle_driver_setup(self, msg: SetupDriver) -> SetupAction:
        """Collect the provisioning PAT for legacy reauthorization only.

        The dedicated framework OAuth action has no pre-discovery forms. Pass
        its PAT to prepare_oauth() inside the framework's managed request, then
        discard it as soon as that request returns or is cancelled.
        """
        if isinstance(msg, DriverSetupRequest):
            self._clear_app_credentials()
        try:
            if isinstance(msg, UserDataResponse) and self.oauth_reauthorization and self._needs_app:
                self._provisioning_pat = str(msg.input_values.pop("password", "")).strip()
                self._provisioning_error = "" if self._provisioning_pat else "Enter a fresh Personal Access Token."
                msg.input_values["oauth_action"] = "restart"
            result = await super().handle_driver_setup(msg)
        except BaseException:
            self._clear_app_credentials()
            raise
        finally:
            self._provisioning_pat = ""
        if isinstance(result, (SetupComplete, SetupError)):
            self._clear_app_credentials()
        return result

    async def get_pre_discovery_screen(self) -> RequestUserInput:
        """Choose optional cloud access before authorizing or discovering TVs."""
        self._clear_app_credentials()
        updating = self.selected_config_entry is not None
        return RequestUserInput(
            {"en": "SmartThings"},
            [
                {
                    "id": "smartthings_info",
                    "label": {"en": "SmartThings"},
                    "field": {
                        "label": {
                            "value": {
                                "en": SMARTTHINGS_SETUP_INFO
                                + (
                                    "\n\nTV updates preserve existing SmartThings settings. Use Update OAuth "
                                    "authorization to enable, migrate, or reconnect SmartThings for the selected TV."
                                    if updating
                                    else ""
                                )
                            }
                        }
                    },
                },
                {
                    "id": "disable_smartthings" if updating else "enable_smartthings",
                    "label": {"en": "Remove SmartThings authorization" if updating else "Enable SmartThings"},
                    "field": {"checkbox": {"value": False}},
                },
            ],
        )

    async def handle_pre_discovery_response(self, msg: UserDataResponse) -> RequestUserInput | None:
        """Provision a new app before entering the framework's OAuth step."""
        if self.selected_config_entry is not None or not await self.requires_oauth():
            return None
        if "password" not in msg.input_values:
            return self._get_pat_screen()
        screen = await self._handle_app_provisioning(msg)
        if screen is not None:
            return screen
        return await self.enter_oauth()

    async def _handle_app_provisioning(self, msg: UserDataResponse) -> RequestUserInput | None:
        """Consume a provisioning token without retaining it in form data."""
        pat = str(msg.input_values.pop("password", "")).strip()
        self._pre_discovery_data.pop("password", None)
        if not pat:
            return self._get_pat_screen("Enter a fresh Personal Access Token.")
        try:
            await self._provision_app(pat)
        except Exception:
            _LOG.warning("SmartThings app provisioning failed")
            return self._get_pat_screen(
                "App creation failed. Check your Samsung API Developer Plan, fresh PAT, and SmartApp permissions."
            )
        return None

    async def requires_oauth(self) -> bool:
        """Authorize only when SmartThings was chosen in the preliminary form."""
        return str(self._pre_discovery_data.get("enable_smartthings", False)).lower() == "true"

    async def prepare_oauth(self, selected_config: SamsungConfig | None) -> None:
        """Reuse the selected TV's app or request provisioning before sign-in."""
        if self.oauth_reauthorization:
            if selected_config is None:
                raise OAuthCallbackError("Select a TV to authorize.")
            if selected_config.smartthings_client_id and selected_config.smartthings_client_secret:
                self._app_credentials = {
                    "smartthings_client_id": selected_config.smartthings_client_id,
                    "smartthings_client_secret": selected_config.smartthings_client_secret,
                    "smartthings_app_id": selected_config.smartthings_app_id,
                }
            elif self._provisioned_for != selected_config.identifier:
                self._app_credentials = {}
                self._needs_app = True
                if not self._provisioning_pat:
                    raise OAuthCallbackError("Create your SmartThings app before authorizing.")
                try:
                    await self._provision_app(self._provisioning_pat)
                except Exception:
                    _LOG.warning("SmartThings app provisioning failed")
                    self._provisioning_error = "App creation failed. Check your Samsung API Developer Plan, fresh PAT, and SmartApp permissions."
                    raise OAuthCallbackError(self._provisioning_error) from None
                self._provisioned_for = selected_config.identifier
                self._needs_app = False
        if not self._app_credentials:
            raise OAuthCallbackError("Create your SmartThings app before authorizing.")

    async def get_oauth_screen(self) -> RequestUserInput:
        """Show provisioning only when the selected TV needs its own app."""
        if self._needs_app:
            return self._get_pat_screen(self._provisioning_error)
        screen = await super().get_oauth_screen()
        result = self.get_oauth_result()
        if result is not None and result.error:
            # Provider descriptions may contain URLs or credentials. Only expose
            # recognized OAuth error names with integration-owned explanations.
            code = result.error if result.error in _OAUTH_FAILURE_HINTS else "unrecognized_error"
            hint = _OAUTH_FAILURE_HINTS.get(
                code, "Samsung returned an authorization error. Restart sign-in to try again."
            )
            _LOG.warning("Samsung sign-in failed before token exchange (%s)", code)
            screen.settings.insert(
                0,
                {
                    "id": "samsung_oauth_error",
                    "label": {"en": "Samsung authorization error"},
                    "field": {"label": {"value": {"en": f"{code}: {hint}"}}},
                },
            )
        return screen

    async def get_additional_configuration_screen(
        self, device_config: SamsungConfig, previous_input: dict[str, Any]
    ) -> RequestUserInput | None:
        """Attach credentials only after the framework finishes authorization."""
        selected = self.selected_config_entry
        device_config.clear_smartthings()
        if selected is not None:
            if str(self._pre_discovery_data.get("disable_smartthings", False)).lower() != "true":
                for field in fields(selected):
                    if field.name.startswith("smartthings_") or field.name == "supports_power_on_by_ocf":
                        setattr(device_config, field.name, getattr(selected, field.name))
        elif await self.requires_oauth():
            if not self.oauth_data:
                raise OAuthCallbackError("Complete SmartThings authorization before saving the TV.")
            for key, value in self.oauth_data.items():
                setattr(device_config, key, value)
        return None

    def _get_pat_screen(self, message: str = "") -> RequestUserInput:
        """Ask for a temporary provisioning token without persisting it."""
        return RequestUserInput(
            {"en": "Create your SmartThings app"},
            [
                {
                    "id": "pat_info",
                    "label": {"en": "SmartThings setup"},
                    "field": {
                        "label": {
                            "value": {
                                "en": message
                                or (
                                    SMARTTHINGS_SETUP_INFO + "\n\n"
                                    "Generate a fresh 24-hour [Personal Access Token](https://account.smartthings.com/tokens) "
                                    "and select only **Applications → Manage all apps**. (Not **Installed Applications**) "
                                    "Leave all other permissions unchecked. The token is used only  "
                                    "to create your own OAuth app and is not saved. Device read and control permissions "
                                    "are requested during the subsequent sign-in with the same Samsung account. "
                                )
                            }
                        }
                    },
                },
                {
                    "id": "password",
                    "label": {"en": "Personal Access Token (used once)"},
                    "field": {"password": {"value": ""}},
                },
            ],
        )

    async def _provision_app(self, pat: str) -> None:
        """Create a unique API-only app; never rotate another installation's secret."""
        connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
        async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=30)) as session:
            client = SmartThings(session=session)
            client.authenticate(pat)
            app = await client.create_app(
                app_name="uc-samsungtv-" + str(uuid4()),
                display_name="Unfolded Circle Samsung TV",
                description="Samsung TV integration for Unfolded Circle",
                redirect_uris=[SMARTTHINGS_REDIRECT_URI],
                scopes=SMARTTHINGS_SCOPES,
            )
            if not app.client_id or not app.client_secret:
                raise ValueError("App credentials missing")
            self._app_credentials = {
                "smartthings_client_id": app.client_id,
                "smartthings_client_secret": app.client_secret,
                "smartthings_app_id": app.app_id,
            }

    async def get_oauth_authorization_url(self, session: Any) -> str:
        """Use the relay state and callback unchanged."""
        return (
            SMARTTHINGS_AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": self._app_credentials["smartthings_client_id"],
                    "redirect_uri": session.redirect_uri,
                    "state": session.state,
                    "scope": " ".join(SMARTTHINGS_SCOPES),
                }
            )
        )

    async def handle_oauth_response(self, result: Any) -> dict[str, Any]:
        """Exchange once locally and validate access before saving credentials."""
        credentials = self._app_credentials
        tokens = await exchange_tokens(
            credentials["smartthings_client_id"],
            credentials["smartthings_client_secret"],
            {"grant_type": "authorization_code", "code": result.code, "redirect_uri": SMARTTHINGS_REDIRECT_URI},
        )
        connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
        async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(
                "https://api.smartthings.com/v1/devices",
                headers={"Authorization": "Bearer " + tokens["smartthings_access_token"]},
            ) as response:
                response.raise_for_status()
        return {**credentials, **tokens, "smartthings_worker_url": None}

    async def save_oauth_configuration(self, oauth_data: Any) -> None:
        """Atomically replace the selected TV's credentials and restart its client."""
        selected = deepcopy(self.selected_config_entry)
        if selected is None:
            raise ValueError("Select a TV to update")
        for key, value in oauth_data.items():
            setattr(selected, key, value)
        result = await self.apply_oauth_configuration([selected], restart=True)
        if result.failed:
            _LOG.warning("SmartThings authorization saved, but runtime update failed for TVs: %s", result.failed)

    async def prepare_input_from_discovery(self, discovered: Any, additional_input: dict[str, Any]) -> dict[str, Any]:
        """Map a discovered Samsung TV to the input_values format expected by query_device."""
        _LOG.debug(
            "Preparing input from discovered device: name=%s, address=%s, identifier=%s, additional_input=%s",
            getattr(discovered, "name", None),
            getattr(discovered, "address", None),
            getattr(discovered, "identifier", None),
            additional_input,
        )
        return {"address": discovered.address}

    async def query_device(self, input_values: dict[str, Any]) -> RequestUserInput | SamsungConfig | SetupError:
        """
        Process user data response from the first setup process screen.

        :param msg: response data from the requested user data
        :return: the setup action on how to continue
        """
        # Get IP from manual entry ("address")
        ip = input_values.get("address")

        _LOG.debug("query_device called for %s", ip)

        try:
            reports_power_state = False
            if ip is None:
                _LOG.debug("No IP address provided; returning manual entry form")
                return self.get_manual_entry_form()

            _LOG.debug("Connecting to Samsung TV at %s", ip)

            info = await self._get_setup_device_info(ip)

            device_info = info.get("device")
            if not isinstance(device_info, dict):
                _LOG.error("Samsung TV at %s returned no device metadata", ip)
                return SetupError(IntegrationSetupError.OTHER)

            if device_info.get("PowerState") is not None:
                reports_power_state = True

            _LOG.info("Samsung TV info: %s", info)

            # if we are adding a new device: make sure it's not already configured
            if self._add_mode and self.config is not None and self.config.contains(info.get("identifier", "")):
                _LOG.info(
                    "Skipping found device %s: already configured",
                    device_info.get("name"),
                )
                return SetupError(IntegrationSetupError.OTHER)
            # HTML-decode the name to convert entities like &quot; to actual quotes
            raw_name = device_info.get("name")
            if not isinstance(raw_name, str):
                _LOG.error("Samsung TV at %s returned no valid device name", ip)
                return SetupError(IntegrationSetupError.OTHER)
            decoded_name = html.unescape(raw_name)
            name = re.sub(r"^\[TV\] ", "", decoded_name)

            identifier = info.get("id")
            if not isinstance(identifier, str) or not identifier.strip():
                _LOG.error("Samsung TV at %s returned no valid device identifier", ip)
                return SetupError(IntegrationSetupError.OTHER)
            existing = self.config.get(identifier)
            token = existing.token if existing is not None else ""

            # Store device info for later use in additional configuration
            self._device_info = {
                "identifier": identifier,
                "name": name,
                "token": token,
                "address": ip,
                "mac_address": device_info.get("wifiMac"),
                "reports_power_state": reports_power_state,
            }

            _LOG.debug(
                "Stored Samsung device info for setup: %s",
                self._device_info,
            )

            # Finalization attaches any already validated OAuth credentials.
            return SamsungConfig(
                identifier=identifier,
                name=name,
                token=token,
                address=ip,
                mac_address=device_info.get("wifiMac"),  # Both wired and wireless use the same key
                reports_power_state=reports_power_state,
            )

        except aiohttp.ClientError, HttpApiError, TimeoutError:
            _LOG.warning("Samsung TV at %s is not reachable; waiting for setup retry", ip)
            screen = await self._handle_manual_entry()
            message = (
                f"Could not reach your TV at {ip}. Turn the TV on, check its IP address and network connection, "
                "then click Next to try again."
            )
            if self.oauth_data:
                message += " Your SmartThings sign-in is retained while this setup remains open."
            screen.settings[0]["field"]["label"]["value"]["en"] = message
            screen.settings[1]["field"]["text"]["value"] = ip
            return screen
        except Exception as err:  # pylint: disable=broad-except
            _LOG.error("Setup error for Samsung TV at %s: %s", ip, err, exc_info=True)
            return SetupError(IntegrationSetupError.OTHER)

    async def _get_setup_device_info(self, address: str) -> dict[str, Any]:
        """Read TV metadata without blocking the configurator's event loop."""
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            client = SamsungTVAsyncRest(host=address, port=8002, timeout=5, session=session)
            return await client.rest_device_info()
