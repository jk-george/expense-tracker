#!/usr/bin/env python3
"""Expense tracker: a local web app for incoming and outgoing payments.

Standard library only. Data lives in expenses.db (SQLite) next to this file.
Run:  python3 server.py   then open http://localhost:8765
"""
import csv
import io
import calendar
import json
import math
import os
import sqlite3
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("EXPENSE_DB", os.path.join(HERE, "expenses.db"))
STATIC = os.path.join(HERE, "static")
PORT = int(os.environ.get("PORT", "8765"))

FIELDS = ("date", "kind", "amount", "category", "party", "description")
FREQUENCIES = ("weekly", "monthly")
RECURRENCES = ("once",) + FREQUENCIES
_catch_up_lock = threading.Lock()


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
        # A series is a recurring payment; its occurrences are materialised into
        # `transactions` as their dates arrive (see catch_up).
        conn.execute(
            """CREATE TABLE IF NOT EXISTS series (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                kind        TEXT NOT NULL CHECK (kind IN ('in', 'out')),
                amount      REAL NOT NULL CHECK (amount > 0),
                category    TEXT NOT NULL DEFAULT '',
                party       TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                frequency   TEXT NOT NULL CHECK (frequency IN ('weekly', 'monthly')),
                start_date  TEXT NOT NULL,
                end_date    TEXT,                     -- inclusive; NULL = no end
                generated   INTEGER NOT NULL DEFAULT 0, -- occurrences materialised so far
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        # Migrate databases created before recurrence existed.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
        if "recurrence" not in cols:
            conn.execute("ALTER TABLE transactions ADD COLUMN recurrence TEXT NOT NULL DEFAULT 'once'")
        if "series_id" not in cols:
            conn.execute("ALTER TABLE transactions ADD COLUMN series_id INTEGER REFERENCES series(id)")


def add_months(d, n):
    """d plus n months, clamped to the end of shorter months (31 Jan + 1 -> 28/29 Feb)."""
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def occurrence(start, frequency, n):
    """Date of the n-th occurrence (0-based), always computed from the start so days never drift."""
    if frequency == "weekly":
        return start + timedelta(weeks=n)
    return add_months(start, n)


MATCH_WINDOW_DAYS = 3


def find_match(conn, s, d):
    """An existing one-off payment that looks like series `s`'s occurrence on date `d`:
    same direction, amount and payee (case-insensitive), dated within MATCH_WINDOW_DAYS.
    Lets a series adopt payments you already entered by hand instead of duplicating them.
    Series without a payee never match, to avoid linking unrelated same-amount payments."""
    if not s["party"].strip():
        return None
    window = timedelta(days=MATCH_WINDOW_DAYS)
    row = conn.execute(
        """SELECT id FROM transactions
           WHERE series_id IS NULL AND kind = ? AND abs(amount - ?) < 0.005
             AND lower(trim(party)) = lower(trim(?)) AND date BETWEEN ? AND ?
           ORDER BY abs(julianday(date) - julianday(?)), id LIMIT 1""",
        (s["kind"], s["amount"], s["party"], (d - window).isoformat(), (d + window).isoformat(),
         d.isoformat()),
    ).fetchone()
    return row["id"] if row else None


def catch_up(today=None, stats=None):
    """Record every recurring occurrence due on or before today. Returns how many were added.
    If `stats` is a dict, stats['linked'] counts existing payments adopted instead of added."""
    today = today or date.today()
    added = linked = 0
    with _catch_up_lock, db() as conn:
        for s in conn.execute("SELECT * FROM series WHERE active = 1").fetchall():
            start = date.fromisoformat(s["start_date"])
            end = date.fromisoformat(s["end_date"]) if s["end_date"] else None
            n = s["generated"]
            while True:
                d = occurrence(start, s["frequency"], n)
                if end and d > end:
                    conn.execute("UPDATE series SET active = 0 WHERE id = ?", (s["id"],))
                    break
                if d > today:
                    break
                match = find_match(conn, s, d)
                if match:
                    conn.execute("UPDATE transactions SET recurrence = ?, series_id = ? WHERE id = ?",
                                 (s["frequency"], s["id"], match))
                    linked += 1
                else:
                    conn.execute(
                        f"INSERT INTO transactions ({', '.join(FIELDS)}, recurrence, series_id) "
                        f"VALUES ({', '.join('?' * (len(FIELDS) + 2))})",
                        [d.isoformat(), s["kind"], s["amount"], s["category"], s["party"],
                         s["description"], s["frequency"], s["id"]],
                    )
                    added += 1
                n += 1
            conn.execute("UPDATE series SET generated = ? WHERE id = ?", (n, s["id"]))
    if stats is not None:
        stats["linked"] = stats.get("linked", 0) + linked
    return added


def convert_to_series(tid, row, frequency, end_date):
    """Turn one-off payment `tid` (already updated to `row`) into the first occurrence of a
    new series, then record/link the occurrences that have fallen due since.
    Returns the response dict, or None if the payment is missing or already recurring."""
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO series (kind, amount, category, party, description, frequency, start_date, "
            "end_date, generated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
            [row["kind"], row["amount"], row["category"], row["party"], row["description"],
             frequency, row["date"], end_date],
        )
        sid = cur.lastrowid
        cur = conn.execute(
            "UPDATE transactions SET recurrence = ?, series_id = ? WHERE id = ? AND series_id IS NULL",
            (frequency, sid, tid),
        )
        if cur.rowcount == 0:
            conn.rollback()
            return None
    stats = {}
    added = catch_up(stats=stats)
    return {**row, "id": tid, "recurrence": frequency, "series_id": sid,
            "payments_added": added, "payments_linked": stats.get("linked", 0)}


def list_series(today=None):
    today = today or date.today()
    with db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM series ORDER BY active DESC, id DESC")]
    for r in rows:
        nxt = occurrence(date.fromisoformat(r["start_date"]), r["frequency"], r["generated"])
        ended = r["end_date"] and nxt.isoformat() > r["end_date"]
        r["next_date"] = None if (not r["active"] or ended) else nxt.isoformat()
    return rows


PER_MONTH = {"monthly": 1.0, "weekly": 52 / 12}  # average occurrences per month


def monthly_totals(today=None):
    """What active recurring payments come to per month. Weekly ones count 52/12 times a month.
    Stopped and ended series are excluded."""
    totals = {"in": 0.0, "out": 0.0}
    counts = {"in": 0, "out": 0}
    for s in list_series(today):
        if s["next_date"]:
            totals[s["kind"]] += s["amount"] * PER_MONTH[s["frequency"]]
            counts[s["kind"]] += 1
    return {
        "monthly_in": round(totals["in"], 2),
        "monthly_out": round(totals["out"], 2),
        "monthly_net": round(totals["in"] - totals["out"], 2),
        "active_in": counts["in"],
        "active_out": counts["out"],
    }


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


def validate_recurrence(data, start):
    """Return (recurrence, end_date_or_None, error) for a new payment starting on `start`."""
    rec = data.get("recurrence") or "once"
    if rec not in RECURRENCES:
        return None, None, "recurrence must be one of: " + ", ".join(RECURRENCES)
    end = None
    if rec != "once" and data.get("end_date"):
        try:
            end = date.fromisoformat(str(data["end_date"]).strip()).isoformat()
        except ValueError:
            return None, None, "end_date must be YYYY-MM-DD"
        if end < start:
            return None, None, "end_date must be on or after the start date"
    return rec, end, None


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
    rec = params.get("recurrence")
    if rec == "recurring":
        sql += " AND recurrence != 'once'"
    elif rec in RECURRENCES:
        sql += " AND recurrence = ?"
        args.append(rec)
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

    def item_id(self, collection="transactions"):
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", collection] and parts[2].isdigit():
            return int(parts[2])
        return None

    # --- routes ---
    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            catch_up()  # record any recurring payments that have fallen due
        if path == "/api/series/monthly":
            return self.send(200, monthly_totals())
        if path == "/api/series":
            return self.send(200, list_series())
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
            w.writerow(("id",) + FIELDS + ("recurrence",))
            for r in query_transactions(self.params()):
                w.writerow([r["id"]] + [r[f] for f in FIELDS] + [r["recurrence"]])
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
        rec, end, err = validate_recurrence(data, row["date"])
        if err:
            return self.send(400, {"error": err})
        if rec == "once":
            with db() as conn:
                cur = conn.execute(
                    f"INSERT INTO transactions ({', '.join(FIELDS)}) VALUES ({', '.join('?' * len(FIELDS))})",
                    [row[f] for f in FIELDS],
                )
                row["id"] = cur.lastrowid
            return self.send(201, {**row, "recurrence": "once"})
        # Recurring: create the series, then record whatever is already due.
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO series (kind, amount, category, party, description, frequency, start_date, end_date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [row["kind"], row["amount"], row["category"], row["party"], row["description"],
                 rec, row["date"], end],
            )
            sid = cur.lastrowid
        added = catch_up()
        series = next(s for s in list_series() if s["id"] == sid)
        self.send(201, {"series": series, "payments_added": added})

    def do_PUT(self):
        tid = self.item_id()
        if tid is None:
            return self.send(404, {"error": "not found"})
        data = self.read_json()
        if data is None:
            return self.send(400, {"error": "invalid JSON"})
        row, err = validate(data)
        if err:
            return self.send(400, {"error": err})
        rec, end, err = validate_recurrence(data, row["date"])
        if err:
            return self.send(400, {"error": err})
        with db() as conn:
            existing = conn.execute("SELECT recurrence FROM transactions WHERE id = ?", (tid,)).fetchone()
            if existing is None:
                return self.send(404, {"error": "not found"})
            if rec != "once" and existing["recurrence"] != "once":
                return self.send(409, {"error": "this payment is already part of a recurring series"})
            conn.execute(
                f"UPDATE transactions SET {', '.join(f + ' = ?' for f in FIELDS)} WHERE id = ?",
                [row[f] for f in FIELDS] + [tid],
            )
        if rec == "once":
            return self.send(200, {**row, "id": tid, "recurrence": existing["recurrence"]})
        # Convert this one-off into the first payment of a new recurring series.
        result = convert_to_series(tid, row, rec, end)
        if result is None:
            return self.send(409, {"error": "this payment is already part of a recurring series"})
        self.send(200, result)

    def do_DELETE(self):
        sid = self.item_id("series")
        if sid is not None:
            # Stop a recurring payment. Payments already recorded are kept.
            with db() as conn:
                cur = conn.execute("UPDATE series SET active = 0 WHERE id = ?", (sid,))
            if cur.rowcount == 0:
                return self.send(404, {"error": "not found"})
            return self.send(200, {"stopped": sid})
        tid = self.item_id()
        if tid is None:
            return self.send(404, {"error": "not found"})
        with db() as conn:
            cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tid,))
        if cur.rowcount == 0:
            return self.send(404, {"error": "not found"})
        self.send(200, {"deleted": tid})


def main():
    init_db()
    catch_up()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Expense tracker running at http://localhost:{PORT}  (data: {DB_PATH})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
