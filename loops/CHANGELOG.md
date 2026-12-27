# Changelog

## 0.22.0

- The options collector check and its `collector_url` option are gone.

## 0.21.0

- The dashboard uses airgap-theme 1.4.0: stronger progress and status colors in dark and light mode, with a green status color.
- The NVIDIA driver check takes the host name for its findings and cards from the driver endpoint's `host` field, so it fits any GPU host.
- The configuration guide's table of optional checks lists each check with the option that turns it on, and drops the upgrade note for the 0.13 schedule change.
- The dashboard screenshots are retaken from the current panel.

## 0.20.0

- New check `gpu_driver`, off until `gpu_driver_url` is set: reads a GPU host's monitor `/v1/driver` and warns when a held NVIDIA driver package has a newer candidate, or the loaded kernel module is not the installed driver. With `console_url` and `console_token` set, each new finding is filed once as a service ask on the AI Console (idempotent by key), and the filed keys are kept so a repeat night files nothing. A failed read or a failed filing is a warning, and the filing is retried the next night.

## 0.19.2

GitHub release covering the changes since the 0.13.0 tag. The historical build notes below give the detailed changes.

- Schedule nightly runs in Home Assistant's time zone, with a persistent record of slot outcomes across restarts, daylight-saving changes and clock corrections.
- Offer an opt-in sweep of older local backups made outside the automatic schedule. Require a recent off-site automatic copy and a complete backup listing, then confirm each removal.
- Keep checks running through unreadable store files and automation configs, retry the manual-action collector during startup, and report a deliberately disabled options collector as informational.
- Send an optional heartbeat for startup and nightly runs, with a separate report when a run raises an error.
- Show the dashboard in dark mode, light mode or Home Assistant's default theme. Light mode uses the updated contrast palette.
- Build on Home Assistant base 3.24 and Python 3.14.

## 0.19.1

- Vendor airgap-theme 1.3.1: light-mode cyan reaches 4.5:1 contrast, so cyan text and the primary button read on every light surface; in Home Assistant default mode, card-heading asides lose their letter-spacing and tiles their tinted gradient.

## 0.19.0

- The theme toggle cycles dark, light and Home Assistant default (airgap-theme 1.3.0, from 1.0.0). Default mode shows the panel in Home Assistant's colors and body font, read from the frontend around the ingress page; the charts redraw from the theme's colors in every mode, and again when Home Assistant's theme changes. The toggle names the next mode; dark stays the first-visit mode, and the choice is kept in the browser.

## 0.18.1

- The README shows fresh screenshots rendered from the committed panel by `tools/preview_server.py`, links the documentation, changelog and license, and no longer carries the 0.15.0 upgrade notes.

## 0.18.0

- Optional heartbeat: `heartbeat_url` and `heartbeat_token` name a heartbeat receiver's ping URL for this job and its bearer token. Each nightly run (and the run at start of a new install) that finishes posts to the URL; one that raises posts to `<url>/fail` with the exception's type as the body. A manual run sends nothing, and without both options nothing is sent. A heartbeat that is not delivered never fails the run and is a line on the panel. The estate's receiver (estate-heartbeat) then reports a night that failed or never ran.

## 0.17.2

- The image builds on Home Assistant's base 3.24 (Alpine 3.24, Python 3.14), pinned by its index digest, in place of base 3.21 (Python 3.12). The tests and lint target Python 3.14 to match.

## 0.17.1

- The options collector check reads the collector's `/status` `collection` first. Disabled ("disabled: <reason>") is a known state: an info line with the reason, no missed-run warning. Collecting keeps the missed-run check. A `/status` that cannot be read or holds another value is a warning, "collector state unknown". Until now a paused collector warned every weekday.

## 0.17.0

- The Loops page wears the shared airgap theme (airgap-theme 1.0.0), vendored in `airgap-theme/` and served beside the page: its palette, cards, buttons, badges, pills and tables, the animated background, and the theme's light/dark toggle in place of the page's own. The charts read their colors from the theme, so they follow the toggle. The section links are now the theme's tabs, in the page flow rather than a fixed bar at the bottom on a phone.

## 0.16.1

- The scheduler places slots on a reading taken after its clock check. A clock that synced and stepped forward while the check waited could have its earlier reading used to judge the run log, so a start after that reading was rewritten to it.

## 0.16.0

- The add-on trusts the host clock, which syncs from NIST, and checks one thing: while the Supervisor reports `dt_synchronized` false, no nightly slot is run, settled or skipped (as when Home Assistant's zone is unknown), and the backup sweep removes nothing and says why in the run's findings. `/api/schedule.json` carries `clock`, the reason, or null. An unreadable Supervisor reply trusts the clock. Until now a sweep aged backups on whatever the clock read.
- The backup sweep ages backups on a reading taken after its clock check, so a clock stepped during a manual run cannot age them on the run's start reading. The panel shows when runs wait for the clock, `clock` in `/api/schedule.json` is read live, a night skipped while the clock was held says so, and an unreadable Supervisor reply is logged as unreadable.
- Override mining reads the logbook from the previous run (one day back when there is none within 30 hours), so the 25-hour night at the fall-back change loses no hour.

## 0.15.1

- A store file the add-on cannot read (`state.json`, `latest.json` or `history.json` left empty, cut short or in a shape the scheduler cannot use) no longer stops the nightly run: until now every check raised and no night ran again. The file is kept as `<name>.unreadable-<time>` and read as empty, and the page says so; that line is kept on disk until the state is next written, so a restart does not lose it. A state set aside or gone starts again from the last run the run record holds (`latest.json`, else the newest row of `history.json`), so nothing runs in the middle of the day and the next night runs. Only a store that never existed is a new install: when the add-on has run here (a run record, a run's findings or a file set aside) and no run time can be read, the slot before the loss was found counts as settled and every later one is judged. The store is read at every check, before Home Assistant's zone, so a loss at a restart is found then, not when Core answers: a restart at 03:20 with Core answering at 03:33 runs the 03:30 night. Until now a lost `state.json` ran the nightly checks and the backup sweep at the next tick, whatever the hour, and a state whose ledger was not an object (`[]`, `""`, `0`) stopped every tick. Every store write reaches the disk before it replaces the old file, so a power cut leaves the old file or the new one.
- A change to Home Assistant's time zone reaches the nightly slot and the local days within 10 minutes; until now the zone read at start held until the add-on restarted. While Core does not answer, the zone last read stands. Each slot is kept by its UTC instant and gets one outcome: ran, covered, skipped, failed or unknown. A slot with a nightly run started within 20 hours of it (whether it ran, failed or was interrupted, or the run at start) is covered by that run, not run again, and the page says so; otherwise it runs within 10 minutes of its time or is recorded as skipped. So a zone change either way (Tokyo to Chicago, Chicago to Tokyo, a zone corrected from UTC) or a new `run_at` never runs the nightly checks and the backup sweep twice within 20 hours and never drops a night silently, and the outcome does not depend on when the change is saved. Until now a zone corrected from UTC at noon recorded the night that ran as skipped, while the same change at 03:35 ran it again.
- Every run's start and kind (nightly, manual, or the run at start of a new install) is written to `/data/runs.jsonl`, and reaches the disk, before the run starts. That log is the only record of what ran and the only source of what covers a slot; it is never rebuilt from `last_run` or the run record, and a store loss does not touch it. A manual run (`POST /api/run`) covers no slot: until now, after a store loss or on a 0.14 state whose last run was manual, a manual run in the afternoon kept the next night from running. A run the log dates after the current clock reading is kept and set to that reading, so a clock stepped back an hour after the night ran no longer runs it again, and that night keeps the outcome it ended with. A 0.15.0 ledger or running mark, which named nights by local date, gives each night the time it recorded: until now each date took its slot under the `run_at` and zone in force, so a night run at 01:00 and upgraded under a 23:30 `run_at` stood for 23:30 and nothing ran for 46.5 hours. A 0.14 state's last run is recorded as unknown, not ran, since it may have been a manual run.
- The manual-action collector is built once, whichever thread asks first; until now the page, the nightly run and the collector's own thread could each build one.
- The backup sweep decides a backup's age on its exact time: a backup a few minutes under `backup_sweep_days` was removed, and an automatic backup up to 7 minutes over two days old, or dated a few minutes ahead, counted as the recent off-site copy.
- Each removal the sweep asks for is written to `/data/backup_sweep.jsonl`, and reaches the disk, before it is asked; a run stopped partway names the backups its sweep had asked to remove on the page. A line an earlier write left torn is closed before the next one, so it cannot swallow it. A removal whose line cannot be written is not asked for, and neither is any after it; those already made are still confirmed and named.
- A heartbeat file the manual-action collector cannot read no longer stops it at start. A collector not connected for 10 minutes or more is a warning in the nightly run, read once so a reconnect while the night runs cannot fail it, naming the time it last lost its connection and the current cause; it clears when the collector connects again. Until now the night reported the action record as info whenever the collector's own loop caught the error, which is every connect failure. `/api/actions.json` carries the collector's `error` and `failing_since`.

## 0.15.0

- `run_at` is a wall time in Home Assistant's time zone, read from Core's `/config`, not in the add-on process's zone. The process does not get the container's `TZ`, so earlier versions read `run_at` in UTC: `03:30` ran at 03:30 UTC. To keep the run at the time it has had, set `run_at` to that time in Home Assistant's zone before the update starts this version (03:30 UTC is 21:30 in America/Chicago in standard time); see [Migrating a UTC schedule](../docs/configuration.md#migrating-a-utc-schedule). On a daylight-saving change the offset in force before the change places the slot: a `run_at` the change skips (02:30 on the spring change) runs at the instant it would have had, 03:30 daylight time, and one it repeats (01:30 on the autumn change) runs at its first occurrence, once. Until Core answers with the zone, the scheduler runs, settles and records nothing, and `next` in `/api/schedule.json` is null.
- The nightly run is held to its slot. The scheduler looks at the clock every 30 seconds and judges the latest slot, `run_at` on the latest local day of Home Assistant's zone. Each slot has one outcome in a ledger (`state.slots`, by the slot's local date, the last 60): ran, late, failed or interrupted, written once and never changed. Every check walks every slot from the oldest the ledger holds up to the latest and records each one without an outcome, except the latest when it is within 10 minutes of its time, which runs. Each entry carries the clock reading it was written under (`written`); an entry written after the current reading came from a clock that was ahead, stands for no slot and is dropped, so a clock that was ahead cannot silence the night it later reaches. What this does not do: a run made while the clock is wrong still happens at the wrong true time, and a clock that steps back past a night's run lets that night run once more. A changed `run_at` or a pause of any length neither repeats a night nor leaves it unrecorded. A pause is one line on the page (the first and last night and the count), whatever its length, so it pushes no other record out; the ledger holds the newest 60 nights. A first start on this version treats every slot up to the previous `last_run` as ran, so the upgrade neither repeats a run nor reports a skip. A `run_at` change applies to dates without an outcome; a night that already has one keeps it. A run is no longer made up in the middle of the day after a restart, an update or a paused machine. A slot that meets a running run stays unsettled and is run within the 10 minutes or recorded as skipped. A store with no completed run runs at start, so a new install shows a first run at once. A manual run is not the nightly and settles no slot.
- A run is marked running in `state.json` when it starts and cleared by the one state write that ends it, made after the run is saved. A run that raises is recorded as failed, with the exception type, before the lock is released; a start that finds the mark left over (the add-on stopped mid-run) records the run as failed with the time it started, unless its run record was already saved, in which case it finishes the state write, adds the history row if it is missing, and the run counts as done. A failed nightly is not resumed.
- A summary that was not sent (the notify call raised or answered an error, or the run was saved and the process stopped before sending) is a line on the page with the exception type or HTTP status, not only in the log.
- One run at a time: a start while another run is running, from the schedule or `POST /api/run`, is dropped with a log line and never queued. `POST /api/run` answers 409 in that case.
- `GET /api/schedule.json`: `run_at`, the next slot, whether a run is running, the last run, and the skipped nights and unfinished runs (the last 30). The page shows the newest three above the findings.
## 0.14.0

- Backup sweep, off until `backup_sweep_days` is set. Each night it removes the backups the automatic schedule did not make (hand-named, update backups) that are older than that many days, only on this machine and not named `keep-...`, one `backup/delete` per backup id, and confirms each is gone from the Supervisor's list. It removes nothing while a backup location failed to answer, or unless an automatic backup from the last two days reached a location off the machine; a backup it cannot read is kept. A removal is reported only when the backup was listed before, its delete had no location error and it is gone from the list afterwards; removals are named in the findings and the phone summary, and every other outcome in a warning.
- `GET /api/backup_sweep.json` is the sweep's dry run.
- The page and the start of the log say whether the sweep is on.

## 0.13.2

- A template that calls a method on a variable, such as `lock.split('.')`, is no longer read as a reference to a missing entity.
- YAML-only automations skipped by the broken-reference check are reported as info.

## 0.13.1

- The manual-action collector retries while Home Assistant starts and resumes when Core is ready.
- Broken-reference checks continue past unreadable automation or script configs. Findings name the affected item and error; YAML-only automations are counted as skipped.

## 0.13.0

- A fresh install needs no option typed. The form shows `run_at` and `notify_target`; every other option is optional, with its default in the code and its description in the form.
- The checks that need a service of their own are off until its option is set, and say nothing while off: Uptime Kuma (`kuma_api_key`), the agent-memory review (`memory_url`), the options collector (`collector_url`), the UniFi network checks (`unifi_username` and `unifi_password`) and HVAC per degree-day (`hvac_zones`). `memory_url`, `collector_url`, `unifi_url`, `isolated_networks`, `camera_network` and `api_peers` have empty defaults.
- With `kuma_api_key` and no `kuma_url`, the Uptime Kuma add-on is found in the Supervisor's add-on list. With a UniFi account and no `unifi_url`, the host's default gateway is tried. A UniFi certificate that is refused has its SHA-256 named in the finding, to set as `unifi_fingerprint`.
- Automation Monitor and Breakage Radar are found by their sensors: one never seen is silent, one seen before whose sensors are gone is a failed check, as before.
- A device-only automation config counts as read by the reference check.
- The run records which optional checks are on (`optional` in `/api/latest.json`), shown on the page and logged at start.
- `hassio_role` is `homeassistant`, not `manager`: the add-on list comes from `/supervisor/info` and the backups from `/backups/info`, which the default role may read; the Core log needs the `homeassistant` role.
- The image starts from the multi-architecture `ghcr.io/home-assistant/base:3.21` with a Docker health check in place of the `watchdog` URL; `build.yaml` is gone, and so are the deprecated `advanced` key and `boot` and `stage`, which held their defaults.

## 0.12.0

- Port 8095 answers everything but `/healthz` only to the Supervisor (ingress), Core and the add-ons in `api_peers` (default `a0d7b954-ssh`), resolved at each request; others get 403.
- The UniFi gateway's certificate is checked before the login is sent: `unifi_fingerprint` pins it by SHA-256; without a pin the system store verifies it, and `unifi_verify_tls` off accepts any.

## 0.11.0

- The override ranking counts automation runs undone: overrides whose automation changes fall within 5 s of each other count once, whatever entities or devices the run changed. `rate` is runs undone over fires; `overrides` stays the count of manual changes. Each run record carries `runs_undone`, which the panel shows.

## 0.10.0

- Network checks against the UniFi controller (`network.py`), read nightly with a read-only local account (`unifi_url`, `unifi_username`, `unifi_password`): each WAN offline, without state on the gateway, under 99% availability, or with latency at least twice and 20 ms above its 14-night median; networks in `isolated_networks` that UniFi does not isolate and whose first broad policy to the internal zone allows; UniFi Protect devices (the devices of the `unifiprotect` config entry, by MAC) connected outside `camera_network`; ALLOW policies from the internet matched on a MAC; policies with a source port and no destination port; duplicate policies, and policies sharing a name within a zone pair; port 53 or 853 not blocked from the internal zone to the internet; port forwards; UPnP on.
- Each item has a key, shown in the finding as `dismiss: <key>`, and is reported when new or changed since the previous run; keys in `network_dismiss` are never reported. A source that cannot be read is a warn every run. An item a rule cannot decide in a run (source unread, field missing, device not connected) stays as it was. A policy item's value is a digest of what the policy matches and does.
- `/api/network.json`: the current items, dismissed keys, WAN readings, latency history and the field names read from the controller.
- Network findings beyond the top four stay in the phone summary.

## 0.9.1

- An expanded finding stays open: the page redraws on a width change only, and a refresh keeps open findings open.

## 0.9.0

- The page is charts drawn in the browser from the `/api` JSON: findings per run by severity, run time, overrides found per run, the override ranking as bars with each automation's fire count, weekly kWh per CDD65 by zone as lines, daily HVAC kWh against CDD65 with the ratio of sums, daily kWh per zone, the manual-action record's progress and a 14-day strip of recorder gaps. Dark with a light toggle; refreshes every minute.

## 0.8.0

- Check `options_collector`: reads the options collector add-on's `/runs` (`collector_url`; empty turns it off). The due run is the latest weekday 16:20 America/New_York whose 3-hour window has closed. Warn when no non-manual run started in the window, the run aborted, more than 5% of the symbols attempted failed, or the collector cannot be read; info when the run is good (a holiday run of only duplicates is good) or the collector's first run is later than the due day. The title carries the day, so each day reports once, and the line stays in the phone summary on a busy night.

## 0.7.2

- `/api/actions.json` counts today's stream and action rows, so a connected collector that records nothing shows.

## 0.7.1

- `energy_meter`: the panel's total energy statistic. An hour it did not move counts as missing for every circuit, since statistics keep writing zero-change rows while the meter is offline; a week of a dead meter read as a week of zero HVAC energy. Days measured without it are measured again.

## 0.7.0

- Loop 7, HVAC energy per cooling degree-day: `hvac_zones` and `outdoor_temperature` name long-term statistics; the nightly run fetches each local day's hourly energy change and mean temperature over Core's websocket, from `controller_from`, and keeps the inputs under `/data/controller`. A week's kWh per CDD65 per zone and for the house is a ratio of sums over at least five complete cooling days; a missing hour makes its zone-day unavailable. `controller_arm` labels each new day. Nothing changes a thermostat.
- Loop 4, the manual-action record: a websocket subscription keeps every change of an actionable entity and every change a person made, as canonical actions, per local day under `/data`, with the gaps when it was not connected or the add-on not running. The nightly run scores the no-action, most-frequent-action and hour-bucket policies on the later third of complete days, with false positives, provisional until 60 days.
- `/api/controller.json`, `/api/actions.json`, and an HVAC weeks table on the page.

## 0.6.0

- The nightly run reports the agent-memory add-on's candidate review from its `/health` (`memory_url`): info with what it forgot and the candidates left for agents, on its own line in the phone summary; warn when it has not run in 26 h, could not reach its model or failed on a candidate.

## 0.5.0

- The nightly run reads Automation Monitor's failed-automations and linked-entities sensors and Breakage Radar's affected sensor, and reports what is new: automations failing at run time (warn), entities automations use gone unavailable (warn), custom integrations breaking now or within the radar's window (warn) or later (info).

## 0.4.3

- `/api/snapshot.json` adds `stop_signatures`: per signature, the occurrences Core logged in the last 15 seconds before it exited (the s6 `Home Assistant Core finish process` line), such as a poll that races the closed HTTP session during a restart.

## 0.4.2

- Backup age counts backups that hold Home Assistant (full, or partial with Home Assistant); an add-on's own partial backup made it read fresh.
- Supervisor's `no_current_backup` is info: it counts full backups only, and Home Assistant's automatic backups are partial, so it stood as an action every night.

## 0.4.1

- An override is stored once: a run reads the last day, so a run between nightly ones (`POST /api/run`) stored the day's overrides again. Copies already stored count once in the ranking and `/api/overrides.json`.

## 0.4.0

- `harness_regressed` (warn): an Agent Harness Performance Tracker regression sensor that is on, found by the attributes that integration sets, with the gates that fired (version, window, the regressed tasks). Reported when new, and again when another gate fires.

## 0.3.2

- `kuma_ignore`: Uptime Kuma monitor names left out of the down check, for machines that are off unless a job needs them.

## 0.3.1

- Pending updates skip any whose title is an installed add-on's name; a local add-on's update entity has no hassio icon and was listed.
- The reference check fails when it reads no automation or script config, or finds no entity in any, so a silent run means it looked.

## 0.3.0

- Checks from the retired backups-VM HA health report, each reported when new since the previous run: safety-class devices and locks unavailable (action), batteries under 20% (warn), `update.*` entities other than core, OS, Supervisor and add-ons (info), and entity references in automation and script configs that name no live entity (warn).

## 0.2.0

- `GET /api/snapshot.json`: unavailable or unknown entities and ERROR/WARNING log signatures, read live. A signature is the level, logger and message with numbers, hex, IPs, MACs, UUIDs and quoted strings replaced, so a recurring error counts once. A failed read answers 502, never an empty snapshot.

## 0.1.2

- The Supervisor token is read back from the s6 container environment; without it every check read 401.

## 0.1.0

- Nightly checks: core and add-on updates, Supervisor issues, backup age, host disk, unavailable-entity delta, core log errors, Uptime Kuma monitors down.
- Override corpus from the logbook, with a per-automation ranking.
- Dark ingress page, JSON endpoints, phone summary.
