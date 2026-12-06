"""Run inspection acceptance through the public synthetic demo and retire its dedicated tenant."""
import argparse
from base64 import b64decode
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
FIXTURE_PHOTO = "iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAYAAABWKLW/AAAAFUlEQVR4nGMUCZj9nwEKmBiQAAoHAEfNAgSbCjArAAAAAElFTkSuQmCC"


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
                       document_queues=False, asset_passport=False, service_journey=False, slot_review=False, work_evidence=False,
                       working_time=False, customer_contact=False):
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    def request(title, with_photo=False, assign=True):
        body = {"title": title, "description": "Hosted synthetic inspection fixture", "email": email}
        if with_photo or slot_review:
            category = next(row for row in recipient.call(api + "/catalog") if row["id"] == "inspection")
            body.update(category=category["id"], formVersion=category["formVersion"], name="Synthetic customer",
                        phone="0000000000")
            if with_photo:
                body["photos"] = [{"mime": "image/png", "content": FIXTURE_PHOTO}]
            if slot_review:
                check(category["form"]["instructions"] == "Synthetic entry instructions",
                      "Configured company form did not reach the customer catalog")
                if with_photo:
                    recipient.call(api + "/requests", 422, body)
                body["answers"] = {"entry": "Synthetic access instructions"}
        result = recipient.call(api + "/requests", 201, body)
        path = api + "/requests/" + result["id"]
        if customer_contact and with_photo:
            revision = recipient.call(path)["revision"]
            correction = {"phone": "0000000001"}
            endpoint = path + "/contact-correction"
            unrelated.call(endpoint, 404, correction, revision)
            admin.call(endpoint, 403, correction, revision)
            recipient.call(endpoint, 200, correction, revision)
            staff_view = admin.call(path)
            check(staff_view["contactPhone"] == correction["phone"] and staff_view["state"] == "verified",
                  "Corrected contact was missing or changed workflow state")
        steps = [{"action": "triage"}]
        if assign:
            steps.append({"action": "assign", "technicianId": staff["technician"]["id"]})
        for body in steps:
            rev = admin.call(path)["revision"]
            admin.call(path + "/commands", 200, body, rev)
        return path, result["id"]

    def queue(session, kind, request_path, expected):
        if document_queues:
            rows = session.call(api + "/requests?view=staff&queue=" + kind)["items"]
            check(any(row["id"] == request_path.rsplit("/", 1)[-1] for row in rows) == expected,
                  f"Unexpected queue membership for {kind}")

    path, source = request("Synthetic periodic inspection", with_photo=service_journey, assign=not working_time)
    if service_journey:
        def action(session, body):
            return session.call(path + "/commands", 200, body, session.call(path)["revision"])

        technician = staff["technician"]["id"]
        zone = ZoneInfo("Europe/Berlin")
        planned = (datetime.now(zone) + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
        end = planned + timedelta(minutes=30)
        if working_time:
            proposal = api + f"/dispatch/working-time/{technician}"
            absent = {"start": f"{planned:%Y-%m-%d}T09:30", "end": f"{planned:%Y-%m-%d}T10:30"}
            schedule = {"restrictHours": True, "hours": [{"day": planned.isoweekday(), "start": "09:00", "end": "17:00"}],
                        "absences": [absent]}
            admin.call(proposal, 200, schedule, 0)
            tech.call(proposal, 403, schedule, 1)
            own = tech.call(api + "/dispatch/working-time")
            check(own["revision"] == 1 and own["schedule"]["hours"] == schedule["hours"], "Technician cannot read own working hours")
            recipient.call(proposal, 403)
            tech.call(f"/tenants/demo/dispatch/working-time/{technician}", 403)
            revision = admin.call(path)["revision"]
            for start, finish, reason in (("09:45", "10:00", "absence"), ("08:00", "08:30", "outside_hours")):
                date_text = f"{planned:%Y-%m-%d}"
                slot = f"start={date_text}T{start}&end={date_text}T{finish}"
                rows = admin.call(api + f"/dispatch/availability?{slot}&requestId={source}&technicianId={technician}")["items"]
                check(len(rows) == 1 and rows[0]["id"] == technician and rows[0]["unavailable"] == reason,
                      "Proposed assignment did not report the expected working-time conflict")
                admin.call(path + "/commands", 409, {"action": "assign", "technicianId": technician,
                           "startsAtLocal": f"{date_text}T{start}", "endsAtLocal": f"{date_text}T{finish}"}, revision)
                check(admin.call(path)["state"] == "triage", "Rejected assignment changed the request")
        availability = api + f"/dispatch/availability?start={planned:%Y-%m-%dT%H:%M}&end={end:%Y-%m-%dT%H:%M}"
        check(any(row["id"] == technician and not row["booked"] for row in admin.call(availability)["items"]),
              "Assigned technician was not available at the proposed appointment")
        action(admin, {"action": "set_priority", "priority": "urgent"})
        queue(admin, "priority", path, True)
        check(admin.call(path)["priority"] == "urgent" and recipient.call(path)["priority"] is None,
              "Dispatch priority was not scoped to the Company")
        tech.call(api + "/requests?view=staff&queue=priority", 403)
        booking = {"action": "schedule", "startsAtLocal": planned.strftime("%Y-%m-%dT%H:%M"),
                   "endsAtLocal": end.strftime("%Y-%m-%dT%H:%M"), "note": "Synthetic appointment"}
        if working_time:
            booking.update(action="assign", technicianId=technician)
        action(admin, booking)
        if customer_contact:
            current = recipient.call(path)
            check(not current["canCorrectContact"], "Customer correction remains writable after scheduling")
            recipient.call(path + "/contact-correction", 409, {"phone": "0000000002"}, current["revision"])
            check(admin.call(path)["contactPhone"] == "0000000001", "Rejected correction changed stored contact")
            print("LIVE_CUSTOMER_CONTACT_CORRECTION=verified", flush=True)
        check(any(row["id"] == technician and row["booked"] for row in admin.call(availability)["items"]),
              "Booked appointment did not affect availability")
        if slot_review:
            scoped = availability + "&requestId=" + source
            rows = admin.call(scoped)["items"]
            check(len(rows) == 1 and rows[0]["id"] == technician and not rows[0]["booked"],
                  "Contextual slot preview included another technician or counted the same booking")
            tech.call(scoped, 403)
            check(recipient.call(path)["intakeAnswers"] == [{"label": "Site entry", "value": "Synthetic access instructions"}],
                  "Customer form answer was not preserved on the request")
            print("LIVE_ASSIGNED_SLOT_REVIEW=verified", flush=True)
        action(recipient, {"action": "confirm_appointment"})
        confirmed = recipient.call(path)["appointment"]
        check(confirmed["customerConfirmedAt"], "Customer confirmation was not recorded")
        if working_time:
            incompatible = dict(schedule, hours=[])
            admin.call(proposal, 409, incompatible, 1)
            admin.call(path + "/commands", 409, {"action": "schedule", "moveAppointment": True,
                       "startsAtLocal": f"{planned:%Y-%m-%d}T10:00"}, admin.call(path)["revision"])
            check(recipient.call(path)["appointment"]["customerConfirmedAt"] == confirmed["customerConfirmedAt"],
                  "Rejected reschedule discarded the confirmed appointment")
        moved = planned + timedelta(hours=1)
        action(admin, {"action": "schedule", "moveAppointment": True, "startsAtLocal": moved.strftime("%Y-%m-%dT%H:%M")})
        rescheduled = recipient.call(path)["appointment"]
        check(rescheduled["customerConfirmedAt"] is None and rescheduled["startsAt"] != confirmed["startsAt"] and
              rescheduled["customerNote"] == confirmed["customerNote"], "Rescheduling did not reset the customer confirmation")
        action(recipient, {"action": "confirm_appointment"})
        if working_time:
            print("LIVE_WORKING_AVAILABILITY=verified", flush=True)
        action(tech, {"action": "arrival", "arrivalStatus": "arrived"})
        check(recipient.call(path)["appointment"]["arrivalStatus"] == "arrived", "Customer could not see technician arrival")
        action(tech, {"action": "start"})

        photos = tech.call(path)["photos"]
        check(len(photos) == 1, "Request did not receive exactly one evidence photo")
        wait_for(lambda: tech.call(path)["photos"][0]["scanStatus"] == "clean", "Evidence photo was not scan-approved")
        photo = path + "/photos/" + photos[0]["id"]
        check(tech.call(photo, binary=True) == b64decode(FIXTURE_PHOTO), "Technician evidence photo bytes changed")
        unrelated.call(photo, 404)
        if work_evidence:
            attachments = path + "/work-photos"
            original = {"mime": "image/png", "content": FIXTURE_PHOTO}
            recipient.call(attachments, 404, original)
            admin.call(attachments, 403, original)
            work_photo = tech.call(attachments, 201, original)["id"]
            wait_for(lambda: any(item["id"] == work_photo and item["scanStatus"] == "clean"
                                 for item in admin.call(attachments)["items"]), "Private work evidence did not reach clean state")
            work_file = path + "/photos/" + work_photo
            check(tech.call(work_file, binary=True) == b64decode(FIXTURE_PHOTO) == admin.call(work_file, binary=True),
                  "Technician and Company could not read the exact scanned work evidence")
            recipient.call(attachments, 404)
            recipient.call(work_file, 404)
            unrelated.call(work_file, 404)
            check([item["id"] for item in recipient.call(path)["photos"]] == [photos[0]["id"]],
                  "Work evidence appeared in the customer's attachment list")
            tech.call(work_file.replace(f"/tenants/{slug}/", "/tenants/demo/"), 404)
            print("LIVE_PRIVATE_WORK_EVIDENCE=verified", flush=True)
        room = api + "/rooms/customer?requestId=" + source
        message = admin.call(room, 201, {"body": "Synthetic appointment and work confirmed"})
        check(any(item["sequence"] == message["sequence"] for item in recipient.call(room)["items"]),
              "Customer did not receive the durable ticket message")
        unrelated.call(room, 404)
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

        report_path = path
        if not service_journey:
            report_path, _ = request("Synthetic report publication queue")
            slot = datetime.now(timezone.utc) + timedelta(days=1)
            admin.call(report_path + "/commands", 200, {
                "action": "schedule", "startsAt": slot.isoformat(), "endsAt": (slot + timedelta(minutes=30)).isoformat(),
            }, admin.call(report_path)["revision"])
            tech.call(report_path + "/commands", 200, {"action": "start"}, tech.call(report_path)["revision"])
        report = report_path + "/report"
        tech.call(report + "/commands", 200, {"action": "submit", "result": "Synthetic queue report",
                                             "activities": [{"description": "Synthetic service", "minutes": 15}],
                                             "materials": "Synthetic electrical supplies"}, 0)
        queue(admin, "report-publication", report_path, False)
        reviewer.call(report + "/commands", 200, {"action": "approve", "version": 1}, 1)
        wait_for(lambda: admin.call(report)["pdfReady"], "Report PDF did not reach ready state")
        queue(admin, "report-publication", report_path, True)
        report_pdf = report + "/versions/1/pdf"
        if service_journey:
            recipient.call(report_pdf, 404)
            admin.call(path + "/commands", 409, {"action": "complete"}, admin.call(path)["revision"])
        admin.call(report + "/commands", 200, {"action": "publish", "version": 1}, 2)
        queue(admin, "report-publication", report_path, False)
        if service_journey:
            check(recipient.call(report_pdf, binary=True).startswith(b"%PDF-"), "Customer report is not a PDF")
            unrelated.call(report_pdf, 404)

        invoice_path = path if service_journey else request("Synthetic invoice publication queue")[0]
        invoices = invoice_path + "/invoices"
        xml = b'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"><Synthetic>1</Synthetic></Invoice>'
        invoice_id = tech.call(invoices + "/upload", 201, xml, 0, invoice_name="synthetic.xml")["id"]
        queue(admin, "invoice-publication", invoice_path, False)
        wait_for(lambda: any(item["id"] == invoice_id and item["scanStatus"] == "clean"
                             for item in reviewer.call(invoices)["items"]), "Invoice scanner did not return a clean verdict")
        commands = f"{invoices}/{invoice_id}/commands"
        reviewer.call(commands, 200, {"action": "approve", "version": 1}, 1)
        queue(admin, "invoice-publication", invoice_path, True)
        original = f"{invoices}/{invoice_id}/versions/1/download"
        if service_journey:
            recipient.call(original, 404)
        admin.call(commands, 200, {"action": "publish", "version": 1}, 2)
        queue(admin, "invoice-publication", invoice_path, False)
        if service_journey:
            check(recipient.call(original, binary=True) == xml, "Published invoice original changed")
            unrelated.call(original, 404)
            action(admin, {"action": "complete"})
            check(recipient.call(path)["state"] == "completed", "Customer did not see completion")
            queue(admin, "priority", path, False)
            print("LIVE_UNIFIED_SERVICE_JOURNEY=verified", flush=True)
        print("LIVE_DOCUMENT_QUEUES=verified", flush=True)
    return path


def verify_company_lifecycle(owner, admin, recipient, company, api, slug, path):
    public = Session()
    revision = owner.call(company + "/features")["revision"]
    suspended = owner.call(company + "/commands", 200,
                           {"action": "suspend", "reason": "Synthetic lifecycle acceptance"}, revision)
    public.call(api + "/catalog", 404)
    admin.call(path, 404)
    recipient.call(path, 404)
    owner.call(company + "/commands", 200, {"action": "activate", "reason": "Synthetic lifecycle acceptance"},
               suspended["revision"])
    check(recipient.call(path)["state"] == "completed", "Reactivation did not restore retained customer access")
    check(admin.call(path)["priority"] == "urgent", "Reactivation changed retained work data")
    actions = {row["action"] for row in owner.call("/platform/audit")["items"] if row["slug"] == slug}
    check({"provision", "form", "suspend", "activate"}.issubset(actions), "Company lifecycle audit is incomplete")
    print("LIVE_TENANT_CATALOG_AND_LIFECYCLE=verified", flush=True)


def wait_for(predicate, label):
    until = time.monotonic() + 40
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(2)
    raise RuntimeError(label)


def verify_company_room(owner, company, api, admin, tech, recipient):
    room = api + "/rooms/company"
    fixture_message = "Synthetic company dispatch handover"

    def set_policy(change):
        revision = owner.call(company + "/features")["revision"]
        owner.call(company + "/commands", 200, change, revision)

    def feature(state):
        set_policy({"action": "feature", "feature": {"key": "conversations.company", "state": state}})

    def role(state):
        set_policy({"action": "scoped_feature", "scopedFeature": {
            "scope": "role", "role": "technician", "key": "conversations.company", "state": state}})

    check(tech.call(api)["companyRoomAvailable"], "New tenant should allow the existing chat by default")
    receipt = admin.call(room, 201, {"body": fixture_message})
    recipient.call(room, 404)
    tech.call("/tenants/demo/rooms/company", 404)
    role("disabled")
    check(not tech.call(api)["companyRoomAvailable"], "Technician room policy not reflected in the workspace")
    tech.call(room, 404)
    tech.call(room, 404, {"body": "This message must not be stored"})
    check(admin.call(room)["items"][0]["sequence"] == receipt["sequence"], "Role denial removed the admin room")
    feature("disabled")
    admin.call(room, 404)
    role("default")
    tech.call(room, 404)
    feature("default")
    check([item["body"] for item in tech.call(room)["items"]] == [fixture_message], "Restored room lost durable history")
    print("LIVE_COMPANY_ROOM_POLICY=verified", flush=True)


def verify_mail_recovery(api, admin, tech, recipient):
    recovery = api + "/mail-recovery"
    result = admin.call(recovery)
    check(result == {"replayEnabled": False, "nextCursor": None, "items": []},
          "A fresh demo tenant must hold manual delivery and have no existing failures")
    for session in (tech, recipient, Session()):
        session.call(recovery, 403)
    admin.call(f"{recovery}/{uuid4()}/commands", 409,
               {"action": "retry", "deadAt": datetime.now(timezone.utc).isoformat()})
    print("LIVE_MAIL_RECOVERY_HOLD_AND_ROLE_POLICY=verified", flush=True)


def verify_outbound_hold(api, admin, tech, recipient):
    path = api + "/integrations/outbound"
    check(admin.call(path) == {"held": True, "pending": 0, "failed": 0, "lastDelivered": None},
          "The synthetic demo must hold outgoing webhooks and keep its new tenant queue empty")
    tech.call(path, 403)
    recipient.call(path, 403)


def verify_outbound_recovery_hold(api, admin, tech, recipient):
    path = api + "/integrations/outbound/failures"
    check(admin.call(path) == {"replayEnabled": False, "nextCursor": None, "items": []},
          "The new synthetic tenant must hold webhook replay and have no terminal deliveries")
    tech.call(path, 403)
    recipient.call(path, 403)
    command = path + "/" + str(uuid4()) + "/commands"
    attempt = {"action": "retry", "deadAt": datetime.now(timezone.utc).isoformat()}
    admin.call(command, 409, attempt)
    tech.call(command, 403, attempt)
    print("LIVE_OUTBOUND_RECOVERY_HELD=verified", flush=True)


def verify_customer_export(api, slug, path, admin, recipient, unrelated):
    endpoint = api + "/privacy/request-export"
    request_id = path.rsplit("/", 1)[-1]
    result = recipient.call(endpoint)
    check(result["tenant"] == slug and result["version"] == 1, "Unexpected customer export scope or version")
    matching = [row for row in result["requests"] if row["id"] == request_id]
    check(len(matching) == 1 and matching[0]["state"] == "completed" and
          "priority" not in matching[0] and "technicianId" not in matching[0],
          "Customer export did not contain exactly the expected public request data")
    check(not unrelated.call(endpoint)["requests"], "Unrelated customer received synthetic request data")
    admin.call(endpoint, 403)
    Session().call(endpoint, 403)
    print("LIVE_CUSTOMER_REQUEST_EXPORT=verified", flush=True)


def verify_privacy_cases(api, path, admin, tech, recipient, unrelated):
    endpoint = path + "/privacy/cases"
    queue = api + "/privacy/cases"
    unrelated.call(endpoint, 404)
    admin.call(endpoint, 403)
    tech.call(queue, 403)
    recipient.call(queue, 403)
    case = recipient.call(endpoint, 201, {"kind": "erasure"})
    check(case["state"] == "open" and case["requestId"] == path.rsplit("/", 1)[-1], "Unexpected privacy case")
    recipient.call(endpoint, 409, {"kind": "erasure"})
    command = queue + "/" + case["id"] + "/commands"
    tech.call(command, 403, {"action": "review"}, case["revision"])
    review = admin.call(command, 200, {"action": "review"}, case["revision"])
    hold = admin.call(command, 200, {"action": "hold", "reference": "QA-HOLD"}, review["revision"])
    check(hold["state"] == "hold" and hold["decisionReference"] == "QA-HOLD", "Privacy hold was not recorded")
    own = recipient.call(endpoint)
    check(len(own) == 1 and own[0]["id"] == case["id"] and own[0]["state"] == "hold" and
          own[0].get("decisionReference") is None, "Privacy hold was not visible or leaked an internal reference")
    admin.call(command, 409, {"action": "close", "reference": "QA-CLOSE"}, hold["revision"])
    resumed = admin.call(command, 200, {"action": "resume", "reference": "QA-RESUME"}, hold["revision"])
    admin.call(command, 412, {"action": "close", "reference": "QA-CLOSE"}, hold["revision"])
    closed = admin.call(command, 200, {"action": "close", "reference": "QA-CLOSE"}, resumed["revision"])
    check(closed["state"] == "closed" and not admin.call(queue)["items"], "Active privacy queue still includes a closed case")
    archive = admin.call(queue + "?closed=true")["items"]
    stable_fields = ("id", "requestId", "state", "revision", "decisionReference")
    check(len(archive) == 1 and all(archive[0][field] == closed[field] for field in stable_fields),
          "Closed privacy case or its decision reference is missing from the archive")
    check(recipient.call(path)["state"] == "completed", "Privacy review changed the completed business request")
    print("LIVE_CUSTOMER_PRIVACY_CASE=verified", flush=True)


def verify_mapping_hold(api, path, admin, tech, recipient):
    connections = api + "/integrations/connections"
    check(admin.call(connections) == [], "A fresh synthetic company should have no configured connection")
    tech.call(connections, 403)
    recipient.call(connections, 403)
    mapping = connections + f"/{uuid4()}/mappings"
    admin.call(mapping, 404)
    admin.call(mapping + f"/{uuid4()}/commands", 404, {"action": "bind", "requestId": path.rsplit("/", 1)[-1]}, 0)
    print("LIVE_INTEGRATION_MAPPING_HELD=verified", flush=True)


def verify_handover_inventory(owner, company, api, slug, path, admin, tech, recipient):
    endpoint = api + "/handover/inventory"
    admin.call(endpoint, 404)
    revision = owner.call(company + "/features")["revision"]
    owner.call(company + "/commands", 200, {"action": "feature",
               "feature": {"key": "company.handover", "state": "enabled"}}, revision)
    tech.call(endpoint, 403)
    recipient.call(endpoint, 403)
    owner.call(endpoint, 403)
    inventory = admin.call(endpoint)
    check(inventory["version"] == 1 and inventory["company"]["slug"] == slug,
          "Unexpected company handover inventory scope")
    request_id = path.rsplit("/", 1)[-1]
    rows = [row for row in inventory["requests"] if row["id"] == request_id]
    check(len(rows) == 1 and rows[0]["state"] == "completed" and
          set(rows[0]) <= {"id", "category", "state", "revision", "createdAt", "publishedReportVersion", "publishedInvoices"},
          "Handover did not preserve the synthetic request reference or exposed additional data")
    owner.call(company + "/commands", 200, {"action": "feature",
               "feature": {"key": "company.handover", "state": "disabled"}}, revision + 1)
    admin.call(endpoint, 404)
    print("LIVE_COMPANY_HANDOVER_INVENTORY=verified", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default=REVISION)
    parser.add_argument("--document-queues", action="store_true")
    parser.add_argument("--asset-passport", action="store_true")
    parser.add_argument("--service-journey", action="store_true")
    parser.add_argument("--assigned-slot-review", action="store_true")
    parser.add_argument("--work-evidence", action="store_true")
    parser.add_argument("--working-time", action="store_true")
    parser.add_argument("--company-room-policy", action="store_true")
    parser.add_argument("--mail-recovery", action="store_true")
    parser.add_argument("--domain-registry-hold", action="store_true")
    parser.add_argument("--outbound-delivery-hold", action="store_true")
    parser.add_argument("--customer-export", action="store_true")
    parser.add_argument("--outbound-recovery-hold", action="store_true")
    parser.add_argument("--customer-contact", action="store_true")
    parser.add_argument("--privacy-cases", action="store_true")
    parser.add_argument("--mapping-hold", action="store_true")
    parser.add_argument("--handover-inventory", action="store_true")
    args = parser.parse_args()
    if args.service_journey and not args.document_queues:
        parser.error("--service-journey requires --document-queues")
    if args.assigned_slot_review and not args.service_journey:
        parser.error("--assigned-slot-review requires --service-journey")
    if args.work_evidence and not args.service_journey:
        parser.error("--work-evidence requires --service-journey")
    if args.working_time and not args.service_journey:
        parser.error("--working-time requires --service-journey")
    if args.privacy_cases and not args.service_journey:
        parser.error("--privacy-cases requires --service-journey")
    if args.handover_inventory and not args.service_journey:
        parser.error("--handover-inventory requires --service-journey")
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
        if args.outbound_delivery_hold:
            revision = owner.call(company + "/features")["revision"]
            owner.call(company + "/commands", 200, {"action": "feature",
                       "feature": {"key": "integrations.outbound", "state": "enabled"}}, revision)
        if args.mapping_hold:
            revision = owner.call(company + "/features")["revision"]
            owner.call(company + "/commands", 200, {"action": "feature",
                       "feature": {"key": "integrations.inbox", "state": "enabled"}}, revision)
        if args.work_evidence:
            public = Session()
            shared_catalog = {row["id"] for row in public.call("/tenants/demo/catalog")}
            original_catalog = {row["id"] for row in public.call(api + "/catalog")}
            check("lighting" in original_catalog, "Fresh synthetic catalog lacks the selected service")
            revision = owner.call(company + "/features")["revision"]
            saved = owner.call(company + "/commands", 200, {"action": "feature",
                               "feature": {"key": "service.lighting", "state": "disabled"}}, revision)
            catalog = {row["id"] for row in public.call(api + "/catalog")}
            check(catalog == original_catalog - {"lighting"}, "Company service choice did not reach the catalog")
            check({row["id"] for row in public.call("/tenants/demo/catalog")} == shared_catalog,
                  "Company service choice changed another catalog")
            owner.call(company + "/commands", 200, {"action": "feature",
                       "feature": {"key": "service.lighting", "state": "enabled"}}, saved["revision"])
            check({row["id"] for row in public.call(api + "/catalog")} == original_catalog,
                  "Re-enabling the company service did not restore its catalog")
            print("LIVE_COMPANY_CATALOG_SCOPE=verified", flush=True)
        if args.assigned_slot_review:
            revision = owner.call(company + "/features")["revision"]
            owner.call(company + "/commands", 200, {"action": "form", "form": {"service": "inspection", "form": {
                "instructions": "Synthetic entry instructions", "minimumPhotos": 0,
                "fields": [{"key": "entry", "label": "Site entry", "kind": "text", "required": True}],
            }}}, revision)
            shared = next(row for row in Session().call("/tenants/demo/catalog") if row["id"] == "inspection")
            check(shared["form"]["instructions"] != "Synthetic entry instructions", "Company form affected another tenant")
        with ExitStack() as stack:
            def login(session, credentials):
                session.sign_in(credentials)
                stack.callback(session.close)
                return session

            admin = login(Session(True), provision_staff(slug, "admin", "admin"))
            tech = login(Session(True), provision_staff(slug, "technician", "technician"))
            reviewer = login(Session(True), provision_staff(slug, "dispatcher", "reviewer"))
            if args.domain_registry_hold:
                check(owner.call(company + "/domains") == {"available": False}, "The public demo must hold domain registration")
                admin.call(company + "/domains", 403)
                owner.call(company + "/domains", 404, {"action": "reserve", "hostname": "qa.example.test"}, 0)
                print("LIVE_DOMAIN_REGISTRY_HELD=verified", flush=True)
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
            if args.company_room_policy:
                verify_company_room(owner, company, api, admin, tech, recipient)
            if args.mail_recovery:
                verify_mail_recovery(api, admin, tech, recipient)
            if args.outbound_delivery_hold:
                verify_outbound_hold(api, admin, tech, recipient)
            path = verify_inspections(api, admin, tech, reviewer, recipient, unrelated, staff, email, slug,
                                      args.document_queues, args.asset_passport, args.service_journey,
                                      args.assigned_slot_review, args.work_evidence, args.working_time, args.customer_contact)
            if args.outbound_delivery_hold:
                verify_outbound_hold(api, admin, tech, recipient)
                print("LIVE_OUTBOUND_DELIVERY_HELD=verified", flush=True)
            if args.outbound_recovery_hold:
                verify_outbound_recovery_hold(api, admin, tech, recipient)
            if args.customer_export:
                verify_customer_export(api, slug, path, admin, recipient, unrelated)
            if args.privacy_cases:
                verify_privacy_cases(api, path, admin, tech, recipient, unrelated)
            if args.mapping_hold:
                verify_mapping_hold(api, path, admin, tech, recipient)
            if args.handover_inventory:
                verify_handover_inventory(owner, company, api, slug, path, admin, tech, recipient)
            if args.assigned_slot_review:
                verify_company_lifecycle(owner, admin, recipient, company, api, slug, path)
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
