"""Lease signed-in synthetic portal sessions while the off-host browser runs."""
from contextlib import ExitStack, redirect_stdout
from http.cookiejar import Cookie
import json
import re
import signal
import sys
import time
from urllib.request import HTTPCookieProcessor

from prepare_fixture import COMPANY, OWNER_FILE, REVISION, TITLE, hosted, verify_private, verify_ready


def cookie_for(session) -> Cookie:
    name = "__Host-taskservice-workforce" if session.workforce else "__Host-taskservice"
    jar = next(h.cookiejar for h in session.http.handlers if isinstance(h, HTTPCookieProcessor))
    return next(c for c in jar if c.name == name and c.domain == "taskservice.smarbiz.sbs" and c.secure)


def main(revision):
    with redirect_stdout(sys.stderr):
        assert re.fullmatch(r"[a-f0-9]{40}", revision)
        hosted.verify_host(revision)
        verify_private(OWNER_FILE.parent, directory=True)
        verify_private(OWNER_FILE)
        fixture = json.loads(OWNER_FILE.read_text())
        assert fixture["revision"] == REVISION
    with ExitStack() as stack:
        def sign_in(identity):
            assert identity["email"].endswith("@taskservice-demo.invalid")
            session = hosted.Session(identity["workforce"]).sign_in(identity)
            stack.callback(session.close)
            return session

        with redirect_stdout(sys.stderr):
            # The existing synthetic platform account consumes each TOTP time step only once.
            time.sleep(30 - time.time() % 30 + .35)
            platform = sign_in(hosted.smoke.credentials("platform"))
            roles = {role: sign_in(fixture["users"][role])
                     for role in ("company", "technician", "reviewer", "customer-account")}
            slug, path = fixture["slug"], fixture["path"]
            verify_ready(platform, roles["company"], roles["technician"], roles["reviewer"],
                         roles["customer-account"], slug, path)
        sessions = {"platform": platform, **{role: session for role, session in roles.items() if role != "reviewer"}}
        cookies = {}
        for role, session in sessions.items():
            cookie = cookie_for(session)
            cookies[role] = {"name": cookie.name, "value": cookie.value}
        print(json.dumps({"cookies": cookies, "slug": slug, "id": path.rsplit("/", 1)[-1],
                          "company": COMPANY, "title": TITLE}), flush=True)
        # EOF arrives when the browser finishes or its runner exits.
        sys.stdin.read(1)


def lease_expired(*_):
    raise TimeoutError("Rehearsal lease expired")


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, lease_expired)
    signal.signal(signal.SIGTERM, lease_expired)
    signal.alarm(210)
    try:
        main(sys.argv[1])
    except Exception as error:
        print("ZIEMER_HOST_ERROR=" + type(error).__name__, file=sys.stderr, flush=True)
        raise SystemExit(1) from None
