# Loops

A Home Assistant add-on that checks your installation every night and reports what it finds on a sidebar page and, if you choose, your phone.

## Screenshots

![The Loops overview with severity counts and nightly findings](docs/images/dashboard-overview-preview.png)

The overview in the shared airgap theme, with invented findings. The panel offers dark mode, light mode and Home Assistant's default theme.

![The Loops override ranking and energy charts](docs/images/dashboard-overrides-preview.png)

The override ranking and energy charts, with invented names and measurements. `python tools/preview_server.py` serves the page with this data.

## Install

[![Add the repository to your Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fheidrickla%2Fha-loops)
[![Open the Loops add-on in your Home Assistant](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=5add8652_loops&repository_url=https%3A%2F%2Fgithub.com%2Fheidrickla%2Fha-loops)

1. Select the first button and add the repository.
2. Select the second button, then Install, then Start. Nothing has to be typed: the checks read the Supervisor and Home Assistant APIs with the add-on's own access.

## Requirements

Home Assistant must have the Supervisor and its app store. Loops supports amd64 and aarch64. It uses Home Assistant's app permissions and connects to the Supervisor through its Unix socket. Optional checks need access to the service or sensors they monitor.

## First run

Start Loops, enable Show in sidebar and open the dashboard. On a fresh install, the first run starts automatically. For example, open Findings after it finishes to see whether one of your smoke detectors is unavailable or whether a backup is overdue. The overview also shows the counts by severity. Set `notify_target` to a notify service such as `mobile_app_<device>` to receive a nightly summary on your phone after a run completes.

The next scheduled run is at `run_at`, 03:30 by default, in Home Assistant's time zone. The dashboard records skipped or unfinished runs. To inspect the dashboard before installing, run `python tools/preview_server.py` from the repository root and open `http://127.0.0.1:8099/` for a local preview with sample findings.

## What Loops checks

- Home Assistant and the Supervisor for updates, reported issues, available disk space, Core log errors, unavailable entities, inaccessible safety devices and locks, low batteries and outdated backups.
- Automation configurations for missing entities, including automations that use device references. The dashboard counts each automation run once when someone undoes it, even if it changed several entities. It also shows overrides by automation and gaps in the manual-action record.
- Optional integrations and services for Uptime Kuma monitors, UniFi network findings, Agent Memory reviews, a collector's weekday runs, automation failures, unavailable dependencies, removed integration APIs and regressions reported by Agent Harness Performance Tracker.
- Optional NVIDIA driver monitoring flags held driver updates and loaded-module mismatches. It can also file one AI Console card per new finding.
- Optional energy monitoring for HVAC energy per cooling degree-day and trends by zone. The dashboard charts both energy and the weather input behind the comparison.

Enable only the optional checks you use. The optional backup sweep removes eligible local backups after it confirms a recent automatic backup reached a location off the machine. An optional heartbeat reports whether the scheduled run completed. See the configuration guide for the settings and API.

## Documentation

- [Configuration and API](docs/configuration.md)
- [Checks, severity and setup](loops/DOCS.md)
- [Development and local preview](docs/development.md)
- [Changelog](loops/CHANGELOG.md)
- [License](LICENSE)
