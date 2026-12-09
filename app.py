"""Pharmacy analytics dashboard (Flask + SQLite).  Run:  python app.py  ->  http://127.0.0.1:5000"""
import os, platform, sqlite3, time, threading
from collections import defaultdict, deque
from functools import wraps
from flask import Flask, g, jsonify, request

DB = os.environ.get("PHARMACY_DB", os.path.join(os.path.dirname(__file__), "pharmacy.db"))
TTL = 60                       # seconds a cached API response stays fresh
app = Flask(__name__, static_folder="static", static_url_path="/static")
CACHE, LOG, STARTED = {}, deque(maxlen=3000), time.time()
HIDDEN_COLS = {"password_hash"}   # never expose

with sqlite3.connect(DB) as _c:   # speeds up every date-filtered query
    try: _c.execute("CREATE INDEX IF NOT EXISTS idx_sales_date ON sales(sale_date)")
    except sqlite3.OperationalError: pass

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")   # SQLite ignores foreign keys unless this is set per connection
    return g.db

def q(sql, args=()):
    t = time.perf_counter()
    rows = [dict(r) for r in db().execute(sql, args)]
    g.dbms += (time.perf_counter() - t) * 1000
    return rows

@app.before_request
def _start(): g.t0, g.dbms, g.cached = time.perf_counter(), 0.0, False

@app.after_request
def _end(resp):
    ms = (time.perf_counter() - g.t0) * 1000
    resp.headers["X-Response-Time"] = f"{ms:.1f}ms"
    if request.path.startswith("/api/") and request.endpoint != "perf":
        LOG.append((time.time(), request.endpoint, ms, g.dbms, g.cached))
    return resp

@app.teardown_request
def _close(_):
    d = g.pop("db", None)
    if d: d.close()

def api(f):
    @wraps(f)
    def w(*a, **k):
        key = request.full_path
        hit = CACHE.get(key)
        if hit and time.time() - hit[0] < TTL and not request.args.get("nocache"):
            g.cached = True; return jsonify(hit[1])
        data = f(*a, **k)
        if isinstance(data, tuple): return jsonify(data[0]), data[1]   # error responses are not cached
        CACHE[key] = (time.time(), data)
        return jsonify(data)
    return w

def where(alias="s"):
    w, a = ["1=1"], []
    r = request.args
    if r.get("start"):  w.append(f"{alias}.sale_date >= ?"); a.append(r["start"])
    if r.get("end"):    w.append(f"{alias}.sale_date < date(?, '+1 day')"); a.append(r["end"])
    if r.get("branch"): w.append(f"{alias}.branch_id = ?"); a.append(int(r["branch"]))
    return " AND ".join(w), a

@app.route("/")
def index(): return app.send_static_file("index.html")

@app.route("/api/meta")
@api
def meta():
    d = q("SELECT MIN(date(sale_date)) mn, MAX(date(sale_date)) mx FROM sales")[0]
    d["branches"] = q("SELECT id, name || ' #' || id AS label FROM branches ORDER BY name, id")
    return d

@app.route("/api/kpis")
@api
def kpis():
    w, a = where()
    k = q(f"""SELECT COUNT(*) orders, ROUND(COALESCE(SUM(net_amount),0),2) revenue,
              ROUND(COALESCE(AVG(net_amount),0),2) avg_basket, COUNT(DISTINCT customer_id) customers,
              ROUND(COALESCE(SUM(discount_amount),0),2) discounts FROM sales s WHERE {w}""", a)[0]
    k["units"] = q(f"SELECT COALESCE(SUM(si.quantity),0) n FROM sale_items si JOIN sales s ON s.id=si.sale_id WHERE {w}", a)[0]["n"]
    k["refunds"] = q(f"SELECT ROUND(COALESCE(SUM(r.total_refund_amount),0),2) n FROM returns r JOIN sales s ON s.id=r.sale_id WHERE {w}", a)[0]["n"]
    k["claim_rate"] = q(f"""SELECT ROUND(100.0*SUM(ic.status IN ('approved','partially_approved'))/MAX(COUNT(*),1),1) n
                            FROM insurance_claims ic JOIN sales s ON s.id=ic.sale_id WHERE {w}""", a)[0]["n"]
    return k

@app.route("/api/timeseries")
@api
def timeseries():
    w, a = where()
    fmt = {"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}.get(request.args.get("grain"), "%Y-%m")
    return q(f"""SELECT strftime('{fmt}', sale_date) period, ROUND(SUM(net_amount),2) revenue, COUNT(*) orders
                 FROM sales s WHERE {w} GROUP BY period ORDER BY period""", a)

@app.route("/api/top-medicines")
@api
def top_medicines():
    w, a = where()
    return q(f"""SELECT m.name || ' ' || m.strength AS label, SUM(si.quantity) units, ROUND(SUM(si.total_price),2) revenue
                 FROM sale_items si JOIN medicines m ON m.id=si.medicine_id JOIN sales s ON s.id=si.sale_id
                 WHERE {w} GROUP BY m.id ORDER BY revenue DESC LIMIT ?""", a + [min(int(request.args.get("limit", 10)), 50)])

@app.route("/api/by-branch")
@api
def by_branch():
    w, a = where()
    return q(f"""SELECT b.id, b.name || ' #' || b.id AS label, ROUND(SUM(s.net_amount),2) revenue, COUNT(*) orders
                 FROM sales s JOIN branches b ON b.id=s.branch_id WHERE {w} GROUP BY b.id ORDER BY revenue DESC""", a)

@app.route("/api/by-category")
@api
def by_category():
    w, a = where()
    return q(f"""SELECT c.name label, ROUND(SUM(si.total_price),2) revenue FROM sale_items si
                 JOIN medicines m ON m.id=si.medicine_id JOIN medicine_categories c ON c.id=m.category_id
                 JOIN sales s ON s.id=si.sale_id WHERE {w} GROUP BY c.id ORDER BY revenue DESC""", a)

@app.route("/api/payments")
@api
def payments():
    w, a = where()
    return q(f"""SELECT pm.name label, ROUND(SUM(p.amount),2) revenue FROM payments p
                 JOIN payment_methods pm ON pm.id=p.payment_method_id JOIN sales s ON s.id=p.sale_id
                 WHERE {w} GROUP BY pm.id ORDER BY revenue DESC""", a)

@app.route("/api/claims")
@api
def claims():
    w, a = where()
    return q(f"""SELECT ic.status label, COUNT(*) n, ROUND(SUM(ic.claim_amount),2) claimed
                 FROM insurance_claims ic JOIN sales s ON s.id=ic.sale_id WHERE {w} GROUP BY ic.status ORDER BY n DESC""", a)

@app.route("/api/delivery")
@api
def delivery():
    w, a = where()
    return q(f"""SELECT dd.status label, COUNT(*) n FROM delivery_details dd JOIN sales s ON s.id=dd.sale_id
                 WHERE {w} GROUP BY dd.status ORDER BY n DESC""", a)

@app.route("/api/inventory")
@api
def inventory():
    low, days = int(request.args.get("low", 20)), int(request.args.get("days", 90))
    br = request.args.get("branch"); extra, a = ("AND i.branch_id = ?", [int(br)]) if br else ("", [])
    rows = q(f"""SELECT i.id, m.name || ' ' || m.strength medicine, b.name || ' #' || b.id branch, i.batch_number batch,
                 i.quantity, i.expiry_date, CAST(julianday(i.expiry_date) - julianday('now') AS INT) days_left
                 FROM inventory_stocks i JOIN medicines m ON m.id=i.medicine_id JOIN branches b ON b.id=i.branch_id
                 WHERE (i.quantity <= ? OR i.expiry_date <= date('now', '+' || ? || ' day')) {extra}
                 ORDER BY days_left LIMIT 300""", [low, days] + a)
    for r in rows: r["flag"] = ", ".join(f for f, c in (("expired", r["days_left"] < 0),
        ("expiring soon", 0 <= r["days_left"] <= days), ("low stock", r["quantity"] <= low)) if c)
    return {"rows": rows, "low": sum(r["quantity"] <= low for r in rows),
            "expiring": sum(0 <= r["days_left"] <= days for r in rows), "expired": sum(r["days_left"] < 0 for r in rows)}

@app.route("/api/tables")
@api
def tables():
    return [r["name"] for r in q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]

@app.route("/api/table/<name>")
@api
def table(name):
    if name not in [r["name"] for r in q("SELECT name FROM sqlite_master WHERE type='table'")]:   # whitelist -> no injection
        return {"error": "unknown table"}, 404
    info = [c for c in q(f'PRAGMA table_info("{name}")') if c["name"] not in HIDDEN_COLS]
    cols = [c["name"] for c in info]
    sort = request.args.get("sort") if request.args.get("sort") in cols else "id"
    direction = "DESC" if request.args.get("dir") == "desc" else "ASC"
    size, page = min(int(request.args.get("size", 15)), 100), max(int(request.args.get("page", 1)), 1)
    s, a = request.args.get("search", "").strip(), []
    wh = ""
    if s:
        wh = "WHERE " + " OR ".join(f'CAST("{c}" AS TEXT) LIKE ?' for c in cols); a = [f"%{s}%"] * len(cols)
    total = q(f'SELECT COUNT(*) n FROM "{name}" {wh}', a)[0]["n"]
    rows = q(f'SELECT {", ".join(chr(34)+c+chr(34) for c in cols)} FROM "{name}" {wh} ORDER BY "{sort}" {direction} LIMIT ? OFFSET ?',
             a + [size, (page - 1) * size])
    return {"columns": cols, "rows": rows, "total": total, "page": page, "size": size}

# ---------------------------------------------------------------- editing (insert / update / delete)
READONLY_TABLES = {"users"}                       # holds password hashes -> not editable from the UI
BOOL_NAMES = {"is_active", "requires_prescription"}
DATETIME_NAMES = {"sale_date", "payment_date", "return_date", "adjustment_date", "last_updated",
                  "start_time", "end_time", "estimated_delivery", "actual_delivery"}
SUGGEST_NAMES = {"status", "gender", "tier", "specialty", "adjustment_type"}   # columns shown with a pick-list of existing values
LABEL_PREF = ["name", "code", "sku", "batch_number", "invoice_number", "username", "first_name", "email", "id"]

def table_names():
    return {r["name"] for r in q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}

def col_kind(c):
    n, t = c["name"], (c["type"] or "").upper()
    if n in BOOL_NAMES: return "bool"
    if n in DATETIME_NAMES: return "datetime"
    if n.endswith("_date") or n == "date_of_birth": return "date"
    if "INT" in t: return "int"
    if "REAL" in t: return "real"
    return "text"

def table_meta(name):
    cols = [c for c in q(f'PRAGMA table_info("{name}")') if c["name"] not in HIDDEN_COLS]
    fks = {f["from"]: f["table"] for f in q(f'PRAGMA foreign_key_list("{name}")')}
    out = []
    for c in cols:
        d = {"name": c["name"], "kind": col_kind(c), "pk": bool(c["pk"]),
             "required": bool(c["notnull"]) and not c["pk"], "fk": fks.get(c["name"])}
        if c["name"] in SUGGEST_NAMES:
            d["suggest"] = [r["v"] for r in q(f'SELECT DISTINCT "{c["name"]}" v FROM "{name}" WHERE "{c["name"]}" IS NOT NULL LIMIT 15')]
            if len(d["suggest"]) > 12: d.pop("suggest")
        out.append(d)
    return out

def coerce(col, v):
    """Convert a value from the browser into what SQLite should store. Raises ValueError with a readable message."""
    if isinstance(v, str): v = v.strip()
    if v is None or v == "":
        if col["required"]: raise ValueError(f"{col['name']} is required")
        return None
    k = col["kind"]
    try:
        if k == "int":
            f = float(v)
            if f != int(f): raise ValueError()
            return int(f)
        if k == "real": return round(float(v), 2)
        if k == "bool":
            s = str(v).lower()
            if s in ("1", "true", "yes", "on"): return 1
            if s in ("0", "false", "no", "off"): return 0
            raise ValueError()
        if k == "date":
            time.strptime(str(v)[:10], "%Y-%m-%d"); return str(v)[:10]
        if k == "datetime":
            s = str(v).replace("T", " ")
            if len(s) == 10: s += " 00:00:00"
            elif len(s) == 16: s += ":00"
            time.strptime(s, "%Y-%m-%d %H:%M:%S"); return s
    except (ValueError, TypeError):
        hint = {"int": "a whole number", "real": "a number", "bool": "true or false",
                "date": "a date (YYYY-MM-DD)", "datetime": "a date and time"}[k]
        raise ValueError(f"{col['name']} must be {hint}")
    return str(v)

def friendly(e):
    m = str(e)
    if "UNIQUE constraint failed" in m:
        cols = ", ".join(x.split(".")[-1] for x in m.split(":", 1)[1].split(","))
        return f"Duplicate value: {cols} must be unique and already exists"
    if "FOREIGN KEY constraint failed" in m:
        return "A linked record does not exist, or other records still depend on this one"
    if "NOT NULL constraint failed" in m: return f"{m.split('.')[-1]} is required"
    if "CHECK constraint failed" in m: return "A value is outside the allowed range (check prices, quantities, percentages and true/false fields)"
    return m

def editable_table(name):
    if name not in table_names(): return None, ({"error": "unknown table"}, 404)
    if name in READONLY_TABLES: return None, ({"error": f"{name} is read-only"}, 403)
    return name, None

def write_values(name, payload, partial):
    meta = {c["name"]: c for c in table_meta(name)}
    vals = {}
    for k, v in (payload or {}).items():
        if k in meta and not meta[k]["pk"]: vals[k] = coerce(meta[k], v)
    if not partial:                                    # insert: every required column must be present
        for k, c in meta.items():
            if c["required"] and vals.get(k) is None: raise ValueError(f"{k} is required")
    return vals

def after_write(): CACHE.clear()                      # dashboards must show the change immediately

@app.route("/api/table/<name>/schema")
def table_schema(name):
    if name not in table_names(): return jsonify({"error": "unknown table"}), 404
    return jsonify({"columns": table_meta(name), "readonly": name in READONLY_TABLES})

@app.route("/api/lookup/<name>")
def lookup(name):
    """id + readable label for foreign-key pick-lists; supports search-as-you-type."""
    if name not in table_names(): return jsonify({"error": "unknown table"}), 404
    cols = [c["name"] for c in q(f'PRAGMA table_info("{name}")') if c["name"] not in HIDDEN_COLS]
    lab = next((c for c in LABEL_PREF if c in cols), "id")
    if lab == "first_name" and "last_name" in cols: expr = "first_name || ' ' || last_name"
    else: expr = f'CAST("{lab}" AS TEXT)'
    s = request.args.get("q", "").strip()
    if s: rows = q(f'SELECT id, {expr} label FROM "{name}" WHERE CAST(id AS TEXT) LIKE ? OR {expr} LIKE ? ORDER BY id LIMIT 30', [f"{s}%", f"%{s}%"])
    else: rows = q(f'SELECT id, {expr} label FROM "{name}" ORDER BY id LIMIT 30')
    return jsonify(rows)

@app.route("/api/table/<name>", methods=["POST"])
def row_insert(name):
    name, err = editable_table(name)
    if err: return jsonify(err[0]), err[1]
    try:
        vals = write_values(name, request.get_json(silent=True), partial=False)
        if not vals: raise ValueError("No values supplied")
        cur = db().execute(f'INSERT INTO "{name}" ({", ".join(chr(34)+c+chr(34) for c in vals)}) VALUES ({", ".join("?"*len(vals))})', list(vals.values()))
        db().commit()
    except ValueError as e: return jsonify({"error": str(e)}), 400
    except sqlite3.IntegrityError as e: db().rollback(); return jsonify({"error": friendly(e)}), 409
    after_write()
    return jsonify({"ok": True, "id": cur.lastrowid}), 201

@app.route("/api/table/<name>/<int:rid>", methods=["PUT"])
def row_update(name, rid):
    name, err = editable_table(name)
    if err: return jsonify(err[0]), err[1]
    try:
        vals = write_values(name, request.get_json(silent=True), partial=True)
        if not vals: raise ValueError("Nothing to update")
        cur = db().execute(f'UPDATE "{name}" SET {", ".join(chr(34)+c+chr(34)+"=?" for c in vals)} WHERE id=?', list(vals.values()) + [rid])
        db().commit()
    except ValueError as e: return jsonify({"error": str(e)}), 400
    except sqlite3.IntegrityError as e: db().rollback(); return jsonify({"error": friendly(e)}), 409
    if cur.rowcount == 0: return jsonify({"error": "record not found"}), 404
    after_write()
    return jsonify({"ok": True})

@app.route("/api/table/<name>/<int:rid>", methods=["DELETE"])
def row_delete(name, rid):
    name, err = editable_table(name)
    if err: return jsonify(err[0]), err[1]
    try:
        cur = db().execute(f'DELETE FROM "{name}" WHERE id=?', [rid]); db().commit()
    except sqlite3.IntegrityError as e:
        db().rollback(); return jsonify({"error": "Cannot delete: other records still reference this one. Delete or reassign those first."}), 409
    if cur.rowcount == 0: return jsonify({"error": "record not found"}), 404
    after_write()
    return jsonify({"ok": True})

@app.route("/api/perf")
def perf():
    now, by = time.time(), defaultdict(list)
    for t, ep, ms, dbms, cached in LOG: by[ep].append((ms, dbms, cached))
    eps = []
    for ep, v in by.items():
        tot = sorted(x[0] for x in v); miss = [x for x in v if not x[2]]
        eps.append({"endpoint": ep, "calls": len(v), "avg_ms": round(sum(tot) / len(tot), 1),
                    "p95_ms": round(tot[int(0.95 * (len(tot) - 1))], 1),
                    "avg_db_ms": round(sum(x[1] for x in miss) / len(miss), 1) if miss else 0,
                    "cache_hit_pct": round(100 * sum(x[2] for x in v) / len(v))})
    allms = sorted(x[2] for x in LOG)
    with sqlite3.connect(DB) as c:
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        counts = {n: c.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}
        ver = c.execute("select sqlite_version()").fetchone()[0]
    return jsonify({"requests": len(LOG), "avg_ms": round(sum(allms) / len(allms), 1) if allms else 0,
                    "p95_ms": round(allms[int(0.95 * (len(allms) - 1))], 1) if allms else 0,
                    "cache_hit_pct": round(100 * sum(x[4] for x in LOG) / len(LOG)) if LOG else 0,
                    "db_mb": round(os.path.getsize(DB) / 1e6, 1), "uptime_s": int(now - STARTED),
                    "sqlite": ver, "python": platform.python_version(), "cache_entries": len(CACHE),
                    "endpoints": sorted(eps, key=lambda e: -e["avg_ms"]), "tables": counts,
                    "recent": [{"ms": round(x[2], 1), "db": round(x[3], 1), "cached": x[4]} for x in list(LOG)[-60:]]})

@app.route("/api/perf/reset", methods=["POST"])
def perf_reset(): LOG.clear(); CACHE.clear(); return {"ok": True}

if __name__ == "__main__":
    app.run(debug=False, threaded=True, port=int(os.environ.get("PORT", 5000)))
