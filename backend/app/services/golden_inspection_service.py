from __future__ import annotations

import base64
import logging
import hashlib
import json
from pathlib import Path
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from time import perf_counter

import cv2
import numpy as np
from numpy.typing import NDArray

from app.schemas.board_registration import BoardRegistrationConfig, CaptureRegistration, WireProbe
from app.services.golden_reference_service import golden_reference_service
from app.services.harness_graph_service import HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService
from app.services.sticker_inspection_service import StickerInspectionService
from app.services.wire_color_service import WireColorIdentificationService

logger = logging.getLogger(__name__)
ImageArray = NDArray[np.uint8]


@dataclass(frozen=True, slots=True)
class RegistrationSettings:
    max_features: int = 2400
    sift_ratio: float = 0.80
    orb_ratio: float = 0.82
    foreground_margin_fraction: float = 0.018
    ransac_threshold_fraction: float = 0.006
    minimum_inliers: int = 12
    minimum_inlier_fraction: float = 0.40
    minimum_x_span_fraction: float = 0.57
    minimum_y_span_fraction: float = 0.31
    minimum_hull_fraction: float = 0.12
    minimum_holdout_fraction: float = 0.50
    minimum_holdout_inliers: int = 5
    minimum_holdout_cells: int = 3


@dataclass
class RegistrationResult:
    matrix: NDArray[np.float32] | None
    inlier_fraction: float
    method: str | None
    attempts: list[dict[str, Any]]
    elapsed_ms: float

    def local_support(self, reference_point) -> dict[str, Any]:
        if self.matrix is None or not self.attempts:
            return {"inside_control_hull": None, "nearest_check_distance_px": None, "check_residual_px": None}
        matches = self.attempts[-1].get("matches", [])
        controls = [item["reference"] for item in matches if item["supported"] and not item["held_out"]]
        checks = [item for item in matches if item["supported"] and item["held_out"]]
        if len(controls) < 3 or not checks:
            return {"inside_control_hull": None, "nearest_check_distance_px": None, "check_residual_px": None}
        hull = cv2.convexHull(np.float32(controls))
        x, y = map(float, reference_point)
        distances = [float(np.linalg.norm(np.subtract(item["reference"], (x, y)))) for item in checks]
        closest = int(np.argmin(distances))
        return {
            "inside_control_hull": cv2.pointPolygonTest(hull, (x, y), False) >= 0,
            "nearest_check_distance_px": round(distances[closest], 3),
            "check_residual_px": round(checks[closest]["error_px"], 3),
        }

    def summary(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "elapsed_ms": self.elapsed_ms,
            "attempts": [
                {key: value for key, value in attempt.items() if key != "matches"}
                for attempt in self.attempts
            ],
        }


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
    foreground_pixels: int | None = None
    projection: dict[str, Any] | None = None
    pixel_observation: dict[str, Any] | None = None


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


def measure_wire_probe(kind, probe, direct, uncertain):
    """Observe one repeatable wire candidate cross-section in workpiece pixels."""
    length = float(np.linalg.norm(probe[1] - probe[0]))
    if not np.isfinite(length) or not 8 <= length <= 250:
        return None
    h, w = direct.shape
    stations = max(2, int(np.ceil(length * 2)))
    normal = np.array([-(probe[1] - probe[0])[1], (probe[1] - probe[0])[0]]) / length
    center = np.linspace(probe[0], probe[1], stations + 1)
    widths = []
    contacts = []
    for offset in (-1, 0, 1):
        path = center + normal * offset
        if np.any(path < 0) or np.any(path >= [w - 1, h - 1]):
            return None
        x, y = np.floor(path + 0.5).astype(int).T
        if uncertain is not None and np.any(uncertain[y, x]):
            return None
        occupied = direct[y, x] != 0
        changes = np.flatnonzero(occupied[1:] != occupied[:-1])
        if occupied[0] or occupied[-1] or len(changes) != 2:
            return None
        low, high = changes
        width = float((high - low) * length / stations)
        if width < 2 or min(low, stations - high - 1) * length / stations < 1:
            return None
        widths.append(width)
        contacts.append((low, high))
    if np.ptp(widths) > max(1.5, np.median(widths) * .20) or np.max(np.ptp(contacts, axis=0)) * length / stations > 2:
        return None
    return {
        "kind": kind,
        "value": round(float(np.median(widths)), 2) if kind == "wire_width_px" else True,
        "units": "px" if kind == "wire_width_px" else "boolean",
        "evidence": "direct_foreground_cross_section",
        "repeat_span_px": round(float(np.ptp(widths)), 2),
        "sampling_step_px": round(length / stations, 3),
        "measurement_uncertainty_px": None,
        "workpiece_probe": probe.tolist(),
    }


class GoldenInspectionService:
    """Performs rigorous measurement-based comparison of test images against the Golden Reference."""

    def __init__(self, registration_settings: RegistrationSettings | None = None) -> None:
        self.registration_settings = registration_settings or RegistrationSettings()
        self.segmentation_service = HarnessSegmentationService()
        self.graph_service = HarnessGraphService()
        self.color_service = WireColorIdentificationService()
        self.sticker_service = StickerInspectionService()

    def inspect_image(
        self,
        test_image_bgr: ImageArray,
        override_pixels_per_mm: float | None = None,
        config: dict[str, Any] | None = None,
        reference_bytes: bytes | None = None,
        capture_registration: CaptureRegistration | None = None,
        capture_sha256: str | None = None,
        capture_actor: str | None = None,
    ) -> GoldenInspectionResult:
        from app.services.calibration_service import describe_capture_calibration, resolve_calibration

        timing = {}
        started = perf_counter()

        def timed(name, since):
            timing[name] = round((perf_counter() - since) * 1000, 3)

        config = golden_reference_service.get_inspection_configuration() if config is None else config
        checkpoints = config.get("checkpoints", [])
        calibration = resolve_calibration(
            test_image_bgr if reference_bytes is None else None,
            override_pixels_per_mm=override_pixels_per_mm, config=config,
        )
        calibration_evidence = describe_capture_calibration(
            config, capture_registration.calibration_id if capture_registration else None,
        )
        pixels_per_mm = calibration.pixels_per_mm

        test_h, test_w = test_image_bgr.shape[:2]
        golden_w = config.get("image_width")
        golden_h = config.get("image_height")
        if not (isinstance(golden_w, int) and isinstance(golden_h, int) and golden_w > 0 and golden_h > 0):
            raise ValueError("Reference frame dimensions unavailable")

        # 1. Image Validation
        warnings: list[str] = []
        if test_w < 200 or test_h < 200:
            raise ValueError(f"Uploaded image is too small ({test_w}x{test_h}). Minimum resolution is 200x200.")

        # 2. Alignment Matrix Calculation
        # Load golden reference image for alignment
        filename = config.get("golden_image", "")
        ref_bytes = reference_bytes or b""
        if reference_bytes is None and filename and Path(filename).name == filename:
            try:
                ref_bytes = (golden_reference_service.data_dir / filename).read_bytes()
            except OSError:
                warnings.append("Selected reference image unavailable")
        if reference_bytes is not None and config.get("coordinate_frame") == "decoded_source_pixels":
            from app.services.cloud_io import decode_uploaded_image

            reference = decode_uploaded_image(ref_bytes, filename=config["source_filename"], content_type=None)
        else:
            reference = cv2.imdecode(np.frombuffer(ref_bytes, dtype=np.uint8), cv2.IMREAD_COLOR) if ref_bytes else None

        # 3. Segmentation of Test Image to inspect real branches
        timed("reference_decode", started)
        stage = perf_counter()
        seg_res = self.segmentation_service.segment(
            test_image_bgr, generate_visuals=False,
            diagnostics=lambda name, _, since: timed(name, since),
        )
        timed("segmentation_total", stage)
        test_mask = seg_res.binary_mask
        if reference_bytes is not None and not 0.5 <= seg_res.occupied_percentage < 95:
            raise ValueError("Segmentation occupancy outside diagnostic bounds")
        reference_digest = hashlib.sha256(ref_bytes).hexdigest() if ref_bytes else None
        layout = BoardRegistrationConfig.model_validate(config["board_registration"]) if config.get("board_registration") else None
        if layout is not None:
            layout.check_reference_frame(reference_digest, golden_w, golden_h)
        stage = perf_counter()
        registration = self.register_images(
            reference, test_image_bgr, (golden_w, golden_h), workpiece_mask=test_mask,
            layout=layout, capture=capture_registration, capture_sha256=capture_sha256,
        )
        timed("registration", stage)
        matrix, alignment_confidence = registration.matrix, registration.inlier_fraction
        transform = None
        if matrix is not None:
            transform = {
                "direction": "reference_to_workpiece",
                "reference_frame": "decoded_source_pixels",
                "workpiece_frame": "decoded_source_pixels",
                "reference_sha256": reference_digest,
                "workpiece_sha256": capture_sha256,
                "reference_revision": config.get("registry_reference"),
                "reference_snapshot_sha256": config.get("registry_snapshot_sha256"),
                "board_id": layout.board_id if layout is not None else None,
                "board_revision": layout.revision if layout is not None else None,
                "method": registration.method,
                "matrix": matrix.tolist(),
            }
            transform["transform_id"] = hashlib.sha256(
                json.dumps(transform, sort_keys=True, allow_nan=False).encode()
            ).hexdigest()
        if reference_bytes is not None and not alignment_confidence:
            warnings.append("Registration unavailable. Checkpoint projection requires a validated transform.")

        # 4. Checkpoint Evaluation
        stage = perf_counter()
        inspection_results: list[CheckpointInspectionResult] = []
        projection_rejections = []
        overlay_marks = []
        direct = seg_res.directly_segmented_foreground()
        uncertain = seg_res.uncertain_support()
        if seg_res.compact_components is not None:
            uncertain = (seg_res.compact_components if uncertain is None
                         else cv2.bitwise_or(uncertain, seg_res.compact_components))

        for cp in checkpoints if matrix is not None else []:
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
            projection = None
            target = transformed[0, 0].astype(float).tolist()
            support = registration.local_support((ref_x, ref_y))
            controlled = layout is not None
            if (not np.isfinite(target).all() or not (0 <= target[0] < test_w and 0 <= target[1] < test_h)
                    or (controlled and support["inside_control_hull"] is not True)):
                projection_rejections.append({
                    "checkpoint_id": cid, "status": "NOT_EVALUATED", "reference_coord": [ref_x, ref_y],
                    "transform_id": transform["transform_id"], "local_registration": support,
                    "reason": "Projection outside the capture or validated control hull",
                })
                continue
            tx = min(test_w - 1, int(round(target[0])))
            ty = min(test_h - 1, int(round(target[1])))
            if reference_bytes is not None:
                projection = {
                    "transform_id": transform["transform_id"],
                    "reference_revision": transform["reference_revision"],
                    "reference_coord": [ref_x, ref_y],
                    "workpiece_coord": target,
                    "local_registration": support,
                    "visibility": "UNVERIFIED",
                    "occlusion": "UNKNOWN",
                    "coordinate_units": "px",
                    "calibration_id": calibration_evidence["calibration_id"],
                    "calibration_status": calibration_evidence["status"],
                    "measurement_uncertainty_px": None,
                }

            # Bounding box for ROI
            rx = max(0, tx - roi_w // 2)
            ry = max(0, ty - roi_h // 2)
            rw = min(test_w - rx, roi_w)
            rh = min(test_h - ry, roi_h)

            # Analyze presence and measurements in ROI
            roi_mask = test_mask[ry : ry + rh, rx : rx + rw]
            foreground_pixels = cv2.countNonZero(roi_mask) if roi_mask.size > 0 else 0
            component_detected = foreground_pixels >= max(6, int(roi_mask.size * 0.02))

            if not component_detected and reference_bytes is None:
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

            observation = None
            probe_overlay = None
            if controlled and cp.get("wire_probe") is not None and projection is not None:
                probe = WireProbe.model_validate(cp["wire_probe"])
                probe.check_frame(golden_w, golden_h)
                # The authored section must belong to this checkpoint, not another ROI.
                midpoint = np.mean(probe.segment, axis=0)
                if (abs(midpoint[0] - ref_x) <= roi_w / 2 and abs(midpoint[1] - ref_y) <= roi_h / 2
                        and all(registration.local_support(point)["inside_control_hull"] is True for point in probe.segment)):
                    probe_overlay = cv2.perspectiveTransform(np.float32([probe.segment]), matrix)[0]
                    observation = measure_wire_probe(
                        probe.kind, probe_overlay, direct, uncertain,
                    )
                if observation is not None:
                    projection["visibility"] = "DIRECT_BOUNDARY_EVIDENCE"
                    message = "Visible wire candidate measured from directly segmented boundaries"
                else:
                    message = "Wire probe has no unambiguous directly segmented boundaries"
            overlay_marks.append((rx, ry, rw, rh, actual_tx, actual_ty, tid or nid or cid, probe_overlay, observation))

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
                    foreground_pixels=foreground_pixels,
                    projection=projection,
                    pixel_observation=observation,
                )
            )

        timed("checkpoint_evaluation", stage)
        stage = perf_counter()
        # 5. Extract Topology, Lengths, Colored Tapes, Sticker & Terminal Identifications
        # A. Harness Graph Analysis
        try:
            graph_res = self.graph_service.analyse(test_mask, base_image=test_image_bgr, pixels_per_cm=pixels_per_mm * 10.0,
                                             computational_skeleton=seg_res.skeleton_image,
                                             compact_components=seg_res.compact_components, generate_overlay=False)
            graph_endpoints = [{"x": pt.x, "y": pt.y} for pt in graph_res.endpoints]
            graph_junctions = [{"x": pt.x, "y": pt.y} for pt in graph_res.junctions]
            graph_nodes = [
                {"id": n.node_id, "type": n.node_type, "x": n.point.x, "y": n.point.y,
                 "branch_count": n.branch_count, "capture_component": n.capture_component}
                for n in graph_res.nodes
            ]
            graph_branches = [{"source_node_id": b.source_node_id, "target_node_id": b.target_node_id,
                               "branch_id": b.branch_id, "path_length_pixels": b.path_length_pixels}
                              for b in graph_res.branches]
            branch_count = len(graph_branches)
        except Exception as exc:
            logger.warning("Graph analysis in golden inspection: %s", exc)
            graph_endpoints, graph_junctions, graph_nodes, graph_branches, branch_count = [], [], [], [], 0

        timed("graph_construction", stage)
        stage = perf_counter()
        # B. Wire & Tape Colour Identification (Green, Dark Blue, Grey, Black)
        try:
            color_res = self.color_service.identify_colors(test_image_bgr, harness_mask=test_mask, mask_is_authoritative=True, include_visuals=False)
            color_map = {c.color_id: c for c in color_res.colors}
            colored_tapes = {
                "green": {
                    "color_id": "green",
                    "name": "Green Tape",
                    "detected": color_map.get("green").detected if "green" in color_map else False,
                    "status": color_map.get("green").status if "green" in color_map else "Not detected",
                    "confidence": None,
                    "percentage": round(color_map.get("green").percentage, 2) if "green" in color_map else 0.0,
                    "color_hex": "#22c55e",
                    "description": "Green position marking tape detected along wire harness branches",
                },
                "dark_blue": {
                    "color_id": "dark_blue",
                    "name": "Dark Blue Tape",
                    "detected": color_map.get("dark_blue").detected if "dark_blue" in color_map else False,
                    "status": color_map.get("dark_blue").status if "dark_blue" in color_map else "Not detected",
                    "confidence": None,
                    "percentage": round(color_map.get("dark_blue").percentage, 2) if "dark_blue" in color_map else 0.0,
                    "color_hex": "#1e40af",
                    "description": "Dark Blue position tape detected on secondary branch junctions",
                },
                "grey": {
                    "color_id": "grey",
                    "name": "Grey Tape",
                    "detected": color_map.get("grey").detected if "grey" in color_map else False,
                    "status": color_map.get("grey").status if "grey" in color_map else "Not detected",
                    "confidence": None,
                    "percentage": round(color_map.get("grey").percentage, 2) if "grey" in color_map else 0.0,
                    "color_hex": "#94a3b8",
                    "description": "Grey protective tape detected on harness bundle",
                },
                "black": {
                    "color_id": "black",
                    "name": "Black Sheathing / Tape",
                    "detected": color_map.get("black").detected if "black" in color_map else False,
                    "status": color_map.get("black").status if "black" in color_map else "Not detected",
                    "confidence": None,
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
                        "confidence": None,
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
                "confidence": None,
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

        timed("color_ocr_and_summary", stage)
        topology_summary = {
            "terminal_count": terminal_count,
            "junction_count": junction_count,
            "branch_count": branch_count,
            "branches": graph_branches,
            "graph_nodes": graph_nodes,
            "transform": matrix.tolist() if matrix is not None else None,
            "registration_diagnostics": registration.summary(),
            "transformation": transform,
            "calibration": calibration_evidence,
            "projection_rejections": projection_rejections,
            "capture_registration": capture_registration.model_dump(mode="json") if capture_registration else None,
            "capture_registration_actor": capture_actor,
            "processing_stages_ms": timing,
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
        marked_data_url = ""
        stage = perf_counter()
        if matrix is not None:
            marked_image = test_image_bgr.copy()
            for rx, ry, rw, rh, tx, ty, label, probe, observed in overlay_marks:
                color = (210, 180, 0) if observed else (0, 160, 240)
                cv2.rectangle(marked_image, (rx, ry), (rx + rw, ry + rh), color, 2)
                cv2.circle(marked_image, (tx, ty), 3, color, -1)
                cv2.putText(marked_image, label, (rx, max(12, ry - 4)), 0, .42, color, 1, cv2.LINE_AA)
                if probe is not None and np.isfinite(probe).all() and np.max(np.abs(probe)) < 2**30:
                    a, b = (tuple(np.rint(point).astype(int)) for point in probe)
                    cv2.line(marked_image, a, b, color, 2, cv2.LINE_AA)
            timed("overlay_generation", stage)
            stage = perf_counter()
            _, png_buf = cv2.imencode(".png", marked_image)
            img_b64 = base64.b64encode(png_buf).decode("ascii")
            marked_data_url = f"data:image/png;base64,{img_b64}"
            timed("overlay_encoding", stage)
        timed("inspection_total", started)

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
        self, test_image: ImageArray, golden_w: int, golden_h: int, golden_bgr: ImageArray | None,
    ) -> tuple[NDArray[np.float32] | None, float]:
        result = self.register_images(golden_bgr, test_image, (golden_w, golden_h))
        return result.matrix, result.inlier_fraction

    def register_images(
        self, reference, workpiece, expected_size, *, reference_mask=None, workpiece_mask=None,
        layout: BoardRegistrationConfig | None = None, capture: CaptureRegistration | None = None,
        capture_sha256: str | None = None,
    ) -> RegistrationResult:
        """Estimate a board transform using distinctive, spatially distributed landmarks."""
        start = perf_counter()

        def finish(matrix, fraction, method, attempts):
            return RegistrationResult(matrix, fraction, method, attempts, round((perf_counter() - start) * 1000, 2))

        if reference is None or reference.shape[:2][::-1] != expected_size:
            return finish(None, 0.0, None, [{"method": None, "reasons": ["Reference missing or frame dimensions differ"]}])
        if layout is not None:
            matrix, diagnostics = self._controlled_alignment(reference, workpiece, layout, capture, capture_sha256)
            method = layout.method if matrix is not None else None
            fraction = diagnostics.get("fit_inlier_fraction", 0.0) if matrix is not None else 0.0
            return finish(matrix, fraction, method, [{"method": layout.method, **diagnostics}])
        if capture is not None:
            return finish(None, 0.0, None, [{"method": None, "reasons": ["Reference has no matching board layout"]}])
        if np.array_equal(reference, workpiece):
            if np.ptp(reference) == 0:
                return finish(None, 0.0, None, [{"method": None, "reasons": ["Uniform frame"]}])
            return finish(np.eye(3, dtype=np.float32), 1.0, "identical_frame", [])
        if min(float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).std()) for img in (reference, workpiece)) < 3:
            return finish(None, 0.0, None, [{"method": None, "reasons": ["Insufficient image variation"]}])

        settings = self.registration_settings
        grayscale = [cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) for img in (reference, workpiece)]
        masks = []
        for image, mask in ((reference, reference_mask), (workpiece, workpiece_mask)):
            if mask is None:
                mask = self.segmentation_service.segment(image, generate_visuals=False).binary_mask
            h, w = mask.shape
            margin = max(3, round(min(h, w) * settings.foreground_margin_fraction))
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * margin + 1, 2 * margin + 1))
            interior = cv2.bitwise_not(cv2.dilate(mask, kernel))
            interior[:margin] = interior[-margin:] = 0
            interior[:, :margin] = interior[:, -margin:] = 0
            masks.append(interior)
        attempts = []
        for method, detector, norm, ratio in (
            ("masked_orb", cv2.ORB_create(settings.max_features), cv2.NORM_HAMMING, settings.orb_ratio),
            ("masked_sift", cv2.SIFT_create(nfeatures=settings.max_features, contrastThreshold=0.018),
             cv2.NORM_L2, settings.sift_ratio),
        ):
            started = perf_counter()
            try:
                points = [detector.detectAndCompute(gray, mask) for gray, mask in zip(grayscale, masks)]
                matched = self._match_landmarks(points, norm, ratio, min(reference.shape[:2]))
                matrix, diagnostics = self._validate_alignment(matched, reference.shape[:2], workpiece.shape[:2])
                diagnostics["detected_keypoints"] = [len(keypoints) for keypoints, _ in points]
            except cv2.error as exc:
                logger.warning("Board registration %s failed: %s", method, exc)
                matrix, diagnostics = None, {"reasons": ["Feature extraction or geometric fit failed"]}
            attempts.append({
                "method": method, "elapsed_ms": round((perf_counter() - started) * 1000, 2), **diagnostics,
            })
            if matrix is not None:
                return finish(matrix, diagnostics["fit_inlier_fraction"], method, attempts)
        return finish(None, 0.0, None, attempts)

    @staticmethod
    def _detect_markers(image, dictionary):
        aruco = cv2.aruco
        parameters = aruco.DetectorParameters()
        parameters.cornerRefinementMethod = aruco.CORNER_REFINE_SUBPIX
        detector = aruco.ArucoDetector(aruco.getPredefinedDictionary(getattr(aruco, dictionary)), parameters)
        corners, ids, _ = detector.detectMarkers(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))
        groups = {}
        for tag, corners_xy in zip(ids.ravel() if ids is not None else [], corners):
            groups.setdefault(int(tag), []).append(corners_xy[0])
        return groups

    def _controlled_alignment(self, reference, workpiece, layout, capture, capture_sha256):
        diagnostics = {"board_id": layout.board_id, "board_revision": layout.revision, "reasons": []}
        reasons = diagnostics["reasons"]
        if capture is not None and (
            capture.image_sha256 != capture_sha256
            or (capture.board_id, capture.revision) != (layout.board_id, layout.revision)
        ):
            reasons.append("Capture image hash or board identity and revision do not match")
            return None, diagnostics

        matches, reserved, identities = [], [], []
        minimum_fit, minimum_checks = 6, 4
        if layout.method == "fiducial":
            if capture is not None and capture.landmarks:
                reasons.append("Manual correspondences are not valid for a fiducial layout")
                return None, diagnostics
            if not hasattr(cv2, "aruco") or not hasattr(cv2.aruco, "ArucoDetector"):
                reasons.append("Fiducial detector unavailable in this OpenCV runtime")
                return None, diagnostics
            try:
                baseline, observed = (self._detect_markers(image, layout.dictionary) for image in (reference, workpiece))
            except cv2.error:
                reasons.append("Fiducial detection failed in the reference or workpiece")
                return None, diagnostics
            expected = {item.marker_id for item in layout.markers}
            diagnostics.update(
                missing_reference_markers=sorted(expected - baseline.keys()),
                missing_workpiece_markers=sorted(expected - observed.keys()),
                unexpected_reference_markers=sorted(baseline.keys() - expected),
                unexpected_workpiece_markers=sorted(observed.keys() - expected),
                duplicate_marker_ids=sorted({
                    key for table in (baseline, observed) for key, values in table.items() if len(values) > 1
                }),
            )
            if any(diagnostics[key] for key in diagnostics if key.endswith("markers") or key == "duplicate_marker_ids"):
                reasons.append("Detected marker identities differ from the configured unique board layout")
                return None, diagnostics
            for marker in layout.markers:
                if np.max(np.linalg.norm(np.float32(marker.corners) - baseline[marker.marker_id][0], axis=1)) > 3:
                    reasons.append(f"Marker {marker.marker_id} corners differ from the bound reference image")
                    return None, diagnostics
                for index, (source, target) in enumerate(zip(marker.corners, observed[marker.marker_id][0])):
                    matches.append((source, target))
                    reserved.append(marker.role == "check")
                    identities.append(f"{marker.marker_id}:{index}")
            minimum_fit, minimum_checks = 12, 8
        else:
            if capture is None or capture_sha256 is None or not capture.landmarks:
                reasons.append("Authorized, image-bound manual correspondences are required")
                return None, diagnostics
            declared = {item.landmark_id for item in layout.landmarks}
            if capture.landmarks.keys() != declared or len(set(capture.landmarks.values())) != len(declared):
                reasons.append("Manual landmark IDs and distinct image points must match the layout")
                return None, diagnostics
            h, w = workpiece.shape[:2]
            if any(not (0 <= x < w and 0 <= y < h) for x, y in capture.landmarks.values()):
                reasons.append("Workpiece landmark outside the decoded image")
                return None, diagnostics
            for item in layout.landmarks:
                matches.append((item.point, capture.landmarks[item.landmark_id]))
                reserved.append(item.role == "check")
                identities.append(item.landmark_id)

        try:
            matrix, fit = self._validate_alignment(
                matches, reference.shape[:2], workpiece.shape[:2],
                reserved=np.array(reserved), minimum_fit=minimum_fit, minimum_checks=minimum_checks,
            )
        except cv2.error:
            reasons.append("Degenerate controlled board geometry")
            return None, diagnostics
        diagnostics.update(fit)
        for item, name in zip(diagnostics.get("matches", []), identities):
            item["control_id"] = name
        return matrix, diagnostics

    @staticmethod
    def _match_landmarks(points, norm, ratio, short_edge):
        (source, descriptors_a), (target, descriptors_b) = points
        if descriptors_a is None or descriptors_b is None or min(len(source), len(target)) < 4:
            return []
        matcher = cv2.BFMatcher(norm)
        forward = [pair[0] for pair in matcher.knnMatch(descriptors_a, descriptors_b, k=2)
                   if len(pair) == 2 and pair[0].distance < ratio * pair[1].distance]
        reverse = {pair[0].queryIdx: pair[0].trainIdx for pair in matcher.knnMatch(descriptors_b, descriptors_a, k=2)
                   if len(pair) == 2 and pair[0].distance < ratio * pair[1].distance}
        occupied_a, occupied_b = set(), set()
        matches = []
        quantum = max(4, round(short_edge * 0.012))
        for match in sorted(forward, key=lambda item: (item.distance, item.queryIdx)):
            if reverse.get(match.trainIdx) != match.queryIdx:
                continue
            point_a, point_b = source[match.queryIdx].pt, target[match.trainIdx].pt
            cell_a, cell_b = (tuple(int(value // quantum) for value in pt) for pt in (point_a, point_b))
            if cell_a in occupied_a or cell_b in occupied_b:
                continue
            occupied_a.add(cell_a)
            occupied_b.add(cell_b)
            matches.append((point_a, point_b))
        return matches

    def _validate_alignment(
        self, matches, reference_shape, workpiece_shape, *, reserved=None, minimum_fit=None, minimum_checks=None,
    ):
        settings = self.registration_settings
        diagnostics = {"mutual_matches": len(matches), "reasons": [], "matches": []}
        reasons = diagnostics["reasons"]
        minimum_fit = minimum_fit or settings.minimum_inliers
        minimum_checks = minimum_checks or settings.minimum_holdout_inliers
        if len(matches) < minimum_fit + minimum_checks:
            reasons.append("Too few distinct mutual landmarks")
            return None, diagnostics
        coordinates = np.asarray(matches, np.float32)
        source, target = coordinates[:, 0, :], coordinates[:, 1, :]
        rh, rw = reference_shape
        h, w = workpiece_shape
        size = np.array([rw, rh])
        # Allocate independent features from populated regions before looking at fit residuals.
        grid = np.floor(source / size * [5, 3]).astype(int)
        cells = sorted({tuple(cell) for cell in grid})
        holdout = reserved if reserved is not None else np.zeros(len(source), dtype=bool)
        if reserved is None:
            for cell in cells:
                indices = np.flatnonzero(np.all(grid == cell, axis=1))
                holdout[indices[1::4]] = True
        if np.count_nonzero(holdout) < minimum_checks:
            reasons.append("Too few spatially reserved check matches")
        if np.count_nonzero(~holdout) < 4:
            return None, diagnostics
        threshold = max(1.5, min(h, w) * settings.ransac_threshold_fraction)
        matrix, flags = cv2.findHomography(source[~holdout], target[~holdout], cv2.USAC_MAGSAC, threshold)
        if matrix is None or flags is None or not np.isfinite(matrix).all() or np.linalg.matrix_rank(matrix) != 3:
            reasons.append("Degenerate homography")
            return None, diagnostics

        errors = np.linalg.norm(cv2.perspectiveTransform(source[:, None, :], matrix)[:, 0, :] - target, axis=1)
        inliers = np.zeros(len(source), dtype=bool)
        inliers[~holdout] = flags.ravel().astype(bool)
        checked = holdout & (errors <= threshold)
        intersection = inliers | checked
        if not inliers.any():
            reasons.append("No fit inliers")
            return None, diagnostics
        reference_span = np.ptp(source[inliers], axis=0) / size
        workpiece_span = np.ptp(target[inliers], axis=0) / [w, h]
        reference_hull = cv2.contourArea(cv2.convexHull(source[inliers])) / (rw * rh)
        workpiece_hull = cv2.contourArea(cv2.convexHull(target[inliers])) / (w * h)
        inlier_fraction = float(np.count_nonzero(inliers) / np.count_nonzero(~holdout))
        holdout_total = int(np.count_nonzero(holdout))
        holdout_count = int(np.count_nonzero(checked))
        holdout_cells = len({tuple(cell) for cell in grid[checked]})
        p50 = float(np.median(errors[inliers]))
        corners = np.float32([[0, 0], [rw - 1, 0], [rw - 1, rh - 1], [0, rh - 1]])
        warped = cv2.perspectiveTransform(corners[None, :, :], matrix)[0]
        denominator = corners @ matrix[2, :2] + matrix[2, 2]
        signed_area = cv2.contourArea(warped, oriented=True) / (w * h)
        good_horizon = np.all(denominator > 0) or np.all(denominator < 0)
        overlap = 0.0
        if good_horizon and np.isfinite(warped).all() and cv2.isContourConvex(warped):
            frame = np.float32([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]])
            intersection_area, _ = cv2.intersectConvexConvex(warped, frame)
            overlap = float(intersection_area / (w * h))
        if not (good_horizon and 0.3 <= signed_area <= 2.5 and overlap >= 0.45):
            reasons.append("Projected board has implausible geometry or insufficient overlap")
        if (int(np.count_nonzero(inliers)) < minimum_fit
                or inlier_fraction < settings.minimum_inlier_fraction or p50 > threshold * 0.75):
            reasons.append("Insufficient robust fit support")
        span_threshold = [settings.minimum_x_span_fraction, settings.minimum_y_span_fraction]
        if (np.any(reference_span < span_threshold) or np.any(workpiece_span < span_threshold)
                or min(reference_hull, workpiece_hull) < settings.minimum_hull_fraction):
            reasons.append("Inliers do not cover the board in both frames")
        if (holdout_count < minimum_checks or (reserved is None and holdout_cells < settings.minimum_holdout_cells)
                or holdout_count / max(1, holdout_total) < settings.minimum_holdout_fraction):
            reasons.append("Held-out landmark checks lack support or coverage")
        if reserved is not None:
            check_span = np.ptp(source[holdout], axis=0) / size
            if (np.any(check_span < [0.28, 0.20]) or holdout_count != holdout_total
                    or np.count_nonzero(inliers) != np.count_nonzero(~holdout)):
                reasons.append("Declared checks lack spatial spread or a controlled landmark failed reprojection")
        holdout_median = float(np.median(errors[holdout])) if holdout_total else None
        if holdout_median is not None and not np.isfinite(holdout_median):
            holdout_median = None
        diagnostics.update(
            fit_matches=int(np.count_nonzero(~holdout)), fit_inliers=int(np.count_nonzero(inliers)),
            fit_inlier_fraction=inlier_fraction, fit_median_error_px=p50,
            reference_span_fraction=reference_span.tolist(), workpiece_span_fraction=workpiece_span.tolist(),
            reference_hull_fraction=reference_hull, workpiece_hull_fraction=workpiece_hull,
            holdout_matches=holdout_total, holdout_inliers=holdout_count, holdout_cells=holdout_cells,
            reprojection_threshold_px=threshold,
            holdout_median_error_px=holdout_median,
            projected_overlap_fraction=overlap, candidate_matrix=matrix.tolist(),
            matches=[
                {"reference": a.tolist(), "workpiece": b.tolist(), "held_out": bool(held),
                 "supported": bool(supported), "error_px": float(error) if np.isfinite(error) else None}
                for a, b, held, supported, error in zip(source, target, holdout, intersection, errors)
            ],
        )
        return (matrix.astype(np.float32) if not reasons else None), diagnostics


golden_inspection_service = GoldenInspectionService()
