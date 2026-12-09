# Pharmacy dashboard (Flask + SQLite)
1. `pip install -r requirements.txt`
2. Put `pharmacy.db` next to `app.py` (or set `PHARMACY_DB=/path/to/pharmacy.db`)
3. Keep `index.html` inside the `static/` folder (so the layout is `app.py` + `static/index.html`)
4. `python app.py` and open http://127.0.0.1:5000

Needs internet once per page load for Chart.js and the font (CDN). Everything else is local.

## Editing data
Open **Data explorer**, pick a table, then use **Add row**, or **Edit** / **Delete** on any row.
Every change is written to `pharmacy.db` immediately, and the dashboards, charts and inventory
view read from the same file, so they update on the next view (the response cache is cleared on every write).

* The `users` table is read-only (it holds password hashes). Change `READONLY_TABLES` in `app.py` to alter this.
* Foreign keys are enforced: you cannot link to a missing record, and you cannot delete a record that others still use.
* Back up `pharmacy.db` before heavy editing; deletes cannot be undone.

API: `POST /api/table/<t>`, `PUT /api/table/<t>/<id>`, `DELETE /api/table/<t>/<id>`, `GET /api/table/<t>/schema`, `GET /api/lookup/<t>?q=`.
## Dataset

Source: [Pharmacy Sample Database – Database Sample](https://databasesample.com/datasets/pharmacy-sample-database)

The project uses a synthetic pharmacy dataset containing 36 interconnected tables. The dataset is released under the CC0 1.0 Public Domain licence.

All records are synthetically generated and do not represent actual patients or transactions.