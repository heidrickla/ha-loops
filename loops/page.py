"""The ingress page: charts drawn in the browser from the /api JSON, in the shared airgap theme."""

from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parent
PANEL = (HERE / "panel.html").read_bytes()
# the vendored theme, served beside the page by relative path so ingress keeps working
ASSETS = {
    "/airgap-theme/theme.css": ((HERE / "airgap-theme" / "theme.css").read_bytes(), "text/css; charset=utf-8"),
    "/airgap-theme/theme.js": ((HERE / "airgap-theme" / "theme.js").read_bytes(), "text/javascript; charset=utf-8"),
}
