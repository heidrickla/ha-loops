# Loops development

## Local checks

The server is the Python standard library on the image's Python 3.14.

```
python -m pytest -q tests
python -m ruff check . && python -m ruff format --check .
theme-sync check loops/airgap-theme
```

`theme-sync` is built from the airgap-theme repository; `theme-sync copy loops/airgap-theme` updates the vendored copy.

CI runs these with yamllint, shellcheck, the add-on linter and an image build for each architecture.

## Preview the dashboard

Run `python tools/preview_server.py` from the repository root and open `http://127.0.0.1:8099/`. The preview uses synthetic data.

## Layout

| Path | Purpose |
|---|---|
| `loops/config.yaml` | add-on manifest |
| `loops/server.py` | scheduler, store, ingress server, `/api/run` (POST) to run now |
| `loops/checks.py` | the check suite; each check returns findings, a failing check is itself a finding |
| `loops/network.py` | the network checks: UniFi client, rules, new-item reporting |
| `loops/overrides.py` | override detection and the corpus |
| `loops/backups.py` | the backup sweep: its plan and the removals |
| `loops/controller.py` | loop 7: HVAC energy per cooling degree-day |
| `loops/collector.py` | loop 4: the manual-action record and its baseline score |
| `loops/hass_ws.py` | Core's websocket API, standard library |
| `loops/panel.html` | the ingress page: SVG charts drawn in the browser from the `/api` JSON, no external assets; its theme toggle cycles dark (the first-visit mode), light and Home Assistant default, which takes the colors and font of the Home Assistant frontend around the panel |
| `loops/page.py` | loads `panel.html` and the vendored theme for the server |
| `loops/airgap-theme/` | the shared airgap theme (`theme.css`, `theme.js`), copied with `theme-sync copy` |
| `tools/preview_server.py` | serves the page with invented data, for the screenshots |
| `tools/apk_pin_bump.py` | bumps the Alpine package pins in the Dockerfile |
| `tests/` | the suite against a fake Supervisor, the server end to end |
