# CampusPark V4.5: college email required

Registration only accepts addresses ending in exactly `@cambridge.edu.in` (case-insensitive, spaces trimmed). Look-alikes such as `x@cambridge.edu.in.evil.com`, `x@mail.cambridge.edu.in` and `a@b@cambridge.edu.in` are rejected. The check runs in the portal form and again on the server, so it cannot be bypassed. The domain can be changed with `COLLEGE_EMAIL_DOMAIN` in `.env`. Existing accounts are not affected.

# CampusPark V4.4: simpler wording

Removed the "1 min = 1.5 s" text and the repeated "(simulated)" and "(real time)" tags. The map now shows one "demo clock", a one-line demo note, and 👤 for portal bookings. Forecast rows are labelled with the demo clock. Behaviour is unchanged.

# CampusPark V4.3: simpler dashboard, one way to reserve, honest forecasts

- **Removed** the Tests and Design concepts tabs from the dashboard (`js/tests.js` and `js/syllabus.js` deleted). Automated tests remain in `tests/`.
- **One way to reserve.** The map's account-less "Suggest and reserve" is now "Suggest a slot": it never holds anything and links to the Student Portal, pre-filling zone, slot type and vehicle. All reservations are real, tracked, 10-real-minute bookings. The plate-scan and role fields that only served the old quick-hold were removed from the map.
- **Portal:** the hold timer turns red with a warning under 2 minutes.
- **Admin forecast fixed (was misleading).** Forecast rows were labelled with real clock times, but the Random Forest runs on the simulated campus clock. They are now labelled "simulated_campus_time" (e.g. Fri 16:00) with a note saying the model was trained on simulated traffic.
- **Verified** with scikit-learn 1.10.0: train, predict, patterns and anomalies all return results and the admin page shows no errors.

# CampusPark V4.2: reservations now stay reserved, and the map tells the truth

## The bug you reported
A slot reserved in the Student Portal turned orange on the live map for about 2 seconds, then went green again, even though the database still held it for 10 minutes.

Two causes combined:
1. The map re-read slots from the database with `since = 0`, and its simulator expired any hold older than 10 **simulated** minutes. The simulator clock runs 1 minute every 1.5 s, so 10 "minutes" is 15 real seconds, and with `since = 0` the hold looked ancient and was dropped on the first tick.
2. The map only read the database once at page load, so a booking made in the portal never appeared on an already-open map, and a map that hid it could be re-opened onto a stale picture. Two sources of truth disagreed.

## What changed
| Area | Change |
|---|---|
| Source of truth | SQLite decides every slot owned by an account (`user_id` set). `PUT /api/snapshot` can no longer change such a slot, and a browser that thinks a slot is account-owned cannot resurrect it after cancel or expiry. Simulator cars are still stored, but they now free correctly (previously they stuck as busy forever). |
| Map | Re-reads the database every second. Portal bookings appear within about a second, show a 👤 marker and a live real-time countdown, and disappear the moment they are cancelled, expire, or end. They are read-only on the map (arrival and checkout happen in the portal). |
| Hold timer | 10 **real** minutes everywhere. Map quick-holds carry a real expiry stored in the database, so the server expires them even if the tab is closed. |
| Simulator | Only fills genuinely free slots. It no longer consumes reservations, and never checks out a real session. |
| Portal | New "My booking" card with a live countdown, **I have arrived**, **Cancel** and **Check out** (uses the existing `/api/parking/entry` and `/api/parking/exit`). Search results refresh after every booking, and reserving is disabled while you already have a booking. Full status history (Reserved, Parked, Completed, Cancelled, Expired). |
| Honest labels | Map header says "simulated campus clock (1 min = 1.5 s)". Revenue, vehicles served, fees and database panel are labelled simulated. A note on the map explains which slots are real (👤) and which come from the sensor simulator. Portal plates are partly masked on the public map. |
| API | `GET /api/parking/my-session` (new). `/api/snapshot` now returns `real`, `held_until` and `server_time`. |

## Tests
- `tests/e2e_reservation_flow.js` (new, 20 checks in a real browser): map open before booking, no reload needed; slot stays reserved through the old 15 s failure window and a map reload; countdown; arrival, checkout, cancel and server-side expiry all reflected on the map; map quick-hold lasts past 30 s; no console errors. All pass.
- Existing 18 browser unit tests and 7 Python tests still pass.

## Known limits (unchanged, by design for a prototype)
- Cars on the map that are not marked 👤 are simulated. The database remembers them so the portal cannot book an occupied slot, but they are not real vehicles.
- Visitors cannot use the portal (accounts are student, staff or admin), so portal parking is always free; visitor pricing only applies to simulated traffic.
- Saved ML models need scikit-learn 1.10.x (see V4.1 note); the reservation flow does not depend on them.

# CampusPark V4.1: corrections

Fixes applied after a full check of CampusPark-V4.zip.

| # | Problem found | Fix |
|---|---|---|
| 1 | Saved ML models need scikit-learn 1.10.x; `requirements.txt` allowed 1.4 to <2, and a mismatch gave the cryptic error `__cinit__() takes exactly 3 positional arguments`. | `requirements.txt` now pins `scikit-learn>=1.10,<1.11`. `ml_service.py` checks the version before loading any model and returns a readable reason (`_check_sklearn`). |
| 2 | Shipped database had all 72 slots occupied (no recommendations possible) and only 6 plates reused across all slots. | `campuspark.db` is now a clean demo database: all slots free, no user accounts, history kept for the ML tools. The simulator (`js/simulator.js`) now generates a unique plate for every parked vehicle. |
| 3 | Simulated minutes were stored as 1970 dates. | New `backend/simclock.py`: simulated minute 0 = 2026-01-01 (a Thursday, like 1970-01-01, so weekday features are unchanged). `app.py` uses it, the three legacy-fallback conversions in `ml_service.py` use it (they also had a minutes-versus-seconds bug), and `init_db()` migrates old 1970 rows automatically and safely (`migrate_epoch_dates`). |
| 4 | Tests and Design concepts tabs existed in `index.html` but were not wired. | `js/app.js` imports `tests.js` and `syllabus.js` and lists both tabs. Four V4 rows were added to the syllabus map. |
| 5 | Housekeeping. | Removed `campuspark_backup.db`, `ml_service_backup.py`, `ml_service_before_live_fix.py`, `occupancy_dataset_backup.csv` (identical copy) and the older, misspelled `enerate_56day_simulation.mjs`. Removed `__pycache__`. Removed the BOM and CRLF from `package.json`. The app now prints a warning when the default `SECRET_KEY` is in use. |

New tests: `tests/test_simclock.py` (4 tests). Not changed: all ML models, datasets (except the removed duplicate), training scripts and `random_forest.pkl`.
