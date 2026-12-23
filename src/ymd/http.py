"""One requests session per thread, with a default timeout and no stored cookies."""

import threading
from http.cookiejar import DefaultCookiePolicy

import requests

from ymd import __version__

USER_AGENT = f"ymd/{__version__} (YouTube Music library organizer)"
TIMEOUT = 30

_local = threading.local()


def request(method, url, **kwargs):
    session = getattr(_local, "session", None)
    if session is None:
        session = _local.session = requests.Session()
        session.headers["User-Agent"] = USER_AGENT
        session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    kwargs.setdefault("timeout", TIMEOUT)
    return session.request(method, url, **kwargs)


def get(url, **kwargs):
    return request("GET", url, **kwargs)


def post(url, **kwargs):
    return request("POST", url, **kwargs)
