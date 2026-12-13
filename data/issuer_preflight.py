"""Read issuer originals for historical review only. This module never approves evidence."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import html
from io import BytesIO
import json
from pathlib import Path
import re
from typing import Iterable, Mapping
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from data.models import CorporateAction, ProviderPayload
from data.payment_evidence import entitlement_hash


# Scope of the audited package. Bind each symbol to the issuer's published identifier
# rather than accepting an arbitrary file renamed to match a ticker.
ISHARES = {
    "EEM": ("239637", "464287234"), "EFA": ("239623", "464287465"),
    "HYG": ("239565", "464288513"), "IEF": ("239456", "464287440"),
    "IWM": ("239710", "464287655"), "LQD": ("239566", "464287242"),
    "SHY": ("239452", "464287457"), "TIP": ("239467", "464287176"),
    "TLT": ("239454", "464287432"),
}
SSGA = {
    "BIL": "78468R663", "MDY": "78467Y107", "SPY": "78462F103", "XLB": "81369Y100",
    "XLE": "81369Y506", "XLF": "81369Y605", "XLI": "81369Y704", "XLK": "81369Y803",
    "XLP": "81369Y308", "XLRE": "81369Y860", "XLU": "81369Y886", "XLV": "81369Y209",
    "XLY": "81369Y407",
}
SSGA_BOOK = "spdr-etf-historical-distributions.xlsx"
SSGA_URL = "https://www.ssga.com/library-content/products/fund-data/etfs/us/" + SSGA_BOOK
XLF_NON_CASH = ("XLF", "2016-09-19")
BIL_CONFLICT = ("BIL", "2022-03-01")


@dataclass(frozen=True)
class Distribution:
    ticker: str
    ex_date: str
    record_date: str
    payable_date: str
    amount: Decimal
    source: str
    cusip: str
    locator: str
    document: str
    sha256: str
    received_utc: str


def _verified_bytes(path: Path, meta: dict, received: str) -> bytes:
    content = path.read_bytes()
    if (meta["http_status"] != 200 or len(content) != meta.get("size", meta.get("bytes"))
            or sha256(content).hexdigest() != meta["sha256"]):
        raise ValueError(f"Invalid document status, size or digest for {path.name}.")
    timestamp = datetime.fromisoformat(received)
    if timestamp.tzinfo is None or timestamp > datetime.now(timezone.utc):
        raise ValueError(f"Invalid observation time on {path.name}.")
    return content


def _amount(text: str) -> Decimal:
    try:
        number = Decimal(text.strip().replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError("Invalid distribution amount.") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("Expected nonnegative, finite distribution amount.")
    return number


def _ishares_date(value: str) -> str:
    # Do not depend on the Windows process locale for English month names.
    month, day, year = value.replace(",", "").split()
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return date(int(year), months.index(month) + 1, int(day)).isoformat()


def read_ishares(directory: Path) -> list[Distribution]:
    result = []
    seen = set()
    for meta in json.loads((directory / "manifest.json").read_text(encoding="utf-8")):
        name = meta["name"]
        ticker = Path(name).stem
        if ticker not in ISHARES:
            continue
        product_id, cusip = ISHARES[ticker]
        expected = f"https://www.ishares.com/us/products/{product_id}/{ticker}"
        if (ticker in seen or name != ticker + ".html" or
                meta["url"] != expected or meta["final_url"] != expected):
            raise ValueError(f"Duplicate or mismatched iShares source identity for {ticker}.")
        seen.add(ticker)
        content = _verified_bytes(directory / name, meta, meta["received"]).decode("utf-8")
        title = re.search(r"<title[^>]*>(.*?)</title>", content, re.DOTALL)
        identifiers = set(re.findall(r'"cusip":\s*\{.{0,120}?"formattedValue":\s*"([A-Z0-9]+)"',
                                     html.unescape(content)))
        if (not title or html.unescape(title.group(1)).strip() != meta["title"]
                or ticker not in meta["title"].split(" | ") or identifiers != {cusip}):
            raise ValueError(f"iShares document does not identify {ticker}/{cusip}.")
        tables = []
        for tag in re.findall('componentprops="([^"]*)"', content):
            if "totalDistribution" in tag and "payableDate" in tag:
                component = json.loads(html.unescape(tag))
                if "containersByNameMap" in component:
                    tables.append(component["containersByNameMap"]["distributions"]
                                  ["subContainersByNameMap"]["table"]["dataPointsByNameMap"])
        if len(tables) != 1:
            raise ValueError(f"Expected exactly one distribution table for {ticker}.")
        columns = [tables[0][field]["formattedValue"] for field in
                   ("exDate", "recordDate", "payableDate", "totalDistribution")]
        for index, (ex, record, payable, amount) in enumerate(zip(*columns, strict=True)):
            result.append(Distribution(ticker, _ishares_date(ex), _ishares_date(record),
                                       _ishares_date(payable), _amount(amount), "iShares", cusip,
                                       f"PerformanceV3/distributions/table index {index}",
                                       expected, meta["sha256"], meta["received"]))
    return result


def _ssga_rows(content: bytes):
    """Read the fixed issuer sheet layout without executing formulas or macros."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(BytesIO(content)) as source:
        sheets = ET.fromstring(source.read("xl/workbook.xml")).findall(".//m:sheet", ns)
        if len(sheets) != 1 or sheets[0].get("name") != "dividend":
            raise ValueError("Unexpected State Street workbook layout.")
        strings = ["".join(item.itertext()) for item in
                   ET.fromstring(source.read("xl/sharedStrings.xml")).findall("m:si", ns)]
        sheet = ET.fromstring(source.read("xl/worksheets/sheet1.xml"))
        for row in sheet.findall(".//m:sheetData/m:row", ns):
            fields = {}
            for cell in row.findall("m:c", ns):
                if cell.find("m:f", ns) is not None:
                    raise ValueError("Issuer workbook formulas require separate review.")
                value = cell.findtext("m:v", "", ns)
                if cell.get("t") == "s":
                    value = strings[int(value)]
                key = cell.attrib["r"].rstrip("0123456789")
                if key in fields:
                    raise ValueError(f"Duplicate workbook cell {cell.attrib['r']}.")
                fields[key] = value.strip()
            yield int(row.attrib["r"]), fields


def read_ssga(directory: Path) -> list[Distribution]:
    records = json.loads((directory / "retrieval_manifest.json").read_text(encoding="utf-8"))
    matches = [r for r in records if r["source_uri"].endswith("/" + SSGA_BOOK)]
    if len(matches) != 1:
        raise ValueError("Expected exactly one State Street workbook manifest.")
    meta = matches[0]
    content = _verified_bytes(directory / SSGA_BOOK, meta, meta["received_at"])
    if meta["source_uri"] != SSGA_URL:
        raise ValueError("Unrecognized State Street publication URL.")
    rows = _ssga_rows(content)
    header = next(rows, None)
    if not header or [header[1].get(c) for c in "BCDEFGHI"] != [
            "TICKER", "CUSIP", "EX-DATE", "RECORD DATE", "PAYABLE DATE", "DIVIDEND ($)",
            "SHORT TERM CAPITAL GAIN ($)", "LONG TERM CAPITAL GAIN ($)"]:
        raise ValueError("State Street distribution fields changed.")
    result = []
    for index, row in rows:
        ticker = row.get("B")
        if ticker not in SSGA:
            continue
        if row["C"] != SSGA[ticker]:
            raise ValueError(f"Unexpected CUSIP for {ticker} at row {index}.")
        components = [_amount(row[k]) for k in "GHI" if row.get(k, "") not in ("", "-", "--")]
        if not components:
            raise ValueError(f"Missing distribution components at row {index}.")
        ex, record, payable = [datetime.strptime(row[k], "%m/%d/%Y").date().isoformat() for k in "DEF"]
        result.append(Distribution(ticker, ex, record, payable, sum(components), "SSGA", row["C"],
                                   f"dividend!B{index}:I{index}", SSGA_URL, meta["sha256"], meta["received_at"]))
    return result


def _compare(matches: list[Distribution], primary: CorporateAction | None) -> str:
    if not matches:
        return "NO_MATCH"
    if len(matches) != 1:
        return "MULTIPLE_ROWS"
    item = matches[0]
    if not item.ex_date <= item.record_date <= item.payable_date:
        return "DATE_ORDER"
    if primary is None:
        return "PRIMARY_ABSENT"
    if item.amount != Decimal(str(primary.cash_amount)) or item.amount <= 0:
        return "AMOUNT_OR_BASIS"
    return "EXACT_AMOUNT_AND_DATE_ORDER"


def review_rows(sources: Mapping[str, ProviderPayload], documents: Iterable[Distribution], *,
                issues: Iterable[dict], existing: Mapping[str, dict]) -> list[dict]:
    quotes = defaultdict(dict)
    for role in ("primary", "secondary"):
        for raw in sources[role].actions:
            action = raw.normalized()
            key = (action.ticker, str(action.ex_date.date()))
            if action.status != "active" or action.action_type != "dividend" or key == XLF_NON_CASH:
                continue
            if role in quotes[key]:
                raise ValueError(f"Duplicate active dividend for {role} {action.action_key}.")
            quotes[key][role] = action
    events = defaultdict(list)
    for item in documents:
        events[item.ticker, item.ex_date].append(item)
    blocking = {}
    for issue in issues:
        if (issue["severity"] == "BLOCK" and issue["code"].startswith("CORPORATE_ACTION")
                and issue["context"].get("action_type") == "dividend"):
            key = (issue["ticker"], issue["session"])
            if key in blocking:
                raise ValueError(f"Duplicate QA issue for {key}.")
            blocking[key] = issue
    output = []
    for key, pair in sorted(quotes.items()):
        ticker, day = key
        primary, secondary = pair.get("primary"), pair.get("secondary")
        event_key = f"{ticker}|{day}|dividend"
        revision = entitlement_hash(primary) if primary else ""
        prior = existing.get(event_key)
        matches = events[key]
        comparison = _compare(matches, primary)
        issue = blocking.get(key, {})
        reason = "" if comparison == "EXACT_AMOUNT_AND_DATE_ORDER" else comparison
        if prior:
            reason = ("EXISTING_EVIDENCE_REVIEW" if prior["entitlement_hash"] == revision
                      else "ENTITLEMENT_REVISION_CHANGED")
        if key == BIL_CONFLICT:
            # A date cannot resolve two positive vendor quotes vs a zero issuer amount.
            reason = "BIL_ENTITLEMENT_UNRESOLVED"
        row = dict(ticker=ticker, ex_date=day, event_key=event_key,
                   primary=primary.cash_amount if primary else "",
                   secondary=secondary.cash_amount if secondary else "",
                   primary_revision=primary.revision_hash if primary else "",
                   secondary_revision=secondary.revision_hash if secondary else "",
                   entitlement_hash=revision, rows=len(matches),
                   source="", cusip="", record_date="", payable_date="", published_amount="",
                   locator="", document="", sha256="", received_utc="",
                   comparison=comparison, block_reason=reason, issue=issue.get("code", ""),
                   issue_fingerprint=issue.get("fingerprint", ""),
                   existing_id=prior["id"] if prior else "", existing_status=prior["status"] if prior else "",
                   review="PENDING_HUMAN_REVIEW", imported=False)
        if len(matches) == 1:
            item = matches[0]
            row.update(source=item.source, cusip=item.cusip, record_date=item.record_date,
                       payable_date=item.payable_date, published_amount=item.amount, locator=item.locator,
                       document=item.document, sha256=item.sha256, received_utc=item.received_utc)
        output.append(row)
    return output


def queues(rows: list[dict]) -> dict[str, list[dict]]:
    validation = [r for r in rows if r["ticker"] != "XLRE" and "2021-04-01" <= r["ex_date"] <= "2026-09-30"]
    gaps = sorted((r for r in validation if r["block_reason"]), key=lambda r: (r["ex_date"], r["ticker"]))
    priority = [r for r in rows if r["ex_date"] >= "2018-01-01" and r["ticker"] != "XLRE"
                and (r["issue"] or (r["ticker"], r["ex_date"]) == BIL_CONFLICT)]
    priority.sort(key=lambda r: ((r["ticker"], r["ex_date"]) != BIL_CONFLICT, r["ex_date"], r["ticker"]))
    return {"all_events": rows, "priority": priority, "validation_gaps": gaps,
            "first_fold": [r for r in gaps if r["ex_date"] <= "2022-03-31"]}
