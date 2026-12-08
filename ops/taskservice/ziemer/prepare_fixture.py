"""Provision and verify the dedicated synthetic presentation fixture on the authorized host."""
from contextlib import ExitStack
from datetime import datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from uuid import UUID
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
REVISION = "084ee85aaaf37a9461161793839f70975c40ee9b"
TITLE = "Wiederkehrende Prüfung der Unterverteilung EG · DEMO"
COMPANY = "Elektroservice Rhein-Main · ZIEMER-DEMO"
MESSAGE = "Die Prüfung der Unterverteilung ist abgeschlossen. Das Protokoll liegt im Kundenkonto."
OWNER_FILE = Path("/opt/taskservice/demo-private/ziemer-v40-presentation.json")

spec = importlib.util.spec_from_file_location("hosted", ROOT / "v32-hosted-inspection.py")
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)
credentials = {}


def verify_private(path, directory=False):
    st = path.lstat()
    assert (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode)
    assert st.st_uid == 0 and not st.st_mode & 0o077


def verify_ready(owner, admin, tech, reviewer, recipient, slug, path):
    assert re.fullmatch(r"qa-inspection-[a-f0-9]{10}", slug)
    request = str(UUID(path.rsplit("/", 1)[-1]))
    assert path == f"/tenants/{slug}/requests/{request}"
    assert recipient.call(path)["state"] == "completed"
    assert tech.call(path)["state"] == "completed"
    assert admin.call(path)["state"] == "completed"
    assert reviewer.call(path + "/inspection")["protocols"]
    assert recipient.call(path + "/inspection-publication/versions/5/pdf", binary=True).startswith(b"%PDF-")
    assert hosted.Session().call("/session")["mailEnabled"] is False
    assert recipient.call(f"/tenants/{slug}/push/subscription") == {"available": False}
    push = f"/tenants/{slug}/push/subscription"
    recipient.call(push, 403, {})
    owner.call("/platform/overview")
    print("PRESENTATION_FIXTURE=" + slug, flush=True)
    print("PRESENTATION_CASE=" + request, flush=True)
    print("PRESENTATION_ROLE_ACCESS_AND_HELD_DELIVERY=verified", flush=True)


def prepare(owner, admin, tech, reviewer, recipient, slug, path):
    assert not OWNER_FILE.exists()
    assert set(credentials) == {"company", "technician", "reviewer", "customer-account"}
    # Leave an approved recipient copy available after the fixture's revocation check.
    publication = path + "/inspection-publication"
    admin.call(publication + "/commands", 200,
               {"action": "publish", "revision": 5, "reason": "Fiktive ZIEMER-Vorführung", "attested": True}, 3)
    assert recipient.call(publication + "/versions/5/pdf", binary=True).startswith(b"%PDF-")
    api = f"/tenants/{slug}"
    # A second open job keeps the dispatch and technician views useful for the presenter.
    category = next(row for row in recipient.call(api + "/catalog") if row["id"] == "fault")
    sample = recipient.call(api + "/requests", 201, {
        "title": "Störung der Flurbeleuchtung · DEMO", "description": "Drei Leuchten im 1. OG bleiben dunkel.",
        "email": credentials["customer-account"]["email"], "name": "Klara Muster · DEMO",
        "phone": "0000000000", "category": category["id"], "formVersion": category["formVersion"],
    })["id"]
    job = api + "/requests/" + sample
    admin.call(job + "/commands", 200, {"action": "triage"}, admin.call(job)["revision"])
    member = next(m for m in admin.call(api + "/team")["members"] if m["name"] == "technician")
    zone = ZoneInfo("Europe/Berlin")
    slot = (datetime.now(zone) + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
    opening = {"restrictHours": True, "hours": [
        {"day": day, "start": "08:00", "end": "17:00"} for day in {slot.isoweekday(), (slot - timedelta(days=1)).isoweekday()}],
        "absences": []}
    current = admin.call(api + "/dispatch/working-time/" + member["id"])
    admin.call(api + "/dispatch/working-time/" + member["id"], 200, opening, current["revision"])
    admin.call(job + "/commands", 200,
               {"action": "assign", "technicianId": member["id"], "startsAtLocal": slot.strftime("%Y-%m-%dT%H:%M"),
                "endsAtLocal": (slot + timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M")}, admin.call(job)["revision"])
    assert tech.call(job)["state"] == "scheduled"
    data = {"revision": REVISION, "slug": slug, "path": path, "users": credentials}
    pending = OWNER_FILE.with_suffix(".pending")
    with pending.open("x") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    try:
        verify_ready(owner, admin, tech, reviewer, recipient, slug, path)
        os.replace(pending, OWNER_FILE)
    finally:
        pending.unlink(missing_ok=True)


def remember(identity):
    email = identity["email"]
    tag = email.rpartition("@")[0].rsplit("-", 1)[-1]
    destinations = {"admin": "company", "technician": "technician", "reviewer": "reviewer", "recipient": "customer-account"}
    if tag in destinations:
        credentials[destinations[tag]] = identity


def seed():
    path = ROOT / "v32-hosted-inspection.py"
    source = path.read_text()

    def change(old, new):
        nonlocal source
        assert source.count(old) == 1, "The approved hosted fixture interface changed"
        source = source.replace(old, new)

    change('"Isolated inspection QA " + slug[-10:]', repr(COMPANY))
    change('"Synthetic periodic inspection", with_photo=', repr(TITLE) + ', with_photo=')
    change('"description": "Hosted synthetic inspection fixture"', '"description": "Wiederholungsprüfung im Technikraum. Vorführdaten."')
    change('name="Synthetic customer"', 'name="Klara Muster · DEMO"')
    change('"body": "Synthetic appointment and work confirmed"', '"body": ' + repr(MESSAGE))
    change('"label": "Synthetic quantity"', '"label": "Schutzleiterwiderstand · DEMO"')
    change('"value": 1.25, "unit": "V"', '"value": 1.25, "unit": "Ω"')
    change('                session.sign_in(credentials)\n                stack.callback(session.close)',
           '                session.sign_in(credentials)\n                stack.callback(session.close)\n                remember(credentials)')
    change('                verify_company_lifecycle(owner, admin, recipient, company, api, slug, path)',
           '                verify_company_lifecycle(owner, admin, recipient, company, api, slug, path)\n            prepare(owner, admin, tech, reviewer, recipient, slug, path)')
    change('            if created:\n                revision', '            if created and not OWNER_FILE.exists():\n                revision')
    sys.argv = [str(path), "--revision", REVISION, "--document-queues", "--asset-passport", "--service-journey",
                "--assigned-slot-review", "--work-evidence", "--working-time", "--customer-contact"]
    exec(compile(source, str(path), "exec"), {"__name__": "__main__", "__file__": str(path),
        "prepare": prepare, "remember": remember, "OWNER_FILE": OWNER_FILE})


def main():
    assert os.geteuid() == 0
    hosted.verify_host(REVISION)
    verify_private(OWNER_FILE.parent, directory=True)
    if not OWNER_FILE.exists():
        seed()
        return
    verify_private(OWNER_FILE)
    info = json.loads(OWNER_FILE.read_text())
    assert info["revision"] == REVISION
    with ExitStack() as stack:
        def login(identity):
            session = hosted.Session(identity["workforce"]).sign_in(identity)
            stack.callback(session.close)
            return session
        time.sleep(30 - time.time() % 30 + .35)
        owner = login(hosted.smoke.credentials("platform"))
        users = info["users"]
        verify_ready(owner, *(login(users[role]) for role in ("company", "technician", "reviewer", "customer-account")),
              info["slug"], info["path"])


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("PRESENTATION_HOST_ERROR=" + type(error).__name__, file=sys.stderr, flush=True)
        if isinstance(error, RuntimeError) and re.fullmatch(r"(?:/[^\s]+: HTTP \d+, expected \d+|[A-Za-z0-9 -]+)", str(error)):
            print(str(error), file=sys.stderr, flush=True)
        raise SystemExit(1) from None
