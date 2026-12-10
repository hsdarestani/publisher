"""Prepare the root-owned ERP configuration for the synthetic hosted cutover."""
import base64
from contextlib import contextmanager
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
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from held_mail import COMPOSE, PORTAL, checked, runtime

CURRENT = "78288889d733cd9b6e2f5ac84e2283a20e5dbf44"
RELEASE = "b1dccde24fe1a2e42937167e1717fa6000e8f002"
HOME = Path("/etc/taskservice")
PROJECT = Path("/opt/taskservice")
PRIVATE = HOME / "ziemer-erp"
RELAY_CONFIG = HOME / "ziemer-relay.json"
RELAY_CANDIDATE = PRIVATE / "relay-candidate.json"
MANAGED_RELAY_ORIGIN = r"https://taskservice-ziemer-synthetic-relay\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.workers\.dev"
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
    mode = metadata(path)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(mode is not None and kind(mode.st_mode) and mode.st_uid == 0
            and not mode.st_mode & (0o077 if exact else 0o022),
            "Root-owned TaskService configuration permissions could not be verified: "
            + describe(path, mode))


@contextmanager
def readable_capture_bundle(source):
    """Expose only the compiled helper to the unprivileged, offline container."""
    protected(PRIVATE, directory=True, exact=True)
    protected(source, directory=True)
    with tempfile.TemporaryDirectory(prefix="capture-run-", dir=PRIVATE) as scratch:
        bundle = Path(scratch)
        # The protected SSH runner uses umask 077. A bind-mounted directory
        # must nevertheless be traversable by the container's app user.
        bundle.chmod(0o755)
        for name in BUNDLE:
            if name == "held_mail.py":
                continue
            artifact = source / name
            protected(artifact)
            require(artifact.stat().st_size > 0, "Empty compiled held-mail helper")
            replace(bundle / name, artifact.read_bytes(), 0o644)
        yield bundle


def metadata(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def describe(path, info):
    if info is None:
        return f"path={path.absolute()} status=missing"
    return (f"path={path.absolute()} uid={info.st_uid} gid={info.st_gid} "
            f"mode={stat.S_IMODE(info.st_mode):04o} type={stat.filemode(info.st_mode)[0]}")


def legacy_project_owner(info):
    # The original pilot extracted the Ubuntu Actions runner's archive as root,
    # including its top-level "." entry. Change only that known directory inode.
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == 1001
            and stat.S_IMODE(info.st_mode) == 0o755)


def exposed_compose_env(info):
    # Compose reads these on the host as root. The containers receive their
    # environment values, so removing group/other read bits needs no restart.
    return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) in (0o640, 0o644))


def repair_existing(path, eligible, *, directory=False):
    observed = metadata(path)
    if observed is None or not eligible(observed):
        return
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        actual = os.fstat(fd)
        require(os.path.samestat(observed, actual) and eligible(actual),
                "Configuration changed during permission repair: " + describe(path, actual))
        if directory:
            os.fchown(fd, 0, -1)
        else:
            os.fchmod(fd, stat.S_IMODE(actual.st_mode) & 0o700)
        print("CONFIG_PERMISSION_REPAIRED " + describe(path, os.fstat(fd)), flush=True)
    finally:
        os.close(fd)


def check_configuration_paths(repair, api, worker):
    if repair:
        repair_existing(PROJECT, legacy_project_owner, directory=True)
    for location in (PROJECT, HOME, API_ENV.parent):
        protected(location, directory=True)
    for location in (API_ENV, WORKER_ENV):
        if repair:
            info = metadata(location)
            if info is not None and exposed_compose_env(info):
                fmt = '{{range .Mounts}}{{if eq .Type "bind"}}{{println .Source}}{{end}}{{end}}'
                sources = checked(("docker", "inspect", "-f", fmt, api, worker)).decode().splitlines()
                path = location.absolute()
                require(not any(path.is_relative_to(Path(source)) for source in sources if source),
                        "A running TaskService service binds this env path: " + describe(location, info))
                repair_existing(location, exposed_compose_env)
        protected(location, exact=True)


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
    require(metadata(RELAY_CONFIG) is not None,
            "Approved synthetic HTTPS Relay configuration missing on the host: " + str(RELAY_CONFIG))
    return read_relay(RELAY_CONFIG)


def read_relay(path):
    protected(path, exact=True)
    require(stat.S_IMODE(path.stat().st_mode) == 0o600, "Relay configuration must have mode 0600")
    relay = json.loads(path.read_text())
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


def prepare_relay(origin):
    require(os.geteuid() == 0 and Path.cwd() == PROJECT, "Authorized TaskService host required")
    require(re.fullmatch(MANAGED_RELAY_ORIGIN, origin) is not None, "Unexpected managed Relay origin")
    protected(HOME, directory=True)
    verify_demo_services(service_id("api"), service_id("worker"))
    if metadata(RELAY_CONFIG) is not None:
        require(approved_relay()["origin"] == origin, "Existing approved Relay targets another origin")
        return {"alreadyApproved": True}
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    protected(PRIVATE, directory=True, exact=True)
    if metadata(RELAY_CANDIDATE) is None:
        relay = {"synthetic": True, "origin": origin, "tenantReference": "ziemer-synthetic-canary",
                 "secret": secrets.token_urlsafe(32),
                 **{field: str(uuid4()) for field in ("installation", "tenant", "document")}}
        replace(RELAY_CANDIDATE, json.dumps(relay).encode())
    relay = read_relay(RELAY_CANDIDATE)
    require(relay["origin"] == origin, "Pending Relay targets another origin")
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
                        "--write-out", "\n%{http_code}\n%{content_type}\n%header{content-length}\n"
                        "%header{content-encoding}\n%header{transfer-encoding}\n",
                        "--config", "-"), opts.encode())
    body, status, content_type, length, encoding, transfer, _ = response.rsplit(b"\n", 6)
    if status == b"200":
        require(length == str(len(body)).encode() and not encoding and not transfer,
                "Relay response must have an exact Content-Length with no compression or chunking")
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


def verify_new_relay(api, relay):
    deadline = time.monotonic() + 55
    while True:
        try:
            verify_relay(api, relay)
            return
        except (GateError, OSError, RuntimeError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(5)


def service_id(service):
    # Find the already-running stack even when its host configuration fails
    # the ownership check. No Compose files are loaded to authorize a repair.
    value = checked(("docker", "ps", "-q", "--filter", "label=com.docker.compose.project=taskservice",
                     "--filter", f"label=com.docker.compose.service={service}")).decode().strip()
    require(re.fullmatch(r"[0-9a-f]{12,64}", value) is not None, "TaskService service unavailable")
    return value


def verify_demo_services(api, worker, revision=None):
    label = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
    revisions = {checked(("docker", "inspect", "-f", label, cid)).decode().strip() for cid in (api, worker)}
    allowed = ({revision},) if revision else ({CURRENT}, {RELEASE})
    require(revisions in allowed, "Unexpected running API or worker revision")
    checked(("docker", "exec", api, "sh", "-ec",
             'test "$Demo__Enabled" = true && test "$Identity__Mode" = native && '
             'test "$PublicBaseUrl" = https://taskservice.smarbiz.sbs && test "$Mail__DeliveryMode" = disabled'))
    checked(("docker", "exec", worker, "sh", "-ec", 'test "$Mail__DeliveryMode" = disabled'))
    return revisions.pop()


def host_gates(api, worker):
    revision = verify_demo_services(api, worker)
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
    return revision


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


def main(repair=False, approve_managed_relay=False):
    require(os.geteuid() == 0 and Path.cwd() == PROJECT, "Authorized TaskService host required")
    for location in (PROJECT, HOME, API_ENV.parent, API_ENV, WORKER_ENV, RELAY_CONFIG,
                     PRIVATE, PRIVATE / "identity.json", PRIVATE / "capture"):
        print("CONFIG_PERMISSION " + describe(location, metadata(location)), flush=True)
    api, worker = (service_id(service) for service in ("api", "worker"))
    revision = host_gates(api, worker)
    print(f"HOSTED_API_WORKER={revision} DEMO_MAIL=held COHOST=healthy", flush=True)

    # Probe both prerequisites in one dispatch. A failed Relay probe still
    # yields held-mail evidence, with no persistent helper or ERP config writes.
    failures = []
    with probe(failures, "COMPOSE_PERMISSION_AND_ENV", "verified"):
        check_configuration_paths(repair, api, worker)
        compose_environment({})
    candidate = approve_managed_relay and metadata(RELAY_CONFIG) is None
    with probe(failures, "SYNTHETIC_HTTPS_RELAY", "signed_metadata_and_pdf_verified"):
        protected(HOME, directory=True)
        if candidate:
            protected(PRIVATE, directory=True, exact=True)
            relay = read_relay(RELAY_CANDIDATE)
            require(re.fullmatch(MANAGED_RELAY_ORIGIN, relay["origin"]) is not None, "Unexpected managed Relay origin")
            verify_new_relay(api, relay)
        else:
            relay = approved_relay()
            verify_relay(api, relay)
    with probe(failures, "PRIVATE_HELD_MAIL", "live_keyring_verified CAPTURE_SCOPE=synthetic_tenant_only"):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as scratch:
            bundle = Path(scratch)
            bundle.chmod(0o755)
            for name in BUNDLE:
                replace(bundle / name, Path(__file__).with_name(name).read_bytes(), 0o644)
            runtime(api, bundle, ("verify",))
    require(not failures, "Required preflight failed: " + ", ".join(failures))
    if candidate:
        require(metadata(RELAY_CONFIG) is None, "Existing approved Relay appeared during verification")
        replace(RELAY_CONFIG, json.dumps(relay).encode())
        RELAY_CANDIDATE.unlink()
        print("RELAY_HOST_CONFIGURATION=installed path=/etc/taskservice/ziemer-relay.json mode=0600", flush=True)

    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    protected(PRIVATE, directory=True, exact=True)
    capture = PRIVATE / "capture"
    capture.mkdir(mode=0o755, exist_ok=True)
    protected(capture, directory=True)
    for name in BUNDLE:
        if (capture / name).is_symlink():
            raise GateError("Unexpected capture helper symbolic link")
        replace(capture / name, Path(__file__).with_name(name).read_bytes(), 0o644)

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


@contextmanager
def probe(failures, name, success):
    try:
        yield
    except GateError as error:
        failures.append(name)
        print(f"{name}=blocked REASON={error}", flush=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, AttributeError) as error:
        failures.append(name)
        print(f"{name}=blocked REASON={type(error).__name__}", flush=True)
    else:
        print(f"{name}={success}", flush=True)


if __name__ == "__main__":
    try:
        args = sys.argv[1:]
        if len(args) == 2 and args[0] == "--prepare-relay":
            # Only the workflow's permission-restricted runner file receives stdout here.
            print(json.dumps(prepare_relay(args[1])))
        else:
            require(set(args) <= {"--repair-permissions", "--approve-managed-relay"}, "Unsupported staging argument")
            main(repair="--repair-permissions" in args, approve_managed_relay="--approve-managed-relay" in args)
    except GateError as error:
        print(f"STAGING_BLOCKED: {error}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, AttributeError) as error:
        print(f"STAGING_BLOCKED: TaskService host gate failed ({type(error).__name__})", file=sys.stderr)
        sys.exit(1)
