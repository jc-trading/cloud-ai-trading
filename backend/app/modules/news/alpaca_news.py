"""Alpaca news REST client (stdlib urllib so every request carries a timeout —
alpaca-py's NewsClient has none)."""

import http.client
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlencode

from quant.data.providers.alpaca_rest import _keys

NEWS_URL = "https://data.alpaca.markets/v1beta1/news"
_PAGE_LIMIT = 50
_BACKOFF_S = (2, 4)
_NET_BACKOFF_S = (1, 2, 4)
_NET_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead)


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _retryable(e: urllib.error.HTTPError) -> bool:
    return e.code == 429 or e.code >= 500


def _get_page(url, headers, timeout, opener, sleep) -> dict:
    """GET one page. HTTP 429/5xx and transient network failures (timeouts,
    resets, dropped connections) each retry on their own backoff schedule; any
    other error, or a schedule run dry, re-raises to ``fetch``."""
    http_retries = net_retries = 0
    while True:
        try:
            with opener(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if _retryable(e) and http_retries < len(_BACKOFF_S):
                sleep(_BACKOFF_S[http_retries])
                http_retries += 1
                continue
            raise
        except _NET_ERRORS:
            if net_retries < len(_NET_BACKOFF_S):
                sleep(_NET_BACKOFF_S[net_retries])
                net_retries += 1
                continue
            raise


def fetch(start: datetime, end: datetime, *, max_pages: int, timeout: float,
          opener=urllib.request.urlopen, keys=None,
          sleep=time.sleep) -> tuple[list[dict], bool, str | None]:
    """Page through /v1beta1/news oldest-first. Never raises on a network or
    HTTP failure: it stops paging and returns what it already has, so the
    caller's cursor still advances over the pages that did arrive. Returns
    ``(items, truncated, error)``; ``truncated`` means a page token was left."""
    key, secret = keys or _keys()
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
               "Accept": "application/json"}
    params = {"start": _rfc3339(start), "end": _rfc3339(end),
              "limit": _PAGE_LIMIT, "sort": "asc"}
    items: list[dict] = []
    token = None
    for _ in range(max_pages):
        query = {**params, "page_token": token} if token else params
        try:
            page = _get_page(f"{NEWS_URL}?{urlencode(query)}", headers, timeout,
                             opener, sleep)
        except (OSError, http.client.HTTPException, ValueError) as e:
            return items, True, f"{type(e).__name__}: {e}"[:300]
        items.extend(page.get("news") or [])
        token = page.get("next_page_token")
        if not token:
            return items, False, None
    return items, True, None
