"""Local inventory snapshot API and dashboard; Python 3.10+, standard library."""
import argparse
import csv
import hashlib
import hmac
import io
import json
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
LIMIT = 2_000_000
MAX_ROWS = 10000


def validate(payload):
    if not isinstance(payload, dict):
        raise ValueError('Expected JSON object')
    batch = payload.get('batch_id')
    rows = payload.get('items')
    if not isinstance(batch, str) or not batch.strip() or len(batch) > 100:
        raise ValueError('Invalid batch_id')
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_ROWS:
        raise ValueError('Expected 1–10000 items')
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid item')
        fields = []
        for key in ('sku', 'name', 'warehouse'):
            value = row.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise ValueError(f'Invalid {key}')
            fields.append(value.strip())
        sku, name, warehouse = fields
        if (sku, warehouse) in seen:
            raise ValueError('Duplicate SKU and warehouse')
        seen.add((sku, warehouse))
        numbers = []
        for key in ('quantity', 'minimum', 'unit_cost'):
            try:
                raw = row[key]
                if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                    raise ValueError()
                value = Decimal(str(raw))
                if not value.is_finite() or value < 0 or value > 10**9:
                    raise ValueError()
                scale = 2 if key == 'unit_cost' else 3
                if value != value.quantize(Decimal(10) ** -scale):
                    raise ValueError()
                numbers.append(int(value * 10**scale))
            except (KeyError, ValueError, InvalidOperation):
                raise ValueError(f'Invalid {key} for {sku}') from None
        result.append((sku, name, warehouse, *numbers))
    return batch, sorted(result)


class Store:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS batches (
                id INTEGER PRIMARY KEY, batch_id TEXT UNIQUE NOT NULL,
                digest TEXT NOT NULL, received_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS items (
                batch INTEGER NOT NULL REFERENCES batches(id), sku TEXT NOT NULL,
                name TEXT NOT NULL, warehouse TEXT NOT NULL, quantity INTEGER NOT NULL,
                minimum INTEGER NOT NULL, unit_cost INTEGER NOT NULL,
                PRIMARY KEY(batch, sku, warehouse));''')

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def ingest(self, payload):
        batch, rows = validate(payload)
        digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT digest FROM batches WHERE batch_id=?', (batch,)).fetchone()
            if previous:
                if previous['digest'] != digest:
                    raise Conflict('batch_id reused with different content')
                return {'batch_id': batch, 'duplicate': True, 'count': len(rows)}
            cur = db.execute('INSERT INTO batches(batch_id,digest,received_at) VALUES(?,?,?)',
                             (batch, digest, datetime.now(timezone.utc).isoformat()))
            db.executemany('INSERT INTO items VALUES(?,?,?,?,?,?,?)', [(cur.lastrowid, *r) for r in rows])
        return {'batch_id': batch, 'duplicate': False, 'count': len(rows)}

    def report(self):
        with self.connect() as db:
            batch = db.execute('SELECT id,batch_id,received_at FROM batches ORDER BY id DESC LIMIT 1').fetchone()
            rows = db.execute('SELECT * FROM items WHERE batch=? ORDER BY warehouse,sku', (batch['id'],)).fetchall() if batch else []
        items = []
        value = Decimal(0)
        purchase = Decimal(0)
        for r in rows:
            qty, minimum, cost = (Decimal(r['quantity'])/1000, Decimal(r['minimum'])/1000, Decimal(r['unit_cost'])/100)
            deficit = max(Decimal(0), minimum-qty)
            value += qty*cost
            purchase += deficit*cost
            items.append({'sku': r['sku'], 'name': r['name'], 'warehouse': r['warehouse'], 'quantity': float(qty),
                          'minimum': float(minimum), 'unit_cost': float(cost), 'deficit': float(deficit),
                          'value': float(qty*cost), 'purchase_cost': float(deficit*cost)})
        return {'batch_id': batch['batch_id'] if batch else None, 'received_at': batch['received_at'] if batch else None,
                'positions': len(items), 'shortages': sum(i['deficit'] > 0 for i in items),
                'stock_value': float(value), 'purchase_cost': float(purchase), 'items': items}

    def history(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT batch_id,received_at,(SELECT COUNT(*) FROM items WHERE batch=b.id) AS count FROM batches b ORDER BY id DESC LIMIT 50')]


class Conflict(ValueError):
    pass


def handler(store, token):
    class Handler(BaseHTTPRequestHandler):
        def send_data(self, status, data, content_type='application/json; charset=utf-8'):
            body = json.dumps(data, ensure_ascii=False).encode() if content_type.startswith('application/json') else data
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == '/':
                self.send_data(200, (ROOT/'web/index.html').read_bytes(), 'text/html; charset=utf-8')
            elif path == '/api/v1/report':
                self.send_data(200, store.report())
            elif path == '/api/v1/history':
                self.send_data(200, store.history())
            elif path == '/health':
                self.send_data(200, {'status': 'ok'})
            elif path == '/api/v1/report.csv':
                report = store.report()
                out = io.StringIO()
                fields = ['sku','name','warehouse','quantity','minimum','unit_cost','deficit','value','purchase_cost']
                writer = csv.DictWriter(out, fields, delimiter=';')
                writer.writeheader()
                for item in report['items']:
                    writer.writerow({k: ("'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v) for k,v in item.items()})
                self.send_data(200, out.getvalue().encode('utf-8-sig'), 'text/csv; charset=utf-8')
            else:
                self.send_data(404, {'error': 'not found'})

        def do_POST(self):
            if urlsplit(self.path).path != '/api/v1/snapshots':
                return self.send_data(404, {'error': 'not found'})
            if not hmac.compare_digest(self.headers.get('Authorization','').encode(), ('Bearer '+token).encode()):
                return self.send_data(401, {'error': 'unauthorized'})
            if self.headers.get_content_type() != 'application/json':
                return self.send_data(415, {'error': 'expected application/json'})
            try:
                length = int(self.headers.get('Content-Length','0'))
                if not 0 < length <= LIMIT:
                    return self.send_data(413, {'error': 'invalid body length'})
                result = store.ingest(json.loads(self.rfile.read(length)))
                self.send_data(200 if result['duplicate'] else 201, result)
            except Conflict as exc:
                self.send_data(409, {'error': str(exc)})
            except (ValueError, UnicodeError) as exc:
                self.send_data(400, {'error': str(exc)})
    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--db', default='inventory.sqlite3')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    token = os.environ.get('STOCK_API_TOKEN')
    if not token and not args.demo:
        parser.error('Set STOCK_API_TOKEN or use --demo')
    store = Store(args.db)
    if args.demo and not store.history():
        store.ingest(json.loads((ROOT/'examples/snapshot.json').read_text(encoding='utf-8')))
    print(f'Dashboard: http://127.0.0.1:{args.port}', flush=True)
    with ThreadingHTTPServer(('127.0.0.1', args.port), handler(store, token or 'local-demo-only')) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

if __name__ == '__main__':
    main()
