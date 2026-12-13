"""Free daily BTC history from the Coin Metrics community API (research-grade; licence CC BY-NC 4.0, so never commit
the data and don't use it commercially). Used by Strategy M v2's risk score; trading still uses the venue's INR bars.

Free metrics used: PriceUSD, CapMrktCurUSD, CapMVRVCur (market cap / realized cap), IssTotUSD (miner issuance in USD,
for the Puell multiple), SplyCur. Realized cap and fees are paid-only; realized cap is recovered as CapMrktCurUSD /
CapMVRVCur.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
METRICS = ("PriceUSD", "CapMrktCurUSD", "CapMVRVCur", "IssTotUSD", "SplyCur")
FIELDS = ("date",) + METRICS


def fetch(asset: str, out_dir: Path, start: str = "2010-01-01") -> dict:
    q = {"assets": asset, "metrics": ",".join(METRICS), "frequency": "1d", "start_time": start, "page_size": "10000"}
    url = f"{BASE}?{urllib.parse.urlencode(q)}"
    rows: list[dict] = []
    while url:
        req = urllib.request.Request(url, headers={"User-Agent": "quant-research/1.0"})
        with urllib.request.urlopen(req, timeout=120) as r:
            page = json.load(r)
        for d in page.get("data", []):
            row = {"date": str(d["time"])[:10]}
            for m in METRICS:
                v = d.get(m)
                row[m] = "" if v in (None, "") else repr(float(v))  # numbers only; anything else fails here
            dt.date.fromisoformat(row["date"])
            rows.append(row)
        url = page.get("next_page_url")
    rows.sort(key=lambda r: r["date"])
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{asset.upper()}_coinmetrics.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    entry = {"asset": asset, "source": BASE, "metrics": list(METRICS), "rows": len(rows),
             "first": rows[0]["date"] if rows else None, "last": rows[-1]["date"] if rows else None,
             "fetched": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    log_path = out_dir / "_fetch_log.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    log.append(entry)
    log_path.write_text(json.dumps(log, indent=1), encoding="utf-8")
    return entry


def load(path: Path) -> dict[dt.date, dict[str, float]]:
    """date -> {metric: value}; missing values are left out."""
    out: dict[dt.date, dict[str, float]] = {}
    with path.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out[dt.date.fromisoformat(r["date"])] = {m: float(r[m]) for m in METRICS if r.get(m)}
    return out
