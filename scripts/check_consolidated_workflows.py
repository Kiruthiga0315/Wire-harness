"""Exercise consolidated HarnessVision routes with Playwright against a disposable DEMO server."""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    args.output.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1480, "height": 1050})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base + "/golden")
        expect(page).to_have_url(base + "/models")
        expect(page.get_by_role("heading", name="Models / Recipes")).to_be_visible()
        expect(page.get_by_role("navigation").get_by_role("link")).to_have_count(8)
        confirmed = "/api/reference-revisions/Harness/YH200502/LEGACY-UNVERIFIED/legacy-confirmed"
        page.get_by_label("Reference revision", exact=True).select_option(confirmed)
        expect(page.get_by_text("Approval PENDING_APPROVAL")).to_be_visible()
        expect(page.get_by_alt_text("Golden harness reference")).to_have_js_property("complete", True)
        page.screenshot(path=args.output / "models-recipes.png", full_page=False)

        page.goto(base + "/measurements")
        expect(page).to_have_url(base + "/inspection")
        expect(page.get_by_role("heading", name="Inspection", exact=True)).to_be_visible()
        page.get_by_label("Recipe and golden reference").select_option(confirmed)
        page.get_by_label("Workpiece capture").set_input_files("images_001/001/001_01_board_crop.png")
        with page.expect_response("**/api/rules/evaluate/upload", timeout=30_000) as response:
            page.get_by_role("button", name="Evaluate capture").click()
        assert response.value.ok
        verdict = response.value.json()
        assert verdict["verdict"] == "HOLD" and verdict["persistence_status"] == "saved"
        assert verdict["production_release_eligible"] is False
        assert verdict["checkpoint_evidence"]["registration"] == "registered"
        assert verdict["checkpoint_evidence"]["observations"]
        expect(page.get_by_text("Production release ineligible", exact=True)).to_be_visible()
        page.screenshot(path=args.output / "inspection.png", full_page=False)

        page.get_by_role("link", name="Reports", exact=True).click()
        expect(page.get_by_role("heading", name="Inspection Evidence")).to_be_visible()
        link = page.locator(f'a[href$="/{verdict["verdict_id"]}.json"]')
        expect(link).to_be_visible()
        evidence = page.request.get(link.get_attribute("href"))
        assert evidence.ok and evidence.json() == verdict

        page.get_by_role("link", name="Engineering View", exact=True).click()
        expect(page.get_by_role("button", name="Evaluate capture")).to_have_count(0)
        page.get_by_role("button", name="Load demo image").click()
        expect(page.get_by_role("main").get_by_text("harness_sample_01.jpeg", exact=True)).to_be_visible()
        with page.expect_response("**/api/engineering/feature-extraction?*", timeout=30_000) as engineering:
            page.get_by_role("button", name="Run Feature Extraction").click()
        assert engineering.value.ok
        analysis = engineering.value.json()
        assert analysis["mask_sha256"] and analysis["skeleton_features"]["skeleton_pixel_count"] > 0
        for label, filename in (("Isolated Harness", "engineering-isolation.png"), ("Skeleton", "engineering-skeleton.png")):
            page.get_by_role("button", name=label, exact=True).click()
            view = page.get_by_role("img", name=label, exact=True)
            expect(view).to_have_js_property("naturalWidth", 1600)
            page.get_by_label("Zoom", exact=True).select_option("1")
            viewport = page.get_by_label(label + " image viewport")
            assert viewport.evaluate("(el) => el.scrollWidth > el.clientWidth")
            viewport.evaluate("(el) => { el.scrollLeft = 120; }")
            assert viewport.evaluate("(el) => el.scrollLeft") == 120
            page.get_by_label("Zoom", exact=True).select_option("0")
            view.scroll_into_view_if_needed()
            page.screenshot(path=args.output / filename, full_page=False)

        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_function("document.querySelector('.sidebar').getBoundingClientRect().right <= 0")
        page.get_by_role("img", name="Skeleton", exact=True).scroll_into_view_if_needed()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        page.screenshot(path=args.output / "engineering-mobile.png", full_page=False)
        assert not errors, errors
        browser.close()

    print("PASS: route redirects, registered inspection, saved evidence, diagnostics, pixel zoom and mobile layout")


if __name__ == "__main__":
    main()
