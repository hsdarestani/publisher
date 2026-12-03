"""Host-local authenticated smoke; no business records or feature policies are modified."""
import hashlib
import hmac
import http.cookiejar
import json
import os
import secrets
from pathlib import Path
import stat
import struct
import sys
import time
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, HTTPRedirectHandler, Request

ORIGIN = "https://taskservice.smarbiz.sbs"
API = "/api/v1"
ROOT = Path("/opt/taskservice/demo-private")
ROLE_TENANTS = {"company": "demo", "reviewer": "demo", "technician": "demo", "other": "demo-validation"}

class StopRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def check(condition, label):
    if not condition:
        raise RuntimeError(label)

def client(workforce=True):
    opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()), StopRedirect())
    def call(path, payload=None, token=None):
        headers = {"Accept": "application/json", "User-Agent": "curl/8.0.1"}
        if payload is not None:
            headers["Origin"] = ORIGIN
        if workforce:
            headers["X-TaskService-Session"] = "workforce"
        if token:
            headers["X-CSRF-Token"] = token
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        try:
            with opener.open(Request(ORIGIN + API + path, data=data, headers=headers), timeout=15) as response:
                raw = response.read(2_000_000)
                return response.status, json.loads(raw) if raw else None
        except HTTPError as exc:
            return exc.code, None
    return call

def session(call, signed):
    status, data = call("/session")
    check(status == 200 and isinstance(data, dict), f"Demo session HTTP {status}")
    flags = {key: data.get(key) for key in ("demo", "native", "mailEnabled", "signedIn")}
    check(flags == {"demo": True, "native": True, "mailEnabled": False, "signedIn": signed},
          f"Demo session gate: {flags}; expected signedIn={signed}")
    return data

def credentials(alias):
    path = ROOT / (alias + ".json")
    meta = path.lstat()
    check(stat.S_ISREG(meta.st_mode) and meta.st_uid == 0 and not meta.st_mode & 0o077,
          "Unsafe demo credential file")
    data = json.loads(path.read_text())
    check(data["email"] == alias + "@taskservice-demo.invalid", "Unexpected demo identity")
    code = None
    if data.get("totpSecretHex"):
        digest = hmac.new(bytes.fromhex(data["totpSecretHex"]), struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
        offset = digest[-1] & 15
        code = f"{(int.from_bytes(digest[offset:offset+4], 'big') & 0x7fffffff) % 1000000:06d}"
    return {"email": data["email"], "password": data["password"], "workforce": True, "code": code}

def expect_status(call, path, expected, label):
    status, data = call(path)
    check(status == expected, f"{label}: HTTP {status}, expected {expected}")
    return data

def login(alias):
    call = client()
    before = session(call, False)
    status, _ = call("/auth/login", credentials(alias), before["csrfToken"])
    check(status == 204, f"{alias}: synthetic login HTTP {status}; no credential reset attempted")
    return call

def logout(call):
    after = session(call, True)
    status, _ = call("/logout", {}, after["csrfToken"])
    check(status == 204, "Logout failed")
    session(call, False)

def verify_push_hold():
    guest = client(False)
    path = "/tenants/demo/push/subscription"
    expect_status(guest, "/push/session", 403, "Anonymous push receiver verification")
    expect_status(guest, path, 403, "Anonymous push preference")
    credentials = {"email": f"qa-push-hold-{secrets.token_hex(6)}@taskservice-demo.invalid",
                   "password": secrets.token_urlsafe(27)}
    state = session(guest, False)
    status, _ = guest("/auth/register", credentials, state["csrfToken"])
    check(status == 204, f"Customer fixture registration HTTP {status}")
    status, _ = guest("/auth/login", credentials, state["csrfToken"])
    check(status == 204, f"Customer fixture sign-in HTTP {status}")
    try:
        state = session(guest, True)
        preference = expect_status(guest, path, 200, "Customer push preference")
        check(preference == {"available": False}, "Synthetic demo must hold external push")
        expect_status(guest, "/push/session", 403, "Receiver proof requires an active subscription")
        status, _ = guest(path, {}, state["csrfToken"])
        check(status == 403, f"Synthetic push enrollment must be held, HTTP {status}")
    finally:
        logout(guest)
    print("DEMO_CUSTOMER_PUSH_HOLD=verified", flush=True)


def main():
    check(os.geteuid() == 0, "Host-local execution required")
    guest = client(False)
    session(guest, False)
    expect_status(guest, "/platform/overview", 403, "Anonymous platform access")
    expect_status(guest, "/tenants/demo/inspection-schedules", 403, "Anonymous inspection access")
    call = login("platform")
    try:
        session(call, True)
        expect_status(call, "/platform/overview", 200, "Platform overview")
        for tenant in ("demo", "demo-validation"):
            features = expect_status(call, f"/platform/companies/{tenant}/features", 200, "Feature policy")
            feature = next(x for x in features["items"] if x["key"] == "electrical.inspections")
            check(feature["defaultEnabled"] is False and feature["effective"] is False,
                  "Inspection must remain opt-in and disabled for this read-only QA")
        print("PLATFORM_MFA_AND_DEFAULT_OFF=passed", flush=True)
    finally:
        logout(call)
    sample = None
    for alias, tenant in ROLE_TENANTS.items():
        call = login(alias)
        try:
            session(call, True)
            base = f"/tenants/{tenant}"
            expect_status(call, "/platform/overview", 403, alias + " platform denied")
            rows = expect_status(call, base + "/requests?view=staff", 200, alias + " own requests")
            if alias == "company":
                sample = rows["items"][0]["id"] if rows["items"] else None
            expect_status(call, base + "/inspection-instruments", 404, alias + " disabled instruments")
            expect_status(call, base + "/inspection-schedules", 403 if alias == "technician" else 404, alias + " schedules")
            expect_status(call, base + "/inspection-qualifications", 404 if alias in ("company", "other") else 403, alias + " qualifications")
            foreign = "demo-validation" if tenant == "demo" else "demo"
            expect_status(call, f"/tenants/{foreign}/inspection-instruments", 403, alias + " foreign tenant")
            if alias == "other" and sample:
                expect_status(call, f"/tenants/demo/requests/{sample}", 404, "Foreign request")
                expect_status(call, f"/tenants/demo/requests/{sample}/inspection-publication", 404, "Foreign publication")
            print(f"ROLE_{alias.upper()}=passed", flush=True)
        finally:
            logout(call)
    print("FOREIGN_RECORD_TEST=" + ("passed" if sample else "skipped_no_sample"), flush=True)
    print("AUTHENTICATED_DEMO_SMOKE=passed; feature remains disabled; no business writes", flush=True)

if __name__ == "__main__":
    main()
    if sys.argv[1:] == ["--verify-push-hold"]:
        verify_push_hold()
