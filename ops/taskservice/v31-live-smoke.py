"""Read-only V3.1 public acceptance: no account, request or business data is created."""
from playwright.sync_api import expect, sync_playwright

origin = "https://taskservice.smarbiz.sbs"
with sync_playwright() as p:
    browser = p.chromium.launch()
    for width in (390, 1440):
        page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme="light")
        response = page.goto(origin, wait_until="domcontentloaded", timeout=20000)
        assert response and response.ok
        expect(page.get_by_role("heading", name="Elektroservice anfragen")).to_be_visible()
        page.get_by_role("combobox", name="Darstellung").select_option("dark")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(page.locator(".customer-header")).to_have_css("background-color", "rgb(24, 36, 54)")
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
        expect(page.locator(".customer-header")).to_have_css("background-color", "rgb(255, 255, 255)")
        page.close()
    browser.close()
print("V3.1 public language, theme, persistence and responsive layout passed.")
