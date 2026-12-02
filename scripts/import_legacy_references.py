"""Import named legacy references as pending engineering revisions.

Run with PYTHONPATH=backend and DATABASE_URL pointing at the target registry.
Legacy JSON, image, and checkpoint tables remain unchanged.
"""

import argparse
import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import cv2
import numpy as np
from sqlalchemy.exc import IntegrityError

from app.core.database import Base, SessionLocal, engine
from app.services.reference_registry import ReferenceRevision

FILES = {
    "active": "golden_measurements.json",
    "baseline": "golden_measurements_baseline.json",
    "confirmed": "golden_measurements_confirmed.json",
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--product", required=True)
    parser.add_argument("--part-number", required=True)
    parser.add_argument("--drawing-revision", required=True)
    parser.add_argument("--reference-revision", required=True)
    parser.add_argument("--configuration", choices=FILES, required=True)
    parser.add_argument("--operator", required=True)
    parser.add_argument("--audit-sqlite-db", type=Path, help="Compare a read-only legacy checkpoint database")
    parser.add_argument("--sqlite-model", help="Legacy SQLite product model ID to compare")
    parser.add_argument("--dry-run", action="store_true", help="Validate source and compare frames without writing")

    args = parser.parse_args()
    if bool(args.audit_sqlite_db) != bool(args.sqlite_model):
        parser.error("Specify --audit-sqlite-db and --sqlite-model together")


    spec_path = args.source / FILES[args.configuration]
    raw_spec = spec_path.read_bytes()
    spec = json.loads(raw_spec)
    if not isinstance(spec, dict) or not isinstance(spec.get("checkpoints"), list):
        parser.error("Invalid checkpoint configuration")
    image_name = spec.get("golden_image")
    if not isinstance(image_name, str) or not image_name or Path(image_name).name != image_name:
        parser.error("Configuration must explicitly name a source image")
    raw_image = (args.source / image_name).read_bytes()
    image = cv2.imdecode(np.frombuffer(raw_image, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or (image.shape[1], image.shape[0]) != (spec.get("image_width"), spec.get("image_height")):
        parser.error("Source image fails decoding or dimensions differ from the legacy coordinate frame")
    if args.audit_sqlite_db:
        reference_points = {
            cp["checkpoint_id"]: [cp["reference_x"], cp["reference_y"]]
            for cp in spec["checkpoints"]
        }
        with sqlite3.connect(args.audit_sqlite_db.resolve().as_uri() + "?mode=ro", uri=True) as source:
            rows = source.execute(
                "SELECT checkpoint_id, reference_x, reference_y FROM checkpoints WHERE model_id = ? ORDER BY checkpoint_id",
                (args.sqlite_model,),
            ).fetchall()
        if not rows:
            parser.error("Legacy SQLite model has no checkpoint rows")
        overlap = [
            {"checkpoint_id": name, "legacy_sqlite_pixels": [x, y], "legacy_json_pixels": reference_points[name]}
            for name, x, y in rows if name in reference_points
        ]
        print(json.dumps({
            "sqlite_model": args.sqlite_model,
            "sqlite_rows": len(rows),
            "json_rows": len(reference_points),
            "shared_ids": overlap,
            "shared_ids_with_different_coordinates": sum(
                entry["legacy_sqlite_pixels"] != entry["legacy_json_pixels"] for entry in overlap
            ),
            "sqlite_frame": "UNBOUND",
            "sqlite_disposition": "PRESERVED_FOR_MANUAL_RECONCILIATION",
        }, indent=2))
    if args.dry_run:
        print(f"Validated {args.configuration} source image and declared dimensions")
        return
    image_hash = hashlib.sha256(raw_image).hexdigest()
    wrapped = {
        "legacy_configuration": spec,
        "legacy_configuration_name": args.configuration,
        "legacy_configuration_sha256": hashlib.sha256(raw_spec).hexdigest(),
        "legacy_configuration_text": raw_spec.decode("utf-8"),
        "image_sha256": image_hash,
        "coordinate_frame": "legacy_declared_source_pixels",
        "calibration_status": "UNVALIDATED",
        "production_release_eligible": False,
    }
    content = json.dumps(wrapped, sort_keys=True, allow_nan=False)
    Base.metadata.create_all(engine, tables=[ReferenceRevision.__table__])
    with SessionLocal() as db:
        db.add(ReferenceRevision(
            product=args.product, part_number=args.part_number, drawing_revision=args.drawing_revision,
            reference_revision=args.reference_revision, snapshot_hash=hashlib.sha256(content.encode()).hexdigest(),
            image_hash=image_hash, image_bytes=raw_image, configuration_json=content, created_at=datetime.now(UTC),
            created_by=args.operator, approval_state="PENDING_APPROVAL",
        ))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            parser.error("Reference identity already exists or violates the registry schema")
    print(f"Imported {args.configuration} as {args.reference_revision} (PENDING_APPROVAL).")


if __name__ == "__main__":
    main()
