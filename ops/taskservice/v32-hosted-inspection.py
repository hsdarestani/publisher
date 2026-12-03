"""Run inspection acceptance through the public synthetic demo and retire its dedicated tenant."""
import argparse
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from http.cookiejar import CookieJar
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
import secrets
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, Request
from uuid import uuid4
from zoneinfo import ZoneInfo

spec = importlib.util.spec_from_file_location("smoke", Path(__file__).with_name("v32-authenticated-smoke.py"))
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)
ORIGIN = smoke.ORIGIN
COMPOSE = ("docker", "compose", "-p", "taskservice", "-f", "compose.yaml", "-f", "compose-lowmem.experimental.yaml")
REVISION = "74f5a72b53fcb9fdb00a4e9ecef05db502494d09"


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


class Session:
    def __init__(self, workforce=False):
        self.workforce = workforce
        self.http = build_opener(HTTPCookieProcessor(CookieJar()), smoke.StopRedirect())

    def call(self, path, status=200, body=None, rev=None, binary=False, invoice_name=None):
        headers = {"Accept": "application/json", "User-Agent": "curl/8.0.1"}
        if self.workforce:
            headers["X-TaskService-Session"] = "workforce"
        if body is not None:
            token = self.call("/session")["csrfToken"]
            headers.update({"Origin": ORIGIN, "X-CSRF-Token": token, "Content-Type": "application/json",
                            "Idempotency-Key": str(uuid4())})
        if rev is not None:
            headers["If-Match"] = f'"r{rev}"'
        if invoice_name:
            check(isinstance(body, bytes), "Expected raw invoice bytes")
            headers.update({"Content-Type": "application/xml", "X-Invoice-Name": invoice_name})
        payload = body if invoice_name or body is None else json.dumps(body).encode()
        request = Request(ORIGIN + "/api/v1" + path, payload, headers)
        try:
            with self.http.open(request, timeout=15) as result:
                actual, data = result.status, result.read(2_000_000)
        except HTTPError as error:
            actual, data = error.code, b""
        check(actual == status, f"{path}: HTTP {actual}, expected {status}")
        return data if binary else json.loads(data) if data else None

    def sign_in(self, identity):
        self.call("/auth/login", 204, identity)
        check(self.call("/session")["signedIn"], "Expected an authenticated native session")
        return self

    def close(self):
        self.call("/logout", 204, {})
        check(not self.call("/session")["signedIn"], "Session revocation failed")


def verify_host(revision):
    expected = {"demo": True, "native": True, "mailEnabled": False, "signedIn": False}
    session = Session().call("/session")
    check(all(session.get(key) == value for key, value in expected.items()), "Synthetic native demo with held mail required")
    for role in ("api", "worker"):
        label = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
        running = subprocess.check_output(("docker", "inspect", "-f", label, f"taskservice-{role}-1"), text=True)
        check(running.strip() == revision, "Unexpected hosted revision")
    subprocess.run(("docker", "exec", "taskservice-api-1", "sh", "-ec",
                    'test "$Demo__Enabled" = true && test "$Identity__Mode" = native && '
                    'test "$Identity__DemoPasswordOnly" = true && test "$Mail__DeliveryMode" = disabled'),
                   check=True, timeout=10)


def fixture_capacity():
    cg = Path("/sys/fs/cgroup/taskservice.slice")
    mib = 1024**2

    def available():
        return int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                        if line.startswith("MemAvailable:"))) * 1024

    def headroom():
        return int((cg / "memory.max").read_text()) - int((cg / "memory.current").read_text())

    memory = available()
    free = headroom()
    stats = dict(line.split() for line in (cg / "memory.stat").read_text().splitlines())
    reclaim = min(224 * mib, 208 * mib - free)
    if free < 192 * mib and memory >= 384 * mib and int(stats["file"]) >= reclaim + 32 * mib:
        # Keep the existing hard caps and reclaim only from the isolated demo slice.
        try:
            subprocess.run(("bash", "-c", 'printf "%s swappiness=0\n" "$2" > "$1/memory.reclaim"',
                            "fixture-capacity", str(cg), str(reclaim)),
                           capture_output=True, timeout=12)
        except subprocess.TimeoutExpired:
            pass
        memory, free = available(), headroom()
    print(f"Fixture memory available={memory // mib} MiB, slice headroom={free // mib} MiB", flush=True)
    check(memory >= 384 * mib and free >= 192 * mib, "Fixture provisioning capacity gate")


def provision_staff(slug, role, name):
    check(slug.startswith("qa-inspection-"), "Fixture slug required")
    fixture_capacity()
    identity = {"email": f"{slug}-{name}@taskservice-demo.invalid", "password": secrets.token_urlsafe(27), "workforce": True}
    command = {"action": "provision", "role": role, "tenant": slug, "name": name,
               "email": identity["email"], "password": identity["password"], "totpSecretHex": secrets.token_hex(20)}
    result = subprocess.run((*COMPOSE, "run", "--rm", "--no-deps", "--pull", "never", "-T",
                             "-e", "DataProtection__KeyDirectory=/var/lib/taskservice/keys",
                             "-v", "taskservice_keys:/var/lib/taskservice/keys", "migrate", "native-account"),
                            input=json.dumps(command), text=True, capture_output=True, timeout=45)
    diagnostic = re.search(r"Account operation stopped \(([A-Za-z][A-Za-z0-9_]{0,80})\)", result.stderr)
    detail = diagnostic.group(1) if diagnostic else "compose or command startup"
    check(result.returncode == 0, f"Synthetic {name} provisioning failed (status {result.returncode}, {detail})")
    return identity


def verify_inspections(api, admin, tech, reviewer, recipient, unrelated, staff, email, slug,
                       document_queues=False, asset_passport=False):
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    def request(title):
        result = recipient.call(api + "/requests", 201, {"title": title, "description": "Hosted synthetic inspection fixture", "email": email})
        path = api + "/requests/" + result["id"]
        for body in ({"action": "triage"}, {"action": "assign", "technicianId": staff["technician"]["id"]}):
            rev = admin.call(path)["revision"]
            admin.call(path + "/commands", 200, body, rev)
        return path, result["id"]

    def queue(session, kind, request_path, expected):
        if document_queues:
            rows = session.call(api + "/requests?view=staff&queue=" + kind)["items"]
            check(any(row["id"] == request_path.rsplit("/", 1)[-1] for row in rows) == expected,
                  f"Unexpected queue membership for {kind}")

    path, source = request("Synthetic periodic inspection")
    parent = None
    building = None
    for kind in ("customer", "building", "asset"):
        parent = admin.call(api + "/register", 201,
                            {"kind": kind, "parentId": parent, "label": "Synthetic " + kind, "reference": "HOST-QA", "details": ""}, 0)["id"]
        if kind == "building":
            building = parent
    asset = parent
    passport = f"{api}/register/assets/{asset}/passport"
    if asset_passport:
        tech.call(passport, 404)
    tool = admin.call(api + "/inspection-instruments", 201, {
        "name": "Synthetic QA meter", "serial": "HOST-METER-01", "certificateReference": "HOST-CAL-01",
        "calibratedOn": str(today - timedelta(days=30)), "validUntil": str(today + timedelta(days=60)), "active": True,
    }, 0)
    for name in ("technician", "reviewer"):
        admin.call(api + "/inspection-qualifications", 201, {
            "memberId": staff[name]["id"], "title": "Synthetic qualification", "evidenceReference": "HOST-QUAL-01",
            "validFrom": str(today - timedelta(days=30)), "validUntil": str(today + timedelta(days=60)),
            "scopes": ["periodic", "repair"], "mayInspect": name == "technician", "mayReview": name == "reviewer", "active": True,
        }, 0)

    def inspect(request_path, template, failed):
        resource = request_path + "/inspection"
        commands = resource + "/commands"
        admin.call(commands, 201, {"action": "create", "assetId": asset, "template": template}, 0)
        tech.call(commands, 200, {"action": "submit", "registeredInstrument": {
            "id": tool["id"], "revision": 1, "measuredOn": str(today - timedelta(days=1)),
        }, "evidence": {"basis": "Synthetic fixture", "instrument": "Synthetic QA meter", "instrumentId": "HOST-METER-01",
                        "notes": "Synthetic observations", "assessment": "fail" if failed else "pass",
                        "defects": "Synthetic defect" if failed else "", "measurements": [
                            {"label": "Synthetic quantity", "value": 1.25, "unit": "V", "note": "Synthetic note"}]}}, 1)
        queue(reviewer, "inspection-review", request_path, True)
        reviewer.call(commands, 200, {"action": "approve", "reason": "Synthetic independent review", "attested": True}, 2)
        queue(reviewer, "inspection-review", request_path, False)
        queue(admin, "inspection-publication", request_path, True)
        return resource, commands

    resource, commands = inspect(path, "periodic", True)
    if asset_passport:
        saved = tech.call(passport)
        check(saved == {"id": asset, "label": "Synthetic asset", "reference": "HOST-QA", "details": "", "revision": 1},
              "Assigned passport returned unexpected data")
        recipient.call(passport, 404)
        tech.call(passport.replace(f"/tenants/{slug}/", "/tenants/demo/"), 404)
        admin.call(api + "/register", 200, {"id": asset, "kind": "asset", "parentId": building,
                                            "label": "Synthetic asset revised", "reference": "HOST-QA",
                                            "details": "Synthetic asset record"}, 1)
        changed = tech.call(passport)
        check(changed["id"] == asset and changed["revision"] == 2 and changed["label"] == "Synthetic asset revised",
              "Asset edit changed the canonical passport or did not publish the new revision")
        print("LIVE_ASSIGNED_ASSET_PASSPORT=verified", flush=True)
    protocol = resource + "/protocols/3/pdf"
    internal = tech.call(protocol, binary=True)
    check(internal.startswith(b"%PDF-") and hashlib.sha256(internal).hexdigest() ==
          tech.call(resource)["protocols"][0]["sha256"], "Internal PDF failed checksum or format")
    if document_queues:
        recipient.call(api + "/requests?view=staff&queue=inspection-review", 403)
        tech.call(api + "/requests?view=staff&queue=inspection-publication", 403)
        reviewer.call(api + "/requests?view=staff&queue=inspection-publication", 404)
        reviewer.call("/tenants/demo/requests?view=staff&queue=inspection-review", 403)
    recipient.call(resource, 404)
    recipient.call(protocol, 404)
    reviewer.call(resource.replace(f"/tenants/{slug}/", "/tenants/demo/"), 404)
    publication = path + "/inspection-publication"
    first = publication + "/versions/3/pdf"
    recipient.call(first, 404)
    admin.call(publication + "/commands", 200, {"action": "publish", "revision": 3, "reason": "Synthetic publication", "attested": True}, 0)
    queue(admin, "inspection-publication", path, False)
    check(recipient.call(first, binary=True) == admin.call(first, binary=True), "Customer PDF differs from staff preview")
    check(recipient.call(first, binary=True) != internal, "Customer PDF equals the internal protocol")
    unrelated.call(first, 404)
    tech.call(commands, 200, {"action": "record_correction", "correction": "Synthetic correction"}, 3)
    queue(reviewer, "inspection-review", path, True)
    reviewer.call(commands, 200, {"action": "review_correction", "reason": "Synthetic independent correction review", "attested": True}, 4)
    queue(reviewer, "inspection-review", path, False)
    queue(admin, "inspection-publication", path, True)
    latest = publication + "/versions/5/pdf"
    admin.call(publication + "/commands", 200, {"action": "publish", "revision": 5, "reason": "Synthetic replacement", "attested": True}, 1)
    recipient.call(first, 404)
    check(recipient.call(latest, binary=True) == admin.call(latest, binary=True), "Replacement differs from staff preview")
    admin.call(publication + "/commands", 200, {"action": "revoke", "revision": 5, "reason": "Synthetic revocation"}, 2)
    queue(admin, "inspection-publication", path, False)
    recipient.call(latest, 404)
    check(tech.call(protocol, binary=True) == internal, "Internal archive changed after correction")
    schedules = api + "/inspection-schedules"
    schedule = schedules + "/commands"
    due = today - timedelta(days=3) if document_queues else today
    opened = admin.call(schedule, 201, {"action": "create", "sourceRequestId": source, "kind": "reinspection",
                                      "dueOn": str(due), "intervalMonths": 0, "note": "Synthetic reinspection"}, 0)
    if document_queues:
        overdue = reviewer.call(schedules + "?status=overdue")
        check(any(item["schedule"]["id"] == opened["id"] for item in overdue["items"]),
              "Overdue reinspection is missing")
    repair, repair_id = request("Synthetic clean reinspection")
    inspect(repair, "repair", False)
    completed = admin.call(schedule, 200, {"id": opened["id"], "action": "complete",
                                         "completedRequestId": repair_id, "note": "Synthetic reinspection closed"}, 1)
    check(completed["status"] == "closed", "Reinspection schedule is not closed")
    if document_queues:
        overdue = reviewer.call(schedules + "?status=overdue")
        check(not any(item["schedule"]["id"] == opened["id"] for item in overdue["items"]),
              "Closed reinspection remains overdue")
        recurring = admin.call(schedule, 201, {"action": "create", "sourceRequestId": repair_id, "kind": "periodic",
                                               "dueOn": str(today + timedelta(days=15)), "intervalMonths": 6,
                                               "note": "Synthetic periodic schedule"}, 0)
        periodic, periodic_id = request("Synthetic periodic schedule completion")
        inspect(periodic, "periodic", False)
        completion = {"id": recurring["id"], "action": "complete", "completedRequestId": periodic_id,
                      "note": "Synthetic periodic schedule advanced"}
        advanced = admin.call(schedule, 200, completion, 1)
        check(advanced["status"] == "open" and advanced["completedRequestId"] == periodic_id and
              date.fromisoformat(advanced["dueOn"]) > date.fromisoformat(recurring["dueOn"]),
              "Periodic completion did not advance the schedule")
        admin.call(schedule, 422, completion, 2)
        history = reviewer.call(f'{schedules}/{recurring["id"]}/history')["items"]
        check(sorted(item["revision"] for item in history) == [1, 2], "Periodic schedule history is incomplete")
        print("LIVE_INSPECTION_SCHEDULES=verified", flush=True)

        report_path, _ = request("Synthetic report publication queue")
        slot = datetime.now(timezone.utc) + timedelta(days=1)
        admin.call(report_path + "/commands", 200, {
            "action": "schedule", "startsAt": slot.isoformat(), "endsAt": (slot + timedelta(minutes=30)).isoformat(),
        }, admin.call(report_path)["revision"])
        tech.call(report_path + "/commands", 200, {"action": "start"}, tech.call(report_path)["revision"])
        report = report_path + "/report"
        tech.call(report + "/commands", 200, {"action": "submit", "result": "Synthetic queue report",
                                             "activities": [{"description": "Synthetic service", "minutes": 15}]}, 0)
        queue(admin, "report-publication", report_path, False)
        reviewer.call(report + "/commands", 200, {"action": "approve", "version": 1}, 1)
        wait_for(lambda: admin.call(report)["pdfReady"], "Report PDF did not reach ready state")
        queue(admin, "report-publication", report_path, True)
        admin.call(report + "/commands", 200, {"action": "publish", "version": 1}, 2)
        queue(admin, "report-publication", report_path, False)

        invoice_path, _ = request("Synthetic invoice publication queue")
        invoices = invoice_path + "/invoices"
        xml = b'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"><Synthetic>1</Synthetic></Invoice>'
        invoice_id = tech.call(invoices + "/upload", 201, xml, 0, invoice_name="synthetic.xml")["id"]
        queue(admin, "invoice-publication", invoice_path, False)
        wait_for(lambda: any(item["id"] == invoice_id and item["scanStatus"] == "clean"
                             for item in reviewer.call(invoices)["items"]), "Invoice scanner did not return a clean verdict")
        commands = f"{invoices}/{invoice_id}/commands"
        reviewer.call(commands, 200, {"action": "approve", "version": 1}, 1)
        queue(admin, "invoice-publication", invoice_path, True)
        admin.call(commands, 200, {"action": "publish", "version": 1}, 2)
        queue(admin, "invoice-publication", invoice_path, False)
        print("LIVE_DOCUMENT_QUEUES=verified", flush=True)


def wait_for(predicate, label):
    until = time.monotonic() + 40
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(2)
    raise RuntimeError(label)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default=REVISION)
    parser.add_argument("--document-queues", action="store_true")
    parser.add_argument("--asset-passport", action="store_true")
    args = parser.parse_args()
    check(re.fullmatch(r"[a-f0-9]{40}", args.revision), "An exact application revision is required")
    check(os.geteuid() == 0, "Host-local execution required")
    verify_host(args.revision)
    if args.document_queues:
        # The preceding fixture has already used the enrolled platform operator in this TOTP period.
        time.sleep(30 - time.time() % 30 + .25)
    owner = Session(True).sign_in(smoke.credentials("platform"))
    slug = "qa-inspection-" + secrets.token_hex(5)
    company = "/platform/companies/" + slug
    api = "/tenants/" + slug
    created = False
    try:
        for existing in ("demo", "demo-validation"):
            features = owner.call("/platform/companies/" + existing + "/features")["items"]
            check(not next(feature for feature in features if feature["key"] == "electrical.inspections")["effective"],
                  "Shared demo inspection controls must be off")
        owner.call("/platform/companies", 201, {"slug": slug, "name": "Isolated inspection QA " + slug[-10:], "accent": "#154a7b"}, 0)
        created = True
        print("INSPECTION_FIXTURE=" + slug, flush=True)
        owner.call(company + "/commands", 200, {"action": "features", "features": [
            {"key": "assets.register", "state": "enabled"}, {"key": "electrical.inspections", "state": "enabled"},
        ]}, 1)
        with ExitStack() as stack:
            def login(session, credentials):
                session.sign_in(credentials)
                stack.callback(session.close)
                return session

            admin = login(Session(True), provision_staff(slug, "admin", "admin"))
            tech = login(Session(True), provision_staff(slug, "technician", "technician"))
            reviewer = login(Session(True), provision_staff(slug, "dispatcher", "reviewer"))
            staff = {member["name"]: member for member in admin.call(api + "/team")["members"]}
            grants = {"admin": ["report.publish"], "reviewer": ["report.approve"]}
            if args.document_queues:
                grants["admin"].append("invoice.publish")
                grants["reviewer"].append("invoice.approve")
                grants["technician"] = ["invoice.upload"]
            for name, permissions in grants.items():
                member = staff[name]
                admin.call(f'{api}/team/members/{member["id"]}/commands', 200,
                           {"active": True, "permissions": permissions}, member["revision"])

            def customer(name):
                browser = Session()
                email = f"{slug}-{name}@taskservice-demo.invalid"
                password = secrets.token_urlsafe(27)
                browser.call("/auth/register", 204, {"email": email, "password": password})
                return login(browser, {"email": email, "password": password, "workforce": False}), email

            recipient, email = customer("recipient")
            unrelated, _ = customer("unrelated")
            verify_inspections(api, admin, tech, reviewer, recipient, unrelated, staff, email, slug,
                               args.document_queues, args.asset_passport)
        print("HOSTED_INSPECTION=passed", flush=True)
    finally:
        try:
            if created:
                revision = owner.call(company + "/features")["revision"]
                owner.call(company + "/commands", 200,
                           {"action": "deactivate", "reason": "Isolated synthetic acceptance finished"}, revision)
                Session().call(api + "/catalog", 404)
                print("INSPECTION_FIXTURE=deactivated", flush=True)
        finally:
            owner.close()


if __name__ == "__main__":
    main()
