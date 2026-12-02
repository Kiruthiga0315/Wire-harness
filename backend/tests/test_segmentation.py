import asyncio

import cv2
import httpx
import numpy as np

from app.main import app
from app.services.harness_segmentation_service import HarnessSegmentationService


def test_segmentation_service_generates_requested_outputs() -> None:
    image = np.full((200, 200, 3), 255, dtype=np.uint8)
    cv2.line(image, (45, 100), (155, 100), (0, 0, 0), 12)
    cv2.circle(image, (20, 20), 1, (0, 0, 0), -1)
    cv2.rectangle(image, (190, 0), (199, 199), (0, 0, 0), -1)

    result = HarnessSegmentationService(
        minimum_component_area_ratio=0.001,
        closing_kernel_size=5,
        closing_iterations=1,
    ).segment(image)

    assert result.binary_mask.shape == (200, 200)
    assert result.contour_image.shape == image.shape
    assert result.skeleton_image.shape == (200, 200)
    assert 0 < result.occupied_percentage < 10
    assert result.contour_count == 1
    assert result.removed_component_count >= 1
    assert result.excluded_border_component_count == 1
    assert cv2.countNonZero(result.skeleton_image) > 0


def test_demo_segmentation_api_returns_renderable_images() -> None:
    async def request_segmentation() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/api/engineering/segmentation/demo")

    response = asyncio.run(request_segmentation())

    assert response.status_code == 200
    payload = response.json()
    assert payload["production_ready"] is False
    assert 0 < payload["metrics"]["harness_occupied_percentage"] < 100
    assert payload["metrics"]["contour_count"] > 0
    assert payload["images"]["binary_mask"].startswith("data:image/png;base64,")
    assert payload["images"]["contour_image"].startswith("data:image/png;base64,")
    assert payload["images"]["skeleton_image"].startswith("data:image/png;base64,")


def test_segmentation_service_preserves_edge_touching_workpiece() -> None:
    # Image where a major workpiece touches the left edge (x=0)
    # and spans across >30% width and >30% height, alongside a peripheral artifact on top edge.
    image = np.full((300, 300, 3), 255, dtype=np.uint8)

    # Main harness spanning across width and height, touching edge at x=0
    cv2.line(image, (0, 150), (200, 150), (0, 0, 0), 16)
    cv2.line(image, (200, 150), (200, 260), (0, 0, 0), 16)

    # Peripheral artifact: narrow strip on top border
    cv2.rectangle(image, (50, 0), (250, 2), (0, 0, 0), -1)

    result = HarnessSegmentationService().segment(image)

    # The spanning workpiece touching the edge must be preserved
    assert result.contour_count >= 1
    assert result.occupied_percentage > 2.0
    # The peripheral strip at the top border should be excluded
    assert result.excluded_border_component_count == 1
    assert cv2.countNonZero(result.skeleton_image) > 50


def test_segmentation_service_supports_dark_background() -> None:
    # Harness with light/colored wires on a dark background
    image = np.full((300, 300, 3), 30, dtype=np.uint8)
    cv2.line(image, (50, 150), (250, 150), (230, 230, 230), 12)
    cv2.line(image, (150, 150), (150, 50), (0, 0, 240), 8)  # red branch

    result = HarnessSegmentationService().segment(image)

    assert result.contour_count >= 1
    assert 0 < result.occupied_percentage < 20
    assert cv2.countNonZero(result.skeleton_image) > 0


def test_segmentation_service_supports_chromatic_wires() -> None:
    # Yellow wire on a light-grey background where grayscale contrast is low
    image = np.full((300, 300, 3), 180, dtype=np.uint8)
    # Bright yellow wire: (B=0, G=220, R=220)
    cv2.line(image, (50, 150), (250, 150), (0, 220, 220), 10)

    result = HarnessSegmentationService().segment(image)

    assert result.contour_count >= 1
    assert 0 < result.occupied_percentage < 15
    assert cv2.countNonZero(result.skeleton_image) > 0




def test_frame_polarity_and_disconnected_wires_at_two_resolutions() -> None:
    for scale in (1, 2):
        image = np.full((240 * scale, 550 * scale, 3), 237, dtype=np.uint8)
        image[:14 * scale] = 25
        image[-14 * scale:] = 25
        image[:, :13 * scale] = 25
        image[:, -13 * scale:] = 25
        cv2.line(image, (70 * scale, 115 * scale), (255 * scale, 115 * scale), (20, 20, 20), 9 * scale)
        cv2.line(image, (274 * scale, 115 * scale), (460 * scale, 115 * scale), (20, 20, 20), 9 * scale)
        cv2.rectangle(image, (405 * scale, 35 * scale), (460 * scale, 60 * scale), (253, 253, 253), -1)
        result = HarnessSegmentationService().segment(image)
        mask = result.binary_mask
        assert mask[115 * scale, 125 * scale] == 255
        assert mask[115 * scale, 375 * scale] == 255
        assert mask[115 * scale, 265 * scale] == 0
        assert mask[45 * scale, 430 * scale] == 0
        assert not mask[:8 * scale].any()
        assert result.contour_count == 2


def test_local_illumination_preserves_a_dark_wire_under_gradient_shadow() -> None:
    profile = np.linspace(155, 245, 640, dtype=np.uint8)
    image = np.repeat(np.tile(profile, (280, 1))[:, :, None], 3, axis=2)
    cv2.line(image, (70, 140), (570, 140), (30, 30, 30), 9)
    mask = HarnessSegmentationService().segment(image).binary_mask
    assert np.all(mask[140, 100:540] == 255)
    assert not np.any(mask[:110])
    assert not np.any(mask[170:])


def test_low_contrast_candidate_does_not_create_trustworthy_geometry() -> None:
    from app.services.feature_extraction_service import FeatureExtractionService

    image = np.full((240, 500, 3), 220, dtype=np.uint8)
    cv2.line(image, (50, 120), (450, 120), (211, 211, 211), 8)
    result = FeatureExtractionService().extract_features(image)
    assert result.processing_state == "FAILED"
    assert not result.skeleton_features.endpoint_candidates
    assert result.production_release_eligible is False
