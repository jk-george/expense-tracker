#!/usr/bin/env python3
"""Expense tracker: a local web app for incoming and outgoing payments.

Standard library only. Data lives in expenses.db (SQLite) next to this file.
Run:  python3 server.py   then open http://localhost:8765
"""
import csv
import io
import json
import math
import os
import sqlite3
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("EXPENSE_DB", os.path.join(HERE, "expenses.db"))
STATIC = os.path.join(HERE, "static")
PORT = int(os.environ.get("PORT", "8765"))

FIELDS = ("date", "kind", "amount", "category", "party", "description")


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS transactions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                date        TEXT NOT NULL,            -- YYYY-MM-DD
                kind        TEXT NOT NULL CHECK (kind IN ('in', 'out')),
                amount      REAL NOT NULL CHECK (amount > 0),
                category    TEXT NOT NULL DEFAULT '',
                party       TEXT NOT NULL DEFAULT '', -- who paid you / who you paid
                description TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date)")


def validate(data):
    """Return (clean_row, error)."""
    try:
        d = date.fromisoformat(str(data.get("date", "")).strip())
    except ValueError:
        return None, "date must be YYYY-MM-DD"
    kind = data.get("kind")
    if kind not in ("in", "out"):
        return None, "kind must be 'in' or 'out'"
    try:
        amount = round(float(data.get("amount")), 2)
    except (TypeError, ValueError):
        return None, "amount must be a number"
    if not (math.isfinite(amount) and amount > 0):
        return None, "amount must be greater than 0"
    row = {
        "date": d.isoformat(),
        "kind": kind,
        "amount": amount,
        "category": str(data.get("category", "")).strip()[:100],
        "party": str(data.get("party", "")).strip()[:100],
        "description": str(data.get("description", "")).strip()[:500],
    }
    return row, None


def query_transactions(params):
    """Filter by from/to (dates), kind, category, q (text search)."""
    sql = "SELECT * FROM transactions WHERE 1=1"
    args = []
    if params.get("from"):
        sql += " AND date >= ?"
        args.append(params["from"])
    if params.get("to"):
        sql += " AND date <= ?"
        args.append(params["to"])
    if params.get("kind") in ("in", "out"):
        sql += " AND kind = ?"
        args.append(params["kind"])
    if params.get("category"):
        sql += " AND category = ?"
        args.append(params["category"])
    if params.get("q"):
        sql += " AND (party LIKE ? OR description LIKE ? OR category LIKE ?)"
        like = f"%{params['q']}%"
        args += [like, like, like]
    sql += " ORDER BY date DESC, id DESC"
    with db() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def summarize(rows):
    total_in = sum(r["amount"] for r in rows if r["kind"] == "in")
    total_out = sum(r["amount"] for r in rows if r["kind"] == "out")
    months = {}
    for r in rows:
        m = months.setdefault(r["date"][:7], {"month": r["date"][:7], "in": 0.0, "out": 0.0})
        m[r["kind"]] += r["amount"]
    cats = {}
    for r in rows:
        if r["kind"] == "out":
            key = r["category"] or "Uncategorised"
            cats[key] = cats.get(key, 0.0) + r["amount"]
    return {
        "total_in": round(total_in, 2),
        "total_out": round(total_out, 2),
        "net": round(total_in - total_out, 2),
        "count": len(rows),
        "by_month": sorted(
            ({**m, "in": round(m["in"], 2), "out": round(m["out"], 2)} for m in months.values()),
            key=lambda m: m["month"],
        ),
        "out_by_category": sorted(
            ({"category": k, "amount": round(v, 2)} for k, v in cats.items()),
            key=lambda c: -c["amount"],
        ),
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quieter console
        pass

    # --- helpers ---
    def send(self, status, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def params(self):
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    def tx_id(self):
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "transactions"] and parts[2].isdigit():
            return int(parts[2])
        return None

    # --- routes ---
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/transactions":
            return self.send(200, query_transactions(self.params()))
        if path == "/api/summary":
            return self.send(200, summarize(query_transactions(self.params())))
        if path == "/api/categories":
            with db() as conn:
                cats = [r[0] for r in conn.execute(
                    "SELECT DISTINCT category FROM transactions WHERE category != '' ORDER BY category")]
            return self.send(200, cats)
        if path == "/api/export.csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(("id",) + FIELDS)
            for r in query_transactions(self.params()):
                w.writerow([r["id"]] + [r[f] for f in FIELDS])
            return self.send(200, buf.getvalue(), "text/csv",
                             {"Content-Disposition": "attachment; filename=transactions.csv"})
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if urlparse(self.path).path != "/api/transactions":
            return self.send(404, {"error": "not found"})
        data = self.read_json()
        if data is None:
            return self.send(400, {"error": "invalid JSON"})
        row, err = validate(data)
        if err:
            return self.send(400, {"error": err})
        with db() as conn:
            cur = conn.execute(
                f"INSERT INTO transactions ({', '.join(FIELDS)}) VALUES ({', '.join('?' * len(FIELDS))})",
                [row[f] for f in FIELDS],
            )
            row["id"] = cur.lastrowid
        self.send(201, row)

    def do_PUT(self):
        tid = self.tx_id()
        if tid is None:
            return self.send(404, {"error": "not found"})
        data = self.read_json()
        if data is None:
            return self.send(400, {"error": "invalid JSON"})
        row, err = validate(data)
        if err:
            return self.send(400, {"error": err})
        with db() as conn:
            cur = conn.execute(
                f"UPDATE transactions SET {', '.join(f + ' = ?' for f in FIELDS)} WHERE id = ?",
                [row[f] for f in FIELDS] + [tid],
            )
        if cur.rowcount == 0:
            return self.send(404, {"error": "not found"})
        self.send(200, {**row, "id": tid})

    def do_DELETE(self):
        tid = self.tx_id()
        if tid is None:
            return self.send(404, {"error": "not found"})
        with db() as conn:
            cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tid,))
        if cur.rowcount == 0:
            return self.send(404, {"error": "not found"})
        self.send(200, {"deleted": tid})


def main():
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Expense tracker running at http://localhost:{PORT}  (data: {DB_PATH})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
