# Samsung TV Integration for Unfolded Circle Remote — Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## v2.0.0

### Changed

- **SmartThings setup has changed.** Optional cloud features now use your own
  Samsung app, which the integration creates for you during setup. Samsung requires
  an API Developer Plan, approximately **$5/month paid to Samsung**. Local TV control
  remains available without SmartThings or a paid plan.
- **Existing SmartThings users must reconnect.** Select your TV and choose
  **Update OAuth authorization**. When prompted, create a fresh Personal Access
  Token with only **Applications → Manage all apps** selected, then complete
  Samsung sign-in. Your existing local TV pairing is retained.
- New TV setup asks about SmartThings before discovering your TV. Updating an
  existing TV preserves its SmartThings authorization unless you explicitly choose
  **Remove SmartThings authorization**.

### Added

- A **SmartThings Setup Status** sensor shows **Action required**, **Configured**,
  or **Not configured** to help identify TVs that need attention.

### Fixed

- If the TV is off or unreachable during setup, show a retry screen and retain
  completed SmartThings sign-in until the TV responds, without creating an incomplete device.
- TVs that stop networking when powered off stay shown as **Off** while the
  integration retries the connection, instead of repeatedly switching between
  **Off** and **Unavailable**. **Unavailable** indicates that the integration has
  disconnected or stopped monitoring.
- Both SmartThings sensors reliably show their values, including when SmartThings
  is disabled, with readable text and no extra “status” suffix.
- Stop background power checks and pending wake commands when the integration
  disconnects or the Unfolded Circle Remote enters standby.
- Improved Docker startup reliability after image upgrades. If your deployment
  overrides the image's startup command, remove that override when recreating the
  container and preserve your configuration volume.

## v1.6.3 - 2026-12-09

### Fixed

- Reworked power on and power off logic. Due to limitations in the samsung api and differences between models, it is
very difficult to provde a solution that covers all cases. Hopefully these changes improve things but can be rolled back
or adjusted if they cause more problems. 

## 1.6.2

### Fixed

- Restored local TV/HDMI source selection when SmartThings input mappings are unavailable.
- Prevented repeated or concurrent Off commands from toggling the TV back on.
- Remote power commands return their actual result instead of discarding it.
- Connected absolute-volume commands to SmartThings `audioVolume.setVolume`.
- Explicit fast-forward and rewind hold durations use local Press/Release even with SmartThings enabled.

## v1.6.0 - 2026-12-07

### Changed

- Adopted the shared build workflow, Python 3.14, uv dependencies, and development checks.
- Docker startup uses the locked environment's absolute Python path, including an import check during image builds.
- Migrated SmartThings to pysmartthings 4.1.0, preserving TV matching, OAuth token refresh, commands, and local fallbacks.
- Corrected type annotations and media-player simple-command options for framework compatibility.

## v1.5.2 - 2026-10-08

### Added

- Added 100 more authorization slots for SmartThings users.

### Changed

- Updated setup flow to remove duplicate SmartThings prompts
- Setup now explains when SmartThings authorization is unavailable or all slots are full, with options to retry or continue without SmartThings.

## v1.5.1 - 2026-09-16

### Fixed

- Corrected mislabled function key in default remote layout.

## v1.5.0 - 2026-07-24

### Added

- **SmartThings connection sensor.** A new sensor reports whether SmartThings is configured, connected, unable to find the registered TV, or disconnected. Its status is verified during connection and refreshed after a remote reconnect without polling.

## v1.4.1 - 2026-07-12

### Fixed

- Only advertise absolute volume control when SmartThings is configured.

---

## v1.4.0 - 2026-05-17

### Added

- **Source List Improvements** When smartthings is enabled, your HDMI sources will pull in labels from the connected devices to help you identify which device is connected to which input source.

---

## v1.3.0 - 2026-03-11

### Added

- **App List select entity.** A new select entity exposes the full list of installed apps on your TV. You can browse and launch any app directly from the Remote interface without navigating the TV's own menus. The current app is reflected immediately after selection and stays in sync when the TV reports a source change via SmartThings.

- **SmartThings multi-worker support.** Samsung limits each registered application to 20 authorized users. This release works around that restriction by distributing users across multiple SmartThings app registrations automatically. A coordinator assigns each new setup to the least-loaded registration, so the limit is effectively multiplied by the number of registrations configured. Existing setups continue to work without any reconfiguration.

- **Per-device SmartThings worker tracking.** Each configured TV now remembers which SmartThings app registration it was set up against. Token refreshes are directed to the correct registration, preventing failures that would otherwise occur if requests were routed to a registration that does not hold the user's tokens.

- **Discovery & oAuth Flow** You can now access the oAuth flow when your TV is discovered.


---

## v1.2.0 - 2026-03-10

---


## v0.1.0 - 2025-01-22

### Added
- First release. Control Yamaha clients on your local network from your Unfolded Circle Remote.
