"""Capture only the dedicated synthetic presentation tenant using off-host Chromium."""
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

ORIGIN = "https://taskservice.smarbiz.sbs"


def capture(browser, fixture, output, width):
    assert re.fullmatch(r"qa-inspection-[a-f0-9]{10}", fixture["slug"])
    case = str(UUID(fixture["id"]))
    base = "/unternehmen/" + fixture["slug"]
    for role, route, heading in (
        ("platform", "/plattform#companies", "Unternehmen"),
        ("company", base + "/betrieb", "Serviceübersicht"),
        ("technician", base + "/technik", "Meine Einsätze"),
        ("customer-account", base + "/konto", "Meine Anfragen"),
    ):
        print(f"ZIEMER_BROWSER_BEGIN={role}-{width}", flush=True)
        with browser.new_context(viewport={"width": width, "height": 900}, locale="de-DE",
                                 timezone_id="Europe/Berlin", reduced_motion="reduce") as context:
            context.add_cookies([{**fixture["cookies"][role], "url": ORIGIN + "/", "httpOnly": True,
                                  "secure": True, "sameSite": "Lax"}])
            page = context.new_page()
            page.set_default_timeout(12000)
            assert page.goto(ORIGIN + route, wait_until="domcontentloaded").ok
            expect(page.get_by_role("main").get_by_role("heading", level=1, name=heading, exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="Abmelden", exact=True)).to_be_visible()
            if role == "platform":
                page.get_by_role("searchbox", name="Unternehmen suchen").fill(fixture["slug"])
                with page.expect_response(lambda r: "/api/v1/platform/overview?" in r.url) as filtered:
                    page.get_by_role("button", name="Suchen", exact=True).click()
                assert [row["slug"] for row in filtered.value.json()["items"]] == [fixture["slug"]]
                record = page.locator(".company-record")
                expect(record).to_have_count(1)
                expect(record.get_by_text(fixture["company"], exact=True)).to_be_visible()
                record.locator("summary").click()
                expect(record.get_by_role("link", name="Kundenportal öffnen", exact=True)).to_be_visible()
            assert page.url.startswith(ORIGIN + "/")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=output / f"{role}-{width}.png", animations="disabled")
            if role == "company" and width == 1440:
                page.goto(ORIGIN + route + "/anfragen/" + case, wait_until="domcontentloaded")
                expect(page.get_by_role("heading", name=fixture["title"], exact=True)).to_be_visible()
                page.get_by_role("tab", name="Elektroprüfung", exact=True).click()
                expect(page.locator(".inspection-panel").get_by_role("heading", name="Elektroprüfung")).to_be_visible()
                page.screenshot(path=output / "inspection-review.png", animations="disabled")
            if role == "customer-account" and width == 1440:
                page.get_by_role("link", name=fixture["title"], exact=False).first.click()
                expect(page.get_by_role("heading", name=fixture["title"], exact=True)).to_be_visible()
                page.get_by_role("tab", name="Kundenprotokoll", exact=True).click()
                link = page.get_by_role("link", name="Kundenprotokoll herunterladen", exact=True)
                expect(link).to_be_visible()
                page.screenshot(path=output / "customer-publication.png", animations="disabled")
                with page.expect_download() as downloaded:
                    link.click()
                pdf = output / "inspection-customer-copy.pdf"
                downloaded.value.save_as(pdf)
                assert pdf.read_bytes().startswith(b"%PDF-")
    print(f"ZIEMER_SIGNED_IN_PORTALS={width}", flush=True)


def main(output, ssh):
    start = time.monotonic()
    output.mkdir()
    with subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as host:
        try:
            fixture = json.loads(host.stdout.readline())
            with sync_playwright() as playwright:
                with playwright.chromium.launch(timeout=20000) as browser:
                    for width in (1440, 390):
                        capture(browser, fixture, output, width)
        finally:
            host.stdin.close()
        if host.wait(timeout=45):
            raise RuntimeError("The host rehearsal or session revocation failed")
    print(f"ZIEMER_BROWSER_REHEARSAL_SECONDS={round(time.monotonic() - start)}", flush=True)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), sys.argv[2:])
    except Exception as error:
        # Browser error details can contain request headers or opaque invitation paths.
        raise SystemExit("ZIEMER_BROWSER_ERROR=" + type(error).__name__) from None
