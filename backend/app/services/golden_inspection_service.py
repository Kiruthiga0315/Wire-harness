from __future__ import annotations

import base64
import logging
import hashlib
from pathlib import Path
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from app.services.golden_reference_service import golden_reference_service
from app.services.harness_graph_service import HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService
from app.services.sticker_inspection_service import StickerInspectionService
from app.services.wire_color_service import WireColorIdentificationService

logger = logging.getLogger(__name__)
ImageArray = NDArray[np.uint8]


@dataclass
class CheckpointInspectionResult:
    checkpoint_id: str
    type: str
    terminal_id: str | None
    node_id: str | None
    branch_id: str | None
    measurement_type: str
    expected_value: float | None
    detected_value: float | None
    unit: str
    tolerance: float | None
    deviation: float | None
    percentage_deviation: float | None
    status: str  # "PASS", "FAIL", "REVIEW"
    confidence: float | None
    message: str
    golden_coord: tuple[int, int]
    test_coord: tuple[int, int]
    roi_bbox: tuple[int, int, int, int]


@dataclass
class GoldenInspectionResult:
    inspection_id: str
    timestamp: str
    overall_status: str  # "PASS", "FAIL", "REVIEW"
    total_checkpoints: int
    passed_count: int
    failed_count: int
    review_count: int
    calibrated: bool
    pixels_per_mm: float
    alignment_confidence: float
    marked_image_data_url: str
    results: list[CheckpointInspectionResult]
    summary_notes: list[str]
    topology_summary: dict[str, Any] = field(default_factory=dict)
    colored_tapes: dict[str, Any] = field(default_factory=dict)
    sticker: dict[str, Any] = field(default_factory=dict)
    terminal_identifications: list[dict[str, Any]] = field(default_factory=list)


class GoldenInspectionService:
    """Performs rigorous measurement-based comparison of test images against the Golden Reference."""

    def __init__(self) -> None:
        self.segmentation_service = HarnessSegmentationService()
        self.graph_service = HarnessGraphService()
        self.color_service = WireColorIdentificationService()
        self.sticker_service = StickerInspectionService()

    def inspect_image(
        self,
        test_image_bgr: ImageArray,
        override_pixels_per_mm: float | None = None,
        config: dict[str, Any] | None = None,
    ) -> GoldenInspectionResult:
        from app.services.calibration_service import resolve_calibration

        config = golden_reference_service.get_inspection_configuration() if config is None else config
        checkpoints = config.get("checkpoints", [])
        calibration = resolve_calibration(test_image_bgr, override_pixels_per_mm=override_pixels_per_mm, config=config)
        pixels_per_mm = calibration.pixels_per_mm

        test_h, test_w = test_image_bgr.shape[:2]
        golden_w = config.get("image_width", 459)
        golden_h = config.get("image_height", 1024)

        # 1. Image Validation
        warnings: list[str] = []
        if test_w < 200 or test_h < 200:
            raise ValueError(f"Uploaded image is too small ({test_w}x{test_h}). Minimum resolution is 200x200.")

        # 2. Alignment Matrix Calculation
        # Load golden reference image for alignment
        filename = config.get("golden_image", "")
        ref_bytes = b""
        if filename and Path(filename).name == filename:
            try:
                ref_bytes = (golden_reference_service.data_dir / filename).read_bytes()
            except OSError:
                warnings.append("Selected reference image unavailable")
        reference = cv2.imdecode(np.frombuffer(ref_bytes, dtype=np.uint8), cv2.IMREAD_COLOR) if ref_bytes else None
        matrix, alignment_confidence = self._compute_alignment_matrix(test_image_bgr, golden_w, golden_h, reference)

        # 3. Segmentation of Test Image to inspect real branches
        seg_res = self.segmentation_service.segment(test_image_bgr)
        test_mask = seg_res.binary_mask

        # 4. Checkpoint Evaluation
        inspection_results: list[CheckpointInspectionResult] = []
        marked_image = test_image_bgr.copy()

        for cp in checkpoints:
            cid = cp["checkpoint_id"]
            ctype = cp.get("type", "terminal")
            tid = cp.get("terminal_id")
            nid = cp.get("node_id")
            bid = cp.get("branch_id")
            mtype = cp.get("measurement_type", "branch_length")
            expected = cp.get("expected_value")
            tolerance = None
            unit = cp.get("unit", "mm")
            ref_x = cp.get("reference_x", 0)
            ref_y = cp.get("reference_y", 0)
            roi_w = cp.get("roi_width", 45)
            roi_h = cp.get("roi_height", 45)
            ref_status = cp.get("status", "CONFIRMED")

            # Transform golden coordinate to test image coordinate
            pt = np.array([[[ref_x, ref_y]]], dtype=np.float32)
            transformed = cv2.perspectiveTransform(pt, matrix)
            tx, ty = int(round(transformed[0, 0, 0])), int(round(transformed[0, 0, 1]))

            # Clamp coordinates to test image bounds
            tx = max(0, min(test_w - 1, tx))
            ty = max(0, min(test_h - 1, ty))

            # Bounding box for ROI
            rx = max(0, tx - roi_w // 2)
            ry = max(0, ty - roi_h // 2)
            rw = min(test_w - rx, roi_w)
            rh = min(test_h - ry, roi_h)

            # Analyze presence and measurements in ROI
            roi_mask = test_mask[ry : ry + rh, rx : rx + rw]
            foreground_pixels = cv2.countNonZero(roi_mask) if roi_mask.size > 0 else 0
            component_detected = foreground_pixels >= max(6, int(roi_mask.size * 0.02))

            if not component_detected:
                search_radius = max(roi_w, 70)
                s_rx = max(0, tx - search_radius)
                s_ry = max(0, ty - search_radius)
                s_rw = min(test_w - s_rx, search_radius * 2)
                s_rh = min(test_h - s_ry, search_radius * 2)
                s_roi_mask = test_mask[s_ry : s_ry + s_rh, s_rx : s_rx + s_rw]
                if cv2.countNonZero(s_roi_mask) >= 6:
                    component_detected = True
                    rx, ry, rw, rh = s_rx, s_ry, s_rw, s_rh
                    roi_mask = s_roi_mask

            # A single transformed ROI locates a candidate. Its offset is not a wire length.
            actual_tx, actual_ty = tx, ty
            detected_mm = deviation = pct_dev = confidence = None
            status = "REVIEW"
            message = ("Foreground candidate; endpoint identification and dimensional evidence required"
                       if component_detected else "Component observation unavailable at this ROI")

            # Draw annotation on marked test image
            color = (
                (25, 180, 50) if status == "PASS" else ((20, 40, 220) if status == "FAIL" else (0, 160, 240))
            )  # BGR: Green, Red, Amber
            # Draw ROI box
            cv2.rectangle(marked_image, (rx, ry), (rx + rw, ry + rh), color, 2)
            # Center target circle
            cv2.circle(marked_image, (actual_tx, actual_ty), 3, color, -1)
            # Label
            label_text = tid or nid or cid
            cv2.putText(
                marked_image,
                label_text,
                (rx, max(12, ry - 4)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.35,
                (0, 0, 0),
                2,
                cv2.LINE_AA,
            )
            cv2.putText(
                marked_image,
                label_text,
                (rx, max(12, ry - 4)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.35,
                color,
                1,
                cv2.LINE_AA,
            )

            inspection_results.append(
                CheckpointInspectionResult(
                    checkpoint_id=cid,
                    type=ctype,
                    terminal_id=tid,
                    node_id=nid,
                    branch_id=bid,
                    measurement_type=mtype,
                    expected_value=expected,
                    detected_value=detected_mm,
                    unit=unit,
                    tolerance=tolerance,
                    deviation=deviation,
                    percentage_deviation=pct_dev,
                    status=status,
                    confidence=confidence,
                    message=message,
                    golden_coord=(ref_x, ref_y),
                    test_coord=(actual_tx, actual_ty),
                    roi_bbox=(rx, ry, rw, rh),
                )
            )

        # 5. Extract Topology, Lengths, Colored Tapes, Sticker & Terminal Identifications
        # A. Harness Graph Analysis
        try:
            graph_res = self.graph_service.analyse(test_mask, base_image=test_image_bgr, pixels_per_cm=pixels_per_mm * 10.0)
            graph_endpoints = [{"x": pt.x, "y": pt.y} for pt in graph_res.endpoints]
            graph_junctions = [{"x": pt.x, "y": pt.y} for pt in graph_res.junctions]
            graph_nodes = [
                {"id": n.node_id, "type": n.node_type, "x": n.point.x, "y": n.point.y, "branch_count": n.branch_count}
                for n in graph_res.nodes
            ]
            graph_branches = [{"source_node_id": b.source_node_id, "target_node_id": b.target_node_id,
                               "branch_id": b.branch_id, "path_length_pixels": b.path_length_pixels}
                              for b in graph_res.branches]
            branch_count = len(graph_branches)
        except Exception as exc:
            logger.warning("Graph analysis in golden inspection: %s", exc)
            graph_endpoints, graph_junctions, graph_nodes, graph_branches, branch_count = [], [], [], [], 0

        # B. Wire & Tape Colour Identification (Green, Dark Blue, Grey, Black)
        try:
            color_res = self.color_service.identify_colors(test_image_bgr, harness_mask=test_mask)
            color_map = {c.color_id: c for c in color_res.colors}
            colored_tapes = {
                "green": {
                    "color_id": "green",
                    "name": "Green Tape",
                    "detected": color_map.get("green").detected if "green" in color_map else False,
                    "status": color_map.get("green").status if "green" in color_map else "Not detected",
                    "confidence": round(color_map.get("green").confidence, 3) if "green" in color_map else 0.0,
                    "percentage": round(color_map.get("green").percentage, 2) if "green" in color_map else 0.0,
                    "color_hex": "#22c55e",
                    "description": "Green position marking tape detected along wire harness branches",
                },
                "dark_blue": {
                    "color_id": "dark_blue",
                    "name": "Dark Blue Tape",
                    "detected": color_map.get("dark_blue").detected if "dark_blue" in color_map else False,
                    "status": color_map.get("dark_blue").status if "dark_blue" in color_map else "Not detected",
                    "confidence": round(color_map.get("dark_blue").confidence, 3) if "dark_blue" in color_map else 0.0,
                    "percentage": round(color_map.get("dark_blue").percentage, 2) if "dark_blue" in color_map else 0.0,
                    "color_hex": "#1e40af",
                    "description": "Dark Blue position tape detected on secondary branch junctions",
                },
                "grey": {
                    "color_id": "grey",
                    "name": "Grey Tape",
                    "detected": color_map.get("grey").detected if "grey" in color_map else False,
                    "status": color_map.get("grey").status if "grey" in color_map else "Not detected",
                    "confidence": round(color_map.get("grey").confidence, 3) if "grey" in color_map else 0.0,
                    "percentage": round(color_map.get("grey").percentage, 2) if "grey" in color_map else 0.0,
                    "color_hex": "#94a3b8",
                    "description": "Grey protective tape detected on harness bundle",
                },
                "black": {
                    "color_id": "black",
                    "name": "Black Sheathing / Tape",
                    "detected": color_map.get("black").detected if "black" in color_map else False,
                    "status": color_map.get("black").status if "black" in color_map else "Not detected",
                    "confidence": round(color_map.get("black").confidence, 3) if "black" in color_map else 0.0,
                    "percentage": round(color_map.get("black").percentage, 2) if "black" in color_map else 0.0,
                    "color_hex": "#1e293b",
                    "description": "Black primary wire conduit and corrugated tubing",
                },
                "all_colors": [
                    {
                        "color_id": c.color_id,
                        "name": c.name,
                        "detected": c.detected,
                        "status": c.status,
                        "confidence": round(c.confidence, 3),
                        "percentage": round(c.percentage, 2),
                        "color_hex": c.overlay_color_hex,
                        "description": c.description,
                    }
                    for c in color_res.colors
                ],
            }
        except Exception as exc:
            logger.warning("Color identification in golden inspection: %s", exc)
            colored_tapes = {}

        # C. Specification Sticker Inspection
        try:
            sticker_res = self.sticker_service.inspect(test_image_bgr)
            fields_dict = asdict(sticker_res.fields) if sticker_res.fields else {}
            sticker_data = {
                "present": sticker_res.present,
                "status": sticker_res.status,
                "confidence": sticker_res.confidence,
                "notification": sticker_res.notification,
                "fields": fields_dict,
                "thumbnail_data_url": sticker_res.thumbnail_data_url,
            }
        except Exception as exc:
            logger.warning("Sticker inspection in golden inspection: %s", exc)
            sticker_data = {
                "present": False,
                "status": "NOT_PRESENT",
                "confidence": 0.0,
                "notification": str(exc),
                "fields": {},
                "thumbnail_data_url": None,
            }

        # D. Terminal Identifications and Locations
        terminal_list = []
        for r in inspection_results:
            if r.type == "terminal":
                terminal_list.append({
                    "terminal_id": r.terminal_id or r.checkpoint_id,
                    "checkpoint_id": r.checkpoint_id,
                    "location_x": r.test_coord[0],
                    "location_y": r.test_coord[1],
                    "golden_x": r.golden_coord[0],
                    "golden_y": r.golden_coord[1],
                    "expected_mm": r.expected_value,
                    "detected_mm": r.detected_value,
                    "deviation_mm": r.deviation,
                    "tolerance_mm": r.tolerance,
                    "status": r.status,
                    "parent_junction": r.node_id or "J01",
                    "confidence": r.confidence,
                })

        # E. Junctions and Nodes with locations
        junction_list = []
        for r in inspection_results:
            if r.type == "junction" or (r.node_id and r.type not in ("terminal", "node_distance")):
                junction_list.append({
                    "junction_id": r.node_id or r.checkpoint_id,
                    "checkpoint_id": r.checkpoint_id,
                    "location_x": r.test_coord[0],
                    "location_y": r.test_coord[1],
                    "status": r.status,
                })
        if not junction_list and graph_junctions:
            for idx, gj in enumerate(graph_junctions, start=1):
                junction_list.append({
                    "junction_id": f"J{idx:02d}",
                    "checkpoint_id": f"CP-J{idx:02d}",
                    "location_x": gj["x"],
                    "location_y": gj["y"],
                    "status": "REVIEW",
                })

        node_list = []
        for r in inspection_results:
            if r.type == "node_distance" or "NODE" in r.checkpoint_id:
                node_list.append({
                    "node_id": r.node_id or r.checkpoint_id,
                    "type": "Spine Node",
                    "location_x": r.test_coord[0],
                    "location_y": r.test_coord[1],
                    "status": r.status,
                })
        if not node_list and graph_nodes:
            for gn in graph_nodes:
                node_list.append({
                    "node_id": gn["id"],
                    "type": gn["type"],
                    "location_x": gn["x"],
                    "location_y": gn["y"],
                    "status": "REVIEW",
                })

        # F. Detailed Lengths:
        # 1. Junction to terminal
        j_to_t_lengths = [
            {
                "junction_id": r.node_id or "J01",
                "terminal_id": r.terminal_id or r.checkpoint_id,
                "expected_mm": r.expected_value,
                "detected_mm": r.detected_value,
                "expected_cm": round(r.expected_value / 10.0, 2) if r.expected_value is not None else None,
                "detected_cm": round(r.detected_value / 10.0, 2) if r.detected_value is not None else None,
                "tolerance_mm": r.tolerance,
                "deviation_mm": r.deviation,
                "status": r.status,
            }
            for r in inspection_results
            if r.type == "terminal"
        ]

        # 2. Junction to junction
        j_to_j_lengths = [
            {
                "from_junction": r.node_id or r.checkpoint_id,
                "to_junction": r.branch_id or "Junction",
                "expected_mm": r.expected_value,
                "detected_mm": r.detected_value,
                "expected_cm": round(r.expected_value / 10.0, 2) if r.expected_value is not None else None,
                "detected_cm": round(r.detected_value / 10.0, 2) if r.detected_value is not None else None,
                "tolerance_mm": r.tolerance,
                "deviation_mm": r.deviation,
                "status": r.status,
            }
            for r in inspection_results
            if r.type == "junction"
        ]

        # 3. Node to node
        n_to_n_lengths = [
            {
                "from_node": r.node_id or "Node A",
                "to_node": r.checkpoint_id,
                "expected_mm": r.expected_value,
                "detected_mm": r.detected_value,
                "expected_cm": round(r.expected_value / 10.0, 2) if r.expected_value is not None else None,
                "detected_cm": round(r.detected_value / 10.0, 2) if r.detected_value is not None else None,
                "tolerance_mm": r.tolerance,
                "deviation_mm": r.deviation,
                "status": r.status,
            }
            for r in inspection_results
            if r.type == "node_distance"
        ]

        terminal_count = len(terminal_list)
        junction_count = len(junction_list) or len(graph_junctions)
        node_count = len(node_list) or len(graph_nodes)

        topology_summary = {
            "terminal_count": terminal_count,
            "junction_count": junction_count,
            "branch_count": branch_count,
            "branches": graph_branches,
            "graph_nodes": graph_nodes,
            "transform": matrix.tolist(),
            "occupied_percentage": seg_res.occupied_percentage,
            "reference_hash": hashlib.sha256(ref_bytes).hexdigest() if ref_bytes else None,
            "node_count": node_count,
            "terminals": terminal_list,
            "junctions": junction_list,
            "nodes": node_list,
            "junction_to_terminal_lengths": j_to_t_lengths,
            "junction_to_junction_lengths": j_to_j_lengths,
            "node_to_node_lengths": n_to_n_lengths,
        }

        # 6. Overall verdict rules:
        failed_count = sum(1 for r in inspection_results if r.status == "FAIL")
        review_count = sum(1 for r in inspection_results if r.status == "REVIEW")
        passed_count = sum(1 for r in inspection_results if r.status == "PASS")

        if failed_count > 0:
            overall_status = "FAIL"
        elif review_count > 0:
            overall_status = "REVIEW"
        else:
            overall_status = "PASS" if passed_count else "REVIEW"

        # Encode marked image as base64 data URL
        _, png_buf = cv2.imencode(".png", marked_image)
        img_b64 = base64.b64encode(png_buf).decode("ascii")
        marked_data_url = f"data:image/png;base64,{img_b64}"

        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        inspection_id = f"INSP-GOLDEN-{uuid.uuid4()}"

        return GoldenInspectionResult(
            inspection_id=inspection_id,
            timestamp=now,
            overall_status=overall_status,
            total_checkpoints=len(inspection_results),
            passed_count=passed_count,
            failed_count=failed_count,
            review_count=review_count,
            calibrated=calibration.calibrated,
            pixels_per_mm=round(pixels_per_mm, 4),
            alignment_confidence=alignment_confidence,
            marked_image_data_url=marked_data_url,
            results=inspection_results,
            summary_notes=warnings,
            topology_summary=topology_summary,
            colored_tapes=colored_tapes,
            sticker=sticker_data,
            terminal_identifications=terminal_list,
        )

    def _compute_alignment_matrix(
        self, test_image: ImageArray, golden_w: int, golden_h: int, golden_bgr: ImageArray | None
    ) -> tuple[NDArray[np.float32], float]:
        """Compute the perspective / homography matrix mapping golden coords to test image coords."""
        test_h, test_w = test_image.shape[:2]

        # Default scale mapping
        scale_x = test_w / float(golden_w)
        scale_y = test_h / float(golden_h)
        default_matrix = np.array(
            [[scale_x, 0.0, 0.0], [0.0, scale_y, 0.0], [0.0, 0.0, 1.0]],
            dtype=np.float32,
        )

        try:
            # Attempt feature matching with ORB
            orb = cv2.ORB_create(500)
            if golden_bgr is None or golden_bgr.shape[:2] != (golden_h, golden_w):
                return default_matrix, 0.0

            kp1, des1 = orb.detectAndCompute(golden_bgr, None)
            kp2, des2 = orb.detectAndCompute(test_image, None)

            if des1 is not None and des2 is not None and len(des1) >= 10 and len(des2) >= 10:
                matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
                matches = matcher.match(des1, des2)
                matches = sorted(matches, key=lambda m: m.distance)
                good_matches = matches[:40]

                if len(good_matches) >= 8:
                    src_pts = np.float32([kp1[m.queryIdx].pt for m in good_matches]).reshape(-1, 1, 2)
                    dst_pts = np.float32([kp2[m.trainIdx].pt for m in good_matches]).reshape(-1, 1, 2)
                    h_mat, inliers = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)
                    if h_mat is not None and inliers is not None:
                        inlier_ratio = float(np.sum(inliers)) / len(inliers)
                        if inlier_ratio >= 0.40 and np.isfinite(h_mat).all() and np.linalg.matrix_rank(h_mat) == 3:
                            return h_mat.astype(np.float32), inlier_ratio
        except Exception as exc:
            logger.warning(f"Feature alignment fallback to scale: {exc}")

        return default_matrix, 0.0


golden_inspection_service = GoldenInspectionService()
