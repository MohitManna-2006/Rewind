#!/usr/bin/env python3
"""Build a small attributed Online Retail II fixture for the Rewind demo.

The fixture keeps invoice amounts, quantities, timestamps and cancellations.
Customer identifiers are excluded. Public retail rows are source transactions,
not seller payout records and not payout-failure evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

UCI_URL = "https://archive.ics.uci.edu/static/public/502/online+retail+ii.zip"
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
EXCEL_EPOCH = datetime(1899, 12, 30)
CITATION = (
    "Chen, D. (2012). Online Retail II [Dataset]. "
    "UCI Machine Learning Repository. https://doi.org/10.24432/C5CG6D"
)


def col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha())
    value = 0
    for ch in letters:
        value = value * 26 + (ord(ch.upper()) - 64)
    return value - 1


def load_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    strings: list[str] = []
    with archive.open("xl/sharedStrings.xml") as handle:
        for event, elem in ET.iterparse(handle, events=("end",)):
            if elem.tag == NS + "si":
                text = "".join(node.text or "" for node in elem.iter(NS + "t"))
                strings.append(text)
                elem.clear()
    return strings


def cell_value(cell: ET.Element, shared: list[str]):
    kind = cell.get("t")
    if kind == "s":
        node = cell.find(NS + "v")
        if node is None or node.text is None:
            return ""
        return shared[int(node.text)]
    if kind == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(NS + "t"))
    node = cell.find(NS + "v")
    if node is None or node.text is None:
        return None
    text = node.text
    try:
        if "." in text or "e" in text.lower():
            return float(text)
        return int(text)
    except ValueError:
        return text


def excel_datetime(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        stamp = EXCEL_EPOCH + timedelta(days=float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp.replace(microsecond=0).isoformat()


def pounds_to_cents(amount: float) -> int:
    return int(round(amount * 100))


def percentile(sorted_values: list[int], pct: float) -> int:
    if not sorted_values:
        return 0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return int(round(sorted_values[low] * (1 - weight) + sorted_values[high] * weight))


def download_xlsx(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    zip_path = dest.with_suffix(".zip")
    if not dest.exists():
        print("Downloading", UCI_URL)
        urllib.request.urlretrieve(UCI_URL, zip_path)
        with zipfile.ZipFile(zip_path) as archive:
            name = next(item for item in archive.namelist() if item.endswith(".xlsx"))
            dest.write_bytes(archive.read(name))
    return dest


def iter_rows(archive: zipfile.ZipFile, sheet: str, shared: list[str]):
    with archive.open(sheet) as handle:
        for event, elem in ET.iterparse(handle, events=("end",)):
            if elem.tag != NS + "row":
                continue
            values = [None] * 8
            for cell in elem.findall(NS + "c"):
                ref = cell.get("r") or ""
                idx = col_index(ref)
                if 0 <= idx < 8:
                    values[idx] = cell_value(cell, shared)
            elem.clear()
            yield values


def aggregate_invoices(xlsx_path: Path) -> dict:
    invoices: dict[str, dict] = {}
    line_count = 0
    skipped = 0
    with zipfile.ZipFile(xlsx_path) as archive:
        shared = load_shared_strings(archive)
        sheets = [name for name in archive.namelist() if name.startswith("xl/worksheets/sheet")]
        for sheet in sheets:
            header_seen = False
            for row in iter_rows(archive, sheet, shared):
                if not header_seen:
                    header_seen = True
                    continue
                invoice, stock, description, quantity, invoice_date, price, customer_id, country = row
                # Customer ID is read only to skip the column; it is never stored.
                del customer_id
                if invoice is None or quantity is None or price is None:
                    skipped += 1
                    continue
                invoice_id = str(invoice).strip()
                try:
                    qty = int(quantity)
                    unit = float(price)
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                line_count += 1
                record = invoices.get(invoice_id)
                if record is None:
                    record = {
                        "invoiceId": invoice_id,
                        "quantity": 0,
                        "amountCents": 0,
                        "timestamp": excel_datetime(invoice_date),
                        "cancelled": invoice_id.upper().startswith("C"),
                        "country": str(country or "Unknown"),
                        "lineCount": 0,
                    }
                    invoices[invoice_id] = record
                record["quantity"] += qty
                record["amountCents"] += pounds_to_cents(qty * unit)
                record["lineCount"] += 1
                if record["timestamp"] is None:
                    record["timestamp"] = excel_datetime(invoice_date)
    return {"invoices": invoices, "lineCount": line_count, "skipped": skipped}


def sample_invoices(invoices: dict[str, dict], limit: int) -> list[dict]:
    rows = list(invoices.values())
    cancelled = [row for row in rows if row["cancelled"]]
    live = [row for row in rows if not row["cancelled"] and row["amountCents"] > 0]
    live.sort(key=lambda row: (row["timestamp"] or "", row["invoiceId"]))
    cancelled.sort(key=lambda row: (row["timestamp"] or "", row["invoiceId"]))

    def take_stride(items: list[dict], count: int) -> list[dict]:
        if count <= 0 or not items:
            return []
        if len(items) <= count:
            return items[:]
        step = len(items) / count
        picked = []
        for i in range(count):
            picked.append(items[min(len(items) - 1, int(i * step))])
        return picked

    cancel_quota = min(len(cancelled), max(24, limit // 8))
    live_quota = max(0, limit - cancel_quota)
    sampled = take_stride(live, live_quota) + take_stride(cancelled, cancel_quota)
    sampled.sort(key=lambda row: (row["timestamp"] or "", row["invoiceId"]))
    return sampled


def build_fixture(aggregate: dict, sample_limit: int) -> dict:
    invoices = aggregate["invoices"]
    live = [row for row in invoices.values() if not row["cancelled"] and row["amountCents"] > 0]
    cancelled = [row for row in invoices.values() if row["cancelled"]]
    amounts = sorted(row["amountCents"] for row in live)
    quantities = sorted(abs(row["quantity"]) for row in live)
    hours = Counter()
    countries = Counter()
    for row in live:
        countries[row["country"]] += 1
        stamp = row["timestamp"]
        if stamp and "T" in stamp:
            hours[int(stamp.split("T")[1][:2])] += 1
    sample = sample_invoices(invoices, sample_limit)
    payload = {
        "schemaVersion": 1,
        "provenance": {
            "label": "Real retail source",
            "dataset": "UCI Online Retail II",
            "citation": CITATION,
            "license": "CC BY 4.0",
            "url": "https://archive.ics.uci.edu/dataset/502/online+retail+ii",
            "fieldsUsed": ["Invoice", "Quantity", "InvoiceDate", "Price", "Country"],
            "excludedFields": ["Customer ID", "CustomerID"],
            "note": (
                "These rows are real retail invoices from a UK gift-ware retailer. "
                "They are not seller payout records and they do not contain payout failures."
            ),
        },
        "coverage": {
            "invoiceCount": len(invoices),
            "completedInvoiceCount": len(live),
            "cancellationCount": len(cancelled),
            "lineCount": aggregate["lineCount"],
            "skippedLines": aggregate["skipped"],
        },
        "distributions": {
            "amountCents": {
                "min": amounts[0] if amounts else 0,
                "p10": percentile(amounts, 0.10),
                "p50": percentile(amounts, 0.50),
                "p90": percentile(amounts, 0.90),
                "max": amounts[-1] if amounts else 0,
            },
            "quantity": {
                "p50": percentile(quantities, 0.50),
                "p90": percentile(quantities, 0.90),
            },
            "cancellationRate": (len(cancelled) / len(invoices)) if invoices else 0,
            "hourHistogram": [hours.get(hour, 0) for hour in range(24)],
            "topCountries": countries.most_common(6),
        },
        "invoices": sample,
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload["fixtureSha256"] = hashlib.sha256(encoded).hexdigest()
    return payload


def write_outputs(fixture: dict, json_path: Path, js_path: Path) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(fixture, indent=2) + "\n", encoding="utf-8")
    js_path.write_text(
        "window.REWIND_RETAIL_FIXTURE = " + json.dumps(fixture, separators=(",", ":")) + ";\n",
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xlsx", type=Path, default=Path("/tmp/rewind-uci/online_retail_II.xlsx"))
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--sample", type=int, default=480)
    parser.add_argument("--json", type=Path, default=Path("data/retail-fixture.json"))
    parser.add_argument("--js", type=Path, default=Path("retail-fixture.js"))
    args = parser.parse_args()

    xlsx = args.xlsx
    if args.download or not xlsx.exists():
        xlsx = download_xlsx(xlsx)
    if not xlsx.exists():
        print("Missing workbook:", xlsx, file=sys.stderr)
        return 1

    print("Aggregating invoices from", xlsx)
    aggregate = aggregate_invoices(xlsx)
    fixture = build_fixture(aggregate, args.sample)
    write_outputs(fixture, args.json, args.js)
    print(
        "Wrote",
        args.json,
        "and",
        args.js,
        "with",
        len(fixture["invoices"]),
        "sampled invoices from",
        fixture["coverage"]["invoiceCount"],
        "source invoices.",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
