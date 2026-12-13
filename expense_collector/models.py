from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable

SOURCES = ("AMEX", "MC", "VISA")
EXPORT_COLUMNS = (
    "Datum",
    "Beskrivning",
    "Valuta",
    "Belopp",
    "Grupp",
    "Kommentar",
    "split",
    "Owner",
    "Status",
)
DEFAULT_STATE_PATH = Path.home() / ".expense-collector" / "model.json"


class ImportErrorDetail(ValueError):
    pass


@dataclass
class AnalysisTotal:
    count: int = 0
    included_count: int = 0
    excluded_count: int = 0
    amount: Decimal = Decimal("0")
    included_amount: Decimal = Decimal("0")
    excluded_amount: Decimal = Decimal("0")

    def add(self, transaction: "Transaction") -> None:
        self.count += 1
        self.amount += transaction.amount_sek
        if transaction.included:
            self.included_count += 1
            self.included_amount += transaction.amount_sek
        else:
            self.excluded_count += 1
            self.excluded_amount += transaction.amount_sek


@dataclass
class TransactionAnalysis:
    overall: AnalysisTotal
    by_source: dict[str, AnalysisTotal]
    by_group: dict[str, AnalysisTotal]
    by_source_group: dict[tuple[str, str], AnalysisTotal]
    group_rollups: dict[str, AnalysisTotal]


@dataclass
class Transaction:
    date: date
    description: str
    amount_sek: Decimal
    source: str
    original_currency: str = "SEK"
    original_amount: Decimal | None = None
    reference: str = ""
    cardholder: str = ""
    included: bool = True
    group: str = ""
    comment: str = ""
    split: bool = False
    owner: str = ""
    status: str = "ny"
    suggestion: str = ""
    manually_classified: bool = False
    learn_pending: bool = False
    persisted_fingerprint: str = ""

    def fingerprint(self) -> str:
        raw = "|".join(
            (
                self.source,
                self.date.isoformat(),
                normalize_text(self.description),
                format_decimal(self.amount_sek),
                self.reference,
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def export_row(self) -> dict[str, object]:
        return {
            "Datum": self.date.isoformat(),
            "Beskrivning": self.description,
            "Valuta": "SEK",
            "Belopp": format_decimal(self.amount_sek),
            "Grupp": self.group,
            "Kommentar": self.comment,
            "split": "ja" if self.split else "nej",
            "Owner": self.owner,
            "Status": self.status,
        }


def analyze_transactions(
    transactions: Iterable[Transaction],
    groups: Iterable[dict[str, object]] = (),
) -> TransactionAnalysis:
    group_rows = list(groups)
    group_by_id = {int(group["id"]): group for group in group_rows if group.get("id") is not None}
    ancestors: dict[str, list[str]] = {}
    for group in group_rows:
        name = str(group["name"])
        path = [name]
        parent_id = group.get("parent_id")
        seen: set[int] = set()
        while parent_id is not None and int(parent_id) not in seen:
            seen.add(int(parent_id))
            parent = group_by_id.get(int(parent_id))
            if parent is None:
                break
            path.insert(0, str(parent["name"]))
            parent_id = parent.get("parent_id")
        ancestors[name.casefold()] = path

    overall = AnalysisTotal()
    by_source: defaultdict[str, AnalysisTotal] = defaultdict(AnalysisTotal)
    by_group: defaultdict[str, AnalysisTotal] = defaultdict(AnalysisTotal)
    by_source_group: defaultdict[tuple[str, str], AnalysisTotal] = defaultdict(AnalysisTotal)
    group_rollups: defaultdict[str, AnalysisTotal] = defaultdict(AnalysisTotal)
    for transaction in transactions:
        group_name = transaction.group or "Ungruppiert"
        overall.add(transaction)
        by_source[transaction.source].add(transaction)
        by_group[group_name].add(transaction)
        by_source_group[(transaction.source, group_name)].add(transaction)
        path = ancestors.get(group_name.casefold(), [group_name])
        for ancestor in path:
            group_rollups[ancestor].add(transaction)
    return TransactionAnalysis(
        overall=overall,
        by_source=dict(sorted(by_source.items(), key=lambda item: item[0].casefold())),
        by_group=dict(sorted(by_group.items(), key=lambda item: item[0].casefold())),
        by_source_group=dict(sorted(by_source_group.items(), key=lambda item: (item[0][0], item[0][1]))),
        group_rollups=dict(group_rollups),
    )


def normalize_text(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").strip().casefold())
    return "".join(character for character in text if not unicodedata.combining(character))


def tokenize(value: str) -> list[str]:
    return re.findall(r"[a-z0-9åäö]+", normalize_text(value))


def parse_decimal(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def format_decimal(value: Decimal) -> str:
    normalized = value.quantize(Decimal("0.01"))
    if normalized == normalized.to_integral_value():
        return str(int(normalized))
    return f"{normalized:.2f}"


def parse_date(value: object, source: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        raise ValueError("missing date")
    formats = ["%m/%d/%Y", "%d/%m/%Y"] if source == "AMEX" else ["%Y-%m-%d", "%d/%m/%Y"]
    formats.extend(("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"))
    for date_format in formats:
        try:
            return datetime.strptime(text, date_format).date()
        except ValueError:
            pass
    raise ValueError(f"unsupported date {text!r}")
