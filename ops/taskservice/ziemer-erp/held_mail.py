"""Private adapter for the existing synthetic connector mailbox contract."""
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

PORTAL = "https://taskservice.smarbiz.sbs"
COMPOSE = ("docker", "compose", "-p", "taskservice", "-f", "compose.yaml",
           "-f", "compose-lowmem.experimental.yaml")
SUBJECTS = {
    "invite": "Einladung zum TaskService-Kundenportal",
    "magic": "TaskService-Anmeldelink",
    "recovery": "TaskService-Passwort zurücksetzen",
    "self-registration": "E-Mail-Adresse für das Kundenportal bestätigen",
    "prospect": "Bitte bestätigen Sie Ihre Serviceanfrage",
}
ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
RECIPIENT = r"ziemer-erp-[a-z0-9-]{1,48}@taskservice-demo\.invalid"


class HostOperationError(RuntimeError):
    """Report a fixed operation label and exit status, never command output."""

    def __init__(self, operation, status):
        self.operation = operation
        self.status = status
        super().__init__(f"{operation} failed (status={status})")


def checked(command, data=None, timeout=16, *, operation="Host operation"):
    try:
        result = subprocess.run(command, input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise HostOperationError(operation, "timeout") from None
    except OSError:
        raise HostOperationError(operation, "unavailable") from None
    if result.returncode:
        raise HostOperationError(operation, result.returncode)
    return result.stdout


def runtime(api, bundle, args, data=None):
    mount = "{{range .Mounts}}{{if eq .Destination \"/var/lib/taskservice/keys\"}}{{.Type}}:{{.Name}}{{end}}{{end}}"
    if checked(("docker", "inspect", "-f", mount, api), operation="Held-mail key-volume inspection").strip() != b"volume:taskservice_keys":
        raise RuntimeError("Unexpected TaskService key volume")
    image = checked(("docker", "inspect", "-f", "{{.Image}}", api), operation="Held-mail image inspection").decode().strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise RuntimeError("Unexpected TaskService image ID")
    return checked((
        "docker", "run", "--rm", "-i", "--pull", "never", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "app",
        "--cgroup-parent", "taskservice.slice", "--memory", "96m", "--memory-swap", "96m",
        "--cpus", "0.25", "--pids-limit", "40", "--log-driver", "none",
        "--mount", "type=volume,source=taskservice_keys,target=/keys,readonly",
        "--mount", f"type=bind,source={bundle},target=/capture,readonly",
        "--entrypoint", "dotnet", image, "/capture/HeldMail.dll", *args,
    ), data, timeout=24, operation="Held-mail helper verification" if args == ("verify",) else "Held-mail helper capture")


def valid_link(url, slug, purpose):
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,512}", url):
        return False
    parsed = urlsplit(url)
    portal = f"/unternehmen/{slug}"
    if parsed.scheme != "https" or parsed.netloc != "taskservice.smarbiz.sbs":
        return False
    if purpose in ("magic", "recovery"):
        query = urlencode({"link": purpose, "returnTo": portal + "/konto"})
        return (parsed.path == "/anmelden" and parsed.query.lower() == query.lower()
                and re.fullmatch(ID + r"\.[0-9a-f]{64}", parsed.fragment) is not None)
    paths = {
        "invite": rf"{portal}/kundeneinladung/{ID}",
        "self-registration": rf"{portal}/kundenregistrierung/{ID}",
        "prospect": rf"{portal}/anfragen/{ID}/bestaetigen",
    }
    return (re.fullmatch(paths[purpose], parsed.path) is not None
            and parsed.query == ("interessent=1" if purpose == "prospect" else "")
            and re.fullmatch(r"[0-9a-f]{64}", parsed.fragment) is not None)


def capture(api, bundle, tenant, slug, company, recipient, purpose):
    tenant, company = (str(UUID(value)) for value in (tenant, company))
    if (not re.fullmatch(r"erp-smoke-[a-f0-9]{12}", slug)
            or not re.fullmatch(RECIPIENT, recipient) or purpose not in SUBJECTS):
        raise ValueError("Invalid synthetic capture scope")
    # Limit reads to the active, mapped synthetic tenant and a short held-mail window.
    sql = f"""
        SELECT o.payload FROM ts.outbox o
        JOIN ts.tenants t ON t.id = o.tenant_id
        JOIN ts.companies c ON c.id = t.company_id
        JOIN ts.erp_tenant_links l ON l.tenant_id = t.id AND l.company_id = c.id
        WHERE t.id = '{tenant}' AND c.id = '{company}' AND t.active AND c.active
          AND t.slug = '{slug}' AND c.external_scope = 'ziemer-synthetic'
          AND c.external_reference = 'synthetic-ziemer-erp-edition'
          AND o.kind = 'mail_held' AND o.available_at > now() - interval '48 hours'
        ORDER BY o.available_at DESC, o.id DESC LIMIT 40
    """
    encrypted = checked((*COMPOSE, "exec", "-T", "db", "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                         "-U", "postgres", "-d", "taskservice", "-c", sql),
                        operation="Held-mail scoped outbox query").decode().splitlines()
    if not encrypted:
        raise RuntimeError(f"No held-mail entries in synthetic scope (purpose={purpose})")
    try:
        output = runtime(api, bundle, (), json.dumps({
            "Recipient": recipient, "Subject": SUBJECTS[purpose], "Payloads": encrypted,
        }).encode() + b"\n")
    except HostOperationError as error:
        # Distinguish the existing helper's no-match exit code from host/runtime errors.
        if error.status == 3:
            raise RuntimeError(f"No matching held-mail message (purpose={purpose}, candidates={len(encrypted)})") from None
        raise RuntimeError(f"{error} (purpose={purpose}, candidates={len(encrypted)})") from None
    try:
        url = json.loads(output)
    except (ValueError, UnicodeError):
        raise RuntimeError("Held-mail helper returned invalid JSON") from None
    if not valid_link(url, slug, purpose):
        raise RuntimeError("Unexpected synthetic link")
    return url


def mailbox(api, bundle, tenant, slug, company, recipients, key):
    """Return a loopback-only server for use alongside one protected connector run."""
    if (not re.fullmatch(r"erp-smoke-[a-f0-9]{12}", slug)
            or not 1 <= len(recipients) <= 12
            or any(not re.fullmatch(RECIPIENT, address) for address in recipients)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", key)):
        raise ValueError("Invalid synthetic mailbox scope")
    recipients = frozenset(recipients)
    bearer = ("Bearer " + key).encode("ascii")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            try:
                request = urlsplit(self.path)
                query = parse_qs(request.query, strict_parsing=True, max_num_fields=2)
                if (request.path != "/" or request.netloc or request.scheme or request.fragment
                        or not hmac.compare_digest(self.headers.get("Authorization", "").encode(), bearer)
                        or set(query) != {"email", "purpose"}):
                    raise ValueError
                [recipient], [purpose] = query["email"], query["purpose"]
                if recipient not in recipients or purpose not in SUBJECTS:
                    raise ValueError
                url = capture(api, bundle, tenant, slug, company, recipient, purpose)
            except (ValueError, RuntimeError, subprocess.SubprocessError, OSError):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps({"url": url}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Mailbox(HTTPServer):
        timeout = 5

        def get_request(self):
            client, address = super().get_request()
            client.settimeout(4)
            return client, address

    return Mailbox(("127.0.0.1", 0), Handler)
