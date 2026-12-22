"""Read-only public product and tenant acceptance: no business data is created."""
import os
import re
from pathlib import Path
from playwright.sync_api import expect, sync_playwright

origin = "https://taskservice.smarbiz.sbs"


def verify_skip_link(page):
    location = page.url
    skip = page.get_by_role("link", name="Zum Inhalt", exact=True)
    skip.focus()
    skip.press("Enter")
    expect(page.get_by_role("main")).to_be_focused()
    assert page.url == location, "Skip link changed the current workspace location"


with sync_playwright() as p:
    browser = p.chromium.launch()
    output = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "taskservice-live-browser"
    output.mkdir(parents=True, exist_ok=True)
    for width in (360, 390, 768, 1024, 1440, 1920):
        page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme="light")
        response = page.goto(origin, wait_until="domcontentloaded", timeout=20000)
        assert response and response.ok
        expect(page.get_by_role("heading", level=1)).to_contain_text("Elektroservice.")
        verify_skip_link(page)
        nav = page.locator(".product-demo-links")
        expect(nav.get_by_role("link")).to_have_count(4)
        dedicated = nav.get_by_role("link", name="Plattform", exact=False).get_attribute("href") == "/demo#praesentation"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.evaluate("""async () => { await Promise.all([...document.images].map(img => {img.loading='eager'; return img.decode();})); }""")
        page.screenshot(path=output / f"product-{width}.png", full_page=True, animations="disabled")
        page.get_by_role("button", name="Technik", exact=True).click()
        expect(page.locator(".product-screen img")).to_have_attribute("src", re.compile(r"^/assets/(?:product/technician|technician-[\w-]+)\.webp$"))
        nav.get_by_role("link", name="Kundenportal", exact=False).click()
        if dedicated:
            expect(page.get_by_role("heading", name="TaskService live erleben")).to_be_visible()
            verify_skip_link(page)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=output / f"demo-{width}.png", full_page=True, animations="disabled")
            page.get_by_role("link", name="Serviceportal ansehen", exact=True).click()
        expect(page.get_by_role("heading", name="Elektroservice anfragen")).to_be_visible()
        verify_skip_link(page)
        demo_link = page.get_by_role("link", name="Demo-Übersicht" if dedicated else "TaskService · Demo")
        expect(demo_link).to_have_attribute("href", "/demo" if dedicated else "/#demo")
        expect(page.get_by_role("navigation", name="Demo · Arbeitsbereich wählen")).to_have_count(0)
        hero = page.locator(".discovery-hero-image img")
        expect(hero).to_have_attribute("src", "/services/electric-hero-800.webp")
        # Wait for the responsive source to be selected before requesting its bytes.
        image_width = hero.evaluate("""async el => {
            await el.decode();
            const image = new URL(el.currentSrc);
            if (image.origin !== location.origin ||
                !/^\/services\/electric-hero-(800|1600)\.webp$/.test(image.pathname))
                throw new Error('Unexpected public hero source');
            const response = await fetch(image);
            if (!response.ok || !response.headers.get('content-type')?.startsWith('image/webp'))
                throw new Error(`Public hero response HTTP ${response.status} is not WebP`);
            const bitmap = await createImageBitmap(await response.blob());
            const width = bitmap.width;
            bitmap.close();
            return width;
        }""")
        assert image_width >= 800
        page.screenshot(path=output / f"customer-{width}.png", full_page=True, animations="disabled")
        page.get_by_role("combobox", name="Darstellung").select_option("dark")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(page.locator(".customer-header")).to_have_css("background-color", "rgba(19, 30, 49, 0.85)")
        expect(page.locator(".customer-header")).to_have_css("backdrop-filter", "blur(22px) saturate(1.2)")
        page.get_by_role("combobox", name="Sprache").select_option("en")
        expect(page.locator("html")).to_have_attribute("lang", "en")
        expect(page.get_by_role("heading", name="Request electrical service")).to_be_visible()
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("html")).to_have_attribute("lang", "en")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(page.get_by_role("combobox", name="Appearance")).to_have_value("dark")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("combobox", name="Language").select_option("de")
        page.get_by_role("combobox", name="Darstellung").select_option("light")
        expect(page.locator(".customer-header")).to_have_css("background-color", "rgba(255, 255, 255, 0.85)")
        expect(page.locator(".customer-header")).to_have_css("backdrop-filter", "blur(22px) saturate(1.2)")
        demo_link.click()
        if dedicated:
            page.goto(origin + "/plattform", wait_until="domcontentloaded")
        else:
            nav = page.locator(".product-demo-links")
            nav.get_by_role("link", name="Plattform", exact=False).click()
        expect(page.get_by_role("heading", name="Im Arbeitsbereich anmelden")).to_be_visible()
        expect(page.locator(".workspace-sidebar")).to_have_count(0)
        if dedicated:
            page.get_by_role("button", name="Rollenanmeldung").click()
        nav = page.get_by_role("navigation", name="Demo · Arbeitsbereich wählen")
        nav.get_by_role("link", name="Unternehmensverwaltung" if dedicated else "Unternehmenspanel", exact=False).click()
        expect(page.get_by_role("heading", name="Im Arbeitsbereich anmelden")).to_be_visible()
        verify_skip_link(page)
        expect(page.locator(".workspace-sidebar")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.close()
    browser.close()
print("UI recovery: hero, four workspace links, access gates, keyboard skip, language and theme checks passed.")
