from __future__ import annotations

import csv
import io
import json
import os
from tempfile import NamedTemporaryFile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.settings import get_settings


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
        self.sheet_image_path = self.data_dir / "measurement_sheet.png"

    def generate_pixel_checkpoints(self, image_bgr, *, image_name="workpiece.png", save_as_golden=False):
        """Read-only diagnostic suggestions from the upstream terminal tracer."""
        if save_as_golden:
            raise ValueError("Create an immutable reference revision to save checkpoints")
        from app.services.wire_tracing_service import wire_tracing_service

        result = wire_tracing_service.analyze_image(image_bgr)
        connections = sorted(result.connections, key=lambda connection: -connection.actual_path_length_px)
        checkpoints = []
        for terminal in result.terminals:
            connection = next((item for item in connections
                               if terminal.terminal_id in (item.from_terminal, item.to_terminal)), None)
            checkpoints.append({
                "checkpoint_id": f"CP-{terminal.terminal_id}",
                "reference_x": terminal.centre_x, "reference_y": terminal.centre_y,
                "length_px": connection.actual_path_length_px if connection else None,
                "status": "NEEDS_CONFIRMATION",
            })
        return {"source_name": image_name, "unit": "px", "checkpoints": checkpoints}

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
        data = self.get_inspection_configuration("active")
        cps = data["checkpoints"]
        for checkpoint in cps:
            if "baseline_mm" not in checkpoint and checkpoint.get("expected_value") is not None:
                checkpoint["baseline_mm"] = checkpoint["expected_value"]
        data["specification_summary"] = {
            "total_checkpoints": len(cps),
            "total_terminals": sum(c.get("type") == "terminal" for c in cps),
            "total_nodes": sum(c.get("type") == "node_distance" for c in cps),
            "confirmed_count": sum(c.get("status") == "CONFIRMED" for c in cps),
            "unconfirmed_count": sum(c.get("status") == "NEEDS_CONFIRMATION" for c in cps),
            "unit": "mm",
            "source_unit": "cm",
        }
        return data

    def save_configuration(self, config: dict[str, Any]) -> dict[str, Any]:
        """Atomically save the legacy engineering draft. CSV is a derived export."""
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
        temporary_path = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.data_dir, delete=False) as target:
                temporary_path = Path(target.name)
                json.dump(config, target, indent=2, allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            temporary_path.replace(self.json_path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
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
        return self.get_configuration()

    def update_calibration(self, calibration_data: dict[str, Any]) -> dict[str, Any]:
        """Update pixel-to-mm calibration settings."""
        config = self.get_configuration()
        config["calibration"] = calibration_data
        self.save_configuration(config)
        return calibration_data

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



golden_reference_service = GoldenReferenceService()
