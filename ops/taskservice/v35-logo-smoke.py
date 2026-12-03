"""Verify branding, readiness and initial invitations on the synthetic demo."""
from base64 import b64decode
import importlib.util
import os
from pathlib import Path
import secrets
import sys
import time

spec = importlib.util.spec_from_file_location("inspection_fixture", Path(__file__).with_name("v32-hosted-inspection.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
ICON = "iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAYAAABWKLW/AAAAFUlEQVR4nGMUCZj9nwEKmBiQAAoHAEfNAgSbCjArAAAAAElFTkSuQmCC"


def verify_initial_invitation(operator, public, company, slug):
    setup = company + "/setup"
    initial = {"name": "Synthetic initial administrator", "email": f"{slug}@taskservice-demo.invalid"}
    fixture.check(operator.call(setup) == {"state": "missing", "pendingId": None}, "Fresh setup should be missing")
    issued = operator.call(setup, 201, initial)["id"]
    fixture.check(operator.call(setup) == {"state": "pending", "pendingId": issued}, "Initial invitation was not pending")
    revoke = f"{setup}/{issued}/revoke"
    public.call(revoke, 403, {})
    operator.call(revoke, 204, {})
    fixture.check(operator.call(setup) == {"state": "missing", "pendingId": None}, "Invitation did not clear")
    replacement = operator.call(setup, 201, initial)["id"]
    fixture.check(replacement != issued, "Replacement reused an old invitation")
    operator.call(revoke, 204, {})
    fixture.check(operator.call(setup) == {"state": "pending", "pendingId": replacement}, "Replay changed the replacement")
    operator.call(f"{setup}/{replacement}/revoke", 204, {})
    fixture.check(operator.call(setup) == {"state": "missing", "pendingId": None}, "Replacement did not clear")
    print("LIVE_INITIAL_INVITATION_RECOVERY=verified", flush=True)


def main():
    fixture.check(os.geteuid() == 0, "Host-local execution required")
    state = fixture.Session().call("/session")
    fixture.check(state["demo"] and state["native"] and not state["mailEnabled"], "Expected synthetic native demo")
    # The preceding provider smoke used the same enrolled platform operator.
    time.sleep(30 - time.time() % 30 + .25)
    operator = fixture.Session(True).sign_in(fixture.smoke.credentials("platform"))
    slug = "qa-brand-" + secrets.token_hex(5)
    company = "/platform/companies/" + slug
    tenant = "/tenants/" + slug
    public = fixture.Session()
    created = False
    try:
        if "--system-status" in sys.argv[1:]:
            public.call("/platform/system-status", 403)
            status = operator.call("/platform/system-status")
            fixture.check(status.pop("checkedAt", None), "System status needs a check time")
            fixture.check(status == {"readiness": "ready", "blockedAt": None, "enforced": True, "demo": True,
                                     "mailHeld": True, "pushHeld": True}, "Unexpected sanitized system status")
            print("LIVE_PLATFORM_SYSTEM_STATUS=verified", flush=True)
        operator.call("/platform/companies", 201, {"slug": slug, "name": "Synthetic logo review " + slug[-10:],
                                                     "accent": "#154a7b"}, 0)
        created = True
        matches = operator.call("/platform/overview?q=" + slug + "&lifecycle=active")["items"]
        fixture.check([item["slug"] for item in matches] == [slug], "Platform search did not return the exact fixture")
        public.call(company + "/logo", 403, {"action": "publish", "content": ICON}, 1)
        operator.call(company + "/logo", 422, {"action": "publish", "content": "invalid"}, 1)
        saved = operator.call(company + "/logo", 200, {"action": "publish", "content": ICON}, 1)
        version = saved["logoVersion"]
        photo = "/brand/logo/" + str(version)
        fixture.check(public.call(tenant)["logoVersion"] == version, "Logo metadata was not published")
        fixture.check(public.call(tenant + photo, binary=True) == b64decode(ICON), "Published logo checksum changed")
        public.call("/tenants/demo" + photo, 404)
        removed = operator.call(company + "/logo", 200, {"action": "remove"}, saved["revision"])
        fixture.check(removed.get("logoVersion") is None, "Logo version was not cleared")
        public.call(tenant + photo, 404)
        print("LIVE_PLATFORM_SEARCH_AND_TENANT_LOGO=verified", flush=True)
        if "--initial-invite-recovery" in sys.argv[1:]:
            verify_initial_invitation(operator, public, company, slug)
    finally:
        try:
            if created:
                revision = operator.call(company + "/features")["revision"]
                operator.call(company + "/commands", 200,
                              {"action": "deactivate", "reason": "Synthetic logo smoke completed"}, revision)
                public.call(tenant, 404)
                print("LOGO_FIXTURE=deactivated", flush=True)
        finally:
            operator.close()


if __name__ == "__main__":
    main()
