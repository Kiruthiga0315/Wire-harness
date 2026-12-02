"""Author a synthetic manual layout and inspect it through the existing browser workflow."""

import argparse
import json
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from scripts.capture_phase4_evidence import fixture, manual_layout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    from scripts.capture_phase4_evidence import digest, png
    _, reference, frame, _, config = fixture()
    capture_bytes = png(frame)
    layout, capture = manual_layout(digest(reference), digest(capture_bytes))
    layout_json = layout.model_dump(mode="json", exclude={"reference_sha256"})
    capture_json = capture.model_dump(mode="json", exclude={"image_sha256"})
    revision = "test-" + uuid4().hex[:12]

    with sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 950})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(args.base + "/models")
        page.get_by_label("Golden reference image").set_input_files(
            {"name": "synthetic-reference.png", "mimeType": "image/png", "buffer": reference},
        )
        page.get_by_text("Create New Reference Revision", exact=True).click()
        for label, value in (
            ("Product", "Synthetic"), ("Part number", "SYNTHETIC"),
            ("Drawing revision", "D1"), ("Reference revision", revision),
            ("Tolerance source", "Synthetic pixel observation"),
            ("Checkpoint configuration and expected dimensions JSON", json.dumps([{
                "checkpoint_id": "WIDTH", "reference_x": 440, "reference_y": 300,
                "specification": {"wire_probe": config["checkpoints"][0]["wire_probe"]},
            }])),
            ("Board registration JSON (optional)", json.dumps(layout_json)),
            ("Editor token", "phase4-browser-public-fixture"),
        ):
            page.locator("form").get_by_label(label, exact=True).fill(value)
        page.get_by_role("button", name="Validate and preview").click()
        page.get_by_role("button", name="Save pending revision").click()
        expect(page.get_by_text("Revision saved", exact=False)).to_be_visible()

        page.get_by_role("navigation").get_by_role("link", name="Inspection", exact=True).click()
        page.get_by_label("Recipe and golden reference").select_option(
            f"/api/reference-revisions/Synthetic/SYNTHETIC/D1/{revision}",
        )
        page.get_by_label("Workpiece capture").set_input_files(
            {"name": "synthetic-workpiece.png", "mimeType": "image/png", "buffer": capture_bytes},
        )
        page.get_by_text("Capture registration metadata", exact=True).click()
        page.get_by_label("Capture metadata JSON").fill(json.dumps(capture_json))
        page.get_by_label("Editor token for manual controls").fill("phase4-browser-public-fixture")
        with page.expect_response("**/api/rules/evaluate/upload", timeout=30_000) as capture_response:
            page.get_by_role("button", name="Evaluate capture").click()
        response = capture_response.value
        assert response.ok, response.text()
        body = response.json()
        assert body["verdict"] == "HOLD" and body["production_release_eligible"] is False
        assert body["checkpoint_evidence"]["transformation"]["method"] == "manual"
        observed = body["checkpoint_evidence"]["observations"][0]["pixel_observation"]
        expect(page.get_by_text(f'{observed["value"]:g} px', exact=False)).to_be_visible()
        page.get_by_text("Capture registration metadata", exact=True).click()
        page.get_by_role("table", name="Projected checkpoint observations").scroll_into_view_if_needed()
        page.screenshot(path=args.output / "synthetic-inspection.png")
        assert not errors, errors
        browser.close()
        print("PASS: browser entry, authorization, immutable manual layout, projected pixel measurement and HOLD")


if __name__ == "__main__":
    main()
