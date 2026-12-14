# CampusPark V4 — AI-assisted Smart Campus Parking

This is an upgraded, runnable source project based on the supplied CampusPark V3 ZIP. The original live map, 3D view, simulator, JavaScript forecasting, OCR-in-browser and design-concepts screens are retained. V4 adds a Flask API, relational SQLite schema, authentication, student/staff portal, admin analytics, reservation APIs, Python ML services and optional server-side OCR.

## Requirements
- Python 3.10+
- scikit-learn 1.10.x (pinned in `requirements.txt`: the saved models only load on this release)
- Tesseract OCR installed separately only if you want server-side ANPR (`pytesseract` is just the Python wrapper).

## Run locally

```bash
cd CampusPark-V4
python -m venv .venv
# Windows:
.venv\\Scripts\\activate
# macOS/Linux:
source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env   # Windows PowerShell: Copy-Item .env.example .env
# macOS/Linux: cp .env.example .env
# If PowerShell blocks activation, skip it and run: .venv\\Scripts\\python.exe -m pip install -r requirements.txt ; .venv\\Scripts\\python.exe app.py
python app.py
```

Open:
- `http://127.0.0.1:8000/` — existing live map
- `http://127.0.0.1:8000/portal.html` — student/staff portal
- `http://127.0.0.1:8000/admin` — admin dashboard

Change `SECRET_KEY` in `.env` before using outside a local demo. Never commit `.env` or API keys.

See `CHANGES.md` for the V4.1 corrections. The bundled `campuspark.db` is a clean demo database (no users, all slots free). Simulated minute 0 is 2026-01-01.

## Make an administrator account

1. Register a normal account from the Student Portal.
2. Stop the server.
3. Run this command from the project folder:

```bash
python -c "import sqlite3; c=sqlite3.connect('campuspark.db'); c.execute(\"UPDATE users SET role='admin' WHERE email=?\", ('YOUR_EMAIL_HERE',)); c.commit(); c.close()"
```
4. Restart the server and sign in at `/admin`.

## Modules

- `app.py`: Flask app and REST endpoints. Maintains V3 API compatibility.
- `backend/db.py`: SQLite schema, indexes and transaction helper.
- `backend/services/ml_service.py`: Random Forest occupancy forecast, K-Means pattern grouping and Isolation Forest anomaly screening.
- `backend/services/assistant_service.py`: deterministic offline natural-language assistant parser (does not require a paid API).
- `backend/services/ocr_service.py`: optional Python Tesseract OCR.
- `portal.html`, `js/portal.js`: registration, login, vehicle registry, slot recommendations, reservations and assistant.
- `admin.html`, `js/admin.js`: admin metrics, user list, ML tools and CSV export.
- `js/`: original V3 front-end modules retained.

## Important implementation notes

- The ML service needs sufficient real occupancy history. It reports when data is insufficient rather than inventing accuracy. The original V3 simulator can create demo traffic; label that data as simulated during presentations.
- Random Forest uses chronological train/test splitting. Reported MAE/RMSE/R² are computed from the held-out tail of the available timeline.
- The assistant is a local rules-based fallback. Optional Claude integration can be added later, but no API key is required for the included assistant.
- OCR needs the Tesseract executable installed on the computer. Browser OCR from the original V3 remains in place.
- Payment records are created as pending for paid visitor sessions. This project does not connect to a real payment gateway.
- Gate/camera/IoT hardware is not physically connected; entry and exit endpoints are software workflows for a prototype.
- SQLite is appropriate for a local demo. Use PostgreSQL and production-grade deployment/security controls before multi-user production deployment.

## Main API routes

- `GET /api/health`
- `POST /api/auth/register`, `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me`
- `GET/POST /api/vehicles`, `DELETE /api/vehicles/<id>`
- `GET /api/parking/slots`, `GET /api/parking/recommend`
- `POST /api/parking/reserve`, `GET /api/reservations`, `POST /api/reservations/<id>/cancel`
- `POST /api/parking/entry`, `POST /api/parking/exit`
- `GET /api/analytics/summary`, `GET /api/analytics/daily`
- `POST /api/ml/train`, `GET /api/ml/predict`, `GET /api/ml/patterns`, `GET /api/ml/anomalies`
- `POST /api/ai/assistant`, `POST /api/anpr`
- `GET /api/notifications`, `GET /api/admin/users`, `GET /api/admin/activity`
- `GET /api/admin/export/sessions.csv`

## Testing

```bash
python -m unittest discover -s tests -v
```
