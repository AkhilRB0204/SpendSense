"""Refuse to run load or stress tests against anything but a local database.

Only sqlite files and PostgreSQL on localhost / 127.0.0.1 / ::1 are allowed. Render, Supabase
or any other remote host is refused before the app is even imported."""
import os
import sys
from urllib.parse import urlparse

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
DEFAULT_URL = "postgresql://spendsense:localonly@127.0.0.1:55432/spendsense_load"


def require_local_database() -> str:
    url = os.environ.get("LOADTEST_DATABASE_URL", DEFAULT_URL)
    if url.startswith("sqlite"):
        pass
    else:
        host = urlparse(url.replace("postgres://", "postgresql://", 1)).hostname
        if host not in LOCAL_HOSTS:
            sys.exit(f"Refusing to run: database host {host!r} is not local. "
                     "Load tests only ever run against a local database.")
    for bad in ("render.com", "supabase", "neon.tech", "amazonaws.com"):
        if bad in url:
            sys.exit(f"Refusing to run against a hosted database ({bad}).")
    # The app reads DATABASE_URL; make sure it can only ever see the local one
    os.environ["DATABASE_URL"] = url
    # No real AI provider can be reached from a load test
    os.environ.pop("ANTHROPIC_API_KEY", None)
    os.environ.setdefault("SECRET_KEY", "loadtest-secret-not-for-production")
    return url
