from __future__ import annotations

import base64
import hashlib
import heapq
import json
import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra, minimum_spanning_tree

from app.core.settings import get_settings
from app.services.calibration_service import validate_calibration_for_image
from app.services.harness_graph_service import HarnessGraphResult, HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService, ImageArray

logger = logging.getLogger(__name__)

_SQRT2 = math.sqrt(2.0)

# Distinct BGR palette for rendering traced terminal-to-terminal wire routes
_ROUTE_PALETTE_BGR: tuple[tuple[int, int, int], ...] = (
    (255, 220, 0),    # cyan-amber
    (80, 235, 100),   # bright green
    (255, 140, 60),   # sky blue
    (180, 105, 255),  # pink-violet
    (0, 215, 255),    # gold
    (255, 90, 190),   # magenta
    (140, 255, 220),  # mint
)


@dataclass
class TracedTerminal:
    terminal_id: str
    centre_x: int
    centre_y: int
    snapped_skeleton_x: int
    snapped_skeleton_y: int
    source: str  # "checkpoint_ground_truth" | "registered_golden" | "auto_detected"
    confidence: float
    connected_terminals: list[str] = field(default_factory=list)
    connected_wire_ids: list[str] = field(default_factory=list)
    golden_terminal_id: str | None = None
    golden_x: int | None = None
    golden_y: int | None = None


@dataclass
class TracedWireConnection:
    connection_id: str
    from_terminal: str
    to_terminal: str
    actual_path_length_px: float
    straight_distance_px: float
    tortuosity: float
    bend_count: int
    actual_length_mm: float | None
    mm_available: bool
    bridged: bool
    bridge_gap_px: float
    path_points: list[list[int]]
    confirmed_manual_mm: float | None = None
    manual_disagreement_mm: float | None = None
    needs_engineer_review: bool = False
    status: str = "TRACED"


@dataclass
class WireTracingAnalysis:
    image_width: int
    image_height: int
    image_sha256: str
    calibration: dict[str, Any]
    registration: dict[str, Any]
    terminals: list[TracedTerminal]
    connections: list[TracedWireConnection]
    graph_metrics: dict[str, Any]
    annotated_image_data_url: str
    skeleton_image_data_url: str
    mask_image_data_url: str


def _encode_png_data_url(image: ImageArray) -> str:
    ok, buf = cv2.imencode(".png", image)
    if not ok:
        raise RuntimeError("Failed to encode PNG image")
    return "data:image/png;base64," + base64.b64encode(buf.tobytes()).decode("ascii")


def _homography_scale(matrix: NDArray[np.float32], width: int, height: int) -> float:
    """Compute local linear scale factor of homography at the reference image centre."""
    cx, cy = width * 0.5, height * 0.5
    eps = max(10.0, min(width, height) * 0.05)
    pts = np.array(
        [[[cx, cy]], [[cx + eps, cy]], [[cx, cy + eps]]],
        dtype=np.float32,
    )
    dst = cv2.perspectiveTransform(pts, matrix).reshape(3, 2)
    vx = dst[1] - dst[0]
    vy = dst[2] - dst[0]
    area_ratio = abs(float(vx[0] * vy[1] - vx[1] * vy[0])) / (eps * eps)
    return math.sqrt(max(area_ratio, 0.0))


def _is_valid_homography(
    matrix: NDArray[np.float32],
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> tuple[bool, float]:
    if matrix is None or matrix.shape != (3, 3) or not np.isfinite(matrix).all():
        return False, 0.0
    if abs(float(np.linalg.det(matrix))) < 1e-6:
        return False, 0.0
    scale = _homography_scale(matrix, src_w, src_h)
    if not (0.15 <= scale <= 6.5):
        return False, scale
    corners = np.array(
        [[[0, 0]], [[src_w, 0]], [[src_w, src_h]], [[0, src_h]]],
        dtype=np.float32,
    )
    proj = cv2.perspectiveTransform(corners, matrix).reshape(4, 2)
    # Reject folded or wildly divergent warps
    if np.any(np.abs(proj[:, 0]) > dst_w * 3.0) or np.any(np.abs(proj[:, 1]) > dst_h * 3.0):
        return False, scale
    # Signed shoelace area must be positive (orientation-preserving)
    x, y = proj[:, 0], proj[:, 1]
    area = 0.5 * float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))
    if area <= 0:
        return False, scale
    return True, scale


class WireTracingService:
    """Traces actual skeleton-centreline wire routes between connected terminals."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.segmentation_service = HarnessSegmentationService()
        self.graph_service = HarnessGraphService()
        self.data_dir = data_dir or (get_settings().project_root / "data" / "golden_reference")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "golden_wire_lengths.json"

    # ------------------------------------------------------------------
    # Image Registration (supports different resolution, scale, rotation, shift)
    # ------------------------------------------------------------------
    def register_to_reference(
        self,
        test_bgr: ImageArray,
        golden_bgr: ImageArray | None,
        test_mask: ImageArray | None = None,
        golden_mask: ImageArray | None = None,
    ) -> tuple[NDArray[np.float32], dict[str, Any]]:
        test_h, test_w = test_bgr.shape[:2]
        if golden_bgr is None:
            ident = np.eye(3, dtype=np.float32)
            return ident, {
                "method": "no_reference_image",
                "confidence": 0.0,
                "scale": 1.0,
                "inliers": 0,
            }

        golden_h, golden_w = golden_bgr.shape[:2]

        # Exact same dimensions & nearly identical pixels fast-path
        if test_bgr.shape == golden_bgr.shape and np.array_equal(test_bgr, golden_bgr):
            return np.eye(3, dtype=np.float32), {
                "method": "identity_exact",
                "confidence": 1.0,
                "scale": 1.0,
                "inliers": 999,
            }

        # 1. Multi-scale SIFT + Lowe's ratio test + RANSAC homography
        try:
            sift = cv2.SIFT_create(nfeatures=4500, contrastThreshold=0.015)
            g_gray = cv2.cvtColor(golden_bgr, cv2.COLOR_BGR2GRAY)
            t_gray = cv2.cvtColor(test_bgr, cv2.COLOR_BGR2GRAY)
            kp1, des1 = sift.detectAndCompute(g_gray, None)
            kp2, des2 = sift.detectAndCompute(t_gray, None)

            if des1 is not None and des2 is not None and len(des1) >= 12 and len(des2) >= 12:
                matcher = cv2.BFMatcher(cv2.NORM_L2)
                raw_matches = matcher.knnMatch(des1, des2, k=2)
                good = [
                    pair[0]
                    for pair in raw_matches
                    if len(pair) == 2 and pair[0].distance < 0.78 * pair[1].distance
                ]
                if len(good) >= 10:
                    src_pts = np.float32([kp1[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
                    dst_pts = np.float32([kp2[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
                    h_mat, inliers = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 6.0)
                    if h_mat is not None and inliers is not None:
                        inlier_count = int(np.sum(inliers))
                        inlier_ratio = float(inlier_count) / float(len(inliers))
                        valid, scale = _is_valid_homography(
                            h_mat.astype(np.float32), golden_w, golden_h, test_w, test_h
                        )
                        if valid and inlier_count >= 8 and inlier_ratio >= 0.20:
                            confidence = round(
                                min(
                                    1.0,
                                    max(inlier_ratio, 0.42 + min(0.55, inlier_count / 100.0))
                                    if inlier_count >= 20
                                    else inlier_ratio * (inlier_count / 20.0),
                                ),
                                4,
                            )
                            return h_mat.astype(np.float32), {
                                "method": "sift_ransac_homography",
                                "confidence": confidence,
                                "scale": round(scale, 5),
                                "inliers": inlier_count,
                            }
        except Exception as exc:
            logger.warning("SIFT registration warning: %s", exc)

        # 2. Silhouette bounding-box / PCA fallback when board textures differ
        if test_mask is not None and golden_mask is not None:
            ty, tx = np.where(test_mask > 0)
            gy, gx = np.where(golden_mask > 0)
            if tx.size > 40 and gx.size > 40:
                gx0, gx1 = float(np.min(gx)), float(np.max(gx))
                gy0, gy1 = float(np.min(gy)), float(np.max(gy))
                tx0, tx1 = float(np.min(tx)), float(np.max(tx))
                ty0, ty1 = float(np.min(ty)), float(np.max(ty))
                gw = max(1.0, gx1 - gx0)
                gh = max(1.0, gy1 - gy0)
                tw = max(1.0, tx1 - tx0)
                th = max(1.0, ty1 - ty0)
                sx = tw / gw
                sy = th / gh
                uniform_s = math.sqrt(sx * sy)
                matrix = np.array(
                    [
                        [sx, 0.0, tx0 - gx0 * sx],
                        [0.0, sy, ty0 - gy0 * sy],
                        [0.0, 0.0, 1.0],
                    ],
                    dtype=np.float32,
                )
                return matrix, {
                    "method": "silhouette_bbox_alignment",
                    "confidence": 0.30,
                    "scale": round(uniform_s, 5),
                    "inliers": 0,
                }

        sx = float(test_w) / float(max(1, golden_w))
        sy = float(test_h) / float(max(1, golden_h))
        matrix = np.array(
            [[sx, 0.0, 0.0], [0.0, sy, 0.0], [0.0, 0.0, 1.0]],
            dtype=np.float32,
        )
        return matrix, {
            "method": "aspect_scale_fallback",
            "confidence": 0.0,
            "scale": round(math.sqrt(sx * sy), 5),
            "inliers": 0,
        }

    # ------------------------------------------------------------------
    # Skeleton Graph Construction & Exact 8-Connected Dijkstra Tracing
    # ------------------------------------------------------------------
    @staticmethod
    def _build_skeleton_graph(
        skeleton_bool: NDArray[np.bool_],
        max_bridge_px: int,
    ) -> tuple[NDArray[np.intp], csr_matrix, dict[tuple[int, int], float]]:
        """Build a sparse 8-connected pixel graph over skeleton pixels.

        Step weights:
        - orthogonal step = 1.0 px
        - diagonal step   = sqrt(2) px
        Small tape/clip breaks between skeleton components (<= max_bridge_px)
        are bridged with a minimum spanning tree of inter-component gaps so
        terminal-to-terminal paths can traverse occluded clips without double-counting.
        """
        coords = np.argwhere(skeleton_bool)  # (N, 2) -> [y, x]
        n = len(coords)
        if n == 0:
            return coords, csr_matrix((0, 0), dtype=np.float64), {}

        index_map: dict[tuple[int, int], int] = {
            (int(y), int(x)): idx for idx, (y, x) in enumerate(coords)
        }

        rows: list[int] = []
        cols: list[int] = []
        weights: list[float] = []

        # 4 forward half-neighborhood offsets (symmetric edges added)
        offsets = ((0, 1, 1.0), (1, 0, 1.0), (1, 1, _SQRT2), (1, -1, _SQRT2))
        for idx, (y, x) in enumerate(coords):
            yi, xi = int(y), int(x)
            for dy, dx, w in offsets:
                nb = index_map.get((yi + dy, xi + dx))
                if nb is not None:
                    rows.append(idx)
                    cols.append(nb)
                    weights.append(w)
                    rows.append(nb)
                    cols.append(idx)
                    weights.append(w)

        bridge_edges: dict[tuple[int, int], float] = {}
        comp_count, comp_labels = cv2.connectedComponents(skeleton_bool.astype(np.uint8), connectivity=8)
        if comp_count > 2 and max_bridge_px >= 2:
            # Find nearest pixel pair between distinct components within max_bridge_px
            comp_indices: dict[int, NDArray[np.intp]] = {}
            for c_lbl in range(1, comp_count):
                mask_c = comp_labels[coords[:, 0], coords[:, 1]] == c_lbl
                idxs = np.where(mask_c)[0]
                if idxs.size > 0:
                    comp_indices[c_lbl] = idxs

            candidate_bridges: list[tuple[float, int, int, int, int]] = []
            lbl_keys = sorted(comp_indices.keys())
            for i_a, la in enumerate(lbl_keys):
                pts_a = coords[comp_indices[la]]
                ay0, ax0 = pts_a.min(axis=0)
                ay1, ax1 = pts_a.max(axis=0)
                for lb in lbl_keys[i_a + 1:]:
                    pts_b = coords[comp_indices[lb]]
                    by0, bx0 = pts_b.min(axis=0)
                    by1, bx1 = pts_b.max(axis=0)
                    # Bounding-box quick reject
                    if (
                        ax1 + max_bridge_px < bx0
                        or bx1 + max_bridge_px < ax0
                        or ay1 + max_bridge_px < by0
                        or by1 + max_bridge_px < ay0
                    ):
                        continue
                    # Pairwise distance (subsampled if large)
                    pa = pts_a[:: max(1, len(pts_a) // 250)]
                    pb = pts_b[:: max(1, len(pts_b) // 250)]
                    ia_sub = comp_indices[la][:: max(1, len(pts_a) // 250)]
                    ib_sub = comp_indices[lb][:: max(1, len(pts_b) // 250)]
                    diff = pa[:, None, :].astype(np.float64) - pb[None, :, :].astype(np.float64)
                    d2 = np.sum(diff * diff, axis=2)
                    min_flat = int(np.argmin(d2))
                    ri, ci = divmod(min_flat, d2.shape[1])
                    dist = math.sqrt(float(d2[ri, ci]))
                    if dist <= float(max_bridge_px):
                        u = int(ia_sub[ri])
                        v = int(ib_sub[ci])
                        candidate_bridges.append((dist, la, lb, u, v))

            # Kruskal MST over component gaps so we only bridge necessary breaks
            parent = {k: k for k in lbl_keys}

            def find(x: int) -> int:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for dist, la, lb, u, v in sorted(candidate_bridges, key=lambda item: item[0]):
                ra, rb = find(la), find(lb)
                if ra != rb:
                    parent[ra] = rb
                    # Small additive penalty (1e-4) prefers true contiguous skeleton routes
                    w_bridge = dist + 1e-4
                    rows.extend((u, v))
                    cols.extend((v, u))
                    weights.extend((w_bridge, w_bridge))
                    bridge_edges[(u, v)] = dist
                    bridge_edges[(v, u)] = dist

        graph = csr_matrix((weights, (rows, cols)), shape=(n, n), dtype=np.float64)
        return coords, graph, bridge_edges

    @staticmethod
    def _reconstruct_path(
        predecessors: NDArray[np.int32],
        start_idx: int,
        end_idx: int,
    ) -> list[int] | None:
        if start_idx == end_idx:
            return [start_idx]
        if predecessors[end_idx] < 0:
            return None
        path: list[int] = []
        curr = int(end_idx)
        seen: set[int] = set()
        while curr != start_idx:
            if curr < 0 or curr in seen:
                return None
            seen.add(curr)
            path.append(curr)
            curr = int(predecessors[curr])
        path.append(int(start_idx))
        path.reverse()
        return path

    @staticmethod
    def _measure_path_geometry(
        node_path: list[int],
        coords: NDArray[np.intp],
        bridge_edges: dict[tuple[int, int], float],
    ) -> tuple[float, float, float, int, bool, float, list[list[int]]]:
        """Compute exact path length (1 px ortho, sqrt(2) px diag), straight dist, bends & polyline."""
        if not node_path:
            return 0.0, 0.0, 1.0, 0, False, 0.0, []

        total_px = 0.0
        bridged = False
        bridge_gap_px = 0.0
        raw_xy: list[tuple[int, int]] = []

        for idx in node_path:
            y, x = coords[idx]
            raw_xy.append((int(x), int(y)))

        for u, v in zip(node_path[:-1], node_path[1:]):
            gap = bridge_edges.get((u, v))
            if gap is not None:
                total_px += gap
                bridged = True
                bridge_gap_px += gap
            else:
                uy, ux = int(coords[u][0]), int(coords[u][1])
                vy, vx = int(coords[v][0]), int(coords[v][1])
                dy, dx = abs(vy - uy), abs(vx - ux)
                if dx == 1 and dy == 1:
                    total_px += _SQRT2
                elif dx + dy == 1:
                    total_px += 1.0
                else:
                    total_px += math.hypot(dx, dy)

        sx, sy = raw_xy[0]
        ex, ey = raw_xy[-1]
        straight_px = math.hypot(ex - sx, ey - sy)
        tortuosity = round(total_px / straight_px, 4) if straight_px > 1e-6 else 1.0

        # Simplify polyline with RDP (epsilon=1.5 px) preserving every curve & bend
        if len(raw_xy) >= 3:
            pts_arr = np.array(raw_xy, dtype=np.float32).reshape(-1, 1, 2)
            approx = cv2.approxPolyDP(pts_arr, epsilon=1.5, closed=False).reshape(-1, 2)
            simplified = [[int(round(p[0])), int(round(p[1]))] for p in approx]
        else:
            simplified = [[x, y] for x, y in raw_xy]

        # Count significant bends (>= 25 deg) along sampled points ~12px apart
        bend_count = 0
        if len(raw_xy) >= 24:
            step = max(8, len(raw_xy) // 35)
            sampled = raw_xy[::step]
            if sampled[-1] != raw_xy[-1]:
                sampled.append(raw_xy[-1])
            for a, b, c in zip(sampled[:-2], sampled[1:-1], sampled[2:]):
                v1 = (b[0] - a[0], b[1] - a[1])
                v2 = (c[0] - b[0], c[1] - b[1])
                n1 = math.hypot(*v1)
                n2 = math.hypot(*v2)
                if n1 > 2.0 and n2 > 2.0:
                    cos_a = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
                    if math.degrees(math.acos(cos_a)) >= 25.0:
                        bend_count += 1

        return (
            round(total_px, 2),
            round(straight_px, 2),
            tortuosity,
            bend_count,
            bridged,
            round(bridge_gap_px, 2),
            simplified,
        )

    # ------------------------------------------------------------------
    # Terminal Detection & Matching
    # ------------------------------------------------------------------
    @staticmethod
    def _cluster_endpoints(
        endpoints: list[tuple[int, int]],
        cluster_radius: int,
    ) -> list[tuple[int, int]]:
        if not endpoints:
            return []
        remaining = list(endpoints)
        clusters: list[tuple[int, int]] = []
        r2 = float(cluster_radius * cluster_radius)
        while remaining:
            seed = remaining.pop(0)
            group = [seed]
            keep: list[tuple[int, int]] = []
            for pt in remaining:
                if (pt[0] - seed[0]) ** 2 + (pt[1] - seed[1]) ** 2 <= r2:
                    group.append(pt)
                else:
                    keep.append(pt)
            remaining = keep
            cx = int(round(sum(p[0] for p in group) / len(group)))
            cy = int(round(sum(p[1] for p in group) / len(group)))
            clusters.append((cx, cy))
        return clusters

    @staticmethod
    def _nearest_skeleton_idx(
        x: int,
        y: int,
        coords: NDArray[np.intp],
    ) -> tuple[int, float]:
        dx = coords[:, 1].astype(np.float64) - float(x)
        dy = coords[:, 0].astype(np.float64) - float(y)
        d2 = dx * dx + dy * dy
        idx = int(np.argmin(d2))
        return idx, math.sqrt(float(d2[idx]))

    def _detect_terminals(
        self,
        image_bgr: ImageArray,
        binary_mask: ImageArray,
        coords: NDArray[np.intp],
        graph_result: HarnessGraphResult,
        ground_truth_terminals: list[dict[str, Any]] | None = None,
        homography: NDArray[np.float32] | None = None,
    ) -> list[TracedTerminal]:
        h, w = image_bgr.shape[:2]
        if len(coords) == 0:
            return []

        raw_eps = [(ep.x, ep.y) for ep in graph_result.endpoints]
        cluster_radius = max(10, int(round(0.015 * min(h, w))))
        clustered_eps = self._cluster_endpoints(raw_eps, cluster_radius=cluster_radius)

        # If a closed loop has zero endpoints, synthesize opposing extreme points on the skeleton
        if not clustered_eps and len(coords) >= 2:
            left_i = int(np.argmin(coords[:, 1]))
            right_i = int(np.argmax(coords[:, 1]))
            clustered_eps = [
                (int(coords[left_i, 1]), int(coords[left_i, 0])),
                (int(coords[right_i, 1]), int(coords[right_i, 0])),
            ]

        terminals: list[TracedTerminal] = []
        used_ep_indices: set[int] = set()

        if ground_truth_terminals:
            snap_radius = max(45.0, 0.085 * min(h, w))
            proj_matrix = homography if homography is not None else np.eye(3, dtype=np.float32)

            for gt in ground_truth_terminals:
                tid = str(gt.get("terminal_id") or gt.get("checkpoint_id"))
                gx = int(gt.get("centre_x", gt.get("reference_x", 0)))
                gy = int(gt.get("centre_y", gt.get("reference_y", 0)))
                pt = np.array([[[float(gx), float(gy)]]], dtype=np.float32)
                warped = cv2.perspectiveTransform(pt, proj_matrix)
                tx = max(0, min(w - 1, int(round(float(warped[0, 0, 0])))))
                ty = max(0, min(h - 1, int(round(float(warped[0, 0, 1])))))

                # Prefer snapping to an unused detected terminal endpoint near warped coord
                best_ep_idx: int | None = None
                best_ep_dist = snap_radius
                for i, (ex, ey) in enumerate(clustered_eps):
                    if i in used_ep_indices:
                        continue
                    d = math.hypot(ex - tx, ey - ty)
                    if d <= best_ep_dist:
                        best_ep_dist = d
                        best_ep_idx = i

                if best_ep_idx is not None:
                    used_ep_indices.add(best_ep_idx)
                    cx, cy = clustered_eps[best_ep_idx]
                    skel_idx, skel_dist = self._nearest_skeleton_idx(cx, cy, coords)
                    sy, sx = int(coords[skel_idx][0]), int(coords[skel_idx][1])
                    conf = round(max(0.55, 1.0 - best_ep_dist / (snap_radius * 1.4)), 3)
                    src = "registered_golden" if homography is not None else "checkpoint_ground_truth"
                    terminals.append(
                        TracedTerminal(
                            terminal_id=tid,
                            centre_x=cx,
                            centre_y=cy,
                            snapped_skeleton_x=sx,
                            snapped_skeleton_y=sy,
                            source=src,
                            confidence=conf,
                            golden_terminal_id=tid,
                            golden_x=gx,
                            golden_y=gy,
                        )
                    )
                else:
                    # Fall back to nearest skeleton pixel if foreground wire exists nearby
                    skel_idx, skel_dist = self._nearest_skeleton_idx(tx, ty, coords)
                    if skel_dist <= snap_radius:
                        sy, sx = int(coords[skel_idx][0]), int(coords[skel_idx][1])
                        conf = round(max(0.40, 0.85 - skel_dist / (snap_radius * 1.5)), 3)
                        src = "registered_golden" if homography is not None else "checkpoint_ground_truth"
                        terminals.append(
                            TracedTerminal(
                                terminal_id=tid,
                                centre_x=tx,
                                centre_y=ty,
                                snapped_skeleton_x=sx,
                                snapped_skeleton_y=sy,
                                source=src,
                                confidence=conf,
                                golden_terminal_id=tid,
                                golden_x=gx,
                                golden_y=gy,
                            )
                        )

        # If no ground-truth terminals were matched (general standalone image), auto-label detected endpoints
        if not terminals:
            # Sort left-to-right in coarse vertical bands so IDs are clean & deterministic
            band = max(25, h // 8)
            sorted_eps = sorted(clustered_eps, key=lambda p: (p[0] // max(40, w // 12), p[1] // band, p[1], p[0]))
            for idx, (cx, cy) in enumerate(sorted_eps, start=1):
                skel_idx, _ = self._nearest_skeleton_idx(cx, cy, coords)
                sy, sx = int(coords[skel_idx][0]), int(coords[skel_idx][1])
                terminals.append(
                    TracedTerminal(
                        terminal_id=f"T{idx:02d}",
                        centre_x=cx,
                        centre_y=cy,
                        snapped_skeleton_x=sx,
                        snapped_skeleton_y=sy,
                        source="auto_detected",
                        confidence=0.88,
                    )
                )

        return terminals

    @staticmethod
    def _filter_harness_skeleton(
        skeleton_bool: NDArray[np.bool_],
        image_bgr: ImageArray,
        max_bridge_px: int,
    ) -> NDArray[np.bool_]:
        """Keep the main harness skeleton and nearby valid branches; drop isolated border/board noise."""
        sk_u8 = skeleton_bool.astype(np.uint8)
        n_comp, labels, stats, _ = cv2.connectedComponentsWithStats(sk_u8, connectivity=8)
        if n_comp <= 2:
            return skeleton_bool

        h, w = skeleton_bool.shape
        # Check if dark outer camera frame surrounds a light board
        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
        border_med = HarnessSegmentationService._estimate_border_median(gray)
        interior_med = HarnessSegmentationService._estimate_interior_median(gray)
        has_dark_outer_frame = (interior_med - border_med) > 30.0 and interior_med > 135.0
        rim_x = max(8, int(w * 0.035))
        rim_y = max(6, int(h * 0.045))

        areas = stats[1:, cv2.CC_STAT_AREA]
        main_lbl = 1 + int(np.argmax(areas))
        main_mask = labels == main_lbl
        dist_to_main = cv2.distanceTransform((~main_mask).astype(np.uint8), cv2.DIST_L2, 3)

        min_isolated_px = max(25, int(0.03 * max(w, h)))
        kept = np.zeros_like(skeleton_bool)
        kept[main_mask] = True

        for lbl in range(1, n_comp):
            if lbl == main_lbl:
                continue
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            bx = int(stats[lbl, cv2.CC_STAT_LEFT])
            by = int(stats[lbl, cv2.CC_STAT_TOP])
            bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
            bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])

            # Drop outer frame components hugging the dark camera bezel
            if has_dark_outer_frame:
                in_left_rim = bx + bw <= rim_x
                in_right_rim = bx >= w - rim_x
                in_top_rim = by + bh <= rim_y
                in_bot_rim = by >= h - rim_y
                if in_left_rim or in_right_rim or in_top_rim or in_bot_rim:
                    continue

            comp = labels == lbl
            min_d = float(np.min(dist_to_main[comp]))
            if min_d <= float(max_bridge_px) * 1.25 or area >= min_isolated_px:
                kept[comp] = True

        return kept

    # ------------------------------------------------------------------
    # Full Wire Tracing Execution
    # ------------------------------------------------------------------
    def analyze_image(
        self,
        image_bgr: ImageArray,
        *,
        override_pixels_per_mm: float | None = None,
        config: dict[str, Any] | None = None,
        golden_bgr: ImageArray | None = None,
        golden_terminals: list[dict[str, Any]] | None = None,
        preferred_connections: list[tuple[str, str]] | None = None,
        golden_calibration: dict[str, Any] | None = None,
        manual_specs: dict[str, dict[str, Any]] | None = None,
    ) -> WireTracingAnalysis:
        if image_bgr is None or image_bgr.ndim != 3 or image_bgr.shape[2] != 3:
            raise ValueError("Expected a valid 3-channel BGR image")

        h, w = image_bgr.shape[:2]
        img_hash = hashlib.sha256(image_bgr.tobytes()).hexdigest()[:16]

        # 1. Segment wire harness & extract skeleton graph using existing services
        seg = self.segmentation_service.segment(image_bgr)
        binary_mask = seg.binary_mask
        skeleton_bool = seg.skeleton_image > 0
        if not np.any(skeleton_bool) and np.any(binary_mask > 0):
            from skimage.morphology import skeletonize
            skeleton_bool = skeletonize(binary_mask > 0)

        max_bridge_px = max(16, int(round(0.025 * min(h, w))))
        skeleton_bool = self._filter_harness_skeleton(skeleton_bool, image_bgr, max_bridge_px)
        filtered_mask = binary_mask.copy()
        graph_result = self.graph_service.analyse(
            (skeleton_bool.astype(np.uint8) * 255) if not np.any(filtered_mask) else filtered_mask,
            base_image=image_bgr,
        )
        # Recompute endpoints directly from the filtered skeleton so border noise isn't labeled as terminals
        skel_u8 = skeleton_bool.astype(np.uint8)
        nb_kernel = np.ones((3, 3), dtype=np.uint8)
        nb_kernel[1, 1] = 0
        nb_cnt = cv2.filter2D(skel_u8, cv2.CV_16S, nb_kernel, borderType=cv2.BORDER_CONSTANT)
        ep_yx = np.argwhere(skeleton_bool & (nb_cnt == 1))
        from app.services.harness_graph_service import GraphPoint
        filtered_endpoints = [GraphPoint(x=int(x), y=int(y)) for y, x in ep_yx]

        # 2. Image registration against golden reference (when supplied)
        golden_mask = None
        if golden_bgr is not None:
            golden_mask = self.segmentation_service.segment(golden_bgr).binary_mask
        homography, reg_info = self.register_to_reference(
            image_bgr, golden_bgr, test_mask=binary_mask, golden_mask=golden_mask
        )

        # 3. Validate calibration (never assumes 1.961 px/mm on arbitrary images)
        calibration = validate_calibration_for_image(
            image_bgr,
            override_pixels_per_mm=override_pixels_per_mm,
            config=config,
            registration_scale=reg_info.get("scale"),
            registration_confidence=float(reg_info.get("confidence", 0.0)),
            golden_calibration=golden_calibration,
        )
        ppm: float | None = (
            float(calibration["pixels_per_mm"])
            if calibration.get("calibrated") and calibration.get("pixels_per_mm")
            else None
        )

        # 4. Build exact 8-connected skeleton graph (with adaptive small-clip bridging)
        coords, csr_graph, bridge_edges = self._build_skeleton_graph(
            skeleton_bool, max_bridge_px=max_bridge_px
        )

        # 5. Detect & match terminals
        graph_for_terms = HarnessGraphResult(
            skeleton_image=graph_result.skeleton_image,
            overlay_image=graph_result.overlay_image,
            endpoints=filtered_endpoints,
            junctions=graph_result.junctions,
            candidate_junction_pixel_count=graph_result.candidate_junction_pixel_count,
            skeleton_pixel_count=int(np.count_nonzero(skeleton_bool)),
            total_wire_length_pixels=graph_result.total_wire_length_pixels,
            extracted_branch_length_pixels=graph_result.extracted_branch_length_pixels,
            unresolved_segment_count=graph_result.unresolved_segment_count,
            nodes=graph_result.nodes,
            branches=graph_result.branches,
            junction_terminal_distances=graph_result.junction_terminal_distances,
            branch_pair_distances=graph_result.branch_pair_distances,
            total_wire_length_cm=graph_result.total_wire_length_cm,
            extracted_branch_length_cm=graph_result.extracted_branch_length_cm,
            pixels_per_cm=graph_result.pixels_per_cm,
        )
        terminals = self._detect_terminals(
            image_bgr,
            binary_mask,
            coords,
            graph_for_terms,
            ground_truth_terminals=golden_terminals,
            homography=homography if golden_bgr is not None else None,
        )

        # Map each terminal to its skeleton node index
        term_by_id: dict[str, TracedTerminal] = {t.terminal_id: t for t in terminals}
        term_skel_idx: dict[str, int] = {}
        if len(coords) > 0:
            for t in terminals:
                idx, _ = self._nearest_skeleton_idx(t.snapped_skeleton_x, t.snapped_skeleton_y, coords)
                term_skel_idx[t.terminal_id] = idx

        # 6. Run multi-source Dijkstra once for all terminal indices
        term_ids = [t.terminal_id for t in terminals if t.terminal_id in term_skel_idx]
        connections: list[TracedWireConnection] = []

        if len(term_ids) >= 2 and len(coords) > 0:
            unique_indices = [term_skel_idx[tid] for tid in term_ids]
            dist_matrix, pred_matrix = dijkstra(
                csr_graph,
                directed=False,
                indices=unique_indices,
                return_predecessors=True,
            )
            pos_of_tid = {tid: i for i, tid in enumerate(term_ids)}

            # Choose pairs: either requested pairs (e.g. from Golden DB) or MST over connected terminals
            pairs_to_trace: list[tuple[str, str]] = []
            if preferred_connections:
                pairs_to_trace = list(preferred_connections)
            else:
                n_t = len(term_ids)
                edge_r: list[int] = []
                edge_c: list[int] = []
                edge_w: list[float] = []
                for i in range(n_t):
                    for j in range(i + 1, n_t):
                        d = float(dist_matrix[i, term_skel_idx[term_ids[j]]])
                        if np.isfinite(d) and d > 1.0:
                            edge_r.append(i)
                            edge_c.append(j)
                            edge_w.append(d)
                if edge_w:
                    pair_csr = csr_matrix((edge_w, (edge_r, edge_c)), shape=(n_t, n_t), dtype=np.float64)
                    mst = minimum_spanning_tree(pair_csr)
                    coo = mst.tocoo()
                    pairs_to_trace = sorted(
                        ((term_ids[int(r)], term_ids[int(c)]) for r, c in zip(coo.row, coo.col)),
                        key=lambda pair: (pair[0], pair[1]),
                    )

            seen_pairs: set[tuple[str, str]] = set()
            for conn_num, (src_tid, dst_tid) in enumerate(pairs_to_trace, start=1):
                if src_tid == dst_tid:
                    continue
                norm_pair = (min(src_tid, dst_tid), max(src_tid, dst_tid))
                if norm_pair in seen_pairs:
                    continue
                seen_pairs.add(norm_pair)

                conn_id = f"W-{src_tid}-{dst_tid}"
                if src_tid not in pos_of_tid or dst_tid not in pos_of_tid:
                    connections.append(
                        TracedWireConnection(
                            connection_id=conn_id,
                            from_terminal=src_tid,
                            to_terminal=dst_tid,
                            actual_path_length_px=0.0,
                            straight_distance_px=0.0,
                            tortuosity=1.0,
                            bend_count=0,
                            actual_length_mm=None,
                            mm_available=False,
                            bridged=False,
                            bridge_gap_px=0.0,
                            path_points=[],
                            status="TERMINAL_NOT_FOUND",
                        )
                    )
                    continue

                row_i = pos_of_tid[src_tid]
                start_node = term_skel_idx[src_tid]
                end_node = term_skel_idx[dst_tid]
                dist_val = float(dist_matrix[row_i, end_node])
                if not np.isfinite(dist_val):
                    connections.append(
                        TracedWireConnection(
                            connection_id=conn_id,
                            from_terminal=src_tid,
                            to_terminal=dst_tid,
                            actual_path_length_px=0.0,
                            straight_distance_px=round(
                                math.hypot(
                                    term_by_id[dst_tid].centre_x - term_by_id[src_tid].centre_x,
                                    term_by_id[dst_tid].centre_y - term_by_id[src_tid].centre_y,
                                ),
                                2,
                            ),
                            tortuosity=1.0,
                            bend_count=0,
                            actual_length_mm=None,
                            mm_available=False,
                            bridged=False,
                            bridge_gap_px=0.0,
                            path_points=[],
                            status="DISCONNECTED",
                        )
                    )
                    continue

                node_path = self._reconstruct_path(pred_matrix[row_i], start_node, end_node)
                if not node_path:
                    continue

                (
                    path_px,
                    straight_px,
                    tortuosity,
                    bend_count,
                    bridged,
                    gap_px,
                    polyline,
                ) = self._measure_path_geometry(node_path, coords, bridge_edges)

                mm_val = round(path_px / ppm, 2) if ppm is not None and ppm > 0 else None
                mm_avail = mm_val is not None

                # Cross-check manually confirmed engineering measurements if present
                manual_mm = None
                manual_diff = None
                needs_review = False
                if manual_specs and conn_id in manual_specs:
                    spec = manual_specs[conn_id]
                    if spec.get("expected_value") is not None:
                        manual_mm = float(spec["expected_value"])
                        tol = float(spec.get("tolerance") or 20.0)
                        if mm_val is not None:
                            manual_diff = round(mm_val - manual_mm, 2)
                            if abs(manual_diff) > tol:
                                needs_review = True

                term_by_id[src_tid].connected_terminals.append(dst_tid)
                term_by_id[src_tid].connected_wire_ids.append(conn_id)
                term_by_id[dst_tid].connected_terminals.append(src_tid)
                term_by_id[dst_tid].connected_wire_ids.append(conn_id)

                connections.append(
                    TracedWireConnection(
                        connection_id=conn_id,
                        from_terminal=src_tid,
                        to_terminal=dst_tid,
                        actual_path_length_px=path_px,
                        straight_distance_px=straight_px,
                        tortuosity=tortuosity,
                        bend_count=bend_count,
                        actual_length_mm=mm_val,
                        mm_available=mm_avail,
                        bridged=bridged,
                        bridge_gap_px=gap_px,
                        path_points=polyline,
                        confirmed_manual_mm=manual_mm,
                        manual_disagreement_mm=manual_diff,
                        needs_engineer_review=needs_review,
                        status="TRACED" if not needs_review else "REVIEW_DISAGREEMENT",
                    )
                )

        # 7. Render visual overlay showing traced routes (curves/bends) and terminal centres
        overlay = self._render_overlay(image_bgr, skeleton_bool, terminals, connections)

        graph_metrics = {
            "total_wire_length_pixels": round(float(graph_result.total_wire_length_pixels), 2),
            "terminal_count": len(terminals),
            "connection_count": len(connections),
            "traced_connection_count": sum(1 for c in connections if c.actual_path_length_px > 0),
            "junction_count": len(graph_result.junctions),
            "branch_count": len(graph_result.branches),
            "endpoint_count": len(graph_result.endpoints),
            "occupied_percentage": seg.occupied_percentage,
        }

        return WireTracingAnalysis(
            image_width=w,
            image_height=h,
            image_sha256=img_hash,
            calibration=calibration,
            registration=reg_info,
            terminals=terminals,
            connections=connections,
            graph_metrics=graph_metrics,
            annotated_image_data_url=_encode_png_data_url(overlay),
            skeleton_image_data_url=_encode_png_data_url(graph_result.skeleton_image),
            mask_image_data_url=_encode_png_data_url(binary_mask),
        )

    @staticmethod
    def _render_overlay(
        image_bgr: ImageArray,
        skeleton_bool: NDArray[np.bool_],
        terminals: list[TracedTerminal],
        connections: list[TracedWireConnection],
    ) -> ImageArray:
        canvas = image_bgr.copy()
        h, w = canvas.shape[:2]

        # Subtle skeleton highlight
        skel_u8 = (skeleton_bool.astype(np.uint8)) * 255
        skel_vis = cv2.dilate(skel_u8, np.ones((3, 3), dtype=np.uint8), iterations=1) > 0
        canvas[skel_vis] = (
            canvas[skel_vis].astype(np.float32) * 0.6 + np.array([200, 140, 20], dtype=np.float32) * 0.4
        ).astype(np.uint8)

        # Draw each traced wire path following bends & curves
        thickness = max(2, min(4, int(round(min(h, w) / 220))))
        for idx, conn in enumerate(connections):
            if not conn.path_points or len(conn.path_points) < 2:
                continue
            color = _ROUTE_PALETTE_BGR[idx % len(_ROUTE_PALETTE_BGR)]
            pts = np.array(conn.path_points, dtype=np.int32).reshape(-1, 1, 2)
            cv2.polylines(canvas, [pts], isClosed=False, color=color, thickness=thickness, lineType=cv2.LINE_AA)

            # Label midpoint for top connections (avoid clutter on dense boards)
            if len(connections) <= 18 or idx < 12:
                mid = conn.path_points[len(conn.path_points) // 2]
                label = (
                    f"{conn.from_terminal}-{conn.to_terminal}: {conn.actual_length_mm:.1f}mm"
                    if conn.mm_available and conn.actual_length_mm is not None
                    else f"{conn.from_terminal}-{conn.to_terminal}: {conn.actual_path_length_px:.0f}px"
                )
                cv2.putText(canvas, label, (mid[0] + 4, max(14, mid[1] - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.36, (0, 0, 0), 2, cv2.LINE_AA)
                cv2.putText(canvas, label, (mid[0] + 4, max(14, mid[1] - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.36, color, 1, cv2.LINE_AA)

        # Draw terminal centres and IDs
        r_outer = max(5, min(9, int(round(min(h, w) / 85))))
        for t in terminals:
            cv2.circle(canvas, (t.centre_x, t.centre_y), r_outer + 2, (255, 255, 255), -1, cv2.LINE_AA)
            cv2.circle(canvas, (t.centre_x, t.centre_y), r_outer, (30, 185, 50), -1, cv2.LINE_AA)
            tx = min(max(4, t.centre_x + r_outer + 3), max(4, w - 38))
            ty = min(max(14, t.centre_y + 4), h - 4)
            cv2.putText(canvas, t.terminal_id, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 0, 0), 2, cv2.LINE_AA)
            cv2.putText(canvas, t.terminal_id, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (255, 255, 255), 1, cv2.LINE_AA)

        return canvas

    # ------------------------------------------------------------------
    # Golden Reference Wire Length Database (Sections 5, 6, 7)
    # ------------------------------------------------------------------
    def _extract_ground_truth_from_golden_config(
        self,
        golden_w: int,
        golden_h: int,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """Load deduplicated terminal checkpoints and manual specs from golden_measurements.json."""
        from app.services.golden_reference_service import golden_reference_service

        cfg = golden_reference_service.get_configuration()
        cfg_w = int(cfg.get("image_width") or golden_w)
        cfg_h = int(cfg.get("image_height") or golden_h)
        if abs(cfg_w - golden_w) > 25 or abs(cfg_h - golden_h) > 25:
            # Ground-truth coordinates belong to a different reference frame
            return [], {}

        seen_tids: dict[str, dict[str, Any]] = {}
        manual_specs: dict[str, dict[str, Any]] = {}

        for cp in cfg.get("checkpoints", []):
            if cp.get("type") != "terminal":
                continue
            tid = str(cp.get("terminal_id") or "").strip()
            if not tid:
                continue
            # Prefer canonical CP-Txx entry over duplicates
            if tid not in seen_tids or cp.get("checkpoint_id") == f"CP-{tid}":
                seen_tids[tid] = {
                    "terminal_id": tid,
                    "centre_x": int(cp.get("reference_x", 0)),
                    "centre_y": int(cp.get("reference_y", 0)),
                    "node_id": cp.get("node_id"),
                    "expected_value": cp.get("expected_value"),
                    "tolerance": cp.get("tolerance"),
                    "status": cp.get("status"),
                }

        # Preserve confirmed measurements lookup by terminal_id
        for tid, info in seen_tids.items():
            if info.get("status") == "CONFIRMED" and info.get("expected_value") is not None:
                manual_specs[tid] = info

        ordered = [seen_tids[k] for k in sorted(seen_tids.keys())]
        return ordered, manual_specs

    def build_golden_database(
        self,
        golden_bgr: ImageArray,
        *,
        image_name: str = "reference_board.jpg",
        override_pixels_per_mm: float | None = None,
        use_checkpoint_ground_truth: bool = True,
        save_reference_image: bool = True,
    ) -> dict[str, Any]:
        """Compute and persist the Golden Reference Wire Length Database from actual traced paths."""
        h, w = golden_bgr.shape[:2]

        ref_image_path = self.data_dir / "wire_tracing_golden.png"
        if save_reference_image:
            cv2.imwrite(str(ref_image_path), golden_bgr)

        gt_terminals: list[dict[str, Any]] = []
        manual_specs: dict[str, dict[str, Any]] = {}
        cal_cfg: dict[str, Any] | None = None

        if use_checkpoint_ground_truth:
            gt_terminals, manual_specs = self._extract_ground_truth_from_golden_config(w, h)
            from app.services.golden_reference_service import golden_reference_service
            cfg = golden_reference_service.get_configuration()
            if abs(int(cfg.get("image_width") or 0) - w) <= 25:
                cal_cfg = cfg

        analysis = self.analyze_image(
            golden_bgr,
            override_pixels_per_mm=override_pixels_per_mm,
            config=cal_cfg,
            golden_terminals=gt_terminals if gt_terminals else None,
            manual_specs=manual_specs,
        )

        # Preserve manually confirmed engineering measurements & flag disagreements
        preserved_manual: list[dict[str, Any]] = []
        for tid, spec in manual_specs.items():
            preserved_manual.append(
                {
                    "terminal_id": tid,
                    "node_id": spec.get("node_id"),
                    "confirmed_manual_mm": spec.get("expected_value"),
                    "tolerance_mm": spec.get("tolerance"),
                    "status": "CONFIRMED_MANUAL_REFERENCE",
                }
            )

        record = {
            "database_version": "1.0",
            "generated_at": datetime.now(UTC).isoformat(),
            "image_filename": image_name,
            "stored_image_file": ref_image_path.name,
            "image_width": analysis.image_width,
            "image_height": analysis.image_height,
            "image_sha256": analysis.image_sha256,
            "calibration": analysis.calibration,
            "graph_metrics": analysis.graph_metrics,
            "terminals": [asdict(t) for t in analysis.terminals],
            "connections": [asdict(c) for c in analysis.connections],
            "preserved_manual_measurements": preserved_manual,
            "annotated_image_data_url": analysis.annotated_image_data_url,
            "skeleton_image_data_url": analysis.skeleton_image_data_url,
        }

        self.db_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
        return record

    def get_golden_database(self) -> dict[str, Any]:
        """Load the Golden Reference Wire Length DB, auto-initializing from the reference image if missing."""
        if self.db_path.is_file():
            try:
                return json.loads(self.db_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Could not parse golden wire length DB: %s", exc)

        # Initialize from user's uploaded reference image if present, else golden_harness.png
        for candidate_name in ("reference_board.jpg", "golden_harness.png", "golden_harness.jpg"):
            cand = self.data_dir / candidate_name
            if cand.is_file():
                img = cv2.imread(str(cand), cv2.IMREAD_COLOR)
                if img is not None:
                    # If reference_board.jpg is FA Board No.8 (scaled version of golden_harness.png),
                    # derive its calibration automatically by registering it against golden_harness.png!
                    derived_ppm: float | None = None
                    if candidate_name == "reference_board.jpg":
                        derived_ppm = self._derive_reference_board_calibration(img)
                    return self.build_golden_database(
                        img,
                        image_name=candidate_name,
                        override_pixels_per_mm=derived_ppm,
                    )
        raise FileNotFoundError("No golden reference image is available to initialize wire length database.")

    def _derive_reference_board_calibration(self, ref_board_img: ImageArray) -> float | None:
        """Validate/scale calibration from golden_harness.png onto reference_board.jpg via SIFT homography."""
        from app.services.golden_reference_service import golden_reference_service

        base_path = self.data_dir / "golden_harness.png"
        if not base_path.is_file():
            return None
        base_img = cv2.imread(str(base_path), cv2.IMREAD_COLOR)
        if base_img is None:
            return None
        cfg = golden_reference_service.get_configuration()
        cal = cfg.get("calibration") or {}
        if not cal.get("calibrated") or not cal.get("pixels_per_mm"):
            return None
        if abs(int(cfg.get("image_width") or 0) - base_img.shape[1]) > 25:
            return None
        _, reg = self.register_to_reference(ref_board_img, base_img)
        if float(reg.get("confidence", 0.0)) >= 0.30 and 0.15 <= float(reg.get("scale", 0.0)) <= 6.0:
            return round(float(cal["pixels_per_mm"]) * float(reg["scale"]), 5)
        return None

    def update_golden_calibration(self, pixels_per_mm: float) -> dict[str, Any]:
        if not np.isfinite(pixels_per_mm) or pixels_per_mm <= 0:
            raise ValueError("pixels_per_mm must be positive and finite")
        db = self.get_golden_database()
        stored_path = self.data_dir / str(db.get("stored_image_file", "wire_tracing_golden.png"))
        img = cv2.imread(str(stored_path), cv2.IMREAD_COLOR)
        if img is None:
            raise FileNotFoundError("Stored golden wire tracing image not found")
        return self.build_golden_database(
            img,
            image_name=str(db.get("image_filename", "reference_board.jpg")),
            override_pixels_per_mm=float(pixels_per_mm),
            save_reference_image=False,
        )

    def compare_with_golden(
        self,
        test_bgr: ImageArray,
        *,
        test_filename: str = "uploaded_image.png",
        override_pixels_per_mm: float | None = None,
        tolerance_mm: float = 15.0,
        tolerance_pct: float = 10.0,
    ) -> dict[str, Any]:
        """Trace actual terminal-to-terminal wire paths in a new image and compare against Golden Reference."""
        golden_db = self.get_golden_database()
        golden_img_path = self.data_dir / str(golden_db.get("stored_image_file", "wire_tracing_golden.png"))
        golden_bgr = cv2.imread(str(golden_img_path), cv2.IMREAD_COLOR) if golden_img_path.is_file() else None

        golden_terminals = golden_db.get("terminals", [])
        golden_conns = golden_db.get("connections", [])
        preferred_pairs = [
            (str(c["from_terminal"]), str(c["to_terminal"]))
            for c in golden_conns
            if c.get("from_terminal") and c.get("to_terminal")
        ]

        test_analysis = self.analyze_image(
            test_bgr,
            override_pixels_per_mm=override_pixels_per_mm,
            golden_bgr=golden_bgr,
            golden_terminals=golden_terminals if golden_terminals else None,
            preferred_connections=preferred_pairs if preferred_pairs else None,
            golden_calibration=golden_db.get("calibration"),
        )

        # Build lookup for comparison table
        test_conn_map: dict[tuple[str, str], TracedWireConnection] = {}
        for c in test_analysis.connections:
            key = (min(c.from_terminal, c.to_terminal), max(c.from_terminal, c.to_terminal))
            test_conn_map[key] = c

        comparison_rows: list[dict[str, Any]] = []
        passed_count = 0
        failed_count = 0
        review_count = 0

        for gc in golden_conns:
            src_t = str(gc["from_terminal"])
            dst_t = str(gc["to_terminal"])
            key = (min(src_t, dst_t), max(src_t, dst_t))
            tc = test_conn_map.get(key)

            g_px = float(gc.get("actual_path_length_px") or 0.0)
            g_mm = gc.get("actual_length_mm")
            g_straight_px = float(gc.get("straight_distance_px") or 0.0)

            n_px = tc.actual_path_length_px if tc is not None else 0.0
            n_mm = tc.actual_length_mm if tc is not None else None
            n_straight_px = tc.straight_distance_px if tc is not None else 0.0

            diff_px = round(n_px - g_px, 2) if (tc and tc.actual_path_length_px > 0 and g_px > 0) else None
            diff_mm: float | None = None
            pct_dev: float | None = None

            if tc is None or tc.status in ("TERMINAL_NOT_FOUND", "DISCONNECTED") or n_px <= 0:
                status = "FAIL" if tc and tc.status == "DISCONNECTED" else "MISSING_WIRE"
                failed_count += 1
            elif g_mm is not None and n_mm is not None and g_mm > 0:
                diff_mm = round(n_mm - float(g_mm), 2)
                pct_dev = round((diff_mm / float(g_mm)) * 100.0, 2)
                eff_tol = max(tolerance_mm, float(g_mm) * (tolerance_pct / 100.0))
                if abs(diff_mm) <= eff_tol:
                    status = "PASS"
                    passed_count += 1
                else:
                    status = "FAIL"
                    failed_count += 1
            else:
                # Uncalibrated image: keep real traced pixel lengths, mark mm unavailable!
                if g_px > 0 and n_px > 0:
                    reg_scale = float(test_analysis.registration.get("scale") or 1.0)
                    expected_scaled_px = g_px * reg_scale if test_analysis.registration.get("confidence", 0) >= 0.30 else g_px
                    pct_dev = round(((n_px - expected_scaled_px) / max(1.0, expected_scaled_px)) * 100.0, 2)
                status = "UNCALIBRATED"
                review_count += 1

            comparison_rows.append(
                {
                    "connection_id": gc.get("connection_id", f"W-{src_t}-{dst_t}"),
                    "connection_label": f"{src_t} -> {dst_t}",
                    "from_terminal": src_t,
                    "to_terminal": dst_t,
                    "golden_length_px": g_px,
                    "golden_length_mm": g_mm,
                    "golden_straight_px": g_straight_px,
                    "new_length_px": n_px,
                    "new_length_mm": n_mm,
                    "new_straight_px": n_straight_px,
                    "difference_px": diff_px,
                    "difference_mm": diff_mm,
                    "percentage_deviation": pct_dev,
                    "tolerance_mm": round(max(tolerance_mm, float(g_mm) * (tolerance_pct / 100.0)), 2) if g_mm else None,
                    "mm_available": bool(g_mm is not None and n_mm is not None),
                    "tortuosity": tc.tortuosity if tc else None,
                    "bend_count": tc.bend_count if tc else 0,
                    "bridged": tc.bridged if tc else False,
                    "status": status,
                }
            )

        if failed_count > 0:
            overall_status = "FAIL"
        elif review_count > 0 or not test_analysis.calibration.get("calibrated"):
            overall_status = "UNCALIBRATED" if not test_analysis.calibration.get("calibrated") else "REVIEW"
        elif passed_count > 0:
            overall_status = "PASS"
        else:
            overall_status = "REVIEW"

        return {
            "comparison_id": f"CMP-{datetime.now(UTC):%Y%m%d-%H%M%S}",
            "timestamp": datetime.now(UTC).isoformat(),
            "overall_status": overall_status,
            "test_filename": test_filename,
            "test_image_width": test_analysis.image_width,
            "test_image_height": test_analysis.image_height,
            "golden_filename": golden_db.get("image_filename"),
            "golden_image_width": golden_db.get("image_width"),
            "golden_image_height": golden_db.get("image_height"),
            "calibration": test_analysis.calibration,
            "golden_calibration": golden_db.get("calibration"),
            "registration": test_analysis.registration,
            "summary": {
                "total_connections": len(comparison_rows),
                "passed_count": passed_count,
                "failed_count": failed_count,
                "review_or_uncalibrated_count": review_count,
                "detected_terminals_count": len(test_analysis.terminals),
                "golden_terminals_count": len(golden_terminals),
            },
            "comparison_table": comparison_rows,
            "test_terminals": [asdict(t) for t in test_analysis.terminals],
            "test_connections": [asdict(c) for c in test_analysis.connections],
            "graph_metrics": test_analysis.graph_metrics,
            "annotated_image_data_url": test_analysis.annotated_image_data_url,
            "golden_annotated_image_data_url": golden_db.get("annotated_image_data_url"),
            "skeleton_image_data_url": test_analysis.skeleton_image_data_url,
            "mask_image_data_url": test_analysis.mask_image_data_url,
        }


wire_tracing_service = WireTracingService()
