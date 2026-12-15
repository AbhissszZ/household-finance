#!/usr/bin/env python3
"""HomeLedger: dependency-free, local-first shared household finance server."""
import argparse
import csv
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / 'static'
DB_PATH = Path(os.environ.get('HOMELEDGER_DB', str(ROOT / 'data' / 'household.db'))).resolve()
PBKDF2_ROUNDS = 260_000
MAX_BODY = 200_000
SESSION_DAYS = 7
WRITE_LOCK = threading.RLock()
FAIL_LOCK = threading.Lock()
FAILED_LOGINS = {}
CATEGORY_TYPES = {'income', 'expense', 'saving'}
ASSET_TYPES = {'Bank savings', 'Fixed deposit', 'Mutual fund', 'Stocks', 'PPF / EPF', 'Gold', 'Other'}


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(DB_PATH), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    db.execute('PRAGMA busy_timeout = 10000')
    try:
        with db:
            yield db
    finally:
        db.close()


def init_db():
    with connect() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
          display_name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('husband','wife')) UNIQUE,
          password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
          csrf TEXT NOT NULL, expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transactions (
          id INTEGER PRIMARY KEY, tx_date TEXT NOT NULL, kind TEXT NOT NULL
          CHECK(kind IN ('income','expense','saving')),
          category TEXT NOT NULL, amount_paise INTEGER NOT NULL CHECK(amount_paise > 0),
          note TEXT NOT NULL DEFAULT '', created_by INTEGER NOT NULL REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS vault_meta (
          id INTEGER PRIMARY KEY CHECK(id=1), salt TEXT NOT NULL, verifier_iv TEXT NOT NULL,
          verifier_ciphertext TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS vault_items (
          id INTEGER PRIMARY KEY, iv TEXT NOT NULL, ciphertext TEXT NOT NULL,
          created_by INTEGER NOT NULL REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS tx_date_idx ON transactions(tx_date);
        CREATE INDEX IF NOT EXISTS tx_kind_date_idx ON transactions(kind,tx_date);
        CREATE TABLE IF NOT EXISTS investments (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, asset_type TEXT NOT NULL,
          owner TEXT NOT NULL CHECK(owner IN ('joint','husband','wife')),
          invested_paise INTEGER NOT NULL CHECK(invested_paise >= 0),
          value_paise INTEGER NOT NULL CHECK(value_paise >= 0),
          updated_on TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
          created_by INTEGER NOT NULL REFERENCES users(id)
        );
        ''')


def password_hash(password):
    salt = secrets.token_bytes(16)
    raw = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, PBKDF2_ROUNDS)
    return f'{PBKDF2_ROUNDS}${salt.hex()}${raw.hex()}'


def password_matches(password, encoded):
    try:
        rounds, salt, expected = encoded.split('$')
        actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(actual, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def money(value, *, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError('Enter a valid amount.')
    try:
        d = Decimal(str(value))
        if not d.is_finite() or d.as_tuple().exponent < -2:
            raise ValueError('Use at most two decimal places.')
        paise = int((d * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        if (paise < 0 if allow_zero else paise <= 0) or paise > 10**13:
            raise ValueError('Amount must be within the allowed range.')
        return paise
    except InvalidOperation:
        raise ValueError('Enter a valid amount.')


def clean_text(value, field, limit=120, required=True):
    if not isinstance(value, str):
        raise ValueError(f'{field} must be text.')
    value = value.strip()
    if len(value) > limit or (required and not value):
        raise ValueError(f'{field} must be 1–{limit} characters.' if required else f'{field} is too long.')
    return value


def valid_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Use a date in YYYY-MM-DD format.')
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError('Invalid date.')
    if parsed.year < 2000 or parsed.year > 2100:
        raise ValueError('Date must be between 2000 and 2100.')
    return value


def valid_month(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', value):
        raise ValueError('Invalid month.')
    if int(value[:4]) < 2000 or int(value[:4]) > 2100:
        raise ValueError('Invalid month.')
    return value


def month_advance(month, delta):
    y, m = map(int, month.split('-'))
    x = y * 12 + m - 1 + delta
    return f'{x // 12:04d}-{x % 12 + 1:02d}'


def tx_payload(data):
    kind = data.get('kind')
    if kind not in CATEGORY_TYPES:
        raise ValueError('Choose income, expense, or savings transfer.')
    return (valid_date(data.get('tx_date')),
            kind,
            clean_text(data.get('category'), 'Category', 50),
            money(data.get('amount')),
            clean_text(data.get('note', ''), 'Note', 240, False))


def asset_payload(data):
    asset_type = data.get('asset_type')
    owner = data.get('owner')
    if asset_type not in ASSET_TYPES:
        raise ValueError('Choose a valid asset type.')
    if owner not in ('joint', 'husband', 'wife'):
        raise ValueError('Choose an owner.')
    return (clean_text(data.get('name'), 'Asset name', 100), asset_type, owner,
            money(data.get('invested'), allow_zero=True),
            money(data.get('value'), allow_zero=True),
            valid_date(data.get('updated_on')),
            clean_text(data.get('note', ''), 'Note', 240, False))


def db_tx(row):
    d = dict(row)
    d['amount'] = d.pop('amount_paise') / 100
    return d


def db_asset(row):
    d = dict(row)
    d['invested'] = d.pop('invested_paise') / 100
    d['value'] = d.pop('value_paise') / 100
    return d


def aggregate(db, start, end):
    totals = {'income': 0, 'expense': 0, 'saving': 0}
    for r in db.execute('SELECT kind, COALESCE(SUM(amount_paise),0) amount FROM transactions WHERE tx_date>=? AND tx_date<? GROUP BY kind', (start, end)):
        totals[r['kind']] = r['amount'] / 100
    totals['available'] = round(totals['income'] - totals['expense'] - totals['saving'], 2)
    totals['saved_percent'] = round(totals['saving'] / totals['income'] * 100, 1) if totals['income'] else 0
    return totals


class App(BaseHTTPRequestHandler):
    server_version = 'HomeLedger/1.0'

    def log_message(self, fmt, *args):
        print('%s - %s' % (self.address_string(), fmt % args))

    def send_json(self, data, status=200, cookie=None):
        body = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        if cookie is not None:
            secure = '; Secure' if os.environ.get('HOMELEDGER_HTTPS') == '1' else ''
            self.send_header('Set-Cookie', f'homeledger={cookie}; Path=/; HttpOnly; SameSite=Strict{secure}')
        self.end_headers()
        self.wfile.write(body)

    def error_json(self, message, status=400):
        self.send_json({'error': message}, status)

    def parse_body(self):
        content_type = self.headers.get('Content-Type', '').split(';', 1)[0]
        if content_type != 'application/json':
            raise ValueError('Content-Type must be application/json.')
        try:
            size = int(self.headers.get('Content-Length', '-1'))
        except ValueError:
            raise ValueError('Invalid request size.')
        if size < 0 or size > MAX_BODY:
            raise ValueError('Request is too large or empty.')
        try:
            data = json.loads(self.rfile.read(size).decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError('Invalid JSON.')
        if not isinstance(data, dict):
            raise ValueError('Expected a JSON object.')
        return data

    def authenticate(self, db):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie', ''))
        except Exception:
            return None
        if 'homeledger' not in cookie:
            return None
        token = cookie['homeledger'].value
        if not re.fullmatch('[0-9a-f]{64}', token):
            return None
        row = db.execute('''SELECT users.id, users.username, users.display_name, users.role, sessions.csrf
            FROM sessions JOIN users ON users.id=sessions.user_id
            WHERE sessions.token_hash=? AND sessions.expires_at>?''',
            (hashlib.sha256(token.encode()).hexdigest(), int(time.time()))).fetchone()
        return row

    def session_cookie(self, db, user_id):
        token = secrets.token_hex(32)
        csrf = secrets.token_hex(24)
        db.execute('INSERT INTO sessions(token_hash,user_id,csrf,expires_at) VALUES(?,?,?,?)',
                   (hashlib.sha256(token.encode()).hexdigest(), user_id, csrf,
                    int(time.time()) + SESSION_DAYS * 86400))
        return token, csrf

    def route(self, method):
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path.startswith('/api/'):
            self.handle_api(method, path, query)
        elif method == 'GET':
            self.serve_static(path)
        else:
            self.error_json('Not found.', 404)

    def do_GET(self):
        self.route('GET')

    def do_POST(self):
        self.route('POST')

    def do_PUT(self):
        self.route('PUT')

    def do_DELETE(self):
        self.route('DELETE')

    def serve_static(self, path):
        choices = {'/': 'index.html', '/index.html': 'index.html',
                   '/app.js': 'app.js', '/style.css': 'style.css', '/favicon.svg': 'favicon.svg'}
        if path not in choices:
            self.send_error(404)
            return
        file = STATIC / choices[path]
        if not file.is_file():
            self.send_error(404)
            return
        content = file.read_bytes()
        mime = mimetypes.guess_type(file.name)[0] or 'application/octet-stream'
        self.send_response(200)
        self.send_header('Content-Type', f'{mime}; charset=utf-8' if mime.startswith('text/') or mime.endswith('javascript') else mime)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(content)

    def handle_api(self, method, path, query):
        try:
            with connect() as db:
                if method == 'GET' and path == '/api/status':
                    setup = db.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 2
                    return self.send_json({'configured': setup})
                if method == 'POST' and path == '/api/setup':
                    with WRITE_LOCK:
                        if db.execute('SELECT COUNT(*) FROM users').fetchone()[0]:
                            return self.error_json('Household is already configured.', 409)
                        data = self.parse_body()
                        users = []
                        for role in ('husband', 'wife'):
                            u = data.get(role, {})
                            if not isinstance(u, dict):
                                raise ValueError('Invalid account details.')
                            username = clean_text(u.get('username'), f'{role.title()} login ID', 32)
                            if not re.fullmatch(r'[a-zA-Z0-9_.-]{3,32}', username):
                                raise ValueError('Login ID must be 3–32 letters, numbers, dots, underscores, or hyphens.')
                            name = clean_text(u.get('display_name'), 'Display name', 60)
                            pw = u.get('password')
                            if not isinstance(pw, str) or len(pw) < 10 or len(pw) > 128:
                                raise ValueError('Each password must have 10–128 characters.')
                            users.append((username, name, role, password_hash(pw)))
                        if users[0][0].lower() == users[1][0].lower():
                            raise ValueError('Each partner needs a different login ID.')
                        db.executemany('INSERT INTO users(username, display_name, role, password_hash) VALUES(?,?,?,?)', users)
                        return self.send_json({'ok': True}, 201)
                if method == 'POST' and path == '/api/login':
                    data = self.parse_body()
                    username = clean_text(data.get('username', ''), 'Login ID', 32)
                    pw = data.get('password', '')
                    if not isinstance(pw, str):
                        raise ValueError('Invalid password.')
                    ip = self.client_address[0]
                    now = time.time()
                    with FAIL_LOCK:
                        attempts = [t for t in FAILED_LOGINS.get(ip, []) if now-t < 300]
                        FAILED_LOGINS[ip] = attempts
                        if len(attempts) >= 10:
                            return self.error_json('Too many login attempts. Try again in five minutes.', 429)
                    row = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
                    if not row or not password_matches(pw, row['password_hash']):
                        with FAIL_LOCK:
                            FAILED_LOGINS.setdefault(ip, []).append(now)
                        return self.error_json('Incorrect login ID or password.', 401)
                    with FAIL_LOCK:
                        FAILED_LOGINS.pop(ip, None)
                    token, csrf = self.session_cookie(db, row['id'])
                    return self.send_json({'user': {'id': row['id'], 'name': row['display_name'], 'role': row['role']}, 'csrf': csrf}, cookie=token)
                user = self.authenticate(db)
                if user is None:
                    return self.error_json('Please log in.', 401)
                if method != 'GET' and not hmac.compare_digest(self.headers.get('X-CSRF-Token', ''), user['csrf']):
                    return self.error_json('Session verification failed. Please refresh and log in.', 403)
                # The vault API stores only browser-encrypted blobs. The server never
                # receives a master key or plaintext credential fields.
                if method == 'GET' and path == '/api/vault/status':
                    meta = db.execute('SELECT salt,verifier_iv,verifier_ciphertext FROM vault_meta WHERE id=1').fetchone()
                    return self.send_json({'configured': bool(meta), 'salt': meta['salt'] if meta else None,
                        'verifier_iv': meta['verifier_iv'] if meta else None,
                        'verifier_ciphertext': meta['verifier_ciphertext'] if meta else None,
                        'count': db.execute('SELECT COUNT(*) FROM vault_items').fetchone()[0]})
                if method == 'POST' and path == '/api/vault/setup':
                    data = self.parse_body()
                    salt = clean_text(data.get('salt'), 'Salt', 128)
                    iv = clean_text(data.get('verifier_iv'), 'Verifier IV', 128)
                    ciphertext = clean_text(data.get('verifier_ciphertext'), 'Verifier ciphertext', 512)
                    if not re.fullmatch(r'[A-Za-z0-9_-]{20,64}', salt) or not re.fullmatch(r'[A-Za-z0-9_-]{12,32}', iv) or not re.fullmatch(r'[A-Za-z0-9_-]{40,256}', ciphertext):
                        raise ValueError('Invalid vault encryption metadata.')
                    if db.execute('SELECT 1 FROM vault_meta WHERE id=1').fetchone():
                        return self.error_json('Vault is already initialized.', 409)
                    db.execute('INSERT INTO vault_meta(id,salt,verifier_iv,verifier_ciphertext) VALUES(1,?,?,?)', (salt,iv,ciphertext))
                    return self.send_json({'ok': True}, 201)
                if method == 'GET' and path == '/api/vault/items':
                    rows = db.execute('SELECT id,iv,ciphertext,created_at,updated_at FROM vault_items ORDER BY updated_at DESC,id DESC').fetchall()
                    return self.send_json({'items':[dict(r) for r in rows]})
                if method == 'POST' and path == '/api/vault/items':
                    data = self.parse_body()
                    iv = clean_text(data.get('iv'), 'Encryption IV', 64)
                    ciphertext = clean_text(data.get('ciphertext'), 'Encrypted entry', 150000)
                    if not re.fullmatch(r'[A-Za-z0-9_-]{12,32}', iv) or not re.fullmatch(r'[A-Za-z0-9_-]{16,150000}', ciphertext):
                        raise ValueError('Invalid encrypted entry.')
                    if not db.execute('SELECT 1 FROM vault_meta WHERE id=1').fetchone():
                        return self.error_json('Initialize the vault first.', 409)
                    cur = db.execute('INSERT INTO vault_items(iv,ciphertext,created_by) VALUES(?,?,?)', (iv,ciphertext,user['id']))
                    return self.send_json({'id':cur.lastrowid}, 201)
                match_vault = re.fullmatch(r'/api/vault/items/(\d+)', path)
                if match_vault and method == 'PUT':
                    data = self.parse_body()
                    iv = clean_text(data.get('iv'), 'Encryption IV', 64)
                    ciphertext = clean_text(data.get('ciphertext'), 'Encrypted entry', 150000)
                    if not re.fullmatch(r'[A-Za-z0-9_-]{12,32}', iv) or not re.fullmatch(r'[A-Za-z0-9_-]{16,150000}', ciphertext):
                        raise ValueError('Invalid encrypted entry.')
                    cur = db.execute('UPDATE vault_items SET iv=?,ciphertext=?,updated_at=CURRENT_TIMESTAMP WHERE id=?', (iv,ciphertext,int(match_vault.group(1))))
                    if not cur.rowcount: return self.error_json('Vault entry not found.',404)
                    return self.send_json({'ok':True})
                if match_vault and method == 'DELETE':
                    cur = db.execute('DELETE FROM vault_items WHERE id=?',(int(match_vault.group(1)),))
                    if not cur.rowcount: return self.error_json('Vault entry not found.',404)
                    return self.send_json({'ok':True})
                if method == 'POST' and path == '/api/vault/reset':
                    data = self.parse_body()
                    if data.get('confirmation') != 'DELETE VAULT PERMANENTLY':
                        raise ValueError('Vault reset confirmation did not match.')
                    db.execute('DELETE FROM vault_items')
                    db.execute('DELETE FROM vault_meta')
                    return self.send_json({'ok':True})
                if method == 'GET' and path == '/api/me':
                    return self.send_json({'user': {'id': user['id'], 'name': user['display_name'], 'role': user['role']}, 'csrf': user['csrf']})
                if method == 'POST' and path == '/api/logout':
                    token = SimpleCookie(); token.load(self.headers.get('Cookie', ''))
                    if 'homeledger' in token:
                        db.execute('DELETE FROM sessions WHERE token_hash=?', (hashlib.sha256(token['homeledger'].value.encode()).hexdigest(),))
                    return self.send_json({'ok': True}, cookie='; Max-Age=0')
                if method == 'GET' and path == '/api/transactions':
                    month = valid_month(query.get('month', [date.today().strftime('%Y-%m')])[0])
                    try:
                        offset = int(query.get('offset', ['0'])[0])
                    except ValueError:
                        raise ValueError('Invalid offset.')
                    if offset < 0 or offset > 1_000_000:
                        raise ValueError('Invalid offset.')
                    start, end = month + '-01', month_advance(month, 1) + '-01'
                    total = db.execute('SELECT COUNT(*) FROM transactions WHERE tx_date>=? AND tx_date<?', (start, end)).fetchone()[0]
                    rows = db.execute('''SELECT t.*, u.display_name creator FROM transactions t JOIN users u ON u.id=t.created_by
                        WHERE tx_date>=? AND tx_date<? ORDER BY tx_date DESC, t.id DESC LIMIT 100 OFFSET ?''', (start, end, offset)).fetchall()
                    return self.send_json({'items': [db_tx(r) for r in rows], 'total': total, 'has_more': offset+len(rows)<total})
                if method == 'POST' and path == '/api/transactions':
                    data = self.parse_body()
                    v = tx_payload(data)
                    with db:
                        cur = db.execute('INSERT INTO transactions(tx_date,kind,category,amount_paise,note,created_by) VALUES(?,?,?,?,?,?)', (*v, user['id']))
                    return self.send_json({'id': cur.lastrowid}, 201)
                match = re.fullmatch(r'/api/transactions/(\d+)', path)
                if match and method in ('PUT', 'DELETE'):
                    id_ = int(match.group(1))
                    if not db.execute('SELECT 1 FROM transactions WHERE id=?', (id_,)).fetchone():
                        return self.error_json('Transaction not found.', 404)
                    if method == 'DELETE':
                        db.execute('DELETE FROM transactions WHERE id=?', (id_,))
                    else:
                        v = tx_payload(self.parse_body())
                        db.execute('UPDATE transactions SET tx_date=?,kind=?,category=?,amount_paise=?,note=? WHERE id=?', (*v, id_))
                    return self.send_json({'ok': True})
                if method == 'GET' and path == '/api/investments':
                    rows = db.execute('SELECT * FROM investments ORDER BY asset_type, name COLLATE NOCASE, id').fetchall()
                    return self.send_json({'items': [db_asset(r) for r in rows]})
                if method == 'POST' and path == '/api/investments':
                    v = asset_payload(self.parse_body())
                    cur = db.execute('''INSERT INTO investments(name,asset_type,owner,invested_paise,value_paise,updated_on,note,created_by)
                        VALUES(?,?,?,?,?,?,?,?)''', (*v, user['id']))
                    return self.send_json({'id': cur.lastrowid}, 201)
                match = re.fullmatch(r'/api/investments/(\d+)', path)
                if match and method in ('PUT', 'DELETE'):
                    id_ = int(match.group(1))
                    if not db.execute('SELECT 1 FROM investments WHERE id=?', (id_,)).fetchone():
                        return self.error_json('Investment not found.', 404)
                    if method == 'DELETE':
                        db.execute('DELETE FROM investments WHERE id=?', (id_,))
                    else:
                        v = asset_payload(self.parse_body())
                        db.execute('''UPDATE investments SET name=?,asset_type=?,owner=?,invested_paise=?,value_paise=?,updated_on=?,note=? WHERE id=?''', (*v, id_))
                    return self.send_json({'ok': True})
                if method == 'GET' and path == '/api/summary':
                    month = valid_month(query.get('month', [date.today().strftime('%Y-%m')])[0])
                    start, end = month+'-01', month_advance(month, 1)+'-01'
                    totals = aggregate(db, start, end)
                    categories = [{'category': r['category'], 'amount': r['amount']/100} for r in
                        db.execute('''SELECT category,SUM(amount_paise) amount FROM transactions
                            WHERE kind='expense' AND tx_date>=? AND tx_date<? GROUP BY category ORDER BY amount DESC''', (start, end))]
                    allocations = [{'category': r['category'], 'amount': r['amount']/100} for r in
                        db.execute('''SELECT category,SUM(amount_paise) amount FROM transactions
                            WHERE kind='saving' AND tx_date>=? AND tx_date<? GROUP BY category ORDER BY amount DESC''', (start, end))]
                    activity = [db_tx(r) for r in db.execute('''SELECT t.*,u.display_name creator FROM transactions t JOIN users u ON u.id=t.created_by
                        WHERE tx_date>=? AND tx_date<? ORDER BY tx_date DESC,t.id DESC LIMIT 5''', (start, end))]
                    assets = db.execute('SELECT COALESCE(SUM(invested_paise),0) invested,COALESCE(SUM(value_paise),0) value FROM investments').fetchone()
                    return self.send_json({'month': month, 'totals': totals, 'categories': categories, 'allocations': allocations, 'recent': activity,
                        'assets': {'invested': assets['invested']/100, 'value': assets['value']/100}})
                if method == 'GET' and path == '/api/reports':
                    month = valid_month(query.get('month', [date.today().strftime('%Y-%m')])[0])
                    months = [month_advance(month, i) for i in range(-11, 1)]
                    history = [{'month': m, **aggregate(db, m+'-01', month_advance(m, 1)+'-01')} for m in months]
                    start, end = months[0]+'-01', month_advance(month, 1)+'-01'
                    by_category = [{'category': r['category'], 'amount': r['amount']/100} for r in db.execute('''
                        SELECT category,SUM(amount_paise) amount FROM transactions
                        WHERE kind='expense' AND tx_date>=? AND tx_date<? GROUP BY category ORDER BY amount DESC''', (start, end))]
                    return self.send_json({'history': history, 'by_category': by_category})
                if method == 'GET' and path == '/api/export.csv':
                    rows = db.execute('''SELECT t.tx_date,t.kind,t.category,t.amount_paise,t.note,u.display_name FROM transactions t
                        JOIN users u ON u.id=t.created_by ORDER BY t.tx_date,t.id''').fetchall()
                    output = io.StringIO()
                    writer = csv.writer(output)
                    writer.writerow(['Date','Type','Category','Amount (INR)','Note','Recorded by'])
                    def csv_safe(text):
                        # Prevent spreadsheet formula execution when CSV is opened in Excel.
                        return "'" + text if text.lstrip().startswith(('=', '+', '-', '@', '\t', '\r', '\n')) else text
                    for r in rows:
                        writer.writerow([r['tx_date'],r['kind'],csv_safe(r['category']),f"{r['amount_paise']/100:.2f}",csv_safe(r['note']),csv_safe(r['display_name'])])
                    body = ('\ufeff'+output.getvalue()).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type','text/csv; charset=utf-8')
                    self.send_header('Content-Disposition','attachment; filename="homeledger-transactions.csv"')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Content-Length',str(len(body)))
                    self.end_headers(); self.wfile.write(body)
                    return
                return self.error_json('Not found.', 404)
        except ValueError as exc:
            self.error_json(str(exc), 400)
        except sqlite3.IntegrityError:
            self.error_json('That value conflicts with existing data.', 409)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.log_error('Unhandled server error on %s', path)
            self.error_json('Unexpected server error.', 500)


def main():
    parser = argparse.ArgumentParser(description='HomeLedger household finance app')
    parser.add_argument('--host', default='127.0.0.1', help='Bind address (default: localhost only)')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    init_db()
    server = ThreadingHTTPServer((args.host, args.port), App)
    print(f'HomeLedger ready: http://{args.host}:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nShutting down...')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
