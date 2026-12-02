"""Application services and replaceable processing pipelines."""


from importlib import import_module


def __getattr__(name: str):
    if name in ("ActiveImageRecord", "ActiveImageService", "active_image_service"):
        return getattr(import_module(".active_image_service", __name__), name)
    if name in ("InspectionEngine", "InspectionResult", "inspect_harness"):
        return getattr(import_module(".inspection_engine", __name__), name)
    if name == "FeatureExtractionService":
        from app.services.feature_extraction_service import FeatureExtractionService

        return FeatureExtractionService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ActiveImageRecord",
    "ActiveImageService",
    "active_image_service",
    "FeatureExtractionService",
    "InspectionEngine",
    "InspectionResult",
    "inspect_harness",
]
