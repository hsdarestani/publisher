"""Provision and verify the persistent synthetic Session 10 demonstration."""
from base64 import urlsafe_b64encode
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import build_opener, ProxyHandler, Request
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stage
from held_mail import capture
spec = importlib.util.spec_from_file_location("hosted", Path(__file__).with_name("v32-hosted-inspection.py"))
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)

ORIGIN = stage.PORTAL
ERP = "/api/erp/v1"
MANAGEMENT = "/api/management/v1/companies"
REFERENCE = "synthetic-ziemer-erp-edition"
INSTALLATION = "synthetic-erp"
COMPANY = "Muster Service · ERP-Demo"
ORDINARY_TITLE = "Wartung am neuen Anlagenstandort"
PROSPECT_TITLE = "Erstanfrage zur Anlagenwartung"
DOCUMENT_TITLE = "Synthetische Wartungsrechnung"
REPLY = "Der ERP-Service hat die Wartungsanfrage übernommen."
PDF_TYPE = "application/pdf"
STATE = stage.PRIVATE / "hosted-demo.json"
KEY = stage.PRIVATE / "hosted-demo-p256.pem"
BUNDLE = stage.PRIVATE / "capture"
STANDALONE_FIXTURE = Path("/opt/taskservice/demo-private/ziemer-v40-presentation.json")

require = stage.require
checked = stage.checked
client = build_opener(ProxyHandler({}), hosted.smoke.StopRedirect())


def b64(data):
    return urlsafe_b64encode(data).decode().rstrip("=")


def uuid(value):
    return str(UUID(value))


def api(path, body=None, token=None, expected=(200,)):
    headers = {"Accept": "application/json", "User-Agent": "curl/8.0.1"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(ORIGIN + path, json.dumps(body).encode() if body is not None else None, headers)
    try:
        with client.open(request, timeout=16) as response:
            status, data = response.status, response.read(2_000_000)
    except HTTPError as error:
        status, data = error.code, b""
    require(status in expected, f"ERP API {path}: HTTP {status}, expected {expected}")
    return json.loads(data) if data else None


def read_private(path):
    stage.protected(path, exact=True)
    return json.loads(path.read_text())


def store(state):
    stage.replace(STATE, json.dumps(state).encode())


def sign(parts):
    der = checked(("openssl", "dgst", "-sha256", "-sign", str(KEY)),
                  "\n".join(map(str, parts)).encode())
    require(len(der) >= 8 and der[0] == 0x30 and der[1] == len(der) - 2, "Unexpected ECDSA signature encoding")
    numbers = []
    offset = 2
    for _ in range(2):
        require(offset + 2 <= len(der) and der[offset] == 2, "Unexpected ECDSA integer")
        size = der[offset + 1]
        value = der[offset + 2:offset + 2 + size]
        require(1 <= len(value) <= 33 and len(value) == size and (size < 33 or value[0] == 0),
                "Unexpected ECDSA integer size")
        numbers.append(value[-32:].rjust(32, b"\0"))
        offset += size + 2
    require(offset == len(der), "Unexpected ECDSA signature trailing bytes")
    return b64(b"".join(numbers))


def access(state):
    timestamp, nonce = int(time.time()), secrets.token_urlsafe(32)
    installation = state["installation"]
    parts = ("taskservice-erp-proof-v1", ORIGIN + ERP + "/token", installation, timestamp, nonce)
    return api(ERP + "/token", {"installationId": installation, "timestamp": timestamp, "nonce": nonce,
                               "signature": sign(parts)})["accessToken"]


def fixture():
    if stage.metadata(STATE) is not None:
        state = read_private(STATE)
        require(re.fullmatch(r"erp-smoke-[a-f0-9]{12}", state["slug"]) is not None, "Unexpected demo slug")
        return state
    state = {"slug": "erp-smoke-" + secrets.token_hex(6), "relaySecret": secrets.token_urlsafe(32),
             "document": str(uuid4()), "totp": secrets.token_hex(20), "users": {}}
    for role in ("admin", "owner", "registration", "prospect"):
        state["users"][role] = {"email": f"ziemer-erp-{role}-{state['slug'][-6:]}@taskservice-demo.invalid",
                                 "password": secrets.token_urlsafe(27), "workforce": role == "admin"}
    store(state)
    return state


def prepare():
    state = fixture()
    if stage.metadata(KEY) is None:
        require("installation" not in state, "Registered demo installation lost its private key")
        stage.replace(KEY, checked(("openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1")))
    stage.protected(KEY, exact=True)
    provision = "ziemer-synthetic." + read_private(stage.PRIVATE / "identity.json")["management"]
    company = api(MANAGEMENT, {"externalReference": REFERENCE}, provision, (200, 201))
    require(company["externalReference"] == REFERENCE and company["externalScope"] == "ziemer-synthetic"
            and company["edition"] == "erp", "Unexpected demo management scope")
    co = uuid(company["id"])
    require(state.get("company", co) == co, "Persistent company changed")
    state["company"] = co
    store(state)
    resource = MANAGEMENT + "/" + co
    if not company["active"]:
        api(resource + "/state", {"active": True, "revision": company["revision"],
                                  "reason": "Synthetische ZIEMER-Demonstration"}, provision)
    registered = api(resource, token=provision)["installations"]
    require(all(x["externalReference"] == INSTALLATION and x["status"] != "revoked" and
                x["id"] == state.get("installation", x["id"]) for x in registered),
            "Unexpected installation under synthetic company")
    if len(registered) == 1 and registered[0]["status"] == "registered":
        state["installation"] = uuid(registered[0]["id"])
    else:
        enrollment = api(resource + "/enrollments", {"installationReference": INSTALLATION, "replaceKey": False}, provision)
        installation = uuid(enrollment["installationId"])
        public = b64(checked(("openssl", "pkey", "-in", str(KEY), "-pubout", "-outform", "DER")))
        registration = api(ERP + "/register", {"companyId": co, "installationReference": INSTALLATION,
                            "code": enrollment["code"], "publicKey": public})
        require(registration["installationId"] == installation and registration["companyId"] == co,
                "Unexpected ERP registration binding")
        state["installation"] = installation
    store(state)
    token = access(state)
    tenant = api(ERP + "/tenants", {"externalReference": "001", "slug": state["slug"],
                                     "name": COMPANY, "accent": "#075aca"}, token, (200, 201))
    require(tenant["slug"] == state["slug"] and tenant["externalReference"] == "001", "Unexpected demo tenant mapping")
    tenant_id = uuid(tenant["id"])
    require(state.get("tenant", tenant_id) == tenant_id, "Persistent tenant changed")
    state["tenant"] = tenant_id
    store(state)
    return relay_fixture(state)


def relay_fixture(state):
    tenant_id = uuid(state["tenant"])
    binding = {"installation": state["installation"], "tenant": tenant_id, "tenantReference": "001",
               "secret": state["relaySecret"], "documents": [{"id": state["document"], "title": DOCUMENT_TITLE,
               "category": "invoice", "issuedOn": "2026-12-10", "customerNumber": "00040",
               "contacts": [{"reference": "owner", "role": "primary"}]}]}
    marker = stage.PRIVATE / "external-demo.json"
    if stage.metadata(marker) is not None:
        external = read_private(marker)
        require(external["slug"] == state["slug"] == "erp-smoke-c971072d1fae", "External demo Relay tenant mismatch")
        binding["documents"].append({
            "id": str(uuid5(NAMESPACE_URL, ORIGIN + "/" + state["slug"] + "/external-demo/invoice")),
            "title": "Wartungsrechnung · ZIEMER-Demo", "category": "invoice", "issuedOn": "2026-12-10",
            "customerNumber": "ZIEMER-EXTERNAL-DEMO", "contacts": [{"reference": "external-demo", "role": "primary"}],
        })
    return {"canary": stage.approved_relay(), "binding": binding}


def api_settings(state):
    relay = stage.approved_relay()
    company, installation, tenant = map(uuid, (state["company"], state["installation"], state["tenant"]))
    route = f"Erp__Relay__Installations__{installation}"
    settings = {
        f"Erp__Relay__Companies__{company}__Enabled": "true",
        f"Erp__Onboarding__Companies__{company}__AllowSelfRegistration": "true",
        f"{route}__Origin": relay["origin"],
        f"{route}__Tenants__{tenant}__TenantReference": "001",
        f"{route}__Tenants__{tenant}__Secret": state["relaySecret"],
    }
    stage.key_bytes(state["relaySecret"])
    return settings


def settings_block(original, name, settings, *, replace_managed=False):
    begin = "# BEGIN Publisher " + name
    end = "# END Publisher " + name
    block = "\n".join([begin, *(f"{key}={value}" for key, value in settings.items()), end])
    text = original.decode()
    if begin in text or end in text:
        require(text.count(begin) == text.count(end) == 1, "Ambiguous managed demo API block")
        before, _, suffix = text.partition(begin)
        old, _, after = suffix.partition(end)
        require(bool(old and after), "Malformed managed demo API block")
        if not replace_managed:
            require(begin + old + end == block, "Existing demo API settings need reconciliation")
            return original
        existing = {line.partition("=")[0] for line in old.strip().splitlines()}
        require(existing == set(settings), "Existing presenter settings need reconciliation")
        outside = before + after
    else:
        outside = text
        before, after = text.rstrip("\n") + "\n\n", "\n"
    present = {line.partition("=")[0].strip().lower() for line in outside.splitlines()}
    require(not (present & {key.lower() for key in settings}), "Overlapping hosted demo configuration")
    return (before + block + after).encode()


def presenter_settings(state):
    standalone = read_private(STANDALONE_FIXTURE)
    slug = standalone["slug"]
    require(re.fullmatch(r"qa-inspection-[a-f0-9]{10}", slug) is not None, "Unexpected Standalone fixture")
    require(re.fullmatch(r"erp-smoke-[a-f0-9]{12}", state["slug"]) is not None, "Unexpected ERP fixture")
    require(standalone["path"].startswith(f"/tenants/{slug}/requests/"), "Unbound Standalone fixture")
    emails = {
        "standalone-admin": standalone["users"]["company"]["email"],
        "standalone-technician": standalone["users"]["technician"]["email"],
        "standalone-customer": standalone["users"]["customer-account"]["email"],
        "erp-admin": state["users"]["admin"]["email"],
        "erp-customer": state["users"]["owner"]["email"],
        "erp-prospect": state["users"]["presentationProspect"]["email"],
    }
    require(len(set(emails.values())) == len(emails) and all(
        re.fullmatch(r"[a-z0-9-]+@taskservice-demo[.]invalid", email) for email in emails.values()),
        "Invalid synthetic presentation account mapping")
    return {
        "Demo__Presentation__Enabled": "true",
        "Demo__Presentation__StandaloneTenant": slug,
        "Demo__Presentation__ErpTenant": state["slug"],
        **{f"Demo__Presentation__Accounts__{role.replace('-', '_')}": email for role, email in emails.items()},
    }


def configure(state, presentation=None, revision=None):
    settings = api_settings(state)
    stage.protected(stage.API_ENV, exact=True)
    original = stage.API_ENV.read_bytes()
    updated = settings_block(original, "ZIEMER hosted acceptance", settings)
    if presentation:
        updated = settings_block(updated, "TaskService presenter access", presentation, replace_managed=True)
        settings.update(presentation)
    mode = stage.API_ENV.stat().st_mode & 0o777
    api_id, worker_id = stage.service_id("api"), stage.service_id("worker")
    stage.verify_demo_services(api_id, worker_id, revision)
    services = json.loads(checked((*stage.COMPOSE, "config", "--format", "json")))["services"]
    configured_image = checked(("docker", "image", "inspect", "-f", "{{.Id}}", services["api"]["image"])).strip()
    running_image = checked(("docker", "inspect", "-f", "{{.Image}}", api_id)).strip()
    require(configured_image == running_image, "Compose would change the validated API image")

    def effective(cid):
        # Docker inspection reads the values only into process memory.
        env = json.loads(checked(("docker", "inspect", "-f", "{{json .Config.Env}}", cid)))
        values = dict(item.split("=", 1) for item in env)
        return all(values.get(key) == value for key, value in settings.items())

    if updated == original and effective(api_id):
        return

    def apply():
        checked((*stage.COMPOSE, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "api"), timeout=55)
        for _ in range(15):
            try:
                current = stage.service_id("api")
                stage.verify_demo_services(current, worker_id, revision)
                checked(("curl", "-fsS", "--max-time", "5", "-o", "/dev/null", ORIGIN + "/health/ready"))
                return current
            except (RuntimeError, subprocess.SubprocessError, stage.GateError):
                time.sleep(2)
        raise stage.GateError("API did not become ready after loading scoped demo configuration")

    stage.replace(stage.API_ENV, updated, mode)
    try:
        base = stage.policy(stage.approved_relay()["origin"], read_private(stage.PRIVATE / "identity.json"))
        stage.compose_environment({**base, **settings})
        require(effective(apply()), "Running API did not load hosted demo settings")
    except BaseException:
        stage.replace(stage.API_ENV, original, mode)
        apply()
        raise
    print("HOSTED_ERP_API_CONFIGURATION=verified", file=sys.stderr, flush=True)


class Portal(hosted.Session):
    def send(self, path, body, expected=(204,), *, revision=None, key=None):
        headers = {"Accept": "application/json", "User-Agent": "curl/8.0.1", "Origin": ORIGIN,
                   "Content-Type": "application/json", "X-CSRF-Token": self.call("/session")["csrfToken"],
                   "Idempotency-Key": key or str(uuid4())}
        if self.workforce:
            headers["X-TaskService-Session"] = "workforce"
        if revision is not None:
            headers["If-Match"] = f'"r{revision}"'
        request = Request(ORIGIN + "/api/v1" + path, json.dumps(body).encode(), headers)
        try:
            with self.http.open(request, timeout=16) as response:
                status, data = response.status, response.read(2_000_000)
        except HTTPError as error:
            status, data = error.code, b""
        require(status in expected, f"Synthetic portal {path}: HTTP {status}, expected {expected}")
        return status, json.loads(data) if data else None

    def login(self, identity):
        return self.send("/auth/login", identity, (204, 401))[0] == 204

    def cookie(self):
        name = "__Host-taskservice-workforce" if self.workforce else "__Host-taskservice"
        return next({"name": name, "value": c.value} for h in self.http.handlers
                    if hasattr(h, "cookiejar") for c in h.cookiejar
                    if c.name == name and c.secure and c.domain == "taskservice.smarbiz.sbs")


def run(state, revision=None):
    presentation = revision is not None
    configure(state, revision=revision)
    if presentation:
        probe = Portal()
        try:
            require(isinstance(probe.call("/demo"), dict), "The presenter-enabled release is not live")
        finally:
            probe.close()
        if "presentationProspect" not in state["users"]:
            state["users"]["presentationProspect"] = {
                "email": f"ziemer-erp-vortrag-{state['slug'][-6:]}@taskservice-demo.invalid",
                "password": secrets.token_urlsafe(27), "workforce": False
            }
            store(state)
    token = access(state)
    tenant_path = ERP + "/tenants/" + state["tenant"]
    portal = "/tenants/" + state["slug"]
    api_id = stage.service_id("api")
    users = state["users"]
    anonymous = Portal()

    def machine(path, body=None, expected=(200,)):
        return api(tenant_path + path, body, token, expected)

    def proof(role, purpose):
        # The staging workflow installed the compiled helper in this persistent,
        # root-owned directory. Verify it rather than rebuilding the application.
        stage.protected(BUNDLE, directory=True)
        for name in stage.BUNDLE:
            stage.protected(BUNDLE / name)
        print(f"HOSTED_ERP_HELD_MAIL_BEGIN role={role} purpose={purpose}", file=sys.stderr, flush=True)
        with stage.readable_capture_bundle(BUNDLE) as bundle:
            url = urlsplit(capture(api_id, bundle, state["tenant"], state["slug"], state["company"],
                                   users[role]["email"], purpose))
        print(f"HOSTED_ERP_HELD_MAIL=verified role={role} purpose={purpose}", file=sys.stderr, flush=True)
        return url.path.rsplit("/", 1)[-1], url.fragment

    def customer(role, number, contact):
        names = {
            "owner": ("Hansepark Gebäudetechnik GmbH", "Mara Vogt"),
            "registration": ("Elbwiesen Logistik GmbH", "Leonie Berger"),
            "prospect": ("Nordbogen Immobilien GmbH", "Sven Neumann"),
        }
        business, name = names[role]
        contacts = [{"contactReference": contact, "revision": 2, "name": name,
                     "email": users[role]["email"], "active": True}]
        if role == "owner":
            contacts.append({"contactReference": "vertretung", "revision": 1, "name": "Julian Keller",
                             "email": "vertretung-hansepark@taskservice-demo.invalid", "active": True})
        return {"customerNumber": number, "revision": 2, "name": business, "active": True, "contacts": contacts}

    def setting(operator, target, policy):
        current = operator.call(portal + target)
        if current["policy"] != policy:
            operator.send(portal + target, policy, revision=current["revision"])

    def submit(title, role, is_prospect=False):
        reference = role + "/" + users[role]["email"] if role == "presentationProspect" else role
        stable = str(uuid5(NAMESPACE_URL, ORIGIN + portal + "/" + reference))
        descriptions = {
            "owner": "Am neuen Standort in Hamburg-Billbrook sollen die Lüftungsanlage und ihre Steuerung gewartet werden. Zutritt zum Technikraum ist werktags ab 8 Uhr möglich.",
            "prospect": "Unser neuer Standort benötigt eine erste Bestandsaufnahme der elektrischen Anlagen. Bitte melden Sie sich mit einem Terminvorschlag.",
            "presentationProspect": "Für das neue Lager in Bremen-Industriehäfen möchten wir die Unterverteilung und die Sicherheitsbeleuchtung prüfen lassen."
        }
        body = {"title": title, "description": descriptions[role],
                "email": users[role]["email"]}
        if is_prospect:
            service = next(item for item in anonymous.call(portal + "/catalog") if item["id"] == "installation")
            body.update({"name": "Mara Beispiel", "phone": "+49 1234567", "category": "installation", "prospect": True})
            if service.get("formVersion"):
                body["formVersion"] = service["formVersion"]
        session = anonymous if is_prospect else owner
        return uuid(session.send(portal + "/requests", body, (201,), key=stable)[1]["id"])

    def acknowledge(request, reference):
        path = "/requests/" + request
        delivery = next((row for row in machine("/requests/pull", {"limit": 10})["items"] if row["id"] == request), None)
        require(delivery is not None, "Synthetic request did not reach the ERP queue")
        machine(path + "/acknowledge", {"leaseId": delivery["leaseId"], "externalReference": reference})

    with ExitStack() as stack:
        admin = Portal(True)
        if not admin.login(users["admin"]):
            command = dict(users["admin"], action="provision", role="admin", tenant=state["slug"],
                           name="ERP-Demoverwaltung", totpSecretHex=state["totp"])
            checked((*stage.COMPOSE, "run", "--rm", "--no-deps", "--pull", "never", "-T",
                     "-e", "DataProtection__KeyDirectory=/var/lib/taskservice/keys",
                     "-v", "taskservice_keys:/var/lib/taskservice/keys", "migrate", "native-account"),
                    json.dumps(command).encode(), timeout=45)
            require(admin.login(users["admin"]), "Synthetic ERP tenant administrator login failed")
        stack.callback(admin.close)
        selected = admin.call(portal)
        require(selected["edition"] == "erp" and selected["role"] == "admin", "Synthetic administrator scope failed")
        setting(admin, "/erp-visibility", {"documents": True, "categories": ["invoice"],
                                          "roles": ["primary"], "selfRegistration": True})
        setting(admin, "/erp-prospects", {"enabled": True, "forwarding": "manual",
                                         "reviewers": "administrators", "retentionDays": None})
        synchronized = machine("/customers/sync", {"customers": [
            customer("owner", "00040", "owner"), customer("registration", "00042", "registration"),
            customer("prospect", "00044", "prospect-main")]})
        require(synchronized["customersApplied"] in (0, 1, 2, 3), "Unexpected synthetic customer sync count")
        print("HOSTED_ERP_CUSTOMERS_SYNC=verified", file=sys.stderr, flush=True)

        owner = Portal()
        if not owner.login(users["owner"]):
            if "ownerInvite" not in state:
                invite = machine("/customer-invitations", {"customerNumber": "00040", "contactReference": "owner",
                                                              "isPrimary": True}, (201,))
                state["ownerInvite"] = uuid(invite["id"])
                store(state)
            invite_id, secret = proof("owner", "invite")
            require(invite_id == state["ownerInvite"], "Unexpected held invitation")
            owner.send(portal + f"/erp-customers/invitations/{invite_id}/accept",
                       {"token": secret, "password": users["owner"]["password"]})
            require(owner.login(users["owner"]), "Synthetic ERP customer login failed")
        stack.callback(owner.close)

        if "request" not in state:
            state["request"] = submit(ORDINARY_TITLE, "owner")
            store(state)
        request = state["request"]
        resource = "/requests/" + request
        if not state.get("requestAcknowledged"):
            acknowledge(request, "ZIEMER-ERP-DEMO-0001")
            state["requestAcknowledged"] = True
            store(state)
        update = {"eventId": str(uuid5(NAMESPACE_URL, request)), "externalReference": "ZIEMER-ERP-DEMO-0001",
                  "revision": 1, "status": "in_progress", "customerResponse": REPLY}
        require(machine(resource + "/updates", update)["disposition"] in ("applied", "duplicate"), "ERP response was not applied")
        require(owner.call(portal + resource)["state"] == "in_progress", "Customer request status differs from the ERP result")
        room = owner.call(portal + "/rooms/customer?requestId=" + request)
        require(sum(message["body"] == REPLY for message in room["items"]) == 1, "ERP response missing or duplicated")
        print("HOSTED_ERP_REQUEST_AND_RESPONSE=verified", file=sys.stderr, flush=True)

        docs = owner.call(portal + "/erp-documents")["items"]
        require(len(docs) == 1 and docs[0]["title"] == DOCUMENT_TITLE and docs[0]["category"] == "invoice",
                "Hosted ERP documents differ from the fixture")
        path = portal + "/erp-documents/" + quote(docs[0]["reference"], safe="") + "?download=true"
        with owner.http.open(Request(ORIGIN + "/api/v1" + path, headers={"User-Agent": "curl/8.0.1"}), timeout=15) as result:
            require(result.status == 200 and result.headers.get_content_type() == PDF_TYPE
                    and "no-store" in result.headers.get("Cache-Control", "")
                    and result.read(8).startswith(b"%PDF-"), "Hosted ERP PDF was not returned")
        anonymous.call(path, 404)
        print("HOSTED_ERP_LIVE_PDF=verified", file=sys.stderr, flush=True)

        registered = Portal()
        if not registered.login(users["registration"]):
            reg = portal + "/erp-self-registration"
            if not state.get("registrationApproved"):
                anonymous.send(reg, {"customerNumber": "00042", "email": users["registration"]["email"]}, (202,))
                reg_id, secret = proof("registration", "self-registration")
                anonymous.send(reg + f"/{reg_id}/verify", {"token": secret}, (204, 404))
                pending = admin.call(reg + "/pending")
                require(any(row["id"] == reg_id and row["email"] == users["registration"]["email"]
                            for row in pending), "Verified self-registration was not listed for approval")
                admin.send(reg + f"/{reg_id}/decision", {"decision": "primary"})
                state["registrationApproved"] = True
                store(state)
            invite_id, secret = proof("registration", "invite")
            registered.send(portal + f"/erp-customers/invitations/{invite_id}/accept",
                            {"token": secret, "password": users["registration"]["password"]})
            require(registered.login(users["registration"]), "Self-registered customer login failed")
        stack.callback(registered.close)
        require(registered.call(portal + "/erp-documents")["items"] == [], "Separate customer saw another customer's PDF")
        print("HOSTED_ERP_SELF_REGISTRATION=verified", file=sys.stderr, flush=True)

        prospect = Portal()
        if "prospectRequest" not in state:
            state["prospectRequest"] = submit(PROSPECT_TITLE, "prospect", True)
            store(state)
        prospect_id = state["prospectRequest"]
        path = "/requests/" + prospect_id
        if not prospect.login(users["prospect"]):
            _, secret = proof("prospect", "prospect")
            prospect.send(portal + path + "/prospect-claim", {"token": secret, "password": users["prospect"]["password"]})
        stack.callback(prospect.close)
        detail = admin.call(portal + path)
        if detail["prospect"]["state"] != "converted":
            if detail["prospect"]["state"] == "review":
                admin.send(portal + path + "/prospect", {"action": "accept"}, revision=detail["revision"])
                detail = admin.call(portal + path)
            if not state.get("prospectForwarded"):
                admin.send(portal + path + "/prospect", {"action": "forward"}, revision=detail["revision"])
                state["prospectForwarded"] = True
                store(state)
            if not state.get("prospectAcknowledged"):
                acknowledge(prospect_id, "ZIEMER-PROSPECT-0001")
                state["prospectAcknowledged"] = True
                store(state)
            detail = admin.call(portal + path)
            conversion = path + "/prospect-conversion"
            if not state.get("prospectApproved"):
                admin.send(portal + path + "/prospect", {"action": "approve_conversion",
                           "customerNumber": "00044", "contactReference": "prospect-main", "role": "primary"},
                           revision=detail["revision"])
                state["prospectApproved"] = True
                store(state)
            approval = machine(conversion)
            result = machine(conversion, {"approvalId": approval["approvalId"], "externalReference": "ZIEMER-PROSPECT-0001"})
            require(result["disposition"] in ("converted", "duplicate"), "ERP prospect conversion failed")
        require(prospect.call(portal + path)["prospect"]["state"] == "converted"
                and prospect.call(portal + "/erp-documents")["items"] == [], "Converted prospect access was not isolated")
        print("HOSTED_ERP_PROSPECT_CONVERSION=verified", file=sys.stderr, flush=True)

        if presentation:
            current = state.get("presentationProspectRequest")
            if current and admin.call(portal + "/requests/" + current)["prospect"]["state"] == "converted":
                generation = uuid4().hex[:8]
                state["users"]["presentationProspect"] = {
                    "email": f"ziemer-erp-vortrag-{generation}@taskservice-demo.invalid",
                    "password": secrets.token_urlsafe(27), "workforce": False
                }
                state.pop("presentationProspectRequest")
                store(state)
                current = None
            if not current:
                current = submit("Prüfung der Unterverteilung im neuen Lager", "presentationProspect", True)
                state["presentationProspectRequest"] = current
                store(state)
            presentation_user = Portal()
            stack.callback(presentation_user.close)
            if not presentation_user.login(users["presentationProspect"]):
                _, secret = proof("presentationProspect", "prospect")
                presentation_user.send(portal + "/requests/" + current + "/prospect-claim",
                                       {"token": secret, "password": users["presentationProspect"]["password"]})
                require(presentation_user.login(users["presentationProspect"]), "Presentation prospect could not sign in")
            visible = presentation_user.call(portal + "/requests/" + current)
            require(visible["prospect"]["state"] != "converted", "The presentation prospect was already converted")
            configure(state, presenter_settings(state), revision=revision)
            platform = Portal(True)
            stack.callback(platform.close)
            require(platform.login(hosted.smoke.credentials("platform")), "Synthetic platform verification login failed")
            require(len(platform.call("/platform/demo")["roles"]) == 6, "Expected six scoped demo roles")
            print("COMMERCIAL_PRESENTATION_CONFIGURATION=verified", file=sys.stderr, flush=True)

        result = {key: state[key] for key in ("slug", "company", "installation", "tenant", "request", "prospectRequest")}
        result["checks"] = ["scoped_installation", "customer_sync", "authentication", "request_and_erp_response",
                            "live_pdf_and_customer_isolation", "self_registration", "prospect_conversion"]
        state["verified"] = result
        store(state)
        cookies = {"admin": admin.cookie(), "owner": owner.cookie(), "registration": registered.cookie(), "prospect": prospect.cookie()}
        if presentation:
            cookies["platform"] = platform.cookie()
            result["presentationProspect"] = state["presentationProspectRequest"]
        print(json.dumps({"result": result, "cookies": cookies}), flush=True)
        sys.stdin.read(1)


if __name__ == "__main__":
    try:
        require(os.geteuid() == 0 and Path.cwd() == stage.PROJECT, "Authorized TaskService host required")
        arguments = sys.argv[1:]
        revision = arguments[1] if len(arguments) == 2 and arguments[0] == "present" else None
        if revision is not None:
            require(re.fullmatch(r"[a-f0-9]{40}", revision) is not None, "A tested presenter revision is required")
        hosted.verify_host(revision or stage.RELEASE)
        stage.protected(stage.PRIVATE, directory=True, exact=True)
        if arguments == ["prepare"]:
            print(json.dumps(prepare()), flush=True)
        elif arguments == ["accept"] or revision is not None:
            run(read_private(STATE), revision=revision)
        else:
            raise stage.GateError("Unknown demo operation")
    except (stage.GateError, RuntimeError) as error:
        print(f"HOSTED_ERP_BLOCKED: {error}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    except Exception as error:
        print(f"HOSTED_ERP_BLOCKED: {type(error).__name__}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
