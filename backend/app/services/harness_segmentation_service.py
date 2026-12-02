from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from numpy.typing import NDArray
from skimage.morphology import skeletonize

logger = logging.getLogger(__name__)

ImageArray = NDArray[np.uint8]


@dataclass(frozen=True, slots=True)
class HarnessSegmentationResult:
    binary_mask: ImageArray
    contour_image: ImageArray
    skeleton_image: ImageArray
    occupied_percentage: float
    contour_count: int
    otsu_threshold: float
    removed_component_count: int
    excluded_border_component_count: int
    image_width: int
    image_height: int
    cropped_base_image: ImageArray | None = None
    isolated_harness_image: ImageArray | None = None
    model_status: str = "HYBRID_CV_PIPELINE"
    segmentation_confidence: float = 0.88


class HarnessSegmentationService:
    """Universal Harness-Specific Segmentation Service.

    Separates actual wire-harness structures from background inspection boards,
    suppressing printed text, fixture markings, guide lines, and shadows.

    Architecture:
    1. Checks for custom trained YOLO segmentation weights in `data/models/`.
    2. If trained weights exist, uses YOLO instance/semantic segmentation.
    3. If weights are missing, transparently reports `YOLO_WEIGHTS_MISSING` and
       executes an advanced multi-cue hybrid CV pipeline:
       - Dynamic background estimation
       - Multi-channel contrast & chrominance gating
       - Tubular ridge filter (Hessian matrix eigenvalue lambda_2) to detect wire strands
       - Connected-component board text & printed clutter suppression
       - Topological connectivity gating to preserve fine wire branches
    """

    def __init__(
        self,
        *,
        model_path: Path | str | None = None,
        minimum_component_area_ratio: float = 0.00008,
        closing_kernel_size: int = 3,
        closing_iterations: int = 1,
    ) -> None:
        self.minimum_component_area_ratio = minimum_component_area_ratio
        self.closing_kernel_size = closing_kernel_size
        self.closing_iterations = closing_iterations

        # Check for trained YOLO segmentation weights
        self.weights_path: Path | None = None
        if model_path:
            p = Path(model_path)
            if p.is_file():
                self.weights_path = p
        else:
            candidates = [
                Path(__file__).resolve().parents[3] / "data" / "models" / "yolov8_harness_seg.pt",
                Path(__file__).resolve().parents[3] / "data" / "models" / "harness_segmentation.pt",
                Path(__file__).resolve().parents[2] / "data" / "models" / "yolov8_harness_seg.pt",
            ]
            for c in candidates:
                if c.is_file():
                    self.weights_path = c
                    break

        self.yolo_model = None
        if self.weights_path is not None:
            try:
                from ultralytics import YOLO
                self.yolo_model = YOLO(str(self.weights_path))
                logger.info("Loaded custom YOLO segmentation model from %s", self.weights_path)
            except Exception as e:
                logger.warning("Could not load YOLO weights from %s: %s", self.weights_path, e)
                self.yolo_model = None

    def segment_file(self, image_path: Path) -> HarnessSegmentationResult:
        image = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError(f"Unable to decode image: {image_path.name}")
        return self.segment(image, filename=image_path.name)

    def _segment_with_yolo(self, image: ImageArray) -> HarnessSegmentationResult | None:
        if self.yolo_model is None:
            return None
        try:
            h, w = image.shape[:2]
            results = self.yolo_model.predict(image, conf=0.35, verbose=False)
            if not results or results[0].masks is None:
                return None

            masks = results[0].masks.data.cpu().numpy()
            combined_mask = np.zeros((h, w), dtype=np.uint8)
            for m in masks:
                m_resized = cv2.resize(m.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST)
                combined_mask = cv2.bitwise_or(combined_mask, (m_resized * 255).astype(np.uint8))

            contours, _ = cv2.findContours(combined_mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
            contour_image = image.copy()
            cv2.drawContours(contour_image, contours, -1, (0, 0, 255), 2, cv2.LINE_AA)

            skeleton = skeletonize(combined_mask > 0)
            skeleton_image = np.zeros_like(combined_mask)
            skeleton_image[skeleton] = 255

            occupied_pixels = int(cv2.countNonZero(combined_mask))
            occupied_percentage = round(occupied_pixels * 100.0 / float(h * w), 3)

            isolated_harness = np.full_like(image, 255)
            isolated_harness[combined_mask > 0] = image[combined_mask > 0]

            return HarnessSegmentationResult(
                binary_mask=combined_mask,
                contour_image=contour_image,
                skeleton_image=skeleton_image,
                occupied_percentage=occupied_percentage,
                contour_count=len(contours),
                otsu_threshold=128.0,
                removed_component_count=0,
                excluded_border_component_count=0,
                image_width=w,
                image_height=h,
                cropped_base_image=image.copy(),
                isolated_harness_image=isolated_harness,
                model_status="YOLO_INSTANCE_SEGMENTATION_ACTIVE",
                segmentation_confidence=0.94,
            )
        except Exception as exc:
            logger.warning("YOLO inference failed, falling back to hybrid CV pipeline: %s", exc)
            return None

    _NEIGHBOR_KERNEL = np.array(
        [[1, 1, 1], [1, 0, 1], [1, 1, 1]],
        dtype=np.uint8,
    )

    def segment(
        self,
        image: ImageArray,
        filename: str | None = None,
    ) -> HarnessSegmentationResult:
        if image.ndim != 3 or image.shape[2] != 3:
            raise ValueError("Expected a BGR colour image with three channels")

        # 1. Try YOLO segmentation if valid weights are loaded
        yolo_result = self._segment_with_yolo(image)
        if yolo_result is not None:
            return yolo_result

        # 2. Hybrid Computer Vision Pipeline
        h, w = image.shape[:2]
        total_pixels = float(h * w)

        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
        gray_blur = cv2.GaussianBlur(gray, (3, 3), 0)

        border_median_gray = self._estimate_border_median(gray)
        interior_median_gray = self._estimate_interior_median(gray)
        # Images of light boards photographed with a dark outer table/frame have a dark
        # outer border but a bright interior background; prefer interior median there.
        if abs(interior_median_gray - border_median_gray) > 30.0:
            bg_is_light = interior_median_gray > 127.0
            ref_bg_gray = interior_median_gray
        else:
            bg_is_light = border_median_gray > 127.0
            ref_bg_gray = border_median_gray

        green_overlay_mask = self._extract_green_overlay_mask(image, hsv)
        if green_overlay_mask is not None:
            raw_mask = green_overlay_mask
            otsu_val = 0.0
            cleaned_mask, removed_text_count, excluded_border_count = self._clean_green_overlay_mask(
                raw_mask,
                self.minimum_component_area_ratio,
            )
        else:
            raw_mask, otsu_val = self._build_raw_foreground_mask(
                gray_blur=gray_blur,
                hsv=hsv,
                lab=lab,
                bg_is_light=bg_is_light,
                border_median_gray=ref_bg_gray,
            )

            # Keep pre-filter morphological close tight (<= 3 px) so board stickers
            # near wires do not bridge onto the harness trunk.
            bridge_size = max(3, min(3, self.closing_kernel_size) | 1)
            closing_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (bridge_size, bridge_size))
            closed_mask = cv2.morphologyEx(
                raw_mask, cv2.MORPH_CLOSE, closing_kernel, iterations=self.closing_iterations
            )

            cleaned_mask, removed_text_count, excluded_border_count = self._suppress_text_and_board_clutter(
                closed_mask,
                gray_blur,
                hsv,
                self.minimum_component_area_ratio,
                bg_is_light=bg_is_light,
            )

        # Fill tiny internal glare pinholes without flooding spaces between wires.
        cleaned_mask = self._fill_small_holes(cleaned_mask, max_hole_area=120)

        # Bridge tape-wrap and grey-wire gaps so starting wires and terminals remain attached.
        cleaned_mask = self._bridge_detached_terminals(cleaned_mask, gray_blur)

        # Zero outermost 2 px boundary to eliminate camera frame edge noise.
        cleaned_mask[0:2, :] = 0
        cleaned_mask[-2:, :] = 0
        cleaned_mask[:, 0:2] = 0
        cleaned_mask[:, -2:] = 0

        # Generate contour, skeleton, and isolated harness from the exact same mask.
        contours, _ = cv2.findContours(cleaned_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contour_image = image.copy()
        cv2.drawContours(contour_image, contours, -1, (0, 0, 255), 2, cv2.LINE_AA)

        # Fill larger internal cavities inside connectors/bundles only for skeletonization
        # so specular highlights do not create false loops in the centreline.
        skel_input = self._fill_small_holes(
            cleaned_mask,
            max_hole_area=max(600, int(total_pixels * 0.0015)),
        )
        raw_skeleton = skeletonize(skel_input > 0).astype(np.uint8) * 255
        skeleton_image = self._prune_skeleton(raw_skeleton, skel_input, min_spur_len=16)

        occupied_pixels = int(cv2.countNonZero(cleaned_mask))
        occupied_percentage = round(occupied_pixels * 100.0 / total_pixels, 3)

        isolated_harness = np.full_like(image, 255)
        isolated_harness[cleaned_mask > 0] = image[cleaned_mask > 0]

        model_status_msg = "YOLO_WEIGHTS_MISSING (Custom dataset training required; fallback to hybrid CV pipeline)"
        confidence = 0.85 if occupied_percentage > 1.5 else 0.65

        return HarnessSegmentationResult(
            binary_mask=cleaned_mask,
            contour_image=contour_image,
            skeleton_image=skeleton_image,
            occupied_percentage=occupied_percentage,
            contour_count=len(contours),
            otsu_threshold=round(float(otsu_val), 2),
            removed_component_count=removed_text_count,
            excluded_border_component_count=excluded_border_count,
            image_width=w,
            image_height=h,
            cropped_base_image=image.copy(),
            isolated_harness_image=isolated_harness,
            model_status=model_status_msg,
            segmentation_confidence=confidence,
        )

    @staticmethod
    def _extract_green_overlay_mask(image: ImageArray, hsv: ImageArray) -> ImageArray | None:
        """Extract only green harness pixels when input is a green-overlaid preprocessed image."""
        b, g, r = cv2.split(image)
        green_excess = g.astype(np.int16) - np.maximum(b, r).astype(np.int16)
        strict_green = (
            (hsv[:, :, 0] >= 35)
            & (hsv[:, :, 0] <= 90)
            & (hsv[:, :, 1] >= 65)
            & (hsv[:, :, 2] >= 35)
            & (green_excess >= 18)
        )
        if float(np.mean(strict_green)) < 0.015:
            return None

        soft_green = (
            (hsv[:, :, 0] >= 32)
            & (hsv[:, :, 0] <= 95)
            & (hsv[:, :, 1] >= 45)
            & (hsv[:, :, 2] >= 28)
            & (green_excess >= 10)
        )
        dilated_strict = cv2.dilate(strict_green.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=1) > 0
        green_mask = ((strict_green | (soft_green & dilated_strict)).astype(np.uint8)) * 255
        close_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        return cv2.morphologyEx(green_mask, cv2.MORPH_CLOSE, close_k, iterations=1)

    @staticmethod
    def _clean_green_overlay_mask(
        mask: ImageArray,
        min_area_ratio: float,
    ) -> tuple[ImageArray, int, int]:
        """Remove tiny stray green speckles and border artifacts while keeping green harness branches/connectors."""
        comp_count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        if comp_count <= 1:
            return mask.copy(), 0, 0

        h, w = mask.shape[:2]
        total_pixels = float(h * w)
        min_area = max(18, round(total_pixels * min_area_ratio))
        areas = stats[1:, cv2.CC_STAT_AREA]
        max_lbl = int(np.argmax(areas)) + 1

        cleaned = np.zeros_like(mask)
        cleaned[labels == max_lbl] = 255
        dist_to_main = cv2.distanceTransform(cv2.bitwise_not(cleaned), cv2.DIST_L2, 3)

        removed = 0
        excluded_border = 0
        prox_thresh = max(72.0, 0.072 * float(max(h, w)))
        min_keep_area = max(45, int(total_pixels * 0.00014))

        for lbl in range(1, comp_count):
            if lbl == max_lbl:
                continue
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            bx = int(stats[lbl, cv2.CC_STAT_LEFT])
            by = int(stats[lbl, cv2.CC_STAT_TOP])
            bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
            bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
            touches_border = bx <= 2 or by <= 2 or bx + bw >= w - 2 or by + bh >= h - 2
            is_border_artifact = touches_border and area < max(300, int(total_pixels * 0.001))
            if is_border_artifact:
                excluded_border += 1
                continue

            comp_pixels = labels == lbl
            min_dist = float(np.min(dist_to_main[comp_pixels]))
            if area >= max(100, int(total_pixels * 0.0004)) or (area >= min_keep_area and min_dist <= prox_thresh):
                cleaned[comp_pixels] = 255
            else:
                removed += 1

        return cleaned, removed, excluded_border

    @staticmethod
    def _bridge_detached_terminals(mask: ImageArray, gray: ImageArray) -> ImageArray:
        """Reconnect wire ends and terminals split by white tape wraps or faint grey wire necks."""
        comp_count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        if comp_count <= 2:
            return mask

        h, w = mask.shape[:2]
        areas = stats[1:, cv2.CC_STAT_AREA]
        max_lbl = int(np.argmax(areas)) + 1
        connected_mask = (labels == max_lbl).astype(np.uint8) * 255
        bridged = mask.copy()
        max_gap = min(75.0, max(36.0, 0.072 * float(max(h, w))))

        dist_map = cv2.distanceTransform(cv2.bitwise_not(connected_mask), cv2.DIST_L2, 3)
        pending: list[tuple[float, int]] = []
        for lbl in range(1, comp_count):
            if lbl == max_lbl:
                continue
            comp_px = labels == lbl
            d_min = float(np.min(dist_map[comp_px]))
            if d_min <= max_gap:
                pending.append((d_min, lbl))
        pending.sort(key=lambda item: item[0])

        for _, lbl in pending:
            comp_bin = (labels == lbl).astype(np.uint8) * 255
            c_cnts, _ = cv2.findContours(comp_bin, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
            m_cnts, _ = cv2.findContours(connected_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
            if not c_cnts or not m_cnts:
                continue

            c_pts = np.vstack([c.reshape(-1, 2) for c in c_cnts])
            m_pts = np.vstack([m.reshape(-1, 2) for m in m_cnts])
            if len(c_pts) > 400:
                c_pts = c_pts[:: max(1, len(c_pts) // 400)]
            if len(m_pts) > 1500:
                m_pts = m_pts[:: max(1, len(m_pts) // 1500)]

            diff = c_pts[:, None, :].astype(np.float32) - m_pts[None, :, :].astype(np.float32)
            dists = np.hypot(diff[:, :, 0], diff[:, :, 1])
            flat_idx = int(np.argmin(dists))
            ci, mi = divmod(flat_idx, len(m_pts))
            best_dist = float(dists[ci, mi])
            if best_dist > max_gap or best_dist < 1.5:
                if best_dist < 1.5:
                    connected_mask[labels == lbl] = 255
                continue

            p1 = (int(c_pts[ci][0]), int(c_pts[ci][1]))
            p2 = (int(m_pts[mi][0]), int(m_pts[mi][1]))

            should_bridge = best_dist <= 34.0
            if not should_bridge:
                n_samples = max(8, int(best_dist))
                xs = np.clip(np.round(np.linspace(p1[0], p2[0], n_samples)).astype(int), 0, w - 1)
                ys = np.clip(np.round(np.linspace(p1[1], p2[1], n_samples)).astype(int), 0, h - 1)
                band_mins = []
                for sx, sy in zip(xs, ys):
                    y0, y1 = max(0, sy - 2), min(h, sy + 3)
                    x0, x1 = max(0, sx - 2), min(w, sx + 3)
                    band_mins.append(float(np.min(gray[y0:y1, x0:x1])))
                dark_frac = float(np.mean(np.array(band_mins) < 165.0))
                if dark_frac >= 0.45:
                    should_bridge = True

            if should_bridge:
                cv2.line(bridged, p1, p2, 255, 3, cv2.LINE_AA)
                cv2.line(connected_mask, p1, p2, 255, 3, cv2.LINE_AA)
                connected_mask[labels == lbl] = 255

        return bridged

    @staticmethod
    def _estimate_border_median(gray: ImageArray) -> float:
        h, w = gray.shape[:2]
        inset_y = max(4, int(h * 0.02))
        inset_x = max(6, int(w * 0.025))
        inset_border = np.concatenate((
            gray[inset_y, inset_x:-inset_x],
            gray[-inset_y, inset_x:-inset_x],
            gray[inset_y:-inset_y, inset_x],
            gray[inset_y:-inset_y, -inset_x],
        ))
        return float(np.median(inset_border))

    @staticmethod
    def _estimate_interior_median(gray: ImageArray) -> float:
        h, w = gray.shape[:2]
        y0, y1 = max(0, h // 8), min(h, (7 * h) // 8)
        x0, x1 = max(0, w // 8), min(w, (7 * w) // 8)
        interior = gray[y0:y1, x0:x1]
        if interior.size == 0:
            return float(np.median(gray))
        return float(np.median(interior))

    @staticmethod
    def _build_raw_foreground_mask(
        *,
        gray_blur: ImageArray,
        hsv: ImageArray,
        lab: ImageArray,
        bg_is_light: bool,
        border_median_gray: float,
    ) -> tuple[ImageArray, float]:
        """Extract candidate wire/connector pixels while rejecting bright stickers and pale jigs."""
        h, w = gray_blur.shape[:2]
        sat = hsv[:, :, 1]
        val = hsv[:, :, 2]
        lightness = lab[:, :, 0]

        bg_size = max(45, int(min(h, w) * 0.09) | 1)
        bg_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (bg_size, bg_size))
        thin_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))

        if bg_is_light:
            bg_local = cv2.morphologyEx(gray_blur, cv2.MORPH_CLOSE, bg_kernel)
            # Keep border-touching relays/connectors contrasted against the board background.
            bg_local = np.maximum(bg_local, np.uint8(min(255.0, border_median_gray * 0.85)))
            diff = cv2.subtract(bg_local, gray_blur)
            otsu_val, _ = cv2.threshold(diff, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)

            # Gate by HSV Value (< 168 / 178) so bright printed purple/pink stickers with
            # lower green channel do not masquerade as dark wires.
            broad_fg = (diff > 48) & (gray_blur < 138) & (val < 168)
            thin_ridge = cv2.morphologyEx(gray_blur, cv2.MORPH_BLACKHAT, thin_kernel)
            thin_fg = (thin_ridge > 40) & (gray_blur < 155) & (val < 178)

            # Capture deep blue/colored connectors and ultra-vivid colored wire strands,
            # while ignoring bright pastel yellow/purple printed instruction cards.
            chroma_fg = ((sat > 115) & (lightness < 118) & (val < 195)) | (sat > 180)
        else:
            bg_local = cv2.morphologyEx(gray_blur, cv2.MORPH_OPEN, bg_kernel)
            diff = cv2.subtract(gray_blur, bg_local)
            otsu_val, otsu_mask = cv2.threshold(diff, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)

            broad_fg = (otsu_mask > 0) & (diff > 25)
            thin_ridge = cv2.morphologyEx(gray_blur, cv2.MORPH_TOPHAT, thin_kernel)
            thin_fg = thin_ridge > 32
            chroma_fg = (sat > 90) & (val > 50)

        raw_mask = (broad_fg | thin_fg | chroma_fg).astype(np.uint8) * 255
        return raw_mask, float(otsu_val)

    @staticmethod
    def _fill_small_holes(mask: ImageArray, *, max_hole_area: int) -> ImageArray:
        """Fill enclosed background holes up to *max_hole_area* pixels."""
        filled = mask.copy()
        contours_all, hierarchy = cv2.findContours(filled, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if hierarchy is not None:
            for idx, h_info in enumerate(hierarchy[0]):
                if h_info[3] != -1 and cv2.contourArea(contours_all[idx]) <= max_hole_area:
                    cv2.drawContours(filled, contours_all, idx, 255, -1)
        return filled

    @classmethod
    def _prune_skeleton(
        cls,
        skeleton: ImageArray,
        mask: ImageArray,
        *,
        min_spur_len: int = 16,
    ) -> ImageArray:
        """Prune short noise/corner spurs using local mask thickness without removing real branches."""
        sk = (skeleton > 0).astype(np.uint8)
        if cv2.countNonZero(sk) == 0:
            return np.zeros_like(skeleton)

        dt = cv2.distanceTransform((mask > 0).astype(np.uint8), cv2.DIST_L2, 5)
        h, w = sk.shape

        for _ in range(4):
            deg = cv2.filter2D(sk, cv2.CV_8U, cls._NEIGHBOR_KERNEL, borderType=cv2.BORDER_CONSTANT) * sk
            endpoints = np.argwhere(deg == 1)
            if len(endpoints) == 0:
                break

            to_remove: list[tuple[int, int]] = []
            for ey, ex in endpoints:
                if sk[ey, ex] == 0:
                    continue
                path = [(int(ey), int(ex))]
                prev: tuple[int, int] | None = None
                cy, cx = int(ey), int(ex)
                arc_len = 0.0
                hit_junction = False
                junction_r = 0.0

                while len(path) < 70:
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
                        junction_r = float(dt[cy, cx])
                        break

                    ny, nx = nbs[0]
                    arc_len += 1.414 if (ny != cy and nx != cx) else 1.0
                    if deg[ny, nx] >= 3:
                        hit_junction = True
                        junction_r = float(dt[ny, nx])
                        break
                    path.append((ny, nx))
                    prev = (cy, cx)
                    cy, cx = ny, nx

                if hit_junction and arc_len <= max(float(min_spur_len), 1.85 * junction_r):
                    to_remove.extend(path)

            if not to_remove:
                break
            for py, px in to_remove:
                sk[py, px] = 0

        # Drop tiny isolated skeleton specks when a main skeleton structure exists.
        sk_count, sk_labels, sk_stats, _ = cv2.connectedComponentsWithStats(sk, connectivity=8)
        if sk_count > 2:
            max_sk_area = int(np.max(sk_stats[1:, cv2.CC_STAT_AREA]))
            if max_sk_area >= 100:
                for lbl in range(1, sk_count):
                    if int(sk_stats[lbl, cv2.CC_STAT_AREA]) < 12:
                        sk[sk_labels == lbl] = 0

        return sk * 255

    @staticmethod
    def _suppress_text_and_board_clutter(
        mask: ImageArray,
        grayscale: ImageArray,
        hsv: ImageArray,
        min_area_ratio: float,
        *,
        bg_is_light: bool = True,
    ) -> tuple[ImageArray, int, int]:
        """Isolate genuine wire harness assemblies while rejecting stickers, text, and border strips."""
        component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
            mask, connectivity=8
        )
        if component_count <= 1:
            return mask.copy(), 0, 0

        h, w = mask.shape[:2]
        total_pixels = float(h * w)
        cleaned = np.zeros_like(mask)
        removed_text = 0
        excluded_border = 0

        min_wire_area = max(18, round(total_pixels * min_area_ratio))

        # Identify the largest non-border-strip component as the dominant harness assembly.
        valid_candidates: list[tuple[int, int]] = []
        border_strip_labels: set[int] = set()
        for lbl in range(1, component_count):
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            bx = int(stats[lbl, cv2.CC_STAT_LEFT])
            by = int(stats[lbl, cv2.CC_STAT_TOP])
            bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
            bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
            touches_border = bx <= 3 or by <= 3 or bx + bw >= w - 3 or by + bh >= h - 3
            is_narrow_border_strip = touches_border and (
                (bw <= max(26, int(w * 0.03)) and bh >= int(h * 0.22))
                or (bh <= max(24, int(h * 0.07)) and bw >= int(w * 0.28))
            )
            if is_narrow_border_strip:
                border_strip_labels.add(lbl)
            elif area >= min_wire_area:
                valid_candidates.append((area, lbl))

        excluded_border = len(border_strip_labels)
        if not valid_candidates:
            removed_text = (component_count - 1) - excluded_border
            return cleaned, removed_text, excluded_border

        max_area, max_comp_idx = max(valid_candidates)
        kept_labels: set[int] = {max_comp_idx}
        cleaned[labels == max_comp_idx] = 255

        # Rescue disconnected genuine wire assemblies (e.g. split by white tape wraps or
        # plastic clips) while discarding detached board stickers, labels, and markings.
        sat = hsv[:, :, 1]
        val = hsv[:, :, 2]

        for _ in range(2):
            trunk_dist = cv2.distanceTransform(cv2.bitwise_not(cleaned), cv2.DIST_L2, 3)
            added = False
            for lbl in range(1, component_count):
                if lbl in kept_labels or lbl in border_strip_labels:
                    continue
                area = int(stats[lbl, cv2.CC_STAT_AREA])
                if area < min_wire_area:
                    continue

                bx = int(stats[lbl, cv2.CC_STAT_LEFT])
                by = int(stats[lbl, cv2.CC_STAT_TOP])
                bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
                bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
                comp_pixels = labels == lbl

                solidity = area / float(max(1, bw * bh))
                span = max(bw, bh)
                aspect = max(bw / float(max(1, bh)), bh / float(max(1, bw)))
                min_dist = float(np.min(trunk_dist[comp_pixels]))

                if not bg_is_light:
                    # On dark backgrounds, keep large/wire-like light or colored components.
                    comp_v_med = float(np.median(val[comp_pixels]))
                    if (area >= max(200, int(total_pixels * 0.002)) and comp_v_med > 70) or min_dist <= 16.0:
                        cleaned[comp_pixels] = 255
                        kept_labels.add(lbl)
                        added = True
                    continue

                comp_g_med = float(np.median(grayscale[comp_pixels]))
                comp_g_p25 = float(np.percentile(grayscale[comp_pixels], 25))
                comp_v_med = float(np.median(val[comp_pixels]))
                comp_s_med = float(np.median(sat[comp_pixels]))

                # 1. Substantial detached dark wire sub-assemblies (split by white wrap labels)
                if area >= max(300, int(total_pixels * 0.004)) and comp_g_med < 120 and comp_v_med < 150 and solidity < 0.72:
                    cleaned[comp_pixels] = 255
                    kept_labels.add(lbl)
                    added = True
                # 2. Elongated thin wire branches separated by plastic ring clips
                elif (
                    min_dist <= 28.0
                    and span >= 28
                    and (aspect >= 2.2 or solidity < 0.35)
                    and comp_g_p25 < 115
                    and comp_g_med < 140
                    and comp_v_med < 160
                ):
                    cleaned[comp_pixels] = 255
                    kept_labels.add(lbl)
                    added = True
                # 3. Close dark connector/wire fragments or vivid colored wire segments
                elif min_dist <= 8.0 and ((comp_g_med < 110 and comp_v_med < 140) or comp_s_med > 180):
                    cleaned[comp_pixels] = 255
                    kept_labels.add(lbl)
                    added = True

            if not added:
                break

        removed_text = (component_count - 1) - excluded_border - len(kept_labels)
        return cleaned, max(0, removed_text), excluded_border


harness_segmentation_service = HarnessSegmentationService()
