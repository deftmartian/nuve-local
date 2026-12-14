# Changelog

## 0.0.11 - 2026-12-13

### Fixed

- Keep forecast days whose night low is above the day high (a warm front), and
  days with only one forecast bound, instead of dropping them. Dropped days
  shifted the remaining cards and left stale days from an earlier forecast in the
  unused slots. Each card shows the date's warmest value first and its coldest
  second.
- Pad the forecast to every thermostat slot with rows that show the firmware's
  own empty card (no weekday, 0 / 0), so unused slots no longer repeat stale
  days. A brief provider outage keeps showing the last good forecast for up to
  six hours; once no forecast is usable every slot is reset instead of left
  unchanged. Until the first refresh after startup the slots are left untouched.
- Bound each forecast refresh, including the twice-daily fallback, by one
  10-second budget so a stalled provider cannot delay setup longer than before.
- Widen today's low/high on the current-weather screen to include the live
  outdoor temperature between forecast refreshes.

### Added

- Use any Home Assistant weather entity that offers daily or twice-daily
  forecasts. Daily is preferred; twice-daily is used when the entity offers
  only that (for example NWS) or when it covers more dates. Twice-daily dates
  are built from their own day and night periods. Hourly-only entities report
  `unsupported_forecast_type`.
- Report the forecast source type, row count, and which forecast period (or the
  live observation) supplied each date's low and high in diagnostics.

## 0.0.10 - 2026-12-10

### Changed

- Persist the **Last alert** and **Last startup report** diagnostic sensors
  across Home Assistant restarts and config-entry reloads via Home Assistant's
  `RestoreEntity` storage, keeping generated alert IDs strictly monotonic across
  restarts without altering canonical baseline storage.

## 0.0.9 - 2026-12-10

### Added

- Acknowledge the thermostat's device alert pushes (`POST /api/sync/alerts`) with
  the exact reply firmware 1.5.8 requires, so alerts are no longer retried every
  6 seconds without limit. Any well-formed alert type is accepted, including ones
  this release does not know. The latest alert appears in a new **Last alert**
  diagnostic sensor (with alert ID, all types, time and count attributes), and
  each alert fires a `nuve_local_device_alert` event for automations. Malformed
  pushes, or pushes for another serial, are rejected and cannot pair the
  integration.
- Show when the thermostat last sent its recovery-image report (at application
  startup or after a recovery-image download) in a new **Last startup report**
  diagnostic sensor, and fire a `nuve_local_thermostat_startup` event for each one.
- Raise a Repairs warning when local control stays blocked by a post-recovery
  resynchronization, instead of only reporting it in entity attributes.
- Report the latest alert, startup report and recovery-resync state in
  diagnostics.

### Changed

- Acknowledge every authenticated startup recovery-image report, even when the
  thermostat's copy of the file is corrupt and not JSON. Previously such a report
  was rejected and retried every 10 seconds indefinitely.
- Update entities at most once a minute when a healthy thermostat poll changes
  nothing but the last-seen time. Reconnects and real state changes still update
  immediately, and freshness checks still use the exact contact time.
- The release build refuses to package uncommitted component changes unless
  `--allow-dirty` is passed.

## 0.0.8 - 2026-12-10

### Fixed

- Acknowledge the thermostat's startup recovery-image report. Any JSON object is
  now accepted and discarded, so the firmware no longer retries it every 10 seconds
  without limit.
- Log routine thermostat requests (recovery-image reports, the performance-test
  schedule probe, the first full Settings upload) at debug or info level instead of
  as warnings.
- Confirm temperature, mode and Auto changes regardless of whether the thermostat's
  monitor update or its Settings echo arrives first. Previously a monitor update
  that arrived before the echo, within the 30-second clock-skew margin, left the
  command "outcome uncertain".
- Recover from an uncertain temperature, mode or Auto command by requesting a fresh
  full monitor snapshot, instead of waiting up to an hour for the thermostat's next
  scheduled one.
- Send one-step backlight brightness and small hue changes. A tolerance meant for
  monitor temperatures treated them as already applied and dropped them.
- Use the thermostat's own display unit for setpoints: whole Fahrenheit only when
  the thermostat shows Fahrenheit, whole Celsius otherwise. Home Assistant's unit
  system now only changes how values are shown; a value entered in the other unit
  snaps to the thermostat's nearest step.
- Report an error, rather than silent success, when re-submitting the displayed
  setpoint while a command is in flight, an outcome is uncertain, control is
  disabled or a schedule is active.
- Report Fahrenheit differentials (deadbands, thresholds) as temperature deltas so
  they convert correctly.
- Keep monitor authority when the thermostat's partial preferences push exactly
  echoes a delivered display command.
- Reverse-proxy mode is now strict: with a trusted proxy configured, the thermostat
  must connect through it. IPv4-mapped IPv6 peers and a trailing dot in the API
  hostname are handled.
- Options flows can clear optional fields (contractor details, technician URL,
  trusted proxy address) instead of silently keeping the previous value.
- More Home Assistant weather conditions map to thermostat icons.

### Storage and safety

- Baselines recovered from the previous-good copy are resealed with a marker that
  keeps control closed until the thermostat has sent both a complete Settings
  upload and a full monitor snapshot. A failure while resealing no longer stops
  setup; the session continues read-only.
- Re-journal a command before re-sending it if an earlier request was cancelled
  between journaling and sending, and always release the single command slot when
  a timed-out request is cancelled.

## 0.0.7 - 2026-11-19

### Fixed

- Fall back to the weather entity when the outdoor temperature sensor stops
  reporting. The first usable source always won, and sources were re-checked only
  when one changed, so a sensor that went quiet stayed selected after its data was
  more than 15 minutes old. The thermostat then received no outdoor conditions even
  with a fresh weather entity configured. A sensor that writes only when its value
  changes, such as some template or averaging sensors, could trigger this on a
  steady day. Sources are now chosen by freshness and re-checked every minute.
- Keep the "Outdoor temperature fresh" diagnostic accurate as outdoor data ages; it
  previously updated only when a source changed.

### Added

- A "Nuve outdoor data is stale" Repairs warning when outdoor sources are configured
  but none has reported within 15 minutes for five minutes.

### Documentation

- Document the weather sources, the 15-minute reporting requirement, and the
  fallback in the deployment guide and field matrix.
- Correct the stock recovery password in the deployment guide.

## 0.0.6 - 2026-11-18

### Fixed

- Serve a renewed direct-TLS certificate without restarting. The listener loaded
  its certificate once at start, so a renewal (for example a 90-day ACME
  certificate) was not served until Home Assistant or the entry restarted, and the
  thermostat's TLS failed once the old certificate expired. The listener now checks
  the certificate and key files hourly and serves a renewed pair to new
  connections. A pair that cannot be loaded, such as a certificate written before
  its key, is not served: the current pair stays in use, a warning is logged, and
  the check is retried after a minute. Reverse-proxy deployments are unaffected.
- Bound the diagnostics counter for unsupported endpoints. The first 32 distinct
  unsupported paths keep their own count; later ones share one bucket.

### Compatibility

- Require Home Assistant 2026.11.0 or newer. The climate entity now uses the
  `native_` temperature properties introduced in 2026.11; earlier releases are no
  longer supported.
- Development requires Python 3.14; Home Assistant's dependencies have no 3.15
  wheels yet.

### Maintenance

- CI now runs four gates on every pull request: the lint, type and test check with
  an 85% branch-coverage floor; the test suite on the advertised Home Assistant
  minimum; hassfest; and a Gitleaks scan of the full history. HACS validation runs
  on the GitHub mirror.
- Split the runtime module into a `runtime` package of focused modules, with no
  behaviour change. Internal invariant checks no longer disappear under
  `python -O`.
- Test every options-flow step and every stored-baseline rejection rule, the direct
  TLS listener through real handshakes, and certificate renewal. Weather tests no
  longer depend on the date they run.

### Documentation

- Document CI, Renovate, the Pyright suppressions, and the Home Assistant version
  policy in the maintenance guide. Tests now keep the advertised minimum consistent
  across `hacs.json`, the README, and the deployment guide.
- Document in-place certificate renewal for direct TLS.

## 0.0.5 - 2026-10-28

### Fixed

- Render the thermostat-facing HTTPS port in Network options. In 0.0.4 Home
  Assistant serialized the field as a constant, so the form showed its label with
  no input and an existing reverse-proxy entry could not set the port. The field is
  now an optional integer that suggests the saved value.
- Accept only ASCII digits in night-mode start and end times. Non-ASCII Unicode
  digits previously passed the parser and could break that entity's state updates.

### Compatibility

- Development is pinned to Home Assistant 2026.10.4. The compatibility gate covers
  2026.7.4, 2026.8.1, 2026.9.2, and 2026.10.4; the advertised minimum remains
  2026.7.4.
- The development environment now resolves `cryptography` 50.0.1, which clears the
  advisories noted for 0.0.4.

### Maintenance

- Drive sensors, binary sensors, switches, selects, numbers, and times from entity
  descriptions. A registry snapshot test proves every entity keeps its unique ID.
- Type the config entry's runtime data, extract weather sources, trace helpers, and
  command validators from the runtime, share protocol envelopes and range checks,
  and remove dead code and unreachable branches.
- Remove test-only fallback paths from production code; tests now run through the
  prepared runtime path.

### Documentation

- Move firmware research tools, emulators, and their tests to a separate private
  repository. Integration, deployment, protocol, field-matrix, and security pages
  remain here.
- Consolidate overlapping firmware and API pages and remove stale version labels,
  test counts, and coverage figures.

### Upgrade, verification, and rollback

- Config-entry and storage versions are unchanged from 0.0.4, so reinstalling the
  complete 0.0.4 component is a valid rollback.
- After upgrading a reverse-proxy entry, set the thermostat-facing HTTPS port in
  Network options to restore optional contractor-logo downloads.
- After install, verify load, telemetry, control-ready, and the unchanged entity
  list before issuing commands.

### Remaining limitations

- Schedules, Vacation, and Emergency Heat remain unexposed.
- Live activation and reversible thermostat command testing remain separate from
  repository and release validation.

### Validation

- Pass the complete locked repository gate: Ruff, formatting, Pyright, and the test suite.
- Pass the Home Assistant compatibility gate for 2026.7.4, 2026.8.1, 2026.9.2, and
  2026.10.4.

## 0.0.4 - 2026-09-15

### Fixed

- Require confirmed `NoSchedule` telemetry for Auto-range writes, matching
  Settings-family commands. Readiness indicators and block reasons now report
  active or unknown schedule authority. Commands are rechecked immediately
  before the response body is sent, including when a schedule activates after
  queuing or during persistence.
- Start the thermostat listener before optional forecast retrieval, bound
  forecast requests, coalesce refresh tasks, and cancel owned tasks on unload.
  Recoverable listener bind failures now raise `ConfigEntryNotReady`, and
  deployment status/diagnostics work when runtime data is missing. Failed-setup
  cleanup is idempotent when Home Assistant subsequently runs unload callbacks.
- Separate the thermostat-facing HTTPS port from the Home Assistant listener
  port. Contractor-logo URLs use the external address. Existing reverse-proxy
  entries leave an unknown external port unset until configured; direct TLS
  always derives its port from the listener. Missing optional logo configuration still
  does not block setup.

### Compatibility

- Add real Home Assistant ConfigEntry lifecycle tests and a disposable
  compatibility gate covering 2026.7.4 and current stable 2026.9.2.
  Config-flow HTTP schema checks use Home Assistant 2026.9's `probatio`
  serializer with a fallback for 2026.7.4. The advertised minimum remains
  2026.7.4. The development pin is 2026.9.2.

### Maintenance

- Share one Celsius command validator between the climate entity and runtime.
- Give the HTTP listener a public persistence/transaction interface instead of
  private runtime internals.
- Distinguish requested versus confirmed setpoints.

### Upgrade, verification, and rollback

- Home Assistant 2026.7.4 or newer remains the advertised minimum. Development is
  pinned to 2026.9.2. Repeat `scripts/check_ha_compat.sh` after future pins.
- After upgrading a reverse-proxy entry, set the thermostat-facing HTTPS port
  in Network options to restore optional contractor-logo downloads. Migration
  preserves existing settings without guessing that port; telemetry and control
  do not depend on it. Direct TLS derives the port from the listener.
- After install, verify load, telemetry, control-ready, and recovery first. Do
  not treat this release as live-proven for the changed Auto-range schedule gate
  until a separately defined reversible thermostat test is run.
- Rollback requires a Home Assistant backup taken before 0.0.4. Config entries
  migrate to version 3; replacing only the Python files with 0.0.3 is not enough.

### Remaining limitations

- Schedules, Vacation, and Emergency Heat remain unexposed.
- Live activation and reversible thermostat command testing remain separate
  from repository and release validation.
- A stalled weather provider no longer blocks the listener, but forecast cards
  stay empty until a bounded refresh succeeds.
- The HA development dependency pins `cryptography==48.0.1`, which has three
  known advisories. Nuve runtime code does not import it; tests use it only to
  generate local certificates. See [Maintenance](docs/maintenance.md) for the
  audit scope and upstream constraint.

## 0.0.3 - 2026-08-14

### Documentation

- Make an operator-controlled hostname and persistent API endpoint change the only
  supported deployment path.
- Align installation, network preparation, rollback, platform, and firmware evidence
  around repeatable trusted TLS behavior.

## 0.0.2 - 2026-08-14

### Documentation

- Add HACS custom-repository installation instructions and clarify that HACS does
  not configure the thermostat network path.

## 0.0.1 - 2026-08-12

Initial public release of Nuve Local.

### Included

- Local Home Assistant climate control, sensor data, display settings, diagnostics,
  and Repairs for supported Nuve Samo thermostats.
- Fail-closed command handling that waits for current thermostat data and confirmed
  state changes.
- Deployment, rollback, hardware, firmware, protocol, and safety documentation.

### Validation

- Pass the complete locked repository gate: Ruff, formatting, Pyright, and the test suite.
