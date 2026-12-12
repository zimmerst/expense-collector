from __future__ import annotations

import csv
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook, load_workbook

from expense_collector import (
    ExchangeRateService,
    LearningModel,
    Transaction,
    export_transactions,
    import_transactions,
)

ROOT = Path(__file__).resolve().parents[1]


def write_workbook(path: Path, rows: list[list[object]]) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


class ProviderImportTests(unittest.TestCase):
    def test_amex_import_omits_payments_and_preserves_reference(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = write_workbook(
                Path(temporary_directory) / "amex.xlsx",
                [
                    ["Transaktionsspecifikationer"],
                    ["Datum", "Beskrivning", "Kortmedlem", "Konto #", "Belopp", "Utökade specifikationer", "Referens"],
                    ["04/24/2026", "BISTROTEKET STOCKHOLM", "TEST USER", "-42001", 298.0, "", "REF-1"],
                    ["04/23/2026", "BETALNING MOTTAGEN, TACK", "TEST USER", "-42001", -1000.0, "", "REF-2"],
                ],
            )
            transactions = import_transactions(path, "AMEX")

        self.assertEqual(len(transactions), 1)
        self.assertEqual(transactions[0].description, "BISTROTEKET STOCKHOLM")
        self.assertEqual(transactions[0].amount_sek, Decimal("298.00"))
        self.assertEqual(transactions[0].reference, "REF-1")
        self.assertEqual(transactions[0].original_currency, "SEK")

    def test_mastercard_import_handles_repeated_headers_and_omits_inbetalningar(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = write_workbook(
                Path(temporary_directory) / "mastercard.xlsx",
                [
                    ["Datum", "Bokfört", "Specifikation", "Ort", "Valuta", "Utl. belopp", "Belopp"],
                    ["2025-12-30", "2025-12-30", "Inbetalning", "", "SEK", 0, -39794.61],
                    ["2025-12-31", "2025-12-31", "SWAPPIE", "STOCKHOLM", "SEK", 0, 89.0],
                    ["Köp/uttag"],
                    ["Datum", "Bokfört", "Specifikation", "Ort", "Valuta", "Utl. belopp", "Belopp"],
                    ["2026-01-02", "2026-01-03", "COOP BONDEGATAN", "STOCKHOLM", "SEK", 0, 42.5],
                ],
            )
            transactions = import_transactions(path, "MC")

        self.assertEqual(len(transactions), 2)
        self.assertFalse(any(transaction.description == "Inbetalning" for transaction in transactions))
        self.assertEqual({transaction.amount_sek for transaction in transactions}, {Decimal("89.00"), Decimal("42.50")})

    def test_visa_import_normalizes_purchases_and_omits_payments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = write_workbook(
                Path(temporary_directory) / "visa.xlsx",
                [
                    ["TransactionDate", "Text", "Type", "Currency Amount", "Currency Rate", "Currency", "Amount"],
                    ["2024-02-06", "PAYPAL *NOSY", "Köp", -897.83, 1, "SEK", -897.83],
                    ["2024-02-28", "From Test User", "Betalning", 2067.21, 1, "SEK", 2067.21],
                ],
            )
            transactions = import_transactions(path, "VISA")

        self.assertEqual(len(transactions), 1)
        self.assertEqual(transactions[0].amount_sek, Decimal("897.83"))
        self.assertEqual(transactions[0].original_currency, "SEK")

    def test_csv_import_ignores_currency_exchange_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "visa.csv"
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle, delimiter=";")
                writer.writerow(
                    [
                        "TransactionDate",
                        "Text",
                        "Type",
                        "Currency Amount",
                        "Currency Rate",
                        "Currency",
                        "Amount",
                    ]
                )
                writer.writerow(["2025-01-02", "Regular merchant", "Köp", "-100", "1", "SEK", "-100"])
                writer.writerow(["2025-01-03", "FX adjustment", "Valutaväxling", "100", "1", "SEK", "100"])

            transactions = import_transactions(path, "VISA")

        self.assertEqual(len(transactions), 1)
        self.assertEqual(transactions[0].description, "Regular merchant")
        self.assertEqual(transactions[0].amount_sek, Decimal("100.00"))


class LearningModelTests(unittest.TestCase):
    def test_model_round_trip_and_exact_suggestion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "model.json"
            transaction = Transaction(
                date=date(2025, 1, 2),
                description="COOP BONDEGATAN",
                amount_sek=Decimal("123.45"),
                source="AMEX",
                group="Mat",
                included=False,
            )
            model = LearningModel()
            model.learn(transaction)
            model.save(path)

            restored = LearningModel.load(path)
            candidate = Transaction(
                date=date(2025, 2, 2),
                description="COOP BONDEGATAN",
                amount_sek=Decimal("50"),
                source="MC",
            )

            self.assertEqual(restored.groups, ["Mat"])
            self.assertEqual(restored.suggest(candidate), ("Mat", False))

    def test_token_similarity_can_suggest_existing_group(self) -> None:
        model = LearningModel()
        model.learn(
            Transaction(
                date=date(2025, 1, 1),
                description="Coop Bondegatan Stockholm",
                amount_sek=Decimal("10"),
                source="AMEX",
                group="Mat",
            )
        )
        candidate = Transaction(
            date=date(2025, 1, 2),
            description="Coop Vintertullen Stockholm",
            amount_sek=Decimal("20"),
            source="AMEX",
        )

        self.assertEqual(model.suggest(candidate), ("Mat", True))


class ExportTests(unittest.TestCase):
    def transactions(self) -> list[Transaction]:
        return [
            Transaction(
                date=date(2025, 9, 6),
                description="Included expense",
                amount_sek=Decimal("38701"),
                source="AMEX",
                group="Resor m.m.",
                split=True,
                owner="Stephan",
            ),
            Transaction(
                date=date(2025, 9, 7),
                description="Excluded expense",
                amount_sek=Decimal("50"),
                source="VISA",
                included=False,
            ),
        ]

    def test_csv_export_uses_requested_columns_and_filters_excluded_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "expenses.csv"
            export_transactions(self.transactions(), path)
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))

        self.assertEqual(len(rows), 1)
        self.assertEqual(
            list(rows[0]),
            ["Datum", "Beskrivning", "Valuta", "Belopp", "Grupp", "Kommentar", "split", "Owner", "Status"],
        )
        self.assertEqual(rows[0]["Belopp"], "38701")
        self.assertEqual(rows[0]["split"], "ja")

    def test_xlsx_export_uses_requested_columns_and_filters_excluded_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "expenses.xlsx"
            export_transactions(self.transactions(), path)
            sheet = load_workbook(path, read_only=True, data_only=True).active
            values = list(sheet.iter_rows(values_only=True))

        self.assertEqual(len(values), 2)
        self.assertEqual(values[0][0], "Datum")
        self.assertEqual(values[1][1], "Included expense")
        self.assertEqual(values[1][3], "38701")


class CliTests(unittest.TestCase):
    def test_batch_cli_imports_and_exports_generated_workbook(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            statement = write_workbook(
                Path(temporary_directory) / "visa.xlsx",
                [
                    ["TransactionDate", "Text", "Type", "Currency Amount", "Currency Rate", "Currency", "Amount"],
                    ["2024-02-06", "PAYPAL *NOSY", "Köp", -897.83, 1, "SEK", -897.83],
                ],
            )
            output = Path(temporary_directory) / "expenses.csv"
            database = Path(temporary_directory) / "expenses.db"
            config = Path(temporary_directory) / "config.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "expense-collector-cli.py"),
                    "batch",
                    "--input",
                    f"VISA={statement}",
                    "--output",
                    str(output),
                    "--config",
                    str(config),
                    "--database",
                    str(database),
                    "--offline",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(output.is_file())
            self.assertIn("1 transactions from visa.xlsx", completed.stdout)


if __name__ == "__main__":
    unittest.main()
