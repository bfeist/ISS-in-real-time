"""Fetch Wikipedia HTML for the batch scrapers."""

import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def wikipedia_session():
    session = requests.Session()
    session.headers["User-Agent"] = (
        "ISSiRT-Bot/1.0 (https://github.com/bfeist/ISS-in-real-time)"
    )
    retries = Retry(
        total=3,
        allowed_methods={"GET"},
        status_forcelist=(429, 500, 502, 503, 504),
        backoff_factor=5,
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


def fetch_wikipedia_html(session, url, *, missing_ok=False):
    # Pace requests even when a mission page is missing or has no infobox.
    time.sleep(1)
    response = session.get(url, timeout=(10, 30))
    if missing_ok and response.status_code == 404:
        return None
    response.raise_for_status()
    return response.text
