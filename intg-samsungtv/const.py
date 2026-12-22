"""Samsung TV integration constants."""

from dataclasses import dataclass
from enum import Enum, IntEnum

from ucapi.media_player import States as MediaStates


@dataclass
class SamsungConfig:
    """Samsung device configuration."""

    identifier: str
    """Unique identifier of the device. (MAC Address)"""
    name: str
    """Friendly name of the device."""
    token: str
    """Token for connection to device."""
    address: str
    """IP Address of device"""
    mac_address: str | None = None
    """MAC Address of device"""

    smartthings_access_token: str | None = None
    """OAuth Access Token for SmartThings Cloud API (optional - enables input source control)."""
    smartthings_refresh_token: str | None = None
    """OAuth Refresh Token for SmartThings Cloud API (optional - used to renew access token)."""
    smartthings_token_expires: int | None = None
    """Unix timestamp when the OAuth access token expires (optional)."""
    supports_power_on_by_ocf: bool = False
    """True if the TV supports network-based wake via SmartThings (no WOL needed)."""
    reports_power_state: bool = False
    """True if the device reports power state via REST API (Frame TVs and some newer models)."""
    supports_art_mode: bool = False
    """True if the device supports art mode (Frame TVs only)."""
    smartthings_worker_url: str | None = None
    """Base URL of the assigned SmartThings OAuth worker (e.g. 'https://smartthings1.jackattack51.workers.dev')."""

    smartthings_client_id: str | None = None
    """Client ID of the user's own SmartThings app."""
    smartthings_client_secret: str | None = None
    """Client secret stored locally; never sent to the callback relay."""
    smartthings_app_id: str | None = None
    """User-owned SmartThings app ID."""

    @property
    def smartthings_legacy_credentials(self) -> bool:
        """Whether expired shared-app credentials still need user action."""
        return bool(
            self.smartthings_worker_url
            or (
                (self.smartthings_access_token or self.smartthings_refresh_token or self.smartthings_token_expires)
                and not (self.smartthings_client_id and self.smartthings_client_secret)
            )
        )

    def clear_smartthings(self) -> None:
        """Remove cloud authorization when the user opts out."""
        self.smartthings_access_token = None
        self.smartthings_refresh_token = None
        self.smartthings_token_expires = None
        self.smartthings_worker_url = None
        self.smartthings_client_id = None
        self.smartthings_client_secret = None
        self.smartthings_app_id = None
        self.supports_power_on_by_ocf = False


class SimpleCommands(str, Enum):
    """Additional simple commands of the Samsung TV not covered by media-player features."""

    CH_LIST = "Channel List"
    EXIT = "Exit"
    SLEEP = "Sleep"
    DEVICE_INFO = "Device Info"
    ART_INFO = "Art Info"
    ART_MODE_ON = "Art Mode On"
    ART_MODE_OFF = "Art Mode Off"
    STANDBY = "Standby"
    FORCE_POWER = "Force Power"


class States(IntEnum):
    """State of a connected Samsung TV."""

    UNKNOWN = 0
    UNAVAILABLE = 1
    OFF = 2
    ON = 3


SAMSUNG_STATE_MAPPING = {
    States.OFF: MediaStates.OFF,
    States.ON: MediaStates.ON,
    States.UNAVAILABLE: MediaStates.UNAVAILABLE,
    States.UNKNOWN: MediaStates.UNKNOWN,
}

SMARTTHINGS_REDIRECT_URI = "https://connect.unfurled.link/oauth/callback"
SMARTTHINGS_AUTHORIZE_URL = "https://api.smartthings.com/oauth/authorize"
SMARTTHINGS_TOKEN_URL = "https://api.smartthings.com/oauth/token"
SMARTTHINGS_SCOPES = ["r:devices:*", "x:devices:*"]
SMARTTHINGS_SETUP_INFO = (
    "SmartThings is optional and enables input source control and cloud power management. "
    "It now requires a Samsung SmartThings API Developer Plan, approximately $5/month paid to Samsung, "
    "not to this integration's developer. Local TV control is available without SmartThings."
)
