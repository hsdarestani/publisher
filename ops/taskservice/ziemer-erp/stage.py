"""Prepare the root-owned ERP configuration for the synthetic hosted cutover."""
import base64
import hashlib
import hmac
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent))
from held_mail import COMPOSE, PORTAL, checked, runtime

CURRENT = "78288889d733cd9b6e2f5ac84e2283a20e5dbf44"
RELEASE = "b1dccde24fe1a2e42937167e1717fa6000e8f002"
HOME = Path("/etc/taskservice")
PRIVATE = HOME / "ziemer-erp"
RELAY_CONFIG = HOME / "ziemer-relay.json"
API_ENV = Path("secrets/api.env")
WORKER_ENV = Path("secrets/worker.env")
KEY_ID = "ziemer-synthetic"
MARKER = "# BEGIN Publisher ZIEMER synthetic ERP"
END = "# END Publisher ZIEMER synthetic ERP"
BUNDLE = ("HeldMail.dll", "HeldMail.deps.json", "HeldMail.runtimeconfig.json", "held_mail.py")


class GateError(Exception):
    pass


def require(condition, summary):
    if not condition:
        raise GateError(summary)


def protected(path, directory=False, exact=False):
    mode = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(kind(mode.st_mode) and mode.st_uid == 0 and not mode.st_mode & (0o077 if exact else 0o022),
            "Root-owned TaskService configuration permissions could not be verified")


def replace(path, contents, mode=0o600):
    if path.exists() and path.read_bytes() == contents and stat.S_IMODE(path.stat().st_mode) == mode:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            os.fchmod(pending.fileno(), mode)
            pending.write(contents)
            pending.flush()
            os.fsync(pending.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def encoded(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def key_bytes(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise ValueError("Invalid key")
    data = base64.urlsafe_b64decode(value + "=")
    if len(data) != 32 or encoded(data) != value:
        raise ValueError("Invalid key")
    return data


def policy(origin, identity):
    digest = encoded(hashlib.sha256(key_bytes(identity["management"])).digest())
    key_bytes(identity["signing"])
    require(identity["management"] != identity["signing"], "ERP signing and management keys must be distinct")
    return {
        "Erp__Enabled": "true",
        "Erp__Issuer": PORTAL,
        "Erp__AccessTokenKey": identity["signing"],
        f"Erp__Management__Credentials__{KEY_ID}__Scope": KEY_ID,
        f"Erp__Management__Credentials__{KEY_ID}__SecretSha256": digest,
        "Erp__Onboarding__Enabled": "true",
        "Erp__Onboarding__StaffLaunch": "true",
        "Erp__Onboarding__StaffRoles__service_admin": "admin",
        "Erp__Relay__Protocol": "synthetic-v1",
        "Erp__Relay__AllowedOrigins__0": origin,
        "Identity__CustomerLinksEnabled": "true",
    }


def managed_environment(existing, settings):
    lines = existing.splitlines()
    markers = [line for line in lines if line in (MARKER, END)]
    require(markers in ([], [MARKER, END]), "Unrecognized managed ERP configuration")
    if markers:
        start, end = lines.index(MARKER), lines.index(END)
        # Preserve subsequent company-specific bindings by stopping before any unrecognized change.
        managed = [line.split("=", 1)[0] for line in lines[start + 1:end] if "=" in line]
        require(set(managed) == set(settings) and end - start - 1 == len(settings),
                "Existing managed ERP configuration has unexpected keys")
        require(dict(line.split("=", 1) for line in lines[start + 1:end]) == settings,
                "Existing managed ERP configuration does not match approved staging identity")
        return existing
    for line in lines:
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=", line)
        if match:
            name = match[1].lower()
            require(not (name.startswith("erp__") or name == "identity__customerlinksenabled"),
                    "Existing ERP/customer-link configuration requires reconciliation")
    block = [MARKER, *(f"{key}={value}" for key, value in settings.items()), END]
    return existing.rstrip("\n") + "\n\n" + "\n".join(block) + "\n"


def approved_relay():
    require(RELAY_CONFIG.exists(), "Approved synthetic HTTPS Relay configuration missing on the host")
    protected(RELAY_CONFIG, exact=True)
    relay = json.loads(RELAY_CONFIG.read_text())
    require(relay.get("synthetic") is True, "Relay approval is limited to synthetic data")
    origin = relay["origin"]
    require(re.fullmatch(r"https://[a-z0-9][a-z0-9.-]{1,250}", origin) is not None
            and urlsplit(origin).hostname == origin[8:] and "." in origin[8:],
            "Relay must use a canonical HTTPS origin on port 443")
    for field in ("installation", "tenant", "document"):
        require(str(UUID(relay[field])) == relay[field], "Invalid synthetic Relay canary binding")
    require(re.fullmatch(r"[A-Za-z0-9_-]{1,48}", relay["tenantReference"]) is not None,
            "Invalid synthetic Relay canary tenant reference")
    key_bytes(relay["secret"])
    return relay


def relay_request(api, relay, operation, authorized=True):
    claims = {
        "audience": "erp-relay-synthetic-v1",
        "installation": relay["installation"], "tenant": relay["tenant"],
        "tenantReference": relay["tenantReference"],
        "customerNumber": "ZIEMER-CANARY", "contactReference": "ziemer-canary", "role": "primary",
        "categories": ["invoice"], "operation": operation,
        "document": relay["document"] if operation == "download" else None,
        "expires": int(time.time()) + 25,
    }
    payload = encoded(json.dumps(claims, separators=(",", ":")).encode())
    proof = encoded(hmac.digest(key_bytes(relay["secret"]), payload.encode(), "sha256"))
    route = (f'{relay["origin"]}/synthetic-relay/v1/installations/{relay["installation"]}'
             f'/tenants/{relay["tenant"]}/documents/{operation}')
    opts = f'url = "{route}"\n'
    if authorized:
        opts += f'header = "Authorization: Bearer {payload}.{proof}"\n'
    response = checked(("docker", "exec", "-i", api, "curl", "--silent", "--show-error", "--noproxy", "*",
                        "--proto", "=https", "--max-time", "8", "--max-filesize", "65536",
                        "--request", "POST", "--header", "Cache-Control: no-store",
                        "--write-out", "\n%{http_code}\n%{content_type}\n", "--config", "-"), opts.encode())
    body, status, content_type, _ = response.rsplit(b"\n", 3)
    return int(status), content_type, body


def verify_relay(api, relay):
    host = urlsplit(relay["origin"]).hostname
    require(host != "localhost", "Relay must resolve to a public address")
    dns = checked(("docker", "exec", api, "getent", "ahosts", host)).decode()
    addresses = {ip_address(line.split()[0]) for line in dns.splitlines() if line.strip()}
    require(addresses and all(addr.is_global and not addr.is_multicast for addr in addresses),
            "Relay DNS must resolve only to public addresses")
    status, _, _ = relay_request(api, relay, "list", authorized=False)
    require(status == 404, "Relay did not conceal its unauthenticated route")
    status, mime, body = relay_request(api, relay, "list")
    require(status == 200 and mime == b"application/json", "Signed synthetic Relay listing failed")
    metadata = json.loads(body)
    require(isinstance(metadata, list) and len(metadata) == 1
            and metadata[0].get("id") == relay["document"] and metadata[0].get("category") == "invoice",
            "Unexpected synthetic Relay canary metadata")
    status, mime, body = relay_request(api, relay, "download")
    require(status == 200 and mime == b"application/pdf" and body.startswith(b"%PDF-"),
            "Signed synthetic Relay PDF proof failed")


def service_id(service):
    value = checked((*COMPOSE, "ps", "-q", service)).decode().strip()
    require(re.fullmatch(r"[0-9a-f]{12,64}", value) is not None, "TaskService service unavailable")
    return value


def host_gates(api, worker):
    label = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
    revisions = {checked(("docker", "inspect", "-f", label, cid)).decode().strip() for cid in (api, worker)}
    require(revisions in ({CURRENT}, {RELEASE}), "Unexpected running API or worker revision")
    checked(("docker", "exec", api, "sh", "-ec",
             'test "$Demo__Enabled" = true && test "$Identity__Mode" = native && '
             'test "$PublicBaseUrl" = https://taskservice.smarbiz.sbs && test "$Mail__DeliveryMode" = disabled'))
    checked(("docker", "exec", worker, "sh", "-ec", 'test "$Mail__DeliveryMode" = disabled'))
    get = ("curl", "-fsS", "--noproxy", "*", "--proto", "=https", "--max-time", "10")
    session = json.loads(checked((*get, PORTAL + "/api/v1/session")))
    expected = {"demo": True, "native": True, "mailEnabled": False, "signedIn": False}
    require(all(session.get(key) is value for key, value in expected.items()),
            "Public session did not confirm the native synthetic demo and held mail")
    check = (*get, "-o", "/dev/null", PORTAL + "/health/ready")
    checked(check)
    checked(("docker", "compose", "--project-directory", "/opt/aplus-publisher", "exec", "-T", "web",
             "curl", "-fsS", "--max-time", "8", "-o", "/dev/null", "http://127.0.0.1:8000/healthz/"))
    cg = Path("/sys/fs/cgroup/taskservice.slice")
    free = int((cg / "memory.max").read_text()) - int((cg / "memory.current").read_text())
    available = int(re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)[1])
    require(free >= 192 * 1024**2 and available >= 384 * 1024, "Held-mail verification lacks host or slice capacity")
    return revisions.pop()


def compose_environment(settings):
    services = json.loads(checked((*COMPOSE, "config", "--format", "json")))["services"]
    api, worker = (services[service]["environment"] for service in ("api", "worker"))
    require(api.get("Demo__Enabled") == "true" and api.get("Identity__Mode") == "native"
            and api.get("PublicBaseUrl") == PORTAL
            and api.get("Mail__DeliveryMode") == worker.get("Mail__DeliveryMode") == "disabled",
            "Next Compose start would change native demo mode or held mail")
    require(all(api.get(key) == value for key, value in settings.items())
            and all(key.lower() not in {name.lower() for name in settings} for key in worker),
            "ERP settings did not resolve as API-only Compose configuration")
    require(all(api.get(f"ConnectionStrings__{name}") for name in ("Runtime", "Platform")),
            "TaskService runtime or platform database role is missing")
    if settings:
        require({key.lower() for key in api if key.lower().startswith("erp__")}
                == {key.lower() for key in settings if key.lower().startswith("erp__")},
                "Unexpected ERP activation settings exist in the Compose configuration")


def main():
    require(os.geteuid() == 0 and Path.cwd() == Path("/opt/taskservice"), "Authorized TaskService host required")
    for location in (Path.cwd(), HOME, API_ENV.parent):
        protected(location, directory=True)
    for location in (API_ENV, WORKER_ENV):
        protected(location, exact=True)
    api, worker = (service_id(service) for service in ("api", "worker"))
    revision = host_gates(api, worker)
    compose_environment({})
    print(f"HOSTED_API_WORKER={revision} DEMO_MAIL=held COHOST=healthy", flush=True)

    relay = approved_relay()
    verify_relay(api, relay)
    print("SYNTHETIC_HTTPS_RELAY=signed_metadata_and_pdf_verified", flush=True)

    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    protected(PRIVATE, directory=True, exact=True)
    capture = PRIVATE / "capture"
    capture.mkdir(mode=0o755, exist_ok=True)
    protected(capture, directory=True)
    for name in BUNDLE:
        if (capture / name).is_symlink():
            raise GateError("Unexpected capture helper symbolic link")
        replace(capture / name, Path(__file__).with_name(name).read_bytes(), 0o644)
    runtime(api, capture, ("verify",))
    print("PRIVATE_HELD_MAIL=live_keyring_verified CAPTURE_SCOPE=synthetic_tenant_only", flush=True)

    identity_path = PRIVATE / "identity.json"
    if identity_path.exists() or identity_path.is_symlink():
        protected(identity_path, exact=True)
        identity = json.loads(identity_path.read_text())
    else:
        identity = {name: secrets.token_urlsafe(32) for name in ("management", "signing")}
        replace(identity_path, json.dumps(identity).encode())
    settings = policy(relay["origin"], identity)
    source = API_ENV.read_bytes()
    target = managed_environment(source.decode(), settings).encode()
    mode = stat.S_IMODE(API_ENV.stat().st_mode)
    replace(API_ENV, target, mode)
    try:
        compose_environment(settings)
    except BaseException:
        replace(API_ENV, source, mode)
        raise
    print(f"ERP_PREDEPLOY_CONFIGURATION=verified TARGET_RELEASE={RELEASE}", flush=True)
    print("ERP_INSTALLATION_TENANT_AND_MAIL_JOURNEY=post_deployment", flush=True)


if __name__ == "__main__":
    try:
        main()
    except GateError as error:
        print(f"STAGING_BLOCKED: {error}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, AttributeError) as error:
        print(f"STAGING_BLOCKED: TaskService host gate failed ({type(error).__name__})", file=sys.stderr)
        sys.exit(1)
