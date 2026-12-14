# CampusPark: Smart Parking System (SDS project)

## Run
    cd campuspark
    python server.py            # http://localhost:8000  (standard library only, no pip install)
    export ANTHROPIC_API_KEY=sk-ant-...   # optional: turns on the Claude assistant (CLAUDE_MODEL to change model)

`python -m http.server 8000` still works: the app then uses browser localStorage and the on-device assistant.

## v3: database, ML, AI
| Piece | File | What it does |
|---|---|---|
| Database | server.py, js/repo.js | SQLite tables `slots`, `sessions`, `samples`, `meta`; REST API; Repo falls back to localStorage |
| ML 1 | js/forecast.js | Ridge regression (normal equations, pure JS) predicts occupancy 1-6 h ahead per vehicle class; chronological train/test split; held-out error shown against two baselines |
| ML 2 | js/dwell.js | Expected stay per (vehicle, role) from past sessions; shows "leaves in ~N min" |
| AI 1 | js/assistant.js, /api/ai | Claude turns a sentence into a request and answers from live lot data; falls back to a regex parser |
| AI 2 | js/anpr.js | Number-plate OCR from a photo (Tesseract.js) |

First run simulates one week of campus traffic as synthetic history; replace the simulator with real sensor events and the same tables fill from reality.
The module map from v2 still applies (see the Design concepts tab). Cars and bikes have separate lots, rates and fines (config.js).
