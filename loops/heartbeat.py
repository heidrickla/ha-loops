"""The nightly run's heartbeat to the estate's heartbeat receiver (estate-heartbeat on gpurack2). A scheduled run that
finishes POSTs `heartbeat_url`; one that raises POSTs `<heartbeat_url>/fail` with the exception's type as the body, so
the receiver pages on the failure at once and on a missing ping after its grace window. A manual run sends nothing.
Without both `heartbeat_url` and `heartbeat_token` nothing is sent. A ping that is not delivered never fails the run:
the reason is returned for the page, and the token is in no reason or log line."""

from __future__ import annotations

import logging
import urllib.error
import urllib.request
from urllib.parse import urlsplit

LOG = logging.getLogger("loops")
TIMEOUT = 10


class DirectReceiver(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The bearer token belongs to the configured receiver.
        return None


OPENER = urllib.request.build_opener(DirectReceiver())


def ping(options: dict, failure: str | None = None) -> str | None:
    """One ping: success when `failure` is None, else `/fail` with `failure` as the body. Returns why it was not
    delivered, or None when it was or no heartbeat is set."""
    url = str(options.get("heartbeat_url") or "").strip()
    token = str(options.get("heartbeat_token") or "").strip()
    if not url or not token:
        return None
    try:
        endpoint = urlsplit(url)
    except ValueError:
        return "invalid heartbeat URL"
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
        return "invalid heartbeat URL"
    path = endpoint.path.rstrip("/")
    if failure is not None:
        path += "/fail"
    try:
        req = urllib.request.Request(
            endpoint._replace(path=path, fragment="").geturl(),
            data=(failure or "").encode(),
            method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain; charset=utf-8"},
        )
        with OPENER.open(req, timeout=TIMEOUT) as resp:
            code = resp.status
    except urllib.error.HTTPError as err:
        with err:
            code = err.code
    except Exception as err:
        LOG.warning("heartbeat not delivered: %s", type(err).__name__)
        return type(err).__name__
    if code >= 300:
        LOG.warning("heartbeat answered HTTP %s", code)
        return f"HTTP {code}"
    return None
