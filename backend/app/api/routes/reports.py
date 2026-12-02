from __future__ import annotations

import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.rule_verdict import RuleVerdictRecord

router = APIRouter(prefix="/reports", tags=["Reports"])


@router.get("/verdict/{verdict_id}.json")
def export_verdict_evidence(verdict_id: UUID, db: Session = Depends(get_db)) -> Response:
    record = db.query(RuleVerdictRecord).filter_by(verdict_id=str(verdict_id)).one_or_none()
    if record is None or not isinstance(record.results_json, dict) or "rule_results" not in record.results_json:
        raise HTTPException(404, "Persisted verdict evidence unavailable")
    snapshot = {**record.results_json, "production_release_eligible": False}
    return Response(
        json.dumps(snapshot, indent=2, ensure_ascii=False),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{verdict_id}.json"'},
    )
