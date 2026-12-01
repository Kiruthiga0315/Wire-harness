from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.services.rules.schemas import InspectionContext, RuleResult
from app.services.rules.validation import (
    DIMENSION_SOURCES, physical_calibration, qualified_observation,
    uncertainty_bounds, valid_number,
)
from app.services.rules.specification import Dimension, FactorySpecification

CATEGORIES = ("main_trunk", "branch_wire", "single_wire", "clamp_to_clamp")
CHART = "Tolerance Chart for MSIL"


@dataclass
class Limits:
    measurement_category: str | None = None
    nominal_mm: float | None = None
    positive_tolerance_mm: float | None = None
    negative_tolerance_mm: float | None = None
    lower_limit_mm: float | None = None
    upper_limit_mm: float | None = None
    tolerance_source: str = CHART
    source_revision: str | None = None
    issue: str | None = None


def resolve_tolerance(
    subject,
    nominal_mm,
    pack,
    dimension: Dimension | None = None,
    specification: FactorySpecification | None = None,
) -> Limits:
    normalized = str(subject).strip().lower().replace("-", " to ").replace("_", " ")
    mapping = {
        key.lower().replace("-", " to "): value
        for key, value in pack["subject_column_mapping"].items()
    }
    category = (
        subject
        if subject in CATEGORIES
        else mapping.get(normalized, normalized.replace(" ", "_"))
    )
    limits = Limits(measurement_category=category if category in CATEGORIES else None)
    if not valid_number(nominal_mm) or nominal_mm <= 0:
        limits.issue = "Missing or invalid nominal engineering dimension"
        return limits
    limits.nominal_mm = nominal_mm
    if category not in CATEGORIES:
        limits.issue = "Unknown measurement subject"
        return limits
    override = dimension.override if dimension else None
    if override:
        if not (
            specification
            and specification.approved
            and override.approved
            and override.part_no == specification.part_no
            and override.drawing_revision == specification.drawing_revision
            and override.checkpoint_id == dimension.checkpoint_id
            and override.nominal_mm == nominal_mm
        ):
            limits.issue = (
                "Drawing override requires approval and matching applicability"
            )
            return limits
        pos, neg = override.positive_mm, override.negative_mm
        limits.tolerance_source, limits.source_revision = (
            override.source,
            override.drawing_revision,
        )
    else:
        for row in pack["nominal_classes"]:
            if "above_nominal_mm" in row:
                matches = nominal_mm > row["above_nominal_mm"]
            else:
                matches = (
                    row.get("min_nominal_mm", 0) <= nominal_mm <= row["max_nominal_mm"]
                )
            if matches:
                pos, neg = row[category]["tol_pos"], row[category]["tol_neg"]
                break
        else:
            limits.issue = "Fractional nominal between chart bands requires engineering confirmation"
            return limits
        if not all(valid_number(x) and x >= 0 for x in (pos, neg)):
            limits.issue = "Tolerance unspecified for this category and nominal"
            return limits
    if not all(valid_number(x) and x >= 0 for x in (pos, neg)):
        limits.issue = "Invalid tolerance magnitude"
        return limits
    low, high = nominal_mm - neg, nominal_mm + pos
    if not (valid_number(low) and valid_number(high) and low <= high):
        limits.issue = "Unrepresentable tolerance bounds"
        return limits
    limits.positive_tolerance_mm, limits.negative_tolerance_mm = pos, neg
    limits.lower_limit_mm, limits.upper_limit_mm = low, high
    return limits


def get_tolerance_for_nominal(
    nominal_mm, subject, pack_data, checkpoint_id=None, variant=None
):
    limits = resolve_tolerance(subject, nominal_mm, pack_data)
    return (
        limits.positive_tolerance_mm,
        limits.negative_tolerance_mm,
        limits.tolerance_source,
    )


def evaluate_dimension(context, pack, dimension):
    cid = dimension.checkpoint_id
    limits = resolve_tolerance(
        dimension.subject, dimension.nominal_mm, pack, dimension, context.specification
    )
    obs = context.observations.get(f"MSIL-TOL-{cid}")
    actual = obs.value if obs and valid_number(obs.value) and obs.value >= 0 else None
    uncertainty = obs.uncertainty_mm if obs else None
    policy = dimension.wi79_policy if dimension.wi79_approval else "unresolved"
    low, high = limits.lower_limit_mm, limits.upper_limit_mm
    effective_low = low
    constraint = None
    if limits.measurement_category == "clamp_to_clamp":
        constraint = f"WI79 rev 08: {policy}"
        if policy == "no_negative" and low is not None:
            effective_low = dimension.nominal_mm
    general = resolve_tolerance(dimension.subject, dimension.nominal_mm, pack) if dimension.override else limits
    general_numeric = None
    if general.lower_limit_mm is not None and actual is not None:
        general_numeric = general.lower_limit_mm <= actual <= general.upper_limit_mm
    numeric = None if low is None or actual is None else low <= actual <= high
    calibrated = physical_calibration(context.vision)
    interval = uncertainty_bounds(actual, uncertainty) if actual is not None else None
    deviation = (
        actual - limits.nominal_mm
        if actual is not None and limits.nominal_mm is not None else None
    )
    spec = context.specification
    if limits.issue:
        status, reason = "REVIEW", limits.issue
    elif not (
        spec
        and spec.approved
        and spec.part_no == context.part_no
        and spec.variant == context.variant
        and dimension.source
        and dimension.confirmed
        and dimension.geometry
        and dimension.start_component
        and dimension.end_component
        and dimension.start_component != dimension.end_component
    ):
        status, reason = (
            "REVIEW",
            "Engineering dimension, applicability or measurement geometry requires confirmation",
        )
    elif not calibrated:
        status, reason = (
            "REVIEW",
            f"Physical calibration unverified ({context.vision.calibration_provenance})",
        )
    elif (
        not context.reference_verified
        or not context.acquisition_verified
        or context.acquisition_issue
        or not context.vision.image_quality.passed
        or not valid_number(context.vision.alignment_confidence)
        or not 0.85 <= context.vision.alignment_confidence <= 1
    ):
        status, reason = (
            "REVIEW",
            "Reference or acquisition evidence requires verification",
        )
    elif (
        actual is None
        or not qualified_observation(obs, DIMENSION_SOURCES, context.operator_verified)
        or obs.geometry != dimension.geometry
    ):
        status, reason = (
            "NOT_EVALUATED",
            "Valid measured dimension with the specified geometry is unavailable",
        )
    elif interval is None or not valid_number(deviation):
        status, reason = "REVIEW", "Invalid uncertainty or derived measurement arithmetic"
    elif uncertainty and (
        interval[1] >= effective_low
        and interval[0] <= high
        and (interval[0] < effective_low or interval[1] > high)
    ):
        status, reason = (
            "REVIEW",
            "Measurement uncertainty intersects an acceptance boundary",
        )
    elif actual < effective_low or actual > high:
        status, reason = "FAIL", "Measurement outside applicable dimensional limits"
    elif (
        constraint
        and policy == "unresolved"
        and interval[0] < dimension.nominal_mm
    ):
        status, reason = (
            "REVIEW",
            "Negative clamp deviation requires resolution of WI79 precedence",
        )
    else:
        status, reason = "PASS", "Verified dimension within applicable limits"
    return RuleResult(
        rule_id=f"MSIL-TOL-{cid}",
        family="msil_tolerances",
        name=cid,
        source_doc=limits.tolerance_source,
        severity="UNCLASSIFIED",
        status=status,
        expected=limits.nominal_mm,
        actual=actual,
        reason=reason,
        reaction_plan=""
        if status == "PASS"
        else "Record finding and request authorized disposition.",
        dimension={
            **vars(limits),
            "checkpoint_id": cid,
            "measurement_subject": dimension.subject,
            "drawing_source": dimension.source,
            "actual_mm": actual,
            "deviation_mm": deviation if valid_number(deviation) else None,
            "effective_lower_limit_mm": effective_low,
            "within_tolerance": numeric,
            "general_msil_lower_mm": general.lower_limit_mm,
            "general_msil_upper_mm": general.upper_limit_mm,
            "general_msil_within_tolerance": general_numeric,
            "calibration_method": context.vision.calibration_provenance,
            "calibration_validity": calibrated,
            "calibration_record": context.vision.features.get("calibration_record"),
            "measurement_uncertainty": uncertainty if valid_number(uncertainty) else None,
            "measurement_uncertainty_status": (
                "unknown" if uncertainty is None else
                "invalid" if not valid_number(uncertainty) or uncertainty < 0
                or (actual is not None and interval is None) else "reported"
            ),
            "applicable_additional_constraints": constraint,
            "constraint_approval": dimension.wi79_approval,
            "evidence_status": obs.state if obs else "missing",
            "evidence_reference": obs.reference if obs else None,
        },
    )


def evaluate_msil_tolerances(
    context: InspectionContext, pack_data: dict[str, Any]
) -> list[RuleResult]:
    dimensions = (
        {d.checkpoint_id: d for d in context.specification.dimensions}
        if context.specification
        else {}
    )
    for cp in context.vision.checkpoints:
        cid = cp["checkpoint_id"]
        if cid not in dimensions:
            nominal = cp.get("nominal_mm", cp.get("expected_value"))
            dimensions[cid] = Dimension(
                checkpoint_id=cid,
                subject=cp.get("subject"),
                nominal_mm=nominal if valid_number(nominal) and nominal > 0 else None,
            )
    return [evaluate_dimension(context, pack_data, d) for d in dimensions.values()]
