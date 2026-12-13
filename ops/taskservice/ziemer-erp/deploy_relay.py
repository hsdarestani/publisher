"""Publish the dedicated synthetic Worker from the approved Publisher runner."""
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import secrets
import sys
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
from uuid import NAMESPACE_URL, uuid5

SCRIPT = "taskservice-ziemer-synthetic-relay"
OWNER_TAG = "publisher-taskservice-ziemer"
MODULES = ("relay-worker.mjs", "relay-core.mjs")
SUBDOMAIN = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
SCRIPTS = f"/scripts/{SCRIPT}"


class DeploymentError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


class Cloudflare:
    def __init__(self):
        account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        self.token = os.environ.get("CLOUDFLARE_WORKERS_API_TOKEN", "")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", account) or not self.token:
            raise DeploymentError("Set the Cloudflare account ID and Workers deployment token in Publisher production")
        self.base = f"https://api.cloudflare.com/client/v4/accounts/{account}/workers"
        self.http = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, method, path, data=None, content_type=None, *, optional=False):
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            request = Request(self.base + path, data=data, method=method, headers=headers)
            with self.http.open(request, timeout=30) as reply:
                value = json.load(reply)
        except HTTPError as error:
            if optional and error.code == HTTPStatus.NOT_FOUND:
                return None
            # Provider error messages and bodies may contain uploaded metadata.
            raise DeploymentError(f"Cloudflare {method} {path} failed with HTTP {error.code}") from None
        if value.get("success") is not True:
            raise DeploymentError(f"Cloudflare {method} {path} did not confirm success")
        return value["result"]

    def origin(self):
        domain = self.request("GET", "/subdomain")["subdomain"]
        if not re.fullmatch(SUBDOMAIN, domain):
            raise DeploymentError("An existing account workers.dev subdomain is required")
        return f"https://{SCRIPT}.{domain}.workers.dev"


def canary_binding(relay):
    doc = {
        "id": relay["document"], "title": "Synthetic TaskService ERP Invoice",
        "category": "invoice", "issuedOn": "2026-01-01",
        "customerNumber": "ZIEMER-CANARY", "contacts": [{"reference": "ziemer-canary", "role": "primary"}],
    }
    binding = {name: relay[name] for name in ("installation", "tenant", "tenantReference", "secret")}
    binding["documents"] = [doc]
    return binding


def upload(directory, relay, tags):
    metadata = {
        "main_module": MODULES[0],
        "compatibility_date": "2025-01-01",
        "compatibility_flags": ["nodejs_compat"],
        "logpush": False,
        "observability": {"enabled": False},
        "tail_consumers": [],
        "tags": tags,
        "bindings": [
            {"type": "plain_text", "name": "RELAY_ORIGIN", "text": relay["origin"]},
            {"type": "secret_text", "name": "RELAY_BINDINGS", "text": json.dumps([canary_binding(relay)])},
        ],
    }
    boundary = "publisher-" + secrets.token_hex(16)

    def part(name, mime, body, filename=""):
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if filename:
            disposition += f'; filename="{filename}"'
        return f"--{boundary}\r\n{disposition}\r\nContent-Type: {mime}\r\n\r\n".encode() + body + b"\r\n"

    payload = [part("metadata", "application/json", json.dumps(metadata).encode())]
    for name in MODULES:
        payload.append(part(name, "application/javascript+module", (directory / name).read_bytes(), name))
    payload.append(f"--{boundary}--\r\n".encode())
    return b"".join(payload), f"multipart/form-data; boundary={boundary}"


def deploy(cf, directory, relay):
    if relay["synthetic"] is not True or relay["origin"] != cf.origin():
        raise DeploymentError("Host canary does not match the authorized synthetic Worker origin")
    tags = [OWNER_TAG, "installation-" + relay["installation"]]
    existing = cf.request("GET", SCRIPTS + "/script-settings", optional=True)
    if existing is not None and not set(tags).issubset(existing.get("tags", [])):
        raise DeploymentError("The Worker name is already in use for a different deployment")
    body, mime = upload(directory, relay, tags)
    cf.request("PUT", SCRIPTS, body, mime)
    cf.request("POST", SCRIPTS + "/subdomain",
               json.dumps({"enabled": True, "previews_enabled": False}).encode(), "application/json")
    route = cf.request("GET", SCRIPTS + "/subdomain")
    if route.get("enabled") is not True or route.get("previews_enabled") is not False:
        raise DeploymentError("Cloudflare did not confirm the public route with previews disabled")
    print("CLOUDFLARE_SYNTHETIC_RELAY=published", flush=True)


def bind_hosted_demo(cf, fixture):
    canary, binding = fixture["canary"], fixture["binding"]
    if canary["synthetic"] is not True or cf.origin() != canary["origin"]:
        raise DeploymentError("Existing canary does not match the authorized Worker")
    tags = cf.request("GET", SCRIPTS + "/script-settings").get("tags", [])
    if not {OWNER_TAG, "installation-" + canary["installation"]}.issubset(tags):
        raise DeploymentError("Existing Relay is not the Publisher-managed canary")
    documents = binding["documents"]
    external = {
        "id": str(uuid5(NAMESPACE_URL, "https://taskservice.smarbiz.sbs/erp-smoke-c971072d1fae/external-demo/invoice")),
        "title": "Wartungsrechnung · ZIEMER-Demo", "category": "invoice", "issuedOn": "2026-12-10",
        "customerNumber": "ZIEMER-EXTERNAL-DEMO", "contacts": [{"reference": "external-demo", "role": "primary"}],
    }
    if (binding["tenant"] == canary["tenant"] or binding["installation"] == canary["installation"]
            or binding["secret"] == canary["secret"] or binding["tenantReference"] != "001"
            or len(documents) not in (1, 2) or documents[0]["customerNumber"] != "00040"
            or len(documents) == 2 and documents[1] != external):
        raise DeploymentError("Unexpected hosted synthetic binding")
    payload = {"name": "RELAY_BINDINGS", "type": "secret_text",
               "text": json.dumps([canary_binding(canary), binding])}
    cf.request("PUT", SCRIPTS + "/secrets", json.dumps(payload).encode(), "application/json")
    print("CLOUDFLARE_SYNTHETIC_DEMO_BINDING=updated", flush=True)


if __name__ == "__main__":
    try:
        cloudflare = Cloudflare()
        if sys.argv[1:] == ["origin"]:
            print(cloudflare.origin())
        elif len(sys.argv) == 3 and sys.argv[1] == "bind-hosted-demo":
            bind_hosted_demo(cloudflare, json.loads(Path(sys.argv[2]).read_bytes()))
        else:
            directory, candidate = map(Path, sys.argv[1:])
            relay = json.loads(candidate.read_bytes())
            if relay == {"alreadyApproved": True}:
                print("CLOUDFLARE_SYNTHETIC_RELAY=existing", flush=True)
            else:
                deploy(cloudflare, directory, relay)
    except DeploymentError as error:
        print(f"RELAY_DEPLOYMENT_BLOCKED: {error}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, URLError) as error:
        print(f"RELAY_DEPLOYMENT_BLOCKED: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
