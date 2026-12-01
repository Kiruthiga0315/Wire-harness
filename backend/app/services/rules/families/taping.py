from app.services.rules.validation import (
    MANUAL_AND_PROCESS_SOURCES, physical_calibration, qualified_observation,
    uncertainty_bounds, valid_number,
)
from app.services.rules.schemas import InspectionContext, RuleResult


def stage_requirements(stage):
    for key, value in (
        ("laps", stage.laps),
        ("extension_mm", stage.extension_mm),
        ("direction", stage.direction),
        ("completion", stage.completion),
    ):
        if value is not None:
            yield f"TAPE-{stage.stage_id}-{key}", key, value


def evaluate_taping_standard(
    context: InspectionContext, pack_data: dict
) -> list[RuleResult]:
    spec = context.specification
    stages = spec.tape_stages if spec else []
    results = []
    if not stages:
        return [
            RuleResult(
                rule_id="TAPE-STAGE-MAPPING",
                family="taping_standard",
                name="Junction stage mapping",
                source_doc=pack_data["source_doc"],
                severity="UNCLASSIFIED",
                status="REVIEW",
                reason="Factory approval required for junction, branch and stage applicability.",
            )
        ]
    for stage in stages:
        for rid, key, expected in stage_requirements(stage):
            obs = context.observations.get(rid)
            actual = obs.value if obs else None
            deviation = None
            if not (
                stage.confirmed
                and spec.approved
                and spec.variant == context.variant
                and spec.part_no == context.part_no
            ):
                status, reason = (
                    "REVIEW",
                    "Junction-stage mapping requires confirmation",
                )
            elif (
                not obs
                or obs.state != "confirmed"
                or obs.source not in stage.evidence_sources
                or not qualified_observation(
                    obs, MANUAL_AND_PROCESS_SOURCES, context.operator_verified
                )
            ):
                status, reason = (
                    "NOT_EVALUATED",
                    "Approved process evidence required for this branch and stage",
                )
            elif key == "extension_mm":
                if not (
                    valid_number(actual)
                    and actual >= 0
                    and obs.geometry == "centreline"
                    and context.acquisition_verified
                    and context.reference_verified
                    and physical_calibration(context.vision)
                ):
                    status, reason = (
                        "NOT_EVALUATED",
                        "Calibrated node-to-tape path measurement required",
                    )
                else:
                    deviation = actual - expected
                    if stage.extension_tolerances is None:
                        status, reason = (
                            "REVIEW",
                            "Tape extension variation requires engineering confirmation",
                        )
                    else:
                        neg, pos = stage.extension_tolerances
                        low, high = expected - neg, expected + pos
                        interval = uncertainty_bounds(actual, obs.uncertainty_mm)
                        if interval is None or not (
                            valid_number(deviation) and valid_number(low) and
                            valid_number(high) and low <= high
                        ):
                            status = "REVIEW"
                        elif interval[1] < low or interval[0] > high:
                            status = "FAIL"
                        elif low <= interval[0] and interval[1] <= high:
                            status = "PASS"
                        else:
                            status = "REVIEW"
                        reason = "Evaluated calibrated branch-side extension against approved stage limits"
            elif key == "laps" and type(actual) is int and actual >= 0:
                status = "PASS" if expected[0] <= actual <= expected[1] else "FAIL"
                reason = "Compared observed lap count with confirmed stage interval"
            elif (
                key in ("direction", "completion")
                and isinstance(actual, str)
                and actual
            ):
                status = "PASS" if actual == expected else "FAIL"
                reason = "Compared process observation with confirmed stage instruction"
            else:
                status, reason = (
                    "NOT_EVALUATED",
                    "Stage observation is missing or invalid",
                )
            results.append(
                RuleResult(
                    rule_id=rid,
                    family="taping_standard",
                    name=f"{stage.junction} / {stage.branch} / {stage.stage} / {key}",
                    source_doc=stage.source,
                    severity="UNCLASSIFIED",
                    status=status,
                    expected=expected,
                    actual=actual,
                    deviation=deviation,
                    reason=reason,
                    evidence_reference=obs.reference if obs else None,
                    **(
                        {"measurement_uncertainty": obs.uncertainty_mm
                         if obs and valid_number(obs.uncertainty_mm) else None}
                        if key == "extension_mm" else {}
                    ),
                    reaction_plan=""
                    if status == "PASS"
                    else "Record stage evidence for review.",
                )
            )
    return results
