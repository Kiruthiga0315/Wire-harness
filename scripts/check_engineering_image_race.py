"""Verify that Engineering View drops an in-flight result when its image changes.

Requires Python Playwright and Chrome. Supply a local DEMO URL backed by a
disposable database and image cache. The test changes that API's active image.
"""

import argparse
from pathlib import Path

from playwright.sync_api import Error, sync_playwright


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app_url")
    parser.add_argument(
        "--workpiece",
        type=Path,
        default=Path("images_001/001/001_01_board_crop.png"),
    )
    args = parser.parse_args()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        page.goto(f"{args.app_url.rstrip('/')}/engineering", wait_until="networkidle")
        page.get_by_role("button", name="Load demo image").click()
        page.get_by_role("main").get_by_text("harness_sample_01.jpeg", exact=True).wait_for()
        held = []
        request_pattern = "**/api/engineering/feature-extraction?*"
        page.route(request_pattern, lambda route: held.append(route))
        with page.expect_request(request_pattern):
            page.get_by_role("button", name="Run Feature Extraction").click()
        with page.expect_response(
            lambda response: response.url.endswith("/api/test-images/active") and response.request.method == "POST"
        ) as upload:
            page.locator("input[type=file]").set_input_files(str(args.workpiece.resolve()))
        assert upload.value.status == 200
        page.get_by_role("main").get_by_text(args.workpiece.name, exact=True).wait_for()
        assert len(held) == 1
        try:
            held[0].fulfill(json={"image_sha256": "stale", "processing_state": "COMPLETED", "analysis_id": "stale-analysis"})
        except Error as error:
            if "route" not in str(error).lower():
                raise
        assert page.get_by_text("stale-analysis", exact=False).count() == 0
        assert page.get_by_text("workpiece changed", exact=False).count() == 0
        print("PASS: changing the upload aborts the held analysis and clears its result")


if __name__ == "__main__":
    main()
