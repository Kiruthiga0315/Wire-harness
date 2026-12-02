# HarnessVision

HarnessVision is a CPU-based wire-harness inspection preview built with FastAPI, OpenCV, SQLite or PostgreSQL, and React/Vite. Models / Recipes owns immutable reference revisions. Inspection registers each workpiece and saves one rule verdict and its evidence. Reports and History read those saved snapshots. Engineering View provides native-resolution masks, contours, centerlines and topology diagnostics. Dashboard and Cameras show development availability. [Architecture](docs/architecture.md)

## Setup

Use Python 3.11+, Node.js 20.19+ or 22.12+, and npm. From the repository root:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
npm --prefix frontend ci
OPERATING_MODE=DEMO PYTHONPATH=backend python -m uvicorn app.main:app
```

On Windows activate with `.venv\Scripts\Activate.ps1` and set the environment variables before running Uvicorn. In another terminal, run `npm --prefix frontend run dev` and open http://127.0.0.1:5173. The Vite proxy expects the backend on port 8000. Health is available at `/api/health`, and API documentation is at `/docs`.

SQLite initializes missing tables at startup. Set DATABASE_URL for a separate database. DEMO uses the existing landscape board crop when an authorized local landscape JPEG is absent. In ENGINEERING, provide REFERENCE_EDITOR_ID and REFERENCE_EDITOR_TOKEN privately to author pending immutable references or submit manual landmark correspondences. See [.env.example](.env.example). To seed a pending legacy reference explicitly, run `PYTHONPATH=backend python scripts/import_legacy_references.py --help`.

## Inspection and engineering

Choose a reference revision, upload a workpiece, and review checkpoint evidence. Configured ArUco/AprilTag layouts and authorized manual landmarks can support projection after distributed controls pass. Pixel probes can report a visible wire candidate or apparent width when directly segmented boundaries support it. Invalid registration withholds projections. Unverified calibration cannot produce physical dimensions. A recovered ridge cannot establish a wire boundary. The older terminal tracer and [standalone FA board experiment](fa_board_pipeline/README.md) are offline research tools and do not write to the canonical revision or verdict stores.

The real JPEG/board-crop comparison remains HOLD. Production release requires authenticated acquisition, approved references, a commissioned board and camera, independently reviewed accuracy evidence, and validated calibration and uncertainty. The current production release policy remains disabled.

## Verification

```sh
python -m pytest -q -rs
python tests/rule_engine_independent/mutation_check.py
python tests/rule_engine_independent/remediation_mutation_check.py
npm --prefix frontend exec -- tsc --build frontend/tsconfig.json --pretty false
npm --prefix frontend run build
```

Run the browser scripts against a disposable database and image cache. Tests requiring approved plant imagery or offline fixture bundles are optional when those inputs are absent. See [integration verification and exclusions](docs/integration-stabilization.md).
