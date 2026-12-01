from app.services.rules.schemas import InspectionContext, RuleResult
from app.services.rules.validation import (
    IDENTITY_SOURCES, MANUAL_AND_PROCESS_SOURCES, qualified_observation,
)


WI79_IDENTITY = frozenset({
    "WI79-PART-NUMBER", "WI79-VARIANT", "WI79-MASTER-SAMPLE", "WI79-REVISION",
})

OCR_IDENTITY = WI79_IDENTITY - {"WI79-MASTER-SAMPLE"} | {
    "WI79-PART-LABEL", "WI79-PART-NAME",
}


def evaluate_visual_inspection_wi79(
    context: InspectionContext, pack_data: dict
) -> list[RuleResult]:
    spec = context.specification
    checks = {c.rule_id: c for c in spec.visual_checks} if spec else {}
    inventory = {item["rule_id"]: item["name"] for item in pack_data["rules"]}
    inventory.update({key: key for key in checks if key not in inventory})
    identity = {
        "WI79-PART-NUMBER": context.part_no,
        "WI79-VARIANT": context.variant,
        "WI79-MASTER-SAMPLE": spec.master_id if spec else None,
        "WI79-REVISION": spec.drawing_revision if spec else None,
    }
    results = []
    for rid, name in inventory.items():
        check = checks.get(rid)
        expected = identity.get(rid, check.expected if check else None)
        obs = context.observations.get(rid)
        sources = IDENTITY_SOURCES if rid in OCR_IDENTITY else MANUAL_AND_PROCESS_SOURCES
        valid = qualified_observation(obs, sources, context.operator_verified)
        actual = obs.value if obs else None
        if (
            not spec
            or not spec.approved
            or spec.part_no != context.part_no
            or spec.variant != context.variant
        ):
            status, reason = (
                "REVIEW",
                "Validated product drawing and master sample required",
            )
        elif check and check.confirmed and not check.applicable and rid not in identity:
            status, reason = "NOT_APPLICABLE", f"Excluded by {check.source}"
        elif rid not in identity and (not check or not check.confirmed):
            status, reason = (
                "REVIEW",
                "Product-specific requirement or applicability requires confirmation",
            )
        elif not valid:
            status, reason = (
                "NOT_EVALUATED",
                "Validated inspection evidence or authorized manual verification required",
            )
        elif type(actual) != type(expected) or actual != expected:
            status, reason = (
                "FAIL",
                "Confirmed observation differs from the applicable drawing or master",
            )
        elif rid == "WI79-MASTER-SAMPLE" and not (
            context.operator_verified
            and context.operator.master_sample_status == "OK"
            and context.reference_verified
        ):
            status, reason = (
                "REVIEW",
                "Validation of the identified master sample is incomplete",
            )
        else:
            status, reason = (
                "PASS",
                "Confirmed observation matches the applicable requirement",
            )
        results.append(
            RuleResult(
                rule_id=rid,
                family="visual_inspection_wi79",
                name=name,
                source_doc=check.source if check else pack_data["source_doc"],
                severity="UNCLASSIFIED",
                mandatory=True,
                status=status,
                expected=expected,
                actual=actual,
                reason=reason,
                evidence_reference=obs.reference if obs else None,
                reaction_plan=""
                if status in ("PASS", "NOT_APPLICABLE")
                else "Record finding and request supervisor review.",
            )
        )
    return results
