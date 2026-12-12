from __future__ import annotations

import csv
import logging
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable

from openpyxl import Workbook
from tqdm import tqdm

from .config import CollectorConfig, TEMPLATE_PATTERN
from .models import ImportErrorDetail, Transaction

LOGGER = logging.getLogger(__name__)


def export_transactions(
    transactions: Iterable[Transaction],
    path: str | Path,
    config: CollectorConfig | None = None,
    sort_column: str | None = None,
    sort_direction: str | None = None,
) -> Path:
    config = (config or CollectorConfig()).validated()
    included = [transaction for transaction in transactions if transaction.included]
    output_path = Path(path).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    columns = list(config.export_columns)
    LOGGER.info("Exporting %d included transactions to %s", len(included), output_path)
    rows = [
        _export_row(transaction, config, columns)
        for transaction in tqdm(included, disable=None, desc="Preparing export", unit="row")
    ]
    selected_sort_column = sort_column or config.sort_column
    selected_sort_direction = (sort_direction or config.sort_direction).casefold()
    if selected_sort_column not in columns:
        raise ImportErrorDetail(
            f"Unknown sort column {selected_sort_column!r}; choose one of: {', '.join(columns)}"
        )
    if selected_sort_direction not in {"asc", "desc"}:
        raise ImportErrorDetail("Sort direction must be 'asc' or 'desc'")
    populated_rows = [
        row for row in rows if row[selected_sort_column] is not None and str(row[selected_sort_column]).strip()
    ]
    blank_rows = [
        row for row in rows if row[selected_sort_column] is None or not str(row[selected_sort_column]).strip()
    ]
    populated_rows.sort(
        key=lambda row: _sort_key(row[selected_sort_column]),
        reverse=selected_sort_direction == "desc",
    )
    rows = [*populated_rows, *blank_rows]

    LOGGER.debug(
        "Sorted %d export rows by %s %s",
        len(rows),
        selected_sort_column,
        selected_sort_direction,
    )
    if output_path.suffix.casefold() == ".csv":
        with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(tqdm(rows, disable=None, desc="Writing CSV", unit="row"))
    elif output_path.suffix.casefold() == ".xlsx":
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Utgifter"
        sheet.append(columns)
        for row in tqdm(rows, disable=None, desc="Writing XLSX", unit="row"):
            sheet.append([row[column] for column in columns])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for column_cells in sheet.columns:
            width = min(60, max(10, max(len(str(cell.value or "")) for cell in column_cells) + 2))
            sheet.column_dimensions[column_cells[0].column_letter].width = width
        workbook.save(output_path)
    else:
        raise ImportErrorDetail("Export path must end in .csv or .xlsx")
    return output_path


def _export_row(
    transaction: Transaction,
    config: CollectorConfig,
    columns: list[str],
) -> dict[str, object]:
    row = transaction.export_row()
    for name, configured_value in config.additional_columns.items():
        row[name] = TEMPLATE_PATTERN.sub(
            lambda match: _field_value(transaction, match.group(1)),
            configured_value,
        )
    return {column: row[column] for column in columns}


def _sort_key(value: object) -> tuple[int, object]:
    if value is None or str(value).strip() == "":
        return 1, ""
    text = str(value).strip()
    try:
        return 0, (0, date.fromisoformat(text))
    except ValueError:
        pass
    try:
        return 0, (1, Decimal(text.replace(" ", "").replace(",", ".")))
    except InvalidOperation:
        pass
    if text.casefold() in {"ja", "yes", "true"}:
        return 0, (2, 1)
    if text.casefold() in {"nej", "no", "false"}:
        return 0, (2, 0)
    return 0, (3, text.casefold())


def _field_value(transaction: Transaction, field_name: str) -> str:
    value = getattr(transaction, field_name)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "ja" if value else "nej"
    return str(value)
