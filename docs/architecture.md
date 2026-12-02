# HarnessVision architecture

## Phase 2 application

```mermaid
flowchart TD
  Shell["Eight application routes"] --> Models["Models / Recipes"]
  Shell --> Inspection["Inspection"]
  Shell --> Engineering["Engineering View"]
  Shell --> Reports["Reports and History"]
  Models -->|"Authorized preview and append"| Registry["Immutable reference revisions"]
  Legacy["Read-only legacy JSON evidence"] -->|"Explicit migration"| Registry
  SQLite["Legacy SQLite drafts with unbound coordinates"] -.->|"Audited and preserved"| Registry
  Registry -->|"Hash-verified image and specification"| Rules["Single rule evaluation"]
  Inspection -->|"Capture or DEMO sample plus job ID"| Rules
  Rules --> Alignment["Workpiece registration and checkpoint candidates"]
  Alignment --> Mask["Validated mask and shared centerline"]
  Rules -->|"One saved job snapshot"| DB["RuleVerdictRecord"]
  DB --> Reports
  Engineering -->|"Distinct hash-bound preview"| Mask
  Mask --> Diagnostics["Isolation, contours, skeleton, topology and color"]
  Health["API and camera availability"] --> Shell
```

| UI route | API route and ownership |
|---|---|
| /, /cameras | GET /api/health. Availability only. |
| /models | GET /api/reference-revisions, GET /{product}/{part}/{drawing}/{revision} and its /image under that group. POST /preview and POST /api/reference-revisions require configured engineering authorization. |
| /inspection | POST /api/rules/evaluate/upload accepts immutable reference identity, job UUID, and a multipart workpiece or explicit DEMO sample. |
| /engineering | /api/test-images/active read/upload and DEMO reset, GET /active/metadata, POST /api/engineering/feature-extraction with expected image hash. |
| /reports, /history | GET /api/rules/verdicts, GET /api/rules/verdicts/{verdict_id}, GET /api/reports/verdict/{verdict_id}.json. |
| /settings | Existing placeholder. |
| /golden, /checkpoints, /calibration | Redirect to /models. |
| /live, /measurements | Redirect to /inspection. |

Compatibility reads include legacy JSON/CSV and image assets under /api/golden-reference, as well as the SQLite checkpoint APIs. Older non-registry rule requests remain programmatic preview adapters accepting named active or confirmed inputs. They use the same rule engine and verdict store. Inspection and Models / Recipes use registry revisions exclusively. The synthetic demo evaluator, regenerated reports, old graph demonstration, standalone golden comparisons and legacy JSON authoring are retired. Historical PDFs remain evidence artifacts.


## Historical Phase 1 architecture

The application is an intentionally simple monorepo with two independently runnable processes.

```text
React / TypeScript HMI (Vite, port 5173)
                    |
                    | HTTP JSON /api/*
                    v
FastAPI application (Uvicorn, port 8000)
                    |
                    v
SQLAlchemy database adapter
        |                         |
SQLite development default   PostgreSQL production option
```

Phase 1 establishes the user interface shell, routing, API boundary, configuration, logging,
database connectivity, and service health visibility. Product models, inspection recipes,
captured images, checkpoint results, and mock AI workflow belong to Phase 2.

## Extension boundaries

- `backend/app/api/routes`: versionable REST route modules.
- `backend/app/core`: configuration, logging, and database infrastructure.
- `backend/app/models`: SQLAlchemy entities (Phase 2).
- `backend/app/schemas`: API request and response contracts (Phase 2).
- `backend/app/services`: workflow, camera, measurement, colour, and reporting services (Phase 2).
- `backend/app/vision`: replaceable OpenCV/YOLO adapters (future phase).
- `frontend/src/services`: typed HTTP client boundary.
- `frontend/src/pages`: route-level operator and management screens.
- `frontend/src/components`: reusable industrial HMI components.
