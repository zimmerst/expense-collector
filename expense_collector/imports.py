from __future__ import annotations

import csv
import json
import logging
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Sequence
from urllib.parse import urlencode
from urllib.request import urlopen

from openpyxl import load_workbook
from tqdm import tqdm

from .models import (
    SOURCES,
    ImportErrorDetail,
    Transaction,
    normalize_text,
    parse_date,
    parse_decimal,
    format_decimal,
)

PAYMENT_DESCRIPTIONS = re.compile(
    r"^(?:betalning mottagen(?:, tack)?|inbetalning|payment received)$",
    re.IGNORECASE,
)
LOGGER = logging.getLogger(__name__)

EXCHANGE_TYPES = re.compile(
    r"(?:currency exchange|valutav(?:ä|a)xling|valutaomv(?:ä|a)xling|växlingstransaktion)",
    re.IGNORECASE,
)


class ExchangeRateService:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.cache: dict[str, Decimal] = {}

    def to_sek(self, amount: Decimal, currency: str) -> Decimal:
        currency = currency.strip().upper()
        if currency in ("", "SEK"):
            return amount
        if not self.enabled:
            raise ImportErrorDetail(
                f"{currency} requires a current exchange rate; run without --offline or provide a SEK amount."
            )
        if currency not in self.cache:
            query = urlencode({"from": currency, "to": "SEK"})
            url = f"https://api.frankfurter.app/latest?{query}"
            try:
                with urlopen(url, timeout=10) as response:
                    payload = json.load(response)
                self.cache[currency] = Decimal(str(payload["rates"]["SEK"]))
            except Exception as exc:
                raise ImportErrorDetail(f"Could not retrieve the current {currency}/SEK rate: {exc}") from exc
        return (amount * self.cache[currency]).quantize(Decimal("0.01"))


def read_rows(path: Path) -> list[tuple[object, ...]]:
    suffix = path.suffix.casefold()
    LOGGER.debug("Reading input rows from %s", path)
    if suffix in (".xlsx", ".xlsm"):
        workbook = load_workbook(path, data_only=True, read_only=True)
        rows: list[tuple[object, ...]] = []
        for sheet in tqdm(workbook.worksheets, disable=None, desc=f"Reading {path.name}", unit="sheet"):
            rows.extend(tuple(row) for row in tqdm(sheet.iter_rows(values_only=True), disable=None, desc=sheet.title, unit="row"))
        LOGGER.debug("Read %d rows from %d worksheets in %s", len(rows), len(workbook.worksheets), path)
        return rows
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            sample = handle.read(8192)
            handle.seek(0)
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
            rows = [tuple(row) for row in tqdm(csv.reader(handle, dialect), disable=None, desc=f"Reading {path.name}", unit="row")]
            LOGGER.debug("Read %d CSV rows from %s", len(rows), path)
            return rows
    raise ImportErrorDetail(f"Unsupported input format {path.suffix!r}; use .xlsx, .xlsm, or .csv")


def import_learning_rows(path: str | Path) -> list[Transaction]:
    input_path = Path(path).expanduser().resolve()
    if not input_path.is_file():
        raise ImportErrorDetail(f"Training data does not exist: {input_path}")
    rows = read_rows(input_path)
    headers: dict[str, int] | None = None
    learned: list[Transaction] = []
    for row in tqdm(rows, disable=None, desc="Parsing training rows", unit="row"):
        row_headers = _headers(row)
        if {"beskrivning", "grupp"} <= row_headers.keys():
            headers = row_headers
            continue
        if headers is None:
            continue
        description = str(_value(row, headers, "beskrivning") or "").strip()
        group = str(_value(row, headers, "grupp") or "").strip()
        if not description or not group:
            continue
        raw_date = _value(row, headers, "datum")
        try:
            transaction_date = parse_date(raw_date, "TRAINING")
        except ValueError:
            transaction_date = date.min
        amount = parse_decimal(_value(row, headers, "belopp")) or Decimal("0")
        learned.append(
            Transaction(
                date=transaction_date,
                description=" ".join(description.split()),
                amount_sek=amount.quantize(Decimal("0.01")),
                source="LEARNING",
                original_currency=str(_value(row, headers, "valuta") or "SEK").strip().upper(),
                included=True,
                group=group,
                comment=str(_value(row, headers, "kommentar") or "").strip(),
                split=normalize_text(_value(row, headers, "split")) in {"ja", "yes", "true", "1"},
                owner=str(_value(row, headers, "owner") or "").strip(),
                status=str(_value(row, headers, "status") or "klar").strip(),
                manually_classified=True,
            )
        )
    if headers is None:
        raise ImportErrorDetail(
            f"No learning header containing 'Beskrivning' and 'Grupp' was found in {input_path.name}"
        )
    return learned


def _headers(row: Sequence[object]) -> dict[str, int]:
    return {
        normalize_text(value).replace(" ", "_"): index
        for index, value in enumerate(row)
        if value not in (None, "")
    }


def _value(row: Sequence[object], headers: dict[str, int], *names: str) -> object:
    for name in names:
        index = headers.get(name)
        if index is not None and index < len(row):
            return row[index]
    return None


def import_transactions(
    path: str | Path,
    source: str,
    exchange_rates: ExchangeRateService | None = None,
) -> list[Transaction]:
    input_path = Path(path).expanduser().resolve()
    source = source.upper()
    if source not in SOURCES:
        raise ImportErrorDetail(f"Unknown source {source!r}; choose one of {', '.join(SOURCES)}")
    if not input_path.is_file():
        raise ImportErrorDetail(f"Input file does not exist: {input_path}")

    exchange_rates = exchange_rates or ExchangeRateService()
    rows = read_rows(input_path)
    transactions: list[Transaction] = []
    headers: dict[str, int] = {}
    header_count = 0

    for row in tqdm(rows, disable=None, desc=f"Parsing {source} rows", unit="row"):
        row_headers = _headers(row)
        if source == "AMEX" and {"datum", "beskrivning", "belopp"} <= row_headers.keys():
            headers = row_headers
            header_count += 1
            continue
        if source == "MC" and {"datum", "specifikation", "belopp"} <= row_headers.keys():
            headers = row_headers
            header_count += 1
            continue
        if source == "VISA" and {"transactiondate", "text", "amount"} <= row_headers.keys():
            headers = row_headers
            header_count += 1
            continue
        if not headers:
            continue
        try:
            transaction = _parse_row(row, headers, source, exchange_rates)
        except (ValueError, ImportErrorDetail):
            continue
        if transaction is not None:
            transactions.append(transaction)

    if not header_count:
        raise ImportErrorDetail(f"No recognized {source} header row was found in {input_path.name}")
    return deduplicate(transactions)


def _parse_row(
    row: Sequence[object],
    headers: dict[str, int],
    source: str,
    exchange_rates: ExchangeRateService,
) -> Transaction | None:
    if source == "AMEX":
        raw_date = _value(row, headers, "datum")
        description = str(_value(row, headers, "beskrivning") or "").strip()
        amount = parse_decimal(_value(row, headers, "belopp"))
        reference = str(_value(row, headers, "referens") or "").strip()
        cardholder = str(_value(row, headers, "kortmedlem") or "").strip()
        currency = "SEK"
        original_amount = amount
        activity_type = ""
    elif source == "MC":
        raw_date = _value(row, headers, "datum")
        description = str(_value(row, headers, "specifikation") or "").strip()
        amount = parse_decimal(_value(row, headers, "belopp"))
        currency = str(_value(row, headers, "valuta") or "SEK").strip().upper()
        original_amount = parse_decimal(_value(row, headers, "utl._belopp", "utl_belopp"))
        reference = ""
        cardholder = ""
        activity_type = ""
    else:
        raw_date = _value(row, headers, "transactiondate")
        description = str(_value(row, headers, "text") or "").strip()
        amount = parse_decimal(_value(row, headers, "amount"))
        currency = str(_value(row, headers, "currency") or "SEK").strip().upper()
        original_amount = parse_decimal(_value(row, headers, "currency_amount", "currencyamount"))
        reference = ""
        cardholder = ""
        activity_type = str(_value(row, headers, "type") or "").strip()

    transaction_date = parse_date(raw_date, source)
    if not description or amount is None:
        raise ValueError("incomplete transaction")
    if PAYMENT_DESCRIPTIONS.match(description) or PAYMENT_DESCRIPTIONS.match(activity_type):
        return None
    if EXCHANGE_TYPES.search(activity_type) or normalize_text(activity_type) in {"betalning", "inbetalning"}:
        return None

    normalized_amount = -amount if source == "VISA" else amount
    if source == "MC" and currency != "SEK" and amount == 0 and original_amount is not None:
        normalized_amount = exchange_rates.to_sek(abs(original_amount), currency)
    if normalized_amount == 0:
        return None

    return Transaction(
        date=transaction_date,
        description=" ".join(description.split()),
        amount_sek=normalized_amount.quantize(Decimal("0.01")),
        source=source,
        original_currency=currency,
        original_amount=original_amount,
        reference=reference,
        cardholder=cardholder,
    )


def deduplicate(transactions: Iterable[Transaction]) -> list[Transaction]:
    unique: dict[str, Transaction] = {}
    for transaction in transactions:
        unique.setdefault(transaction.fingerprint(), transaction)
    return sorted(unique.values(), key=lambda item: (item.date, item.description), reverse=True)
