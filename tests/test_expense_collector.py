from __future__ import annotations

import csv
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from expense_collector import (
    ExchangeRateService,
    LearningModel,
    Transaction,
    export_transactions,
    import_transactions,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


class ProviderImportTests(unittest.TestCase):
    def test_amex_sample_imports_real_transactions_and_omits_payments(self) -> None:
        transactions = import_transactions(EXAMPLES / "amex.xlsx", "AMEX")

        self.assertGreater(len(transactions), 400)
        self.assertTrue(all(transaction.source == "AMEX" for transaction in transactions))
        self.assertTrue(all(transaction.date.year >= 2025 for transaction in transactions))
        self.assertFalse(any("BETALNING MOTTAGEN" in transaction.description for transaction in transactions))
        purchase = next(item for item in transactions if item.description.startswith("BISTROTEKET"))
        self.assertEqual(purchase.amount_sek, Decimal("298.00"))
        self.assertEqual(purchase.original_currency, "SEK")

    def test_mastercard_sample_imports_repeated_sections_and_omits_inbetalningar(self) -> None:
        transactions = import_transactions(EXAMPLES / "mastercard.xlsx", "MC")

        self.assertGreater(len(transactions), 100)
        self.assertTrue(all("inbetalning" != transaction.description.casefold() for transaction in transactions))
        swappie = next(item for item in transactions if item.description == "SWAPPIE")
        self.assertEqual(swappie.amount_sek, Decimal("89.00"))

    def test_visa_sample_normalizes_purchases_to_positive_sek_and_omits_payments(self) -> None:
        transactions = import_transactions(EXAMPLES / "visa.xlsx", "VISA")

        self.assertEqual(len(transactions), 37)
        self.assertFalse(any(transaction.description == "From Stephan Zimmer" for transaction in transactions))
        purchase = next(item for item in transactions if item.description.startswith("PAYPAL *NOSY"))
        self.assertEqual(purchase.amount_sek, Decimal("897.83"))
        self.assertEqual(purchase.original_currency, "SEK")
        self.assertTrue(all(transaction.amount_sek > 0 for transaction in transactions))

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
    def test_batch_cli_imports_and_exports_real_sample(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "expenses.csv"
            database = Path(temporary_directory) / "expenses.db"
            config = Path(temporary_directory) / "config.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "expense-collector-cli.py"),
                    "batch",
                    "--input",
                    f"VISA={EXAMPLES / 'visa.xlsx'}",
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
            self.assertIn("37 transactions from visa.xlsx", completed.stdout)


if __name__ == "__main__":
    unittest.main()
