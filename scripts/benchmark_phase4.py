"""Repeatable CPU and in-process request benchmark for Phase 4.

Run from the repository root with PYTHONPATH=backend python3 scripts/benchmark_phase4.py OUT.json.
"""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import cv2
from fastapi.testclient import TestClient
import numpy as np
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.routes import engineering
from app.core.database import Base, get_db
from app.main import app
from app.schemas.feature_extraction import FeatureExtractionResponse
from app.services import feature_extraction_service as feature
from app.services.active_image_service import ActiveImageService
from app.services.harness_graph_service import HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService
from app.services.image_preprocessing_service import ImagePreprocessingService
from app.services.reference_registry import build_revision, prepare_revision
from scripts.capture_phase4_evidence import BOARD_PATH, JPEG_PATH, fixture, png


def summarize(samples):
    return {
        key: {"n": len(values), "median": round(float(np.median(values)), 3),
              "p95": round(float(np.percentile(values, 95)), 3), "max": round(max(values), 3)}
        for key in sorted({key for sample in samples for key in sample})
        if (values := [sample[key] for sample in samples if key in sample])
    }


def run(rounds):
    metrics = {}

    def add(sink, name, start):
        sink[name] = sink.get(name, 0) + (perf_counter() - start) * 1000

    class Segmentation(HarnessSegmentationService):
        def segment(self, image, **kwargs):
            start = perf_counter()
            result = super().segment(image, diagnostics=lambda name, _, since: add(metrics, name, since), **kwargs)
            add(metrics, "segmentation_total", start)
            return result

    class Graph(HarnessGraphService):
        def analyse(self, mask, **kwargs):
            start = perf_counter()
            result = super().analyse(mask, **kwargs)
            add(metrics, "graph_construction", start)
            return result

    class Preprocessing(ImagePreprocessingService):
        def preprocess(self, image, **kwargs):
            start = perf_counter()
            result = super().preprocess(image, **kwargs)
            add(metrics, "preprocessing", start)
            return result

    class Feature(feature.FeatureExtractionService):
        def _generate_visualizations(self, *args, **kwargs):
            start = perf_counter()
            before = metrics.get("png_encoding", 0)
            result = super()._generate_visualizations(*args, **kwargs)
            add(metrics, "overlay_generation", start)
            metrics["overlay_generation"] -= metrics.get("png_encoding", 0) - before
            return result

    original_encode = feature._encode_image_base64

    def encode(image, *args, **kwargs):
        start = perf_counter()
        encoded = original_encode(image, *args, **kwargs)
        add(metrics, "png_encoding", start)
        return encoded

    with TemporaryDirectory() as temporary, ExitStack() as stack:
        os.environ["OPERATING_MODE"] = "ENGINEERING"
        engine = create_engine(f"sqlite:///{temporary}/bench.db")
        stack.callback(engine.dispose)
        Base.metadata.create_all(engine)
        service = ActiveImageService()
        stack.enter_context(patch.object(service, "_persist_cache", lambda *_: None))
        stack.enter_context(patch.object(engineering, "active_image_service", service))
        stack.enter_context(patch.object(engineering, "feature_extraction_service", Feature(
            segmentation_service=Segmentation(), preprocessing_service=Preprocessing(), graph_service=Graph(),
        )))
        stack.enter_context(patch.object(feature, "_encode_image_base64", encode))

        def database():
            with Session(engine) as session:
                yield session

        stack.enter_context(patch.dict(app.dependency_overrides, {get_db: database}))
        client = TestClient(app)
        stack.callback(client.close)
        report = {}

        def engineering_request(options):
            metrics.clear()
            start = perf_counter()
            response = client.post("/api/engineering/feature-extraction", json=options)
            elapsed = (perf_counter() - start) * 1000
            response.raise_for_status()
            snapshot = FeatureExtractionResponse.model_validate(response.json())
            start = perf_counter()
            snapshot.model_dump_json()
            return {**metrics, "request_ms": elapsed, "model_json_encoding_ms": (perf_counter() - start) * 1000,
                    "response_bytes": len(response.content)}

        for name, file in (("jpeg", JPEG_PATH), ("board", BOARD_PATH)):
            service.set_uploaded_image(file.read_bytes(), filename=file.name,
                                       content_type="image/png" if file.suffix == ".png" else "image/jpeg")
            variants = {"native": {}, "color_preview_720": {"preview_max_edge": 720},
                        "geometry_only": {"generate_visualizations": False}}
            for mode, options in variants.items():
                cold = []
                for _ in range(rounds):
                    engineering._feature_cache.clear()
                    cold.append(engineering_request(options))
                warm = [engineering_request(options) for _ in range(rounds)]
                report[f"engineering_{name}_{mode}"] = {"cold_analysis": summarize(cold), "warm_cache": summarize(warm)}

        reference, raw, workpiece, _, synthetic = fixture()
        for label, config, content in (
            ("synthetic", synthetic, raw),
            ("real_pair", {"checkpoints": [], "source_filename": BOARD_PATH.name}, BOARD_PATH.read_bytes()),
        ):
            record = service.set_uploaded_image(content, filename="reference.png", content_type="image/png")
            identity = {"product": "Benchmark", "part_number": "YH200502", "drawing_revision": "D1", "reference_revision": label}
            specification = {**config, "checkpoints": [
                {"checkpoint_id": cp["checkpoint_id"], "reference_x": cp["reference_x"], "reference_y": cp["reference_y"],
                 "specification": {key: value for key, value in cp.items()
                                   if key not in {"checkpoint_id", "reference_x", "reference_y"}}}
                for cp in config["checkpoints"]
            ]}
            preview, payload = prepare_revision(identity, specification, record)
            with Session(engine) as session:
                session.add(build_revision(identity, record, preview, payload, "benchmark"))
                session.commit()

        for label, content, name in (("synthetic", png(workpiece), "synthetic.png"),
                                     ("real_pair", JPEG_PATH.read_bytes(), JPEG_PATH.name)):
            calls = []
            for _ in range(rounds):
                form = dict(registry_product="Benchmark", registry_part="YH200502", registry_drawing="D1",
                            registry_revision=label, job_id=str(uuid4()))
                start = perf_counter()
                response = client.post("/api/rules/evaluate/upload", data=form, files={"file": (name, content)})
                elapsed = (perf_counter() - start) * 1000
                response.raise_for_status()
                verdict = response.json()
                evidence = verdict["checkpoint_evidence"]
                assert evidence["registration"] == ("registered" if label == "synthetic" else "unavailable")
                stages = evidence["processing_stages_ms"]
                start = perf_counter()
                json.dumps(verdict)
                calls.append({**stages, "request_ms": elapsed, "json_encoding_ms": (perf_counter() - start) * 1000,
                              "response_bytes": len(response.content)})
            replay = []
            for _ in range(rounds):
                start = perf_counter()
                repeated = client.post("/api/rules/evaluate/upload", data=form, files={"file": (name, content)})
                replay.append({"request_ms": (perf_counter() - start) * 1000, "response_bytes": len(repeated.content)})
                assert repeated.json() == verdict
            report[f"inspection_{label}"] = {"fresh_jobs": summarize(calls), "saved_job_replay": summarize(replay)}
        engineering._feature_cache.clear()
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rounds", type=int, default=5)
    args = parser.parse_args()
    if args.rounds < 3:
        parser.error("At least three repetitions are required")
    out = {
        "platform": platform.platform(), "architecture": platform.machine(), "opencv": cv2.__version__,
        "opencv_threads": cv2.getNumThreads(),
        "rounds": args.rounds, "unit": "milliseconds unless response_bytes",
        "cases": run(args.rounds),
    }
    args.output.write_text(json.dumps(out, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
