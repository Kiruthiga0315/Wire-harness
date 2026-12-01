"""Legacy file adapter for isolated fixtures. Files alone cannot authenticate a capture."""

import numpy as np
from pydantic import Field

from app.services.rules.schemas import Observation, OperatorInput
from app.services.rules.specification import Record


class AcquisitionRecord(Record):
    image_hash: str
    reference_revision: str
    calibration_record: str = Field(min_length=1)
    pixels_per_mm: float = Field(gt=0)
    inspection_procedure: str = Field(min_length=1)
    coverage_verified: bool
    operator_verification: str | None = None
    operator: OperatorInput | None = None
    observations: dict[str, Observation] = Field(default_factory=dict)
    # Validated identification of component endpoints on this specific frame.
    graph_node_by_component: dict[str, str] = Field(default_factory=dict)
    measurement_uncertainty_mm: float | None = Field(default=None, ge=0)


def apply_acquisition(context, directory, submitted_operator=None):
    path = directory / f"{context.image_hash}.json"
    if not path.exists():
        return
    record = AcquisitionRecord.model_validate_json(path.read_bytes())
    if (
        record.image_hash != context.image_hash
        or record.reference_revision != context.reference_revision
    ):
        raise ValueError(
            "Station evidence belongs to a different image or configuration"
        )
    if not context.reference_verified or not record.coverage_verified:
        raise ValueError("Reference identity or acquisition coverage is unresolved")
    if submitted_operator is not None and record.operator != submitted_operator:
        raise ValueError(
            "Submitted operator inputs differ from the approved acquisition record"
        )
    vision = context.vision
    if (
        not vision.image_quality.passed
        or vision.alignment_confidence < 0.85
        or not vision.graph_nodes
    ):
        raise ValueError("Acquisition gates require recapture")
    vision.calibrated = True
    vision.pixels_per_mm = record.pixels_per_mm
    vision.calibration_provenance = "verified_physical"
    vision.features["station_procedure"] = record.inspection_procedure
    vision.features["calibration_record"] = record.calibration_record
    context.acquisition_verified = True
    context.operator_verified = bool(record.operator_verification and record.operator)
    if record.operator:
        context.operator = record.operator
    context.observations.update(record.observations)
    nodes = {n["id"]: n for n in vision.graph_nodes}
    for d in context.specification.dimensions:
        key = f"MSIL-TOL-{d.checkpoint_id}"
        start = record.graph_node_by_component.get(d.start_component)
        end = record.graph_node_by_component.get(d.end_component)
        if (
            key in context.observations
            or start not in nodes
            or end not in nodes
            or start == end
        ):
            continue
        if d.geometry == "straight":
            pixels = np.hypot(
                nodes[start]["x"] - nodes[end]["x"], nodes[start]["y"] - nodes[end]["y"]
            )
        elif d.geometry == "centreline":
            branches = [
                b
                for b in vision.graph_branches
                if {b["source_node_id"], b["target_node_id"]} == {start, end}
            ]
            if len(branches) != 1:
                continue
            pixels = branches[0]["path_length_pixels"]
        else:
            continue
        context.observations[key] = Observation(
            state="confirmed",
            source="calibrated_path",
            geometry=d.geometry,
            reference=record.inspection_procedure,
            uncertainty_mm=record.measurement_uncertainty_mm,
            value=pixels / record.pixels_per_mm,
        )
