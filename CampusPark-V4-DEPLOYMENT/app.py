import os
import csv
import io
import json
import sqlite3
import tempfile

from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import Flask, jsonify, request, session, send_from_directory, Response
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

from backend.db import init_db, connect, rows
from backend.simclock import sim_datetime
from backend.services.ml_service import (
    train_occupancy,
    predict_occupancy,
    cluster_patterns,
    detect_anomalies
)
from backend.services.assistant_service import interpret
from backend.services.ocr_service import read_plate


# ============================================================
# APPLICATION SETUP
# ============================================================

ROOT = Path(__file__).resolve().parent

load_dotenv(ROOT / '.env')

app = Flask(__name__, static_folder='.', static_url_path='')

app.secret_key = os.getenv(
    'SECRET_KEY',
    'dev-only-change-this-secret-before-deployment'
)
if app.secret_key == 'dev-only-change-this-secret-before-deployment':
    print('WARNING: default SECRET_KEY in use. Copy .env.example to .env and set a long random SECRET_KEY.')

CORS(
    app,
    supports_credentials=True,
    origins=os.getenv(
        'CAMPUSPARK_CORS_ORIGINS',
        'http://localhost:8000'
    ).split(',')
)

# Only college addresses may register. Change the domain in .env (COLLEGE_EMAIL_DOMAIN) if needed.
COLLEGE_EMAIL_DOMAIN = os.getenv('COLLEGE_EMAIL_DOMAIN', 'cambridge.edu.in').strip().lower().lstrip('@')

init_db()


# ============================================================
# COMMON HELPERS
# ============================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def current_user():
    return session.get('user')


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not current_user():
            return jsonify({'error': 'Authentication required'}), 401
        return fn(*a, **kw)
    return wrapper


def roles(*allowed):
    def deco(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if current_user().get('role') not in allowed:
                return jsonify({
                    'error': 'Insufficient permissions'
                }), 403
            return fn(*a, **kw)
        return wrapper
    return deco


def log_action(user_id, action, details=''):
    with connect() as con:
        con.execute(
            '''
            INSERT INTO activity_logs(user_id, action, details)
            VALUES (?, ?, ?)
            ''',
            (user_id, action, details)
        )


def fee_for(minutes, role, veh):
    if role in ('student', 'staff'):
        return 0

    rate = 20 if veh == '4w' else 5
    return round(max(1, (minutes + 59) // 60) * rate, 2)


def api_error(message, code=400):
    return jsonify({'error': message}), code


# ============================================================
# PARKING STATE SYNCHRONIZATION
# DATABASE IS THE SOURCE OF TRUTH
# ============================================================

def synchronize_parking_slots(con):
    """
    Synchronize parking_slots with reservations and parking_sessions.

    Rules:
    - A valid reserved reservation means the slot is held.
    - An active parking session means the slot is busy.
    - Expired reservations release their held slots.
    - A stale frontend snapshot cannot override these states.
    """

    now = now_iso()

    # --------------------------------------------------------
    # 1. Expire overdue reservations
    # --------------------------------------------------------

    expired = con.execute(
        '''
        SELECT id, user_id, slot_id
        FROM reservations
        WHERE status='reserved'
          AND expires_at <= ?
        ''',
        (now,)
    ).fetchall()

    for reservation in expired:

        con.execute(
            '''
            UPDATE reservations
            SET status='expired'
            WHERE id=?
              AND status='reserved'
            ''',
            (reservation['id'],)
        )

        # Release only if no active session or other valid
        # reservation owns the same slot.

        con.execute(
            '''
            UPDATE parking_slots
            SET state='free',
                user_id=NULL,
                plate=NULL,
                held_until=NULL,
                updated_at=?
            WHERE id=?
              AND state='held'
              AND user_id=?
              AND NOT EXISTS (
                  SELECT 1
                  FROM parking_sessions ps
                  WHERE ps.slot_id=parking_slots.id
                    AND ps.status='active'
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM reservations r
                  WHERE r.slot_id=parking_slots.id
                    AND r.status='reserved'
                    AND r.expires_at > ?
              )
            ''',
            (
                now,
                reservation['slot_id'],
                reservation['user_id'],
                now
            )
        )

    # Quick holds made on the live map have no account behind them (user_id NULL).
    # They carry a real-time held_until, so the server expires them even if the
    # browser that created them was closed.
    con.execute(
        '''
        UPDATE parking_slots
        SET state='free', plate=NULL, held_until=NULL, updated_at=?
        WHERE state='held'
          AND user_id IS NULL
          AND held_until IS NOT NULL
          AND held_until <= ?
        ''',
        (now, now)
    )

    # --------------------------------------------------------
    # 2. Active parking sessions take priority
    # --------------------------------------------------------

    con.execute(
        '''
        UPDATE parking_slots
        SET state='busy',
            user_id=(
                SELECT ps.user_id
                FROM parking_sessions ps
                WHERE ps.slot_id=parking_slots.id
                  AND ps.status='active'
                ORDER BY ps.id DESC
                LIMIT 1
            ),
            plate=(
                SELECT ps.plate
                FROM parking_sessions ps
                WHERE ps.slot_id=parking_slots.id
                  AND ps.status='active'
                ORDER BY ps.id DESC
                LIMIT 1
            ),
            held_until=NULL,
            updated_at=?
        WHERE EXISTS (
            SELECT 1
            FROM parking_sessions ps
            WHERE ps.slot_id=parking_slots.id
              AND ps.status='active'
        )
        ''',
        (now,)
    )

    # --------------------------------------------------------
    # 3. Restore valid reservations to held state
    # --------------------------------------------------------

    con.execute(
        '''
        UPDATE parking_slots
        SET state='held',
            user_id=(
                SELECT r.user_id
                FROM reservations r
                WHERE r.slot_id=parking_slots.id
                  AND r.status='reserved'
                  AND r.expires_at > ?
                ORDER BY r.id DESC
                LIMIT 1
            ),
            plate=COALESCE(
                (
                    SELECT v.plate
                    FROM reservations r
                    LEFT JOIN vehicles v ON v.id=r.vehicle_id
                    WHERE r.slot_id=parking_slots.id
                      AND r.status='reserved'
                      AND r.expires_at > ?
                    ORDER BY r.id DESC
                    LIMIT 1
                ),
                parking_slots.plate
            ),
            held_until=(
                SELECT r.expires_at
                FROM reservations r
                WHERE r.slot_id=parking_slots.id
                  AND r.status='reserved'
                  AND r.expires_at > ?
                ORDER BY r.id DESC
                LIMIT 1
            ),
            updated_at=?
        WHERE EXISTS (
            SELECT 1
            FROM reservations r
            WHERE r.slot_id=parking_slots.id
              AND r.status='reserved'
              AND r.expires_at > ?
        )
        AND NOT EXISTS (
            SELECT 1
            FROM parking_sessions ps
            WHERE ps.slot_id=parking_slots.id
              AND ps.status='active'
        )
        ''',
        (now, now, now, now, now)
    )


def get_database_slots(con):
    """
    Return canonical slot information directly from SQLite.

    `real` is True when a signed-in account owns the slot (portal reservation
    or live parking session). Real slots are controlled only by the server.
    `held_until` is a real-clock ISO timestamp. `since`/`role` for simulated
    cars are only meaningful to the browser simulator and come from meta.
    """

    m = con.execute("SELECT v FROM meta WHERE k='sim_slots'").fetchone()
    try:
        sim = json.loads(m['v']) if m else {}
    except ValueError:
        sim = {}

    out = []
    for r in con.execute(
        '''
        SELECT s.*, u.role AS owner_role
        FROM parking_slots s
        LEFT JOIN users u ON u.id = s.user_id
        ORDER BY s.zone_id, s.id
        '''
    ):
        real = r['user_id'] is not None
        extra = {} if real else sim.get(r['id'], {})
        out.append({
            'id': r['id'],
            'zone': r['zone_id'],
            'veh': r['vehicle_type'],
            'type': r['slot_type'],
            'state': r['state'],
            'plate': r['plate'],
            'role': r['owner_role'] if real else extra.get('role'),
            'since': extra.get('since', 0),
            'real': real,
            'held_until': r['held_until'],
        })
    return out


# ============================================================
# BASIC ROUTES
# ============================================================

@app.get('/')
def home():
    return send_from_directory(ROOT, 'index.html')


@app.get('/admin')
def admin_page():
    return send_from_directory(ROOT, 'admin.html')


@app.get('/api/health')
def health():
    return jsonify({
        'ok': True,
        'db': 'sqlite',
        'ml': 'scikit-learn',
        'authenticated': bool(current_user())
    })


# ============================================================
# V3 COMPATIBILITY API
# ============================================================

@app.get('/api/snapshot')
def snapshot():

    with connect() as con:

        synchronize_parking_slots(con)

        meta = con.execute(
            '''
            SELECT k,v
            FROM meta
            WHERE k='state'
            '''
        ).fetchall()

        values = {r['k']: r['v'] for r in meta}

        # Always use the database instead of stale legacy_slots.

        slots = get_database_slots(con)

        return jsonify({
            'slots': slots or None,
            'state': json.loads(values['state'])
            if 'state' in values else None,
            'server_time': now_iso()
        })


@app.put('/api/snapshot')
def put_snapshot():
    """
    Receive the live map's simulated traffic.

    Rules (the database stays the source of truth):
    - A slot owned by an account (user_id set) is NEVER changed from here.
    - A slot the browser itself marks `real` is also left alone, so a stale
      browser cannot resurrect a reservation the server already cancelled or expired.
    - Everything else (software-sensor cars and map quick-holds) is stored,
      including the real-clock expiry of quick-holds.
    """

    data = request.get_json(force=True)
    slots = data.get('slots') or []
    zone_names = {'A': 'Main Block', 'B': 'Library', 'C': 'Hostel Gate'}

    with connect() as con:

        con.execute('BEGIN IMMEDIATE')

        owned = {
            r['id'] for r in con.execute(
                'SELECT id FROM parking_slots WHERE user_id IS NOT NULL'
            )
        }
        sim_extra = {}

        for s in slots:

            slot_id = s.get('id')
            if not slot_id:
                continue

            zone = s.get('zone') or 'A'

            con.execute(
                'INSERT OR IGNORE INTO parking_zones(id,name) VALUES(?,?)',
                (zone, zone_names.get(zone, zone))
            )

            if slot_id in owned or s.get('real'):
                # Make sure the row exists, but never touch its state.
                con.execute(
                    '''
                    INSERT OR IGNORE INTO parking_slots(
                        id, zone_id, vehicle_type, slot_type, state, updated_at
                    ) VALUES(?,?,?,?,?,?)
                    ''',
                    (slot_id, zone, s.get('veh', '4w'),
                     s.get('type', 'std'), 'free', now_iso())
                )
                continue

            state = s.get('state', 'free')
            if state not in ('free', 'held', 'busy', 'down'):
                state = 'free'
            held_until = s.get('held_until') if state == 'held' else None

            con.execute(
                '''
                INSERT INTO parking_slots(
                    id, zone_id, vehicle_type, slot_type,
                    state, plate, held_until, updated_at
                )
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    zone_id=excluded.zone_id,
                    vehicle_type=excluded.vehicle_type,
                    slot_type=excluded.slot_type,
                    state=excluded.state,
                    plate=excluded.plate,
                    held_until=excluded.held_until,
                    updated_at=excluded.updated_at
                ''',
                (slot_id, zone, s.get('veh', '4w'), s.get('type', 'std'),
                 state, s.get('plate'), held_until, now_iso())
            )

            if state != 'free':
                sim_extra[slot_id] = {
                    'since': s.get('since', 0),
                    'role': s.get('role')
                }

        con.execute(
            "INSERT OR REPLACE INTO meta(k,v) VALUES('sim_slots',?)",
            (json.dumps(sim_extra),)
        )

        if 'state' in data:
            con.execute(
                "INSERT OR REPLACE INTO meta(k,v) VALUES('state',?)",
                (json.dumps(data['state']),)
            )

        synchronize_parking_slots(con)

    return jsonify({'ok': True})


# ============================================================
# SAMPLES
# ============================================================

@app.get('/api/samples')
def get_samples():
    return jsonify(
        rows('SELECT veh,t,pct FROM samples ORDER BY t')
    )


@app.post('/api/samples')
def post_samples():

    data = request.get_json(force=True)

    data = data if isinstance(data, list) else [data]

    with connect() as con:

        for x in data:

            con.execute(
                '''
                INSERT OR REPLACE INTO samples(veh,t,pct)
                VALUES(?,?,?)
                ''',
                (
                    x['veh'],
                    int(x['t']),
                    float(x['pct'])
                )
            )

            dt = sim_datetime(x['t']).isoformat()

            con.execute(
                '''
                INSERT INTO occupancy_history(
                    zone_id,
                    vehicle_type,
                    observed_at,
                    occupied,
                    capacity,
                    occupancy_pct
                )
                VALUES(NULL,?,?,?,?,?)
                ''',
                (
                    x['veh'],
                    dt,
                    round(float(x['pct'])),
                    100,
                    float(x['pct'])
                )
            )

    return jsonify({'ok': True})


# ============================================================
# SESSIONS COMPATIBILITY
# ============================================================

@app.get('/api/sessions')
def get_sessions():

    lim = min(
        int(request.args.get('limit', 1000)),
        20000
    )

    return jsonify(
        rows(
            '''
            SELECT
                plate,
                slot_id AS slot,
                vehicle_type AS veh,
                role,
                CAST(strftime('%s',entry_at)/60 AS INTEGER) AS t_in,
                CAST(strftime('%s',exit_at)/60 AS INTEGER) AS t_out,
                duration_minutes AS mins,
                fee
            FROM parking_sessions
            ORDER BY id DESC
            LIMIT ?
            ''',
            (lim,)
        )
        +
        rows(
            '''
            SELECT plate,slot,veh,role,t_in,t_out,mins,fee
            FROM sessions
            ORDER BY id DESC
            LIMIT ?
            ''',
            (lim,)
        )
    )


@app.post('/api/sessions')
def post_sessions():

    data = request.get_json(force=True)

    data = data if isinstance(data, list) else [data]

    with connect() as con:

        for x in data:

            con.execute(
                '''
                INSERT INTO sessions(
                    plate,slot,veh,role,t_in,t_out,mins,fee
                )
                VALUES(?,?,?,?,?,?,?,?)
                ''',
                (
                    x.get('plate'),
                    x.get('slot'),
                    x.get('veh'),
                    x.get('role'),
                    x.get('t_in'),
                    x.get('t_out'),
                    x.get('mins'),
                    x.get('fee', 0)
                )
            )

    return jsonify({'ok': True})


@app.get('/api/stats')
def stats():

    with connect() as con:

        synchronize_parking_slots(con)

        a = con.execute(
            '''
            SELECT COUNT(*) n, COALESCE(SUM(fee),0) revenue
            FROM sessions
            '''
        ).fetchone()

        b = [
            dict(r)
            for r in con.execute(
                '''
                SELECT
                    role,
                    veh,
                    COUNT(*) n,
                    ROUND(AVG(mins),1) avg_mins,
                    SUM(fee) revenue
                FROM sessions
                GROUP BY role,veh
                ORDER BY n DESC
                '''
            )
        ]

        c = con.execute(
            "SELECT COUNT(*) n FROM parking_slots WHERE state='free'"
        ).fetchone()

        modern = con.execute(
            '''
            SELECT COUNT(*) n, COALESCE(SUM(fee),0) revenue
            FROM parking_sessions
            WHERE status='completed'
            '''
        ).fetchone()

    return jsonify({
        'total': a['n'] + modern['n'],
        'revenue': a['revenue'] + modern['revenue'],
        'by_role': b,
        'available_slots': c['n']
    })


@app.delete('/api/all')
def clear_all():

    with connect() as con:

        for table in (
            'parking_slots',
            'meta',
            'samples',
            'sessions',
            'occupancy_history',
            'reservations',
            'parking_sessions',
            'payments',
            'violations',
            'notifications'
        ):
            con.execute('DELETE FROM ' + table)

    return jsonify({'ok': True})


# ============================================================
# AUTHENTICATION
# ============================================================

@app.post('/api/auth/register')
def register():

    d = request.get_json(force=True)

    name = (d.get('name') or '').strip()
    email = (d.get('email') or '').strip().lower()
    password = d.get('password') or ''

    role = d.get('role', 'student')

    if not name or '@' not in email or len(password) < 8:
        return api_error(
            'Enter a name, your college email and a password of at least 8 characters.'
        )

    # Exactly one "@" and the domain must match exactly, so
    # name@cambridge.edu.in.evil.com and name@mail.cambridge.edu.in are rejected.
    local, _, domain = email.rpartition('@')
    if not local or '@' in local or ' ' in email or domain != COLLEGE_EMAIL_DOMAIN:
        return api_error(
            f'Use your college email address ending in @{COLLEGE_EMAIL_DOMAIN}.'
        )

    if role not in ('student', 'staff'):
        return api_error(
            'Self-registration is limited to student and staff accounts.'
        )

    try:

        with connect() as con:

            cur = con.execute(
                '''
                INSERT INTO users(name,email,password_hash,role)
                VALUES(?,?,?,?)
                ''',
                (
                    name,
                    email,
                    generate_password_hash(password),
                    role
                )
            )

            uid = cur.lastrowid

    except sqlite3.IntegrityError:

        return api_error(
            'An account with this email already exists.',
            409
        )

    session['user'] = {
        'id': uid,
        'name': name,
        'email': email,
        'role': role
    }

    log_action(uid, 'register', 'Account created')

    return jsonify({
        'ok': True,
        'user': session['user']
    }), 201


@app.post('/api/auth/login')
def login():

    d = request.get_json(force=True)

    email = (d.get('email') or '').strip().lower()

    user = rows(
        'SELECT * FROM users WHERE email=? AND active=1',
        (email,)
    )

    if (
        not user
        or not check_password_hash(
            user[0]['password_hash'],
            d.get('password') or ''
        )
    ):
        return api_error(
            'Invalid email or password.',
            401
        )

    u = user[0]

    session.clear()

    session['user'] = {
        'id': u['id'],
        'name': u['name'],
        'email': u['email'],
        'role': u['role']
    }

    log_action(u['id'], 'login')

    return jsonify({
        'ok': True,
        'user': session['user']
    })


@app.post('/api/auth/logout')
def logout():
    session.clear()
    return jsonify({'ok': True})


@app.get('/api/auth/me')
def me():
    return jsonify({'user': current_user()})


# ============================================================
# VEHICLES
# ============================================================

@app.get('/api/vehicles')
@login_required
def list_vehicles():

    return jsonify(
        rows(
            'SELECT * FROM vehicles WHERE user_id=? ORDER BY id DESC',
            (current_user()['id'],)
        )
    )


@app.post('/api/vehicles')
@login_required
def add_vehicle():

    d = request.get_json(force=True)

    plate = ''.join(
        c for c in (d.get('plate') or '').upper()
        if c.isalnum()
    )

    vt = d.get('vehicle_type')

    if not plate or vt not in ('2w', '4w'):
        return api_error(
            'Valid plate and vehicle_type (2w/4w) are required.'
        )

    try:

        with connect() as con:

            cur = con.execute(
                '''
                INSERT INTO vehicles(
                    user_id,plate,vehicle_type,is_ev
                )
                VALUES(?,?,?,?)
                ''',
                (
                    current_user()['id'],
                    plate,
                    vt,
                    int(bool(d.get('is_ev')))
                )
            )

    except sqlite3.IntegrityError:

        return api_error(
            'This registration number is already registered.',
            409
        )

    log_action(
        current_user()['id'],
        'vehicle_added',
        plate
    )

    return jsonify({
        'ok': True,
        'id': cur.lastrowid,
        'plate': plate
    }), 201


@app.delete('/api/vehicles/<int:vehicle_id>')
@login_required
def delete_vehicle(vehicle_id):

    with connect() as con:

        con.execute(
            '''
            DELETE FROM vehicles
            WHERE id=? AND user_id=?
            ''',
            (
                vehicle_id,
                current_user()['id']
            )
        )

    return jsonify({'ok': True})


# ============================================================
# PARKING SLOT INVENTORY
# ============================================================

@app.get('/api/parking/slots')
def list_slots():

    with connect() as con:

        synchronize_parking_slots(con)

        where = []
        args = []

        for key, col in [
            ('zone', 'zone_id'),
            ('vehicle_type', 'vehicle_type'),
            ('state', 'state')
        ]:

            if request.args.get(key):
                where.append(col + '=?')
                args.append(request.args[key])

        sql = '''
            SELECT s.*,z.name AS zone_name
            FROM parking_slots s
            LEFT JOIN parking_zones z ON z.id=s.zone_id
        '''

        if where:
            sql += ' WHERE ' + ' AND '.join(where)

        return jsonify(
            [
                dict(r)
                for r in con.execute(
                    sql + ' ORDER BY zone_id,id',
                    args
                )
            ]
        )


@app.get('/api/parking/recommend')
def recommend():

    vt = request.args.get('vehicle_type', '4w')
    zone = request.args.get('zone')
    st = request.args.get('slot_type', 'std')

    with connect() as con:

        synchronize_parking_slots(con)

        sql = '''
            SELECT *
            FROM parking_slots
            WHERE state='free'
              AND vehicle_type=?
              AND slot_type=?
        '''

        args = [vt, st]

        if zone:
            sql += ' AND zone_id=?'
            args.append(zone)

        found = [
            dict(r)
            for r in con.execute(
                sql + ' ORDER BY zone_id,id LIMIT 10',
                args
            )
        ]

    return jsonify({
        'recommendations': found,
        'count': len(found)
    })


# ============================================================
# RESERVATION SYSTEM
# ONE ACTIVE RESERVATION PER USER
# ============================================================

@app.post('/api/parking/reserve')
@login_required
def reserve_slot():

    d = request.get_json(force=True)

    slot_id = d.get('slot_id')
    user = current_user()['id']

    now = now_iso()

    expiry = (
        datetime.now(timezone.utc)
        + timedelta(minutes=10)
    ).isoformat()

    with connect() as con:

        con.execute('BEGIN IMMEDIATE')

        synchronize_parking_slots(con)

        # Check existing reservation.

        existing_reservation = con.execute(
            '''
            SELECT id
            FROM reservations
            WHERE user_id=?
              AND (
                  status='active'
                  OR (
                      status='reserved'
                      AND expires_at > ?
                  )
              )
            LIMIT 1
            ''',
            (user, now)
        ).fetchone()

        if existing_reservation:
            return api_error(
                'You already have an active reservation. '
                'Cancel it before booking another parking slot.',
                409
            )

        # Check existing parking session.

        existing_session = con.execute(
            '''
            SELECT id
            FROM parking_sessions
            WHERE user_id=?
              AND status='active'
            LIMIT 1
            ''',
            (user,)
        ).fetchone()

        if existing_session:
            return api_error(
                'You are already using a parking slot. '
                'Complete your current parking session before booking again.',
                409
            )

        if not slot_id:
            return api_error(
                'A parking slot ID is required.'
            )

        slot = con.execute(
            'SELECT * FROM parking_slots WHERE id=?',
            (slot_id,)
        ).fetchone()

        if not slot:
            return api_error(
                'Parking slot not found.',
                404
            )

        if slot['state'] != 'free':
            return api_error(
                'Slot is no longer available.',
                409
            )

        vehicle = None

        if d.get('vehicle_id'):

            vehicle = con.execute(
                '''
                SELECT *
                FROM vehicles
                WHERE id=? AND user_id=?
                ''',
                (
                    d.get('vehicle_id'),
                    user
                )
            ).fetchone()

            if not vehicle:
                return api_error(
                    'Registered vehicle not found.',
                    404
                )

        if vehicle and vehicle['vehicle_type'] != slot['vehicle_type']:
            return api_error(
                'Vehicle type does not match this slot.'
            )

        # Atomically hold the slot.

        updated = con.execute(
            '''
            UPDATE parking_slots
            SET state='held',
                user_id=?,
                plate=?,
                held_until=?,
                updated_at=?
            WHERE id=?
              AND state='free'
            ''',
            (
                user,
                vehicle['plate'] if vehicle else None,
                expiry,
                now,
                slot_id
            )
        )

        if updated.rowcount == 0:
            return api_error(
                'Slot was just reserved by another user.',
                409
            )

        cur = con.execute(
            '''
            INSERT INTO reservations(
                user_id,
                vehicle_id,
                slot_id,
                starts_at,
                expires_at
            )
            VALUES(?,?,?,?,?)
            ''',
            (
                user,
                vehicle['id'] if vehicle else None,
                slot_id,
                now,
                expiry
            )
        )

    log_action(user, 'slot_reserved', slot_id)

    return jsonify({
        'ok': True,
        'reservation_id': cur.lastrowid,
        'slot_id': slot_id,
        'expires_at': expiry
    }), 201


@app.get('/api/reservations')
@login_required
def reservations():

    with connect() as con:

        synchronize_parking_slots(con)

        return jsonify(
            [
                dict(r)
                for r in con.execute(
                    '''
                    SELECT
                        r.*,
                        s.zone_id,
                        s.slot_type,
                        v.plate
                    FROM reservations r
                    JOIN parking_slots s ON s.id=r.slot_id
                    LEFT JOIN vehicles v ON v.id=r.vehicle_id
                    WHERE r.user_id=?
                    ORDER BY r.id DESC
                    ''',
                    (current_user()['id'],)
                )
            ]
        )


@app.get('/api/parking/my-session')
@login_required
def my_session():
    """The signed-in user's active parking session (or null), plus server time."""

    with connect() as con:

        synchronize_parking_slots(con)

        row = con.execute(
            '''
            SELECT ps.id, ps.slot_id, ps.plate, ps.entry_at, ps.role,
                   ps.vehicle_type, s.zone_id
            FROM parking_sessions ps
            JOIN parking_slots s ON s.id = ps.slot_id
            WHERE ps.user_id=? AND ps.status='active'
            ORDER BY ps.id DESC LIMIT 1
            ''',
            (current_user()['id'],)
        ).fetchone()

    return jsonify({'session': dict(row) if row else None,
                    'server_time': now_iso()})


@app.post('/api/reservations/<int:rid>/cancel')
@login_required
def cancel_reservation(rid):

    user = current_user()['id']

    with connect() as con:

        con.execute('BEGIN IMMEDIATE')

        r = con.execute(
            '''
            SELECT *
            FROM reservations
            WHERE id=? AND user_id=?
            ''',
            (rid, user)
        ).fetchone()

        if not r or r['status'] != 'reserved':
            return api_error(
                'Active reservation not found.',
                404
            )

        con.execute(
            '''
            UPDATE reservations
            SET status='cancelled'
            WHERE id=? AND user_id=?
            ''',
            (rid, user)
        )

        con.execute(
            '''
            UPDATE parking_slots
            SET state='free',
                user_id=NULL,
                plate=NULL,
                held_until=NULL,
                updated_at=?
            WHERE id=?
              AND user_id=?
              AND state='held'
            ''',
            (
                now_iso(),
                r['slot_id'],
                user
            )
        )

    log_action(
        user,
        'reservation_cancelled',
        str(r['slot_id'])
    )

    return jsonify({'ok': True})


# ============================================================
# PARKING ENTRY
# ============================================================

@app.post('/api/parking/entry')
@login_required
def parking_entry():

    d = request.get_json(force=True)

    slot_id = d.get('slot_id')
    user = current_user()['id']

    plate = ''.join(
        c for c in (d.get('plate') or '').upper()
        if c.isalnum()
    )

    if not slot_id:
        return api_error('A slot ID is required.')

    with connect() as con:

        con.execute('BEGIN IMMEDIATE')

        synchronize_parking_slots(con)

        existing_session = con.execute(
            '''
            SELECT id
            FROM parking_sessions
            WHERE user_id=?
              AND status='active'
            LIMIT 1
            ''',
            (user,)
        ).fetchone()

        if existing_session:
            return api_error(
                'You already have an active parking session.',
                409
            )

        slot = con.execute(
            'SELECT * FROM parking_slots WHERE id=?',
            (slot_id,)
        ).fetchone()

        if not slot or slot['state'] not in ('held', 'free'):
            return api_error(
                'Slot is not available for entry.',
                409
            )

        if slot['state'] == 'held':

            if slot['user_id'] != user:
                return api_error(
                    'This reservation belongs to another user.',
                    403
                )

            reservation = con.execute(
                '''
                SELECT *
                FROM reservations
                WHERE slot_id=?
                  AND user_id=?
                  AND status='reserved'
                  AND expires_at > ?
                ORDER BY id DESC
                LIMIT 1
                ''',
                (
                    slot_id,
                    user,
                    now_iso()
                )
            ).fetchone()

            if not reservation:
                return api_error(
                    'Valid reservation not found. Please book again.',
                    409
                )

        else:

            pending = con.execute(
                '''
                SELECT id
                FROM reservations
                WHERE user_id=?
                  AND status='reserved'
                  AND expires_at > ?
                LIMIT 1
                ''',
                (
                    user,
                    now_iso()
                )
            ).fetchone()

            if pending:
                return api_error(
                    'You already have a reserved parking slot. '
                    'Use that slot or cancel your reservation first.',
                    409
                )

        vehicle = None

        if plate:

            vehicle = con.execute(
                '''
                SELECT *
                FROM vehicles
                WHERE plate=? AND user_id=?
                ''',
                (
                    plate,
                    user
                )
            ).fetchone()

        role = current_user()['role']

        final_plate = (
            plate
            or slot['plate']
            or 'UNKNOWN'
        )

        cur = con.execute(
            '''
            INSERT INTO parking_sessions(
                user_id,
                vehicle_id,
                plate,
                slot_id,
                vehicle_type,
                role,
                entry_at
            )
            VALUES(?,?,?,?,?,?,?)
            ''',
            (
                user,
                vehicle['id'] if vehicle else None,
                final_plate,
                slot_id,
                slot['vehicle_type'],
                role,
                now_iso()
            )
        )

        con.execute(
            '''
            UPDATE parking_slots
            SET state='busy',
                plate=?,
                user_id=?,
                held_until=NULL,
                updated_at=?
            WHERE id=?
            ''',
            (
                final_plate,
                user,
                now_iso(),
                slot_id
            )
        )

        con.execute(
            '''
            UPDATE reservations
            SET status='active'
            WHERE slot_id=?
              AND user_id=?
              AND status='reserved'
            ''',
            (
                slot_id,
                user
            )
        )

    log_action(user, 'parking_entry', slot_id)

    return jsonify({
        'ok': True,
        'session_id': cur.lastrowid
    }), 201


# ============================================================
# PARKING EXIT AND PAYMENTS
# ============================================================

@app.post('/api/parking/exit')
@login_required
def parking_exit():

    d = request.get_json(force=True)

    sid = d.get('session_id')

    with connect() as con:

        con.execute('BEGIN IMMEDIATE')

        s = con.execute(
            '''
            SELECT *
            FROM parking_sessions
            WHERE id=?
              AND status='active'
            ''',
            (sid,)
        ).fetchone()

        if not s:
            return api_error(
                'Active parking session not found.',
                404
            )

        if (
            current_user()['role'] != 'admin'
            and s['user_id'] != current_user()['id']
        ):
            return api_error(
                "You cannot close another user's parking session.",
                403
            )

        entry = datetime.fromisoformat(s['entry_at'])

        mins = max(
            0,
            int(
                (
                    datetime.now(timezone.utc) - entry
                ).total_seconds() // 60
            )
        )

        fee = fee_for(
            mins,
            s['role'],
            s['vehicle_type']
        )

        exit_time = now_iso()

        con.execute(
            '''
            UPDATE parking_sessions
            SET exit_at=?,
                duration_minutes=?,
                fee=?,
                status='completed'
            WHERE id=?
            ''',
            (
                exit_time,
                mins,
                fee,
                sid
            )
        )

        con.execute(
            '''
            UPDATE reservations
            SET status='completed'
            WHERE user_id=?
              AND slot_id=?
              AND status='active'
            ''',
            (
                s['user_id'],
                s['slot_id']
            )
        )

        con.execute(
            '''
            UPDATE parking_slots
            SET state='free',
                plate=NULL,
                user_id=NULL,
                held_until=NULL,
                updated_at=?
            WHERE id=?
            ''',
            (
                exit_time,
                s['slot_id']
            )
        )

        pay = con.execute(
            '''
            INSERT INTO payments(session_id,amount,status)
            VALUES(?,?,?)
            ''',
            (
                sid,
                fee,
                'paid' if fee == 0 else 'pending'
            )
        )

    log_action(
        s['user_id'],
        'parking_exit',
        str(s['slot_id'])
    )

    return jsonify({
        'ok': True,
        'duration_minutes': mins,
        'fee': fee,
        'payment_id': pay.lastrowid
    })


# ============================================================
# ANALYTICS
# ============================================================


@app.get('/api/analytics/summary')
@roles('admin', 'staff')
def analytics_summary():

    with connect() as con:

        synchronize_parking_slots(con)

        # ----------------------------------------------------
        # PARKING CAPACITY
        # ----------------------------------------------------

        capacity = con.execute(
            'SELECT COUNT(*) FROM parking_slots'
        ).fetchone()[0]

        occupied = con.execute(
            '''
            SELECT COUNT(*)
            FROM parking_slots
            WHERE state IN ('busy', 'held', 'reserved')
            '''
        ).fetchone()[0]

        # ----------------------------------------------------
        # LEGACY COMPLETED SESSIONS
        # Preserve all existing records.
        # ----------------------------------------------------

        legacy = con.execute(
            '''
            SELECT
                COUNT(*) AS n,
                COALESCE(SUM(fee), 0) AS revenue,
                COALESCE(SUM(mins), 0) AS total_minutes,
                COUNT(mins) AS duration_count
            FROM sessions
            '''
        ).fetchone()

        # ----------------------------------------------------
        # MODERN COMPLETED SESSIONS
        # Includes future parking sessions.
        # ----------------------------------------------------

        modern = con.execute(
            '''
            SELECT
                COUNT(*) AS n,
                COALESCE(SUM(fee), 0) AS revenue,
                COALESCE(SUM(duration_minutes), 0) AS total_minutes,
                COUNT(duration_minutes) AS duration_count
            FROM parking_sessions
            WHERE status = 'completed'
            '''
        ).fetchone()

        # ----------------------------------------------------
        # COMBINED ANALYTICS
        # ----------------------------------------------------

        total_sessions = (
            legacy['n'] + modern['n']
        )

        total_revenue = (
            legacy['revenue'] + modern['revenue']
        )

        total_minutes = (
            legacy['total_minutes']
            + modern['total_minutes']
        )

        duration_count = (
            legacy['duration_count']
            + modern['duration_count']
        )

        avg_duration = (
            total_minutes / duration_count
            if duration_count > 0
            else 0
        )

        # ----------------------------------------------------
        # ZONE-WISE OCCUPANCY
        # ----------------------------------------------------

        by_zone = [
            dict(x)
            for x in con.execute(
                '''
                SELECT
                    z.name AS zone,
                    COUNT(s.id) AS capacity,
                    SUM(
                        CASE
                            WHEN s.state IN (
                                'busy',
                                'held',
                                'reserved'
                            )
                            THEN 1
                            ELSE 0
                        END
                    ) AS occupied
                FROM parking_zones z
                LEFT JOIN parking_slots s
                    ON s.zone_id = z.id
                GROUP BY z.id
                ORDER BY z.id
                '''
            )
        ]

    # --------------------------------------------------------
    # API RESPONSE
    # --------------------------------------------------------

    return jsonify({
        'capacity': capacity,
        'occupied': occupied,
        'available': capacity - occupied,

        'occupancy_pct': round(
            occupied / capacity * 100,
            1
        ) if capacity else 0,

        'sessions': total_sessions,

        'revenue': round(
            total_revenue,
            2
        ),

        'avg_duration_minutes': round(
            avg_duration,
            1
        ),

        'by_zone': by_zone
    })

@app.get('/api/analytics/daily')
@roles('admin', 'staff')
def analytics_daily():

    return jsonify(
        rows(
            '''
            SELECT
                substr(entry_at,1,10) day,
                COUNT(*) sessions,
                ROUND(AVG(duration_minutes),1) avg_minutes,
                SUM(fee) revenue
            FROM parking_sessions
            GROUP BY substr(entry_at,1,10)
            ORDER BY day DESC
            LIMIT 30
            '''
        )
    )


# ============================================================
# MACHINE LEARNING
# ============================================================

@app.post('/api/ml/train')
@roles('admin')
def ml_train():
    return jsonify(train_occupancy())


@app.get('/api/ml/predict')
def ml_predict():

    return jsonify(
        predict_occupancy(
            request.args.get('vehicle_type', '4w'),
            int(request.args.get('hours', 6))
        )
    )


@app.get('/api/ml/patterns')
@roles('admin', 'staff')
def ml_patterns():
    return jsonify(cluster_patterns())


@app.get('/api/ml/anomalies')
@roles('admin', 'staff')
def ml_anomalies():
    return jsonify(detect_anomalies())


# ============================================================
# AI PARKING ASSISTANT
# ============================================================

@app.post('/api/ai/assistant')
def ai_assistant():

    d = request.get_json(force=True)

    text = d.get('message', '')

    with connect() as con:

        synchronize_parking_slots(con)

        free = con.execute(
            "SELECT COUNT(*) FROM parking_slots WHERE state='free'"
        ).fetchone()[0]

    return jsonify(
        interpret(
            text,
            {'free_slots': free}
        )
    )


@app.post('/api/ai')
def legacy_ai():

    d = request.get_json(force=True)

    with connect() as con:

        synchronize_parking_slots(con)

        free = con.execute(
            "SELECT COUNT(*) FROM parking_slots WHERE state='free'"
        ).fetchone()[0]

    result = interpret(
        d.get('request', ''),
        {'free_slots': free}
    )

    return jsonify({
        'text': json.dumps({
            'intent': result['intent'],
            'veh': result['vehicle_type'],
            'type': result['slot_type'],
            'zone': result['zone'],
            'role': None,
            'reply': result['reply']
        })
    })


# ============================================================
# AUTOMATIC NUMBER PLATE RECOGNITION
# ============================================================

@app.post('/api/anpr')
def anpr():

    if 'image' not in request.files:
        return api_error(
            'Upload an image using the image field.'
        )

    f = request.files['image']

    suffix = Path(
        f.filename or 'plate.png'
    ).suffix or '.png'

    with tempfile.NamedTemporaryFile(
        delete=False,
        suffix=suffix
    ) as tmp:

        f.save(tmp.name)
        path = tmp.name

    try:
        return jsonify(read_plate(path))

    finally:

        try:
            os.unlink(path)
        except OSError:
            pass


# ============================================================
# NOTIFICATIONS
# ============================================================

@app.get('/api/notifications')
@login_required
def get_notifications():

    return jsonify(
        rows(
            '''
            SELECT *
            FROM notifications
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT 100
            ''',
            (current_user()['id'],)
        )
    )


@app.post('/api/notifications/<int:nid>/read')
@login_required
def read_notification(nid):

    with connect() as con:

        con.execute(
            '''
            UPDATE notifications
            SET read_at=?
            WHERE id=? AND user_id=?
            ''',
            (
                now_iso(),
                nid,
                current_user()['id']
            )
        )

    return jsonify({'ok': True})


# ============================================================
# ADMIN ROUTES
# ============================================================

@app.get('/api/admin/users')
@roles('admin')
def admin_users():

    return jsonify(
        rows(
            '''
            SELECT id,name,email,role,active,created_at
            FROM users
            ORDER BY id DESC
            '''
        )
    )


@app.get('/api/admin/activity')
@roles('admin')
def admin_activity():

    return jsonify(
        rows(
            '''
            SELECT *
            FROM activity_logs
            ORDER BY id DESC
            LIMIT 200
            '''
        )
    )


@app.get('/api/admin/export/sessions.csv')
@roles('admin', 'staff')
def export_sessions():

    data = rows(
        'SELECT * FROM parking_sessions ORDER BY id DESC'
    )

    out = io.StringIO()

    writer = csv.DictWriter(
        out,
        fieldnames=(
            list(data[0].keys())
            if data
            else [
                'id',
                'plate',
                'slot_id',
                'entry_at',
                'exit_at',
                'fee'
            ]
        )
    )

    writer.writeheader()
    writer.writerows(data)

    return Response(
        out.getvalue(),
        mimetype='text/csv',
        headers={
            'Content-Disposition':
            'attachment; filename=campuspark-sessions.csv'
        }
    )


# ============================================================
# ERROR HANDLERS
# ============================================================

@app.errorhandler(404)
def not_found(_):
    return jsonify({
        'error': 'Not found'
    }), 404


@app.errorhandler(500)
def server_error(_):
    return jsonify({
        'error': 'Internal server error'
    }), 500


# ============================================================
# START APPLICATION
# ============================================================

if __name__ == '__main__':

    port = int(
        os.getenv('PORT', '8000')
    )

    print(
        f'CampusPark V4 running at http://localhost:{port}'
    )

    app.run(
        host=os.getenv('HOST', '127.0.0.1'),   # set HOST=0.0.0.0 in .env to allow a phone on the same Wi-Fi
        port=port,
        debug=False,
        threaded=True
    )