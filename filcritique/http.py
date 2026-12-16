"""One place for outgoing HTTP, so tests can replace it."""
from __future__ import annotations

import requests

USER_AGENT = "Mozilla/5.0 (compatible; FilCritique/0.1)"
TIMEOUT = 20


class FetchError(Exception):
    """The page could not be read: ``status`` is the HTTP status, or None when nothing answered."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def get(url: str) -> str:
    try:
        response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise FetchError(f"{url}: {e}") from e
    if response.status_code != 200:
        raise FetchError(f"{url}: HTTP {response.status_code}", response.status_code)
    if "charset" not in response.headers.get("content-type", "").lower():
        # requests reads text/* without a charset as Latin-1; feeds and pages say UTF-8 in their own markup
        response.encoding = "utf-8"
    return response.text
