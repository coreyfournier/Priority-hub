"""The price list: each model has prices from effective days; a call is charged at the price in effect on its day, and
editing the list never changes recorded costs."""
import json
import tempfile
from pathlib import Path

from notesearch.enrich.db import ALWAYS, EnrichDB

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


def fails(changes, what):
    try:
        edb.update_cloud_settings(changes)
    except ValueError:
        ok(True, what)
        return
    ok(False, what)


edb = EnrichDB(Path(tempfile.mkdtemp()) / "enrich.db")

# the defaults: 3.5 Flash at 3.6 Flash's price, doubling on 2027-01-01
ok(edb.price("gemini-3.5-flash", "2026-12-31") == [0.75, 3.75], "before the change", edb.price("gemini-3.5-flash", "2026-12-31"))
ok(edb.price("gemini-3.5-flash", "2027-01-01") == [1.5, 7.5], "on the change's day", edb.price("gemini-3.5-flash", "2027-01-01"))
ok(edb.price("gemini-3.5-flash-lite", "2027-06-01") == [0.30, 2.50], "a model with one price keeps it")
ok(edb.price("some-unpriced-model", "2026-12-01") == [2.0, 12.0], "unpriced: the fallback")

# each call's cost is kept: December at the old price, January at the new one
dec = edb.record_usage("2026-12-20", "cloud", "gemini-3.5-flash", "ask", 1_000_000, 0)
jan = edb.record_usage("2027-01-05", "cloud", "gemini-3.5-flash", "ask", 1_000_000, 0)
ok(abs(dec - 0.75) < 1e-9 and abs(jan - 1.5) < 1e-9, "costs by day", (dec, jan))

# a saved list replaces the defaults: add a future price, drop the January one
s = edb.cloud_settings()
rows = [r for r in s["price_list"] if not (r[0] == "gemini-3.5-flash" and r[1] == "2027-01-01")]
rows.append(["gemini-3.5-flash-lite", "2027-03-01", 0.40, 3.00])
edb.update_cloud_settings({"price_list": rows})
ok(edb.price("gemini-3.5-flash", "2027-02-01") == [0.75, 3.75], "a removed change no longer applies")
ok(edb.price("gemini-3.5-flash-lite", "2027-02-28") == [0.30, 2.50], "the earlier price until the new day")
ok(edb.price("gemini-3.5-flash-lite", "2027-03-01") == [0.40, 3.00], "the new price from its day")
s = edb.cloud_settings()
ok(s["price_list"] == sorted(s["price_list"], key=lambda r: (r[0], r[1])), "the list comes back sorted")
ok(s["prices"]["gemini-3.5-flash-lite"] == [0.30, 2.50], "prices: each model's price today", s["prices"])

# recorded costs never change when prices change
by_day = {r["day"]: r["cost_usd"] for r in edb.usage_rows("2026-12-01")}
ok(abs(by_day["2027-01-05"] - 1.5) < 1e-9, "January's recorded cost kept", by_day)

# a model whose only price starts later: unpriced (the fallback) until then, and not in today's prices
edb.update_cloud_settings({"price_list": rows + [["model-later", "2999-01-01", 1.0, 1.0]]})
ok(edb.price("model-later", "2026-12-01") == [2.0, 12.0], "before its first price: the fallback")
ok("model-later" not in edb.cloud_settings()["prices"], "not priced today")

# validation
fails({"price_list": [["gemini-x", "12/1/2026", 1, 1]]}, "a day must be YYYY-MM-DD")
fails({"price_list": [["gemini-x", "2026-02-30", 1, 1]]}, "a day must be a real date")
fails({"price_list": [["gemini-x", "2026-12-01", -1, 1]]}, "no negative prices")
fails({"price_list": [["", "2026-12-01", 1, 1]]}, "a model name is needed")
fails({"price_list": [["gemini-x", "2026-12-01", 1, 1], ["gemini-x", "2026-12-01", 2, 2]]}, "one price per model and day")
fails({"price_list": "gemini-x"}, "the list must be a list")

# the older form still works: one price for all time, replacing the model's rows; null removes them
edb.update_cloud_settings({"prices": {"gemini-3.5-flash-lite": [0.5, 4.0]}})
ok([r for r in edb.cloud_settings()["price_list"] if r[0] == "gemini-3.5-flash-lite"] == [["gemini-3.5-flash-lite", ALWAYS, 0.5, 4.0]],
   "prices: one row for all time")
edb.update_cloud_settings({"prices": {"gemini-3.5-flash-lite": None}})
ok(edb.price("gemini-3.5-flash-lite") == [2.0, 12.0], "prices: null removes the model's prices")

# a database from before the tables: prices and caps in the settings, costs naming their model and endpoint as text
import sqlite3  # noqa: E402
path = Path(tempfile.mkdtemp()) / "enrich.db"
raw = sqlite3.connect(path)
raw.executescript("""
CREATE TABLE config (name TEXT PRIMARY KEY, settings TEXT NOT NULL);
CREATE TABLE usage (user_id INTEGER NOT NULL, day TEXT NOT NULL, endpoint TEXT NOT NULL, model TEXT NOT NULL,
    operation TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, endpoint, model, operation, user_id));
""")
raw.execute("INSERT INTO config VALUES ('_cloud', ?)", (json.dumps(
    {"prices": {"gemini-3.5-flash-lite": [0.2, 2.0]}, "model_limits": {"model-pro": [2.0, 5.0]}, "daily_limit_usd": 3.0}),))
raw.executemany("INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
    (1, "2026-12-05", "cloud", "gemini-3.5-flash", "ask", 3, 1000, 100, 0.25),
    (2, "2026-12-05", "cloud", "gemini-3.5-flash-lite", "next_steps", 2, 500, 50, 0.05)])
raw.commit()
raw.close()
old = EnrichDB(path)
ok(old.price("gemini-3.5-flash-lite", "2026-01-01") == [0.2, 2.0], "an older saved price is kept")
ok(old.price("gemini-3.5-flash", "2027-01-02") == [1.5, 7.5], "with the default prices")
s = old.cloud_settings()
ok(s["model_limits"]["model-pro"] == [2.0, 5.0] and s["model_limits"]["gemini-3.1-pro-preview"] == [1.0, 4.0],
   "caps moved to their table, with the defaults", s["model_limits"])
ok(s["daily_limit_usd"] == 3.0, "the overall limits stay settings")
stored = json.loads(old.conn.execute("SELECT settings FROM config WHERE name = '_cloud'").fetchone()[0])
ok(not {"prices", "price_list", "model_limits"} & set(stored), "no prices or caps left in the settings", stored)
cols = [r[1] for r in old.conn.execute("PRAGMA table_info(usage)")]
ok("model_id" in cols and "endpoint_id" in cols and "model" not in cols, "costs point at models and endpoints", cols)
rows = sorted((r["user_id"], r["endpoint"], r["model"], r["requests"], r["cost_usd"]) for r in old.usage_rows("2026-12-01"))
ok(rows == [(1, "cloud", "gemini-3.5-flash", 3, 0.25), (2, "cloud", "gemini-3.5-flash-lite", 2, 0.05)],
   "earlier costs kept", rows)
ok(abs(old.spent("2026-12-01", "gemini-3.5-flash") - 0.25) < 1e-9, "spend by model through the join")
old.record_usage("2026-12-05", "cloud", "gemini-3.5-flash", "ask", 0, 0, 1)
ok(old.conn.execute("SELECT requests FROM usage u JOIN models m ON m.id = u.model_id WHERE m.name = 'gemini-3.5-flash'"
                    ).fetchone()[0] == 4, "new calls add to the same row")
again = EnrichDB(path)  # opening it again changes nothing
ok(again.usage_rows("2026-12-01") == old.usage_rows("2026-12-01") and again.cloud_settings() == old.cloud_settings(),
   "the move happens once")

# deleting every price is kept: the defaults don't come back
again.update_cloud_settings({"price_list": []})
ok(EnrichDB(path).cloud_settings()["price_list"] == [], "an empty list stays empty")

print(f"check_price_dates: {checks} checks passed")
