from fastapi import Request
from fastapi.responses import JSONResponse

from app.core.settings import get_settings

# Production exposes read-only audit and availability endpoints while no
# authenticated acquisition and release integration is installed.
PRODUCTION_READS = {"/api/health", "/api/rules/pack", "/api/rules/verdicts"}
RETIRED_WRITES = {
    "/api/engineering/checkpoints/sync-golden",
    "/api/golden-reference/sync-active-image",
    "/api/golden-reference/reset",
}


RETIRED_WORKFLOWS = {
    "/api/engineering/harness-graph/demo",
    "/api/golden-reference/export/pdf",
    "/api/golden-reference/inspect",
    "/api/golden-reference/inspect-upload",
    "/api/inspections/demo/process",
    "/api/reports/demo",
    "/api/reports/demo/export.csv",
    "/api/reports/demo/export.pdf",
}


async def operating_mode_boundary(request: Request, call_next):
    mode = get_settings().operating_mode
    path = request.url.path.rstrip("/")
    status, detail = None, None
    if path in RETIRED_WRITES or (path.startswith("/api/models/") and path.endswith("/checkpoints/sync-from-golden")):
        status, detail = 410, "Legacy reference overwrite operation retired"
    elif mode == "PRODUCTION" and path.startswith("/api/") and not (
        request.method == "GET" and (
            path in PRODUCTION_READS or path.startswith("/api/rules/verdicts/")
            or (path.startswith("/api/reports/verdict/") and path.endswith(".json"))
        )
    ) and request.method != "OPTIONS":
        status, detail = 503, "Authenticated production acquisition and release integration unavailable"
    elif mode != "DEMO" and (
        "/demo" in path or path.startswith("/api/test-images/harness_sample")
        or (path == "/api/test-images/active" and request.method == "DELETE")
        or path in RETIRED_WORKFLOWS
    ):
        status, detail = 403, "This workflow requires DEMO mode"
    elif path in RETIRED_WORKFLOWS or (
        request.method in {"PUT", "POST", "DELETE"}
        and path.startswith(("/api/golden-reference/checkpoints", "/api/golden-reference/calibration",
                             "/api/golden-reference/clear-checkpoints"))
    ):
        status, detail = 410, "Workflow consolidated under Inspection, Models / Recipes or Engineering View"
    response = (
        JSONResponse({"detail": detail, "operating_mode": mode, "production_release_eligible": False}, status)
        if status is not None else await call_next(request)
    )
    response.headers["X-Operating-Mode"] = mode
    return response
