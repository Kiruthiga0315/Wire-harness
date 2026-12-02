from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Callable

import cv2
import numpy as np
from numpy.typing import NDArray
from scipy.spatial import cKDTree
from skimage.morphology import skeletonize

logger = logging.getLogger(__name__)

ImageArray = NDArray[np.uint8]


@dataclass(frozen=True, slots=True)
class HarnessSegmentationResult:
    binary_mask: ImageArray
    contour_image: ImageArray | None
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
    segmentation_confidence: float | None = None
    compact_components: ImageArray | None = None
    raw_skeleton: ImageArray | None = None
    recovered_pixels: ImageArray | None = None

    def directly_segmented_foreground(self) -> ImageArray:
        if self.recovered_pixels is None:
            return self.binary_mask
        return cv2.subtract(self.binary_mask, self.recovered_pixels)

    def uncertain_support(self) -> ImageArray | None:
        """Mark recovery and its immediate neighbourhood as unsuitable for boundaries."""
        if self.recovered_pixels is None or not np.any(self.recovered_pixels):
            return None
        return cv2.dilate(self.recovered_pixels, np.ones((3, 3), np.uint8))


@dataclass(frozen=True, slots=True)
class ClassicalSegmentationSettings:
    """Contrast thresholds use OpenCV LAB units. Spatial settings are relative to 500 px."""

    local_background_span: float = 51
    ridge_span: float = 13
    body_contrast: int = 49
    ridge_contrast: int = 31
    light_board_dark_limit: int = 131
    minimum_wire_span: float = 52
    attachment_distance: float = 20
    maximum_pinhole_area: float = 85
    spur_length: float = 7
    ridge_minimum_gap: float = 6
    ridge_maximum_gap: float = 155
    ridge_half_search_width: float = 8
    ridge_flank_offsets: tuple[float, ...] = (2.5, 4.0)
    ridge_minimum_bilateral_contrast: float = 5
    ridge_median_bilateral_contrast: float = 17
    ridge_minimum_direction_cosine: float = 0.72
    compact_core_radius: float = 6.5
    compact_core_max_span: float = 52
    compact_core_min_area: float = 18


class HarnessSegmentationService:
    """Extract physical foreground using local LAB contrast and component geometry."""

    def __init__(
        self,
        *,
        model_path: Path | str | None = None,
        minimum_component_area_ratio: float = 0.00008,
        closing_kernel_size: int = 3,
        closing_iterations: int = 1,
        classical_settings: ClassicalSegmentationSettings | None = None,
        recover_visible_ridges: bool = True,
    ) -> None:
        self.minimum_component_area_ratio = minimum_component_area_ratio
        self.closing_kernel_size = closing_kernel_size
        self.closing_iterations = closing_iterations
        self.classical = classical_settings or ClassicalSegmentationSettings()
        self.recover_visible_ridges = recover_visible_ridges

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
        self.model_identity = "classical-cv"
        if self.weights_path is not None:
            try:
                from ultralytics import YOLO
                with self.weights_path.open("rb") as weights:
                    digest = hashlib.file_digest(weights, "sha256").hexdigest()
                self.yolo_model = YOLO(str(self.weights_path))
                self.model_identity = f"yolo-sha256:{digest}"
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
        *,
        diagnostics: Callable[[str, ImageArray, float], None] | None = None,
        generate_visuals: bool = True,
    ) -> HarnessSegmentationResult:
        if image.ndim != 3 or image.shape[2] != 3:
            raise ValueError("Expected a BGR colour image with three channels")

        # 1. Try YOLO segmentation if valid weights are loaded
        yolo_result = self._segment_with_yolo(image)
        if yolo_result is not None:
            return yolo_result

        h, w = image.shape[:2]
        total_pixels = float(h * w)
        scale = min(h, w) / 500.0
        stage_start = perf_counter()
        lightness, lab_a, lab_b = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2LAB))
        hue, saturation, value = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
        lightness = cv2.GaussianBlur(lightness, (3, 3), 0)
        # The perimeter can contain rails, camera margins and background beyond the board.
        rim_y, rim_x = max(1, h // 20), max(1, w // 20)
        light_board = np.median(lightness[rim_y:h-rim_y, rim_x:w-rim_x]) >= 127
        raw_mask, otsu_val = self._foreground(
            lightness, lab_a, lab_b, hue, saturation, value, light_board, scale,
        )
        if diagnostics:
            diagnostics("raw_foreground", raw_mask, stage_start)

        stage_start = perf_counter()
        board_mask = self._suppress_frame(raw_mask, lightness, saturation) if light_board else raw_mask
        if diagnostics:
            diagnostics("background_suppression", board_mask, stage_start)

        stage_start = perf_counter()
        cleaned_mask, removed_text_count, excluded_border_count = self._filter_components(
            board_mask, lightness, light_board, scale,
        )
        if diagnostics:
            diagnostics("component_filter", cleaned_mask, stage_start)

        stage_start = perf_counter()
        refined = self._refine_components(cleaned_mask, scale)
        if diagnostics:
            diagnostics("morphology", refined, stage_start)
        stage_start = perf_counter()
        if self.recover_visible_ridges:
            ridge_signal = lightness if light_board else cv2.bitwise_not(lightness)
            cleaned_mask = self._recover_visible_ridges(refined, ridge_signal, scale)
        else:
            cleaned_mask = refined
        recovered = cv2.subtract(cleaned_mask, refined)
        if diagnostics:
            diagnostics("ridge_recovery", recovered, stage_start)

        # Generate contour, skeleton, and isolated harness from the exact same mask.
        contours, _ = cv2.findContours(cleaned_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contour_image = image.copy() if generate_visuals else None
        if contour_image is not None:
            cv2.drawContours(contour_image, contours, -1, (0, 0, 255), 2, cv2.LINE_AA)

        stage_start = perf_counter()
        raw_skeleton = skeletonize(cleaned_mask > 0).astype(np.uint8) * 255
        if diagnostics:
            diagnostics("raw_skeleton", raw_skeleton, stage_start)
        stage_start = perf_counter()
        skeleton_image = self._prune_skeleton(
            raw_skeleton, cleaned_mask, min_spur_len=max(2, round(self.classical.spur_length * scale)),
            preserve_stable_width=self.recover_visible_ridges,
        )
        if diagnostics:
            diagnostics("pruned_skeleton", skeleton_image, stage_start)

        stage_start = perf_counter()
        compact = self._compact_regions(cleaned_mask, scale)
        if diagnostics:
            diagnostics("compact_components", compact, stage_start)
        occupied_pixels = int(cv2.countNonZero(cleaned_mask))
        occupied_percentage = round(occupied_pixels * 100.0 / total_pixels, 3)

        isolated_harness = None
        if generate_visuals:
            isolated_harness = np.full_like(image, 255)
            isolated_harness[cleaned_mask > 0] = image[cleaned_mask > 0]

        model_status_msg = (
            "CLASSICAL_CV_NO_MODEL" if self.yolo_model is None else "CLASSICAL_CV_NO_MODEL_MASK"
        )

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
            cropped_base_image=image.copy() if generate_visuals else None,
            isolated_harness_image=isolated_harness,
            model_status=model_status_msg,
            compact_components=compact,
            raw_skeleton=raw_skeleton,
            recovered_pixels=recovered,
        )

    @staticmethod
    def _ellipse(width: float, scale: float) -> ImageArray:
        diameter = max(3, round(width * scale) | 1)
        return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (diameter, diameter))

    def _foreground(self, lightness, lab_a, lab_b, hue, saturation, value, light_board, scale):
        broad_kernel = self._ellipse(self.classical.local_background_span, scale)
        ridge_kernel = self._ellipse(self.classical.ridge_span, scale)
        background = lightness
        dark_delta = cv2.subtract(cv2.morphologyEx(background, cv2.MORPH_CLOSE, broad_kernel), lightness)
        bright_delta = cv2.subtract(lightness, cv2.morphologyEx(background, cv2.MORPH_OPEN, broad_kernel))
        local_chroma = np.maximum(
            cv2.absdiff(lab_a, cv2.medianBlur(lab_a, 5)),
            cv2.absdiff(lab_b, cv2.medianBlur(lab_b, 5)),
        )
        if light_board:
            dark_ridge = cv2.morphologyEx(lightness, cv2.MORPH_BLACKHAT, ridge_kernel)
            cores = (dark_delta >= self.classical.body_contrast) & (
                lightness < self.classical.light_board_dark_limit
            ) & ((value < 155) | (saturation < 105))
            fine = (dark_ridge >= self.classical.ridge_contrast) & (dark_delta >= 36) & (value < 170)
            shaded_color = (
                (dark_delta >= 41) & (lightness < 128) & (value < 190) & (saturation > 65)
                & ((hue >= 40) & (hue <= 128))
            )
            chroma_strength = np.maximum(
                cv2.absdiff(lab_a, np.full_like(lab_a, 128)),
                cv2.absdiff(lab_b, np.full_like(lab_b, 128)),
            )
            vivid = ((saturation >= 180) & ((bright_delta >= 22) | (chroma_strength >= 55))).astype(np.uint8)
            _, vivid_labels, vivid_stats, _ = cv2.connectedComponentsWithStats(vivid, connectivity=8)
            elongated = np.zeros(len(vivid_stats), dtype=bool)
            for index, (_, _, width, height, _) in enumerate(vivid_stats[1:], 1):
                elongated[index] = max(width, height) >= max(20 * scale, 4 * min(width, height))
            candidate = cores | (fine & (lightness < 150)) | shaded_color | elongated[vivid_labels]
            contrast = dark_delta
        else:
            candidate = (bright_delta >= 28) | ((saturation >= 100) & (bright_delta >= 14) & (local_chroma >= 8))
            contrast = bright_delta
        otsu, _ = cv2.threshold(contrast, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        return candidate.astype(np.uint8) * 255, otsu

    @staticmethod
    def _suppress_frame(mask, lightness, saturation):
        """Discard an outer camera margin only when a bright board spans the frame."""
        neutral_board = (lightness > 145) & (saturation < 96)
        supported = mask.copy()
        for axis in (0, 1):
            profile = neutral_board.mean(axis=axis)
            indices = np.flatnonzero(profile > 0.55)
            if not len(indices) or indices[-1] - indices[0] < 0.83 * profile.size:
                continue
            first, last = int(indices[0]), int(indices[-1]) + 1
            view = supported.T if axis == 0 else supported
            if first > 0.012 * profile.size:
                view[:first - 1] = 0
            if profile.size - last > 0.012 * profile.size:
                view[last + 1:] = 0
        return supported

    def _filter_components(self, mask, lightness, light_board, scale):
        count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        h, w = mask.shape
        minimum_area = max(3, round(min(h * w * self.minimum_component_area_ratio, 120 * scale**2)))
        retained = np.zeros(count, dtype=bool)
        connectors = []
        excluded_border = 0
        for label, (x, y, width, height, area) in enumerate(stats[1:], 1):
            span, thickness = max(width, height), min(width, height)
            horizontal = width > height and width > w * 0.30 and height <= h * 0.055
            vertical = height > width and height > h * 0.30 and width <= w * 0.065
            if ((horizontal and (y < h * 0.045 or y + height > h * 0.955))
                    or (vertical and (x < w * 0.055 or x + width > w * 0.945))):
                excluded_border += 1
                continue
            if area < minimum_area:
                continue
            fill = area / (width * height)
            if span >= self.classical.minimum_wire_span * scale and (fill < 0.66 or span >= 2.75 * thickness):
                retained[label] = True
                continue
            ys, xs = slice(y, y + height), slice(x, x + width)
            component = labels[ys, xs] == label
            level = np.median(lightness[ys, xs][component])
            if area >= 50 * scale**2 and span >= 11 * scale and (level < 105 if light_board else level > 75):
                connectors.append((label, ys, xs, component, area, thickness))

        distance = cv2.distanceTransform((~retained[labels]).astype(np.uint8), cv2.DIST_L2, 5)
        for label, ys, xs, component, area, thickness in connectors:
            if (distance[ys, xs][component].min() <= self.classical.attachment_distance * scale
                    or (area >= 550 * scale**2 and thickness >= 13 * scale)):
                retained[label] = True
        rejected = count - 1 - excluded_border - np.count_nonzero(retained)
        return retained[labels].astype(np.uint8) * 255, int(rejected), excluded_border

    def _refine_components(self, mask, scale):
        """Repair pinholes and local cuts within components, preserving gaps between them."""
        count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        kernel = self._ellipse(self.closing_kernel_size, scale)
        radius = kernel.shape[0] // 2 * self.closing_iterations + 1
        occupied_elsewhere = cv2.dilate(mask, np.ones((3, 3), np.uint8))
        refined = mask.copy()
        for label in range(1, count):
            x, y, width, height, _ = stats[label]
            ys = slice(max(0, y - radius), y + height + radius)
            xs = slice(max(0, x - radius), x + width + radius)
            local = (labels[ys, xs] == label).astype(np.uint8) * 255
            close = cv2.morphologyEx(local, cv2.MORPH_CLOSE, kernel, iterations=self.closing_iterations)
            local_border = cv2.dilate(local, np.ones((3, 3), np.uint8))
            other = cv2.dilate(cv2.bitwise_and(refined[ys, xs], cv2.bitwise_not(local)), np.ones((3, 3), np.uint8))
            protect = (occupied_elsewhere[ys, xs] == 0) | (local_border > 0)
            refined[ys, xs][(close > 0) & (other == 0) & protect] = 255
        return self._fill_small_holes(refined, max_hole_area=max(1, round(self.classical.maximum_pinhole_area * scale**2)))

    def _recover_visible_ridges(self, mask: ImageArray, lightness: ImageArray, scale: float) -> ImageArray:
        """Admit only contiguous, image-supported pixels between compatible ridge ends."""
        raw = skeletonize(mask > 0)
        if not raw.any():
            return mask
        degree = cv2.filter2D(raw.astype(np.uint8), cv2.CV_16S, self._NEIGHBOR_KERNEL)
        distance = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
        h, w = mask.shape
        endpoints = []
        tangents = []
        settings = self.classical
        for y, x in np.argwhere(raw & (degree == 1) & (distance <= max(2, 4 * scale))):
            point = (int(x), int(y))
            if min(x, y, w - 1 - x, h - 1 - y) <= 2 * settings.ridge_half_search_width * scale:
                continue
            current = point
            previous = None
            for _ in range(max(4, round(10 * scale))):
                cx, cy = current
                neighbours = [
                    (nx, ny)
                    for ny in range(cy - 1, cy + 2) for nx in range(cx - 1, cx + 2)
                    if (nx, ny) not in (current, previous) and raw[ny, nx]
                    and not (nx != cx and ny != cy and (raw[cy, nx] or raw[ny, cx]))
                ]
                if len(neighbours) != 1:
                    break
                previous, current = current, neighbours[0]
                if min(current[0], current[1], w - 1 - current[0], h - 1 - current[1]) < 1:
                    break
            direction = np.subtract(point, current)
            magnitude = np.linalg.norm(direction)
            if magnitude >= max(3, 4 * scale):
                endpoints.append(point)
                tangents.append(direction / magnitude)

        if len(endpoints) < 2:
            return mask
        points = np.array(endpoints)
        pairs = cKDTree(points).query_pairs(settings.ridge_maximum_gap * scale)
        _, foreground_labels = cv2.connectedComponents(mask, connectivity=8)
        hypotheses = []
        for i, j in sorted(pairs):
            delta = points[j] - points[i]
            gap = np.linalg.norm(delta)
            if gap < settings.ridge_minimum_gap * scale:
                continue
            direction = delta / gap
            if min(tangents[i] @ direction, -tangents[j] @ direction) < settings.ridge_minimum_direction_cosine:
                continue
            trace = self._ridge_trace(lightness, mask, points[i], points[j], scale)
            if trace is not None:
                strength, path = trace
                labels = foreground_labels[path[:, 1], path[:, 0]]
                if np.any((labels != 0) & (labels != labels[0]) & (labels != labels[-1])):
                    continue
                hypotheses.append((strength, i, j, path))

        repaired = mask.copy()
        used = set()
        for _, i, j, path in sorted(hypotheses, key=lambda item: (-item[0], item[1], item[2])):
            if i in used or j in used:
                continue
            # Avoid opening an alternative path where the two ends already touch.
            ys, xs = path[:, 1], path[:, 0]
            newly_observed = mask[ys, xs] == 0
            if not newly_observed.any() or np.any(repaired[ys[newly_observed], xs[newly_observed]]):
                continue
            repaired[ys, xs] = 255
            used.update((i, j))
        return repaired

    def _ridge_trace(self, lightness, mask, first, last, scale):
        delta = last - first
        major = int(np.argmax(np.abs(delta)))
        if delta[major] < 0:
            first, last = last, first
            delta = -delta
        minor = 1 - major
        steps = int(delta[major])
        radius = max(2, round(self.classical.ridge_half_search_width * scale))
        grid = np.broadcast_to(np.linspace(first, last, steps + 1)[:, None, :], (steps + 1, 2 * radius + 1, 2)).copy()
        grid[:, :, minor] += np.arange(-radius, radius + 1)
        grid = np.rint(grid).astype(np.int32)
        h, w = mask.shape
        xx, yy = grid[:, :, 0], grid[:, :, 1]
        valid = (xx >= 0) & (xx < w) & (yy >= 0) & (yy < h)
        xx, yy = np.clip(xx, 0, w - 1), np.clip(yy, 0, h - 1)
        normal = np.array([-delta[1], delta[0]]) / np.linalg.norm(delta)
        core = lightness[yy, xx].astype(np.float32)
        contrast = np.zeros_like(core)
        for offset in self.classical.ridge_flank_offsets:
            ox, oy = normal * max(2, offset * scale)
            side_a = cv2.remap(lightness, (xx + ox).astype(np.float32), (yy + oy).astype(np.float32),
                               cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            side_b = cv2.remap(lightness, (xx - ox).astype(np.float32), (yy - oy).astype(np.float32),
                               cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            contrast = np.maximum(contrast, np.minimum(side_a, side_b) - core)
        known = mask[yy, xx] != 0
        supported = valid & (known | (contrast >= self.classical.ridge_minimum_bilateral_contrast))
        scores = np.full(2 * radius + 1, -np.inf)
        scores[radius] = 0
        parent = np.zeros(core.shape, np.int32)
        columns = np.arange(scores.size)
        # One major-axis pixel per step. Require actual 8-neighbour adjacency.
        for row in range(1, len(grid)):
            major_move = int(grid[row, radius, minor] - grid[row - 1, radius, minor])
            predecessor = columns + major_move + np.array([-1, 0, 1])[:, None]
            inside = (predecessor >= 0) & (predecessor < scores.size)
            candidates = np.where(inside, scores[np.clip(predecessor, 0, scores.size - 1)], -np.inf)
            candidates -= np.array([2, 0, 2])[:, None]
            best = np.argmax(candidates, axis=0)
            parent[row] = predecessor[best, columns]
            scores = np.where(supported[row], candidates[best, columns] + np.minimum(contrast[row], 45), -np.inf)
            if not np.isfinite(scores).any():
                return None
        if not np.isfinite(scores[radius]):
            return None
        selected = np.empty(len(grid), np.int32)
        selected[-1] = radius
        for row in range(len(grid) - 1, 0, -1):
            selected[row - 1] = parent[row, selected[row]]
        rows = np.arange(len(grid))
        additions = ~known[rows, selected]
        if not additions.any():
            return None
        strength = float(np.median(contrast[rows[additions], selected[additions]]))
        return (strength, grid[rows, selected]) if strength >= self.classical.ridge_median_bilateral_contrast else None

    def _compact_regions(self, mask: ImageArray, scale: float) -> ImageArray:
        """Propose wide, compact bodies. Their physical type remains unclassified."""
        distance = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
        core_radius = max(2, self.classical.compact_core_radius * scale)
        cores = (distance >= core_radius).astype(np.uint8)
        count, labels, stats, _ = cv2.connectedComponentsWithStats(cores, connectivity=8)
        keep = np.zeros(count, dtype=bool)
        for label, (_, _, width, height, area) in enumerate(stats[1:], 1):
            keep[label] = (
                area >= max(4, self.classical.compact_core_min_area * scale**2)
                and max(width, height) <= self.classical.compact_core_max_span * scale
                and max(width, height) <= 3 * min(width, height)
            )
        candidates = keep[labels].astype(np.uint8)
        kernel = self._ellipse(self.classical.compact_core_radius * 1.5, scale)
        return cv2.bitwise_and(cv2.dilate(candidates, kernel) * 255, mask)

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
        preserve_stable_width: bool = False,
    ) -> ImageArray:
        """Prune short noise/corner spurs using local mask thickness without removing real branches."""
        sk = (skeleton > 0).astype(np.uint8)
        if cv2.countNonZero(sk) == 0:
            return np.zeros_like(skeleton)

        dt = cv2.distanceTransform((mask > 0).astype(np.uint8), cv2.DIST_L2, 5)
        h, w = sk.shape

        for _ in range(2):
            deg = cv2.filter2D(sk, cv2.CV_16S, cls._NEIGHBOR_KERNEL, borderType=cv2.BORDER_CONSTANT) * sk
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

                while arc_len <= max(2 * min_spur_len, 2 * float(dt[ey, ex])):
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

                tapered = float(dt[ey, ex]) < 0.72 * junction_r
                if (hit_junction and arc_len <= max(float(min_spur_len), 1.25 * junction_r)
                        and (tapered or not preserve_stable_width)):
                    to_remove.extend(path)

            if not to_remove:
                break
            for py, px in to_remove:
                sk[py, px] = 0

        return sk * 255

harness_segmentation_service = HarnessSegmentationService()
