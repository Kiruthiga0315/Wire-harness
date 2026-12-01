from math import isfinite


def valid_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def verified_scale(calibrated, scale):
    return calibrated is True and valid_number(scale) and scale > 0


def physical_calibration(vision):
    record = vision.features.get("calibration_record")
    return (
        verified_scale(vision.calibrated, vision.pixels_per_mm)
        and vision.calibration_provenance == "verified_physical"
        and ("calibration_record" not in vision.features
             or isinstance(record, str) and bool(record.strip()))
    )


def uncertainty_bounds(actual, uncertainty):
    """Return finite interval endpoints, or None for invalid evidence."""
    if uncertainty is None:
        return actual, actual
    if not valid_number(uncertainty) or uncertainty < 0:
        return None
    lower, upper = float(actual) - uncertainty, float(actual) + uncertainty
    if valid_number(lower) and valid_number(upper):
        return lower, upper
    return None


MANUAL_AND_PROCESS_SOURCES = frozenset({"operator", "in_process", "validated_detector"})
IDENTITY_SOURCES = MANUAL_AND_PROCESS_SOURCES | {"ocr"}
DIMENSION_SOURCES = MANUAL_AND_PROCESS_SOURCES | {"calibrated_path"}


def qualified_observation(observation, sources, operator_verified):
    return bool(
        observation
        and observation.state == "confirmed"
        and observation.source in sources
        and isinstance(observation.reference, str)
        and observation.reference.strip()
        and observation.value is not None
        and (observation.source != "ocr" or (
            isinstance(observation.value, str) and observation.value.strip()
        ))
        and (observation.source != "operator" or operator_verified is True)
    )
