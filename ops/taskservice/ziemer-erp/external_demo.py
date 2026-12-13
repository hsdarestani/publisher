"""Provision and verify two external identities in the fixed hosted ERP demo."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import secrets
import sys
from urllib.parse import quote, urlsplit
from urllib.request import Request
from uuid import NAMESPACE_URL, uuid5

# Isolated Python deliberately omits the entry point's directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hosted_demo as hosted
from held_mail import HostOperationError

stage = hosted.stage
require = hosted.require
SLUG = "erp-smoke-c971072d1fae"
REVISION = "62b6529f2f84e3939ba9fd95bfc2d9cebbd7a6ea"
PORTAL = "/tenants/" + SLUG
STATE = stage.PRIVATE / "external-demo.json"
BUSINESS = "ziemer-erp-business-demo@taskservice-demo.invalid"
CUSTOMER = "ziemer-erp-customer-demo@taskservice-demo.invalid"
CUSTOMER_NUMBER = "ZIEMER-EXTERNAL-DEMO"
CONTACT = "external-demo"
TITLE = "Wartung der Lüftungsanlage · ZIEMER-Demo"
REPLY = "Die Beispielanfrage wurde aufgenommen. Unser Serviceteam meldet sich zur Terminabstimmung."
DOC_TITLE = "Wartungsrechnung · ZIEMER-Demo"


def sql(statement):
    # Callers use fixed queries and only fixed identities or validated UUIDs.
    return hosted.checked((*stage.COMPOSE, "exec", "-T", "db", "psql", "-XqAt",
                           "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "taskservice"),
                          statement.encode(), operation="Scoped demo database check").decode().splitlines()


def save(state):
    stage.replace(STATE, json.dumps(state).encode())


def identity_rows():
    return sql(f"""SELECT email FROM ts.native_accounts WHERE email IN ('{BUSINESS}','{CUSTOMER}') ORDER BY email;""")


def account_command(action, email, password):
    require(email in (BUSINESS, CUSTOMER), "Unexpected external demo identity")
    command = {"action": action, "email": email, "password": password}
    if action == "provision":
        require(email == BUSINESS, "Business role is restricted to its dedicated identity")
        command.update(role="admin", tenant=SLUG, name="ZIEMER Business Demo",
                       totpSecretHex=secrets.token_hex(20))
    hosted.checked((*stage.COMPOSE, "run", "--rm", "--no-deps", "--pull", "never", "-T",
                    "-e", "DataProtection__KeyDirectory=/var/lib/taskservice/keys",
                    "-v", "taskservice_keys:/var/lib/taskservice/keys", "migrate", "native-account"),
                   json.dumps(command).encode(), timeout=45, operation="Native external demo account operation")


def setup():
    stage.protected(stage.PRIVATE, directory=True, exact=True)
    api = stage.service_id("api")
    stage.verify_demo_services(api, stage.service_id("worker"), REVISION)
    hosted.checked(("docker", "exec", api, "sh", "-ec", 'test "$Identity__DemoPasswordOnly" = true'),
                   operation="Existing synthetic password-only policy check")
    rehearsal = hosted.read_private(hosted.STATE)
    tenant, company = map(hosted.uuid, (rehearsal["tenant"], rehearsal["company"]))
    require(rehearsal["slug"] == SLUG and hosted.api("/api/v1/demo")["erp"] == SLUG,
            "Unexpected live ERP demo")
    require(sql(f"""
        SELECT t.id FROM ts.tenants t JOIN ts.companies c ON c.id=t.company_id
        JOIN ts.erp_tenant_links l ON l.tenant_id=t.id AND l.company_id=c.id
        WHERE t.id='{tenant}' AND c.id='{company}' AND t.slug='{SLUG}' AND t.active AND c.active
          AND c.edition='erp' AND c.external_scope='ziemer-synthetic'
          AND c.external_reference='synthetic-ziemer-erp-edition';
    """) == [tenant], "Hosted ERP tenant does not match the authorized synthetic scope")
    public = hosted.api("/api/v1" + PORTAL)
    require(public["name"] == hosted.COMPANY and public["edition"] == "erp", "Unexpected live tenant name or edition")
    require(hosted.api("/api/v1/session")["mailEnabled"] is False, "Outbound email must remain disabled")
    return api, rehearsal


def get_state():
    if stage.metadata(STATE) is not None:
        state = hosted.read_private(STATE)
        require(state["slug"] == SLUG, "External demo state belongs to another tenant")
        return state
    require(not identity_rows(), "Reserved external demo identity already exists outside this operation")
    require(not sql(f"""
        SELECT c.id FROM ts.erp_customers c JOIN ts.tenants t ON t.id=c.tenant_id
        WHERE t.slug='{SLUG}' AND c.external_number='{CUSTOMER_NUMBER}';
    """), "Reserved external demo customer already exists outside this operation")
    state = {"slug": SLUG, "business": secrets.token_urlsafe(36), "customer": secrets.token_urlsafe(36),
             "revoked": []}
    save(state)
    return state


def fields(state, kind):
    return {"email": BUSINESS if kind == "business" else CUSTOMER,
            "password": state[kind], "workforce": kind == "business"}


def sign_in(stack, identity):
    portal = hosted.Portal(identity["workforce"])
    require(portal.login(identity), "Dedicated password login failed")
    stack.callback(portal.close)
    require(portal.call("/session")["email"] == identity["email"], "Unexpected authenticated identity")
    return portal


def machine_call(rehearsal, token, path, body, expected=(200,)):
    return hosted.api(hosted.ERP + "/tenants/" + rehearsal["tenant"] + path, body, token, expected)


def provision(api, rehearsal, state):
    require(not state["revoked"], "This demo has been revoked. Provisioning will not reopen it")
    if "expires" in state:
        require(datetime.fromisoformat(state["expires"]) > datetime.now(timezone.utc), "The demo access window has ended")
    if BUSINESS not in identity_rows():
        account_command("provision", BUSINESS, state["business"])
    with ExitStack() as stack:
        business = sign_in(stack, fields(state, "business"))
        require(business.call(PORTAL)["role"] == "admin", "Business account lacks the exact tenant administrator role")
        token = hosted.access(rehearsal)
        if CUSTOMER not in identity_rows():
            machine_call(rehearsal, token, "/customers/sync", {"customers": [{
                "customerNumber": CUSTOMER_NUMBER, "revision": 1, "name": "ZIEMER Demo-Kunde", "active": True,
                "contacts": [{"contactReference": CONTACT, "revision": 1, "name": "ZIEMER Customer Demo",
                              "email": CUSTOMER, "active": True}],
            }]})
            try:
                invitation = invite_from_held_mail(api, rehearsal)
            except RuntimeError as error:
                if not str(error).startswith(("No matching held-mail message", "No held-mail entries")):
                    raise
                invitation = issue_invitation(api, rehearsal, token)
            link = hosted.Portal()
            link.send(PORTAL + f"/erp-customers/invitations/{invitation[0]}/accept",
                      {"token": invitation[1], "password": state["customer"]})
            link.close()
        customer = sign_in(stack, fields(state, "customer"))
        path = provision_sample(customer, business, state)
        verify_access(business, customer, rehearsal, path)
        if "expires" not in state:
            state["expires"] = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")
            save(state)
    print("Both password-only logins, scoped permissions, sample request, message and PDF verified.", file=sys.stderr)


def issue_invitation(api, rehearsal, token):
    machine_call(rehearsal, token, "/customer-invitations",
                 {"customerNumber": CUSTOMER_NUMBER, "contactReference": CONTACT,
                  "isPrimary": True, "resend": True}, (201,))
    return invite_from_held_mail(api, rehearsal)


def invite_from_held_mail(api, rehearsal):
    stage.protected(hosted.BUNDLE, directory=True)
    for name in stage.BUNDLE:
        stage.protected(hosted.BUNDLE / name)
    with stage.readable_capture_bundle(hosted.BUNDLE) as bundle:
        parsed = urlsplit(hosted.capture(api, bundle, rehearsal["tenant"], SLUG,
                                         rehearsal["company"], CUSTOMER, "invite"))
    return hosted.uuid(parsed.path.rsplit("/", 1)[-1]), parsed.fragment


def provision_sample(customer, business, state):
    if "request" not in state:
        _, result = customer.send(PORTAL + "/requests", {"title": TITLE,
            "description": "Fiktiver Servicefall zur Vorführung des ZIEMER-Kundenportals.", "email": CUSTOMER},
            (201,), key=str(uuid5(NAMESPACE_URL, hosted.ORIGIN + "/" + SLUG + "/external-demo/request")))
        state["request"] = hosted.uuid(result["id"])
        save(state)
    request = hosted.uuid(state["request"])
    path = "/requests/" + request
    business.send(PORTAL + "/rooms/customer?requestId=" + request, {"body": REPLY},
                  (201,), key=str(uuid5(NAMESPACE_URL, request + "/demo-reply")))
    require(business.call(PORTAL + path)["id"] == request, "Business account cannot open the sample request")
    return path


def verify_identity_scope(rehearsal):
    tenant = hosted.uuid(rehearsal["tenant"])
    issuer = "urn:taskservice:local:v1"
    for email, expected_workforce in ((BUSINESS, True), (CUSTOMER, False)):
        rows = sql(f"""SELECT id FROM ts.native_accounts WHERE email='{email}' AND NOT platform_admin
                      AND NOT erp_managed AND workforce={'true' if expected_workforce else 'false'};""")
        require(len(rows) == 1, "The native identity is not in the expected role")
        subject = sha256(f"{len(issuer)}:{issuer}{hosted.uuid(rows[0])}".encode()).hexdigest()
        memberships = sql(f"SELECT tenant_id::text || ':' || role FROM ts.members WHERE subject_key='{subject}' AND active;")
        grants = sql(f"""
            SELECT g.tenant_id::text || ':' || c.external_number
            FROM ts.erp_customer_grants g JOIN ts.erp_customers c ON c.tenant_id=g.tenant_id AND c.id=g.customer_id
            WHERE g.subject_key='{subject}' AND g.revoked_at IS NULL;
        """)
        require(memberships == ([tenant + ":admin"] if expected_workforce else []), "Unexpected workforce scope")
        require(grants == ([] if expected_workforce else [tenant + ":" + CUSTOMER_NUMBER]), "Unexpected customer scope")


def verify_access(business, customer, rehearsal, path):
    verify_identity_scope(rehearsal)
    with ExitStack() as stack:
        platform_identity = hosted.hosted.smoke.credentials("platform")
        probe = hosted.Portal(True)
        require(not probe.login({**platform_identity, "code": None}), "Platform password-only login was accepted")
        platform = sign_in(stack, hosted.hosted.smoke.credentials("platform"))
        platform.call("/platform/overview")
    for portal in (business, customer):
        portal.call("/platform/overview", 403)
        portal.call("/tenants/" + hosted.api("/api/v1/demo")["standalone"] + "/team", 403)
        require(portal.call("/session")["mailEnabled"] is False, "Outbound mail setting changed")
    customer.call(PORTAL + "/team", 403)
    customer.call(PORTAL + "/requests/" + hosted.uuid(rehearsal["request"]), 404)
    require(customer.call(PORTAL + path)["title"] == TITLE, "Customer sample is unavailable")
    room = customer.call(PORTAL + "/rooms/customer?requestId=" + path.rsplit("/", 1)[-1])
    require(sum(message["body"] == REPLY for message in room["items"]) == 1, "Sample message is missing or duplicated")
    documents = customer.call(PORTAL + "/erp-documents")["items"]
    require(len(documents) == 1 and documents[0]["title"] == DOC_TITLE, "Unexpected customer document scope")
    document = quote(documents[0]["reference"], safe="")
    with customer.http.open(Request(hosted.ORIGIN + "/api/v1" + PORTAL + "/erp-documents/" + document + "?download=true",
                                    headers={"User-Agent": "curl/8.0.1"}), timeout=15) as result:
        require(result.headers.get_content_type() == hosted.PDF_TYPE and result.read(5) == b"%PDF-",
                "Dedicated sample PDF could not be downloaded")


def demo_password():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(14))


def rotate_passwords(rehearsal, state):
    require(not state["revoked"], "A revoked demo identity cannot be rotated")
    require("request" in state and "expires" in state and
            datetime.fromisoformat(state["expires"]) > datetime.now(timezone.utc),
            "Rotation requires both active accounts and the original demo deadline")
    path = "/requests/" + hosted.uuid(state["request"])
    verify_identity_scope(rehearsal)
    pending = state.get("passwordRotation")
    if pending is None and not state.get("passwordRotationComplete"):
        business = demo_password()
        customer = demo_password()
        while customer == business or customer in (state["business"], state["customer"]):
            customer = demo_password()
        while business in (state["business"], state["customer"], customer):
            business = demo_password()
        pending = {"business": business, "customer": customer}
        state["passwordRotation"] = pending
        save(state)

    if pending is not None:
        for kind, email in (("business", BUSINESS), ("customer", CUSTOMER)):
            account_command("recover", email, pending[kind])
        require(sql(f"""
            SELECT count(*) FROM ts.native_sessions s JOIN ts.native_accounts a ON a.id=s.account_id
            WHERE a.email IN ('{BUSINESS}','{CUSTOMER}') AND s.revoked_at IS NULL;
        """) == ["0"], "Previously issued sessions were not all revoked")
        for kind in ("business", "customer"):
            require(not hosted.Portal(kind == "business").login(fields(state, kind)),
                    "A previously issued password was accepted")

    with ExitStack() as stack:
        current = pending if pending is not None else state
        business = sign_in(stack, fields(current, "business"))
        customer = sign_in(stack, fields(current, "customer"))
        require(business.call(PORTAL)["role"] == "admin", "Business demo role changed")
        verify_access(business, customer, rehearsal, path)

    if pending is not None:
        state.update(pending)
        del state["passwordRotation"]
        state["passwordRotationComplete"] = True
        save(state)
    print("Both replacement passwords and existing demo permissions verified. Previous passwords and sessions invalidated.",
          file=sys.stderr)


def revoke(state, kind):
    require(kind in ("business", "customer"), "Unknown revocation target")
    name = BUSINESS if kind == "business" else CUSTOMER
    require(name in identity_rows(), "The dedicated identity has not been provisioned")
    if kind not in state["revoked"]:
        # Native recovery rotates the password and immediately revokes every session for this identity.
        account_command("recover", name, secrets.token_urlsafe(48))
        state["revoked"].append(kind)
        save(state)
    require(not hosted.Portal(kind == "business").login(fields(state, kind)), "Revoked password still accepted")
    other = "customer" if kind == "business" else "business"
    other_email = CUSTOMER if other == "customer" else BUSINESS
    if other not in state["revoked"] and other_email in identity_rows():
        with ExitStack() as stack:
            sign_in(stack, fields(state, other))
    print("Selected demo identity revoked through native credential recovery.", file=sys.stderr)


def main(action, certificate=None):
    api, rehearsal = setup()
    if action == "relay":
        require("passwordRotation" not in get_state(), "Complete the pending password rotation first")
        print(json.dumps(hosted.relay_fixture(rehearsal)))
        return
    require(stage.metadata(STATE) is not None, "External demo provisioning has not started")
    state = get_state()
    require(action == "rotate-passwords" or "passwordRotation" not in state,
            "Complete the pending password rotation first")
    if action in ("provision", "rotate-passwords"):
        require(certificate is not None, "A recipient certificate is required")
        if action == "rotate-passwords":
            rotate_passwords(rehearsal, state)
        else:
            provision(api, rehearsal, state)
        print("Manual revocation due " + state["expires"], file=sys.stderr)
        payload = {"tenant": hosted.COMPANY, "locale": "de", "manualRevocationDueUtc": state["expires"],
                   "business": fields(state, "business"), "customer": fields(state, "customer")}
        sys.stdout.buffer.write(hosted.checked(("openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm",
                                                "-outform", "DER", "-recip", certificate,
                                                "-keyopt", "rsa_padding_mode:oaep", "-keyopt", "rsa_oaep_md:sha256"),
                                               json.dumps(payload).encode(), operation="Recipient-only credential encryption"))
    elif action in ("revoke-business", "revoke-customer"):
        revoke(state, action.removeprefix("revoke-"))
    else:
        raise ValueError("Invalid external demo operation")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception as error:
        # Fixed operator labels are safe. Unanticipated exceptions may contain private data.
        if isinstance(error, (stage.GateError, HostOperationError)):
            print(str(error), file=sys.stderr)
        else:
            print("External demo operation stopped: " + type(error).__name__, file=sys.stderr)
        sys.exit(1)
