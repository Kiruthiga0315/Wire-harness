from __future__ import annotations

from typing import Any

from app.services.rules.schemas import EvidenceRef, InspectionContext, RuleResult


def evaluate_ptdb_regression(
    context: InspectionContext,
    pack_data: dict[str, Any],
) -> list[RuleResult]:
    """Evaluate YH200502 concerns from authorized, concern-specific attestations.

    Legacy checkpoint summaries and color detections lack an approved mapping to
    individual concerns. They cannot establish a PTDB pass or confirmed defect.
    """
    attestations = context.operator.attestations if context.operator_verified else {}
    results = []
    for concern in pack_data["concerns"]:
        rid, reference = concern["rule_id"], concern["ptdb_ref"]
        evidence = [
            attestations[key]
            for key in (rid, reference)
            if key in attestations and attestations[key].user_id.strip()
        ] if context.part_no == "YH200502" else []
        decisions = {record.attested for record in evidence}
        if not decisions:
            status, reason = "NOT_EVALUATED", "Authorized concern-specific attestation required"
        elif len(decisions) > 1:
            status, reason = "REVIEW", "Conflicting attestations for the same PTDB concern"
        elif True in decisions:
            status, reason = "PASS", "Authorized operator confirmed no defect"
        else:
            status, reason = "FAIL", "Authorized operator reported a defect"
        severity = concern.get("severity", "MAJOR")
        if (concern.get("repeat_count", 1) >= 2 or concern.get("highlighted")
                or concern.get("vehicle_reported")):
            severity = "CRITICAL"
        results.append(
            RuleResult(
                rule_id=rid,
                family="ptdb_yh200502",
                name=f"{reference}: {concern['description']}",
                source_doc=pack_data["source_doc"],
                severity=severity,
                mandatory=concern.get("mandatory", True),
                status=status,
                expected=f"Zero defect: {concern['description']}",
                evidence_refs=[
                    EvidenceRef(name=rid, value=record.model_dump(), source="operator")
                    for record in evidence
                ],
                reason=reason,
                reaction_plan="" if status == "PASS" else
                "Record the finding and inform the supervisor for authorized disposition.",
            )
        )
    return results
