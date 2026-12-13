from __future__ import annotations

import argparse
import csv
import curses
import io
import json
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from expense_collector.classification import LearningModel
from expense_collector.cli import (
    batch_command,
    classify_screen,
    configure_logging,
    initialize_settings,
    load_learning_model,
    main,
    parse_import_spec,
    run_command,
    learn_command,
    analysis_lines,
    analysis_screen,
    assign_group_interactively,
    groups_export_command,
    groups_import_command,
    path_completions,
    prompt_text,
    settings_screen,
    build_transaction_filter,
    apply_transaction_filter,
    curses_prompt,
    resolve_unsaved_progress,
    persist_weights,
    printable_runs,
    sort_review_transactions,
    save_current_run,
    select_saved_run,
)
from expense_collector.config import CollectorConfig, DatabaseSettings
from expense_collector.database import CollectorDatabase
from expense_collector.export import export_transactions
from expense_collector.models import ImportErrorDetail, Transaction


class ConfigTests(unittest.TestCase):
    def test_local_config_round_trips_relative_database_and_weights_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "config.json"
            config = CollectorConfig(
                database=DatabaseSettings(path=Path("data/expenses.db")),
                weights_location="file:weights/model.json",
                export_columns=("Datum", "Beskrivning", "Källa"),
                additional_columns={"Källa": "{source}"},
            )
            config.save(path)
            restored = CollectorConfig.load(path)

            self.assertEqual(restored.database.path, (path.parent / "data/expenses.db").resolve())
            self.assertEqual(restored.weights_path(path), (path.parent / "weights/model.json").resolve())
            self.assertEqual(restored.additional_columns, {"Källa": "{source}"})

    def test_postgresql_and_mysql_settings_build_database_urls(self) -> None:
        postgresql = DatabaseSettings(
            backend="postgresql",
            host="db.internal",
            port=5432,
            name="expenses",
            username="collector",
            password="secret password",
            query={"sslmode": "require"},
        )
        mysql = DatabaseSettings(
            backend="mysql",
            host="mysql.internal",
            port=3306,
            name="expenses",
            username="collector",
            password="secret",
        )

        self.assertIn("postgresql+psycopg://", postgresql.target)
        self.assertIn("secret password", postgresql.target)
        self.assertIn("sslmode=require", postgresql.target)
        self.assertTrue(mysql.target.startswith("mysql+pymysql://"))
        server_payload = postgresql.to_dict()
        self.assertEqual(server_payload["backend"], "postgresql")
        self.assertEqual(server_payload["password"], "secret password")
        displayed = CollectorDatabase._display_target(postgresql.target)
        self.assertTrue(displayed.startswith("postgresql+psycopg://"))
        self.assertNotIn("secret", displayed)

    def test_server_config_validates_required_authentication(self) -> None:
        settings = DatabaseSettings(backend="postgresql", host="localhost", name="expenses")
        with self.assertRaisesRegex(ImportErrorDetail, "username, password"):
            settings.validate()
        with self.assertRaisesRegex(ImportErrorDetail, "database.backend"):
            DatabaseSettings(backend="oracle").validate()
        with self.assertRaisesRegex(ImportErrorDetail, "port"):
            DatabaseSettings(
                backend="mysql", host="db", name="expenses", username="u", password="p", port=70000
            ).validate()

    def test_config_validates_sort_defaults(self) -> None:
        with self.assertRaisesRegex(ImportErrorDetail, "sort.column"):
            CollectorConfig(sort_column="Missing").validated()
        with self.assertRaisesRegex(ImportErrorDetail, "sort.direction"):
            CollectorConfig(sort_direction="sideways").validated()
        self.assertEqual(
            CollectorConfig(sort_column="Belopp", sort_direction="desc").validated().sort_direction,
            "desc",
        )

    def test_config_rejects_invalid_export_templates_and_columns(self) -> None:
        with self.assertRaisesRegex(ImportErrorDetail, "Unknown export"):
            CollectorConfig(export_columns=("NotAColumn",)).validated()
        with self.assertRaisesRegex(ImportErrorDetail, "unknown transaction field"):
            CollectorConfig(
                export_columns=("Datum", "Källa"), additional_columns={"Källa": "{unknown}"}
            ).validated()
        with self.assertRaisesRegex(ImportErrorDetail, "duplicates"):
            CollectorConfig(export_columns=("Datum", "Datum")).validated()
        with self.assertRaisesRegex(ImportErrorDetail, "conflicts"):
            CollectorConfig(additional_columns={"Datum": "fixed"}).validated()

    def test_loads_structured_and_legacy_database_configs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            structured = directory / "server.json"
            structured.write_text(
                json.dumps(
                    {
                        "database": {
                            "backend": "mysql",
                            "host": "localhost",
                            "port": 3306,
                            "database": "expenses",
                            "username": "collector",
                            "password": "secret",
                            "query": {"charset": "utf8mb4"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            legacy = directory / "legacy.json"
            legacy.write_text(json.dumps({"database_path": "legacy.db"}), encoding="utf-8")

            self.assertTrue(str(CollectorConfig.load(structured).database.target).startswith("mysql+pymysql://"))
            self.assertEqual(
                CollectorConfig.load(legacy).database.path,
                (directory / "legacy.db").resolve(),
            )

    def test_rejects_invalid_config_shapes(self) -> None:
        invalid_payloads = [
            [],
            {"version": 99},
            {"export": []},
            {"database": []},
            {"database": {"backend": "postgresql", "port": "invalid"}},
            {"database": {"backend": "mysql", "host": "db", "database": "e", "username": "u", "password": "p", "query": []}},
            {"source_types": []},
            {"export": {"additional_columns": []}},
        ]
        with tempfile.TemporaryDirectory() as temporary_directory:
            for index, payload in enumerate(invalid_payloads):
                path = Path(temporary_directory) / f"invalid-{index}.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.subTest(payload=payload), self.assertRaises(ImportErrorDetail):
                    CollectorConfig.load(path)


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = CollectorDatabase(Path(self.temporary.name) / "expenses.db")
        self.run_id = self.database.start_run()

    def tearDown(self) -> None:
        self.database.engine.dispose()
        self.temporary.cleanup()

    def transaction(self, day: int = 1, description: str = "COOP BONDEGATAN") -> Transaction:
        return Transaction(
            date=date(2025, 1, day),
            description=description,
            amount_sek=Decimal("123.45"),
            source="AMEX",
            original_amount=Decimal("123.45"),
            reference=f"reference-{day}",
            cardholder="EXAMPLE USER",
        )

    def test_run_import_classification_and_reopen_round_trip(self) -> None:
        first = self.transaction(2)
        second = self.transaction(5, "ICA STOCKHOLM")
        self.assertEqual(self.database.save_import(self.run_id, "AMEX", "statement.xlsx", [first, second]), 2)
        self.database.save_import(self.run_id, "AMEX", "statement.xlsx", [first, second])

        first.group = "Mat"
        first.comment = "Household"
        first.split = True
        first.owner = "Stephan"
        first.included = False
        self.database.save_classification(self.run_id, first)
        self.database.save_classification(self.run_id, first)
        second.comment = "Changed"
        self.database.save_metadata(self.run_id, second)

        run = self.database.get_run(self.run_id)
        loaded = self.database.load_transactions(self.run_id)
        groups, examples = self.database.learning_state()
        listed = self.database.list_runs()

        self.assertEqual(run.label, "2025-01-02 through 2025-01-05")
        self.assertEqual(run.transaction_count, 2)
        self.assertEqual(run.source_import_count, 2)
        self.assertEqual(len(loaded), 2)
        stored = next(item for item in loaded if item.description == first.description)
        self.assertFalse(stored.included)
        self.assertTrue(stored.split)
        self.assertEqual(stored.comment, "Household")
        self.assertEqual(groups, ["Mat"])
        self.assertEqual(examples, [])
        self.assertEqual(listed[0].id, self.run_id)

        reopened = CollectorDatabase(self.database.path)
        self.assertEqual(reopened.load_transactions(self.run_id)[0].source, "AMEX")

    def test_save_run_snapshots_all_transaction_fields_and_cleans_empty_runs(self) -> None:
        transaction = self.transaction()
        self.database.save_import(self.run_id, "AMEX", "statement.xlsx", [transaction])
        transaction.group = "Mat"
        transaction.comment = "Saved comment"
        transaction.owner = "Lana"
        transaction.split = True
        transaction.included = False

        self.assertEqual(self.database.save_run(self.run_id, [transaction]), 1)
        stored = self.database.load_transactions(self.run_id)[0]
        self.assertEqual(stored.group, "Mat")
        self.assertEqual(stored.comment, "Saved comment")
        self.assertEqual(stored.owner, "Lana")
        self.assertFalse(stored.included)
        self.assertTrue(stored.split)

        with self.assertRaisesRegex(ValueError, "without transactions"):
            self.database.save_run(self.run_id, [])
        empty_run = self.database.start_run()
        self.assertTrue(self.database.delete_run_if_empty(empty_run))
        with self.assertRaisesRegex(ValueError, "Unknown run"):
            self.database.get_run(empty_run)

    def test_group_hierarchy_supports_swedish_names_and_rejects_cycles(self) -> None:
        parent_id = self.database.save_group("Mat & Dryck")
        restaurant_id = self.database.save_group("Restaurang", "Mat & Dryck")
        groceries_id = self.database.save_group("Livsmedel", "Mat & Dryck")
        groups = self.database.list_groups()

        self.assertEqual(
            [(group["depth"], group["name"]) for group in groups],
            [(0, "Mat & Dryck"), (1, "Livsmedel"), (1, "Restaurang")],
        )
        self.assertEqual(set(self.database.group_names()), {"Mat & Dryck", "Restaurang", "Livsmedel"})
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.database.save_group("Mat & Dryck", "Restaurang", parent_id)
        self.database.save_group("Restaurang", "Mat & Dryck", restaurant_id, 5)
        self.assertEqual(groceries_id > 0, True)

    def test_groups_are_case_insensitive_but_preserve_display_spelling(self) -> None:
        canonical_id = self.database.save_group("Bil")
        self.assertEqual(self.database.save_group("bil"), canonical_id)
        self.assertEqual(self.database.group_names(), ["Bil"])

        from sqlalchemy import insert

        with self.database.engine.begin() as connection:
            duplicate = connection.execute(
                insert(self.database.expense_classes).values(
                    name="bil",
                    parent_id=None,
                    sort_order=0,
                    created_at=self.database._timestamp(),
                )
            ).inserted_primary_key[0]
        transaction = self.transaction(description="PARKERING")
        transaction.group = "bil"
        self.database.save_import(self.run_id, "AMEX", "statement.xlsx", [transaction])

        reopened = CollectorDatabase(self.database.path)
        self.assertEqual(reopened.group_names(), ["Bil"])
        loaded = reopened.load_transactions(self.run_id)[0]
        self.assertEqual(loaded.group, "Bil")
        with reopened.engine.connect() as connection:
            from sqlalchemy import select

            self.assertIsNone(
                connection.execute(
                    select(reopened.expense_classes.c.id).where(
                        reopened.expense_classes.c.id == duplicate
                    )
                ).scalar_one_or_none()
            )

    def test_group_hierarchy_json_round_trip_and_upsert(self) -> None:
        self.database.save_group("Mat & Dryck")
        self.database.save_group("Livsmedel", "Mat & Dryck", sort_order=2)
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "groups.json"
            self.database.export_groups(path)
            restored = CollectorDatabase(Path(temporary_directory) / "restored.db")
            self.assertEqual(restored.import_groups(path), 2)
            restored.save_group("livsmedel", sort_order=9)
            self.assertEqual(restored.import_groups(path), 2)

            self.assertEqual(
                [(group["depth"], group["name"]) for group in restored.list_groups()],
                [(0, "Mat & Dryck"), (1, "Livsmedel")],
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], 1)
            self.assertIn("sort_order", payload["groups"][0])

    def test_group_import_rejects_unknown_parent_and_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "groups.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "groups": [{"name": "Bil", "parent": "Missing", "sort_order": 0}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "Unknown parent"):
                self.database.import_groups(path)
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "groups": [
                            {"name": "Bil", "parent": "Parkering", "sort_order": 0},
                            {"name": "Parkering", "parent": "Bil", "sort_order": 0},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "cycle"):
                self.database.import_groups(path)

    def test_group_deletion_detaches_existing_assignments(self) -> None:
        parent_id = self.database.save_group("Mat & Dryck")
        child_id = self.database.save_group("Livsmedel", "Mat & Dryck")
        with self.assertRaisesRegex(ValueError, "child"):
            self.database.delete_group(parent_id)
        self.assertEqual(self.database.delete_group(child_id), "Livsmedel")

        used_id = self.database.save_group("Bil")
        transaction = self.transaction()
        transaction.group = "Bil"
        self.database.save_import(self.run_id, "AMEX", "statement.xlsx", [transaction])
        self.assertEqual(self.database.delete_group(used_id), "Bil")
        loaded = self.database.load_transactions(self.run_id)[0]
        self.assertEqual(loaded.group, "")
        self.assertEqual(loaded.description, transaction.description)
        self.assertEqual(self.database.delete_group(parent_id), "Mat & Dryck")

    def test_unknown_transaction_and_run_errors_are_explicit(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown run"):
            self.database.get_run("missing")
        missing = self.transaction()
        with self.assertRaisesRegex(ValueError, "is not stored"):
            self.database.save_classification(self.run_id, missing)
        with self.assertRaisesRegex(ValueError, "is not stored"):
            self.database.save_metadata(self.run_id, missing)

    def test_file_weights_can_replace_database_learning_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            weights = Path(temporary_directory) / "weights.json"
            weights.write_text(
                json.dumps(
                    {"version": 1, "groups": ["Mat"], "examples": [{"description": "coop", "group": "Mat", "included": True, "weight": 2.0}]}
                ),
                encoding="utf-8",
            )
            config = CollectorConfig(weights_location=str(weights))
            model = load_learning_model(self.database, config, Path(temporary_directory) / "config.json")
            model.learn(self.transaction())
            persist_weights(model, config, Path(temporary_directory) / "config.json")
            restored = LearningModel.load(weights)
            self.assertIn("Mat", restored.groups)


class AutoLearningTests(unittest.TestCase):
    def test_auto_model_selects_a_classifier_for_unseen_description(self) -> None:
        model = LearningModel()
        samples = [
            ("COOP BONDEGATAN STOCKHOLM", "Mat", True),
            ("COOP VINTERTULLEN STOCKHOLM", "Mat", True),
            ("ICA SUPERMARKET STOCKHOLM", "Groceries", True),
            ("ICA NARA STOCKHOLM", "Groceries", False),
            ("COOP SODERMALM", "Mat", True),
            ("ICA CENTRAL", "Groceries", False),
        ]
        for index, (description, group, included) in enumerate(samples):
            model.learn(
                Transaction(
                    date=date(2025, 1, index + 1),
                    description=description,
                    amount_sek=Decimal("10"),
                    source="VISA",
                    group=group,
                    included=included,
                )
            )

        group, included = model.suggest(
            Transaction(
                date=date(2025, 2, 1),
                description="COOP SODERMALM STOCKHOLM",
                amount_sek=Decimal("10"),
                source="VISA",
            )
        )

        self.assertIn(model.model_strategies["group"], {"tfidf-logistic-regression", "tfidf-linear-sgd"})
        self.assertIn(group, {"Mat", "Groceries"})
        self.assertIsInstance(included, bool)

    def test_sparse_model_uses_deterministic_fallback(self) -> None:
        model = LearningModel()
        model.learn(
            Transaction(date=date(2025, 1, 1), description="COOP", amount_sek=Decimal("1"), source="VISA", group="Mat")
        )
        model.suggest(
            Transaction(date=date(2025, 1, 2), description="COOP STOCKHOLM", amount_sek=Decimal("2"), source="VISA")
        )
        self.assertEqual(model.model_strategies["group"], "deterministic")


class ConfiguredExportTests(unittest.TestCase):
    def test_custom_columns_and_templates_are_exported_to_csv(self) -> None:
        config = CollectorConfig(
            export_columns=("Datum", "Källa", "Owner"),
            additional_columns={"Källa": "{source}"},
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "custom.csv"
            export_transactions(
                [
                    Transaction(
                        date=date(2025, 1, 2),
                        description="Expense",
                        amount_sek=Decimal("10"),
                        source="VISA",
                        owner="Stephan",
                    )
                ],
                output,
                config,
            )
            with output.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual(rows, [{"Datum": "2025-01-02", "Källa": "VISA", "Owner": "Stephan"}])

    def test_custom_columns_and_boolean_templates_are_exported_to_xlsx(self) -> None:
        config = CollectorConfig(
            export_columns=("Datum", "Included"),
            additional_columns={"Included": "{split}"},
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "custom.xlsx"
            export_transactions(
                [Transaction(date(2025, 1, 2), "Expense", Decimal("10"), "VISA", split=True)],
                output,
                config,
            )
            from openpyxl import load_workbook

            values = list(load_workbook(output, read_only=True).active.iter_rows(values_only=True))
        self.assertEqual(values, [("Datum", "Included"), ("2025-01-02", "ja")])

    def test_sorts_amounts_numerically_in_both_directions(self) -> None:
        transactions = [
            Transaction(date(2025, 1, 1), "Two", Decimal("200"), "VISA"),
            Transaction(date(2025, 1, 2), "Twenty", Decimal("20"), "VISA"),
            Transaction(date(2025, 1, 3), "One", Decimal("3.5"), "VISA"),
        ]
        with tempfile.TemporaryDirectory() as temporary_directory:
            ascending = Path(temporary_directory) / "ascending.csv"
            descending = Path(temporary_directory) / "descending.csv"
            export_transactions(transactions, ascending, sort_column="Belopp", sort_direction="asc")
            export_transactions(transactions, descending, sort_column="Belopp", sort_direction="desc")
            with ascending.open(encoding="utf-8-sig", newline="") as handle:
                ascending_rows = list(csv.DictReader(handle))
            with descending.open(encoding="utf-8-sig", newline="") as handle:
                descending_rows = list(csv.DictReader(handle))
        self.assertEqual([row["Belopp"] for row in ascending_rows], ["3.50", "20", "200"])
        self.assertEqual([row["Belopp"] for row in descending_rows], ["200", "20", "3.50"])

    def test_sorts_additional_column_and_keeps_blanks_last(self) -> None:
        transactions = [
            Transaction(date(2025, 1, 1), "Empty", Decimal("10"), "VISA"),
            Transaction(date(2025, 1, 2), "Owned", Decimal("20"), "VISA", owner="Lana"),
        ]
        config = CollectorConfig(
            export_columns=("Datum", "Beskrivning", "Region"),
            additional_columns={"Region": ""},
            sort_column="Region",
            sort_direction="desc",
        )
        config.additional_columns["Region"] = "{owner}"
        with tempfile.TemporaryDirectory() as temporary_directory:
            output = Path(temporary_directory) / "owners.csv"
            export_transactions(transactions, output, config)
            with output.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertEqual([row["Region"] for row in rows], ["Lana", ""])

    def test_rejects_invalid_sort_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaisesRegex(ImportErrorDetail, "Unknown sort column"):
                export_transactions([], Path(temporary_directory) / "output.csv", sort_column="Missing")
            with self.assertRaisesRegex(ImportErrorDetail, "Sort direction"):
                export_transactions([], Path(temporary_directory) / "output.csv", sort_direction="sideways")

    def test_rejects_unsupported_export_extension(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaisesRegex(ImportErrorDetail, r"\.csv or \.xlsx"):
                export_transactions([], Path(temporary_directory) / "output.json")


class InitializationAndCliTests(unittest.TestCase):
    def test_save_list_and_select_run_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = CollectorDatabase(root / "db")
            run_id = database.start_run()
            transaction = Transaction(
                date=date(2025, 1, 1),
                description="COOP",
                amount_sek=Decimal("10"),
                source="VISA",
            )
            database.save_import(run_id, "VISA", "statement.xlsx", [transaction])
            transaction.comment = "Saved"

            model = LearningModel()
            self.assertEqual(
                save_current_run(database, run_id, [transaction], model, CollectorConfig(), root / "config.json"),
                1,
            )
            with self.assertRaisesRegex(ValueError, "at least one transaction"):
                save_current_run(database, run_id, [], model, CollectorConfig(), root / "config.json")
            with redirect_stdout(io.StringIO()):
                runs = printable_runs(database)
                with patch("builtins.input", return_value="1"):
                    selected = select_saved_run(database)
            self.assertEqual(runs[0].id, run_id)
            self.assertEqual(selected.id, run_id)
            self.assertEqual(database.load_transactions(run_id)[0].comment, "Saved")

    def test_save_updates_weights_for_new_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = CollectorDatabase(root / "db")
            run_id = database.start_run()
            classified = Transaction(
                date=date(2025, 1, 1),
                description="COOP SODERMALM",
                amount_sek=Decimal("10"),
                source="VISA",
                group="Mat",
                included=False,
                manually_classified=True,
                learn_pending=True,
            )
            database.save_import(run_id, "VISA", "statement.xlsx", [classified])
            model = LearningModel()

            save_current_run(database, run_id, [classified], model, CollectorConfig(), root / "config.json")
            groups, examples = database.learning_state()
            self.assertEqual(groups, ["Mat"])
            self.assertEqual(examples[0]["weight"], 1.0)
            self.assertTrue(examples[0]["inclusion_labelled"])

            restored = load_learning_model(database, CollectorConfig(), root / "config.json")
            candidate = Transaction(
                date=date(2025, 2, 1),
                description="COOP SODERMALM",
                amount_sek=Decimal("20"),
                source="VISA",
            )
            self.assertEqual(restored.suggest(candidate), ("Mat", False))

    def test_unsaved_progress_save_discard_and_cancel_choices(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = CollectorDatabase(root / "db")
            run_id = database.start_run()
            transaction = Transaction(
                date=date(2025, 1, 1),
                description="COOP",
                amount_sek=Decimal("10"),
                source="VISA",
            )
            database.save_import(run_id, "VISA", "statement.xlsx", [transaction])
            transaction.included = False
            transaction.manually_classified = True
            transaction.learn_pending = True
            args = (database, run_id, [transaction], LearningModel(), CollectorConfig(), root / "config.json")

            with patch("builtins.input", return_value="cancel"):
                self.assertEqual(resolve_unsaved_progress(True, *args), "cancel")
            with patch("builtins.input", return_value="discard"):
                self.assertEqual(resolve_unsaved_progress(True, *args), "discarded")
            self.assertTrue(database.load_transactions(run_id)[0].included)
            with patch("builtins.input", return_value="save"):
                self.assertEqual(resolve_unsaved_progress(True, *args), "saved")
            self.assertFalse(database.load_transactions(run_id)[0].included)

    def test_run_command_loads_and_reopens_previous_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            database = CollectorDatabase(root / "db")
            previous_id = database.start_run()
            database.save_import(
                previous_id,
                "VISA",
                "statement.xlsx",
                [Transaction(date(2025, 2, 1), "ICA", Decimal("20"), "VISA")],
            )
            args = argparse.Namespace(
                config=root / "config.json",
                database=root / "db",
                input=[],
                offline=True,
            )
            with patch("builtins.input", side_effect=["load", "1", "q"]), patch(
                "expense_collector.cli.curses.wrapper", return_value=False
            ) as wrapper, redirect_stdout(io.StringIO()):
                self.assertEqual(run_command(args), 0)
            self.assertEqual(wrapper.call_count, 1)
            self.assertEqual(wrapper.call_args.args[4], previous_id)
            self.assertEqual(len(database.list_runs()), 1)

    def test_configure_logging_levels_and_option_positions(self) -> None:
        configure_logging("DEBUG")
        self.assertEqual(logging.getLogger().level, logging.DEBUG)
        configure_logging("INFO")
        self.assertEqual(logging.getLogger().level, logging.INFO)
        configure_logging("WARN")
        self.assertEqual(logging.getLogger().level, logging.WARNING)
        with patch("expense_collector.cli.run_command", return_value=0):
            self.assertEqual(main(["--log", "DEBUG", "run"]), 0)
            self.assertEqual(main(["run", "--log", "INFO"]), 0)

    def test_main_run_and_force_validation_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config = root / "config.json"
            database = root / "db"
            with patch("builtins.input", return_value="q"), redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main(
                        [
                            "run",
                            "--config",
                            str(config),
                            "--database",
                            str(database),
                            "--offline",
                        ]
                    ),
                    0,
                )
        with self.assertRaises(SystemExit) as raised:
            main(["--force"])
        self.assertEqual(raised.exception.code, 2)
        with patch("expense_collector.cli.run_command", return_value=7):
            self.assertEqual(main([]), 7)

    def test_run_command_handles_empty_import_and_export_choices(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            args = argparse.Namespace(
                config=root / "config.json",
                database=root / "db",
                input=[],
                offline=True,
            )
            with patch("builtins.input", side_effect=["i", "bad", "c", "e", "q"]), patch(
                "expense_collector.cli.interactive_import", side_effect=ImportErrorDetail("bad statement")
            ), redirect_stdout(io.StringIO()):
                self.assertEqual(run_command(args), 0)

    def test_path_completion_supports_tilde_directories_and_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "Alpha Folder").mkdir()
            (root / "Alpha file.xlsx").write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"HOME": str(root)}):
                matches = []
                state = 0
                while True:
                    match = path_completions("~/Alpha", state)
                    if match is None:
                        break
                    matches.append(match)
                    state += 1
            self.assertEqual(matches, ["~/Alpha file.xlsx", "~/Alpha Folder/"])

    def test_path_prompt_restores_readline_configuration(self) -> None:
        old_completer = lambda text, state: None
        with patch("expense_collector.cli.readline.get_completer", return_value=old_completer), patch(
            "expense_collector.cli.readline.get_completer_delims", return_value=" \t\n"
        ), patch("expense_collector.cli.readline.set_completer") as set_completer, patch(
            "expense_collector.cli.readline.set_completer_delims"
        ) as set_delimiters, patch(
            "expense_collector.cli.readline.parse_and_bind"
        ) as parse_bind, patch("builtins.input", return_value="~/statement.xlsx"):
            self.assertEqual(
                prompt_text("Statement path", complete_paths=True),
                "~/statement.xlsx",
            )
        set_completer.assert_any_call(path_completions)
        self.assertEqual(set_completer.call_args.args[0], old_completer)
        set_delimiters.assert_any_call("\t\n")
        self.assertEqual(set_delimiters.call_args.args[0], " \t\n")
        parse_bind.assert_called_once_with("tab: menu-complete")

    def test_parse_import_spec(self) -> None:
        self.assertEqual(parse_import_spec("visa=statement.xlsx"), ("VISA", "statement.xlsx"))
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_import_spec("statement.xlsx")
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_import_spec("OTHER=statement.xlsx")
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_import_spec("VISA=")

    def test_groups_commands_export_and_import_hierarchy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source_db = root / "source.db"
            target_db = root / "target.db"
            export_path = root / "groups.json"
            database = CollectorDatabase(source_db)
            database.save_group("Resor")
            database.save_group("Bil", "Resor")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    groups_export_command(
                        argparse.Namespace(
                            config=root / "config.json",
                            database=source_db,
                            file=export_path,
                        )
                    ),
                    0,
                )
                self.assertEqual(
                    groups_import_command(
                        argparse.Namespace(
                            config=root / "config.json",
                            database=target_db,
                            file=export_path,
                        )
                    ),
                    0,
                )
            self.assertEqual(CollectorDatabase(target_db).group_names(), ["Resor", "Bil"])

    def test_learn_command_trains_group_only_weights(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            training = root / "training.csv"
            with training.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["Datum", "Beskrivning", "Valuta", "Belopp", "Grupp", "Status"])
                writer.writerow(["2025-01-01", "COOP BONDEGATAN", "SEK", "10", "Livsmedel", "klar"])
                writer.writerow(["2025-01-02", "BISTRO STOCKHOLM", "SEK", "20", "Restaurang", "prelim"])
                writer.writerow(["2025-01-03", "COOP SODERMALM", "SEK", "30", "Livsmedel", "ny"])
            args = argparse.Namespace(
                config=root / "config.json",
                database=root / "db",
                file=training,
            )
            with redirect_stdout(io.StringIO()):
                self.assertEqual(learn_command(args), 0)
            groups, examples = CollectorDatabase(root / "db").learning_state()
            self.assertEqual(groups, ["Livsmedel", "Restaurang"])
            self.assertEqual(len(examples), 3)
            self.assertTrue(all(not example["inclusion_labelled"] for example in examples))

    def test_batch_command_persists_run_and_configured_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config_path = root / "config.json"
            database_path = root / "db"
            output = root / "output.csv"
            statement = root / "visa.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["TransactionDate", "Text", "Type", "Currency Amount", "Currency Rate", "Currency", "Amount"])
            sheet.append(["2024-02-06", "PAYPAL *NOSY", "Köp", -897.83, 1, "SEK", -897.83])
            workbook.save(statement)
            CollectorConfig(
                database=DatabaseSettings(path=database_path),
                export_columns=("Datum", "Källa"),
                additional_columns={"Källa": "{source}"},
            ).save(config_path)
            args = argparse.Namespace(
                config=config_path,
                database=None,
                input=[("VISA", str(statement))],
                offline=True,
                output=str(output),
            )
            with redirect_stdout(io.StringIO()):
                self.assertEqual(batch_command(args), 0)
            database = CollectorDatabase(database_path)
            self.assertEqual(database.list_runs()[0].transaction_count, 1)
            self.assertTrue(output.exists())

    def test_initialize_refuses_force_without_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            settings = home / ".expenses"
            config_path = settings / "config.json"
            database_path = settings / "db"
            with patch("expense_collector.cli.DEFAULT_CONFIG_PATH", config_path), patch(
                "expense_collector.cli.DEFAULT_DATABASE_PATH", database_path
            ):
                self.assertEqual(initialize_settings(), 0)
                config_path.write_text("custom", encoding="utf-8")
                database_path.write_text("custom", encoding="utf-8")
                with patch("builtins.input", return_value="no"):
                    self.assertEqual(initialize_settings(True), 1)
            self.assertEqual(config_path.read_text(encoding="utf-8"), "custom")
            self.assertEqual(database_path.read_text(encoding="utf-8"), "custom")

    def test_initialize_force_recreates_config_and_database(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            settings = Path(temporary_directory) / ".expenses"
            config_path = settings / "config.json"
            database_path = settings / "db"
            settings.mkdir()
            config_path.write_text("custom", encoding="utf-8")
            database_path.write_text("custom", encoding="utf-8")
            with patch("expense_collector.cli.DEFAULT_CONFIG_PATH", config_path), patch(
                "expense_collector.cli.DEFAULT_DATABASE_PATH", database_path
            ), patch("builtins.input", return_value="yes"):
                self.assertEqual(initialize_settings(True), 0)
            self.assertIn("database", json.loads(config_path.read_text(encoding="utf-8")))
            self.assertTrue(database_path.is_file())


class FakeScreen:
    def __init__(self, keys: list[int], prompts: list[bytes] | None = None):
        self.keys = list(keys)
        self.prompts = list(prompts or [])
        self.height = 12
        self.width = 100
        self.rendered: list[tuple[object, ...]] = []

    def getmaxyx(self) -> tuple[int, int]:
        return self.height, self.width

    def keypad(self, enabled: bool) -> None:
        pass

    def clear(self) -> None:
        pass

    def clrtoeol(self) -> None:
        pass

    def move(self, row: int, column: int) -> None:
        pass

    def addstr(self, *args: object) -> None:
        self.rendered.append(args)

    def refresh(self) -> None:
        pass

    def getch(self) -> int:
        return self.keys.pop(0) if self.keys else ord("q")

    def getstr(self, row: int, column: int, width: int) -> bytes:
        return self.prompts.pop(0) if self.prompts else b"new group"


class AnalysisTests(unittest.TestCase):
    def test_analysis_lines_include_source_group_and_parent_subtotals(self) -> None:
        groups = [
            {"id": 1, "name": "Mat & Dryck", "parent_id": None, "depth": 0, "sort_order": 0},
            {"id": 2, "name": "Livsmedel", "parent_id": 1, "depth": 1, "sort_order": 0},
        ]
        transactions = [
            Transaction(date(2025, 1, 1), "COOP", Decimal("10"), "VISA", group="Livsmedel"),
            Transaction(date(2025, 1, 2), "ICA", Decimal("20"), "AMEX", group="Livsmedel", included=False),
            Transaction(date(2025, 1, 3), "UNKNOWN", Decimal("5"), "VISA"),
        ]
        included = analysis_lines(transactions, groups, False)
        combined = analysis_lines(transactions, groups, True)

        included_text = "\n".join(included)
        combined_text = "\n".join(combined)
        self.assertIn("TOTAL  rows=2", included_text)
        self.assertIn("Excluded hidden: 1", included_text)
        self.assertIn("AMEX", combined_text)
        self.assertIn("TOTAL  rows=3", combined_text)
        self.assertIn("Mat & Dryck", combined_text)
        self.assertIn("subtotal=2", combined_text)
        self.assertIn("Ungruppiert", combined_text)
        self.assertIn("amount=          35 SEK", combined_text)

    def test_analysis_screen_toggles_excluded_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            transactions = [
                Transaction(date(2025, 1, 1), "Included", Decimal("10"), "VISA"),
                Transaction(date(2025, 1, 2), "Excluded", Decimal("20"), "VISA", included=False),
            ]
            screen = FakeScreen([ord("e"), ord("q")])
            with patch("expense_collector.cli.curses.curs_set"):
                analysis_screen(screen, transactions, database)
            rendered = "\n".join(str(item[2]) for item in screen.rendered if len(item) >= 3)
            self.assertIn("included only", rendered)
            self.assertIn("included + excluded", rendered)


class ClassificationScreenTests(unittest.TestCase):
    def test_group_assignment_reuses_case_insensitive_group_and_creates_child(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            database.save_group("Mat & Dryck")
            database.save_group("Livsmedel", "Mat & Dryck")
            model = LearningModel(groups=database.group_names())
            screen = FakeScreen([], [b"livsmedel"])
            with patch("expense_collector.cli.curses.echo"), patch(
                "expense_collector.cli.curses.noecho"
            ), patch("expense_collector.cli.curses.curs_set"):
                self.assertEqual(
                    assign_group_interactively(screen, database, model, ""),
                    "Livsmedel",
                )

            screen = FakeScreen([], [b"Restaurang", b"yes", b"Mat & Dryck"])
            with patch("expense_collector.cli.curses.echo"), patch(
                "expense_collector.cli.curses.noecho"
            ), patch("expense_collector.cli.curses.curs_set"):
                self.assertEqual(
                    assign_group_interactively(screen, database, model, ""),
                    "Restaurang",
                )
            parent = next(group for group in database.list_groups() if group["name"] == "Mat & Dryck")
            restaurant = next(group for group in database.list_groups() if group["name"] == "Restaurang")
            self.assertEqual(restaurant["parent_id"], parent["id"])

    def test_group_assignment_cancel_and_invalid_parent_are_safe(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            model = LearningModel()
            screen = FakeScreen([], [b"Ny grupp", b"no"])
            with patch("expense_collector.cli.curses.echo"), patch(
                "expense_collector.cli.curses.noecho"
            ), patch("expense_collector.cli.curses.curs_set"):
                self.assertIsNone(assign_group_interactively(screen, database, model, ""))
            self.assertEqual(database.group_names(), [])

            screen = FakeScreen([], [b"Ny grupp", b"yes", b"Missing"])
            with patch("expense_collector.cli.curses.echo"), patch(
                "expense_collector.cli.curses.noecho"
            ), patch("expense_collector.cli.curses.curs_set"):
                with self.assertRaisesRegex(ValueError, "Unknown parent"):
                    assign_group_interactively(screen, database, model, "")

    def test_excluded_rows_are_dimmed_but_selected_row_stays_reversed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            run_id = database.start_run()
            transactions = [
                Transaction(date(2025, 1, 2), "Included selected", Decimal("20"), "VISA"),
                Transaction(date(2025, 1, 1), "Included normal", Decimal("10"), "VISA"),
                Transaction(date(2025, 1, 3), "Excluded", Decimal("30"), "VISA", included=False),
            ]
            database.save_import(run_id, "VISA", "statement.csv", transactions)
            screen = FakeScreen([ord("q")])
            with patch("expense_collector.cli.curses.curs_set"):
                classify_screen(
                    screen,
                    transactions,
                    LearningModel(),
                    database,
                    run_id,
                    CollectorConfig(),
                    Path(temporary_directory) / "config.json",
                )
            attributes = {
                description: next(
                    item[3]
                    for item in screen.rendered
                    if len(item) == 4 and description in str(item[2])
                )
                for description in ("Included selected", "Included normal", "Excluded")
            }
            self.assertEqual(attributes["Included selected"], curses.A_REVERSE)
            self.assertEqual(attributes["Included normal"], curses.A_NORMAL)
            self.assertEqual(attributes["Excluded"], curses.A_DIM)

    def test_settings_delete_requires_confirmation_and_refreshes_groups(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            database.save_group("Tillfällig")
            model = LearningModel(groups=["Tillfällig"])
            screen = FakeScreen([ord("d"), ord("q")], [b"yes"])
            with patch("expense_collector.cli.curses.curs_set"), patch(
                "expense_collector.cli.curses.echo"
            ), patch("expense_collector.cli.curses.noecho"):
                settings_screen(screen, database, model)
            self.assertEqual(database.group_names(), [])
            self.assertEqual(model.groups, [])

    def test_prompt_handles_long_labels_and_narrow_terminals(self) -> None:
        screen = FakeScreen([], [b"Bil"])
        screen.width = 20
        with patch("expense_collector.cli.curses.echo"), patch(
            "expense_collector.cli.curses.noecho"
        ), patch("expense_collector.cli.curses.curs_set"):
            self.assertEqual(
                curses_prompt(screen, "Group (" + ", ".join(["Kategori"] * 100) + ")", "Bil"),
                "Bil",
            )

    def test_prompt_enter_preserves_existing_value_but_blank_stays_blank(self) -> None:
        screen = FakeScreen([], [b"", b""])
        with patch("expense_collector.cli.curses.echo"), patch(
            "expense_collector.cli.curses.noecho"
        ), patch("expense_collector.cli.curses.curs_set"):
            self.assertEqual(curses_prompt(screen, "Group name", "Mat"), "Mat")
            self.assertEqual(curses_prompt(screen, "Parent name"), "")

    def test_review_sort_orders_amounts_and_groups(self) -> None:
        transactions = [
            Transaction(date(2025, 1, 1), "A", Decimal("200"), "VISA", group="Mat"),
            Transaction(date(2025, 1, 2), "B", Decimal("20"), "VISA", group="Resor"),
        ]
        sort_review_transactions(transactions, "amount", "asc")
        self.assertEqual([item.amount_sek for item in transactions], [Decimal("20"), Decimal("200")])
        sort_review_transactions(transactions, "group", "desc")
        self.assertEqual([item.group for item in transactions], ["Resor", "Mat"])
        with self.assertRaisesRegex(ValueError, "Sort field"):
            sort_review_transactions(transactions, "missing", "asc")
        with self.assertRaisesRegex(ValueError, "Sort direction"):
            sort_review_transactions(transactions, "date", "sideways")

    def test_classify_all_preserves_manual_rows_and_marks_suggestions(self) -> None:
        model = LearningModel()
        model.learn(
            Transaction(
                date=date(2025, 1, 1),
                description="COOP SODERMALM",
                amount_sek=Decimal("10"),
                source="VISA",
                group="Mat",
                included=False,
            )
        )
        predicted = Transaction(
            date=date(2025, 2, 1),
            description="COOP SODERMALM",
            amount_sek=Decimal("20"),
            source="VISA",
        )
        manual = Transaction(
            date=date(2025, 2, 2),
            description="COOP SODERMALM",
            amount_sek=Decimal("30"),
            source="VISA",
            group="Resor",
            included=True,
            manually_classified=True,
        )
        result = model.apply_suggestions([predicted, manual])
        self.assertEqual(result, {"applied": 1, "skipped_manual": 1})
        self.assertEqual((predicted.group, predicted.included), ("Mat", False))
        self.assertEqual((manual.group, manual.included), ("Resor", True))
        self.assertEqual(predicted.suggestion, "Mat")

    def test_enter_opens_details_without_classifying(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            run_id = database.start_run()
            transactions = [Transaction(date(2025, 1, 1), "COOP", Decimal("10"), "VISA")]
            database.save_import(run_id, "VISA", "statement.csv", transactions)
            screen = FakeScreen([10, ord("q")])
            with patch("expense_collector.cli.transaction_detail") as detail, patch(
                "expense_collector.cli.curses.curs_set"
            ):
                classify_screen(
                    screen,
                    transactions,
                    LearningModel(),
                    database,
                    run_id,
                    CollectorConfig(),
                    Path(temporary_directory) / "config.json",
                )
            detail.assert_called_once_with(screen, transactions[0])
            self.assertFalse(transactions[0].manually_classified)
            self.assertTrue(transactions[0].included)

    def test_transaction_filter_rejects_empty_owner_and_cardowner(self) -> None:
        selected = Transaction(date(2025, 1, 1), "COOP", Decimal("10"), "VISA")
        with self.assertRaisesRegex(ValueError, "selected transaction has no value"):
            build_transaction_filter(selected, ["owner"])
        with self.assertRaisesRegex(ValueError, "selected transaction has no value"):
            build_transaction_filter(selected, ["cardowner"])
        with self.assertRaisesRegex(ValueError, "selected transaction has no value"):
            build_transaction_filter(selected, ["description", "owner"])
        self.assertEqual(
            apply_transaction_filter(
                [selected],
                {"owner": ""},
                "contains",
                False,
            ),
            [],
        )
        self.assertTrue(selected.included)

    def test_transaction_filter_bulk_include_and_exclude(self) -> None:
        transactions = [
            Transaction(date(2025, 1, 1), "COOP BONDEGATAN", Decimal("10"), "VISA", group="Mat"),
            Transaction(date(2025, 1, 2), "COOP VINTERTULLEN", Decimal("20"), "VISA", group="Mat"),
            Transaction(date(2025, 1, 3), "APOTEKET", Decimal("30"), "MC", group="Hälsa"),
        ]
        criteria = build_transaction_filter(transactions[0], ["description", "source"])
        matches = apply_transaction_filter(transactions, criteria, "exact", False)
        self.assertEqual(len(matches), 1)
        self.assertFalse(transactions[0].included)
        self.assertTrue(transactions[0].manually_classified)
        self.assertTrue(transactions[0].learn_pending)

        broad = build_transaction_filter(transactions[0], ["group"])
        matches = apply_transaction_filter(transactions, broad, "exact", True)
        self.assertEqual(len(matches), 2)
        self.assertTrue(all(transaction.included for transaction in transactions[:2]))

        with self.assertRaisesRegex(ValueError, "Unknown filter field"):
            build_transaction_filter(transactions[0], ["missing"])
        with self.assertRaisesRegex(ValueError, "Filter match"):
            apply_transaction_filter(transactions, broad, "invalid", True)

    def test_description_and_comment_edits_persist_on_save(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            run_id = database.start_run()
            transaction = Transaction(date(2025, 1, 1), "Original", Decimal("10"), "VISA")
            database.save_import(run_id, "VISA", "statement.csv", [transaction])
            screen = FakeScreen([ord("d"), ord("c"), ord("q")], [b"Edited description", b"Review note"])
            with patch("expense_collector.cli.curses.curs_set"), patch(
                "expense_collector.cli.curses.echo"
            ), patch("expense_collector.cli.curses.noecho"):
                dirty = classify_screen(
                    screen,
                    [transaction],
                    LearningModel(),
                    database,
                    run_id,
                    CollectorConfig(),
                    Path(temporary_directory) / "config.json",
                )
            self.assertTrue(dirty)
            before = database.load_transactions(run_id)[0]
            self.assertEqual(before.description, "Original")
            self.assertEqual(before.comment, "")
            save_current_run(
                database,
                run_id,
                [transaction],
                LearningModel(),
                CollectorConfig(),
                Path(temporary_directory) / "config.json",
            )
            after = database.load_transactions(run_id)[0]
            self.assertEqual(after.description, "Edited description")
            self.assertEqual(after.comment, "Review note")

    def test_empty_description_edit_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            run_id = database.start_run()
            transaction = Transaction(date(2025, 1, 1), "Original", Decimal("10"), "VISA")
            database.save_import(run_id, "VISA", "statement.csv", [transaction])
            screen = FakeScreen([ord("d"), ord("q")], [b""])
            with patch("expense_collector.cli.curses.curs_set"), patch(
                "expense_collector.cli.curses.echo"
            ), patch("expense_collector.cli.curses.noecho"):
                classify_screen(
                    screen,
                    [transaction],
                    LearningModel(),
                    database,
                    run_id,
                    CollectorConfig(),
                    Path(temporary_directory) / "config.json",
                )
            self.assertEqual(transaction.description, "Original")

    def test_classification_keys_are_persisted_only_after_save(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database = CollectorDatabase(Path(temporary_directory) / "db")
            run_id = database.start_run()
            transactions = [
                Transaction(date(2025, 1, 1), "COOP", Decimal("10"), "VISA"),
                Transaction(date(2025, 1, 2), "ICA", Decimal("20"), "VISA"),
            ]
            database.save_import(run_id, "VISA", "statement.csv", transactions)
            screen = FakeScreen(
                [ord("g"), ord("x"), ord("i"), ord("c"), ord("s"), ord("p"), ord("q")],
                [b"new group", b"yes", b"", b"new group"],
            )
            with patch("expense_collector.cli.curses.curs_set"), patch(
                "expense_collector.cli.curses.echo"
            ), patch("expense_collector.cli.curses.noecho"):
                dirty = classify_screen(
                    screen,
                    transactions,
                    LearningModel(),
                    database,
                    run_id,
                    CollectorConfig(),
                    Path(temporary_directory) / "config.json",
                )
            self.assertTrue(dirty)
            stored_before_save = database.load_transactions(run_id)[0]
            self.assertEqual(stored_before_save.group, "")
            save_current_run(
                database,
                run_id,
                transactions,
                LearningModel(),
                CollectorConfig(),
                Path(temporary_directory) / "config.json",
            )
            stored = database.load_transactions(run_id)[0]
            self.assertEqual(stored.group, "new group")
            self.assertTrue(stored.split)
            self.assertEqual(stored.comment, "new group")


if __name__ == "__main__":
    unittest.main()
