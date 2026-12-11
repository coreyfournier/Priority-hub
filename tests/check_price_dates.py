"""Dated prices: a call is charged at the price in effect on its day; saving a price never changes recorded costs."""
import tempfile
from pathlib import Path

from notesearch.enrich.db import EnrichDB

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


edb = EnrichDB(Path(tempfile.mkdtemp()) / "enrich.db")

# the announced change: 3.6 Flash prices before 2027-01-01, double from that day
ok(edb.price("gemini-3.5-flash", "2026-12-31") == [0.75, 3.75], "before the change", edb.price("gemini-3.5-flash", "2026-12-31"))
ok(edb.price("gemini-3.5-flash", "2027-01-01") == [1.5, 7.5], "on the change's day", edb.price("gemini-3.5-flash", "2027-01-01"))
ok(edb.price("gemini-3.5-flash-lite", "2027-06-01") == [0.30, 2.50], "a model with no change keeps its price")
ok(edb.price("some-unpriced-model", "2026-12-01") == [2.0, 12.0], "unpriced: the fallback")

# each call's cost is kept: December at the old price, January at the new one
dec = edb.record_usage("2026-12-20", "cloud", "gemini-3.5-flash", "ask", 1_000_000, 0)
jan = edb.record_usage("2027-01-05", "cloud", "gemini-3.5-flash", "ask", 1_000_000, 0)
ok(abs(dec - 0.75) < 1e-9 and abs(jan - 1.5) < 1e-9, "costs by day", (dec, jan))

# saving the price shown (the Settings page sends every row back) does not date it, so the change still applies
shown = edb.cloud_settings()["prices"]["gemini-3.5-flash"]
edb.update_cloud_settings({"prices": {"gemini-3.5-flash": shown}})
ok("gemini-3.5-flash" not in edb.cloud_settings()["price_from"], "an unchanged price is not dated")
ok(edb.price("gemini-3.5-flash", "2027-01-02") == [1.5, 7.5], "the change still applies")

# a new price saved before the change's day: the announced change still replaces it from its day
edb.update_cloud_settings({"prices": {"gemini-3.5-flash": [0.5, 3.0]}})
ok(edb.price("gemini-3.5-flash", "2026-12-31") == [0.5, 3.0], "the saved price applies before the change")
ok(edb.price("gemini-3.5-flash", "2027-01-02") == [1.5, 7.5], "the change replaces a price saved before it")

# a price saved on or after the change's day replaces the change
s = edb.cloud_settings()
s["price_from"]["gemini-3.5-flash"] = "2027-01-03"
ok(edb._price_on(s, "gemini-3.5-flash", "2027-02-01") == [0.5, 3.0], "a price saved after the change wins")

# recorded costs never change when a price changes
rows = {r["day"]: r["cost_usd"] for r in edb.usage_rows("2026-12-01")}
ok(abs(rows["2026-12-20"] - 0.75) < 1e-9, "December's cost kept", rows)

# the Settings payload: the price in effect today, plus the changes to show
s = edb.cloud_settings()
ok("price_changes" in s and s["price_changes"]["gemini-3.5-flash"][0][0] == "2027-01-01", "changes listed", s.get("price_changes"))
try:
    edb.update_cloud_settings({"price_changes": {}})
    ok(False, "price_changes is not editable")
except ValueError:
    ok(True, "price_changes is not editable")

print(f"check_price_dates: {checks} checks passed")
