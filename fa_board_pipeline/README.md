# Wire harness inspection pipeline

Takes raw formboard photos and produces a straightened image, the harness and
terminals highlighted, a wire-only image and a report.

## Setup
    pip install -r requirements.txt

## Run
    python pipeline.py input                  # green highlight
    python pipeline.py input --color black
    python pipeline.py input --strict         # tighter wire check

## Output (output/)
- `summary.csv`
- `processed/<image>/1_aligned.png, 2_highlight.png, 3_wire_only.png,
  4_wire_mask.png, report.json`
- `rejected/`

Results: `NO_ISSUE_FOUND`, `REVIEW` (a person must check), `REJECTED`.
Red box = terminal body found. Yellow = terminal not found.
Orange = light-coloured terminal, NOT checked. Magenta = possible wire gap.

## How it works
Each photo is aligned to `golden/golden.png` using printed board features.
Dark wire and dark/blue terminals are then detected in that photo, only near the
route in `golden/outline.json`. Settings are in `config.json`.

## Limits
- The route was traced on Board 8. Using it on other boards assumes the same
  harness design.
- NOT a pass/fail quality gate: a missing wire section can go undetected,
  especially next to another wire.
- Loose connectors, tubes or printed pictures near the route may be highlighted.
- Extra or swapped wires, seating and hidden breaks are not checked.
- Tested with one camera (2576x1722).

## Tests
    pip install pytest
    python -m pytest
