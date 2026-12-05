"""Tests for the expense tracker. Run: python3 -m unittest -v"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from datetime import date
from http.server import ThreadingHTTPServer

import server


class TempDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        server.DB_PATH = os.path.join(self.tmp.name, "test.db")
        server.init_db()

    def tearDown(self):
        self.tmp.cleanup()

    def add_series(self, start, frequency, end=None, amount=10):
        with server.db() as conn:
            return conn.execute(
                "INSERT INTO series (kind, amount, party, frequency, start_date, end_date) VALUES ('out', ?, 'X', ?, ?, ?)",
                (amount, frequency, start, end),
            ).lastrowid

    def dates(self):
        with server.db() as conn:
            return [r[0] for r in conn.execute("SELECT date FROM transactions ORDER BY date")]


class DateMaths(unittest.TestCase):
    def test_add_months_clamps_and_does_not_drift(self):
        start = date(2026, 1, 31)
        got = [server.occurrence(start, "monthly", n).isoformat() for n in range(5)]
        self.assertEqual(got, ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30", "2026-05-31"])

    def test_leap_year_and_year_rollover(self):
        self.assertEqual(server.add_months(date(2027, 12, 29), 2), date(2028, 2, 29))

    def test_weekly(self):
        self.assertEqual(server.occurrence(date(2026, 12, 1), "weekly", 3), date(2026, 12, 22))


class CatchUp(TempDB):
    def test_records_due_occurrences_only(self):
        self.add_series("2026-10-15", "monthly")
        self.assertEqual(server.catch_up(date(2026, 12, 5)), 2)
        self.assertEqual(self.dates(), ["2026-10-15", "2026-11-15"])
        # Idempotent: nothing new until the next due date.
        self.assertEqual(server.catch_up(date(2026, 12, 14)), 0)
        self.assertEqual(server.catch_up(date(2026, 12, 15)), 1)

    def test_occurrences_are_tagged(self):
        sid = self.add_series("2026-12-01", "weekly")
        server.catch_up(date(2026, 12, 8))
        with server.db() as conn:
            rows = conn.execute("SELECT recurrence, series_id FROM transactions").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("weekly", sid), ("weekly", sid)])

    def test_end_date_inclusive_then_deactivates(self):
        sid = self.add_series("2026-12-01", "weekly", end="2026-12-15")
        server.catch_up(date(2027, 3, 1))
        self.assertEqual(self.dates(), ["2026-12-01", "2026-12-08", "2026-12-15"])
        s = next(s for s in server.list_series(date(2027, 3, 1)) if s["id"] == sid)
        self.assertEqual((s["active"], s["next_date"]), (0, None))

    def test_future_start_records_nothing_but_shows_next(self):
        sid = self.add_series("2027-01-01", "monthly")
        self.assertEqual(server.catch_up(date(2026, 12, 5)), 0)
        s = next(s for s in server.list_series() if s["id"] == sid)
        self.assertEqual(s["next_date"], "2027-01-01")

    def test_deleted_occurrence_does_not_come_back(self):
        self.add_series("2026-11-01", "monthly")
        server.catch_up(date(2026, 12, 5))
        with server.db() as conn:
            conn.execute("DELETE FROM transactions WHERE date = '2026-11-01'")
        server.catch_up(date(2026, 12, 5))
        self.assertEqual(self.dates(), ["2026-12-01"])

    def test_stopped_series_records_nothing(self):
        sid = self.add_series("2026-11-01", "monthly")
        with server.db() as conn:
            conn.execute("UPDATE series SET active = 0 WHERE id = ?", (sid,))
        self.assertEqual(server.catch_up(date(2026, 12, 5)), 0)


class Linking(TempDB):
    def add_tx(self, d, amount=10, party="X", kind="out"):
        with server.db() as conn:
            return conn.execute("INSERT INTO transactions (date, kind, amount, party) VALUES (?, ?, ?, ?)",
                                (d, kind, amount, party)).lastrowid

    def rows(self):
        with server.db() as conn:
            return [tuple(r) for r in conn.execute(
                "SELECT date, recurrence, series_id FROM transactions ORDER BY date, id")]

    def test_links_hand_entered_payment_instead_of_duplicating(self):
        self.add_tx("2026-11-02", party=" x ")  # 1 day late, payee case/space differs
        sid = self.add_series("2026-10-01", "monthly")
        stats = {}
        self.assertEqual(server.catch_up(date(2026, 12, 5), stats), 2)  # Oct + Dec added
        self.assertEqual(stats["linked"], 1)
        self.assertEqual(self.rows(), [("2026-10-01", "monthly", sid), ("2026-11-02", "monthly", sid),
                                       ("2026-12-01", "monthly", sid)])

    def test_no_link_when_amount_payee_or_window_differ(self):
        self.add_tx("2026-11-01", amount=11)
        self.add_tx("2026-11-01", party="Y")
        self.add_tx("2026-11-05")           # 4 days out: beyond the window
        self.add_tx("2026-11-01", kind="in")
        self.add_series("2026-11-01", "monthly")
        stats = {}
        self.assertEqual(server.catch_up(date(2026, 11, 30), stats), 1)
        self.assertEqual(stats["linked"], 0)

    def test_series_without_payee_never_links(self):
        self.add_tx("2026-11-01", party="")
        with server.db() as conn:
            conn.execute("INSERT INTO series (kind, amount, party, frequency, start_date) "
                         "VALUES ('out', 10, '', 'monthly', '2026-11-01')")
        self.assertEqual(server.catch_up(date(2026, 11, 30)), 1)

    def test_convert_one_off_backfills_and_links(self):
        tid = self.add_tx("2026-09-15", amount=950, party="Landlord")
        self.add_tx("2026-11-14", amount=950, party="Landlord")  # entered by hand
        row = {"date": "2026-09-15", "kind": "out", "amount": 950.0, "category": "Rent",
               "party": "Landlord", "description": ""}
        server.catch_up = _fixed_catch_up(date(2026, 12, 5))
        try:
            res = server.convert_to_series(tid, row, "monthly", None)
        finally:
            server.catch_up = _real_catch_up
        self.assertEqual((res["payments_added"], res["payments_linked"]), (1, 1))  # Oct added, Nov linked
        sid = res["series_id"]
        self.assertEqual(self.rows(), [("2026-09-15", "monthly", sid), ("2026-10-15", "monthly", sid),
                                       ("2026-11-14", "monthly", sid)])
        s = next(s for s in server.list_series() if s["id"] == sid)
        self.assertEqual(s["next_date"], "2026-12-15")

    def test_convert_refuses_payment_already_in_series(self):
        self.add_series("2026-11-01", "monthly")
        server.catch_up(date(2026, 11, 2))
        with server.db() as conn:
            tid = conn.execute("SELECT id FROM transactions").fetchone()[0]
            before = conn.execute("SELECT count(*) FROM series").fetchone()[0]
        row = {"date": "2026-11-01", "kind": "out", "amount": 10.0, "category": "", "party": "X",
               "description": ""}
        self.assertIsNone(server.convert_to_series(tid, row, "weekly", None))
        with server.db() as conn:  # the half-made series was rolled back
            self.assertEqual(conn.execute("SELECT count(*) FROM series").fetchone()[0], before)


_real_catch_up = server.catch_up


def _fixed_catch_up(today):
    return lambda today_=None, stats=None: _real_catch_up(today, stats)


class MonthlyTotals(TempDB):
    def test_weekly_normalised_and_inactive_excluded(self):
        self.add_series("2026-12-01", "monthly", amount=950)              # out, monthly
        self.add_series("2026-12-01", "weekly", amount=12)                # out, weekly -> 52
        self.add_series("2026-01-01", "monthly", end="2026-02-01", amount=500)  # ended
        stopped = self.add_series("2026-12-01", "monthly", amount=99)
        with server.db() as conn:
            conn.execute("UPDATE series SET active = 0 WHERE id = ?", (stopped,))
            conn.execute("INSERT INTO series (kind, amount, party, frequency, start_date) "
                         "VALUES ('in', 2500, 'Employer', 'monthly', '2026-11-28')")
        server.catch_up(date(2026, 12, 5))
        self.assertEqual(server.monthly_totals(date(2026, 12, 5)), {
            "monthly_in": 2500.0, "monthly_out": 1002.0, "monthly_net": 1498.0,
            "active_in": 1, "active_out": 2,
        })

    def test_empty(self):
        self.assertEqual(server.monthly_totals()["monthly_net"], 0)


class Migration(unittest.TestCase):
    def test_old_database_gains_recurrence_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            server.DB_PATH = os.path.join(tmp, "old.db")
            conn = sqlite3.connect(server.DB_PATH)
            conn.execute("""CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL,
                kind TEXT NOT NULL, amount REAL NOT NULL, category TEXT NOT NULL DEFAULT '',
                party TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
            conn.execute("INSERT INTO transactions (date, kind, amount) VALUES ('2026-01-01', 'in', 5)")
            conn.commit(); conn.close()
            server.init_db()
            server.init_db()  # second run must be a no-op
            row = server.query_transactions({})[0]
            self.assertEqual((row["recurrence"], row["series_id"], row["amount"]), ("once", None, 5.0))


class Http(TempDB):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close()
        super().tearDown()

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_one_off_default(self):
        status, row = self.call("POST", "/api/transactions",
                                {"date": "2026-12-01", "kind": "in", "amount": 5})
        self.assertEqual((status, row["recurrence"]), (201, "once"))

    def test_recurring_create_list_stop(self):
        start = date.today().replace(day=1).isoformat()
        status, res = self.call("POST", "/api/transactions",
                                {"date": start, "kind": "out", "amount": 950, "party": "Landlord",
                                 "recurrence": "monthly"})
        self.assertEqual(status, 201)
        self.assertEqual(res["payments_added"], 1)
        sid = res["series"]["id"]
        _, rows = self.call("GET", "/api/transactions")
        self.assertEqual([(r["date"], r["recurrence"]) for r in rows], [(start, "monthly")])
        self.assertEqual(self.call("DELETE", f"/api/series/{sid}"), (200, {"stopped": sid}))
        _, series = self.call("GET", "/api/series")
        self.assertIsNone(series[0]["next_date"])
        self.assertEqual(self.call("DELETE", "/api/series/999")[0], 404)

    def test_convert_via_put_and_recurring_view(self):
        today = date.today()
        start = server.add_months(today.replace(day=1), -1).isoformat()  # first of last month
        _, one = self.call("POST", "/api/transactions",
                           {"date": today.isoformat(), "kind": "in", "amount": 5, "party": "Shop"})
        _, rent = self.call("POST", "/api/transactions",
                            {"date": start, "kind": "out", "amount": 950, "party": "Landlord"})
        body = {"date": start, "kind": "out", "amount": 950, "party": "Landlord", "recurrence": "monthly"}
        status, res = self.call("PUT", f"/api/transactions/{rent['id']}", body)
        self.assertEqual((status, res["recurrence"], res["payments_added"]), (200, "monthly", 1))
        # Converting again is refused; a plain edit of a series member is still fine.
        self.assertEqual(self.call("PUT", f"/api/transactions/{rent['id']}", body)[0], 409)
        self.assertEqual(self.call("PUT", f"/api/transactions/{rent['id']}",
                                   {**body, "recurrence": "once", "amount": 960})[0], 200)
        _, recurring = self.call("GET", "/api/transactions?recurrence=recurring")
        self.assertEqual({r["party"] for r in recurring}, {"Landlord"})
        self.assertEqual(len(recurring), 2)
        _, once = self.call("GET", "/api/transactions?recurrence=once")
        self.assertEqual([r["id"] for r in once], [one["id"]])
        _, summary = self.call("GET", "/api/summary?recurrence=recurring")
        self.assertEqual(summary["total_out"], 1910.0)
        self.assertEqual(self.call("PUT", "/api/transactions/999", body)[0], 404)

    def test_recurrence_validation(self):
        bad = [({"recurrence": "daily"}, "recurrence"),
               ({"recurrence": "weekly", "end_date": "2026-11-01"}, "on or after"),
               ({"recurrence": "weekly", "end_date": "nope"}, "end_date")]
        for extra, msg in bad:
            status, res = self.call("POST", "/api/transactions",
                                    {"date": "2026-12-01", "kind": "out", "amount": 1, **extra})
            self.assertEqual(status, 400)
            self.assertIn(msg, res["error"])


if __name__ == "__main__":
    unittest.main()
