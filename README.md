# Expense Tracker

A small local app for recording money coming in and going out, with the date of every payment.

- **Incoming / outgoing** entries with date, amount, who paid or was paid, category and notes
- **Totals** for money in, money out and net, for whatever filter is active
- **Filters:** a month picker, a custom date range, type, category and free-text search
- **By-month bars** show in against out over time
- **Recurrence:** set a payment to repeat as a one-off, weekly or monthly, with an optional end date.
  Each occurrence is recorded automatically once its date arrives. Monthly payments keep their day of
  the month, using the last day in shorter months (for example, the 31st becomes 28 Feb). The
  *Recurring* panel lists every series with its next due date and a **Stop** button. Stopping keeps
  the payments already recorded.
- **Make an existing payment recurring:** edit a one-off payment and set *Repeats*. It becomes the
  first payment of the series, and due dates since then are filled in. Payments you already typed in
  are linked into the series rather than duplicated when they have the same direction, amount and
  payee and are dated within 3 days of a due date.
- **Views:** the tabs above the list switch between *All payments*, *↻ Recurring* and *One-off*.
  Totals, by-month bars and CSV export follow the selected view. On the *Recurring* tab the cards at
  the top show **Monthly in / out / net** for active recurring payments instead. Weekly payments count
  as 52 ÷ 12 (about 4.33) a month, and stopped or ended series are left out.
- **Edit / delete** any entry (for a recurring occurrence this affects that payment only), and **export to CSV** (respects filters)

There is nothing to install: it uses only Python 3's standard library.

## Run

```sh
python3 server.py
```

Then open <http://localhost:8765>. Stop it with `Ctrl+C`.

Your data is stored in `expenses.db` (SQLite) in this folder. It is git-ignored, so back it up by copying the file.

Options (environment variables):

| Variable     | Default         | Purpose                  |
|--------------|-----------------|--------------------------|
| `PORT`       | `8765`          | Port to serve on         |
| `EXPENSE_DB` | `./expenses.db` | Location of the database |

## API

| Method | Path                     | Notes                                                    |
|--------|--------------------------|----------------------------------------------------------|
| GET    | `/api/transactions`      | Filters: `from`, `to` (YYYY-MM-DD), `kind` (`in`/`out`), `category`, `q`, `recurrence` (`recurring`/`once`/`weekly`/`monthly`) |
| POST   | `/api/transactions`      | JSON: `date`, `kind`, `amount`, `party`, `category`, `description`, plus optional `recurrence` (`once`/`weekly`/`monthly`) and `end_date` |
| PUT    | `/api/transactions/{id}` | Same body as POST. `recurrence` of `weekly`/`monthly` turns a one-off into a series (409 if it is already recurring) |
| DELETE | `/api/transactions/{id}` |                                                          |
| GET    | `/api/summary`           | Totals, by month and by category (same filters)          |
| GET    | `/api/export.csv`        | CSV download (same filters)                              |
| GET    | `/api/series`            | Recurring payments, with `next_date`                     |
| GET    | `/api/series/monthly`    | Monthly in/out/net of active recurring payments          |
| DELETE | `/api/series/{id}`       | Stop a recurring payment (recorded payments are kept)    |

## Tests

```sh
python3 -m unittest -v
```
