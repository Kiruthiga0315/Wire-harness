from __future__ import annotations

import csv
import io
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.core.settings import get_settings

logger = logging.getLogger(__name__)


@dataclass
class CheckpointItem:
    checkpoint_id: str
    type: str  # "terminal", "junction", "node_distance", "branch"
    terminal_id: str | None
    node_id: str | None
    branch_id: str | None
    measurement_type: str  # "branch_length", "node_to_node_distance", "presence"
    expected_value: float | None
    unit: str  # "mm"
    tolerance: float | None
    reference_x: int
    reference_y: int
    roi_width: int = 45
    roi_height: int = 45
    confidence: float = 0.95
    status: str = "CONFIRMED"  # "CONFIRMED", "NEEDS_CONFIRMATION", "REVIEW"
    notes: str = ""


class GoldenReferenceService:
    """Manages the persistent physical golden wire harness reference and measurement specifications."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir or (get_settings().project_root / "data" / "golden_reference")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.json_path = self.data_dir / "golden_measurements.json"
        self.csv_path = self.data_dir / "golden_measurements.csv"
        self.golden_image_path = self.data_dir / "golden_harness.png"
        if not self.golden_image_path.exists():
            alt_jpg = self.data_dir / "golden_harness.jpg"
            if alt_jpg.exists():
                self.golden_image_path = alt_jpg
        self.sheet_image_path = self.data_dir / "measurement_sheet.png"

    def get_inspection_configuration(self, name: str = "active") -> dict[str, Any]:
        files = {"active": self.json_path, "confirmed": self.data_dir / "golden_measurements_confirmed.json"}
        if name not in files:
            raise ValueError("Unknown reference configuration")
        with files[name].open(encoding="utf-8") as source:
            config = json.load(source)
        if not isinstance(config, dict) or not isinstance(config.get("checkpoints"), list):
            raise ValueError("Invalid reference checkpoint registry")
        return config

    def get_configuration(self) -> dict[str, Any]:
        """Load and return the complete golden reference configuration."""
        if not self.json_path.exists():
            return self._default_configuration()
        try:
            with open(self.json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            # Recompute specification summary counts dynamically
            cps = data.get("checkpoints", [])
            for c in cps:
                if "baseline_mm" not in c and c.get("expected_value") is not None:
                    c["baseline_mm"] = c["expected_value"]
            data["specification_summary"] = {
                "total_checkpoints": len(cps),
                "total_terminals": sum(1 for c in cps if c.get("type") == "terminal"),
                "total_nodes": sum(1 for c in cps if c.get("type") == "node_distance"),
                "confirmed_count": sum(1 for c in cps if c.get("status") == "CONFIRMED"),
                "unconfirmed_count": sum(1 for c in cps if c.get("status") == "NEEDS_CONFIRMATION"),
                "unit": "mm",
                "source_unit": "cm",
            }
            return data
        except Exception as exc:
            logger.error(f"Error loading golden config: {exc}")
            return self._default_configuration()

    def save_configuration(self, config: dict[str, Any]) -> dict[str, Any]:
        """Save configuration to both JSON and CSV files."""
        # Recalculate summary
        cps = config.get("checkpoints", [])
        config["specification_summary"] = {
            "total_checkpoints": len(cps),
            "total_terminals": sum(1 for c in cps if c.get("type") == "terminal"),
            "total_nodes": sum(1 for c in cps if c.get("type") == "node_distance"),
            "confirmed_count": sum(1 for c in cps if c.get("status") == "CONFIRMED"),
            "unconfirmed_count": sum(1 for c in cps if c.get("status") == "NEEDS_CONFIRMATION"),
            "unit": "mm",
            "source_unit": "cm",
        }
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)

        self._export_csv_file(config.get("checkpoints", []))
        return config

    def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        """Find a single checkpoint by id."""
        config = self.get_configuration()
        for cp in config.get("checkpoints", []):
            if cp.get("checkpoint_id") == checkpoint_id:
                return cp
        return None

    def update_checkpoint(self, checkpoint_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Update a single checkpoint's properties (measurement, status, coordinates)."""
        config = self.get_configuration()
        checkpoints = config.get("checkpoints", [])
        updated = False
        target_cp = None

        for cp in checkpoints:
            if cp.get("checkpoint_id") == checkpoint_id:
                for key, val in updates.items():
                    if key in cp:
                        cp[key] = val
                target_cp = cp
                updated = True
                break

        if not updated:
            raise KeyError(f"Checkpoint not found: {checkpoint_id}")

        self.save_configuration(config)
        return target_cp

    def add_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        """Add a new checkpoint to the golden reference."""
        config = self.get_configuration()
        checkpoints = config.setdefault("checkpoints", [])
        cid = checkpoint.get("checkpoint_id")
        if not cid:
            raise ValueError("checkpoint_id is required")

        # Check for duplicate
        for cp in checkpoints:
            if cp.get("checkpoint_id") == cid:
                raise ValueError(f"Checkpoint with id '{cid}' already exists")

        checkpoints.append(checkpoint)
        self.save_configuration(config)
        return checkpoint

    def delete_checkpoint(self, checkpoint_id: str) -> None:
        """Remove a checkpoint from the golden reference."""
        config = self.get_configuration()
        checkpoints = config.get("checkpoints", [])
        filtered = [cp for cp in checkpoints if cp.get("checkpoint_id") != checkpoint_id]
        if len(filtered) == len(checkpoints):
            raise KeyError(f"Checkpoint not found: {checkpoint_id}")

        config["checkpoints"] = filtered
        self.save_configuration(config)

    def clear_all_checkpoints(self) -> dict[str, Any]:
        """Remove all checkpoints from the golden reference configuration."""
        config = self.get_configuration()
        config["checkpoints"] = []
        self.save_configuration(config)
        try:
            from app.core.database import SessionLocal
            from app.models.checkpoint import Checkpoint
            from sqlalchemy import delete
            with SessionLocal() as db:
                db.execute(delete(Checkpoint).where(Checkpoint.model_id == "DEMO-HARNESS-001"))
                db.commit()
        except Exception as exc:
            logger.warning(f"Failed to clear SQLite checkpoints: {exc}")
        return self.get_configuration()

    def update_calibration(self, calibration_data: dict[str, Any]) -> dict[str, Any]:
        """Update pixel-to-mm calibration settings."""
        config = self.get_configuration()
        config["calibration"] = calibration_data
        self.save_configuration(config)
        return calibration_data

    def generate_pixel_checkpoints(
        self,
        image_bgr: Any,
        *,
        image_name: str = "active_workpiece.png",
        override_pixels_per_mm: float | None = None,
        save_as_golden: bool = False,
    ) -> dict[str, Any]:
        """Detect accurate terminals & junctions from image pixels and trace real wire lengths in px/mm."""
        from app.services.wire_tracing_service import wire_tracing_service

        h, w = image_bgr.shape[:2]
        cal_cfg = self.get_configuration() if override_pixels_per_mm is None else None
        analysis = wire_tracing_service.analyze_image(
            image_bgr,
            override_pixels_per_mm=override_pixels_per_mm,
            config=cal_cfg,
        )
        cal = analysis.calibration
        ppm = float(cal["pixels_per_mm"]) if cal.get("calibrated") and cal.get("pixels_per_mm") else None

        # Map each terminal to its primary traced connection (longest connected segment from that terminal)
        best_conn_by_terminal: dict[str, Any] = {}
        for conn in analysis.connections:
            if conn.actual_path_length_px <= 0:
                continue
            for tid in (conn.from_terminal, conn.to_terminal):
                prev = best_conn_by_terminal.get(tid)
                if prev is None or conn.actual_path_length_px > prev.actual_path_length_px:
                    best_conn_by_terminal[tid] = conn

        checkpoints: list[dict[str, Any]] = []
        for t in analysis.terminals:
            conn = best_conn_by_terminal.get(t.terminal_id)
            length_px = round(conn.actual_path_length_px, 2) if conn else 0.0
            straight_px = round(conn.straight_distance_px, 2) if conn else 0.0
            other_tid = (
                (conn.to_terminal if conn.from_terminal == t.terminal_id else conn.from_terminal)
                if conn
                else None
            )
            length_mm = round(length_px / ppm, 2) if (ppm and length_px > 0) else None
            tol_mm = round(max(10.0, length_mm * 0.10), 1) if length_mm is not None else 15.0
            checkpoints.append(
                {
                    "checkpoint_id": f"CP-{t.terminal_id}",
                    "type": "terminal",
                    "terminal_id": t.terminal_id,
                    "node_id": other_tid or "AUTO",
                    "branch_id": conn.connection_id if conn else None,
                    "measurement_type": "pixel_traced_wire_length",
                    "expected_value": length_mm if length_mm is not None else length_px,
                    "unit": "mm" if length_mm is not None else "px",
                    "length_px": length_px,
                    "straight_distance_px": straight_px,
                    "connected_to": other_tid,
                    "bend_count": conn.bend_count if conn else 0,
                    "tortuosity": conn.tortuosity if conn else 1.0,
                    "tolerance": tol_mm,
                    "reference_x": int(t.centre_x),
                    "reference_y": int(t.centre_y),
                    "roi_width": 40,
                    "roi_height": 40,
                    "confidence": float(t.confidence),
                    "status": "CONFIRMED" if length_px > 0 else "NEEDS_CONFIRMATION",
                    "notes": (
                        f"Pixel-traced {t.terminal_id} -> {other_tid}: {length_px:.1f} px"
                        + (f" ({length_mm:.1f} mm @ {ppm:.4f} px/mm)" if length_mm is not None else " (uncalibrated)")
                        if conn
                        else f"Detected terminal {t.terminal_id} at ({t.centre_x}, {t.centre_y})"
                    ),
                }
            )

        payload = {
            "model_id": "GOLDEN-HARNESS-REF-001",
            "model_name": f"Pixel-Traced Reference: {image_name}",
            "golden_image": "golden_harness.png",
            "measurement_sheet": "measurement_sheet.png",
            "image_width": w,
            "image_height": h,
            "calibration": {
                "calibrated": bool(cal.get("calibrated")),
                "method": str(cal.get("method", "uncalibrated")),
                "known_distance_mm": 500.0 if ppm else 0.0,
                "pixel_distance": round(500.0 * ppm, 1) if ppm else 0.0,
                "pixels_per_mm": ppm or 0.0,
                "unit": "mm" if ppm else "px",
                "validation_note": cal.get("validation_note", ""),
            },
            "checkpoints": checkpoints,
            "connections": [
                {
                    "connection_id": c.connection_id,
                    "from_terminal": c.from_terminal,
                    "to_terminal": c.to_terminal,
                    "actual_path_length_px": c.actual_path_length_px,
                    "straight_distance_px": c.straight_distance_px,
                    "actual_length_mm": c.actual_length_mm,
                    "mm_available": c.mm_available,
                    "bend_count": c.bend_count,
                    "tortuosity": c.tortuosity,
                }
                for c in analysis.connections
            ],
            "annotated_image_data_url": analysis.annotated_image_data_url,
        }

        if save_as_golden:
            import cv2

            baseline_backup = self.data_dir / "golden_harness_baseline.png"
            if not baseline_backup.exists() and self.golden_image_path.exists():
                baseline_backup.write_bytes(self.golden_image_path.read_bytes())
            golden_png = self.data_dir / "golden_harness.png"
            cv2.imwrite(str(golden_png), image_bgr)
            self.golden_image_path = golden_png

            baseline_json = self.data_dir / "golden_measurements_baseline.json"
            if not baseline_json.exists() and self.json_path.exists():
                baseline_json.write_bytes(self.json_path.read_bytes())

            save_cfg = {k: v for k, v in payload.items() if k not in ("connections", "annotated_image_data_url")}
            self.save_configuration(save_cfg)
            wire_tracing_service.build_golden_database(
                image_bgr,
                image_name=image_name,
                override_pixels_per_mm=ppm,
                use_checkpoint_ground_truth=False,
                save_reference_image=True,
            )

        return payload

    def sync_with_active_image(self) -> dict[str, Any]:
        """Synchronize the Golden Reference configuration, image, and pixel-traced checkpoints with the active image."""
        from app.services.active_image_service import active_image_service

        active = active_image_service.get_active_image()
        if active is None or active.bgr_image is None:
            raise RuntimeError("No active test image is loaded to sync with Golden Reference.")

        self.generate_pixel_checkpoints(
            active.bgr_image,
            image_name=active.filename,
            save_as_golden=True,
        )

        # Also sync the SQLite Checkpoints table for consistency
        try:
            from app.core.database import SessionLocal
            from app.services.checkpoint_service import CheckpointService

            with SessionLocal() as db:
                CheckpointService(db).sync_from_golden_reference(
                    model_id="DEMO-HARNESS-001",
                    replace=True,
                    scale_to_active_image=False,
                )
        except Exception as exc:
            logger.warning(f"Failed to sync SQLite checkpoints during golden sync: {exc}")

        return self.get_configuration()

    def reset_to_baseline(self) -> dict[str, Any]:
        """Reset golden reference configuration to the baseline template."""
        baseline_backup = self.data_dir / "golden_harness_baseline.png"
        golden_png = self.data_dir / "golden_harness.png"
        if baseline_backup.exists():
            golden_png.write_bytes(baseline_backup.read_bytes())
            self.golden_image_path = golden_png

        baseline_json = self.data_dir / "golden_measurements_baseline.json"
        data = None
        if baseline_json.exists():
            try:
                with open(baseline_json, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.save_configuration(data)
            except Exception:
                pass

        if data is None:
            data = self._default_configuration()
            self.save_configuration(data)

        try:
            from app.core.database import SessionLocal
            from app.services.checkpoint_service import CheckpointService
            with SessionLocal() as db:
                CheckpointService(db).sync_from_golden_reference(
                    model_id="DEMO-HARNESS-001",
                    replace=True,
                    scale_to_active_image=True,
                )
        except Exception as exc:
            logger.warning(f"Failed to sync SQLite checkpoints during reset: {exc}")

        return data

    def export_csv(self) -> str:
        """Export current checkpoints as a CSV string."""
        config = self.get_configuration()
        checkpoints = config.get("checkpoints", [])
        fieldnames = [
            "checkpoint_id", "type", "terminal_id", "node_id", "branch_id",
            "measurement_type", "expected_value", "unit", "tolerance",
            "reference_x", "reference_y", "roi_width", "roi_height",
            "confidence", "status", "notes"
        ]
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        for cp in checkpoints:
            row = {k: cp.get(k, "") for k in fieldnames}
            writer.writerow(row)
        return output.getvalue()

    def _export_csv_file(self, checkpoints: list[dict[str, Any]]) -> None:
        fieldnames = [
            "checkpoint_id", "type", "terminal_id", "node_id", "branch_id",
            "measurement_type", "expected_value", "unit", "tolerance",
            "reference_x", "reference_y", "roi_width", "roi_height",
            "confidence", "status", "notes"
        ]
        with open(self.csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for cp in checkpoints:
                row = {k: cp.get(k, "") for k in fieldnames}
                writer.writerow(row)

    def _default_configuration(self) -> dict[str, Any]:
        baseline_file = self.data_dir / "golden_measurements_baseline.json"
        if baseline_file.exists():
            try:
                with open(baseline_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Failed to read baseline file: {e}")
        return {
            "model_id": "GOLDEN-HARNESS-REF-001",
            "model_name": "Synchronized Reference: 001_01_board_crop.png",
            "golden_image": "golden_harness.png",
            "measurement_sheet": "measurement_sheet.png",
            "image_width": 1800,
            "image_height": 560,
            "specification_summary": {
                "total_checkpoints": 34,
                "total_terminals": 34,
                "total_junctions": 0,
                "total_nodes": 0,
                "unit": "mm",
                "source_unit": "cm",
                "unconfirmed_count": 0,
                "confirmed_count": 34,
            },
            "calibration": {
                "calibrated": True,
                "method": "manual_calibration",
                "known_distance_mm": 500.0,
                "pixel_distance": 980.4,
                "pixels_per_mm": 1.9608,
                "endpoint1": {"x": 0, "y": 15},
                "endpoint2": {"x": 980, "y": 15},
                "unit": "mm"
            },
            "checkpoints": []
        }


golden_reference_service = GoldenReferenceService()
