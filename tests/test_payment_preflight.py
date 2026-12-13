from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import csv
import html
import json
from zipfile import ZipFile

import pandas as pd
import pytest

from config.settings import Config
from data.issuer_preflight import Distribution, SSGA_BOOK, SSGA_URL, read_ishares, read_ssga, review_rows, queues
from data.models import CorporateAction, DataQualityReport, DataQualityStatus, RAW_DATA_HASH_MODEL_VERSION, ProviderPayload
from data.payment_evidence import entitlement_hash
from data.quality import build_input_contract, input_contract_hash, raw_market_data_hash
from scripts.preflight_payment_evidence import check_candidates, check_window_issues, preflight, write_report
from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshot_actions


def action(ticker="BIL", date="2022-03-01", cash=.0215):
    return CorporateAction(ticker, pd.Timestamp(date), "dividend", cash_amount=cash, source="tiingo")


def publication(ticker="BIL", date="2022-03-01", amount="0.000000"):
    return Distribution(ticker, date, "2022-03-02", "2022-03-07", Decimal(amount), "SSGA",
                        "78468R663", "dividend!B59:I59", "https://www.ssga.com/source.xlsx",
                        "0"*64, "2026-11-12T00:00:00+00:00")


def sources(*items):
    return {"primary": ProviderPayload({}, items, {}, "tiingo"),
            "secondary": ProviderPayload({}, (), {}, "yahoo")}


def test_no_approval_and_no_zero_dividend_even_if_quote_qa_was_clean():
    bill = action()
    xlf = action("XLF", "2016-09-19", 4.44014886)
    data = sources(bill, xlf, action("QQQ", "2021-05-11"))
    data["secondary"] = ProviderPayload({}, (replace(bill, cash_amount=.022, source="yahoo"),), {}, "yahoo")
    rows = review_rows(data, [publication()], issues=[], existing={})
    assert len(rows) == 2
    first = rows[0]
    assert first["entitlement_hash"] == entitlement_hash(bill)
    assert first["comparison"] == "AMOUNT_OR_BASIS"
    assert first["block_reason"] == "BIL_ENTITLEMENT_UNRESOLVED"
    assert all(row["review"] == "PENDING_HUMAN_REVIEW" and not row["imported"] for row in rows)
    assert [len(queues(rows)[key]) for key in ["priority", "first_fold", "validation_gaps"]] == [1, 2, 2]


def test_exact_candidate_keeps_existing_revisions_and_qa_visible():
    spy = action("SPY", cash=.031)
    doc = replace(publication("SPY", amount=".031000"), cusip="78462F103")
    issue = dict(ticker="SPY", session="2022-03-01", severity="BLOCK", code="CORPORATE_ACTION_MISMATCH",
                 context={"action_type": "dividend"}, fingerprint="c" * 64)
    rows = review_rows(sources(spy), [doc], issues=[issue], existing={})
    assert rows[0]["comparison"] == "EXACT_AMOUNT_AND_DATE_ORDER"
    assert len(queues(rows)["priority"]) == 1
    assert rows[0]["issue_fingerprint"] == "c"*64
    prior = {spy.action_key: dict(id=7, entitlement_hash="f"*64, status="CONFIRMED")}
    changed = review_rows(sources(spy), [doc], issues=[issue], existing=prior)[0]
    assert changed["block_reason"] == "ENTITLEMENT_REVISION_CHANGED"
    assert changed["existing_id"] == 7
    manifest = {"windows": [{"start": "2018-01-01", "events": [
        ["SPY", "2022-03-01", "CORPORATE_ACTION_MISMATCH", "c" * 64]]}]}
    check_window_issues(manifest, rows)
    manifest["windows"][0]["events"][0][3] = "d" * 64
    with pytest.raises(ValueError, match="fingerprints"):
        check_window_issues(manifest, rows)


def test_duplicate_actions_rejected_and_issuer_disagreement_not_resolved_by_ordering():
    with pytest.raises(ValueError, match="Duplicate"):
        review_rows(sources(action(), action()), [], issues=[], existing={})
    spy = action("SPY")
    doc = publication("SPY")
    rows = review_rows(sources(spy), [doc, doc], issues=[], existing={})
    assert rows[0]["comparison"] == "MULTIPLE_ROWS"
    rows = review_rows(sources(spy), [replace(doc, payable_date="2022-03-01")], issues=[], existing={})
    assert rows[0]["comparison"] == "DATE_ORDER"


@pytest.mark.parametrize("change", ["sha256", "ticker", "date", "cusip", "duplicate", "valid"])
def test_ishares_original_is_authority(tmp_path, change):
    fields = dict(exDate="Mar 01, 2022", recordDate="Mar 02, 2022", payableDate="Mar 07, 2022",
                  totalDistribution="0.321000")
    if change == "date":
        fields["exDate"] = "Mar 31, 202X"
    values = {key: {"formattedValue": [v]} for key, v in fields.items()}
    distribution = {"subContainersByNameMap": {"table": {"dataPointsByNameMap": values}}}
    table = {"containersByNameMap": {"distributions": distribution}}
    title = "iShares | HYG"
    cusip = "464288513" if change != "cusip" else "000000000"
    data = f'<title>{title}</title><a componentprops="{html.escape(json.dumps(table))}"></a>'
    data += html.escape(json.dumps(dict(cusip=dict(formattedValue=cusip))))
    raw = data.encode()
    (tmp_path / "HYG.html").write_bytes(raw)
    url = "https://www.ishares.com/us/products/239565/" + ("IEF" if change == "ticker" else "HYG")
    record = dict(name="HYG.html", url=url, final_url=url, title=title, http_status=200, size=len(raw),
                  received="2024-11-12T00:00:00+00:00",
                  sha256="1" * 64 if change == "sha256" else sha256(raw).hexdigest())
    (tmp_path / "manifest.json").write_text(json.dumps([record] * (2 if change == "duplicate" else 1)))
    if change == "valid":
        result = read_ishares(tmp_path)
        assert len(result) == 1 and result[0].amount == Decimal("0.321")
        assert result[0].cusip == "464288513"
    else:
        with pytest.raises(ValueError):
            read_ishares(tmp_path)


def test_ssga_source_digest_before_extraction(tmp_path):
    name = "spdr-etf-historical-distributions.xlsx"
    (tmp_path/name).write_bytes(b"changed")
    (tmp_path/"retrieval_manifest.json").write_text(json.dumps([dict(
        source_uri="https://www.ssga.com/"+name, sha256="1"*64, bytes=7, http_status=200,
        received_at="2026-11-12T00:00:00+00:00")]))
    with pytest.raises(ValueError, match="digest"):
        read_ssga(tmp_path)


@pytest.mark.parametrize("changed", ["payable_date", "primary", "locator", "sha256", "imported",
                                      "snapshot", "duplicate", "missing", "none"])
def test_review_package_does_not_override_original_or_acquire_approval(tmp_path, changed):
    rows = review_rows(sources(action()), [publication()], issues=[], existing={})
    fields = ("ticker", "ex_date", "primary", "secondary", "rows", "source", "record_date",
              "payable_date", "published_amount", "locator", "document", "sha256", "received_utc",
              "comparison", "snapshot", "review", "imported")
    record = {key: rows[0].get(key, "8") for key in fields}
    if changed in fields:
        record[changed] = "different"
    path = tmp_path / "candidate_comparison.csv"
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        if changed != "missing":
            writer.writerow(record)
        if changed == "duplicate":
            writer.writerow(record)
    if changed != "none":
        with pytest.raises(ValueError):
            check_candidates(path, rows, 8)
        return
    check_candidates(path, rows, 8)
    directory = tmp_path / "out"
    summary = write_report(directory, rows, 8, "a"*64, {})
    assert summary["imported"] == 0 and summary["counts"]["first_fold"] == 1
    assert "BIL_ENTITLEMENT_UNRESOLVED" in (directory / "priority.csv").read_text()
    with pytest.raises(FileExistsError):
        write_report(directory, rows, 8, "a"*64, {})


def test_issuer_only_rebuilds_without_a_prior_candidate_file_but_rechecks_sources(tmp_path):
    database = tmp_path / "snapshot.db"
    engine = create_db_engine(f"sqlite:///{database.as_posix()}")
    create_all(engine)
    data = sources(action())
    data["secondary"] = replace(data["secondary"], actions=(replace(action(), source="yahoo", cash_amount=.022),))
    contract = build_input_contract(Config())
    raw_hash = raw_market_data_hash(data["primary"], data["secondary"])
    quality = DataQualityReport(DataQualityStatus.BLOCKED, "tiingo", "yahoo", "2022-03-01",
                                None, None, raw_data_hash=raw_hash, content_hash="a" * 64,
                                raw_hash_model=RAW_DATA_HASH_MODEL_VERSION,
                                input_contract_hash=input_contract_hash(contract))
    identifier = TrustedMarketDataRepository(engine=engine).create_snapshot(
        quality, as_of="2022-03-01T23:00:00+00:00", start_date=None, end_date=None,
        bars={}, actions=data["primary"].actions, source_by_ticker={}, input_contract=contract,
        secondary_payload=data["secondary"])

    issuer = tmp_path / "issuer"
    issuer.mkdir()
    (issuer / "manifest.json").write_text("[]")
    book = tmp_path / SSGA_BOOK
    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    values = [
        ["TICKER", "CUSIP", "EX-DATE", "RECORD DATE", "PAYABLE DATE", "DIVIDEND ($)",
         "SHORT TERM CAPITAL GAIN ($)", "LONG TERM CAPITAL GAIN ($)"],
        ["BIL", "78468R663", "03/01/2022", "03/02/2022", "03/07/2022", "0.000000"],
    ]
    rows = []
    for index, values_for_row in enumerate(values, 1):
        cells = "".join(f'<c r="{col}{index}"><v>{val}</v></c>' for col, val in zip("BCDEFGHI", values_for_row))
        rows.append(f'<row r="{index}">{cells}</row>')
    with ZipFile(book, "w") as workbook:
        workbook.writestr("xl/workbook.xml", f'<workbook xmlns="{namespace}"><sheet name="dividend"/></workbook>')
        workbook.writestr("xl/sharedStrings.xml", f'<sst xmlns="{namespace}"/>')
        workbook.writestr("xl/worksheets/sheet1.xml",
                          f'<worksheet xmlns="{namespace}"><sheetData>{"".join(rows)}</sheetData></worksheet>')
    (tmp_path / "retrieval_manifest.json").write_text(json.dumps([dict(
        source_uri=SSGA_URL, http_status=200, bytes=book.stat().st_size,
        sha256=sha256(book.read_bytes()).hexdigest(), received_at="2024-01-01T00:00:00+00:00")]))
    args = (database, identifier, tmp_path, tmp_path)
    with pytest.raises(FileNotFoundError):
        preflight(*args, tmp_path / "strict")
    summary = preflight(*args, tmp_path / "new", issuer_only=True)
    assert summary["issuer_only"] and summary["counts"]["priority"] == 1
    assert set(summary["input_sha256"]) == {"manifest.json", "retrieval_manifest.json"}
    assert action().revision_hash in (tmp_path / "new" / "priority.csv").read_text()
    with engine.begin() as connection:
        connection.execute(dataset_snapshot_actions.update().values(cash_amount=1.))
    engine.dispose()
    with pytest.raises(ValueError, match="hash"):
        preflight(*args, tmp_path / "changed", issuer_only=True)
