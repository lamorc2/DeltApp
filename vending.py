"""
Vending machine API + schema helpers for DeltApp.
Machine clients authenticate with X-Machine-Key; brothers with a short-lived HMAC token.
"""
from __future__ import annotations

import hmac
import os
import random
import re
from functools import wraps

from flask import jsonify, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

DEFAULT_PULSE_MS = 350
TOKEN_MAX_AGE = 15 * 60  # 15 minutes on the kiosk
VEND_ACK_TIMEOUT_S = 60
PIN_RE = re.compile(r'^\d{4}$')
# Avoid trivial PINs brothers will guess
BLOCKED_PINS = {
    '0000', '1111', '2222', '3333', '4444', '5555', '6666', '7777', '8888', '9999',
    '1234', '4321', '0123', '9876',
}


def _machine_key_configured():
    return bool((os.environ.get('VENDING_MACHINE_KEY') or '').strip())


def _check_machine_key(raw_key: str) -> bool:
    expected = (os.environ.get('VENDING_MACHINE_KEY') or '').strip()
    if not expected or not raw_key:
        return False
    return hmac.compare_digest(raw_key.strip(), expected)


def _token_serializer(secret_key):
    return URLSafeTimedSerializer(secret_key, salt='vending-kiosk-v1')


def ensure_vending_schema(get_db, execute, fetchone, fetchall, DATABASE_URL):
    """Create vending tables and dollar_balance column. Safe to call on every boot."""
    conn = get_db()

    if DATABASE_URL:
        execute(conn, '''CREATE TABLE IF NOT EXISTS vending_slots (
            slot_id SERIAL PRIMARY KEY,
            slot_number INTEGER UNIQUE NOT NULL,
            name TEXT NOT NULL,
            price_points INTEGER NOT NULL DEFAULT 0,
            price_cents INTEGER NOT NULL DEFAULT 0,
            quantity INTEGER NOT NULL DEFAULT 0,
            pulse_ms INTEGER NOT NULL DEFAULT 350,
            gpio_channel INTEGER,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )''')
        execute(conn, '''CREATE TABLE IF NOT EXISTS vending_purchases (
            purchase_id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(user_id),
            slot_id INTEGER NOT NULL REFERENCES vending_slots(slot_id),
            pay_with TEXT NOT NULL,
            amount_points INTEGER NOT NULL DEFAULT 0,
            amount_cents INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending_vend',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            acked_at TIMESTAMP,
            fail_reason TEXT
        )''')
        execute(conn, '''CREATE TABLE IF NOT EXISTS vending_machines (
            machine_id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            api_key_hash TEXT NOT NULL,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )''')
    else:
        execute(conn, '''CREATE TABLE IF NOT EXISTS vending_slots (
            slot_id INTEGER PRIMARY KEY AUTOINCREMENT,
            slot_number INTEGER UNIQUE NOT NULL,
            name TEXT NOT NULL,
            price_points INTEGER NOT NULL DEFAULT 0,
            price_cents INTEGER NOT NULL DEFAULT 0,
            quantity INTEGER NOT NULL DEFAULT 0,
            pulse_ms INTEGER NOT NULL DEFAULT 350,
            gpio_channel INTEGER,
            is_active BOOLEAN DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )''')
        execute(conn, '''CREATE TABLE IF NOT EXISTS vending_purchases (
            purchase_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            slot_id INTEGER NOT NULL,
            pay_with TEXT NOT NULL,
            amount_points INTEGER NOT NULL DEFAULT 0,
            amount_cents INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending_vend',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            acked_at TIMESTAMP,
            fail_reason TEXT,
            FOREIGN KEY (user_id) REFERENCES users(user_id),
            FOREIGN KEY (slot_id) REFERENCES vending_slots(slot_id)
        )''')
        execute(conn, '''CREATE TABLE IF NOT EXISTS vending_machines (
            machine_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            api_key_hash TEXT NOT NULL,
            is_active BOOLEAN DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )''')

    conn.commit()

    # Forward-compatible migration for existing DBs
    try:
        execute(conn, 'ALTER TABLE users ADD COLUMN dollar_balance INTEGER NOT NULL DEFAULT 0')
        conn.commit()
    except Exception:
        if DATABASE_URL:
            conn.rollback()

    try:
        execute(conn, 'ALTER TABLE users ADD COLUMN vending_pin_hash TEXT')
        conn.commit()
    except Exception:
        if DATABASE_URL:
            conn.rollback()

    # Seed demo slots once
    row = fetchone(conn, 'SELECT COUNT(*) as cnt FROM vending_slots')
    if row and int(row['cnt'] or 0) == 0:
        demos = [
            (1, 'Coke Classic', 5, 150, 6, 350, 17),
            (2, 'Diet Coke', 5, 150, 6, 350, 27),
            (3, 'Chips', 8, 200, 4, 400, 22),
            (4, 'Ramen Cup', 10, 250, 3, 450, 23),
            (5, 'Protein Bar', 12, 300, 5, 350, 24),
            (6, 'House Merch', 20, 500, 2, 500, 25),
        ]
        for slot_number, name, pts, cents, qty, pulse, gpio in demos:
            execute(
                conn,
                '''INSERT INTO vending_slots
                   (slot_number, name, price_points, price_cents, quantity, pulse_ms, gpio_channel, is_active)
                   VALUES (?,?,?,?,?,?,?,?)''',
                (slot_number, name, pts, cents, qty, pulse, gpio, True),
            )
        conn.commit()

    conn.close()


def register_vending(app, *, get_db, execute, fetchone, fetchall, ser, login_required,
                     admin_required, admin_page_required, setup_gate, sanitize_text,
                     log_audit, _read_html, DATABASE_URL, check_pw, is_legacy_hash, hash_pw):
    """Attach vending routes to the Flask app."""

    def machine_required(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not _machine_key_configured():
                return jsonify({
                    'error': 'Vending machine key not configured. Set VENDING_MACHINE_KEY.',
                }), 503
            key = request.headers.get('X-Machine-Key') or ''
            if not _check_machine_key(key):
                return jsonify({'error': 'Invalid machine key'}), 401
            return f(*args, **kwargs)
        return decorated

    def _issue_token(user_id: int) -> str:
        return _token_serializer(app.secret_key).dumps({'uid': int(user_id)})

    def _load_token(token: str):
        try:
            data = _token_serializer(app.secret_key).loads(token, max_age=TOKEN_MAX_AGE)
            return int(data['uid'])
        except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
            return None

    def _user_public(row):
        return {
            'user_id': row['user_id'],
            'username': row['username'],
            'role': row['role'],
            'brotherhood_points': int(row['brotherhood_points'] or 0),
            'dollar_balance': int(row['dollar_balance'] or 0),
        }

    def _slot_public(row, include_gpio=False):
        out = {
            'slot_id': row['slot_id'],
            'slot_number': row['slot_number'],
            'name': row['name'],
            'price_points': int(row['price_points'] or 0),
            'price_cents': int(row['price_cents'] or 0),
            'quantity': int(row['quantity'] or 0),
            'pulse_ms': int(row['pulse_ms'] or DEFAULT_PULSE_MS),
            'is_active': bool(row['is_active']),
            'in_stock': int(row['quantity'] or 0) > 0 and bool(row['is_active']),
        }
        if include_gpio:
            out['gpio_channel'] = row['gpio_channel']
        return out

    def _normalize_pin(raw) -> str | None:
        pin = sanitize_text(raw, '')
        if not PIN_RE.match(pin):
            return None
        return pin

    def _pin_taken(conn, pin: str, exclude_user_id=None) -> bool:
        rows = fetchall(
            conn,
            'SELECT user_id, vending_pin_hash FROM users '
            'WHERE vending_pin_hash IS NOT NULL AND is_active=true',
        )
        for row in rows:
            if exclude_user_id is not None and int(row['user_id']) == int(exclude_user_id):
                continue
            if row['vending_pin_hash'] and check_pw(pin, row['vending_pin_hash']):
                return True
        return False

    def _generate_unique_pin(conn, exclude_user_id=None) -> str:
        for _ in range(200):
            pin = f'{random.randint(0, 9999):04d}'
            if pin in BLOCKED_PINS:
                continue
            if not _pin_taken(conn, pin, exclude_user_id=exclude_user_id):
                return pin
        raise RuntimeError('Could not allocate a unique PIN')

    def _find_user_by_pin(conn, pin: str):
        rows = fetchall(
            conn,
            'SELECT user_id, username, role, brotherhood_points, dollar_balance, vending_pin_hash '
            'FROM users WHERE is_active=true AND vending_pin_hash IS NOT NULL',
        )
        for row in rows:
            if check_pw(pin, row['vending_pin_hash']):
                return row
        return None

    # ------------------------------------------------------------------
    # Machine API
    # ------------------------------------------------------------------

    @app.route('/api/vending/login', methods=['POST'])
    @machine_required
    def vending_login():
        data = request.json or {}
        pin = _normalize_pin(data.get('pin'))
        username = sanitize_text(data.get('username'), '')[:80]
        pw = data.get('password', '')

        conn = get_db()
        user = None
        if pin:
            user = _find_user_by_pin(conn, pin)
            if not user:
                conn.close()
                return jsonify({'error': 'Invalid PIN'}), 401
        elif username and pw:
            user = fetchone(
                conn,
                'SELECT user_id, username, role, password_hash, brotherhood_points, dollar_balance, is_active '
                'FROM users WHERE username=? AND is_active=true',
                (username,),
            )
            if not (user and check_pw(pw, user['password_hash'])):
                conn.close()
                return jsonify({'error': 'Invalid credentials'}), 401
            if is_legacy_hash(user['password_hash']):
                execute(conn, 'UPDATE users SET password_hash=? WHERE user_id=?',
                        (hash_pw(pw), user['user_id']))
                conn.commit()
        else:
            conn.close()
            return jsonify({'error': 'Enter your 4-digit PIN'}), 400

        conn.close()
        token = _issue_token(user['user_id'])
        log_audit(user['user_id'], 'VEND_LOGIN', f"Kiosk login {user['username']}")
        return jsonify({
            'success': True,
            'token': token,
            'expires_in': TOKEN_MAX_AGE,
            'user': _user_public(user),
        })

    @app.route('/api/vending/me', methods=['GET'])
    @machine_required
    def vending_me():
        auth = request.headers.get('Authorization') or ''
        token = auth[7:].strip() if auth.startswith('Bearer ') else (request.args.get('token') or '')
        uid = _load_token(token)
        if not uid:
            return jsonify({'authenticated': False}), 401
        conn = get_db()
        user = fetchone(
            conn,
            'SELECT user_id, username, role, brotherhood_points, dollar_balance FROM users '
            'WHERE user_id=? AND is_active=true',
            (uid,),
        )
        conn.close()
        if not user:
            return jsonify({'authenticated': False}), 401
        return jsonify({'authenticated': True, 'user': _user_public(user)})

    @app.route('/api/vending/slots', methods=['GET'])
    @machine_required
    def vending_slots_machine():
        conn = get_db()
        rows = fetchall(
            conn,
            'SELECT * FROM vending_slots WHERE is_active=true ORDER BY slot_number ASC',
        )
        conn.close()
        return jsonify([_slot_public(r, include_gpio=True) for r in rows])

    @app.route('/api/vending/purchase', methods=['POST'])
    @machine_required
    def vending_purchase():
        data = request.json or {}
        auth = request.headers.get('Authorization') or ''
        token = auth[7:].strip() if auth.startswith('Bearer ') else sanitize_text(data.get('token'), '')
        uid = _load_token(token)
        if not uid:
            return jsonify({'error': 'Login expired. Sign in again.'}), 401

        pay_with = sanitize_text(data.get('pay_with'), '').lower()
        if pay_with not in ('points', 'dollars'):
            return jsonify({'error': 'pay_with must be points or dollars'}), 400
        try:
            slot_id = int(data.get('slot_id'))
        except (TypeError, ValueError):
            return jsonify({'error': 'slot_id required'}), 400

        conn = get_db()
        try:
            user = fetchone(
                conn,
                'SELECT user_id, username, brotherhood_points, dollar_balance FROM users '
                'WHERE user_id=? AND is_active=true',
                (uid,),
            )
            if not user:
                conn.rollback()
                return jsonify({'error': 'User not found'}), 404

            slot = fetchone(
                conn,
                'SELECT * FROM vending_slots WHERE slot_id=? AND is_active=true',
                (slot_id,),
            )
            if not slot:
                conn.rollback()
                return jsonify({'error': 'Slot not found'}), 404
            if int(slot['quantity'] or 0) < 1:
                conn.rollback()
                return jsonify({'error': 'Out of stock'}), 409

            amount_points = int(slot['price_points'] or 0)
            amount_cents = int(slot['price_cents'] or 0)
            pulse_ms = int(slot['pulse_ms'] or DEFAULT_PULSE_MS)

            if pay_with == 'points':
                if amount_points < 1:
                    conn.rollback()
                    return jsonify({'error': 'This item is not priced in points'}), 400
                if int(user['brotherhood_points'] or 0) < amount_points:
                    conn.rollback()
                    return jsonify({'error': 'Not enough points'}), 402
                execute(
                    conn,
                    'UPDATE users SET brotherhood_points=brotherhood_points-? WHERE user_id=? '
                    'AND brotherhood_points>=?',
                    (amount_points, uid, amount_points),
                )
                amount_cents = 0
            else:
                if amount_cents < 1:
                    conn.rollback()
                    return jsonify({'error': 'This item is not priced in dollars'}), 400
                if int(user['dollar_balance'] or 0) < amount_cents:
                    conn.rollback()
                    return jsonify({'error': 'Not enough house dollars. Ask treasurer to credit your tab.'}), 402
                execute(
                    conn,
                    'UPDATE users SET dollar_balance=dollar_balance-? WHERE user_id=? AND dollar_balance>=?',
                    (amount_cents, uid, amount_cents),
                )
                amount_points = 0

            # Decrement stock
            cur = execute(
                conn,
                'UPDATE vending_slots SET quantity=quantity-1 WHERE slot_id=? AND quantity>=1',
                (slot_id,),
            )
            if getattr(cur, 'rowcount', 1) != 1:
                conn.rollback()
                return jsonify({'error': 'Out of stock'}), 409

            if DATABASE_URL:
                cur = execute(
                    conn,
                    '''INSERT INTO vending_purchases
                       (user_id, slot_id, pay_with, amount_points, amount_cents, status)
                       VALUES (?,?,?,?,?,'pending_vend') RETURNING purchase_id''',
                    (uid, slot_id, pay_with, amount_points, amount_cents),
                )
                purchase_id = cur.fetchone()[0]
            else:
                cur = execute(
                    conn,
                    '''INSERT INTO vending_purchases
                       (user_id, slot_id, pay_with, amount_points, amount_cents, status)
                       VALUES (?,?,?,?,?,'pending_vend')''',
                    (uid, slot_id, pay_with, amount_points, amount_cents),
                )
                purchase_id = cur.lastrowid

            # Ledger row for points spends (auto-approved)
            if pay_with == 'points' and amount_points:
                execute(
                    conn,
                    '''INSERT INTO transactions
                       (member_id, points, description, status, reviewed_by, reviewed_at)
                       VALUES (?,?,?,'approved','vending',CURRENT_TIMESTAMP)''',
                    (uid, -amount_points, f"VEND: {slot['name']} #{slot['slot_number']}"),
                )

            conn.commit()
        except Exception:
            conn.rollback()
            conn.close()
            raise
        conn.close()

        log_audit(uid, 'VEND_PURCHASE', f"purchase={purchase_id} slot={slot_id} {pay_with}")
        return jsonify({
            'success': True,
            'purchase_id': purchase_id,
            'pulse': {
                'slot_number': slot['slot_number'],
                'gpio_channel': slot['gpio_channel'],
                'pulse_ms': pulse_ms,
            },
            'item': slot['name'],
            'pay_with': pay_with,
            'amount_points': amount_points,
            'amount_cents': amount_cents,
        })

    @app.route('/api/vending/purchase/<int:purchase_id>/ack', methods=['POST'])
    @machine_required
    def vending_purchase_ack(purchase_id):
        data = request.json or {}
        ok = bool(data.get('ok'))
        reason = sanitize_text(data.get('reason'), '')[:200]

        conn = get_db()
        try:
            purchase = fetchone(
                conn,
                'SELECT * FROM vending_purchases WHERE purchase_id=?',
                (purchase_id,),
            )
            if not purchase:
                conn.close()
                return jsonify({'error': 'Purchase not found'}), 404
            if purchase['status'] != 'pending_vend':
                conn.close()
                return jsonify({'success': True, 'status': purchase['status'], 'already_acked': True})

            if ok:
                execute(
                    conn,
                    "UPDATE vending_purchases SET status='completed', acked_at=CURRENT_TIMESTAMP WHERE purchase_id=?",
                    (purchase_id,),
                )
                conn.commit()
                conn.close()
                return jsonify({'success': True, 'status': 'completed'})

            # Refund
            slot = fetchone(conn, 'SELECT * FROM vending_slots WHERE slot_id=?', (purchase['slot_id'],))
            if purchase['pay_with'] == 'points' and int(purchase['amount_points'] or 0):
                pts = int(purchase['amount_points'])
                execute(
                    conn,
                    'UPDATE users SET brotherhood_points=brotherhood_points+? WHERE user_id=?',
                    (pts, purchase['user_id']),
                )
                execute(
                    conn,
                    '''INSERT INTO transactions
                       (member_id, points, description, status, reviewed_by, reviewed_at)
                       VALUES (?,?,?,'approved','vending',CURRENT_TIMESTAMP)''',
                    (purchase['user_id'], pts, f"VEND REFUND: purchase {purchase_id}"),
                )
            elif purchase['pay_with'] == 'dollars' and int(purchase['amount_cents'] or 0):
                execute(
                    conn,
                    'UPDATE users SET dollar_balance=dollar_balance+? WHERE user_id=?',
                    (int(purchase['amount_cents']), purchase['user_id']),
                )

            execute(
                conn,
                'UPDATE vending_slots SET quantity=quantity+1 WHERE slot_id=?',
                (purchase['slot_id'],),
            )
            execute(
                conn,
                "UPDATE vending_purchases SET status='refunded', acked_at=CURRENT_TIMESTAMP, fail_reason=? "
                'WHERE purchase_id=?',
                (reason or 'vend_failed', purchase_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            conn.close()
            raise
        conn.close()
        log_audit(purchase['user_id'], 'VEND_REFUND', f"purchase={purchase_id} {reason}")
        return jsonify({'success': True, 'status': 'refunded'})

    # ------------------------------------------------------------------
    # Admin session APIs
    # ------------------------------------------------------------------

    @app.route('/api/vending/admin/slots', methods=['GET'])
    @login_required
    @admin_required
    def admin_list_slots():
        conn = get_db()
        rows = fetchall(conn, 'SELECT * FROM vending_slots ORDER BY slot_number ASC')
        conn.close()
        return jsonify(ser([dict(r) for r in rows]))

    @app.route('/api/vending/admin/slots', methods=['POST'])
    @login_required
    @admin_required
    def admin_create_slot():
        data = request.json or {}
        name = sanitize_text(data.get('name'), '')[:80]
        if not name:
            return jsonify({'error': 'Name required'}), 400
        try:
            slot_number = int(data.get('slot_number'))
            price_points = int(data.get('price_points', 0))
            price_cents = int(data.get('price_cents', 0))
            quantity = int(data.get('quantity', 0))
            pulse_ms = int(data.get('pulse_ms', DEFAULT_PULSE_MS))
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid numeric fields'}), 400
        gpio = data.get('gpio_channel')
        gpio_channel = int(gpio) if gpio not in (None, '') else None
        conn = get_db()
        try:
            execute(
                conn,
                '''INSERT INTO vending_slots
                   (slot_number, name, price_points, price_cents, quantity, pulse_ms, gpio_channel, is_active)
                   VALUES (?,?,?,?,?,?,?,?)''',
                (slot_number, name, price_points, price_cents, quantity, pulse_ms, gpio_channel, True),
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            conn.close()
            return jsonify({'error': str(e)}), 400
        conn.close()
        log_audit(session['user_id'], 'VEND_SLOT_CREATE', name)
        return jsonify({'success': True})

    @app.route('/api/vending/admin/slots/<int:slot_id>', methods=['PUT'])
    @login_required
    @admin_required
    def admin_update_slot(slot_id):
        data = request.json or {}
        fields, vals = [], []
        if 'name' in data:
            fields.append('name=?')
            vals.append(sanitize_text(data.get('name'), '')[:80])
        for key in ('slot_number', 'price_points', 'price_cents', 'quantity', 'pulse_ms', 'gpio_channel'):
            if key in data and data[key] is not None and data[key] != '':
                try:
                    fields.append(f'{key}=?')
                    vals.append(int(data[key]))
                except (TypeError, ValueError):
                    return jsonify({'error': f'Invalid {key}'}), 400
        if 'is_active' in data:
            fields.append('is_active=?')
            vals.append(bool(data['is_active']))
        if not fields:
            return jsonify({'error': 'Nothing to update'}), 400
        vals.append(slot_id)
        conn = get_db()
        execute(conn, f"UPDATE vending_slots SET {', '.join(fields)} WHERE slot_id=?", vals)
        conn.commit()
        conn.close()
        return jsonify({'success': True})

    @app.route('/api/vending/admin/credit', methods=['POST'])
    @login_required
    @admin_required
    def admin_credit_dollars():
        data = request.json or {}
        try:
            user_id = int(data.get('user_id'))
            cents = int(data.get('cents'))
        except (TypeError, ValueError):
            return jsonify({'error': 'user_id and cents required'}), 400
        if cents == 0:
            return jsonify({'error': 'cents must be non-zero'}), 400
        note = sanitize_text(data.get('note'), 'House tab credit')[:200]
        conn = get_db()
        user = fetchone(conn, 'SELECT user_id, username, dollar_balance FROM users WHERE user_id=?', (user_id,))
        if not user:
            conn.close()
            return jsonify({'error': 'User not found'}), 404
        execute(conn, 'UPDATE users SET dollar_balance=dollar_balance+? WHERE user_id=?', (cents, user_id))
        conn.commit()
        updated = fetchone(conn, 'SELECT dollar_balance FROM users WHERE user_id=?', (user_id,))
        conn.close()
        log_audit(session['user_id'], 'VEND_DOLLAR_CREDIT',
                  f"{user['username']} {cents}¢ ({note})")
        return jsonify({'success': True, 'dollar_balance': int(updated['dollar_balance'] or 0)})

    @app.route('/api/vending/admin/purchases', methods=['GET'])
    @login_required
    @admin_required
    def admin_purchases():
        conn = get_db()
        rows = fetchall(
            conn,
            '''SELECT p.*, u.username, s.name as item_name, s.slot_number
               FROM vending_purchases p
               JOIN users u ON u.user_id=p.user_id
               JOIN vending_slots s ON s.slot_id=p.slot_id
               ORDER BY p.created_at DESC LIMIT 200''',
        )
        conn.close()
        return jsonify(ser([dict(r) for r in rows]))

    @app.route('/api/vending/admin/users', methods=['GET'])
    @login_required
    @admin_required
    def admin_vending_users():
        conn = get_db()
        rows = fetchall(
            conn,
            '''SELECT user_id, username, role, brotherhood_points, dollar_balance, is_active,
                      vending_pin_hash
               FROM users WHERE is_active=true ORDER BY username''',
        )
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            d['has_pin'] = bool(d.pop('vending_pin_hash', None))
            out.append(d)
        return jsonify(ser(out))

    @app.route('/api/vending/admin/users/<int:uid>/pin', methods=['POST'])
    @login_required
    @admin_required
    def admin_set_pin(uid):
        """Generate or set a unique 4-digit vending PIN. Returns plaintext once."""
        data = request.json or {}
        conn = get_db()
        user = fetchone(
            conn,
            'SELECT user_id, username FROM users WHERE user_id=? AND is_active=true',
            (uid,),
        )
        if not user:
            conn.close()
            return jsonify({'error': 'User not found'}), 404

        raw = data.get('pin')
        if raw in (None, ''):
            try:
                pin = _generate_unique_pin(conn, exclude_user_id=uid)
            except RuntimeError as e:
                conn.close()
                return jsonify({'error': str(e)}), 500
        else:
            pin = _normalize_pin(raw)
            if not pin:
                conn.close()
                return jsonify({'error': 'PIN must be exactly 4 digits'}), 400
            if pin in BLOCKED_PINS:
                conn.close()
                return jsonify({'error': 'Choose a less obvious PIN'}), 400
            if _pin_taken(conn, pin, exclude_user_id=uid):
                conn.close()
                return jsonify({'error': 'That PIN is already assigned'}), 409

        execute(conn, 'UPDATE users SET vending_pin_hash=? WHERE user_id=?', (hash_pw(pin), uid))
        conn.commit()
        conn.close()
        log_audit(session['user_id'], 'VEND_PIN_SET', f"{user['username']}")
        return jsonify({
            'success': True,
            'user_id': uid,
            'username': user['username'],
            'pin': pin,
            'note': 'Show this PIN to the brother once. It is not stored in plaintext.',
        })

    @app.route('/api/vending/admin/users/<int:uid>/pin', methods=['DELETE'])
    @login_required
    @admin_required
    def admin_clear_pin(uid):
        conn = get_db()
        execute(conn, 'UPDATE users SET vending_pin_hash=NULL WHERE user_id=?', (uid,))
        conn.commit()
        conn.close()
        log_audit(session['user_id'], 'VEND_PIN_CLEAR', f'user_id={uid}')
        return jsonify({'success': True})

    @app.route('/api/vending/admin/pins/generate-missing', methods=['POST'])
    @login_required
    @admin_required
    def admin_generate_missing_pins():
        """Assign unique PINs to every active brother who does not have one yet."""
        conn = get_db()
        rows = fetchall(
            conn,
            '''SELECT user_id, username, vending_pin_hash FROM users
               WHERE is_active=true ORDER BY username''',
        )
        created = []
        try:
            for row in rows:
                if row.get('vending_pin_hash'):
                    continue
                pin = _generate_unique_pin(conn, exclude_user_id=row['user_id'])
                execute(
                    conn,
                    'UPDATE users SET vending_pin_hash=? WHERE user_id=?',
                    (hash_pw(pin), row['user_id']),
                )
                created.append({'user_id': row['user_id'], 'username': row['username'], 'pin': pin})
            conn.commit()
        except Exception as e:
            conn.rollback()
            conn.close()
            return jsonify({'error': str(e)}), 500
        conn.close()
        log_audit(session['user_id'], 'VEND_PIN_BULK', f'created={len(created)}')
        return jsonify({
            'success': True,
            'created': created,
            'note': 'Copy these PINs now. They are not shown again.',
        })

    @app.route('/vending')
    @setup_gate
    @admin_page_required
    def vending_admin_page():
        return _read_html('vending.html')
