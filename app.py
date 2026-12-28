import os, re, gzip, io, json, sqlite3, secrets, hmac, threading, time, base64, urllib.request, urllib.parse, urllib.error
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from flask import Flask, request, jsonify, session, Response
from werkzeug.security import generate_password_hash, check_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
def _pick_db_path():
    env = os.environ.get('DB_PATH')
    if env:
        return env
    local = os.path.join(BASE, 'store.db')
    try:
        with open(local, 'a'):
            pass
        return local
    except OSError:
        return os.path.join('/tmp', 'store.db')


DB_PATH = _pick_db_path()
SL_TZ = timezone(timedelta(hours=5, minutes=30))
STORE_NAME = 'Hasiya Top Up Store'

# ---- UcBot (ffapi.ucbot.net, Singapore shell). Secrets come only from environment variables.
UCBOT_BASE = os.environ.get('UCBOT_TOPUP_BASE', 'https://ffapi.ucbot.net').rstrip('/')
UCBOT_TOKEN = os.environ.get('UCBOT_TOKEN', '').strip()
UCBOT_SHELL_CODE = os.environ.get('UCBOT_SHELL_CODE', 'lksgshell').strip()
SHELL_USERNAME = os.environ.get('SHELL_USERNAME', '').strip()
SHELL_PASSWORD = os.environ.get('SHELL_PASSWORD', '')
SHELL_AUTOCODE = os.environ.get('SHELL_AUTOCODE', '').strip()

ADMIN_USER = os.environ.get('ADMIN_USER', '').strip()
ADMIN_PASS = os.environ.get('ADMIN_PASS', '')

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                  PERMANENT_SESSION_LIFETIME=timedelta(days=7), MAX_CONTENT_LENGTH=30 * 1024 * 1024)

USERNAME_RE = re.compile(r'^[A-Za-z0-9_]{3,20}$')
ACCOUNT_ROLES = ('customer', 'seller')          # the admin creates these; nobody signs up
IMAGE_TYPES = ('image/png', 'image/jpeg', 'image/webp')
MAX_IMAGE_BYTES = 300 * 1024
CATEGORIES = [('membership', 'Memberships'), ('evo', 'EVO Wallet'),
              ('levelup', 'Level Up Pass'), ('topup', 'Top Up Event')]

# id, category, name, amount, default price (Rs), UcBot package code, sort
PRODUCTS = [
    ('ff-weekly-lite', 'membership', 'Weekly Lite Membership', '', 130, 'LITE', 1),
    ('ff-weekly', 'membership', 'Weekly Membership', '', 590, 'WEEKLY', 2),
    ('ff-monthly', 'membership', 'Monthly Membership', '', 2950, 'MONTHLY', 3),
    ('evo-3d', 'evo', 'EVO 3 Days', '', 0, '3D', 4),
    ('evo-7d', 'evo', 'EVO 7 Days', '', 0, '7D', 5),
    ('evo-30d', 'evo', 'EVO 30 Days', '', 0, '30D', 6),
    ('lvl6', 'levelup', 'Level Up 6', '', 0, 'lvl6', 7),
    ('lvl10', 'levelup', 'Level Up 10', '', 0, 'lvl10', 8),
    ('lvl15', 'levelup', 'Level Up 15', '', 0, 'lvl15', 9),
    ('lvl20', 'levelup', 'Level Up 20', '', 0, 'lvl20', 10),
    ('lvl25', 'levelup', 'Level Up 25', '', 0, 'lvl25', 11),
    ('lvl30', 'levelup', 'Level Up 30', '', 0, 'lvl30', 12),
    ('ff-d25', 'topup', 'Diamond × 25', '25', 100, '25', 13),
    ('ff-d100', 'topup', 'Diamond × 100', '100', 350, '100', 14),
    ('ff-d310', 'topup', 'Diamond × 310', '310', 1050, '310', 15),
    ('ff-d520', 'topup', 'Diamond × 520', '520', 1750, '520', 16),
    ('ff-d1060', 'topup', 'Diamond × 1060', '1060', 3400, '1060', 17),
    ('ff-d2180', 'topup', 'Diamond × 2180', '2180', 6800, '2180', 18),
    ('ff-d5600', 'topup', 'Diamond × 5600', '5600', 16800, '5600', 19),
    ('ff-d11500', 'topup', 'Diamond × 11500', '11500', 34000, '11500', 20),
]


# ---- database ----------------------------------------------------------------
@contextmanager
def tx():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with tx() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS users(
            username TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'customer', balance INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS products(
            id TEXT PRIMARY KEY, category TEXT NOT NULL, name TEXT NOT NULL,
            amount TEXT NOT NULL DEFAULT '', price INTEGER NOT NULL DEFAULT 0,
            ucbot_code TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
            sort INTEGER NOT NULL DEFAULT 0, image_type TEXT NOT NULL DEFAULT '',
            image_b64 TEXT NOT NULL DEFAULT '')''')
        c.execute('''CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, uid TEXT NOT NULL,
            player_name TEXT NOT NULL DEFAULT '', product_id TEXT, product_name TEXT,
            product_amount TEXT NOT NULL DEFAULT '', price INTEGER, status TEXT, detail TEXT, created TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')''')
        # Columns added by earlier versions of this app (ignored if they already exist).
        for stmt in ("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'customer'",
                     "ALTER TABLE products ADD COLUMN image_type TEXT NOT NULL DEFAULT ''",
                     "ALTER TABLE products ADD COLUMN image_b64 TEXT NOT NULL DEFAULT ''",
                     "ALTER TABLE orders ADD COLUMN player_name TEXT NOT NULL DEFAULT ''",
                     "ALTER TABLE orders ADD COLUMN product_amount TEXT NOT NULL DEFAULT ''",
                     "ALTER TABLE orders ADD COLUMN balance_before INTEGER",
                     "ALTER TABLE orders ADD COLUMN balance_after INTEGER"):
            try:
                c.execute(stmt)
            except sqlite3.OperationalError:
                pass
        if c.execute('SELECT COUNT(*) FROM products').fetchone()[0] == 0:
            c.executemany('INSERT INTO products(id,category,name,amount,price,ucbot_code,sort) VALUES(?,?,?,?,?,?,?)',
                          [(i, cat, n, a, p, code, so) for i, cat, n, a, p, code, so in PRODUCTS])


init_db()


def _stored_secret():
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('secret_key',?)", (secrets.token_hex(32),))
        return c.execute("SELECT value FROM settings WHERE key='secret_key'").fetchone()['value']


app.secret_key = os.environ.get('SECRET_KEY') or _stored_secret()


# ---- helpers -----------------------------------------------------------------
def now():
    return datetime.now(SL_TZ).strftime('%Y-%m-%d %H:%M:%S')


def fail(msg, code=400):
    return jsonify(error=msg), code


def clean_uid(body):
    uid = re.sub(r'\D', '', str((body or {}).get('uid', '')))
    return uid if 6 <= len(uid) <= 15 else ''


def get_setting(key, default=''):
    with tx() as c:
        r = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return r['value'] if r else default


def set_setting(key, value):
    with tx() as c:
        c.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                  (key, value))


def current_account():
    """(role, username, balance). role is None when nobody is logged in."""
    if session.get('role') == 'admin':
        return 'admin', ADMIN_USER, None
    user = session.get('user')
    if not user:
        return None, None, None
    with tx() as c:
        row = c.execute('SELECT username, role, balance FROM users WHERE username=?', (user,)).fetchone()
    if not row:
        session.clear()
        return None, None, None
    return row['role'], row['username'], row['balance']


def admin_only():
    return session.get('role') == 'admin'


# ---- UcBot top-up ------------------------------------------------------------
def _json_or_none(raw):
    try:
        return json.loads(raw.decode('utf-8', 'replace'))
    except (ValueError, AttributeError):
        return None


HTTP_MESSAGES = {
    401: 'The top-up service rejected the API token. Ask the admin.',
    402: 'Top-up credits are used up or the token expired. Ask the admin.',
    403: 'The top-up service blocked this server. Ask the admin.',
    429: 'Too many top-ups at once. Wait a minute and try again.',
    500: 'The top-up service had an internal error. You were not charged.',
}


class Unknown(RuntimeError):
    """UcBot may or may not have delivered the top-up."""


def ucbot_topup(orderid, uid, package):
    """POST /topup-sync. Returns the decoded response body."""
    if not (UCBOT_TOKEN and SHELL_USERNAME and SHELL_PASSWORD and SHELL_AUTOCODE):
        raise RuntimeError('The top-up service is not set up yet. Ask the admin.')
    body = json.dumps({
        'orderid': str(orderid), 'playerid': uid, 'code': UCBOT_SHELL_CODE, 'package': str(package),
        'username': SHELL_USERNAME, 'password': SHELL_PASSWORD, 'autocode': SHELL_AUTOCODE,
    }).encode('utf-8')
    req = urllib.request.Request(UCBOT_BASE + '/topup-sync', data=body, method='POST', headers={
        'Authorization': UCBOT_TOKEN, 'Content-Type': 'application/json',
        'Accept': 'application/json', 'User-Agent': 'HasiyaStore/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            raw = r.read(256 * 1024)
    except urllib.error.HTTPError as exc:
        data = _json_or_none(exc.read(64 * 1024)) or {}
        if exc.code >= 500:
            raise Unknown('The top-up service had an error.')
        raise RuntimeError(HTTP_MESSAGES.get(exc.code) or str(data.get('error') or 'The top-up was declined.'))
    except Exception:
        raise Unknown('No answer from the top-up service.')
    data = _json_or_none(raw)
    if not isinstance(data, dict):
        raise Unknown('Unexpected answer from the top-up service.')
    return data


# ---- webhook -----------------------------------------------------------------
def order_payload(oid, event):
    with tx() as c:
        o = c.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone()
        bal = c.execute('SELECT balance FROM users WHERE username=?', (o['username'],)).fetchone()
    return {
        'event': event, 'store': STORE_NAME, 'order_id': o['id'], 'status': o['status'],
        'created': o['created'], 'sent_at': now(), 'customer': o['username'],
        'player_uid': o['uid'], 'player_name': o['player_name'], 'product_id': o['product_id'],
        'product_name': o['product_name'], 'product_amount': o['product_amount'], 'price': o['price'],
        'wallet_balance_now': bal['balance'] if bal else None, 'detail': o['detail'],
    }


def _post_webhook(url, payload, attempts=3):
    body = json.dumps(payload).encode('utf-8')
    last = ''
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, data=body, method='POST', headers={
                'Content-Type': 'application/json', 'User-Agent': 'HasiyaStore/1.0'})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, ''
        except urllib.error.HTTPError as exc:
            last = f'HTTP {exc.code}'
        except Exception as exc:
            last = str(exc)[:200]
        time.sleep(2 ** i)
    return 0, last


def send_webhook(payload):
    url = get_setting('webhook_url')
    if not url:
        return

    def run():
        status, err = _post_webhook(url, payload)
        if status < 200 or status >= 300:
            app.logger.warning('webhook failed for order %s: %s', payload.get('order_id'), err or status)
    threading.Thread(target=run, daemon=True).start()


DISCORD_RE = re.compile(r'^https://(?:(?:ptb|canary)\.)?(?:discord|discordapp)\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+/?$')


def make_pdf(lines):
    """A one-page PDF with plain text lines. No extra packages needed."""
    def esc(t):
        t = str(t).encode('latin-1', 'replace').decode('latin-1')
        return t.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    ops = []
    y = 790
    for i, line in enumerate(lines):
        size, font = (18, 'F2') if i == 0 else (11, 'F1')
        ops.append(f'BT /{font} {size} Tf 50 {y} Td ({esc(line)}) Tj ET')
        y -= 26 if i == 0 else 17
    content = '\n'.join(ops).encode('latin-1')
    objs = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>',
        b'<< /Length %d >>\nstream\n' % len(content) + content + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>',
    ]
    out = b'%PDF-1.4\n'
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n'.encode() + body + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode()
    for off in offsets:
        out += f'{off:010d} 00000 n \n'.encode()
    out += f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()
    return out


def invoice_number(oid):
    return f'HST-{int(oid):06d}'


def receipt_data(o):
    try:
        d = json.loads(o['detail'] or '{}')
        ids = d.get('trx_ids') or [d.get('trx_id')]
        trx = ', '.join(str(x) for x in ids if x) or '-'
    except (ValueError, TypeError, AttributeError):
        trx = '-'
    return {'id': o['id'], 'invoice': invoice_number(o['id']), 'date': o['created'], 'status': o['status'],
            'customer': o['username'], 'uid': o['uid'], 'player': o['player_name'] or '-',
            'product': o['product_name'], 'price': o['price'], 'trx': trx,
            'before': o['balance_before'], 'after': o['balance_after']}


def receipt_pdf(r):
    money = lambda n: '-' if n is None else f'Rs. {int(n):,}'
    def text(x, y, t, size=12, bold=False, color='0.1 0.08 0.18'):
        t = str(t).encode('cp1252', 'replace').decode('cp1252')
        t = t.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
        return f'{color} rg BT /F{2 if bold else 1} {size} Tf {x} {y} Td ({t}) Tj ET'
    ops = ['0.36 0.17 0.70 rg 0 742 595 100 re f',
           text(40, 797, STORE_NAME, 22, True, '1 1 1'), text(40, 770, 'Payment receipt', 13, color='1 1 1'),
           text(430, 797, r['invoice'], 14, True, '1 1 1'), text(430, 770, r['date'], 10, color='1 1 1')]
    y = 705
    rows = [('Order ID', r['id']), ('Status', r['status'].title()), ('Customer', r['customer']),
            ('Player UID', r['uid']), ('Player name', r['player']), ('Product', r['product']),
            ('Transaction ID', r['trx']), ('Wallet before', money(r['before'])),
            ('Amount deducted', money(0 if r['status'] == 'refunded' else r['price'])),
            ('Wallet after', money(r['price'] + r['after'] if r['status'] == 'refunded' and r['after'] is not None else r['after']))]
    for label, value in rows:
        value = str(value)
        parts = [value[i:i + 48] for i in range(0, len(value), 48)] or ['-']
        ops.append(text(40, y, label, color='0.42 0.36 0.58'))
        for part in parts:
            ops.append(text(200, y, part, 13, True))
            y -= 20
        ops.append(f'0.9 0.88 0.96 RG 40 {y + 6} m 555 {y + 6} l S')
        y -= 18
    ops.append(text(40, 60, 'Thank you for your purchase.', 11))
    content = '\n'.join(ops).encode('cp1252')
    font = b'<< /Type /Font /Subtype /Type1 /Encoding /WinAnsiEncoding /BaseFont /'
    objs = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R '
            b'/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>',
            b'<< /Length %d >>\nstream\n' % len(content) + content + b'\nendstream',
            font + b'Helvetica >>', font + b'Helvetica-Bold >>']
    out, offs = b'%PDF-1.4\n', []
    for i, body in enumerate(objs, 1):
        offs.append(len(out))
        out += b'%d 0 obj\n' % i + body + b'\nendobj\n'
    xref = len(out)
    out += b'xref\n0 7\n0000000000 65535 f \n' + b''.join(b'%010d 00000 n \n' % o for o in offs)
    return out + b'trailer\n<< /Size 7 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % xref


def discord_post_file(url, filename, data, content):
    boundary = secrets.token_hex(16)
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
            f'Content-Type: application/json\r\n\r\n').encode()
    body = head + json.dumps({'content': content}).encode('utf-8')
    body += (f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="{filename}"\r\n'
             f'Content-Type: application/pdf\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    req = urllib.request.Request(url, data=body, method='POST', headers={
        'Content-Type': f'multipart/form-data; boundary={boundary}', 'User-Agent': 'HasiyaStore/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, ''
    except urllib.error.HTTPError as exc:
        return 0, f'HTTP {exc.code}'
    except Exception as exc:
        return 0, str(exc)[:200]


def send_invoice(oid):
    """Builds the invoice PDF for a completed order and posts it to the Discord channel."""
    url = get_setting('discord_invoice_url')
    if not url:
        return
    with tx() as c:
        o = c.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone()
    if not o:
        return
    pdf = receipt_pdf(receipt_data(o))
    name = invoice_number(oid) + '.pdf'
    content = f'New top-up: {invoice_number(oid)} by {o["username"]} · {o["product_name"]} · Rs. {int(o["price"] or 0):,}'

    def run():
        last = ''
        for i in range(3):
            status, last = discord_post_file(url, name, pdf, content)
            if 200 <= status < 300:
                return
            time.sleep(2 ** i)
        app.logger.warning('discord invoice failed for %s: %s', invoice_number(oid), last)
    threading.Thread(target=run, daemon=True).start()


def valid_webhook(url):
    return bool(re.match(r'^https://[^\s]+$', url))


# ---- pages and public store --------------------------------------------------
@app.route('/')
def index():
    return Response(INDEX_HTML, mimetype='text/html')


@app.route('/api/products')
def products():
    with tx() as c:
        rows = c.execute('SELECT * FROM products WHERE enabled=1 ORDER BY sort').fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['buyable'] = int(d['price']) > 0 and bool(d['ucbot_code'])
        d['image'] = f"/api/product-image/{d['id']}" if d['image_b64'] else ''
        for k in ('image_b64', 'image_type', 'ucbot_code'):
            d.pop(k, None)
        out.append(d)
    return jsonify(categories=[{'key': k, 'title': t} for k, t in CATEGORIES], products=out)


@app.route('/api/product-image/<pid>')
def product_image(pid):
    with tx() as c:
        r = c.execute('SELECT image_type, image_b64 FROM products WHERE id=?', (pid,)).fetchone()
    if not r or not r['image_b64']:
        return fail('No picture for this product.', 404)
    return Response(base64.b64decode(r['image_b64']), mimetype=r['image_type'] or 'image/png',
                    headers={'Cache-Control': 'public, max-age=300'})


@app.route('/api/check-uid', methods=['POST'])
def check_uid():
    return fail('This API has no separate UID check. The game name is shown after the top-up completes.', 501)


# ---- login, logout, me -------------------------------------------------------
@app.route('/api/login', methods=['POST'])
def login():
    body = request.get_json(silent=True) or {}
    username = str(body.get('username', '')).strip()
    password = str(body.get('password', ''))
    if ADMIN_USER and ADMIN_PASS and username == ADMIN_USER and hmac.compare_digest(password, ADMIN_PASS):
        session.clear()
        session.permanent = True
        session['role'] = 'admin'
        return jsonify(role='admin', username=ADMIN_USER)
    with tx() as c:
        row = c.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
    if not row or not check_password_hash(row['password_hash'], password):
        return fail('Wrong username or password.', 401)
    session.clear()
    session.permanent = True
    session['user'] = row['username']
    return jsonify(role=row['role'], username=row['username'], balance=row['balance'])


@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify(ok=True)


@app.route('/api/me')
def me():
    role, name, bal = current_account()
    if role is None:
        return jsonify(role=None)
    if role == 'admin':
        return jsonify(role='admin', username=name)
    return jsonify(role=role, username=name, balance=bal)


# ---- buying (customers and sellers) ------------------------------------------
@app.route('/api/buy', methods=['POST'])
def buy():
    role, user, _ = current_account()
    if role not in ACCOUNT_ROLES:
        return fail('Please log in first.', 401)
    body = request.get_json(silent=True) or {}
    uid = clean_uid(body)
    if not uid:
        return fail('Enter a valid Free Fire UID.')
    with tx() as c:
        p = c.execute('SELECT * FROM products WHERE id=? AND enabled=1', (str(body.get('product_id', '')),)).fetchone()
    if not p:
        return fail('Product not found.', 404)
    price = int(p['price'])
    if price <= 0:
        return fail('This item is not priced yet.')
    if not p['ucbot_code']:
        return fail('This item is not linked to the top-up service yet.')

    # Take the money first with a conditional update, so two buys can't overspend the wallet.
    with tx() as c:
        cur = c.execute('UPDATE users SET balance=balance-? WHERE username=? AND balance>=?', (price, user, price))
        if cur.rowcount == 0:
            return fail('Not enough wallet balance.')
        left = c.execute('SELECT balance FROM users WHERE username=?', (user,)).fetchone()['balance']
        oid = c.execute('INSERT INTO orders(username,uid,player_name,product_id,product_name,product_amount,'
                        'price,status,detail,created) VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (user, uid, str(body.get('player_name', ''))[:60], p['id'], p['name'], p['amount'],
                         price, 'pending', '', now())).lastrowid
        c.execute('UPDATE orders SET balance_before=?, balance_after=? WHERE id=?', (left + price, left, oid))
    try:
        data = ucbot_topup(oid, uid, p['ucbot_code'])
        state = str(data.get('status', '')).lower()
        if state in ('error', 'failed'):
            raise RuntimeError(str(data.get('error') or 'The top-up was declined.'))
        if state != 'success':
            raise Unknown('Unclear answer from the top-up service.')
    except Unknown as exc:
        with tx() as c:
            c.execute("UPDATE orders SET status='review', detail=? WHERE id=?", (str(exc)[:300], oid))
        send_webhook(order_payload(oid, 'topup.review'))
        return buy_result(oid, user, 'Order is being checked. Do not buy it again.')
    except RuntimeError as exc:
        with tx() as c:
            c.execute('UPDATE users SET balance=balance+? WHERE username=?', (price, user))
            c.execute("UPDATE orders SET status='refunded', detail=? WHERE id=?", (str(exc)[:300], oid))
        send_webhook(order_payload(oid, 'topup.refunded'))
        return fail(f'Top-up failed: {exc} Your wallet was refunded.', 502)

    with tx() as c:
        c.execute('UPDATE orders SET status=?, player_name=?, detail=? WHERE id=?',
                  ('completed', str(data.get('nickname') or '')[:60], json.dumps(data, ensure_ascii=False)[:2000], oid))
    send_webhook(order_payload(oid, 'topup.completed'))
    send_invoice(oid)
    return buy_result(oid, user, 'Top-up completed.')


def buy_result(oid, user, message):
    with tx() as c:
        o = c.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone()
        bal = c.execute('SELECT balance FROM users WHERE username=?', (user,)).fetchone()['balance']
    return jsonify(ok=True, message=message, balance=bal, receipt=receipt_data(o))


@app.route('/api/orders/<int:oid>/receipt')
def order_receipt(oid):
    role, user, _ = current_account()
    if role is None:
        return fail('Please log in first.', 401)
    with tx() as c:
        o = c.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone()
    if not o or (role != 'admin' and o['username'] != user):
        return fail('Order not found.', 404)
    return Response(receipt_pdf(receipt_data(o)), mimetype='application/pdf',
                    headers={'Content-Disposition': f'attachment; filename={invoice_number(oid)}.pdf'})


@app.route('/api/admin/order-resolve', methods=['POST'])
def admin_order_resolve():
    """Admin closes an unclear order after checking it in UcBot."""
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if action not in ('completed', 'refunded'):
        return fail('Unknown action.')
    cutoff = (datetime.now(SL_TZ) - timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S')
    with tx() as c:
        cur = c.execute("UPDATE orders SET status=? WHERE id=? AND (status='review' OR (status='pending' AND created<?))",
                        (action, body.get('id'), cutoff))
        if cur.rowcount == 0:
            return fail('This order is already closed or still processing.')
        if action == 'refunded':
            c.execute('UPDATE users SET balance=balance+(SELECT price FROM orders WHERE id=?) '
                      'WHERE username=(SELECT username FROM orders WHERE id=?)', (body.get('id'), body.get('id')))
    return jsonify(ok=True)


@app.route('/api/orders')
def orders():
    role, user, _ = current_account()
    if role not in ACCOUNT_ROLES:
        return jsonify(orders=[])
    with tx() as c:
        rows = c.execute('SELECT * FROM orders WHERE username=? ORDER BY id DESC LIMIT 50', (user,)).fetchall()
    return jsonify(orders=[dict(r) for r in rows])


# ---- admin: accounts, wallets, products --------------------------------------
@app.route('/api/admin/data')
def admin_data():
    if not admin_only():
        return fail('Admin only.', 403)
    with tx() as c:
        users = [dict(r) for r in c.execute('SELECT username, role, balance, created FROM users ORDER BY created DESC')]
        prods = [dict(r) for r in c.execute(
            'SELECT id, category, name, amount, price, ucbot_code, enabled, sort, '
            "(image_b64 <> '') AS has_image FROM products ORDER BY sort")]
        orders_ = [dict(r) for r in c.execute('SELECT * FROM orders ORDER BY id DESC LIMIT 100')]
    return jsonify(users=users, products=prods, orders=orders_)


@app.route('/api/admin/users', methods=['POST'])
def admin_create_user():
    """Admin creates an account. There is no public sign-up."""
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    username = str(body.get('username', '')).strip()
    password = str(body.get('password', ''))
    if not USERNAME_RE.match(username):
        return fail('Username must be 3-20 letters, numbers or _.')
    if len(password) < 6:
        return fail('Password must be at least 6 characters.')
    if ADMIN_USER and username.lower() == ADMIN_USER.lower():
        return fail('This username is not available.')
    try:
        with tx() as c:
            c.execute('INSERT INTO users(username,password_hash,role,balance,created) VALUES(?,?,?,0,?)',
                      (username, generate_password_hash(password), 'customer', now()))
    except sqlite3.IntegrityError:
        return fail('This username is already taken.')
    return jsonify(ok=True)


@app.route('/api/admin/role', methods=['POST'])
def admin_role():
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    role = str(body.get('role', ''))
    if role not in ACCOUNT_ROLES:
        return fail('Role must be customer or seller.')
    with tx() as c:
        cur = c.execute('UPDATE users SET role=? WHERE username=?', (role, str(body.get('username', ''))))
        if cur.rowcount == 0:
            return fail('User not found.', 404)
    return jsonify(ok=True)


@app.route('/api/admin/balance', methods=['POST'])
def admin_balance():
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    try:
        amount = int(body.get('amount', 0))
    except (TypeError, ValueError):
        return fail('Amount must be a whole number.')
    with tx() as c:
        cur = c.execute('UPDATE users SET balance=MAX(0, balance+?) WHERE username=?',
                        (amount, str(body.get('username', ''))))
        if cur.rowcount == 0:
            return fail('User not found.', 404)
    return jsonify(ok=True)


@app.route('/api/admin/product', methods=['POST'])
def admin_product():
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    pid = str(body.get('id', ''))
    with tx() as c:
        row = c.execute('SELECT * FROM products WHERE id=?', (pid,)).fetchone()
        if not row:
            return fail('Product not found.', 404)
        try:
            price = max(0, int(body.get('price', row['price'])))
        except (TypeError, ValueError):
            return fail('Price must be a whole number.')
        enabled = 1 if body.get('enabled', row['enabled']) in (True, 1, '1') else 0
        code = str(body.get('ucbot_code', row['ucbot_code'])).strip()[:80]
        c.execute('UPDATE products SET price=?, enabled=?, ucbot_code=? WHERE id=?', (price, enabled, code, pid))
    return jsonify(ok=True)


@app.route('/api/admin/product-image', methods=['POST'])
def admin_product_image():
    """Upload one product picture (PNG, JPEG or WebP, up to 300 KB)."""
    if not admin_only():
        return fail('Admin only.', 403)
    f = request.files.get('file')
    pid = request.form.get('id', '')
    if not f:
        return fail('Choose a picture first.')
    if f.mimetype not in IMAGE_TYPES:
        return fail('Use a PNG, JPEG or WebP picture.')
    data = f.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        return fail('The picture must be 300 KB or smaller.')
    with tx() as c:
        cur = c.execute('UPDATE products SET image_type=?, image_b64=? WHERE id=?',
                        (f.mimetype, base64.b64encode(data).decode('ascii'), pid))
        if cur.rowcount == 0:
            return fail('Product not found.', 404)
    return jsonify(ok=True)


@app.route('/api/admin/product-image/remove', methods=['POST'])
def admin_product_image_remove():
    if not admin_only():
        return fail('Admin only.', 403)
    pid = str((request.get_json(silent=True) or {}).get('id', ''))
    with tx() as c:
        c.execute("UPDATE products SET image_type='', image_b64='' WHERE id=?", (pid,))
    return jsonify(ok=True)


# ---- admin: webhook ----------------------------------------------------------
@app.route('/api/admin/webhook', methods=['GET', 'POST'])
def admin_webhook():
    if not admin_only():
        return fail('Admin only.', 403)
    if request.method == 'GET':
        return jsonify(url=get_setting('webhook_url'))
    url = str((request.get_json(silent=True) or {}).get('url', '')).strip()
    if url and not valid_webhook(url):
        return fail('The webhook must start with https://')
    set_setting('webhook_url', url)
    return jsonify(ok=True, url=url)


@app.route('/api/admin/discord-invoice', methods=['GET', 'POST'])
def admin_discord_invoice():
    if not admin_only():
        return fail('Admin only.', 403)
    if request.method == 'GET':
        return jsonify(url=get_setting('discord_invoice_url'))
    url = str((request.get_json(silent=True) or {}).get('url', '')).strip()
    if url and not DISCORD_RE.match(url):
        return fail('Paste a Discord channel webhook link (https://discord.com/api/webhooks/...).')
    set_setting('discord_invoice_url', url)
    return jsonify(ok=True, url=url)


@app.route('/api/admin/discord-invoice/test', methods=['POST'])
def admin_discord_invoice_test():
    if not admin_only():
        return fail('Admin only.', 403)
    url = get_setting('discord_invoice_url')
    if not url:
        return fail('Save the Discord link first.')
    pdf = make_pdf(['Hasiya Top Up Store - TEST INVOICE', 'This is a test invoice.', f'Sent: {now()}'])
    status, err = discord_post_file(url, 'test-invoice.pdf', pdf, 'Test invoice from Hasiya Top Up Store')
    if 200 <= status < 300:
        return jsonify(ok=True, message='Test invoice sent to Discord.')
    return fail(f'Discord did not accept it: {err or status}', 502)


@app.route('/api/admin/webhook/test', methods=['POST'])
def admin_webhook_test():
    if not admin_only():
        return fail('Admin only.', 403)
    url = get_setting('webhook_url')
    if not url:
        return fail('Save a webhook link first.')
    payload = {'event': 'webhook.test', 'store': STORE_NAME, 'sent_at': now(),
               'message': 'Test from Hasiya Top Up Store'}
    status, err = _post_webhook(url, payload, attempts=1)
    if 200 <= status < 300:
        return jsonify(ok=True, message=f'Test sent (HTTP {status}).')
    return fail(f'Webhook did not accept the test: {err or status}', 502)


# ---- admin: backup and restore -----------------------------------------------
def _table_cols(c, table):
    return [r['name'] for r in c.execute(f'PRAGMA table_info({table})')]


def _upsert(c, table, rows, key):
    cols = _table_cols(c, table)
    groups = {}
    for r in rows:
        use = tuple(k for k in cols if k in r)
        if key in use and not (table == 'settings' and r['key'] == 'secret_key'):
            groups.setdefault(use, []).append([r[k] for k in use])
    for use, values in groups.items():
        updates = ','.join(f'{k}=excluded.{k}' for k in use if k != key)
        action = f'DO UPDATE SET {updates}' if updates else 'DO NOTHING'
        c.executemany(f'INSERT INTO {table}({",".join(use)}) VALUES({",".join("?" * len(use))}) '
                      f'ON CONFLICT({key}) {action}', values)
    return sum(len(v) for v in groups.values())


def make_backup():
    """One consistent, gzipped snapshot."""
    with tx() as c:
        c.execute('BEGIN')
        data = {'version': 2, 'store': STORE_NAME, 'created': now()}
        for t in ('users', 'products', 'orders', 'settings'):
            data[t] = [dict(r) for r in c.execute(f'SELECT * FROM {t}')]
    data['settings'] = [r for r in data['settings'] if r['key'] != 'secret_key']
    name = 'hasiya-backup-' + datetime.now(SL_TZ).strftime('%Y%m%d-%H%M%S') + '.json.gz'
    return name, gzip.compress(json.dumps(data, ensure_ascii=False).encode('utf-8'), 6)


@app.route('/api/admin/backup')
def admin_backup():
    if not admin_only():
        return fail('Admin only.', 403)
    name, blob = make_backup()
    return Response(blob, mimetype='application/gzip',
                    headers={'Content-Disposition': f'attachment; filename={name}'})


@app.route('/api/admin/restore', methods=['POST'])
def admin_restore():
    """Adds back or updates data. Nothing is deleted."""
    if not admin_only():
        return fail('Admin only.', 403)
    f = request.files.get('file')
    if not f:
        return fail('Choose a backup file first.')
    try:
        raw = f.read()
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(100 * 1024 * 1024)
        data = json.loads(raw.decode('utf-8'))
        if data.get('store') != STORE_NAME:
            return fail('This is not a Hasiya backup file.')
        with tx() as c:
            counts = {t: _upsert(c, t, data.get(t, []), k) for t, k in
                      (('users', 'username'), ('products', 'id'), ('orders', 'id'), ('settings', 'key'))}
    except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return fail('This backup file could not be restored. Nothing was changed.')
    return jsonify(ok=True, message='Backup restored.', counts=counts)


def send_backup():
    url = get_setting('backup_url')
    if not url:
        return False, 'Save the backup link first.'
    name, blob = make_backup()
    status, err = discord_post_file(url, name, blob, f'{STORE_NAME} backup {now()}')
    ok = 200 <= status < 300
    if ok:
        set_setting('last_backup', str(time.time()))
    return ok, 'Backup sent to Discord.' if ok else f'Backup failed: {err or status}'


def _backup_loop():
    while True:
        time.sleep(60)
        try:
            hours = float(get_setting('backup_hours', '6'))
            if get_setting('backup_url') and time.time() - float(get_setting('last_backup', '0')) >= hours * 3600:
                ok, msg = send_backup()
                if not ok:
                    app.logger.warning(msg)
        except Exception as exc:
            app.logger.warning('auto backup: %s', exc)


threading.Thread(target=_backup_loop, daemon=True).start()


@app.route('/api/admin/backup-settings', methods=['GET', 'POST'])
def admin_backup_settings():
    if not admin_only():
        return fail('Admin only.', 403)
    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
        url = str(body.get('url', '')).strip()
        if url and not DISCORD_RE.match(url):
            return fail('Paste a Discord channel webhook link.')
        try:
            hours = min(168.0, max(0.5, float(body.get('hours') or 6)))
        except (TypeError, ValueError):
            return fail('Hours must be a number.')
        set_setting('backup_url', url)
        set_setting('backup_hours', str(hours))
    return jsonify(url=get_setting('backup_url'), hours=get_setting('backup_hours', '6'))


@app.route('/api/admin/backup-now', methods=['POST'])
def admin_backup_now():
    if not admin_only():
        return fail('Admin only.', 403)
    ok, msg = send_backup()
    return jsonify(ok=True, message=msg) if ok else fail(msg, 502)


@app.route('/api/admin/api-status')
def admin_api_status():
    """Checks the UcBot token and shows the remaining credits."""
    if not admin_only():
        return fail('Admin only.', 403)
    missing = [n for n in ('UCBOT_TOKEN', 'SHELL_USERNAME', 'SHELL_PASSWORD', 'SHELL_AUTOCODE') if not globals()[n]]
    if missing:
        return fail('Missing: ' + ', '.join(missing))
    try:
        req = urllib.request.Request(UCBOT_BASE + '/status/' + urllib.parse.quote(UCBOT_TOKEN, safe=''),
                                     headers={'User-Agent': 'HasiyaStore/1.0'})
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read(65536))['data']
        msg = f"API connected. Credits left: {d['credits']['limit_left']}. Expires: {d['expiry_date']}."
    except Exception:
        return fail('Could not check the API. Check the token and try again.', 502)
    return jsonify(ok=True, message=msg)


INDEX_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#8b5cf6">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Rajdhani:wght@400;500;600;700&display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@700;800&display=swap" rel="stylesheet">
<title>Hasiya Top Up Store</title>
<style>
:root{--bg:#0a0614;--line:#2a1c4a;--txt:#ece8ff;--mut:#8f84b4;--acc:#8b5cf6;--acc2:#a78bfa;--red:#ff3b5c;--ok:#22c55e;--gold:#facc15;--ease:cubic-bezier(.2,.8,.2,1)}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%;background:radial-gradient(ellipse at 50% -10%,#24124a 0%,var(--bg) 55%) fixed;color:var(--txt);font-family:Rajdhani,"Segoe UI",system-ui,sans-serif;font-size:15px;line-height:1.4}
body{padding:env(safe-area-inset-top,0) 0 env(safe-area-inset-bottom,0)}
.hidden{display:none!important}
header.top{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 14px;position:sticky;top:0;z-index:5;background:rgba(8,4,17,.86);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px}
.logo{width:40px;height:40px;border-radius:12px;background:linear-gradient(135deg,var(--acc),var(--acc2));display:grid;place-items:center;font-family:Orbitron,sans-serif;font-weight:800;font-size:18px;color:#fff;box-shadow:0 8px 20px rgba(139,92,246,.35)}
.brand b{display:block;font-family:Orbitron,sans-serif;font-size:15px;letter-spacing:1px}
.brand b span{color:var(--acc)}
.brand small{color:var(--mut);font-size:12px;letter-spacing:.5px}
.acct{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.acct .bal{color:var(--gold);font-weight:700}
main{max-width:720px;margin:0 auto;padding:16px}
section{margin-bottom:14px}
h3{font-family:Orbitron,sans-serif;font-size:13px;letter-spacing:1.5px;text-transform:uppercase;color:var(--acc2);margin:22px 0 10px}
.card{background:linear-gradient(180deg,#140c26,#0d0719);border:1px solid var(--line);border-radius:16px;padding:16px;margin-bottom:12px}
.hero h2{font-family:Orbitron,sans-serif;font-size:16px;margin:0 0 10px}
input,select{width:100%;background:#0c0719;border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:11px 13px;font:inherit;font-size:15px;margin:6px 0;outline:none}
input:focus,select:focus{border-color:var(--acc)}
.btn{font:inherit;font-size:14px;font-weight:600;padding:10px 14px;border-radius:10px;border:1px solid var(--line);background:#0c0719;color:var(--txt);cursor:pointer;width:100%;transition:box-shadow .25s var(--ease)}
.btn:hover{box-shadow:0 8px 22px rgba(139,92,246,.3)}
.btn.primary,.btn.buy{background:linear-gradient(135deg,var(--acc),var(--acc2));border-color:transparent;color:#fff;box-shadow:0 8px 20px rgba(139,92,246,.3)}
.btn.ghost{background:transparent}
.btn.sm{width:auto;padding:7px 12px;font-size:12px}
.btn:disabled{opacity:.45;cursor:not-allowed;box-shadow:none}
.muted{color:var(--mut);font-size:13px}
.note{color:var(--mut);font-size:13px;margin:10px 0 0}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.item{background:linear-gradient(180deg,#140c26,#0d0719);border:1px solid var(--line);border-radius:16px;padding:14px 10px;text-align:center;display:flex;flex-direction:column;gap:6px;align-items:center}
.ico{font-size:30px;height:56px;line-height:56px}
.pic{width:72px;height:72px;object-fit:contain}
.item b{font-family:Orbitron,sans-serif;font-size:13px}
.item small{color:var(--mut);font-size:12px}
.price{color:var(--gold);font-family:Orbitron,sans-serif;font-weight:700;font-size:15px;margin:4px 0}
.item .btn{margin-top:4px}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:8px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle;color:#cfc6ee}
th{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.5px}
td input,td select{margin:0;padding:7px 9px;font-size:13px}
td input[type=checkbox]{width:22px;height:22px;accent-color:var(--acc)}
td input[type=file]{padding:4px;font-size:12px}
.st{text-transform:capitalize;font-weight:700}
.st.completed{color:var(--ok)}.st.review{color:var(--gold)!important}
.rc{display:flex;justify-content:space-between;gap:12px;padding:7px 0;border-bottom:1px solid var(--line)}.rc span{color:var(--mut)}.rc b{text-align:right;word-break:break-all}
.sheet{max-height:92vh;overflow:auto}.st.refunded,.st.pending{color:var(--red)}
.empty{text-align:center;color:var(--mut);padding:12px}
.modal{position:fixed;inset:0;background:rgba(4,2,10,.7);display:grid;place-items:center;padding:16px;z-index:20}
.sheet{width:100%;max-width:360px;background:linear-gradient(180deg,#170e2e,#0e0820);border:1px solid var(--line);border-radius:18px;padding:22px 20px;box-shadow:0 0 40px rgba(139,92,246,.18);display:flex;flex-direction:column;gap:6px}
.sheet h3{margin:0 0 8px;color:var(--txt)}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%) translateY(20px);background:#170e2e;border:1px solid var(--acc);padding:10px 16px;border-radius:12px;opacity:0;transition:.25s;pointer-events:none;max-width:90%;text-align:center;z-index:30}
#toast.show{opacity:1;transform:translateX(-50%)}
.spin{display:inline-block;width:15px;height:15px;margin-right:8px;vertical-align:-2px;border:2px solid rgba(255,255,255,.35);border-top-color:#fff;border-radius:50%;animation:spin .7s linear infinite}
.splash{position:fixed;inset:0;z-index:50;display:grid;place-content:center;justify-items:center;gap:14px;text-align:center;padding:24px;background:radial-gradient(circle at 50% 42%,#2a1458,#07040f 70%);animation:fade .3s ease both;transition:opacity .4s}
.splash.out{opacity:0;pointer-events:none}
.splash .logo{width:76px;height:76px;border-radius:22px;font-size:34px;animation:pop .6s var(--ease) both}
.splash b{font-family:Orbitron,sans-serif;font-size:18px;overflow-wrap:anywhere;max-width:80vw}
.splash i{display:block;width:180px;height:4px;border-radius:4px;background:rgba(255,255,255,.12);overflow:hidden}
.splash i::after{content:"";display:block;height:100%;background:linear-gradient(90deg,var(--acc),var(--gold));animation:fill 1.3s ease both}
@keyframes spin{to{transform:rotate(360deg)}}@keyframes fade{from{opacity:0}}@keyframes pop{from{transform:scale(.5) rotate(-20deg);opacity:0}}@keyframes fill{from{width:0}to{width:100%}}
@media (prefers-reduced-motion:reduce){.splash,.splash *,.splash i::after,.spin{animation:none!important;transition:none!important}}
.modal:not(.hidden){animation:fade .25s ease both}
.sheet.login{position:relative;animation:rise .55s var(--ease) both,glow 2.4s ease-in-out .6s infinite}
.sheet.login .logo{width:64px;height:64px;margin:0 auto 6px;font-size:28px;animation:pop .7s var(--ease) .15s both}
.sheet.login h3{text-align:center}
@keyframes rise{from{opacity:0;transform:translateY(40px) scale(.9)}}
@keyframes glow{0%,100%{box-shadow:0 0 24px rgba(139,92,246,.25)}50%{box-shadow:0 0 55px rgba(139,92,246,.65)}}
@media (prefers-reduced-motion:reduce){.modal,.sheet.login,.sheet.login .logo{animation:none!important}}
.preview-bar{background:var(--gold);color:#1a0a2e;text-align:center;font-weight:700;font-size:12px;padding:6px}
@media (max-width:360px){.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<header class="top">
  <div class="brand"><div class="logo">H</div><div><b>HASIYA <span>TOP UP</span></b><small>FREE FIRE SG · INSTANT DELIVERY</small></div></div>
  <div id="authBox"></div>
</header>

<main>
  <section class="card">
    <h2 class="hero" style="font-family:Orbitron,sans-serif;font-size:16px;margin:0 0 10px">Player UID</h2>
    <input id="uid" inputmode="numeric" placeholder="Enter your Free Fire UID" autocomplete="off">
    <p class="note">Singapore region UID only. Your game name appears after the top-up completes.</p>
  </section>

  <div id="store"></div>

  <section id="ordersPanel" class="card hidden">
    <h3 style="margin-top:0">My orders</h3>
    <table><thead><tr><th>Date</th><th>Item</th><th>UID</th><th>Price</th><th>Status</th></tr></thead>
    <tbody id="orders"></tbody></table>
  </section>

  <section id="adminPanel" class="hidden">
    <div class="card">
      <h3 style="margin-top:0">Create account</h3>
      <p class="muted">There is no public sign-up. Create the account here and give the login to the customer or seller.</p>
      <input id="newUser" placeholder="Username (3-20 letters, numbers, _)" autocomplete="off">
      <input id="newPass" type="password" placeholder="Password (6+ characters)" autocomplete="new-password">
      <button class="btn buy" onclick="createAccount()">Create account</button>
    </div>

    <div class="card">
      <h3 style="margin-top:0">Accounts and wallets</h3>
      <p class="muted">Change a customer to seller here. Add or subtract wallet balance.</p>
      <table><thead><tr><th>User</th><th>Role</th><th>Balance</th><th>Wallet</th></tr></thead>
      <tbody id="adminUsers"></tbody></table>
    </div>

    <div class="card">
      <h3 style="margin-top:0">Products, prices and photos</h3>
      <p class="muted">Each product has a price, a UcBot code, and one photo you upload (PNG, JPEG or WebP, up to 300 KB). Items with price 0 or no UcBot code show "Not available".</p>
      <table><thead><tr><th>Item</th><th>Price (Rs)</th><th>UcBot code</th><th>Photo</th><th>On</th><th></th></tr></thead>
      <tbody id="adminProducts"></tbody></table>
    </div>

    <div class="card">
      <h3 style="margin-top:0">Latest orders</h3>
      <table><thead><tr><th>Date</th><th>User</th><th>Item</th><th>UID</th><th>Status</th></tr></thead>
      <tbody id="adminOrders"></tbody></table>
    </div>

    <div class="card">
      <h3 style="margin-top:0">Webhook</h3>
      <p class="muted">Every completed or refunded top-up sends its full details to this link.</p>
      <input id="whUrl" placeholder="https://your-server.example/hook">
      <div style="display:flex;gap:8px;margin-top:6px"><button class="btn sm" onclick="saveWebhook()">Save link</button><button class="btn ghost sm" onclick="testWebhook()">Send test</button></div>
      <h3>Discord invoices</h3>
      <p class="muted">After each completed top-up, an invoice PDF is posted to this Discord channel.</p>
      <input id="discordUrl" placeholder="https://discord.com/api/webhooks/...">
      <div style="display:flex;gap:8px;margin-top:6px"><button class="btn sm" onclick="saveDiscord()">Save Discord link</button><button class="btn ghost sm" onclick="testDiscord()">Send test invoice</button></div>
    </div>

    <div class="card">
      <h3 style="margin-top:0">Backup and restore</h3>
      <button class="btn sm" onclick="downloadBackup()">Download backup</button>
      <input id="bkUrl" placeholder="Discord webhook for automatic backup">
      <input id="bkHours" type="number" min="0.5" max="168" step="0.5" placeholder="Every how many hours (6)">
      <button class="btn sm" onclick="saveBackup()">Save auto backup</button> <button class="btn ghost sm" onclick="backupNow()">Send backup now</button> <button class="btn ghost sm" onclick="checkApi()">Check API</button>
      <input type="file" id="restoreFile" accept=".json,.gz,application/json,application/gzip" style="margin-top:8px">
      <button class="btn ghost sm" onclick="restoreBackup()">Restore backup</button>
      <p class="muted">Restore adds back or updates data. Nothing is deleted.</p>
    </div>
  </section>
</main>

<div id="modal" class="modal hidden" onclick="if(event.target===this)closeModal()"><div class="sheet" id="sheet"></div></div>
<div id="toast"></div>

<script>
const PREVIEW = new URLSearchParams(location.search).has('preview');
const state = {me:{role:null}, products:[], categories:[], uidName:''};
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const rs = n => 'Rs. ' + Number(n || 0).toLocaleString();
const isAccount = () => state.me.role === 'customer' || state.me.role === 'seller';

function toast(msg){
  const t = $('toast'); t.textContent = msg; t.classList.add('show');
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), 2800);
}

/* ---------- data layer: live API, or sample data in preview ---------- */
const PREVIEW_PRICES = {'ff-weekly-lite':130,'ff-weekly':590,'ff-monthly':2950,'ff-d25':100,'ff-d100':350,'ff-d310':1050,'ff-d520':1750,'ff-d1060':3400,'ff-d2180':6800,'ff-d5600':16800,'ff-d11500':34000};
const MOCK = {
  me:{role:null},
  categories:[{key:'membership',title:'Memberships'},{key:'evo',title:'EVO Wallet'},{key:'levelup',title:'Level Up Pass'},{key:'topup',title:'Top Up Event'}],
  products:[
    ['ff-weekly-lite','membership','Weekly Lite Membership',''],['ff-weekly','membership','Weekly Membership',''],['ff-monthly','membership','Monthly Membership',''],
    ['evo-3d','evo','EVO 3 Days',''],['evo-7d','evo','EVO 7 Days',''],['evo-30d','evo','EVO 30 Days',''],
    ['lvl6','levelup','Level Up 6',''],['lvl10','levelup','Level Up 10',''],['lvl15','levelup','Level Up 15',''],['lvl20','levelup','Level Up 20',''],['lvl25','levelup','Level Up 25',''],['lvl30','levelup','Level Up 30',''],
    ['ff-d25','topup','Diamond × 25','25'],['ff-d100','topup','Diamond × 100','100'],['ff-d310','topup','Diamond × 310','310'],['ff-d520','topup','Diamond × 520','520'],
    ['ff-d1060','topup','Diamond × 1060','1060'],['ff-d2180','topup','Diamond × 2180','2180'],['ff-d5600','topup','Diamond × 5600','5600'],['ff-d11500','topup','Diamond × 11500','11500']
  ].map(([id,category,name,amount],i)=>({id,category,name,amount,price:PREVIEW_PRICES[id]||0,enabled:1,ucbot_code:'preview',has_image:0,image:'',sort:i+1})),
  users:[{username:'buyer1',role:'customer',balance:2000,created:'2026-12-01'},{username:'seller1',role:'seller',balance:5000,created:'2026-12-02'}],
  orders:[]
};
function mock(path, body={}){
  const ok = x => Promise.resolve(x), bad = m => Promise.reject(new Error(m));
  const outP = p => ({...p, buyable: p.price>0 && !!p.ucbot_code, image: p.image||''});
  if(path==='/api/me') return ok(MOCK.me);
  if(path==='/api/products') return ok({categories:MOCK.categories, products: MOCK.products.filter(p=>p.enabled).map(outP)});
  if(path==='/api/login'){
    const u = MOCK.users.find(x=>x.username===body.username);
    if(body.username==='admin') MOCK.me = {role:'admin',username:'admin'};
    else if(u) MOCK.me = {role:u.role, username:u.username, balance:u.balance};
    else return bad('Wrong username or password.');
    return ok(MOCK.me);
  }
  if(path==='/api/logout'){ MOCK.me={role:null}; return ok({}); }
  if(path==='/api/buy'){
    const p = MOCK.products.find(x=>x.id===body.product_id);
    if(!p||p.price<=0) return bad('This item is not priced yet.');
    if(MOCK.me.balance<p.price) return bad('Not enough wallet balance.');
    MOCK.me.balance -= p.price;
    MOCK.orders.unshift({created:'preview',product_name:p.name,uid:body.uid,price:p.price,status:'completed'});
    return ok({ok:true,balance:MOCK.me.balance,receipt:{id:1,invoice:'HST-000001',date:'preview',status:'completed',uid:body.uid,player:'PreviewPlayer',product:p.name,trx:'preview',price:p.price,before:MOCK.me.balance+p.price,after:MOCK.me.balance}});
  }
  if(path==='/api/orders') return ok({orders:MOCK.orders});
  if(path==='/api/admin/data') return ok({users:MOCK.users,products:MOCK.products,orders:MOCK.orders});
  if(path==='/api/admin/role'){ const u=MOCK.users.find(x=>x.username===body.username); if(u) u.role=body.role; return ok({ok:true}); }
  if(path==='/api/admin/balance'){ const u=MOCK.users.find(x=>x.username===body.username); if(u) u.balance=Math.max(0,u.balance+body.amount); return ok({ok:true}); }
  if(path==='/api/admin/product'){ Object.assign(MOCK.products.find(x=>x.id===body.id), {price:body.price,enabled:body.enabled,ucbot_code:body.ucbot_code}); return ok({ok:true}); }
  if(path==='/api/admin/users'){ MOCK.users.push({username:body.username,role:'customer',balance:0,created:'preview'}); return ok({ok:true}); }
  if(path==='/api/admin/webhook') return ok({url:''});
  if(path==='/api/admin/discord-invoice') return ok({url:''});
  if(path==='/api/admin/discord-invoice/test') return ok({message:'Preview: test invoice sent'});
  if(path==='/api/admin/webhook/test') return ok({message:'Preview: test sent'});
  return bad('Unknown request');
}
async function api(path, body){
  if(PREVIEW) return mock(path, body);
  const r = await fetch(path, {
    method: body!==undefined ? 'POST' : 'GET',
    headers: {'Content-Type':'application/json'},
    body: body!==undefined ? JSON.stringify(body) : undefined,
    credentials: 'same-origin'
  });
  const j = await r.json().catch(() => ({}));
  if(!r.ok) throw new Error(j.error || 'Request failed');
  return j;
}

/* ---------- store: four sections, in the order given ---------- */
function card(p){
  const art = p.image ? `<img class="pic" src="${esc(p.image)}" alt="">` : `<div class="ico">💎</div>`;
  let btn;
  if(p.buyable) btn = `<button class="btn buy" onclick="openBuy('${esc(p.id)}')">Buy</button>`;
  else btn = `<button class="btn ghost" disabled>Not available</button>`;
  return `<div class="item">${art}<b>${esc(p.name)}</b><small>${esc(p.amount)}</small><div class="price">${rs(p.price)}</div>${btn}</div>`;
}
function renderStore(){
  $('store').innerHTML = state.categories.map(cat => {
    const items = state.products.filter(p => p.category === cat.key);
    return `<section><h3>${esc(cat.title)}</h3><div class="grid">${items.map(card).join('') || '<div class="empty">Nothing here yet</div>'}</div></section>`;
  }).join('');
}
async function loadStore(){
  const d = await api('/api/products');
  state.categories = d.categories; state.products = d.products; renderStore();
}

/* ---------- account bar ---------- */
function renderAuth(){
  const m = state.me, box = $('authBox');
  if(m.role==='customer' || m.role==='seller')
    box.innerHTML = `<div class="acct"><span>${esc(m.username)}${m.role==='seller'?' · seller':''}</span><span class="bal">${rs(m.balance)}</span><button class="btn ghost sm" onclick="logout()">Logout</button></div>`;
  else if(m.role==='admin')
    box.innerHTML = `<div class="acct"><span>Admin</span><button class="btn ghost sm" onclick="logout()">Logout</button></div>`;
  else
    box.innerHTML = `<button class="btn sm" onclick="openLogin()">Log in</button>`;
  $('adminPanel').classList.toggle('hidden', m.role!=='admin');
  $('ordersPanel').classList.toggle('hidden', !isAccount());
  renderStore();
}
async function loadOrders(){
  if(!isAccount()) return;
  const {orders} = await api('/api/orders');
  $('orders').innerHTML = orders.length ? orders.map(o =>
    `<tr><td>${esc(o.created)}</td><td>${esc(o.product_name)}</td><td>${esc(o.uid)}</td><td>${rs(o.price)}</td><td class="st ${esc(o.status)}">${esc(o.status)}<br><button class="btn sm" onclick="getReceipt(${Number(o.id)})">Receipt</button></td></tr>`
  ).join('') : '<tr><td colspan="5" class="empty">No orders yet</td></tr>';
}

/* ---------- admin ---------- */
async function loadAdmin(){
  if(state.me.role!=='admin') return;
  const d = await api('/api/admin/data');
  $('adminUsers').innerHTML = d.users.map(u => `<tr>
    <td>${esc(u.username)}</td>
    <td><select id="role-${esc(u.username)}"><option value="customer" ${u.role==='customer'?'selected':''}>customer</option><option value="seller" ${u.role==='seller'?'selected':''}>seller</option></select>
        <button class="btn sm" onclick="saveRole('${esc(u.username)}')">Save</button></td>
    <td>${rs(u.balance)}</td>
    <td><input type="number" min="0" id="bal-${esc(u.username)}" placeholder="Rs" style="width:90px">
        <button class="btn sm" onclick="adjust('${esc(u.username)}',1)">+</button>
        <button class="btn ghost sm" onclick="adjust('${esc(u.username)}',-1)">−</button></td></tr>`).join('')
    || '<tr><td colspan="4" class="empty">No accounts yet</td></tr>';
  $('adminProducts').innerHTML = d.products.map(p => `<tr>
    <td>${esc(p.name)}<br><small class="muted">${esc(p.category)}</small></td>
    <td><input type="number" min="0" id="pr-${esc(p.id)}" value="${p.price}" style="width:100px"></td>
    <td><input id="uc-${esc(p.id)}" value="${esc(p.ucbot_code)}" placeholder="code" style="width:100px"></td>
    <td>${p.has_image ? `<img class="pic" src="/api/product-image/${esc(p.id)}?t=${Date.now()}" alt=""><button class="btn ghost sm" onclick="removePhoto('${esc(p.id)}')">Remove</button>` : '💎'}<br><input type="file" accept="image/png,image/jpeg,image/webp" id="ph-${esc(p.id)}" onchange="uploadPhoto('${esc(p.id)}')"></td>
    <td><input type="checkbox" id="en-${esc(p.id)}" ${p.enabled?'checked':''}></td>
    <td><button class="btn sm" onclick="saveProduct('${esc(p.id)}')">Save</button></td></tr>`).join('');
  $('adminOrders').innerHTML = d.orders.map(o =>
    `<tr><td>${esc(o.created)}</td><td>${esc(o.username)}</td><td>${esc(o.product_name)}</td><td>${esc(o.uid)}</td><td class="st ${esc(o.status)}">${esc(o.status)}${o.status==='review'||o.status==='pending'?`<br><button class="btn sm" onclick="resolveOrder(${Number(o.id)},'completed')">Done</button><button class="btn ghost sm" onclick="resolveOrder(${Number(o.id)},'refunded')">Refund</button>`:''}</td></tr>`
  ).join('') || '<tr><td colspan="5" class="empty">No orders</td></tr>';
}
async function createAccount(){
  try{
    await api('/api/admin/users', {username:$('newUser').value.trim(), password:$('newPass').value});
    $('newUser').value=''; $('newPass').value=''; toast('Account created'); loadAdmin();
  }catch(e){ toast(e.message); }
}
async function saveRole(username){
  try{ await api('/api/admin/role', {username, role:$('role-'+username).value}); toast('Role saved'); loadAdmin(); }
  catch(e){ toast(e.message); }
}
async function adjust(username, sign){
  const amount = Number($('bal-'+username).value||0) * sign;
  if(!amount) return toast('Enter an amount');
  try{ await api('/api/admin/balance', {username, amount}); toast('Wallet updated'); loadAdmin(); }
  catch(e){ toast(e.message); }
}
async function saveProduct(id){
  try{
    await api('/api/admin/product', {id, price:Number($('pr-'+id).value||0), ucbot_code:$('uc-'+id).value.trim(), enabled:$('en-'+id).checked?1:0});
    toast('Saved'); await loadStore(); loadAdmin();
  }catch(e){ toast(e.message); }
}
async function uploadPhoto(id){
  if(PREVIEW) return toast('Photo upload works on the live server');
  const f = $('ph-'+id).files[0]; if(!f) return;
  const fd = new FormData(); fd.append('id', id); fd.append('file', f);
  try{
    const r = await fetch('/api/admin/product-image', {method:'POST', body:fd, credentials:'same-origin'});
    const j = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.error || 'Upload failed');
    toast('Photo saved'); await loadStore(); loadAdmin();
  }catch(e){ toast(e.message); }
}
async function saveWebhook(){
  try{ await api('/api/admin/webhook', {url:$('whUrl').value.trim()}); toast('Webhook saved'); }
  catch(e){ toast(e.message); }
}
async function saveDiscord(){
  try{ await api('/api/admin/discord-invoice', {url:$('discordUrl').value.trim()}); toast('Discord link saved'); }
  catch(e){ toast(e.message); }
}
async function testDiscord(){
  try{ const r = await api('/api/admin/discord-invoice/test', {}); toast(r.message || 'Test sent'); }
  catch(e){ toast(e.message); }
}
async function testWebhook(){
  try{ const r = await api('/api/admin/webhook/test', {}); toast(r.message || 'Test sent'); }
  catch(e){ toast(e.message); }
}
async function loadWebhook(){
  if(state.me.role!=='admin') return;
  const d = await api('/api/admin/webhook'); $('whUrl').value = d.url || '';
  const dd = await api('/api/admin/discord-invoice'); $('discordUrl').value = dd.url || '';
  if(!PREVIEW){ const b = await api('/api/admin/backup-settings'); $('bkUrl').value = b.url || ''; $('bkHours').value = b.hours; }
}
async function saveBackup(){
  try{ await api('/api/admin/backup-settings', {url:$('bkUrl').value.trim(), hours:$('bkHours').value}); toast('Auto backup saved'); }
  catch(e){ toast(e.message); }
}
async function backupNow(){
  try{ toast((await api('/api/admin/backup-now', {})).message); }catch(e){ toast(e.message); }
}
async function checkApi(){
  try{ alert((await api('/api/admin/api-status')).message); }catch(e){ toast(e.message); }
}
async function downloadBackup(){
  if(PREVIEW) return toast('Backup works on the live server');
  try{
    const r = await fetch('/api/admin/backup', {credentials:'same-origin'});
    if(!r.ok) throw new Error('Could not create backup.');
    const blob = await r.blob();
    const name = ((r.headers.get('Content-Disposition')||'').match(/filename=([^;]+)/) || [,'hasiya-backup.json'])[1];
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = name; a.click();
    toast('Backup downloaded');
  }catch(e){ toast(e.message); }
}
async function restoreBackup(){
  const f = $('restoreFile').files[0];
  if(!f) return toast('Choose a backup file first');
  if(!confirm('Restore this backup? Accounts, prices, photos and orders in the file will be added or updated.')) return;
  if(PREVIEW) return toast('Restore works on the live server');
  try{
    const fd = new FormData(); fd.append('file', f);
    const r = await fetch('/api/admin/restore', {method:'POST', body:fd, credentials:'same-origin'});
    const j = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.error || 'Restore failed');
    $('restoreFile').value=''; toast(j.message || 'Restored'); await loadStore(); loadAdmin(); loadWebhook();
  }catch(e){ toast(e.message); }
}

/* ---------- login, buy ---------- */
function openModal(html){ $('sheet').classList.remove('login'); $('sheet').innerHTML = html; $('modal').classList.remove('hidden'); }
function closeModal(){ $('modal').classList.add('hidden'); }
function openLogin(){
  openModal(`<div class="logo">H</div><h3>Log in</h3>
    <input id="au" placeholder="Username" autocomplete="username">
    <input id="ap" type="password" placeholder="Password" autocomplete="current-password">
    <button class="btn buy" id="loginBtn" onclick="submitLogin()">Log in</button>
    <p class="muted" style="text-align:center">Accounts are created by the store admin.</p>
    <button class="btn ghost" onclick="closeModal()">Browse prices</button>`);
  $('sheet').classList.add('login');
}
function welcome(name, title){
  const d = document.createElement('div'); d.className = 'splash'; d.setAttribute('role','status');
  d.innerHTML = `<div class="logo">H</div><b>${esc(title || 'Welcome, ' + name)}</b><i></i>`;
  document.body.appendChild(d);
  setTimeout(() => d.classList.add('out'), 1400);
  setTimeout(() => d.remove(), 1850);
}
let loggingIn = false;
async function submitLogin(){
  if(loggingIn) return;
  loggingIn = true;
  const b = $('loginBtn'); b.disabled = true; b.innerHTML = '<span class="spin"></span>Signing in…';
  try{
    const [me] = await Promise.all([api('/api/login', {username:$('au').value.trim(), password:$('ap').value}), new Promise(r => setTimeout(r, 900))]);
    state.me = me;
    closeModal(); welcome(state.me.username); renderAuth(); await loadOrders(); await loadAdmin(); await loadWebhook();
    const pending = state.pendingBuy; state.pendingBuy = null;
    if(pending && isAccount()) openBuy(pending);
  }catch(e){ toast(e.message); b.disabled = false; b.textContent = 'Log in'; }
  finally{ loggingIn = false; }
}
async function logout(){
  await api('/api/logout', {}); state.me = {role:null}; renderAuth(); toast('Logged out');
}
function openBuy(id){
  if(!isAccount()){ state.pendingBuy = id; return openLogin(); }
  const p = state.products.find(x => x.id === id); if(!p) return;
  const uid = $('uid').value.trim();
  openModal(`<h3>Confirm top-up</h3>
    <p>${esc(p.name)} · <b style="color:var(--gold)">${rs(p.price)}</b></p>
    <input id="buyUid" inputmode="numeric" value="${esc(uid)}" placeholder="Player UID">
    <p class="muted">Paid from your wallet: ${rs(state.me.balance)}</p>
    <button class="btn buy" onclick="confirmBuy('${esc(id)}')">Pay from wallet</button>`);
}
function showReceipt(r){
  const done = r.status === 'completed';
  const rows = [['Invoice',r.invoice],['Order ID',r.id],['Date',r.date],['Player UID',r.uid],['Player name',r.player],['Product',r.product],['Transaction ID',r.trx],['Wallet before',rs(r.before)],['Deducted',rs(r.price)],['Wallet now',rs(r.after)]];
  openModal(`<h3>${done?'✅ Top-up completed':'⏳ Order being checked'}</h3>`
    + (done?'':'<p class="muted">Do not buy it again. The admin will check it.</p>')
    + rows.map(x=>`<div class="rc"><span>${x[0]}</span><b>${esc(x[1])}</b></div>`).join('')
    + `<button class="btn buy" onclick="getReceipt(${Number(r.id)})">Download receipt</button><button class="btn ghost" onclick="closeModal()">Close</button>`);
}
function getReceipt(id){
  if(PREVIEW) return toast('Receipt download works on the live server');
  location.href = '/api/orders/' + id + '/receipt';
}
async function resolveOrder(id, action){
  if(!confirm('Mark order ' + id + ' as ' + action + '? Check it in UcBot first.')) return;
  try{ await api('/api/admin/order-resolve', {id, action}); toast('Order updated'); loadAdmin(); }
  catch(e){ toast(e.message); }
}
async function removePhoto(id){
  try{ await api('/api/admin/product-image/remove', {id}); toast('Photo removed'); await loadStore(); loadAdmin(); }
  catch(e){ toast(e.message); }
}
let buying = false;
async function confirmBuy(id){
  if(buying) return;
  buying = true;
  const b = document.querySelector('#sheet .btn.buy'); if(b){ b.disabled = true; b.textContent = 'Processing…'; }
  try{
    const r = await api('/api/buy', {uid:$('buyUid').value.trim(), product_id:id});
    state.me.balance = r.balance; renderAuth(); loadOrders(); showReceipt(r.receipt);
  }catch(e){
    closeModal(); toast(e.message);
    try{ state.me = await api('/api/me'); renderAuth(); loadOrders(); }catch(_){}
  }finally{ buying = false; }
}

/* ---------- start ---------- */
(async function init(){
  welcome('', 'HASIYA TOP UP');
  if(PREVIEW) document.body.insertAdjacentHTML('afterbegin','<div class="preview-bar">PREVIEW · sample data, nothing is saved · log in as "admin" for the admin panel, or buyer1 / seller1</div>');
  try{
    state.me = await api('/api/me');
    await loadStore(); renderAuth(); await loadOrders(); await loadAdmin(); await loadWebhook();
    if(!state.me.role) setTimeout(openLogin, 1500);
  }catch(e){ toast(e.message); }
})();
</script>
</body>
</html>
'''

if __name__ == '__main__':
    app.run(host='0.0.0.0', debug=False, port=int(os.environ.get('PORT', 5000)))
