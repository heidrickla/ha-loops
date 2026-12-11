# Loops configuration

Install and open Loops using the [README](../README.md). The app's [documentation tab](../loops/DOCS.md) covers the checks.

## Optional checks

| Check | Turned on by | Found without typing |
|---|---|---|
| Uptime Kuma monitors down | `kuma_api_key` | `kuma_url`, when the Uptime Kuma add-on is installed |
| UniFi network checks | `unifi_username`, `unifi_password` | `unifi_url`: the host's default gateway |
| HVAC energy per cooling degree-day | `hvac_zones`, `outdoor_temperature` | |
| NVIDIA driver update or loaded-module mismatch | `gpu_driver_url` | |
| Agent-memory candidate review | `memory_url` | |
| A collector service's weekday run | `gpu_driver_url` | empty | GPU host monitor's read-only `/v1/driver` URL; enables the NVIDIA driver check |
| `console_url`, `console_token` | empty | optional AI Console connection; files one card per finding. The public example uses the fixed template host `example-gpu` |
| `collector_url` | |
| Automations failing at run time, entities automations use gone unavailable, custom integrations using a removed API | installing the companion integrations that publish them | their sensors: one never seen is silent, one seen before whose sensors are gone is a failed check |
| Agent Harness Performance Tracker regressions | installing the integration | its regression sensor |

## Options

Only `run_at` and `notify_target` show in the form; the rest are under "Show unused optional configuration options".

| Option | Default | Meaning |
|---|---|---|
| `run_at` | `03:30` | time of the nightly run in Home Assistant's time zone |
| `notify_target` | empty | notify service for the summary; empty sends nothing |
| `override_window_s` | 300 | a manual change this soon after an automation's counts as an override |
| `backup_max_age_days` | 7 | a newest backup holding Home Assistant older than this is a finding |
| `backup_sweep_days` | empty | turns the backup sweep on: backups the automatic schedule did not make, only on this machine, not named `keep-...` and older than this are removed each night, while an automatic backup from the last two days reached a location off the machine |
| `disk_warn_percent` | 85 | host disk threshold |
| `unavailable_warn_delta` | 25 | this many more unavailable entities than the last run is a warning |
| `log_lines` | 500 | Core log lines scanned |
| `kuma_api_key` | empty | turns the Uptime Kuma check on; down monitors become findings |
| `kuma_url` | empty | Uptime Kuma; empty finds the Uptime Kuma add-on |
| `kuma_ignore` | empty | monitor names left out of the down check, for machines that are off unless needed |
| `unifi_username`, `unifi_password` | empty | a read-only local account on the UniFi OS console, without two-factor sign-in; turns the network checks on |
| `unifi_url` | empty | the console; empty tries the host's default gateway |
| `unifi_fingerprint` | empty | SHA-256 of the console's certificate; set, only that certificate is accepted. A refused certificate's fingerprint is named in the finding |
| `unifi_verify_tls` | true | without a fingerprint, verify the certificate against the system store; off accepts any |
| `isolated_networks` | empty | UniFi networks that should not reach the internal zone |
| `camera_network` | empty | the network every UniFi Protect device should be on |
| `network_dismiss` | empty | keys of network findings not to report, such as `wan_down:WAN2` |
| `hvac_zones` | empty | `name=statistic_id[,statistic_id]` per zone: the energy statistics of the circuits that run it; turns loop 7 on |
| `outdoor_temperature` | empty | statistic id of an outdoor temperature with hourly means |
| `energy_meter` | empty | statistic id of the panel's total energy; an hour it did not move counts every circuit's hour as missing |
| `controller_arm` | `baseline` | label of the thermostat settings in force, recorded per day |
| `controller_from` | empty | first local day measured, `YYYY-MM-DD`; empty is the last 30 days |
| `memory_url` | empty | an agent-memory service whose nightly candidate review is reported |
| `gpu_driver_url` | empty | GPU host monitor's read-only `/v1/driver` URL; enables the NVIDIA driver check |
| `console_url`, `console_token` | empty | optional AI Console connection; files a card once per new driver finding |
| `collector_url` | empty | a collector service whose `/runs` the nightly run reads to check its weekday run |
| `api_peers` | empty | other add-ons' host names that may read the API and start a run, such as `a0d7b954-ssh` |
| `heartbeat_url`, `heartbeat_token` | empty | a heartbeat receiver's ping URL for this job and its bearer token; each nightly run that finishes posts to the URL, one that raises posts to `<url>/fail` with the exception's type. Both set turns it on |

The add-on reads the Supervisor's information endpoints and Core log over its Unix socket. The backup sweep removes backups through Home Assistant's own `backup/delete` websocket command.

## Migrating a UTC schedule

`run_at` now uses Home Assistant's time zone. To keep the same run time as 0.13, convert the old UTC time to your local time and save that value before starting the update. The backup sweep is optional. Set `backup_sweep_days` if you want Loops to remove older local backups that were made outside the automatic schedule.

## Endpoints

`/healthz` answers anyone; every other path answers the Supervisor (ingress), Core and `api_peers` only, others get 403.

| Path | Answers |
|---|---|
| `/` | the page, static; it reads the JSON endpoints below by relative path, so it works under ingress |
| `/healthz` | `ok`, for the container's health check |
| `/api/latest.json` | the latest run's findings and `optional`, which of the optional checks are on; the page shows it and the log lists it at start |
| `/api/history.json` | the run history |
| `/api/schedule.json` | `run_at`, the next slot (null until Core has answered with Home Assistant's time zone), whether a run is running, the last run, and the skipped nights and unfinished runs (the last 30) |
| `/api/overrides.json` | the override ranking: per automation, `runs_undone` (one per automation run a person undid, whatever entities it changed), `overrides` (manual changes), `fired` and `rate` (runs undone over fired) over 30 days |
| `/api/snapshot.json` | unavailable or unknown entities and ERROR/WARNING log signatures, read live, with `stop_signatures`: the occurrences logged in the last 15 s before Core exited; 502 when a read fails |
| `/api/controller.json` | the last 60 HVAC days with their inputs' counts, and every week |
| `/api/actions.json` | the collector's connection, today's stream and action rows, its gaps and the latest score |
| `/api/network.json` | the network checks' current items, dismissed keys, WAN readings, latency history and the field names read from the controller |
| `/api/backup_sweep.json` | the backup sweep's dry run (`?days=N` optional): what it would remove, what it keeps and why, and its reason to remove nothing; removes nothing |
| `POST /api/run` | runs everything now; 409 while a run is running |
