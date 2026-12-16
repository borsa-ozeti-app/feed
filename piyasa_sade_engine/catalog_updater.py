"""Automated BIST Company Catalog Updater (OTA).

Fetches all live BIST stocks from TradingView Turkey scanner, merges any new
IPOs / newly listed symbols into `data/bist_companies_v1.json`, computes the
exact SHA-256 `contentHash` required by Flutter's `BistCatalog.fromJson`, and
atomically writes `output/bist_catalog.json` for GitHub Pages / jsDelivr CDN.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent
DATA_CATALOG_PATH = ENGINE_DIR / "data" / "bist_companies_v1.json"
OUTPUT_CATALOG_PATH = ENGINE_DIR / "output" / "bist_catalog.json"

TV_TURKEY_SCAN_URL = "https://scanner.tradingview.com/turkey/scan"
SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,12}$")
TR_TRANS = str.maketrans("çğıöşüÇĞİÖŞÜİ", "cgiosuCGIOSUI")


def normalize_tr(text: str) -> str:
    lowered = text.translate(TR_TRANS).lower()
    return re.sub(r"[^a-z0-9]+", " ", lowered).strip()


def compute_content_hash(companies: list[dict[str, Any]]) -> str:
    compact = json.dumps(
        companies, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(compact).hexdigest()


def fetch_tradingview_bist_rows(timeout: int = 20) -> list[dict[str, Any]]:
    payload = json.dumps(
        {"columns": ["name", "description", "type"], "range": [0, 1200]}
    ).encode("utf-8")
    req = urllib.request.Request(
        TV_TURKEY_SCAN_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 PiyasaSadeCatalogBot/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return raw.get("data", [])


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def update_catalog(
    data_path: Path = DATA_CATALOG_PATH,
    output_path: Path = OUTPUT_CATALOG_PATH,
) -> dict[str, Any]:
    with open(data_path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    existing: dict[str, dict[str, Any]] = {
        c["symbol"].strip().upper(): c for c in doc.get("companies", [])
    }
    added: list[str] = []

    try:
        rows = fetch_tradingview_bist_rows()
    except Exception as exc:
        print(f"[catalog_updater] TradingView fetch warning: {exc}")
        rows = []

    for row in rows:
        cols = row.get("d") or []
        if len(cols) < 2:
            continue
        sym = str(cols[0] or "").strip().upper()
        desc = str(cols[1] or sym).strip()
        if not SYMBOL_RE.match(sym):
            continue
        if sym not in existing:
            existing[sym] = {
                "symbol": sym,
                "companyName": desc.upper(),
                "normalizedName": normalize_tr(desc) or sym.lower(),
                "city": None,
                "sector": None,
                "dataSymbol": f"{sym}.IS",
            }
            added.append(sym)

    companies = [existing[k] for k in sorted(existing.keys())]
    if len(companies) < 200:
        raise RuntimeError(f"Refusing to publish tiny catalog ({len(companies)})")

    new_hash = compute_content_hash(companies)
    old_hash = str(doc.get("contentHash") or "")
    if new_hash == old_hash and not added and output_path.exists():
        print(
            f"[catalog_updater] No changes ({len(companies)} companies, "
            f"hash={new_hash[:12]}) — skipped write."
        )
        return doc

    now_utc = datetime.now(timezone.utc)
    doc["schemaVersion"] = 1
    doc["sourceUrl"] = "https://kap.org.tr/tr/bist-sirketler"
    doc["catalogVersion"] = now_utc.strftime("%Y-%m-%d")
    doc["fetchedAtUtc"] = now_utc.isoformat().replace("+00:00", "Z")
    doc["companyCount"] = len(companies)
    doc["contentHash"] = new_hash
    doc["companies"] = companies

    atomic_write_json(data_path, doc)
    atomic_write_json(output_path, doc)
    print(
        f"[catalog_updater] OK: {len(companies)} companies "
        f"(+{len(added)} new: {sorted(added)[:10]}), hash={doc['contentHash'][:12]}"
    )
    return doc


if __name__ == "__main__":
    update_catalog()
