"""Score predictions against approved, source-bound HarnessVision labels."""

import argparse
from collections import Counter
from itertools import combinations
import json
from pathlib import Path

import cv2
import numpy as np
from scipy.optimize import linear_sum_assignment


NODE_TYPES = {
    "endpoints": "END_TERMINAL",
    "junction_candidates": "JUNCTION",
    "component_candidates": "COMPONENT_CANDIDATE",
    "visual_crossings": "VISUAL_CROSSING",
}


def read_mask(path):
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError(f"Mask unavailable: {path}")
    return image


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def score_masks(labels, predicted, thin):
    if labels.shape != predicted.shape or not np.isin(predicted, (0, 255)).all():
        raise ValueError("Prediction must be a same-frame 0/255 raster")
    if not np.isin(labels, (0, 128, 255)).all() or not np.any(labels == 0) or not np.any(labels == 255):
        raise ValueError("Reviewed labels must contain definite foreground and definite background")
    foreground = labels == 255
    background = labels == 0
    prediction = predicted == 255
    true_positive = int(np.count_nonzero(foreground & prediction))
    true_negative = int(np.count_nonzero(background & ~prediction))
    false_positive = int(np.count_nonzero(background & prediction))
    false_negative = int(np.count_nonzero(foreground & ~prediction))
    thin_recall = None
    if thin is not None:
        if thin.shape != labels.shape or not np.isin(thin, (0, 255)).all() or np.any((thin > 0) & ~foreground):
            raise ValueError("The thin-wire mask must be a same-frame 0/255 subset of reviewed foreground")
        if not thin.any():
            raise ValueError("The supplied thin-wire mask has no reviewed thin-wire pixels")
        thin_recall = float(np.mean(prediction[thin > 0]))
    return {
        "iou": ratio(true_positive, true_positive + false_positive + false_negative),
        "dice": ratio(2 * true_positive, 2 * true_positive + false_positive + false_negative),
        "foreground_precision": ratio(true_positive, true_positive + false_positive),
        "foreground_recall": ratio(true_positive, true_positive + false_negative),
        "background_false_positive_rate": ratio(false_positive, false_positive + true_negative),
        "thin_wire_recall": thin_recall,
        "ignored_pixels": int(np.count_nonzero(labels == 128)),
        "tp": true_positive, "fp": false_positive, "fn": false_negative, "tn": true_negative,
    }


def score_graph(labels, annotation, prediction, tolerance_px):
    height, width = labels.shape
    expected_nodes = {}
    candidates = {}
    all_predicted = {node["id"] for node in prediction["nodes"]}
    if len(all_predicted) != len(prediction["nodes"]):
        raise ValueError("Duplicate prediction node IDs")
    for node in prediction["nodes"]:
        x, y = node["x"], node["y"]
        if not 0 <= x < width or not 0 <= y < height:
            raise ValueError(f"Prediction node outside the frame: {node['id']}")
        if labels[y, x] != 128:
            candidates[node["id"]] = node

    for collection, kind in NODE_TYPES.items():
        for node in annotation[collection]:
            if node["id"] in expected_nodes:
                raise ValueError(f"Duplicate reviewed node: {node['id']}")
            x, y = node["x"], node["y"]
            if not 0 <= x < width or not 0 <= y < height or labels[y, x] == 128:
                raise ValueError(f"Reviewed node outside the scored region: {node['id']}")
            expected_nodes[node["id"]] = {**node, "type": kind}
    if not expected_nodes:
        raise ValueError("Topology needs manually reviewed node locations")

    node_scores = {}
    correspondence = {}
    for kind in NODE_TYPES.values():
        known = [node for node in expected_nodes.values() if node["type"] == kind]
        detected = [node for node in candidates.values() if node["type"] == kind]
        distances = []
        if known and detected:
            actual = np.array([[node["x"], node["y"]] for node in detected])
            expected = np.array([[node["x"], node["y"]] for node in known])
            costs = np.linalg.norm(expected[:, None, :] - actual[None, :, :], axis=2)
            penalty = tolerance_px * (len(known) + len(detected) + 1)
            left, right = linear_sum_assignment(np.where(costs <= tolerance_px, costs, penalty))
            for i, j in zip(left, right):
                if costs[i, j] <= tolerance_px:
                    correspondence[detected[j]["id"]] = known[i]["id"]
                    distances.append(float(costs[i, j]))
        node_scores[kind] = {
            "matched": len(distances), "missed": len(known) - len(distances),
            "false": len(detected) - len(distances),
            "median_localization_error_px": float(np.median(distances)) if distances else None,
        }

    expected_edges = Counter()
    for edge in annotation["branch_connections"]:
        ends = (edge["start"], edge["end"])
        if any(node not in expected_nodes for node in ends) or ends[0] == ends[1]:
            raise ValueError("Each reviewed branch must name two reviewed node IDs")
        expected_edges[tuple(sorted(ends))] += 1

    predicted_edges = Counter()
    unmapped_edges = 0
    for branch in prediction["branches"]:
        ends = (branch["start"], branch["end"])
        if any(node not in all_predicted for node in ends):
            raise ValueError("Prediction branch references an unknown node")
        if any(node not in candidates for node in ends):
            continue
        if any(node not in correspondence for node in ends):
            unmapped_edges += 1
        else:
            corresponding = tuple(sorted(correspondence[node] for node in ends))
            predicted_edges[corresponding] += 1

    def membership(edges):
        roots = {node: node for node in expected_nodes}

        def root(node):
            while roots[node] != node:
                node = roots[node]
            return node

        for start, end in edges:
            # Optical crossings do not permit an inferred through-connection.
            if "VISUAL_CROSSING" not in (expected_nodes[start]["type"], expected_nodes[end]["type"]):
                roots[root(start)] = root(end)
        return {node: root(node) for node in roots}

    correct, total = 0, 0
    known_membership = membership(expected_edges)
    actual_membership = membership(predicted_edges)
    matched = set(correspondence.values())
    comparable_nodes = [node for node in expected_nodes if expected_nodes[node]["type"] != "VISUAL_CROSSING"]
    for start, end in combinations(comparable_nodes, 2):
        total += 1
        correct += int(start in matched and end in matched and
                       (known_membership[start] == known_membership[end]) ==
                       (actual_membership[start] == actual_membership[end]))
    return {
        "nodes": node_scores, "matched_branches": sum((expected_edges & predicted_edges).values()),
        "missed_branches": sum((expected_edges - predicted_edges).values()),
        "false_branches": sum((predicted_edges - expected_edges).values()) + unmapped_edges,
        "visual_connectivity_accuracy": ratio(correct, total), "connectivity_pairs": total,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", type=Path)
    parser.add_argument("foreground", type=Path)
    parser.add_argument("predicted_mask", type=Path)
    parser.add_argument("predicted_graph", type=Path)
    parser.add_argument("--thin-wire-mask", type=Path)
    parser.add_argument("--node-tolerance-px", type=float, required=True)
    args = parser.parse_args()
    annotation = json.loads(args.labels.read_text())
    prediction = json.loads(args.predicted_graph.read_text())
    if annotation.get("status") != "REVIEWED" or not annotation.get("reviewer") or not annotation.get("review_date"):
        parser.error("Annotation is unreviewed. Blank or draft labels cannot be scored.")
    if not 0 < args.node_tolerance_px < float("inf"):
        parser.error("Node localization tolerance must be finite and positive.")
    if not annotation.get("image_sha256") or annotation["image_sha256"] != prediction.get("image_sha256"):
        parser.error("Annotation and prediction must refer to the same source image.")
    try:
        labels = read_mask(args.foreground)
        if labels.shape != (annotation.get("image_height"), annotation.get("image_width")):
            raise ValueError("Annotation dimensions do not match the foreground raster")
        thin = read_mask(args.thin_wire_mask) if args.thin_wire_mask else None
        print(json.dumps({
            "reviewer": annotation["reviewer"], "image_sha256": annotation["image_sha256"],
            "segmentation": score_masks(labels, read_mask(args.predicted_mask), thin),
            "topology": score_graph(labels, annotation, prediction, args.node_tolerance_px),
        }, indent=2, allow_nan=False))
    except (ValueError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
