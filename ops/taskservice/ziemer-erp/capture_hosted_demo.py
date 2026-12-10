"""Capture published synthetic ERP routes with short-lived hosted sessions."""
import json
from pathlib import Path
from contextlib import contextmanager
import re
import subprocess
import sys
from uuid import UUID
from urllib.parse import urlsplit

ORIGIN = "https://taskservice.smarbiz.sbs"


class BrowserEvidenceError(RuntimeError):
    pass


@contextmanager
def browser_step(view, step):
    try:
        yield
    except Exception as error:
        # Never print raw Playwright errors: they can include session headers.
        print(f"HOSTED_ERP_BROWSER_CHECK_FAILED view={view} check={step} type={type(error).__name__}", flush=True)
        raise BrowserEvidenceError("Hosted browser evidence failed") from None


def require_navigation(response, actual_url, expected_url):
    expected, actual = urlsplit(expected_url), urlsplit(actual_url)
    status = response.status if response else 0
    same_route = (actual.scheme, actual.netloc, actual.path, actual.query) == (expected.scheme, expected.netloc, expected.path, expected.query)
    print(f"HOSTED_ERP_BROWSER_NAVIGATION status={status} expected_route={str(same_route).lower()}", flush=True)
    if not response or not response.ok or not same_route:
        raise BrowserEvidenceError("Unexpected portal navigation")


def require_browser_session(response, expected_signed_in):
    # The detail layout does not render a logout button. Prove the browser's
    # actual session through the canonical session endpoint without logging it.
    if not response.ok:
        raise BrowserEvidenceError("Browser session request failed")
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("signedIn") is not expected_signed_in:
        raise BrowserEvidenceError("Unexpected browser authentication state")
    print(f"HOSTED_ERP_BROWSER_SESSION signed_in={str(expected_signed_in).lower()}", flush=True)


def require_viewport_fit(page, name, mode, width, height):
    # Chromium can report the previous frame's scroll extent immediately after
    # a desktop-to-mobile resize. Wait for actual paint/layout stabilization,
    # then retain the strict no-horizontal-overflow check.
    page.evaluate("document.fonts.ready")
    page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    dimensions = page.evaluate("""() => ({
        viewport: innerWidth,
        document: document.documentElement.scrollWidth
    })""")
    print(f"HOSTED_RESPONSIVE view={name} theme={mode} viewport={width}x{height} "
          f"inner_width={dimensions['viewport']} scroll_width={dimensions['document']}",
          flush=True)
    if dimensions["viewport"] != width or dimensions["document"] > dimensions["viewport"]:
        raise BrowserEvidenceError("Hosted workspace exceeds the viewport or viewport resize failed")
    return dimensions


def capture_responsive(page, output, name):
    """Record both themes and verify that the signed-in page fits the viewport."""
    from playwright.sync_api import expect

    appearance = page.get_by_label("Darstellung", exact=True)
    viewport = page.viewport_size
    preference = appearance.input_value()
    try:
        for mode in ("light", "dark"):
            appearance.select_option(mode)
            expect(page.locator("html")).to_have_attribute("data-theme", mode)
            for width, height in ((1440, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
                with browser_step(name, f"responsive_{mode}_{width}x{height}"):
                    require_viewport_fit(page, name, mode, width, height)
                    page.screenshot(path=output / f"commercial-{name}-{mode}-{width}x{height}-live.png",
                                    animations="disabled")
    finally:
        page.set_viewport_size(viewport)
        appearance.select_option(preference)



def capture_presenter(browser, fixture, output, routes):
    from playwright.sync_api import expect

    cookie = fixture["cookies"]["platform"]
    assert cookie["name"] == "__Host-taskservice-workforce"
    with browser.new_context(viewport={"width": 1440, "height": 1000}, locale="de-DE",
                             timezone_id="Europe/Berlin", reduced_motion="reduce") as context:
        context.add_cookies([{**cookie, "url": ORIGIN + "/", "httpOnly": True,
                             "secure": True, "sameSite": "Lax"}])
        page = context.new_page()
        page.set_default_timeout(12000)
        page.goto(ORIGIN + "/demo", wait_until="domcontentloaded")
        expect(page.get_by_role("link", name="Plattformverwaltung öffnen")).to_be_visible()
        page.screenshot(path=output / "commercial-demo-live.png", animations="disabled")
        capture_responsive(page, output, "showroom")
        demo = (
            ("standalone-admin", "Unternehmensverwaltung", "Serviceübersicht"),
            ("standalone-technician", "Technik", "Meine Einsätze"),
            ("standalone-customer", "Kundenportal", "Meine Anfragen"),
            ("erp-admin", "ERP-Unternehmensverwaltung", "Portalübersicht"),
            ("erp-customer", "ERP-Kundenportal", "Meine Anfragen"),
            ("erp-prospect", "Interessentenzugang", "Meine Anfragen"),
        )
        for role, name, heading in demo:
            with browser_step(role, "presenter_launch"):
                page.goto(ORIGIN + "/demo#rolle-" + role, wait_until="domcontentloaded")
                page.get_by_role("button", name=name + " öffnen", exact=True).click()
                expect(page.get_by_role("button", name="Abmelden", exact=True)).to_be_visible()
                if heading:
                    expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
                if role == "erp-prospect":
                    expect(page.get_by_role("link", name="Prüfung der Unterverteilung im neuen Lager", exact=False)).to_be_visible()
                if role == "erp-customer":
                    expect(page.get_by_role("heading", name="ERP-Dokumente")).to_be_visible()
                    with page.expect_download() as downloaded:
                        page.get_by_role("link", name="PDF herunterladen", exact=True).click()
                    assert Path(downloaded.value.path()).read_bytes().startswith(b"%PDF-")
                expect(page.locator(".ui-loading")).to_have_count(0)
                page.screenshot(path=output / f"commercial-{role}-live.png", animations="disabled")
                capture_responsive(page, output, role)
                page.get_by_role("button", name="Abmelden", exact=True).click()
                expect(page.get_by_role("link", name="Plattformverwaltung öffnen")).to_be_visible()
            routes["demo-" + role] = "/demo#rolle-" + role
        with browser_step("platform", "company_directory"):
            page.get_by_role("link", name="Plattformverwaltung öffnen").click()
            expect(page.get_by_role("heading", name="Plattformübersicht")).to_be_visible()
            expect(page.get_by_text("Aktive Portale", exact=True)).to_be_visible()
            page.screenshot(path=output / "commercial-platform-live.png", animations="disabled")
            capture_responsive(page, output, "platform")
            page.get_by_role("link", name="Unternehmen", exact=True).click()
            rows = page.locator(".platform-directory :is(tbody tr, li)")
            expect(rows.first).to_be_visible()
            capture_responsive(page, output, "company-directory")
            rows.first.get_by_role("link").click()
            expect(page.get_by_role("navigation", name="Unternehmenseinstellungen").get_by_role("link")).to_have_count(12)
            page.screenshot(path=output / "commercial-company-configuration-live.png", animations="disabled")
            capture_responsive(page, output, "company-configuration")
            page.get_by_role("link", name="Demo-Übersicht").click()
            page.get_by_label("Darstellung").select_option("dark")
            page.set_viewport_size({"width": 390, "height": 844})
            require_viewport_fit(page, "showroom-return", "dark", 390, 844)
            page.screenshot(path=output / "commercial-demo-mobile-dark-live.png", animations="disabled")
        routes["demo"] = "/demo"


def capture(browser, fixture, output):
    from playwright.sync_api import expect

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
            page.set_default_timeout(20000)
            # Distinguish application HTTP failures from slow asynchronous rendering.
            def report_response(response):
                path = urlsplit(response.url).path
                if path == "/api/v1/session":
                    operation = "session"
                elif path == f"/api/v1/tenants/{slug}/requests/{request}" or path == f"/api/v1/tenants/{slug}/requests/{prospect}":
                    operation = "request"
                elif path == f"/api/v1/tenants/{slug}/rooms/customer":
                    operation = "customer_messages"
                else:
                    return
                print(f"HOSTED_ERP_BROWSER_API view={name} operation={operation} status={response.status}", flush=True)

            page.on("response", report_response)
            with browser_step(name, "navigation"):
                with page.expect_response(lambda response: response.url == ORIGIN + "/api/v1/session",
                                          timeout=25000) as session_response:
                    response = page.goto(ORIGIN + routes[name], wait_until="domcontentloaded", timeout=25000)
                    require_navigation(response, page.url, ORIGIN + routes[name])
            with browser_step(name, "session"):
                require_browser_session(session_response.value, role is not None)
            # Only the account home and workforce workspace expose a logout
            # button. Request detail uses CustomerHeader without this control.
            if name in ("kundenportal", "erp-betrieb"):
                with browser_step(name, "account_logout_control"):
                    expect(page.get_by_role("button", name="Abmelden", exact=True)).to_be_visible(timeout=20000)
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
                with browser_step(name, "request_title"):
                    expect(page.get_by_role("heading", name="Wartung am neuen Anlagenstandort", exact=True)).to_be_visible(timeout=20000)
                with browser_step(name, "messages_tab"):
                    page.get_by_role("tab", name="Nachrichten", exact=True).click()
                    expect(page.get_by_role("tab", name="Nachrichten", exact=True)).to_have_attribute("aria-selected", "true", timeout=10000)
                with browser_step(name, "erp_reply"):
                    # Conversation delivery also has an eight-second reconnect cycle.
                    # One bounded refresh via the real UI handles a delayed initial load.
                    reply = page.get_by_text("Der ERP-Service hat die Wartungsanfrage übernommen.", exact=True)
                    try:
                        expect(reply).to_be_visible(timeout=10000)
                    except AssertionError:
                        page.get_by_role("button", name="Aktualisieren", exact=True).click(timeout=5000)
                        expect(reply).to_be_visible(timeout=15000)
            elif name == "selbstregistrierung":
                expect(page.get_by_role("heading", name="Zugang als Bestandskunde beantragen", exact=True)).to_be_visible()
            else:
                with browser_step(name, "prospect_request_title"):
                    expect(page.get_by_role("heading", name="Erstanfrage zur Anlagenwartung", exact=True)).to_be_visible(timeout=20000)
                with browser_step(name, "prospect_conversion"):
                    expect(page.get_by_text("Als ERP-Kunde verknüpft", exact=True)).to_be_visible(timeout=20000)
            with browser_step(name, "screenshot"):
                page.screenshot(path=output / f"{name}.png", full_page=True, animations="disabled")
            print(f"HOSTED_ERP_BROWSER_VERIFIED={name}", flush=True)
    if "platform" in fixture["cookies"]:
        capture_presenter(browser, fixture, output, routes)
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
    from playwright.sync_api import sync_playwright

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
