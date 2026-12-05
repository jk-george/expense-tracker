# Expense Tracker

A small local app for recording money coming in and going out, with the date of every payment.

- **Incoming / outgoing** entries with date, amount, who paid or was paid, category and notes
- **Totals** for money in, money out and net, for whatever filter is active
- **Filters:** a month picker, a custom date range, type, category and free-text search
- **By-month bars** show in against out over time
- **Edit / delete** any entry, and **export to CSV** (respects filters)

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
| GET    | `/api/transactions`      | Filters: `from`, `to` (YYYY-MM-DD), `kind` (`in`/`out`), `category`, `q` |
| POST   | `/api/transactions`      | JSON: `date`, `kind`, `amount`, `party`, `category`, `description` |
| PUT    | `/api/transactions/{id}` | Same body as POST                                        |
| DELETE | `/api/transactions/{id}` |                                                          |
| GET    | `/api/summary`           | Totals, by month and by category (same filters)          |
| GET    | `/api/export.csv`        | CSV download (same filters)                              |
