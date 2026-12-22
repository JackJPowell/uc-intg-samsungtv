[![Discord](https://badgen.net/discord/online-members/zGVYf58)](https://discord.gg/zGVYf58)
![GitHub Release](https://img.shields.io/github/v/release/jackjpowell/uc-intg-samsungtv)
![GitHub Downloads (all assets, all releases)](https://img.shields.io/github/downloads/jackjpowell/uc-intg-samsungtv/total)
<a href="#"><img src="https://img.shields.io/maintenance/yes/2026.svg"></a>
[![Buy Me A Coffee](https://img.shields.io/badge/Buy_Me_A_Coffee&nbsp;☕-FFDD00?logo=buy-me-a-coffee&logoColor=white&labelColor=grey)](https://buymeacoffee.com/jackpowell)

# Samsung TV integration for Remote Two/3

This integration is based on the great [samsungtvws](https://github.com/xchwarze/samsung-tv-ws-api) library and uses our
[uc-integration-api](https://github.com/aitatoi/integration-python-library) to communicate with the Remote Two/3.

> [!IMPORTANT]
> **SmartThings access:** Optional SmartThings cloud features now require your own Samsung API Developer Plan (approximately $5/month paid to Samsung, not to me). Local TV control remains available without it.

A [media player entity](https://github.com/unfoldedcircle/core-api/blob/main/doc/entities/entity_media_player.md)
is exposed to the Remote Two/3. A [Remote](https://github.com/unfoldedcircle/core-api/blob/main/doc/entities/entity_remote.md) is also created.

Supported versions:
- Samsung TVs running Tizen OS. If your model is 2017 or newer, you should be good. 

Supported attributes:
- State (on, off, unknown)
- Source List

Supported commands:
- Turn on & off (device will be put into standby)
- Volume up / down
- Mute toggle
- Directional pad navigation and select
- Context menu
- Standard Key Commands
- Launch application

Remote Commands:
- `on`
- `off`
- `toggle`
- `play_pause`
- `volume`
- `volume_up`
- `volume_down`
- `mute_toggle`
- `mute`
- `unmute`
- `channel_up`
- `channel_down`
- `cursor_up`
- `cursor_down`
- `cursor_left`
- `cursor_right`
- `cursor_enter`
- `digit_0`
- `digit_1`
- `digit_2`
- `digit_3`
- `digit_4`
- `digit_5`
- `digit_6`
- `digit_7`
- `digit_8`
- `digit_9`
- `home`
- `menu`
- `context_menu`
- `guide`
- `info`
- `back`
- `select_source`
- `settings`
- `function_red`
- `function_green`
- `function_yellow`
- `function_blue`
- `Channel List`
- `Exit`
- `Sleep`
- `Standby`
- `Force Power`

### Network

- The Samsung TV device must be on the same network subnet as the Remote. 
- When using DHCP: a static IP address reservation for the Samsung TV device(s) is recommended.
- SDDP discovery is used to detect your Samsung TV on the network.
  - This functionality may need to be manually enabled on your TV.
  - Settings / General / Network / Expert Settings / IP Remote (Enabled)

### Samsung TV device

- A samsung TV that is network enabled and running a version of Tizen OS is required to use the integration. Please refer to the samsungtvws library for additional information on supported models. 

### External power changes

While the integration is active, it checks power state every 10 seconds and
automatically retries lost TV connections. Turning the TV on with its official
remote should therefore update the integration after the TV's network APIs become
available, plus the polling/reconnection delay. No power commands or Wake-on-LAN
packets are sent by passive detection.

While monitoring is active, a TV that cannot be reached is assumed **Off**.
This is an assumption because the TV may stop networking when powered off.
Socket retries do not change integration availability. **Unavailable** is used
when the integration disconnects or stops monitoring.

TVs that report power through their local API are checked even when their socket
stays connected. Older models without that information rely on socket availability;
they may continue to appear on until the TV closes its connection. Existing
startup/shutdown grace periods still apply. Monitoring stops when the integration
disconnects or the Unfolded Circle Remote enters standby and resumes on reconnect.

### Launching apps

- For some devices a full list of applications may not be available. By using the send_command option and adding APP_<app_id> you can invoke the application, i.e. to launch Youtube use APP_111299001912. A list of known app_ids to try are available [here](https://github.com/tavicu/homebridge-samsung-tizen/issues/26#issuecomment-447424879)

### Held remote commands

The Remote entity accepts a fixed hold duration in milliseconds. For example,
`remote.send_cmd` with parameters `{"command": "fast_forward", "hold": 800}`
sends a local Samsung key press, waits 800 ms, then sends its release. This also
works with `rewind`, navigation commands, and raw keys such as
`{"command": "button_KEY_ENTER", "hold": 800}`. TV and app support varies.

The [Remote entity API](https://github.com/unfoldedcircle/core-api/blob/main/doc/entities/entity_remote.md#commands)
provides a duration, but no physical button-release event. A long-press mapping
can send a command with a fixed duration; it cannot track how long your finger
remains on the button. Repeated clicks are not interpreted as a continuous hold.

### SmartThings Cloud Integration (Optional)

The integration supports **optional** SmartThings Cloud API integration for features not available via the local WebSocket API:

**Benefits:**
- **Input Source Control**: Set HDMI inputs (HDMI1, HDMI2, HDMI3, HDMI4) through
  SmartThings. Local TV/HDMI keys remain available as a fallback, but support varies by model.
- **Absolute Volume**: Set volume from 0 to 100 using the media-player slider or
  `remote.send_cmd` with `{"command": "volume", "volume": 25}`. Requires the
  selected SmartThings device to support `audioVolume.setVolume`. Reported volume
  comes from that TV's SmartThings state, which may differ from a connected soundbar.
- Automatic Wake-on-LAN when needed (TV must be network-connected for SmartThings to reach it)

**Setup:**

The integration uses a user-owned OAuth app. During setup, a temporary PAT creates
the app on your behalf; the PAT is never saved. App credentials and OAuth tokens
are stored locally in your integration configuration.

1. Optionally check **Enable SmartThings** before TV discovery. Samsung requires its API Developer
   Plan, approximately **$5/month paid to Samsung, not to this integration's developer**.
2. If enabled, generate a fresh 24-hour [PAT](https://account.smartthings.com/tokens).
   Select only **Applications → Manage all apps**. Leave all other permissions
   unchecked, including **Devices** and **Installed Applications**, and paste the
   token into setup. Device read and control permissions are requested during the
   subsequent Samsung sign-in.
3. The integration creates your app with callback
   `https://connect.unfurled.link/oauth/callback`. Open the authorization link,
   sign in with the same Samsung account, and grant device access.
4. Follow the relay page to the integration host, then return to the web
   configurator and click **Next**. Tokens refresh directly with Samsung.
5. Discover or enter your TV and complete setup. Credentials are saved with the TV
   only after this step succeeds. With SmartThings unchecked, setup skips directly
   to TV discovery without opening an authorization listener.

Keep the TV on for this step. If it cannot be reached, setup offers a retry with
the address filled in. Any completed SmartThings sign-in is retained while setup
remains open; the TV is saved only after it responds with valid device information.

Cancelling after app creation leaves the unused app in Samsung's account; its
credentials and tokens are discarded locally when setup ends.

The browser must reach the integration's temporary callback listener on TCP port
10999. For Docker bridge networking, publish `10999:10999`; host networking needs
no additional mapping. The relay receives no client secret or OAuth tokens.

Existing shared-app authorization has expired. The **SmartThings Setup Status**
sensor reports **Action required** while legacy OAuth data remains. Select the TV
and use **Update OAuth authorization** to migrate or enable SmartThings. This
action asks for a temporary PAT when the TV needs its own app; an already migrated
TV reuses its app. Local pairing is retained and no TV discovery is needed.

**Update information for selected device** preserves its existing SmartThings
credentials without signing in. To remove them, check **Remove SmartThings
authorization** during that update. The setup status sensor then reports
**Configured** or **Not configured** as appropriate. Adding another TV provisions a
separate app.

## Usage

### Docker
```
docker run -d \
  --name Samsung \
  --network host \
  -v $(pwd)/<local_directory>:/config \
  --restart unless-stopped \
  ghcr.io/jackjpowell/uc-intg-samsungtv:latest
```

### Docker Compose

```
  samsungtv:
    container_name: Samsung
    image: ghcr.io/jackjpowell/uc-intg-samsungtv:latest
    network_mode: host
    volumes:
      - ./<local_directory>:/config
    environment:
      - UC_INTEGRATION_HTTP_PORT=9090
    restart: unless-stopped
```

### Docker upgrades

The image installs runtime dependencies in `/opt/venv` and starts the driver with
`/opt/venv/bin/python`, independently of a persisted `PATH`. Existing deployments
with a custom command should remove it or use
`/opt/venv/bin/python -u intg-samsungtv/driver.py`. Preserve the `/config` volume
when recreating the container. Update `.python-version` and the Docker base image
together for future Python upgrades.

### Install on Remote

- Download tar.gz file from Releases section of this repository
- Upload the file to the remove via the integrations tab (Requires Remote Beta)

### Setup (For Development)

Requires Python 3.14 or newer. Use Python 3.14 and [uv](https://docs.astral.sh/uv/). Install the runtime and development tools:

```shell
uv sync
```

Dependencies are declared in `pyproject.toml`; commit it and `uv.lock` together.
Use `uv add LIBRARY` or `uv add --group typing TOOL` (or `test`, `lint`,
`build`) to change dependencies. The `dev` group includes all four tool groups. Commands
refresh a stale lockfile automatically while retaining compatible locked versions.
Use `uv lock --upgrade-package PACKAGE` for an intentional upgrade.

Run `./setup.sh` once per clone to enable the version-checking pre-push hook.
Run `uv run ty check`, `uv run pytest`, `uv run ruff check .`, and
`uv run ruff format --check .` before pushing.

For running a separate integration driver on your network for Remote Two/3, the configuration in file
[driver.json](driver.json) needs to be changed:

- Change `name` to easily identify the driver for discovery & setup  with Remote Two/3 or the web-configurator.
- Optionally add a `"port": 8090` field for the WebSocket server listening port.
    - Default port: `9090`
    - This is also overrideable with environment variable `UC_INTEGRATION_HTTP_PORT`

### Run

```shell
UC_CONFIG_HOME=./ uv run python intg-samsungtv/driver.py
```

See available [environment variables](https://github.com/unfoldedcircle/integration-python-library#environment-variables)
in the Python integration library to control certain runtime features like listening interface and configuration directory.

The configuration file is loaded & saved from the path specified in the environment variable `UC_CONFIG_HOME`.
Otherwise, the `HOME` path is used or the working directory as fallback.

The client name prefix used for pairing can be set in ENV variable `UC_CLIENT_NAME`. The hostname is used by default.

## Versioning

We use [SemVer](http://semver.org/) for versioning. For the versions available, see the
[tags and releases in this repository](https://github.com/jackjpowell/uc-intg-samsung-tv/releases).

## Changelog

The major changes found in each new release are listed in the [changelog](CHANGELOG.md)
and under the GitHub [releases](https://github.com/jackjpowell/uc-intg-samsung-tv/releases).

## Contributions

Please read the [contribution guidelines](CONTRIBUTING.md) before opening a pull request.

## License

This project is licensed under the [**Mozilla Public License 2.0**](https://choosealicense.com/licenses/mpl-2.0/).
See the [LICENSE](LICENSE) file for details.
