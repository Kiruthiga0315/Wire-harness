from __future__ import annotations

import base64
import math
import time
from dataclasses import dataclass
from typing import Any, Mapping

import cv2
import numpy as np
from numpy.typing import NDArray
from skimage.morphology import skeletonize

from app.schemas.feature_extraction import (
    BoundingBox,
    BranchFeature,
    CandidateRegionForPartId,
    ConnectorFeature,
    ContourDescriptor,
    ContourInformation,
    EdgeStatistics,
    EndpointCandidate,
    FeatureExtractionRequest,
    FeatureExtractionResponse,
    FeatureVisualizations,
    GeometricFeatures,
    ImageDimensions,
    JunctionCandidate,
    MainHarnessContour,
    NoiseCleaningSummary,
    PairwiseDistance,
    QualityControlSummary,
    SkeletonFeatures,
    TerminalFeature,
)
from app.services.harness_graph_service import (
    GraphBranch,
    GraphNode,
    GraphPoint,
    HarnessGraphResult,
    HarnessGraphService,
)
from app.services.harness_segmentation_service import (
    HarnessSegmentationResult,
    HarnessSegmentationService,
    ImageArray,
)
from app.services.image_preprocessing_service import (
    ImagePreprocessingService,
    image_preprocessing_service,
)


def _encode_image_base64(image: ImageArray, is_mask: bool = False) -> str:
    """Encode an OpenCV image to base64 PNG for crisp, lossless feature overlays."""
    encoded, buf = cv2.imencode(".png", image)
    if not encoded:
        raise RuntimeError("Failed to encode image to base64")
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


@dataclass(slots=True)
class RawEdgeFeatures:
    raw_edges: ImageArray
    boundary_edges: ImageArray
    filtered_edges: ImageArray
    stats: EdgeStatistics


@dataclass(slots=True)
class RawContourFeatures:
    contours_info: ContourInformation
    raw_contours: list[NDArray[np.int32]]
    hierarchy: NDArray[np.int32] | None
    main_contour_index: int | None


@dataclass(slots=True)
class OrderedBranchPath:
    branch_id: str
    source_node: str
    target_node: str
    points: list[tuple[int, int]]
    path_length_px: float
    straight_dist_px: float
    straightness_ratio: float
    orientation_deg: float
    mean_curvature: float
    max_bend_angle_deg: float
    estimated_width_px: float
    compact_path: list[list[int]]


class FeatureExtractionService:
    """Universal Feature Extraction Module for AI Wire Harness Inspection.

    Extracts:
    1. Automatic non-destructive image preprocessing and quality gating.
    2. Edge extraction (Canny edges, harness boundary gating, background edge suppression).
    3. Contour extraction (external/internal contours, hierarchy, main harness contour, geometric shape properties).
    4. Skeleton & Centerline extraction (1-px skeleton, ordered paths, crossing vs. joint discrimination).
    5. Wire width estimation using Euclidean distance transform along branches.
    6. Geometric feature extraction (angles, distances, curvature, bend angles, straightness).
    7. Wire & branch features (ordered coordinates, tangent vectors, lengths in pixels).
    8. Terminal and Joint candidate support (shape descriptors and ROIs for Part Identification).
    9. 10 Diagnostic Engineering View Visualizations.
    10. Quality Control summary with PASS / REVIEW / REJECT statuses and explanations.
    """

    def __init__(
        self,
        *,
        segmentation_service: HarnessSegmentationService | None = None,
        graph_service: HarnessGraphService | None = None,
        preprocessing_service: ImagePreprocessingService | None = None,
    ) -> None:
        self.segmentation_service = segmentation_service or HarnessSegmentationService()
        self.graph_service = graph_service or HarnessGraphService()
        self.preprocessing_service = preprocessing_service or image_preprocessing_service

    def extract_features(
        self,
        image: ImageArray,
        *,
        seg_result: HarnessSegmentationResult | None = None,
        mask: ImageArray | None = None,
        config: FeatureExtractionRequest | None = None,
    ) -> FeatureExtractionResponse:
        """Run the end-to-end feature extraction pipeline on the active harness image."""
        started_time = time.perf_counter()
        warnings: list[str] = []
        errors: list[str] = []
        review_reasons: list[str] = []

        self._validate_input_image(image)
        cfg = config or FeatureExtractionRequest()
        h, w = image.shape[:2]
        channels = image.shape[2] if image.ndim == 3 else 1
        dimensions = ImageDimensions(width=w, height=h, channels=channels)

        # Step 1: Non-destructive image quality & suitability assessment (preserving exact coordinates)
        quality_metrics = self.preprocessing_service.assess_quality(image)
        suitability_warning: str | None = None
        if quality_metrics.quality_notes:
            warnings.extend(quality_metrics.quality_notes)
            suitability_warning = "; ".join(quality_metrics.quality_notes)
        if quality_metrics.quality_status in ("REJECT", "REVIEW"):
            review_reasons.extend(quality_metrics.quality_notes)

        # Step 2: Use existing pipeline stages (Isolated Harness, Binary Mask, Contours, Skeleton)
        if seg_result is None and mask is None:
            try:
                seg_result = self.segmentation_service.segment(image)
            except Exception as exc:
                errors.append(f"Segmentation failed: {exc}")

        if seg_result is not None:
            if seg_result.binary_mask.shape[:2] != (h, w):
                raise ValueError("Segmentation output dimensions do not match the current uploaded image")
            original_mask = (seg_result.binary_mask > 0).astype(np.uint8) * 255
            isolated_harness = (
                seg_result.isolated_harness_image.copy()
                if seg_result.isolated_harness_image is not None
                and seg_result.isolated_harness_image.shape[:2] == (h, w)
                else self._build_isolated_harness(image, original_mask)
            )
            raw_skeleton_img = (
                seg_result.skeleton_image.copy()
                if seg_result.skeleton_image.shape[:2] == (h, w)
                else (skeletonize(original_mask > 0).astype(np.uint8) * 255)
            )
        elif mask is not None:
            if mask.shape[:2] != (h, w):
                mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_NEAREST)
            original_mask = (mask > 0).astype(np.uint8) * 255
            isolated_harness = self._build_isolated_harness(image, original_mask)
            raw_skeleton_img = skeletonize(original_mask > 0).astype(np.uint8) * 255
        else:
            original_mask = np.zeros((h, w), dtype=np.uint8)
            isolated_harness = np.full_like(image, 255)
            raw_skeleton_img = np.zeros((h, w), dtype=np.uint8)

        # Step 3: Noise removal & spur pruning (keeping original_mask and cleaned_mask separate)
        (
            cleaned_mask,
            cleaned_skeleton_img,
            removed_noise_mask,
            uncertain_preserved_boxes,
            noise_summary,
        ) = self._clean_mask_and_skeleton(
            raw_original=image,
            original_mask=original_mask,
            raw_skeleton=raw_skeleton_img,
            isolated_harness=isolated_harness,
        )
        cleaned_isolated_harness = self._build_isolated_harness(image, cleaned_mask)

        # Check mask occupancy
        occupied_ratio = float(cv2.countNonZero(cleaned_mask)) / float(max(1, h * w))
        if occupied_ratio < 0.005:
            msg = "No clear wire-harness structure detected in the uploaded image."
            errors.append(msg)
            review_reasons.append(msg)
            suitability_warning = f"{suitability_warning}; {msg}" if suitability_warning else msg

        # Step 4: Edge Extraction (Canny + Mask-Gated Background Filtering)
        edge_data = self._extract_edges(
            isolated_harness,
            cleaned_mask,
            low_thresh=cfg.canny_low_threshold,
            high_thresh=cfg.canny_high_threshold,
        )

        # Step 5: Contour Extraction & Hierarchy on cleaned_mask
        contour_data = self._extract_contours(
            cleaned_mask,
            min_area=cfg.min_contour_area,
        )

        # Step 6: Skeleton Graph & Branch Topology using the cleaned skeleton
        skeleton_bool = cleaned_skeleton_img > 0
        graph_result = self.graph_service.analyse(
            cleaned_mask,
            base_image=cleaned_isolated_harness,
            skeleton_mask=cleaned_skeleton_img,
        )

        dist_transform = cv2.distanceTransform(cleaned_mask, cv2.DIST_L2, 5)

        ordered_branches = self._trace_branch_paths(
            skeleton_bool,
            graph_result.nodes,
            graph_result.branches,
            dist_transform=dist_transform,
            curvature_window=cfg.curvature_window,
        )

        # Step 7: Junction Classification (Crossing vs. Joint vs. Uncertain)
        junction_candidates = self._classify_junctions(
            graph_result.nodes,
            ordered_branches,
        )
        uncertain_junctions = [j for j in junction_candidates if j.is_uncertain]
        if uncertain_junctions:
            review_reasons.append(
                f"{len(uncertain_junctions)} wire junction(s) exhibit ambiguous branching requiring review"
            )

        # Step 8: Endpoint Candidates
        endpoint_candidates = self._extract_endpoints_with_tangents(
            graph_result.nodes,
            ordered_branches,
        )

        # Step 9: Main Wire Trunk Identification
        trunk_branch_ids = self._identify_trunk_branches(ordered_branches)

        # Step 10: Connector Detection (C1, C2, ...)
        connectors = self._detect_connectors(
            isolated_harness=cleaned_isolated_harness,
            cleaned_mask=cleaned_mask,
            dist_transform=dist_transform,
            skeleton_bool=skeleton_bool,
            endpoints=endpoint_candidates,
            contour_data=contour_data,
        )

        # Step 11: Terminal & Individual Terminal-Pin Detection (T1, T2, ...)
        terminals = self._detect_terminals_and_pins(
            raw_original=image,
            isolated_harness=cleaned_isolated_harness,
            cleaned_mask=cleaned_mask,
            dist_transform=dist_transform,
            endpoints=endpoint_candidates,
            branches=ordered_branches,
            connectors=connectors,
            contour_data=contour_data,
            uncertain_preserved_boxes=uncertain_preserved_boxes,
            is_blurry=quality_metrics.is_blurry,
        )

        # Link pin IDs back to parent connectors
        if connectors and terminals:
            updated_connectors: list[ConnectorFeature] = []
            for conn in connectors:
                pin_ids = [t.id for t in terminals if t.parent_connector_id == conn.id]
                updated_connectors.append(conn.model_copy(update={"pin_ids": pin_ids}))
            connectors = updated_connectors

        # Step 12: YOLO Availability Check & Inference (if trained weights exist)
        yolo_available, yolo_status, yolo_terminals, yolo_connectors = self._run_yolo_detection(image)
        if yolo_available:
            terminals, connectors = self._merge_yolo_detections(
                terminals, connectors, yolo_terminals, yolo_connectors
            )

        # Step 13: Candidate Regions for Part Identification (backward compatible)
        candidate_rois = self._extract_candidate_rois_for_part_id(
            cleaned_isolated_harness,
            cleaned_mask,
            endpoint_candidates,
            junction_candidates,
        )

        # Step 14: Geometric Features (kept in API schema for backward compatibility)
        geometric_features = self._calculate_geometric_features(
            endpoint_candidates,
            junction_candidates,
            ordered_branches,
        )

        # Quality Control Status Evaluation
        seg_conf = seg_result.segmentation_confidence if seg_result else 0.85
        if quality_metrics.quality_status == "REJECT" or occupied_ratio < 0.005:
            qc_status = "REJECT"
        elif (
            quality_metrics.quality_status == "REVIEW"
            or len(uncertain_junctions) > 0
            or any(t.is_uncertain for t in terminals)
            or seg_conf < 0.70
        ):
            qc_status = "REVIEW"
        else:
            qc_status = "PASS"

        qc_summary = QualityControlSummary(
            quality_status=qc_status,
            segmentation_confidence=round(seg_conf, 2),
            image_quality_status=quality_metrics.quality_status,
            detected_components_count=contour_data.contours_info.total_contours,
            endpoints_count=len(endpoint_candidates),
            junction_candidates_count=len(junction_candidates),
            branches_count=len(ordered_branches),
            uncertain_junctions_count=len(uncertain_junctions),
            extraction_warnings=warnings,
            reasons_for_review_or_reject=review_reasons,
        )

        # Step 15: Generate Visual Engineering Views
        visualizations: FeatureVisualizations | None = None
        if cfg.generate_visualizations:
            visualizations = self._generate_visualizations(
                raw_original=image,
                preprocessed_img=cleaned_isolated_harness,
                mask=cleaned_mask,
                isolated_harness_img=isolated_harness,
                removed_noise_mask=removed_noise_mask,
                uncertain_preserved_boxes=uncertain_preserved_boxes,
                edge_data=edge_data,
                contour_data=contour_data,
                skeleton_img=cleaned_skeleton_img,
                endpoints=endpoint_candidates,
                junctions=junction_candidates,
                branches=ordered_branches,
                trunk_branch_ids=trunk_branch_ids,
                terminals=terminals,
                connectors=connectors,
                candidate_rois=candidate_rois,
            )

        branch_schemas = [
            BranchFeature(
                branch_id=b.branch_id,
                start_node=b.source_node,
                end_node=b.target_node,
                path_length_pixels=round(b.path_length_px, 2),
                straight_distance_pixels=round(b.straight_dist_px, 2),
                straightness_ratio=round(b.straightness_ratio, 4),
                orientation_deg=round(b.orientation_deg, 2),
                mean_curvature=round(b.mean_curvature, 5),
                max_bend_angle_deg=round(b.max_bend_angle_deg, 2),
                estimated_width_pixels=round(b.estimated_width_px, 2),
                compact_path=b.compact_path,
            )
            for b in ordered_branches
        ]

        skeleton_features = SkeletonFeatures(
            total_wire_length_pixels=round(graph_result.total_wire_length_pixels, 2),
            uncalibrated=True,
            skeleton_pixel_count=int(np.count_nonzero(skeleton_bool)),
            endpoint_candidates=endpoint_candidates,
            junction_candidates=junction_candidates,
            branches=branch_schemas,
        )

        elapsed_ms = (time.perf_counter() - started_time) * 1000.0
        model_status_str = seg_result.model_status if seg_result else "HYBRID_CV_PIPELINE"

        return FeatureExtractionResponse(
            image_dimensions=dimensions,
            edge_statistics=edge_data.stats,
            contour_information=contour_data.contours_info,
            skeleton_features=skeleton_features,
            terminals=terminals,
            connectors=connectors,
            trunk_branch_ids=trunk_branch_ids,
            noise_cleaning=noise_summary,
            candidate_regions_for_part_id=candidate_rois,
            geometric_features=geometric_features,
            visualizations=visualizations,
            quality_control=qc_summary,
            model_status=model_status_str,
            yolo_available=yolo_available,
            yolo_status=yolo_status,
            image_suitability_warning=suitability_warning,
            processing_time_ms=round(elapsed_ms, 2),
            warnings=warnings,
            errors=errors,
        )

    # =========================================================================
    # 1. Edge Extraction
    # =========================================================================
    def _extract_edges(
        self,
        image: ImageArray,
        mask: ImageArray,
        low_thresh: int = 50,
        high_thresh: int = 150,
    ) -> RawEdgeFeatures:
        """Run Canny edge detection, gate by harness mask to remove background clutter."""
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image.copy()
        blurred = cv2.GaussianBlur(gray, (5, 5), 1.2)
        raw_edges = cv2.Canny(blurred, low_thresh, high_thresh)

        # Dilate mask slightly so boundary transitions are preserved inside the gate
        gate_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        gated_zone = cv2.dilate(mask, gate_kernel, iterations=1)

        # Wire and harness boundary edges are within the gated zone
        boundary_edges = cv2.bitwise_and(raw_edges, raw_edges, mask=gated_zone)

        # Filter out tiny disconnected speckles in boundary edges
        comp_count, labels, stats, _ = cv2.connectedComponentsWithStats(boundary_edges, connectivity=8)
        cleaned_boundary = np.zeros_like(boundary_edges)
        for label in range(1, comp_count):
            if stats[label, cv2.CC_STAT_AREA] >= 6:
                cleaned_boundary[labels == label] = 255

        # Edges outside the gate are background clutter/noise
        filtered_edges = cv2.bitwise_and(raw_edges, raw_edges, mask=cv2.bitwise_not(gated_zone))

        total_pixels = float(image.shape[0] * image.shape[1])
        total_edge_px = int(np.count_nonzero(raw_edges))
        boundary_edge_px = int(np.count_nonzero(cleaned_boundary))
        filtered_bg_px = int(np.count_nonzero(filtered_edges))
        edge_density = round(total_edge_px / total_pixels, 5) if total_pixels > 0 else 0.0

        stats_obj = EdgeStatistics(
            total_edge_pixels=total_edge_px,
            edge_density=edge_density,
            boundary_edge_pixels=boundary_edge_px,
            filtered_background_edges=filtered_bg_px,
        )

        return RawEdgeFeatures(
            raw_edges=raw_edges,
            boundary_edges=cleaned_boundary,
            filtered_edges=filtered_edges,
            stats=stats_obj,
        )

    # =========================================================================
    # 2. Contour Extraction
    # =========================================================================
    def _extract_contours(
        self,
        mask: ImageArray,
        min_area: float = 30.0,
    ) -> RawContourFeatures:
        """Extract external and internal contours, calculate shape descriptors, identify main harness."""
        contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)

        descriptors: list[ContourDescriptor] = []
        external_count = 0
        internal_count = 0
        main_contour_idx: int | None = None
        max_area = 0.0

        if hierarchy is not None and len(contours) > 0:
            h_data = hierarchy[0]
            for idx, cnt in enumerate(contours):
                area = float(cv2.contourArea(cnt))
                if area < min_area:
                    continue

                perimeter = float(cv2.arcLength(cnt, True))
                bx, by, bw, bh = cv2.boundingRect(cnt)
                aspect_ratio = round(float(bw) / float(bh), 3) if bh > 0 else 0.0
                bbox_area = float(bw * bh)
                extent = round(area / bbox_area, 3) if bbox_area > 0 else 0.0

                hull = cv2.convexHull(cnt)
                hull_area = float(cv2.contourArea(hull))
                solidity = round(area / hull_area, 3) if hull_area > 0 else 0.0

                parent_idx = int(h_data[idx][3])
                is_internal = parent_idx != -1
                if is_internal:
                    internal_count += 1
                else:
                    external_count += 1
                    if area > max_area:
                        max_area = area
                        main_contour_idx = idx

                descriptors.append(
                    ContourDescriptor(
                        contour_id=idx,
                        area=round(area, 2),
                        perimeter=round(perimeter, 2),
                        bounding_box=BoundingBox(x=bx, y=by, width=bw, height=bh),
                        aspect_ratio=aspect_ratio,
                        solidity=solidity,
                        extent=extent,
                        is_internal=is_internal,
                        hierarchy_level=1 if is_internal else 0,
                    )
                )

        main_harness_desc: MainHarnessContour | None = None
        if main_contour_idx is not None:
            mc = contours[main_contour_idx]
            bx, by, bw, bh = cv2.boundingRect(mc)
            moments = cv2.moments(mc)
            cx = float(moments["m10"] / moments["m00"]) if moments["m00"] != 0 else float(bx + bw / 2)
            cy = float(moments["m01"] / moments["m00"]) if moments["m00"] != 0 else float(by + bh / 2)
            hull = cv2.convexHull(mc)
            hull_area = float(cv2.contourArea(hull))
            sol = round(max_area / hull_area, 3) if hull_area > 0 else 0.0
            main_harness_desc = MainHarnessContour(
                area=round(max_area, 2),
                perimeter=round(float(cv2.arcLength(mc, True)), 2),
                bounding_box=BoundingBox(x=bx, y=by, width=bw, height=bh),
                aspect_ratio=round(float(bw) / float(bh), 3) if bh > 0 else 0.0,
                solidity=sol,
                extent=round(max_area / float(bw * bh), 3) if bw * bh > 0 else 0.0,
                center_x=round(cx, 1),
                center_y=round(cy, 1),
            )

        info = ContourInformation(
            total_contours=len(descriptors),
            external_contours_count=external_count,
            internal_contours_count=internal_count,
            main_harness_contour=main_harness_desc,
            significant_contours=descriptors[:100],
        )

        return RawContourFeatures(
            contours_info=info,
            raw_contours=contours,
            hierarchy=hierarchy,
            main_contour_index=main_contour_idx,
        )

    # =========================================================================
    # 3. Skeleton Branch Tracing & Curvature
    # =========================================================================
    def _trace_branch_paths(
        self,
        skeleton: NDArray[np.bool_],
        nodes: list[GraphNode] | Mapping[str, GraphNode],
        branches: list[GraphBranch] | Mapping[str, GraphBranch],
        dist_transform: ImageArray | None = None,
        curvature_window: int = 7,
    ) -> list[OrderedBranchPath]:
        """Order points along each branch path and compute curvature, bend angle, straightness, and wire width."""
        results: list[OrderedBranchPath] = []
        node_dict: dict[str, GraphNode] = (
            {n.node_id: n for n in nodes} if isinstance(nodes, list) else dict(nodes)
        )
        branch_list: list[GraphBranch] = (
            list(branches) if isinstance(branches, list) else list(branches.values())
        )
        node_lookup = {nid: (n.point.x, n.point.y) for nid, n in node_dict.items()}

        for idx_b, branch in enumerate(branch_list, start=1):
            b_id = f"B{idx_b}"
            src_pt = node_lookup.get(branch.source_node_id, (0, 0))
            tgt_pt = node_lookup.get(branch.target_node_id, (0, 0))
            raw_pts = getattr(branch, "points", None)
            if raw_pts and len(raw_pts) >= 2:
                pts = [(p.x, p.y) if hasattr(p, "x") else (p[0], p[1]) for p in raw_pts]
            else:
                pts = [src_pt, tgt_pt]

            ordered = self._order_branch_points(pts, start_hint=src_pt)

            # Euclidean straight line distance
            dx = float(ordered[-1][0] - ordered[0][0])
            dy = float(ordered[-1][1] - ordered[0][1])
            straight_dist = math.hypot(dx, dy)

            # Along-wire path length
            path_len = getattr(branch, "path_length_pixels", 0.0)
            if path_len <= 0.0:
                path_len = 0.0
                for i in range(1, len(ordered)):
                    path_len += math.hypot(ordered[i][0] - ordered[i - 1][0], ordered[i][1] - ordered[i - 1][1])

            straightness = (straight_dist / path_len) if path_len > 0 else 1.0
            straightness = min(1.0, max(0.0, straightness))

            # Orientation angle in degrees [0, 360)
            angle_rad = math.atan2(dy, dx)
            angle_deg = (math.degrees(angle_rad) + 360.0) % 360.0

            # Local curvature and maximum bend angle along the path
            mean_curv, max_bend = self._calculate_path_curvature(ordered, window=curvature_window)

            # Wire width estimation via distance transform
            mean_width = 0.0
            if dist_transform is not None and len(ordered) > 0:
                h_dt, w_dt = dist_transform.shape[:2]
                widths = []
                for px, py in ordered:
                    if 0 <= px < w_dt and 0 <= py < h_dt:
                        widths.append(float(dist_transform[py, px]) * 2.0)
                if widths:
                    mean_width = float(np.median(widths))

            # Compact subsampled path for lightweight transmission
            step = max(1, len(ordered) // 30)
            compact = [[p[0], p[1]] for p in ordered[::step]]
            if compact[-1] != [ordered[-1][0], ordered[-1][1]]:
                compact.append([ordered[-1][0], ordered[-1][1]])

            results.append(
                OrderedBranchPath(
                    branch_id=b_id,
                    source_node=branch.source_node_id,
                    target_node=branch.target_node_id,
                    points=ordered,
                    path_length_px=path_len,
                    straight_dist_px=straight_dist,
                    straightness_ratio=straightness,
                    orientation_deg=angle_deg,
                    mean_curvature=mean_curv,
                    max_bend_angle_deg=max_bend,
                    estimated_width_px=mean_width,
                    compact_path=compact,
                )
            )

        return results

    @staticmethod
    def _order_branch_points(
        points: list[tuple[int, int]],
        start_hint: tuple[int, int] | None = None,
    ) -> list[tuple[int, int]]:
        """Order an unordered set of 8-connected skeleton points into a continuous traversal."""
        if len(points) <= 2:
            return points

        pts_set = set(points)
        if start_hint is not None:
            start = min(points, key=lambda p: math.hypot(p[0] - start_hint[0], p[1] - start_hint[1]))
        else:
            start = min(points, key=lambda p: (p[0], p[1]))

        ordered: list[tuple[int, int]] = [start]
        pts_set.remove(start)

        current = start
        while pts_set:
            cx, cy = current
            best_next = None
            best_dist = 999999.0
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    candidate = (cx + dx, cy + dy)
                    if candidate in pts_set:
                        d = math.hypot(dx, dy)
                        if d < best_dist:
                            best_dist = d
                            best_next = candidate
            if best_next is not None:
                ordered.append(best_next)
                pts_set.remove(best_next)
                current = best_next
            else:
                next_nearest = min(pts_set, key=lambda p: math.hypot(p[0] - cx, p[1] - cy))
                ordered.append(next_nearest)
                pts_set.remove(next_nearest)
                current = next_nearest

        return ordered

    @staticmethod
    def _calculate_path_curvature(
        points: list[tuple[int, int]],
        window: int = 7,
    ) -> tuple[float, float]:
        """Compute mean curvature and maximum bend angle using tangent angle changes."""
        if len(points) < window * 2:
            return 0.0, 0.0

        half_w = max(1, window // 2)
        angles: list[float] = []

        for i in range(half_w, len(points) - half_w):
            p_prev = points[i - half_w]
            p_next = points[i + half_w]
            dx = p_next[0] - p_prev[0]
            dy = p_next[1] - p_prev[1]
            angles.append(math.atan2(dy, dx))

        if len(angles) < 2:
            return 0.0, 0.0

        angle_diffs: list[float] = []
        for i in range(1, len(angles)):
            diff = abs(angles[i] - angles[i - 1])
            if diff > math.pi:
                diff = 2 * math.pi - diff
            angle_diffs.append(diff)

        window_diffs: list[float] = []
        step_w = max(1, window)
        for i in range(step_w, len(angles)):
            w_diff = abs(angles[i] - angles[i - step_w])
            if w_diff > math.pi:
                w_diff = 2 * math.pi - w_diff
            window_diffs.append(w_diff)

        mean_curv = float(np.mean(angle_diffs)) if angle_diffs else 0.0
        bend_source = window_diffs if window_diffs else angle_diffs
        max_bend_deg = math.degrees(float(np.max(bend_source))) if bend_source else 0.0

        return mean_curv, max_bend_deg

    # =========================================================================
    # 4. Junction Classification: Crossing vs. Joint
    # =========================================================================
    @staticmethod
    def _classify_junctions(
        nodes: list[GraphNode] | Mapping[str, GraphNode],
        branches: list[OrderedBranchPath],
    ) -> list[JunctionCandidate]:
        """Discriminate between visual wire overlap crossings vs spliced joints.

        A junction with degree 4 having two opposing pairs of branch vectors (~180 deg)
        is a simple physical pass-through crossing.
        Non-orthogonal or degree-3/5+ junctions are true joint candidates or uncertain splices.
        """
        junctions: list[JunctionCandidate] = []
        node_list: list[GraphNode] = list(nodes) if isinstance(nodes, list) else list(nodes.values())

        j_idx = 0
        for node in node_list:
            if getattr(node, "node_type", "").upper() != "JUNCTION":
                continue

            j_idx += 1
            n_id = f"J{j_idx}"
            angles = [bo.angle_degrees for bo in getattr(node, "branch_orientations", [])]
            degree = getattr(node, "branch_count", len(angles))

            is_crossing = False
            is_uncertain = False

            if degree == 4 and len(angles) == 4:
                sorted_ang = sorted(angles)
                diff1 = abs((sorted_ang[2] - sorted_ang[0]) - 180.0)
                diff2 = abs((sorted_ang[3] - sorted_ang[1]) - 180.0)
                if diff1 < 35.0 and diff2 < 35.0:
                    is_crossing = True
                else:
                    is_uncertain = True
            elif degree >= 5:
                is_uncertain = True

            junctions.append(
                JunctionCandidate(
                    id=n_id,
                    x=node.point.x,
                    y=node.point.y,
                    branch_count=degree,
                    is_simple_crossing=is_crossing,
                    is_uncertain=is_uncertain,
                    branch_angles_deg=angles,
                )
            )

        return junctions

    # =========================================================================
    # 5. Endpoint Extraction & Tangent Angles
    # =========================================================================
    @staticmethod
    def _extract_endpoints_with_tangents(
        nodes: list[GraphNode] | Mapping[str, GraphNode],
        branches: list[OrderedBranchPath],
    ) -> list[EndpointCandidate]:
        """Extract terminal endpoints with outbound tangent angles."""
        endpoints: list[EndpointCandidate] = []
        node_list: list[GraphNode] = list(nodes) if isinstance(nodes, list) else list(nodes.values())

        ep_idx = 0
        for node in node_list:
            ntype = getattr(node, "node_type", "").upper()
            if ntype not in ("END_TERMINAL", "TERMINAL"):
                continue

            ep_idx += 1
            n_id = f"E{ep_idx}"
            orientations = getattr(node, "branch_orientations", [])
            tangent_deg = orientations[0].angle_degrees if orientations else 0.0

            endpoints.append(
                EndpointCandidate(
                    id=n_id,
                    x=node.point.x,
                    y=node.point.y,
                    tangent_angle_deg=round(tangent_deg, 2),
                    connection_degree=getattr(node, "branch_count", 1),
                )
            )

        return endpoints

    # =========================================================================
    # 6. Candidate Regions for Part Identification Module
    # =========================================================================
    @staticmethod
    def _extract_candidate_rois_for_part_id(
        image: ImageArray,
        mask: ImageArray,
        endpoints: list[EndpointCandidate],
        junctions: list[JunctionCandidate],
        roi_half_size: int = 18,
    ) -> list[CandidateRegionForPartId]:
        """Generate bounding regions for terminal pin connectors and spliced joints."""
        h, w = image.shape[:2]
        candidates: list[CandidateRegionForPartId] = []

        # 1. Terminal Candidates around endpoints
        for ep in endpoints:
            x1 = max(0, ep.x - roi_half_size)
            y1 = max(0, ep.y - roi_half_size)
            x2 = min(w, ep.x + roi_half_size)
            y2 = min(h, ep.y + roi_half_size)
            bw = x2 - x1
            bh = y2 - y1

            local_mask = mask[y1:y2, x1:x2]
            local_area = float(cv2.countNonZero(local_mask))
            local_aspect = round(float(bw) / float(bh), 3) if bh > 0 else 1.0

            candidates.append(
                CandidateRegionForPartId(
                    candidate_type="TERMINAL_CANDIDATE",
                    associated_node_id=ep.id,
                    bounding_box=BoundingBox(x=x1, y=y1, width=bw, height=bh),
                    local_area=local_area,
                    local_aspect_ratio=local_aspect,
                    note="Candidate endpoint location; awaiting Part Identification confirmation.",
                )
            )

        # 2. Joint Candidates around junctions
        for jc in junctions:
            size = roi_half_size + 6
            x1 = max(0, jc.x - size)
            y1 = max(0, jc.y - size)
            x2 = min(w, jc.x + size)
            y2 = min(h, jc.y + size)
            bw = x2 - x1
            bh = y2 - y1

            local_mask = mask[y1:y2, x1:x2]
            local_area = float(cv2.countNonZero(local_mask))
            local_aspect = round(float(bw) / float(bh), 3) if bh > 0 else 1.0

            candidates.append(
                CandidateRegionForPartId(
                    candidate_type="JOINT_CANDIDATE",
                    associated_node_id=jc.id,
                    bounding_box=BoundingBox(x=x1, y=y1, width=bw, height=bh),
                    local_area=local_area,
                    local_aspect_ratio=local_aspect,
                    note="Candidate junction node; awaiting Part Identification connector/joint confirmation.",
                )
            )

        return candidates

    # =========================================================================
    # 7. Geometric Features Aggregation
    # =========================================================================
    @staticmethod
    def _calculate_geometric_features(
        endpoints: list[EndpointCandidate],
        junctions: list[JunctionCandidate],
        branches: list[OrderedBranchPath],
    ) -> GeometricFeatures:
        """Calculate pairwise feature point distances, straightness distribution, max bend angles, and wire widths."""
        straightnesses = [b.straightness_ratio for b in branches]
        mean_straightness = float(np.mean(straightnesses)) if straightnesses else 1.0
        max_bends = [b.max_bend_angle_deg for b in branches]
        max_bend_deg = float(np.max(max_bends)) if max_bends else 0.0

        widths = [b.estimated_width_px for b in branches if b.estimated_width_px > 0]
        mean_width = float(np.mean(widths)) if widths else 0.0

        # Pairwise distances between nearest feature points
        pairwise: list[PairwiseDistance] = []
        all_points: list[tuple[str, int, int]] = []
        for ep in endpoints:
            all_points.append((ep.id, ep.x, ep.y))
        for jc in junctions:
            all_points.append((jc.id, jc.x, jc.y))

        for i in range(len(all_points)):
            for j in range(i + 1, min(len(all_points), i + 6)):
                id1, x1, y1 = all_points[i]
                id2, x2, y2 = all_points[j]
                dist = math.hypot(x2 - x1, y2 - y1)
                pairwise.append(
                    PairwiseDistance(
                        from_node=id1,
                        to_node=id2,
                        distance_pixels=round(dist, 2),
                    )
                )

        return GeometricFeatures(
            mean_branch_straightness=round(mean_straightness, 4),
            max_bend_angle_deg=round(max_bend_deg, 2),
            total_detected_joints=len(junctions),
            total_detected_terminals=len(endpoints),
            mean_estimated_wire_width_pixels=round(mean_width, 2),
            pairwise_feature_distances=pairwise[:40],
        )

    # =========================================================================
    # 8. Noise Removal, Spur Pruning & Isolated Harness Helpers
    # =========================================================================
    @staticmethod
    def _build_isolated_harness(image: ImageArray, mask: ImageArray) -> ImageArray:
        """Render harness foreground on a pure white background using exact mask."""
        isolated = np.full_like(image, 255)
        mask_bool = mask > 0
        if np.any(mask_bool):
            isolated[mask_bool] = image[mask_bool]
        return isolated

    @staticmethod
    def _extract_green_preprocessed_mask(raw_original: ImageArray) -> ImageArray | None:
        """Detect if the image is a green-highlighted preprocessed harness and extract only the green harness."""
        if raw_original.ndim != 3 or raw_original.shape[2] != 3:
            return None
        hsv = cv2.cvtColor(raw_original, cv2.COLOR_BGR2HSV)
        b, g, r = cv2.split(raw_original)
        green_excess = g.astype(np.int16) - np.maximum(b, r).astype(np.int16)

        # Vivid green harness pixels (rejecting yellow/pale board tint and red/blue/black boxes)
        strict_green = (
            (hsv[:, :, 0] >= 35)
            & (hsv[:, :, 0] <= 90)
            & (hsv[:, :, 1] >= 65)
            & (hsv[:, :, 2] >= 35)
            & (green_excess >= 18)
        )
        green_ratio = float(np.mean(strict_green))
        if green_ratio < 0.015:
            return None

        # Include softer anti-aliased green border pixels directly adjacent to strict green
        soft_green = (
            (hsv[:, :, 0] >= 32)
            & (hsv[:, :, 0] <= 95)
            & (hsv[:, :, 1] >= 45)
            & (hsv[:, :, 2] >= 28)
            & (green_excess >= 10)
        )
        dilated_strict = cv2.dilate(strict_green.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=1) > 0
        green_mask = ((strict_green | (soft_green & dilated_strict)).astype(np.uint8)) * 255

        # Gentle 3x3 close to bridge 1-px anti-aliased gaps without merging separate branches
        close_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        green_mask = cv2.morphologyEx(green_mask, cv2.MORPH_CLOSE, close_k, iterations=1)

        # Fill tiny internal pinholes inside green connectors/trunk
        cnts, hier = cv2.findContours(green_mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if hier is not None:
            for idx, h_info in enumerate(hier[0]):
                if h_info[3] != -1 and cv2.contourArea(cnts[idx]) <= 120:
                    cv2.drawContours(green_mask, cnts, idx, 255, -1)

        return green_mask

    @classmethod
    def _clean_mask_and_skeleton(
        cls,
        *,
        raw_original: ImageArray,
        original_mask: ImageArray,
        raw_skeleton: ImageArray,
        isolated_harness: ImageArray,
    ) -> tuple[ImageArray, ImageArray, ImageArray, list[BoundingBox], NoiseCleaningSummary]:
        """Remove background noise blobs and false skeleton spurs while preserving real pins and thin branches."""
        h, w = original_mask.shape[:2]
        total_pixels = float(h * w)
        cleaned_mask = original_mask.copy()
        removed_noise_mask = np.zeros_like(original_mask)
        work_skeleton = raw_skeleton

        uncertain_preserved_boxes: list[BoundingBox] = []
        removed_blobs = 0

        comp_count, labels, stats, _ = cv2.connectedComponentsWithStats(cleaned_mask, connectivity=8)
        if comp_count > 1:
            areas = stats[1:, cv2.CC_STAT_AREA]
            max_lbl = int(np.argmax(areas)) + 1
            main_mask = (labels == max_lbl).astype(np.uint8) * 255
            dist_to_main = cv2.distanceTransform(cv2.bitwise_not(main_mask), cv2.DIST_L2, 3)

            gray_iso = (
                cv2.cvtColor(isolated_harness, cv2.COLOR_BGR2GRAY)
                if isolated_harness.ndim == 3
                else isolated_harness.copy()
            )

            small_area_thresh = max(45, int(total_pixels * 0.00025))
            prox_thresh = max(36.0, 0.03 * float(max(h, w)))

            for lbl in range(1, comp_count):
                if lbl == max_lbl:
                    continue
                area = int(stats[lbl, cv2.CC_STAT_AREA])
                bx = int(stats[lbl, cv2.CC_STAT_LEFT])
                by = int(stats[lbl, cv2.CC_STAT_TOP])
                bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
                bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])

                if area >= small_area_thresh:
                    continue

                comp_pixels = labels == lbl
                min_dist = float(np.min(dist_to_main[comp_pixels]))
                span = max(bw, bh)
                aspect = max(bw / float(max(1, bh)), bh / float(max(1, bw)))
                # Contrast against white background in isolated harness
                fg_darkness = 255.0 - float(np.median(gray_iso[comp_pixels]))

                is_near_harness = min_dist <= prox_thresh and area >= 10
                is_thin_branch_or_pin = (aspect >= 2.2 and span >= 10 and area >= 10)
                is_crisp_pin_blob = area >= 15 and fg_darkness >= 45.0 and min_dist <= prox_thresh * 1.5

                if is_near_harness or is_thin_branch_or_pin or is_crisp_pin_blob:
                    # Preserve genuine small terminal pin / thin branch fragment; flag detached ones for review
                    if min_dist > 10.0 and area < small_area_thresh:
                        uncertain_preserved_boxes.append(BoundingBox(x=bx, y=by, width=bw, height=bh))
                else:
                    cleaned_mask[comp_pixels] = 0
                    removed_noise_mask[comp_pixels] = 255
                    removed_blobs += 1

        # Gentle spur pruning on skeleton without deleting real thin branches or terminal stubs
        sk = ((work_skeleton > 0) & (cleaned_mask > 0)).astype(np.uint8)
        removed_spurs = 0
        if cv2.countNonZero(sk) > 0:
            dt = cv2.distanceTransform((cleaned_mask > 0).astype(np.uint8), cv2.DIST_L2, 5)
            nb_kernel = np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], dtype=np.uint8)
            for _ in range(5):
                deg = cv2.filter2D(sk, cv2.CV_8U, nb_kernel, borderType=cv2.BORDER_CONSTANT) * sk
                eps = np.argwhere(deg == 1)
                if len(eps) == 0:
                    break
                to_remove: list[tuple[int, int]] = []
                for ey, ex in eps:
                    if sk[ey, ex] == 0:
                        continue
                    path = [(int(ey), int(ex))]
                    prev: tuple[int, int] | None = None
                    cy, cx = int(ey), int(ex)
                    arc_len = 0.0
                    hit_junction = False
                    j_rad = 0.0
                    while len(path) < 40:
                        y0, y1 = max(0, cy - 1), min(h, cy + 2)
                        x0, x1 = max(0, cx - 1), min(w, cx + 2)
                        nbs = [
                            (ny, nx)
                            for ny in range(y0, y1)
                            for nx in range(x0, x1)
                            if (ny, nx) != (cy, cx) and (ny, nx) != prev and sk[ny, nx]
                        ]
                        if not nbs:
                            break
                        if len(nbs) > 1 or deg[cy, cx] >= 3:
                            hit_junction = True
                            j_rad = float(dt[cy, cx])
                            break
                        ny, nx = nbs[0]
                        arc_len += 1.414 if (ny != cy and nx != cx) else 1.0
                        if deg[ny, nx] >= 3:
                            hit_junction = True
                            j_rad = float(dt[ny, nx])
                            break
                        path.append((ny, nx))
                        prev = (cy, cx)
                        cy, cx = ny, nx
                    if hit_junction and arc_len <= max(12.0, 1.8 * j_rad):
                        to_remove.extend(path)
                        removed_spurs += 1
                if not to_remove:
                    break
                for py, px in to_remove:
                    sk[py, px] = 0

        cleaned_skeleton = sk * 255
        summary = NoiseCleaningSummary(
            removed_noise_blobs=removed_blobs,
            removed_skeleton_spurs=removed_spurs,
            preserved_uncertain_components=len(uncertain_preserved_boxes),
        )
        return cleaned_mask, cleaned_skeleton, removed_noise_mask, uncertain_preserved_boxes, summary

    # =========================================================================
    # 9. Main Wire Trunk Identification
    # =========================================================================
    @staticmethod
    def _identify_trunk_branches(branches: list[OrderedBranchPath]) -> list[str]:
        """Identify the main wire trunk branches based on thickness and path dominance."""
        if not branches:
            return []
        widths = [b.estimated_width_px for b in branches if b.estimated_width_px > 0]
        median_w = float(np.median(widths)) if widths else 4.0
        scores = [
            (b.branch_id, b.estimated_width_px * math.sqrt(max(1.0, b.path_length_px)), b.estimated_width_px)
            for b in branches
        ]
        max_score = max(s[1] for s in scores)
        trunk_ids = [
            bid
            for bid, sc, bw in scores
            if (bw >= max(median_w * 1.35, 9.0) and sc >= 0.35 * max_score) or sc >= 0.85 * max_score
        ]
        if not trunk_ids:
            best = max(scores, key=lambda s: s[1])
            trunk_ids = [best[0]]
        return trunk_ids

    # =========================================================================
    # 10. Connector Detection (C1, C2, C3...)
    # =========================================================================
    @staticmethod
    def _detect_connectors(
        *,
        isolated_harness: ImageArray,
        cleaned_mask: ImageArray,
        dist_transform: ImageArray,
        skeleton_bool: NDArray[np.bool_],
        endpoints: list[EndpointCandidate],
        contour_data: RawContourFeatures,
    ) -> list[ConnectorFeature]:
        """Detect visible connector housings from local thickness, compactness, and endpoint proximity."""
        h, w = cleaned_mask.shape[:2]
        total_pixels = float(h * w)
        skel_radii = dist_transform[skeleton_bool] if np.any(skeleton_bool) else np.array([3.0])
        nom_r = float(np.clip(np.percentile(skel_radii, 30), 1.8, 7.0))

        # Thick localized bodies (wider than nominal thin wire radius)
        thick_thresh = max(5.5, nom_r * 1.9)
        thick_mask = ((dist_transform >= thick_thresh) & (cleaned_mask > 0)).astype(np.uint8) * 255
        if cv2.countNonZero(thick_mask) == 0:
            return []

        # Break narrow trunk necks with morphological opening so connectors don't merge with long trunk conduits
        open_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        thick_opened = cv2.morphologyEx(thick_mask, cv2.MORPH_OPEN, open_k, iterations=1)
        if cv2.countNonZero(thick_opened) > 0:
            thick_mask = thick_opened

        grow_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        thick_grown = cv2.bitwise_and(cv2.dilate(thick_mask, grow_k, iterations=2), cleaned_mask)

        comp_count, labels, stats, _ = cv2.connectedComponentsWithStats(thick_grown, connectivity=8)
        min_conn_area = max(120, int(total_pixels * 0.00022))
        max_conn_area = int(total_pixels * 0.025)
        max_conn_dim = int(0.16 * max(h, w))

        raw_boxes: list[tuple[int, int, int, int, float, bool]] = []
        for lbl in range(1, comp_count):
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            if area < min_conn_area or area > max_conn_area:
                continue
            bx = int(stats[lbl, cv2.CC_STAT_LEFT])
            by = int(stats[lbl, cv2.CC_STAT_TOP])
            bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
            bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
            if bw > max_conn_dim or bh > max_conn_dim:
                continue

            aspect = max(bw / float(max(1, bh)), bh / float(max(1, bw)))
            extent = area / float(max(1, bw * bh))

            # Reject elongated trunk conduit segments
            if aspect > 2.4:
                continue
            if extent < 0.45:
                continue

            near_ep = any(
                (bx - 14 <= ep.x <= bx + bw + 14) and (by - 14 <= ep.y <= by + bh + 14)
                for ep in endpoints
            )
            if not near_ep and extent < 0.58:
                continue

            conf = min(0.95, 0.58 + 0.22 * extent + (0.15 if near_ep else 0.0))
            uncertain = not near_ep and aspect > 2.0
            raw_boxes.append((bx, by, bw, bh, conf, uncertain))

        # Sort spatially (top-to-bottom, left-to-right) and assign C1, C2, ...
        raw_boxes.sort(key=lambda b: (b[1] // 40, b[0]))
        connectors: list[ConnectorFeature] = []
        for idx, (bx, by, bw, bh, conf, uncertain) in enumerate(raw_boxes, start=1):
            connectors.append(
                ConnectorFeature(
                    id=f"C{idx}",
                    label="connector_review" if uncertain else "connector",
                    bounding_box=BoundingBox(x=bx, y=by, width=bw, height=bh),
                    center_x=bx + bw // 2,
                    center_y=by + bh // 2,
                    pin_ids=[],
                    is_uncertain=uncertain,
                    source="OPENCV",
                    confidence=round(conf, 2),
                )
            )
        return connectors

    # =========================================================================
    # 11. Terminal & Individual Terminal-Pin Detection (T1, T2, T3...)
    # =========================================================================
    @staticmethod
    def _detect_terminals_and_pins(
        *,
        raw_original: ImageArray,
        isolated_harness: ImageArray,
        cleaned_mask: ImageArray,
        dist_transform: ImageArray,
        endpoints: list[EndpointCandidate],
        branches: list[OrderedBranchPath],
        connectors: list[ConnectorFeature],
        contour_data: RawContourFeatures,
        uncertain_preserved_boxes: list[BoundingBox],
        is_blurry: bool = False,
    ) -> list[TerminalFeature]:
        """Detect terminals and individual visible terminal pins without merging adjacent pins."""
        h, w = cleaned_mask.shape[:2]
        gray_raw = cv2.cvtColor(raw_original, cv2.COLOR_BGR2GRAY) if raw_original.ndim == 3 else raw_original.copy()
        hsv_raw = cv2.cvtColor(raw_original, cv2.COLOR_BGR2HSV) if raw_original.ndim == 3 else cv2.cvtColor(cv2.cvtColor(gray_raw, cv2.COLOR_GRAY2BGR), cv2.COLOR_BGR2HSV)
        hsv = cv2.cvtColor(isolated_harness, cv2.COLOR_BGR2HSV) if isolated_harness.ndim == 3 else hsv_raw

        # Estimate background intensity from image border for protruding metallic pin detection
        bg_med = float(np.median(np.concatenate([gray_raw[0, :], gray_raw[-1, :], gray_raw[:, 0], gray_raw[:, -1]])))

        candidates: list[dict[str, Any]] = []

        # Helper to map endpoint -> branch_id
        ep_branch_map: dict[str, str] = {}
        for b in branches:
            ep_branch_map.setdefault(b.source_node, b.branch_id)
            ep_branch_map.setdefault(b.target_node, b.branch_id)

        # A. Individual visible pins inside/protruding from each detected Connector (using raw_original)
        for conn in connectors:
            cb = conn.bounding_box
            pad = 14
            x1 = max(0, cb.x - pad)
            y1 = max(0, cb.y - pad)
            x2 = min(w, cb.x + cb.width + pad)
            y2 = min(h, cb.y + cb.height + pad)
            if x2 - x1 < 8 or y2 - y1 < 8:
                continue

            roi_gray = gray_raw[y1:y2, x1:x2]
            roi_sat = hsv_raw[y1:y2, x1:x2, 1]
            roi_val = hsv_raw[y1:y2, x1:x2, 2]
            roi_mask = cleaned_mask[y1:y2, x1:x2]

            # 1) Bright metallic pin contacts inside dark housing
            th_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
            tophat = cv2.morphologyEx(roi_gray, cv2.MORPH_TOPHAT, th_kernel)
            pin_inside = (tophat > 26) & (roi_sat < 95) & (roi_val > 110) & (roi_mask > 0)

            # 2) Metallic pins protruding outside housing into background (e.g. silver/grey pins)
            conn_dilated = cv2.dilate(roi_mask, np.ones((15, 15), np.uint8), iterations=1) > 0
            pin_protruding = (
                (roi_mask == 0)
                & conn_dilated
                & (np.abs(roi_gray.astype(np.float32) - bg_med) > 20.0)
                & (roi_sat < 85)
            )
            pin_mask = (pin_inside | pin_protruding).astype(np.uint8) * 255

            if cv2.countNonZero(pin_mask) > 0:
                pin_split = cv2.erode(pin_mask, np.ones((2, 2), np.uint8), iterations=1)
                if cv2.countNonZero(pin_split) > 0:
                    pin_mask = pin_split

                p_cnt, p_lbl, p_stats, _ = cv2.connectedComponentsWithStats(pin_mask, connectivity=8)
                conn_area = float(max(1, cb.width * cb.height))
                for lbl in range(1, p_cnt):
                    p_area = int(p_stats[lbl, cv2.CC_STAT_AREA])
                    pw = int(p_stats[lbl, cv2.CC_STAT_WIDTH])
                    ph = int(p_stats[lbl, cv2.CC_STAT_HEIGHT])
                    if p_area < 8 or p_area > 0.30 * conn_area:
                        continue
                    if max(pw, ph) < 3 or min(pw, ph) < 2:
                        continue
                    px = x1 + int(p_stats[lbl, cv2.CC_STAT_LEFT])
                    py = y1 + int(p_stats[lbl, cv2.CC_STAT_TOP])
                    candidates.append(
                        {
                            "x": px,
                            "y": py,
                            "w": pw,
                            "h": ph,
                            "cx": px + pw // 2,
                            "cy": py + ph // 2,
                            "label": "terminal_pin",
                            "is_pin": True,
                            "parent_conn": conn.id,
                            "ep_id": None,
                            "branch_id": None,
                            "uncertain": is_blurry,
                            "conf": 0.80 if not is_blurry else 0.50,
                        }
                    )

        # B. Terminals & bare pins at wire endpoints
        internal_holes = [
            c for c in contour_data.contours_info.significant_contours if c.is_internal and 4.0 <= c.area <= 400.0
        ]
        for ep in endpoints:
            # Check if endpoint is inside a connector already
            parent_conn = next(
                (
                    c.id
                    for c in connectors
                    if (c.bounding_box.x - 6 <= ep.x <= c.bounding_box.x + c.bounding_box.width + 6)
                    and (c.bounding_box.y - 6 <= ep.y <= c.bounding_box.y + c.bounding_box.height + 6)
                ),
                None,
            )

            rad = 16
            x1, y1 = max(0, ep.x - rad), max(0, ep.y - rad)
            x2, y2 = min(w, ep.x + rad), min(h, ep.y + rad)
            roi_mask = cleaned_mask[y1:y2, x1:x2]
            roi_val = hsv[y1:y2, x1:x2, 2]
            roi_sat = hsv[y1:y2, x1:x2, 1]
            fg_count = int(cv2.countNonZero(roi_mask))
            if fg_count < 10:
                continue

            # Check for ring/eyelet hole near endpoint
            has_ring_hole = any(
                (x1 <= h_c.bounding_box.x + h_c.bounding_box.width // 2 <= x2)
                and (y1 <= h_c.bounding_box.y + h_c.bounding_box.height // 2 <= y2)
                for h_c in internal_holes
            )

            # Check for metallic crimp / bare pin sheen
            fg_pixels = roi_mask > 0
            metallic_ratio = float(np.mean((roi_val[fg_pixels] > 125) & (roi_sat[fg_pixels] < 85)))
            tip_radius = float(dist_transform[ep.y, ep.x]) if 0 <= ep.y < h and 0 <= ep.x < w else 0.0

            if has_ring_hole:
                lbl = "ring_terminal"
                uncertain = is_blurry
                conf = 0.88
            elif metallic_ratio >= 0.22:
                lbl = "terminal_pin"
                uncertain = is_blurry
                conf = 0.82
            elif parent_conn is not None:
                # Endpoint terminates at a connector housing (connector itself is C#)
                continue
            elif tip_radius >= 3.5:
                lbl = "crimp_terminal"
                uncertain = is_blurry or metallic_ratio < 0.08
                conf = 0.72 if not uncertain else 0.52
            else:
                lbl = "terminal_review"
                uncertain = True
                conf = 0.45

            # Tight bounding box around foreground pixels in the tip ROI
            ys, xs = np.where(fg_pixels)
            bx1 = x1 + int(np.min(xs))
            by1 = y1 + int(np.min(ys))
            bx2 = x1 + int(np.max(xs)) + 1
            by2 = y1 + int(np.max(ys)) + 1

            candidates.append(
                {
                    "x": bx1,
                    "y": by1,
                    "w": max(4, bx2 - bx1),
                    "h": max(4, by2 - by1),
                    "cx": ep.x,
                    "cy": ep.y,
                    "label": lbl,
                    "is_pin": lbl in ("terminal_pin", "ring_terminal"),
                    "parent_conn": parent_conn,
                    "ep_id": ep.id,
                    "branch_id": ep_branch_map.get(ep.id),
                    "uncertain": uncertain,
                    "conf": conf,
                }
            )

        # C. Preserved uncertain small detached pin/wire fragments
        for ub in uncertain_preserved_boxes:
            cx, cy = ub.x + ub.width // 2, ub.y + ub.height // 2
            candidates.append(
                {
                    "x": ub.x,
                    "y": ub.y,
                    "w": ub.width,
                    "h": ub.height,
                    "cx": cx,
                    "cy": cy,
                    "label": "terminal_review",
                    "is_pin": False,
                    "parent_conn": None,
                    "ep_id": None,
                    "branch_id": None,
                    "uncertain": True,
                    "conf": 0.40,
                }
            )

        # Deduplicate overlapping terminal candidates while keeping separate pins distinct
        candidates.sort(key=lambda c: (-c["conf"], c["y"], c["x"]))
        kept: list[dict[str, Any]] = []
        for cand in candidates:
            duplicate = False
            for k in kept:
                dist = math.hypot(cand["cx"] - k["cx"], cand["cy"] - k["cy"])
                if dist < 8.0:
                    duplicate = True
                    break
            if not duplicate:
                kept.append(cand)

        kept.sort(key=lambda c: (c["cy"] // 30, c["cx"]))
        return [
            TerminalFeature(
                id=f"T{idx}",
                label=c["label"],
                bounding_box=BoundingBox(x=c["x"], y=c["y"], width=c["w"], height=c["h"]),
                center_x=c["cx"],
                center_y=c["cy"],
                is_individual_pin=c["is_pin"],
                parent_connector_id=c["parent_conn"],
                associated_endpoint_id=c["ep_id"],
                associated_branch_id=c["branch_id"],
                is_uncertain=c["uncertain"],
                source="OPENCV",
                confidence=round(float(c["conf"]), 2),
            )
            for idx, c in enumerate(kept, start=1)
        ]

    # =========================================================================
    # 12. YOLO Integration (Checks real weights in data/models/)
    # =========================================================================
    def _run_yolo_detection(
        self,
        image: ImageArray,
    ) -> tuple[bool, str, list[TerminalFeature], list[ConnectorFeature]]:
        """Run YOLO inference if valid trained weights exist; never fabricate predictions."""
        model = getattr(self.segmentation_service, "yolo_model", None)
        weights_path = getattr(self.segmentation_service, "weights_path", None)
        if model is None or weights_path is None:
            return (
                False,
                "YOLO_WEIGHTS_MISSING (No trained weights in data/models/; using OpenCV CV pipeline)",
                [],
                [],
            )

        try:
            results = model.predict(image, conf=0.35, verbose=False)
            if not results or results[0].boxes is None:
                return True, f"YOLO_ACTIVE ({weights_path.name})", [], []

            yolo_terms: list[TerminalFeature] = []
            yolo_conns: list[ConnectorFeature] = []
            names = getattr(model, "names", {}) or {}
            boxes = results[0].boxes
            for box in boxes:
                cls_id = int(box.cls[0].item())
                conf = float(box.conf[0].item())
                cls_name = str(names.get(cls_id, f"class_{cls_id}"))
                x1, y1, x2, y2 = [int(round(v)) for v in box.xyxy[0].tolist()]
                bw, bh = max(1, x2 - x1), max(1, y2 - y1)
                bbox = BoundingBox(x=x1, y=y1, width=bw, height=bh)
                if cls_name == "terminal_pin":
                    yolo_terms.append(
                        TerminalFeature(
                            id=f"YT{len(yolo_terms) + 1}",
                            label="terminal_pin",
                            bounding_box=bbox,
                            center_x=x1 + bw // 2,
                            center_y=y1 + bh // 2,
                            is_individual_pin=True,
                            source="YOLO",
                            confidence=round(conf, 2),
                        )
                    )
                elif cls_name == "connector":
                    yolo_conns.append(
                        ConnectorFeature(
                            id=f"YC{len(yolo_conns) + 1}",
                            label="connector",
                            bounding_box=bbox,
                            center_x=x1 + bw // 2,
                            center_y=y1 + bh // 2,
                            source="YOLO",
                            confidence=round(conf, 2),
                        )
                    )
            return True, f"YOLO_ACTIVE ({weights_path.name})", yolo_terms, yolo_conns
        except Exception as exc:
            return False, f"YOLO_ERROR ({exc}); fallback to OpenCV CV pipeline", [], []

    @staticmethod
    def _merge_yolo_detections(
        cv_terminals: list[TerminalFeature],
        cv_connectors: list[ConnectorFeature],
        yolo_terminals: list[TerminalFeature],
        yolo_connectors: list[ConnectorFeature],
    ) -> tuple[list[TerminalFeature], list[ConnectorFeature]]:
        """Merge YOLO detections with OpenCV detections without duplicates."""
        merged_terms = list(cv_terminals)
        for yt in yolo_terminals:
            if not any(math.hypot(yt.center_x - t.center_x, yt.center_y - t.center_y) < 12.0 for t in merged_terms):
                merged_terms.append(yt.model_copy(update={"id": f"T{len(merged_terms) + 1}"}))

        merged_conns = list(cv_connectors)
        for yc in yolo_connectors:
            if not any(math.hypot(yc.center_x - c.center_x, yc.center_y - c.center_y) < 20.0 for c in merged_conns):
                merged_conns.append(yc.model_copy(update={"id": f"C{len(merged_conns) + 1}"}))
        return merged_terms, merged_conns

    # =========================================================================
    # 13. Visual Overlay Helpers & 8+ Engineering Views
    # =========================================================================
    @staticmethod
    def _draw_label_pill(
        canvas: ImageArray,
        text: str,
        anchor_x: int,
        anchor_y: int,
        bg_color: tuple[int, int, int],
        occupied_boxes: list[tuple[int, int, int, int]],
        text_color: tuple[int, int, int] = (255, 255, 255),
        font_scale: float = 0.34,
        skip_if_overlap: bool = False,
    ) -> bool:
        """Draw a compact pill label while avoiding overlaps with previously placed labels."""
        h, w = canvas.shape[:2]
        (tw, th), baseline = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, font_scale, 1)
        pad_x, pad_y = 3, 2
        box_w = tw + pad_x * 2
        box_h = th + pad_y * 2 + baseline

        offsets = [
            (6, -6 - box_h),
            (6, 6),
            (-box_w - 6, -6 - box_h),
            (-box_w - 6, 6),
            (10, -box_h // 2),
            (-box_w - 10, -box_h // 2),
            (6, -18 - box_h),
            (6, 18),
        ]
        best_x: int | None = None
        best_y: int | None = None
        margin = 3
        for ox, oy in offsets:
            cx = max(2, min(w - box_w - 2, anchor_x + ox))
            cy = max(2, min(h - box_h - 2, anchor_y + oy))
            overlaps = any(
                not (
                    cx + box_w + margin <= ox1
                    or cx >= ox2 + margin
                    or cy + box_h + margin <= oy1
                    or cy >= oy2 + margin
                )
                for (ox1, oy1, ox2, oy2) in occupied_boxes
            )
            if not overlaps:
                best_x, best_y = cx, cy
                break

        if best_x is None or best_y is None:
            if skip_if_overlap:
                return False
            best_x = max(2, min(w - box_w - 2, anchor_x + 6))
            best_y = max(2, min(h - box_h - 2, anchor_y - box_h - 4))

        occupied_boxes.append((best_x, best_y, best_x + box_w, best_y + box_h))
        cv2.rectangle(canvas, (best_x, best_y), (best_x + box_w, best_y + box_h), bg_color, -1)
        cv2.rectangle(canvas, (best_x, best_y), (best_x + box_w, best_y + box_h), (255, 255, 255), 1)
        cv2.putText(
            canvas,
            text,
            (best_x + pad_x, best_y + pad_y + th),
            cv2.FONT_HERSHEY_SIMPLEX,
            font_scale,
            text_color,
            1,
            cv2.LINE_AA,
        )
        return True

    def _generate_visualizations(
        self,
        raw_original: ImageArray,
        preprocessed_img: ImageArray,
        mask: ImageArray,
        isolated_harness_img: ImageArray | None,
        removed_noise_mask: ImageArray,
        uncertain_preserved_boxes: list[BoundingBox],
        edge_data: RawEdgeFeatures,
        contour_data: RawContourFeatures,
        skeleton_img: ImageArray,
        endpoints: list[EndpointCandidate],
        junctions: list[JunctionCandidate],
        branches: list[OrderedBranchPath],
        trunk_branch_ids: list[str],
        terminals: list[TerminalFeature],
        connectors: list[ConnectorFeature],
        candidate_rois: list[CandidateRegionForPartId],
    ) -> FeatureVisualizations:
        """Create clear, aligned visual overlays for every feature extraction stage."""
        h, w = raw_original.shape[:2]
        base_visual = (
            isolated_harness_img.copy()
            if isolated_harness_img is not None
            else self._build_isolated_harness(raw_original, mask)
        )

        # 1. Original Harness Image
        vis_original = _encode_image_base64(raw_original)
        vis_preprocessed = _encode_image_base64(preprocessed_img)

        # 2. Cleaned Feature Extraction Input (Clean isolated harness on white with subtle red outlines for removed noise)
        cleaned_vis = preprocessed_img.copy()
        noise_bool = removed_noise_mask > 0
        if np.any(noise_bool):
            # Lightly tint removed non-harness noise in pale pink so the cleaned harness stands out clearly
            cleaned_vis[noise_bool] = (
                cleaned_vis[noise_bool].astype(np.float32) * 0.72 + np.array([180, 180, 255], dtype=np.float32) * 0.28
            ).astype(np.uint8)
        for ub in uncertain_preserved_boxes:
            cv2.rectangle(cleaned_vis, (ub.x, ub.y), (ub.x + ub.width, ub.y + ub.height), (0, 165, 255), 2)
        vis_cleaned_input = _encode_image_base64(cleaned_vis)

        # 1. Panel 1 – Isolated Harness (Natural wire colors on pure white background, no solid black fill)
        isolated_natural = np.full_like(raw_original, 255)
        mask_bool = mask > 0
        if np.any(mask_bool):
            isolated_natural[mask_bool] = raw_original[mask_bool]
        vis_isolated = _encode_image_base64(isolated_natural)

        # 2. Panel 2 – Binary Mask (Clean black-and-white harness segmentation)
        vis_binary_mask = _encode_image_base64(mask, is_mask=True)

        # Segmentation Overlay (backward compatibility)
        seg_overlay = raw_original.copy()
        if np.any(mask_bool):
            green_tint = np.array([30, 200, 30], dtype=np.float32)
            seg_overlay[mask_bool] = (
                seg_overlay[mask_bool].astype(np.float32) * 0.45 + green_tint * 0.55
            ).astype(np.uint8)
        vis_seg_overlay = _encode_image_base64(seg_overlay)

        # 3. Panel 3 – Contour Image (Clean default red wire contours, no bounding boxes or label pills)
        contour_canvas = raw_original.copy()
        red_contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(contour_canvas, red_contours, -1, (0, 0, 255), 2, cv2.LINE_AA)
        vis_contour = _encode_image_base64(contour_canvas)

        # 4. Panel 4 – Skeleton (Clean default single-pixel white centreline on black background, no boxes/labels)
        skel_canvas = np.zeros((h, w, 3), dtype=np.uint8)
        skel_canvas[skeleton_img > 0] = (255, 255, 255)
        vis_skeleton = _encode_image_base64(skel_canvas)
        dilated_skel = cv2.dilate(skeleton_img, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
        trunk_set = set(trunk_branch_ids)

        # 3. Terminal Detection Output (T1, T2, T3... with boxes, center markers, and class/review labels)
        term_canvas = raw_original.copy()
        term_occupied: list[tuple[int, int, int, int]] = []
        for t in terminals:
            b = t.bounding_box
            col = (0, 165, 255) if t.is_uncertain else (0, 210, 60)
            cv2.rectangle(term_canvas, (b.x, b.y), (b.x + b.width, b.y + b.height), col, 2, cv2.LINE_AA)
            cv2.drawMarker(term_canvas, (t.center_x, t.center_y), (255, 255, 255), cv2.MARKER_CROSS, 9, 2)
            cv2.drawMarker(term_canvas, (t.center_x, t.center_y), col, cv2.MARKER_CROSS, 7, 1)
            tag = f"{t.id}: {'Review' if t.is_uncertain else ('Pin' if t.is_individual_pin else t.label)}"
            self._draw_label_pill(term_canvas, tag, b.x + b.width, b.y, col, term_occupied)
        vis_terminals = _encode_image_base64(term_canvas)

        # 4. Connector Detection Output (C1, C2, C3... + inner visible pins)
        conn_canvas = raw_original.copy()
        conn_occupied: list[tuple[int, int, int, int]] = []
        for c in connectors:
            b = c.bounding_box
            col = (0, 165, 255) if c.is_uncertain else (220, 120, 0)
            cv2.rectangle(conn_canvas, (b.x, b.y), (b.x + b.width, b.y + b.height), col, 2, cv2.LINE_AA)
            tag = f"{c.id}{' (Review)' if c.is_uncertain else ''}"
            self._draw_label_pill(conn_canvas, tag, b.x, b.y, col, conn_occupied)
        for t in terminals:
            if t.parent_connector_id is not None:
                tb = t.bounding_box
                cv2.rectangle(conn_canvas, (tb.x, tb.y), (tb.x + tb.width, tb.y + tb.height), (0, 230, 100), 1, cv2.LINE_AA)
                cv2.circle(conn_canvas, (t.center_x, t.center_y), 3, (0, 255, 120), -1, cv2.LINE_AA)
        vis_connectors = _encode_image_base64(conn_canvas)

        # 5. Wire Trunk & Branch Detection Output (TRUNK + B1, B2, B3...)
        branch_canvas = raw_original.copy()
        branch_occupied: list[tuple[int, int, int, int]] = []
        palette = [
            (255, 99, 71),
            (30, 144, 255),
            (50, 205, 50),
            (180, 105, 255),
            (0, 206, 209),
            (255, 140, 0),
        ]
        for idx, b in enumerate(branches):
            if len(b.points) < 2:
                continue
            pts_arr = np.array(b.points, dtype=np.int32).reshape((-1, 1, 2))
            is_trunk = b.branch_id in trunk_set
            col = (0, 215, 255) if is_trunk else palette[idx % len(palette)]
            thickness = 5 if is_trunk else 3
            cv2.polylines(branch_canvas, [pts_arr], False, col, thickness, cv2.LINE_AA)
            mid_pt = b.points[len(b.points) // 2]
            lbl = f"{b.branch_id} (TRUNK)" if is_trunk else b.branch_id
            self._draw_label_pill(branch_canvas, lbl, mid_pt[0], mid_pt[1], col, branch_occupied, text_color=(15, 15, 15) if is_trunk else (255, 255, 255))
        vis_branches = _encode_image_base64(branch_canvas)

        # 6. Endpoint Detection Output (E1, E2, E3...)
        ep_canvas = raw_original.copy()
        ep_occupied: list[tuple[int, int, int, int]] = []
        for ep in endpoints:
            cv2.circle(ep_canvas, (ep.x, ep.y), 7, (255, 255, 255), -1, cv2.LINE_AA)
            cv2.circle(ep_canvas, (ep.x, ep.y), 5, (0, 200, 0), -1, cv2.LINE_AA)
            self._draw_label_pill(ep_canvas, ep.id, ep.x, ep.y, (0, 150, 40), ep_occupied)
        vis_endpoints = _encode_image_base64(ep_canvas)

        # 7. Junction Detection Output (J1, J2, J3...)
        jc_canvas = raw_original.copy()
        jc_occupied: list[tuple[int, int, int, int]] = []
        for jc in junctions:
            if jc.is_uncertain:
                j_col = (0, 165, 255)
                tag = f"{jc.id} (Review)"
            elif jc.is_simple_crossing:
                j_col = (0, 120, 255)
                tag = f"{jc.id} (X)"
            else:
                j_col = (0, 0, 220)
                tag = jc.id
            cv2.circle(jc_canvas, (jc.x, jc.y), 8, (255, 255, 255), -1, cv2.LINE_AA)
            cv2.circle(jc_canvas, (jc.x, jc.y), 6, j_col, -1, cv2.LINE_AA)
            self._draw_label_pill(jc_canvas, tag, jc.x, jc.y, j_col, jc_occupied)
        vis_junctions = _encode_image_base64(jc_canvas)

        # Combined Endpoints + Junctions (backward compatible)
        kp_canvas = raw_original.copy()
        kp_occupied: list[tuple[int, int, int, int]] = []
        for ep in endpoints:
            cv2.circle(kp_canvas, (ep.x, ep.y), 6, (0, 200, 0), -1, cv2.LINE_AA)
            self._draw_label_pill(kp_canvas, ep.id, ep.x, ep.y, (0, 150, 40), kp_occupied)
        for jc in junctions:
            j_col = (0, 140, 255) if jc.is_simple_crossing else (0, 0, 230)
            cv2.circle(kp_canvas, (jc.x, jc.y), 7, j_col, -1, cv2.LINE_AA)
            self._draw_label_pill(kp_canvas, jc.id, jc.x, jc.y, j_col, kp_occupied)
        vis_keypoints = _encode_image_base64(kp_canvas)

        # 8. Final Combined Feature Extraction Output (T#, C#, TRUNK, B#, E#, J# — NO numerical measurements)
        composite = raw_original.copy()
        comp_occupied: list[tuple[int, int, int, int]] = []

        # Branches & Trunk
        for idx, b in enumerate(branches):
            if len(b.points) < 2:
                continue
            pts_arr = np.array(b.points, dtype=np.int32).reshape((-1, 1, 2))
            is_trunk = b.branch_id in trunk_set
            col = (0, 215, 255) if is_trunk else (200, 180, 0)
            cv2.polylines(composite, [pts_arr], False, col, 4 if is_trunk else 2, cv2.LINE_AA)
            mid_pt = b.points[len(b.points) // 2]
            self._draw_label_pill(
                composite,
                "TRUNK" if is_trunk else b.branch_id,
                mid_pt[0],
                mid_pt[1],
                (0, 160, 200) if is_trunk else (60, 110, 180),
                comp_occupied,
                font_scale=0.34,
            )

        # Connectors (C#)
        for c in connectors:
            b = c.bounding_box
            col = (220, 120, 0)
            cv2.rectangle(composite, (b.x, b.y), (b.x + b.width, b.y + b.height), col, 2, cv2.LINE_AA)
            self._draw_label_pill(composite, c.id, b.x, b.y, col, comp_occupied, font_scale=0.36)

        # Terminals & Individual Pins (T#)
        for t in terminals:
            b = t.bounding_box
            col = (0, 165, 255) if t.is_uncertain else (0, 210, 60)
            cv2.rectangle(composite, (b.x, b.y), (b.x + b.width, b.y + b.height), col, 2, cv2.LINE_AA)
            cv2.circle(composite, (t.center_x, t.center_y), 3, col, -1, cv2.LINE_AA)
            self._draw_label_pill(composite, t.id, b.x + b.width, b.y, col, comp_occupied, font_scale=0.35)

        # Endpoints (E#)
        for ep in endpoints:
            cv2.circle(composite, (ep.x, ep.y), 5, (255, 255, 255), -1, cv2.LINE_AA)
            cv2.circle(composite, (ep.x, ep.y), 3, (0, 180, 0), -1, cv2.LINE_AA)
            self._draw_label_pill(composite, ep.id, ep.x, ep.y, (0, 140, 40), comp_occupied, font_scale=0.33)

        # Junctions (J#)
        for jc in junctions:
            j_col = (0, 140, 255) if (jc.is_simple_crossing or jc.is_uncertain) else (0, 0, 220)
            cv2.circle(composite, (jc.x, jc.y), 6, (255, 255, 255), -1, cv2.LINE_AA)
            cv2.circle(composite, (jc.x, jc.y), 4, j_col, -1, cv2.LINE_AA)
            self._draw_label_pill(composite, jc.id, jc.x, jc.y, j_col, comp_occupied, font_scale=0.34)

        vis_composite = _encode_image_base64(composite)

        # Edge canvas for backward compatibility
        edge_canvas = np.zeros((h, w, 3), dtype=np.uint8)
        edge_canvas[edge_data.filtered_edges > 0] = (30, 30, 160)
        edge_canvas[edge_data.boundary_edges > 0] = (255, 230, 0)
        vis_edge = _encode_image_base64(edge_canvas)

        return FeatureVisualizations(
            original_image=vis_original,
            preprocessed_image=vis_preprocessed,
            segmentation_overlay=vis_seg_overlay,
            binary_mask=vis_binary_mask,
            isolated_harness=vis_isolated,
            cleaned_input_visualization=vis_cleaned_input,
            contour_visualization=vis_contour,
            skeleton_visualization=vis_skeleton,
            terminal_detection_visualization=vis_terminals,
            connector_detection_visualization=vis_connectors,
            endpoints_junctions_visualization=vis_keypoints,
            endpoint_detection_visualization=vis_endpoints,
            junction_detection_visualization=vis_junctions,
            branch_paths_visualization=vis_branches,
            feature_extraction_results=vis_composite,
            # Backward compatibility aliases
            original_preprocessed=vis_preprocessed,
            edge_map=vis_edge,
            keypoint_junction_visualization=vis_keypoints,
            combined_overlay=vis_composite,
        )

    @staticmethod
    def _validate_input_image(image: ImageArray) -> None:
        """Validate that the image is a valid 8-bit array with reasonable dimensions."""
        if not isinstance(image, np.ndarray):
            raise ValueError("Input image must be a numpy ndarray")
        if image.dtype != np.uint8:
            raise ValueError("Input image must use 8-bit unsigned integer channels (np.uint8)")
        if image.ndim not in (2, 3):
            raise ValueError("Input image must have 2 dimensions (grayscale) or 3 dimensions (BGR)")
        if image.shape[0] < 16 or image.shape[1] < 16:
            raise ValueError(f"Image dimensions {image.shape[:2]} are too small for feature extraction")
