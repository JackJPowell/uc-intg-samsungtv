# Code Style

Use double quotes and a line length of 120. Ruff, ty, and pytest defaults live
in `pyproject.toml`, following the demo integration. Target Python 3.14 for runtime, local development, and release builds.

Install the development tools with `uv sync --group dev`. The `dev` group includes
`test`, `lint`, `typing` (ty), and `build`. All tool settings live in
`pyproject.toml`. Validate changes with:

```shell
uv run --group lint ruff check .
uv run --group lint ruff format --check .
uv run --group typing ty check
uv run --group test pytest
```

Format code and sort imports with:

```shell
uv run --group lint ruff format .
uv run --group lint ruff check --select I --fix .
```

## Framework driver lifecycle

Configure logging with `BaseIntegrationDriver.configure_logging()` before creating
the driver. Register saved devices with `register_all_device_instances()`, initialize
the API, and await `driver.run()`. Keep registration and startup inside a
`try/finally` that always awaits `driver.shutdown()`, including startup failures
and cancellation. OAuth callback options remain enabled for optional SmartThings
authorization.

Samsung uses `PollingDevice` to represent active integration monitoring, with
local API readings and socket recovery every 10 seconds. A failed TV socket
attempt assumes Off without emitting an integration-disconnected event. The
framework owns starting and stopping polling; `cleanup_resources()` closes the
Samsung client, cloud session, and pending wake work. This keeps retries separate
from an explicit integration disconnect, which marks entities unavailable.
Passive HTTP reads use the asynchronous Samsung REST client with a two-second timeout.

SmartThings opt-in and new-app provisioning use pre-discovery setup hooks. The
framework owns OAuth callback processing, exchange retries, and continuation to
discovery. The dedicated OAuth update action reuses the selected TV's app or
collects a provisioning PAT for a legacy/local-only TV before restarting the
framework authorization step. Ordinary TV updates preserve cloud credentials
unless the user explicitly removes them.

Use beta 11's public `enter_oauth()` after new-app provisioning. Apply validated
reauthorization credentials with `apply_oauth_configuration(..., restart=True)`.
Save failures preserve the previous credentials; runtime application failures
after a successful save are logged without restarting authorization. Setup tests
also exercise `enter_oauth(on_complete=...)` and `pending_device_config` through
exchange failure, restart, and a final confirmation screen.

## Type checking and CI

ty checks every module in `intg-samsungtv` using the pinned dependencies' source
annotations. Fix type errors instead of disabling checks or adding broad import
overrides. The Python target, source scope, and import paths are configured in
`pyproject.toml`; mypy and separate type-checker configuration files are not used.

The build workflow uses `uc-intg-build/.github/workflows/build.yml@v1.0.1`,
which detects ty from the typing dependency group. No custom CI type-check
command is needed.
