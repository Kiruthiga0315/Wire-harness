import asyncio

import cv2
import httpx
import numpy as np

from app.main import app
from app.services.harness_graph_service import HarnessGraphService


def test_t_shape_has_three_endpoints_and_one_clustered_junction() -> None:
    mask = np.zeros((101, 101), dtype=np.uint8)
    cv2.line(mask, (20, 25), (80, 25), 255, 7)
    cv2.line(mask, (50, 25), (50, 80), 255, 7)

    result = HarnessGraphService(junction_cluster_radius=5).analyse(mask)

    assert {(point.x, point.y) for point in result.endpoints} == {
        (20, 25),
        (80, 25),
        (50, 80),
    }
    assert result.candidate_junction_pixel_count > 1
    assert len(result.junctions) == 1
    assert abs(result.junctions[0].x - 50) <= 1
    assert abs(result.junctions[0].y - 25) <= 1
    assert result.skeleton_pixel_count > 0
    assert result.skeleton_image.shape == mask.shape
    assert result.overlay_image.shape == (101, 101, 3)
    assert len(result.branches) == 3
    assert result.unresolved_segment_count == 0
    assert round(result.extracted_branch_length_pixels, 1) == 115.0
    junction_node = next(node for node in result.nodes if node.node_type == "JUNCTION")
    assert junction_node.branch_count == 3
    assert {round(item.angle_degrees) for item in junction_node.branch_orientations} == {
        0,
        90,
        180,
    }
    assert len(result.junction_terminal_distances) == 1
    assert len(result.branch_pair_distances) == 3


def test_graph_api_returns_candidate_coordinates_and_images() -> None:
    async def request_graph() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/api/engineering/feature-extraction/demo")

    response = asyncio.run(request_graph())

    assert response.status_code == 200
    payload = response.json()
    assert payload["production_release_eligible"] is False
    graph = payload["skeleton_features"]
    assert graph["uncalibrated"] is True
    assert graph["total_wire_length_pixels"] > 0
    assert graph["endpoint_candidates"]
    assert graph["junction_candidates"]
    assert graph["branches"]
    assert all(branch["path_length_pixels"] > 0 for branch in graph["branches"])
    assert payload["visualizations"]["computational_skeleton"].startswith("data:image/png;base64,")
    assert payload["visualizations"]["branch_paths_visualization"].startswith("data:image/png;base64,")
