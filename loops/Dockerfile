# Multi-architecture base (amd64, aarch64); Alpine 3.24 carries Python 3.14, which the tests use.
# Tag and index digest pinned.
FROM ghcr.io/home-assistant/base:3.24@sha256:5021aac8a4b7f2a1397e23a9749dfe9f736463ffa471df6b200216c68d530fe6

SHELL ["/bin/ash", "-o", "pipefail", "-c"]

# The server is the Python standard library; nothing is pip-installed.
# tzdata: local days are Home Assistant's time zone (zoneinfo reads /usr/share/zoneinfo)
RUN apk add --no-cache python3=3.14.11-r0 ca-certificates=20261020-r0 tzdata=2026f-r0 \
 && python3 -c "import http.server, ssl, urllib.request, zoneinfo; zoneinfo.ZoneInfo('America/Chicago'); print('python ok')"

WORKDIR /opt/loops
COPY server.py checks.py overrides.py page.py hass_ws.py heartbeat.py controller.py collector.py network.py backups.py gpu_driver.py ./

COPY panel.html ./
COPY airgap-theme ./airgap-theme

RUN python3 -m py_compile server.py checks.py overrides.py page.py hass_ws.py heartbeat.py controller.py collector.py network.py backups.py gpu_driver.py

COPY run.sh /run.sh
RUN chmod +x /run.sh

ENV PYTHONUNBUFFERED=1

# The Supervisor's watchdog follows Docker's health state.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --start-interval=2s --retries=3 \
  CMD ["/bin/sh", "-c", "curl -fsS -o /dev/null http://127.0.0.1:8095/healthz || exit 1"]

CMD ["/run.sh"]

ARG BUILD_ARCH=amd64
ARG BUILD_VERSION=dev
LABEL \
    io.hass.name="Loops" \
    io.hass.description="Nightly health checks of Home Assistant, and the automations people undo by hand" \
    io.hass.arch="${BUILD_ARCH}" \
    io.hass.type="app" \
    io.hass.version="${BUILD_VERSION}" \
    maintainer="Lewis Heidrick" \
    org.opencontainers.image.title="Loops" \
    org.opencontainers.image.description="Nightly health checks of Home Assistant, and the automations people undo by hand" \
    org.opencontainers.image.vendor="Lewis Heidrick" \
    org.opencontainers.image.authors="Lewis Heidrick" \
    org.opencontainers.image.licenses="MIT" \
    org.opencontainers.image.url="https://github.com/heidrickla/ha-loops" \
    org.opencontainers.image.source="https://github.com/heidrickla/ha-loops" \
    org.opencontainers.image.documentation="https://github.com/heidrickla/ha-loops/blob/main/loops/DOCS.md" \
    org.opencontainers.image.version="${BUILD_VERSION}"
