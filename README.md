# Nuve Local

**Local Home Assistant support for the Nuve Samo thermostat.**

Nuve Local replaces the thermostat's vendor API endpoint with a listener on your
LAN. It adds climate controls, sensor data, display settings, diagnostics, and
Home Assistant Repairs without a Nuve account or cloud service.

![Version 0.0.10](https://img.shields.io/badge/release-v0.0.10-2e7d32)
![Home Assistant 2026.11.0 or newer](https://img.shields.io/badge/Home%20Assistant-2026.11.0%2B-41bdf5)
![Local push](https://img.shields.io/badge/IoT%20class-local%20push-00a878)
![License](https://img.shields.io/badge/license-MIT-7b68ee)

## What you get

<p>
  <img src="docs/assets/nuve-local-controls.png" width="49%" alt="Nuve Local climate and display-backlight controls">
  <img src="docs/assets/nuve-local-diagnostics.png" width="49%" alt="Nuve Local HVAC diagnostics">
</p>
<p>
  <img src="docs/assets/nuve-local-sensors.png" width="49%" alt="Nuve Local thermostat sensors">
  <img src="docs/assets/nuve-local-configuration.png" width="49%" alt="Nuve Local configuration controls">
</p>

| Area | Home Assistant entities |
| --- | --- |
| Climate | Current and target temperature, Auto range, Cool/Heat/Auto/Off, and live heating/cooling action |
| Fan | Auto/On/Off, live fan activity, and circulation minutes per hour |
| Air | Humidity, target humidity, firmware IAQ level, and atmospheric pressure |
| HVAC | Equipment type, active stages, schedule/hold state, status LED, and last contact |
| Display | Backlight color and brightness, brightness mode, night mode, time format, and proximity wake |
| Health | Repairs for unsupported firmware, stale data, storage faults, post-recovery resynchronization, uncertain commands, and schedule conflicts |
| Alerts | Last device alert and last thermostat startup, with `nuve_local_device_alert` and `nuve_local_thermostat_startup` events for automations |
| Diagnostics | Firmware, controller temperature, Wi-Fi strength, and read-only installer settings; disabled by default |

Commands are not optimistic: Home Assistant waits for newer thermostat data before
reporting success. The climate entity's `temperature` attribute shows a requested
setpoint while a Settings command is queued or awaiting confirmation, then returns
to the confirmed monitor value. Auto-range high/low attributes stay on confirmed
bounds until the Auto command completes. Extra state attributes
`requested_target_temperature` and `confirmed_target_temperature` make that split
explicit. Writes stop when state is stale, incomplete, uncertain, or owned by an
active schedule.

The IAQ sensor reports only the firmware's `No reading` and levels 0–2. The protocol
does not provide a proven numerical gas reading, so Nuve Local does not create CO,
CO₂, eCO₂, or TVOC entities.

## Before you install

This is not a plug-and-play cloud login. Initial setup requires:

- a supported thermostat firmware version;
- root SSH access to back up and, when needed, redirect the thermostat;
- local DNS and firewall control;
- an operator-controlled hostname with a public TLS certificate; and
- Home Assistant 2026.11.0 or newer with access to `/config`.

Setup persistently changes the thermostat's API endpoint to that hostname. Local DNS
then resolves it to the proxy or listener on your LAN.

Start with [Deployment and rollback](docs/deployment.md). It places backup and
network preparation before Home Assistant's five-minute pairing window. Control is
off by default and remains unavailable until the integration has a complete, current
starting state.

### Supported firmware

Nuve Local supports firmware `1.5.7.4`, `1.5.8`, and `1.6.1.1`. Version `1.5.8`
has also been tested on a thermostat. Other builds must be reviewed before use. See
[Version differences](docs/version-differences.md) for details.

## Install

### Install with HACS

Nuve Local is not yet included in the default HACS catalog. Add it as a custom
repository:

1. Complete the prerequisites above.
2. Open HACS in Home Assistant.
3. Select the three-dot menu, then **Custom repositories**.
4. Enter `https://github.com/deftmartian/nuve-local` and select **Integration**.
5. Select **Add**, find **Nuve Local** in HACS, and install it.
6. Restart Home Assistant if requested.
7. Follow the [deployment guide](docs/deployment.md), then go to
   **Settings → Devices & services → Add integration → Nuve Local**.

HACS installs and updates the Home Assistant integration only. It does not
configure thermostat DNS, firewall rules, TLS termination, proxying, or the
thermostat API endpoint.

### Install manually

Download the ZIP asset from the
[latest release](https://github.com/deftmartian/nuve-local/releases/latest)
and extract the complete component to:

```text
/config/custom_components/nuve_local/
```

Restart Home Assistant, then follow the [deployment guide](docs/deployment.md) before
adding the integration. Adding it starts the listener and opens the pairing window.

Always install every component file from one release. Do not combine versions.

## Not supported

Nuve Local does not expose:

- schedules, Vacation, or Emergency Heat controls;
- installer changes, locks/PINs, remote-sensor management, resets, or equipment
  tests;
- firmware update, recovery, hardware probes, or log transfer; or
- speaker volume, Celsius/Fahrenheit display, sleep logo, automatic clock, timezone,
  or DST controls.

These features either change too much state, lack safe confirmation, or have not
passed a reversible device test. The [field matrix](docs/field-matrix.md) records the
status of each recovered field.

## How it works

```mermaid
flowchart LR
    T[Nuve Samo thermostat] -->|trusted TLS on LAN| E[direct listener or trusted proxy]
    E --> N[Nuve Local]
    N -->|local push| H[Home Assistant]
    H -->|requested state| N
    N -->|delivered and confirmed| T
    W[Home Assistant weather] --> N
```

The listener checks source address, Host, serial, route, method, and device token.
In the recommended proxy setup, the proxy handles thermostat TLS and forwards to a
firewall-restricted HTTP listener. Direct TLS requires Home Assistant to serve a
trusted certificate and key.

Nuve Local makes no outbound requests and has no cloud fallback. The stock firmware
still contains its own update and manually triggered log-transfer code; the
integration does not call either path. See [Security and privacy](docs/security-privacy.md).

## Hardware and firmware research

[Thermostat platform](docs/thermostat-platform.md) and
[Firmware architecture](docs/firmware-architecture.md) summarize the hardware and
software the integration depends on, and the [API catalog](docs/api-contract-catalog.md)
lists every thermostat route and whether Nuve Local supports it. The detailed
reverse-engineering research, tooling, and artifact inventories are kept in a private
repository; raw firmware, captures, password verifiers, device identifiers, and
household configuration are not stored in Git. See the
[documentation index](docs/README.md) for the public pages.

## Development

The project targets Python 3.14 and the pinned Home Assistant development
environment. Run the complete check with:

```bash
./scripts/check
```

CI also runs `scripts/check_ha_compat.sh` (the test suite on the minimum supported
Home Assistant), `scripts/hassfest`, and a Gitleaks secret scan.

Build the release archive with:

```bash
uv run python scripts/build_release.py
```

See [Maintenance](docs/maintenance.md) for release checks and packaging rules.

## License

Nuve Local is released under the [MIT License](LICENSE). Nuve and Nuve Samo are names
of their respective owner. This project is independent of and not endorsed by the
thermostat vendor.
