"""Reproduce native-resolution evidence from the two allowed HarnessVision captures.

From the repository root: PYTHONPATH=backend python3 scripts/capture_cv_phase3.py OUTPUT
The source and comparison archive are read-only. All generated rasters go to OUTPUT.
"""

import argparse
import base64
import csv
import hashlib
import json
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from zipfile import ZipFile

import cv2
import numpy as np

from app.services import feature_extraction_service as features
from app.services.golden_inspection_service import GoldenInspectionService
from app.services.harness_graph_service import HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService
from app.services.image_preprocessing_service import ImagePreprocessingService


CASES = {
    "sample": Path("data/test_images/harness_sample_01.jpeg"),
    "board": Path("images_001/001/001_01_board_crop.png"),
}
ARCHIVE = Path("docs/phase-2-validation/full-resolution.zip")
STAGES = (
    "raw_foreground", "background_suppression", "component_filter", "morphology",
    "final_mask", "raw_skeleton", "pruned_skeleton", "graph_computational_skeleton",
)
VIEWS = (
    "isolated_harness", "binary_mask", "contour_visualization", "skeleton_visualization",
    "endpoints_junctions_visualization", "branch_paths_visualization",
)
# Source-image witness corridor for the visibly fragmented diagonal. These
# coordinates are used solely for offline regression evidence.
DIAGONAL = (1330, 347, 1453, 260)
CONTROL_POINTS = (
    ("rail upper-right bolt", (232, 67), (236, 94)),
    ("upper-left inspection label centre", (235, 147), (237, 168)),
    ("lower-left yellow label centre", (55, 522), (86, 450)),
    ("upper-right board pin head", (1390, 75), (1138, 90)),
    ("lower-right yellow ruler left tip", (1604, 442), (1354, 403)),
)


def archived(bundle, release, case, stage):
    data = bundle.read(f"{release}/{case}/{stage}.png")
    flag = cv2.IMREAD_COLOR if stage == "original" or stage == "preprocessed" else cv2.IMREAD_UNCHANGED
    image = cv2.imdecode(np.frombuffer(data, np.uint8), flag)
    if image is None:
        raise ValueError(f"Cannot decode archive raster {release}/{case}/{stage}")
    return image


def write_png(path, image):
    if not cv2.imwrite(str(path), image):
        raise OSError(f"Could not write {path}")


def components(mask):
    _, _, stats, _ = cv2.connectedComponentsWithStats((mask > 0).astype(np.uint8), connectivity=8)
    return sorted(stats[1:, cv2.CC_STAT_AREA].tolist(), reverse=True)


def difference(source, before, after):
    retained = (before > 0) & (after > 0)
    removed = (before > 0) & (after == 0)
    added = (before == 0) & (after > 0)
    overlay = (source.astype(np.float32) * 0.55 + 32).astype(np.uint8)
    overlay[retained] = (225, 175, 40)
    overlay[removed] = (35, 50, 245)
    overlay[added] = (35, 230, 80)
    return overlay, retained, removed, added


def capture(image, revised):
    rasters = {}
    profile = {}

    class Segmentation(HarnessSegmentationService):
        def segment(self, image, **kwargs):
            def record(name, raster, start):
                profile[name] = round((perf_counter() - start) * 1000, 2)
                rasters[name] = raster

            start = perf_counter()
            result = super().segment(image, diagnostics=record, **kwargs)
            profile["segmentation_total"] = round((perf_counter() - start) * 1000, 2)
            rasters["final_mask"] = result.binary_mask
            return result

    class Preprocessing(ImagePreprocessingService):
        def preprocess(self, image, **kwargs):
            start = perf_counter()
            result = super().preprocess(image, **kwargs)
            profile["preprocessing"] = round((perf_counter() - start) * 1000, 2)
            rasters["preprocessed"] = result.preprocessed_image
            return result

    class Graph(HarnessGraphService):
        def analyse(self, mask, **kwargs):
            start = perf_counter()
            self.result = super().analyse(mask, component_aware=revised, **kwargs)
            profile["graph_construction"] = round((perf_counter() - start) * 1000, 2)
            rasters["graph_computational_skeleton"] = self.result.skeleton_image
            return self.result

    graph = Graph()
    service = features.FeatureExtractionService(
        segmentation_service=Segmentation(recover_visible_ridges=revised),
        graph_service=graph, preprocessing_service=Preprocessing(),
    )
    real_encoder = features._encode_image_base64
    encode_ms = 0.0

    def record_encode(image, **kwargs):
        nonlocal encode_ms
        start = perf_counter()
        result = real_encoder(image, **kwargs)
        encode_ms += (perf_counter() - start) * 1000
        return result

    with patch.object(features, "_encode_image_base64", record_encode):
        result = service.extract_features(image)
    profile["overlay_encoding"] = round(encode_ms, 2)
    profile["total"] = result.processing_time_ms
    return result, graph.result, rasters, profile


def graph_data(graph, features):
    crossings = {node.id for node in features.skeleton_features.junction_candidates if node.is_simple_crossing}
    return {
        "connected_components": graph.connected_components,
        "unresolved_segments": graph.unresolved_segment_count,
        "nodes": [
            {"id": node.node_id, "x": node.point.x, "y": node.point.y,
             "type": "VISUAL_CROSSING" if node.node_id in crossings else node.node_type,
             "component": node.capture_component}
            for node in graph.nodes
        ],
        "branches": [
            {"id": item.branch_id, "start": item.source_node_id, "end": item.target_node_id, "pixels": item.path_length_pixels}
            for item in graph.branches
        ],
    }


def diagnostic_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def registration_comparison(output, source_images, masks):
    service = GoldenInspectionService()
    reference, jpeg = source_images["board"], source_images["sample"]
    result = service.register_images(
        reference, jpeg, (reference.shape[1], reference.shape[0]),
        reference_mask=masks["board"], workpiece_mask=masks["sample"],
    )
    identical = service.register_images(reference, reference, (reference.shape[1], reference.shape[0]))

    # Replay the former global ORB matching policy for a diagnostic comparison.
    detector = cv2.ORB_create(500)
    points_a, descriptors_a = detector.detectAndCompute(reference, None)
    points_b, descriptors_b = detector.detectAndCompute(jpeg, None)
    pairs = sorted(cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(descriptors_a, descriptors_b),
                   key=lambda match: match.distance)[:40]
    source = np.float32([points_a[match.queryIdx].pt for match in pairs])
    target = np.float32([points_b[match.trainIdx].pt for match in pairs])
    matrix, flags = cv2.findHomography(source, target, cv2.RANSAC, 5.0)
    legacy = {"matches": len(pairs), "fit_inliers": int(np.count_nonzero(flags)) if flags is not None else 0}
    if matrix is not None and flags is not None and np.isfinite(matrix).all():
        delta = cv2.perspectiveTransform(source[:, None, :], matrix)[:, 0] - target
        legacy["fit_median_error_px"] = float(np.median(np.linalg.norm(delta[flags.ravel() > 0], axis=1)))

    height = max(reference.shape[0], jpeg.shape[0])
    width = reference.shape[1]
    pair_view = np.full((height, width + jpeg.shape[1], 3), 255, np.uint8)
    pair_view[:reference.shape[0], :width] = reference
    pair_view[:jpeg.shape[0], width:] = jpeg
    for attempt in result.attempts:
        image = pair_view.copy()
        for match in attempt.get("matches", []):
            left = tuple(np.rint(match["reference"]).astype(int))
            right = tuple(np.rint(match["workpiece"]).astype(int) + [width, 0])
            color = ((40, 210, 240) if match["held_out"] else (50, 230, 80)) if match["supported"] else (50, 80, 230)
            cv2.line(image, left, right, color, 1, cv2.LINE_AA)
            cv2.circle(image, left, 4, color, -1)
            cv2.circle(image, right, 4, color, -1)
        put_label(image, attempt["method"] + "    Fit inlier green  /  Held-out inlier yellow  /  Rejected red")
        write_png(output / f'{attempt["method"]}-matches.png', image)

    controls = pair_view.copy()
    locations = [(name, np.float32(source), np.float32(target)) for name, source, target in CONTROL_POINTS]
    control_rows = []
    best = next((item for item in result.attempts[::-1] if "candidate_matrix" in item), None)
    for index, (name, start, observed) in enumerate(locations, 1):
        left = tuple(start.astype(int))
        right = tuple(observed.astype(int) + [width, 0])
        for point in (left, right):
            cv2.circle(controls, point, 7, (25, 30, 240), 2)
            cv2.putText(controls, str(index), (point[0] + 10, point[1] - 8), 0, .65, (25, 30, 240), 2)
        projected = None
        if best:
            projected = cv2.perspectiveTransform(start.reshape(1, 1, 2), np.array(best["candidate_matrix"]))[0, 0]
            candidate = tuple(np.rint(projected).astype(int) + [width, 0])
            cv2.line(controls, right, candidate, (255, 75, 20), 2, cv2.LINE_AA)
            cv2.circle(controls, candidate, 7, (255, 75, 20), 2)
        control_rows.append({
            "id": index, "analyst_landmark": name, "reference": start.tolist(), "observed_jpeg": observed.tolist(),
            "candidate_projection": projected.tolist() if projected is not None else None,
            "difference_px": round(float(np.linalg.norm(projected - observed)), 2) if projected is not None else None,
        })
    put_label(controls, "Analyst visual controls (approximate)  /  Blue is the rejected candidate prediction")
    write_png(output / "analyst-controls.png", controls)
    report = {
        "legacy_unmasked_orb": legacy,
        "jpeg_against_board": {"accepted": result.matrix is not None, **result.summary(), "attempts": result.attempts},
        "board_against_identical_reference": {"accepted": identical.matrix is not None, **identical.summary()},
        "analyst_controls_are_independently_reviewed": False,
        "analyst_controls": control_rows,
    }
    (output / "registration.json").write_text(json.dumps(report, indent=2, allow_nan=False))


def put_label(image, label):
    cv2.rectangle(image, (0, 0), (image.shape[1], 27), (245, 245, 245), -1)
    cv2.putText(image, label, (12, 19), cv2.FONT_HERSHEY_SIMPLEX, .53, (15, 15, 15), 1, cv2.LINE_AA)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    stages, timing, summaries = [], [], []
    images, masks = {}, {}
    with ZipFile(ARCHIVE) as bundle:
        for case, path in CASES.items():
            output = args.output / case
            output.mkdir(exist_ok=True)
            image = cv2.imread(str(path))
            assert np.array_equal(image, archived(bundle, "revised", case, "original"))
            images[case] = image
            write_png(output / "original.png", image)
            before, old_graph, old_rasters, old_times = capture(image, revised=False)
            after, graph, rasters, times = capture(image, revised=True)
            masks[case] = rasters["final_mask"]
            original = archived(bundle, "baseline", case, "final_mask")
            reference = archived(bundle, "revised", case, "final_mask")
            old_computation = archived(bundle, "revised", case, "graph_computational_skeleton")
            assert np.array_equal(reference, old_rasters["final_mask"])
            for version, profile in (("phase2_replay", old_times), ("phase3", times)):
                timing.extend({"image": case, "version": version, "stage": stage, "ms": ms} for stage, ms in profile.items())
            for release, result, model in (("phase2_replay", before, old_graph), ("phase3", after, graph)):
                graph_values = graph_data(model, result)
                graph_values["image_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                (output / f"{release}-graph.json").write_text(json.dumps(graph_values, indent=2))
                sk = result.skeleton_features
                summaries.append({
                    "image": case, "version": release, "endpoint_candidates": len(sk.endpoint_candidates),
                    "junction_candidates": len(sk.junction_candidates), "branch_paths": len(sk.branches),
                    "compact_nodes": sum(node.node_type == "COMPONENT_CANDIDATE" for node in model.nodes),
                    "mask_components": len(components(reference if release == "phase2_replay" else masks[case])),
                    "skeleton_components": model.connected_components, "skeleton_pixels": sk.skeleton_pixel_count,
                    "unresolved_segments": model.unresolved_segment_count, "state": result.processing_state,
                })
            for stage in STAGES:
                old = archived(bundle, "revised", case, stage)
                new = rasters[stage]
                overlay, kept, lost, gained = difference(image, old, new)
                write_png(output / f"delta-{stage}.png", overlay)
                write_png(output / f"phase3-{stage}.png", new)
                areas_a, areas_b = components(old), components(new)
                stages.append({
                    "image": case, "comparison": "phase2_to_phase3", "stage": stage, "retained": int(kept.sum()),
                    "removed": int(lost.sum()), "added": int(gained.sum()),
                    "components_before": len(areas_a), "components_after": len(areas_b),
                    "areas_before": "|".join(map(str, areas_a)), "areas_after": "|".join(map(str, areas_b)),
                })
            for stage, historical_stage in (
                ("raw_foreground", "raw_foreground"), ("component_filter", "component_filter"),
                ("morphology", "morphology_before_filter"), ("final_mask", "final_mask"),
                ("raw_skeleton", "segmentation_raw_skeleton"), ("pruned_skeleton", "segmentation_pruned_skeleton"),
                ("graph_raw_skeleton", "graph_raw_skeleton"),
                ("graph_computational_skeleton", "graph_computational_skeleton"),
            ):
                old = archived(bundle, "baseline", case, historical_stage)
                new = archived(bundle, "revised", case, stage)
                overlay, kept, lost, gained = difference(image, old, new)
                write_png(output / f"historical-delta-{stage}.png", overlay)
                areas_a, areas_b = components(old), components(new)
                stages.append({
                    "image": case, "comparison": "phase1_to_phase2", "stage": stage, "retained": int(kept.sum()),
                    "removed": int(lost.sum()), "added": int(gained.sum()),
                    "components_before": len(areas_a), "components_after": len(areas_b),
                    "areas_before": "|".join(map(str, areas_a)), "areas_after": "|".join(map(str, areas_b)),
                })
            _, kept, lost, gained = difference(image, reference, masks[case])
            for label, raster in (("retained", kept), ("removed", lost), ("introduced", gained)):
                write_png(output / f"final-{label}.png", raster.astype(np.uint8) * 255)
            for version, mask in (("phase1", original), ("phase2", reference)):
                skel = archived(bundle, "baseline", case, "graph_computational_skeleton") if version == "phase1" else old_computation
                width = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
                thin_loss = (width <= 3.2) & (skel > 0) & (masks[case] == 0)
                write_png(output / f"{version}-thin-loss-candidates.png", thin_loss.astype(np.uint8) * 255)
            for stage in ("compact_components", "ridge_recovery", "preprocessed"):
                write_png(output / f"phase3-{stage}.png", rasters[stage])
            for field in VIEWS:
                value = getattr(after.visualizations, field)
                current = cv2.imdecode(np.frombuffer(base64.b64decode(value.split(",", 1)[1]), np.uint8), cv2.IMREAD_UNCHANGED)
                previous = archived(bundle, "revised", case, field)
                write_png(output / f"phase3-{field}.png", current)
                write_png(output / f"comparison-{field}.png", cv2.hconcat([previous, current]))
            if case == "board":
                x0, y0, x1, y1 = DIAGONAL
                yy, xx = np.mgrid[:image.shape[0], :image.shape[1]]
                corridor = ((1340 <= xx) & (xx <= 1440)
                            & (np.abs(yy - (y0 + (xx-x0) * (y1-y0)/(x1-x0))) <= 6))
                diagonal = []
                for version, layer in (("phase2", old_rasters), ("phase3", rasters)):
                    for stage in (*STAGES, "ridge_recovery"):
                        diagonal.append({"version": version, "stage": stage,
                                         "foreground_in_witness_corridor": int(np.count_nonzero(layer[stage][corridor]))})
                diagnostic_csv(output / "diagonal-stages.csv", diagonal)
                comparison_stages = [
                    ("Source image", image), ("P2 raw foreground", old_rasters["raw_foreground"]),
                    ("P2 component filter", old_rasters["component_filter"]),
                    ("P3 recovered pixels", rasters["ridge_recovery"]),
                    ("P3 final mask", rasters["final_mask"]),
                    ("P3 computational skeleton", rasters["pruned_skeleton"]),
                ]
                panels = []
                for label, raster in comparison_stages:
                    crop = raster[210:400, 1270:1510]
                    if crop.ndim == 2:
                        crop = cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR)
                    crop = cv2.copyMakeBorder(crop, 27, 0, 0, 0, cv2.BORDER_CONSTANT, value=(240, 240, 240))
                    put_label(crop, label)
                    panels.append(crop)
                write_png(output / "diagonal-stage-strip.png", cv2.vconcat([
                    cv2.hconcat(panels[:3]), cv2.hconcat(panels[3:]),
                ]))
    diagnostic_csv(args.output / "stage-differences.csv", stages)
    diagnostic_csv(args.output / "profile.csv", timing)
    diagnostic_csv(args.output / "topology-summary.csv", summaries)
    registration_comparison(args.output, images, masks)


if __name__ == "__main__":
    main()
