"""Capture published synthetic ERP routes with short-lived hosted sessions."""
import json
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

ORIGIN = "https://taskservice.smarbiz.sbs"


def capture(browser, fixture, output):
    result = fixture["result"]
    slug = result["slug"]
    assert re.fullmatch(r"erp-smoke-[a-f0-9]{12}", slug)
    request, prospect = (str(UUID(result[name])) for name in ("request", "prospectRequest"))
    base = "/unternehmen/" + slug
    routes = {
        "kundenportal": base + "/konto",
        "erp-betrieb": base + "/betrieb",
        "erp-antwort": base + "/anfragen/" + request + "?ansicht=konto",
        "selbstregistrierung": base + "/kundenregistrierung",
        "interessent-konvertiert": base + "/anfragen/" + prospect + "?ansicht=konto",
    }
    for name, role in (("kundenportal", "owner"), ("erp-betrieb", "admin"), ("erp-antwort", "owner"),
                       ("selbstregistrierung", None), ("interessent-konvertiert", "prospect")):
        print(f"HOSTED_ERP_BROWSER_BEGIN={name}", flush=True)
        options = {"viewport": {"width": 1440, "height": 1000}, "locale": "de-DE",
                   "timezone_id": "Europe/Berlin", "reduced_motion": "reduce"}
        with browser.new_context(**options) as context:
            if role:
                cookie = fixture["cookies"][role]
                assert cookie["name"] == ("__Host-taskservice-workforce" if role == "admin" else "__Host-taskservice")
                context.add_cookies([{**cookie, "url": ORIGIN + "/", "httpOnly": True,
                                      "secure": True, "sameSite": "Lax"}])
            page = context.new_page()
            page.set_default_timeout(12000)
            response = page.goto(ORIGIN + routes[name], wait_until="domcontentloaded")
            assert response and response.ok and page.url.startswith(ORIGIN + base)
            if role:
                expect(page.get_by_role("button", name="Abmelden", exact=True)).to_be_visible()
            if name == "kundenportal":
                expect(page.get_by_role("heading", name="ERP-Dokumente", exact=True)).to_be_visible()
                expect(page.get_by_text("Synthetische Wartungsrechnung", exact=True)).to_be_visible()
                link = page.get_by_role("link", name="PDF herunterladen", exact=True)
                with page.expect_download() as downloaded:
                    link.click()
                pdf = output / "synthetische-wartungsrechnung.pdf"
                downloaded.value.save_as(pdf)
                assert pdf.read_bytes().startswith(b"%PDF-")
            elif name == "erp-betrieb":
                expect(page.get_by_role("heading", name="Anfrageeingang", exact=True)).to_be_visible()
                expect(page.get_by_role("link", name="Wartung am neuen Anlagenstandort", exact=False).first).to_be_visible()
            elif name == "erp-antwort":
                page.get_by_role("tab", name="Nachrichten", exact=True).click()
                expect(page.get_by_text("Der ERP-Service hat die Wartungsanfrage übernommen.", exact=True)).to_be_visible()
            elif name == "selbstregistrierung":
                expect(page.get_by_role("heading", name="Zugang als Bestandskunde beantragen", exact=True)).to_be_visible()
            else:
                expect(page.get_by_text("Als ERP-Kunde verknüpft", exact=True)).to_be_visible()
            page.screenshot(path=output / f"{name}.png", full_page=True, animations="disabled")
    result["portals"] = {name: ORIGIN + path for name, path in routes.items()}
    result["portals"]["kundenportal-start"] = ORIGIN + base
    result["screenshots"] = sorted(path.name for path in output.glob("*.png"))
    (output / "abnahme.json").write_text(json.dumps(result, indent=2) + "\n")
    print("HOSTED_ERP_BROWSER_AND_SCREENSHOTS=verified", flush=True)


class HostAcceptanceError(RuntimeError):
    pass


class HostProtocolError(RuntimeError):
    pass


def main(output, ssh):
    output.mkdir()
    with subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as host:
        try:
            line = host.stdout.readline()
            if not line:
                host.stdin.close()
                status = host.wait(timeout=45)
                # The remote script already emits scoped diagnostics to stderr.
                print(f"HOSTED_ERP_REMOTE_EXIT={status}", flush=True)
                raise HostAcceptanceError("Host did not return acceptance evidence")
            try:
                fixture = json.loads(line)
            except (ValueError, UnicodeError):
                raise HostProtocolError("Host returned invalid acceptance evidence") from None
            with sync_playwright() as playwright, playwright.chromium.launch(timeout=20000) as browser:
                capture(browser, fixture, output)
        finally:
            if not host.stdin.closed:
                host.stdin.close()
        if host.wait(timeout=45):
            raise HostAcceptanceError("Host acceptance or session revocation failed")


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), sys.argv[2:])
    except Exception as error:
        # Playwright exceptions may carry session headers or opaque document references.
        raise SystemExit("HOSTED_ERP_BROWSER_ERROR=" + type(error).__name__) from None
