#!/usr/bin/env python3
from __future__ import annotations

import argparse
import curses
import logging
import os
import readline
import sys
from datetime import date
from pathlib import Path
from typing import Iterable

from tqdm import tqdm

from .classification import LearningModel
from .config import DEFAULT_CONFIG_PATH, DEFAULT_DATABASE_PATH, CollectorConfig
from .database import CollectorDatabase, RunRecord
from .export import export_transactions
from .imports import ExchangeRateService, deduplicate, import_learning_rows, import_transactions
from .models import SOURCES, ImportErrorDetail, Transaction, analyze_transactions, format_decimal

LOGGER = logging.getLogger(__name__)
LOG_LEVELS = ("DEBUG", "INFO", "WARN")


def configure_logging(level: str) -> None:
    numeric_level = getattr(logging, level.upper(), logging.WARNING)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


def parse_import_spec(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("use SOURCE=PATH, for example AMEX=statement.xlsx")
    source, path = value.split("=", 1)
    source = source.upper()
    if source not in SOURCES:
        raise argparse.ArgumentTypeError(f"source must be one of {', '.join(SOURCES)}")
    if not path.strip():
        raise argparse.ArgumentTypeError("the path after SOURCE= cannot be empty")
    return source, path


def load_inputs(
    specs: Iterable[tuple[str, str]],
    model: LearningModel,
    offline: bool,
    database: CollectorDatabase,
    run_id: str,
) -> list[Transaction]:
    rates = ExchangeRateService(enabled=not offline)
    transactions: list[Transaction] = []
    input_specs = list(specs)
    LOGGER.debug("Importing %d source files into run %s", len(input_specs), run_id)
    for source, path in tqdm(input_specs, disable=None, desc="Importing statements", unit="file"):
        LOGGER.debug("Reading %s statement from %s", source, path)
        imported = import_transactions(path, source, rates)
        model.apply_suggestions(imported)
        database.save_import(run_id, source, path, imported)
        transactions.extend(imported)
        LOGGER.info("Imported %d transactions from %s (%s)", len(imported), Path(path).name, source)
        print(f"Imported {len(imported):>4} transactions from {Path(path).name} ({source})")
    return deduplicate(transactions)


def load_learning_model(
    database: CollectorDatabase,
    config: CollectorConfig,
    config_path: Path,
) -> LearningModel:
    weights_path = config.weights_path(config_path)
    if weights_path is not None:
        model = LearningModel.load(weights_path)
        groups, _ = database.learning_state()
        model.groups = sorted(set([*model.groups, *groups]), key=str.casefold)
        return database.load_learning_artifacts(model)
    groups, examples = database.learning_state()
    model = LearningModel(examples, groups)
    return database.load_learning_artifacts(model)


def persist_weights(model: LearningModel, config: CollectorConfig, config_path: Path) -> None:
    weights_path = config.weights_path(config_path)
    if weights_path is not None:
        model.save(weights_path)


def batch_command(args: argparse.Namespace) -> int:
    config = CollectorConfig.load(args.config)
    database = CollectorDatabase(args.database or config.database.target)
    LOGGER.info("Using database %s", database.display_target)
    model = load_learning_model(database, config, args.config)
    LOGGER.debug("Loaded %d learned examples and %d groups", len(model.examples), len(model.groups))
    run_id = database.start_run()
    transactions = load_inputs(args.input, model, args.offline, database, run_id)
    if not transactions:
        raise ImportErrorDetail("No transactions were imported")
    output = export_transactions(
        transactions,
        args.output,
        config,
        sort_column=getattr(args, "sort", None),
        sort_direction=getattr(args, "sort_direction", None),
    )
    run = database.get_run(run_id)
    LOGGER.info("Stored run %s covering %s with %d transactions", run.id, run.label, run.transaction_count)
    print(f"Stored run {run.id}: {run.label} ({run.transaction_count} transactions)")
    print(f"Exported {sum(item.included for item in transactions)} transactions to {output}")
    return 0


def learn_command(args: argparse.Namespace) -> int:
    config = CollectorConfig.load(args.config)
    database = CollectorDatabase(args.database or config.database.target)
    model = load_learning_model(database, config, args.config)
    rows = import_learning_rows(args.file)
    for transaction in tqdm(rows, disable=None, desc="Learning groups", unit="row"):
        model.learn_group(transaction)
    database.save_learning_model(model)
    persist_weights(model, config, args.config)
    print(
        f"Learned {len(rows)} labelled rows into {len(model.groups)} groups; "
        f"group model: {model.model_strategies.get('group', 'deterministic')}."
    )
    return 0


def path_completions(text: str, state: int) -> str | None:
    raw_directory, partial_name = os.path.split(text)
    expanded_directory = os.path.expanduser(raw_directory or ".")
    try:
        names = sorted(Path(expanded_directory).iterdir(), key=lambda path: path.name.casefold())
    except OSError:
        return None
    matches = []
    for path in names:
        if not path.name.casefold().startswith(partial_name.casefold()):
            continue
        completion = os.path.join(raw_directory, path.name)
        if path.is_dir():
            completion += os.sep
        matches.append(completion)
    return matches[state] if state < len(matches) else None


def groups_export_command(args: argparse.Namespace) -> int:
    config = CollectorConfig.load(args.config)
    database = CollectorDatabase(args.database or config.database.target)
    path = database.export_groups(args.file)
    print(f"Exported {len(database.list_groups())} groups to {path}")
    return 0


def groups_import_command(args: argparse.Namespace) -> int:
    config = CollectorConfig.load(args.config)
    database = CollectorDatabase(args.database or config.database.target)
    count = database.import_groups(args.file)
    print(f"Imported {count} groups into {database.display_target}")
    return 0


def prompt_text(label: str, default: str = "", complete_paths: bool = False) -> str:
    suffix = f" [{default}]" if default else ""
    previous_completer = readline.get_completer()
    previous_delimiters = readline.get_completer_delims()
    if complete_paths:
        readline.set_completer(path_completions)
        readline.set_completer_delims("\t\n")
        readline.parse_and_bind("tab: menu-complete")
    try:
        value = input(f"{label}{suffix}: ").strip()
        return value or default
    finally:
        if complete_paths:
            readline.set_completer(previous_completer)
            readline.set_completer_delims(previous_delimiters)



def save_current_run(
    database: CollectorDatabase,
    run_id: str,
    transactions: list[Transaction],
    model: LearningModel,
    config: CollectorConfig,
    config_path: Path,
) -> int:
    if not transactions:
        raise ValueError("Import or load at least one transaction before saving")
    saved = database.save_run(run_id, transactions)
    classified = [transaction for transaction in transactions if transaction.learn_pending]
    for transaction in classified:
        model.learn(transaction)
    if classified:
        database.save_learning_model(model)
        persist_weights(model, config, config_path)
    for transaction in classified:
        transaction.learn_pending = False
    LOGGER.info(
        "Saved run %s with %d transactions and learned from %d classifications",
        run_id,
        saved,
        len(classified),
    )
    return saved


def settings_screen(
    screen: curses.window,
    database: CollectorDatabase,
    model: LearningModel,
) -> None:
    selected = 0
    message = ""
    curses.curs_set(0)
    screen.keypad(True)
    while True:
        groups = database.list_groups()
        height, width = screen.getmaxyx()
        screen.clear()
        screen.addstr(0, 0, " Settings "[: width - 1], curses.A_REVERSE)
        group_strategy = model.model_strategies.get("group", "not trained")
        inclusion_strategy = model.model_strategies.get("included", "not trained")
        screen.addstr(1, 0, f"Group model: {group_strategy} | Exclusion model: {inclusion_strategy}")
        screen.addstr(2, 0, f"Learned examples: {len(model.examples)} | Groups: {len(groups)}")
        screen.addstr(3, 0, "Groups")
        list_height = max(1, height - 8)
        selected = min(selected, max(0, len(groups) - 1))
        for row, index in enumerate(range(min(len(groups), list_height)), start=4):
            group = groups[index]
            prefix = "  " * int(group["depth"])
            label = f"{prefix}{'+' if group['parent_id'] is None else '-'} {group['name']}"
            attributes = curses.A_REVERSE if index == selected else curses.A_NORMAL
            screen.addstr(row, 0, label[: width - 1], attributes)
        screen.addstr(height - 3, 0, message[: width - 1])
        screen.addstr(
            height - 2,
            0,
            "up/down | a add | e edit | d delete | g select | x export | m import | q return"[: width - 1],
            curses.A_DIM,
        )
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), 27):
            return
        if key == curses.KEY_UP:
            selected = max(0, selected - 1)
        elif key == curses.KEY_DOWN:
            selected = min(max(0, len(groups) - 1), selected + 1)
        elif key == ord("a"):
            name = curses_prompt(screen, "Group name")
            parent = curses_prompt(screen, "Parent name (blank for root)")
            if name:
                try:
                    database.save_group(name, parent)
                    model.groups = database.group_names()
                    message = f"Added {name}"
                except ValueError as exc:
                    message = str(exc)
        elif key == ord("e") and groups:
            current = groups[selected]
            name = curses_prompt(screen, "Group name", str(current["name"]))
            parent_names = {
                int(group["id"]): str(group["name"])
                for group in groups
                if group["id"]
            }
            current_parent = parent_names.get(current["parent_id"], "")
            parent = curses_prompt(screen, "Parent name (blank for root)", current_parent)
            try:
                database.save_group(
                    name,
                    parent,
                    int(current["id"]),
                    int(current["sort_order"]),
                )
                model.groups = database.group_names()
                message = f"Updated {name}"
            except ValueError as exc:
                message = str(exc)
        elif key == ord("d") and groups:
            current = groups[selected]
            confirmation = curses_prompt(
                screen,
                f"Delete {current['name']}? Type yes",
            ).casefold()
            if confirmation != "yes":
                message = "Deletion cancelled"
                continue
            try:
                deleted = database.delete_group(int(current["id"]))
                model.groups = database.group_names()
                selected = max(0, selected - 1)
                message = f"Deleted {deleted}"
            except ValueError as exc:
                message = str(exc)
        elif key == ord("x"):
            path = curses_prompt(screen, "Export groups to", "groups.json")
            try:
                exported = database.export_groups(path)
                model.groups = database.group_names()
                message = f"Exported groups to {exported}"
            except (OSError, ValueError) as exc:
                message = str(exc)
        elif key == ord("m"):
            path = curses_prompt(screen, "Import groups from", "groups.json")
            try:
                count = database.import_groups(path)
                model.groups = database.group_names()
                message = f"Imported {count} groups"
            except (OSError, ValueError) as exc:
                message = str(exc)
        elif key == ord("g"):
            name = curses_prompt(screen, "Group to inspect", model.groups[0] if model.groups else "")
            matches = [group for group in groups if str(group["name"]).casefold() == name.casefold()]
            if matches:
                selected = groups.index(matches[0])
                message = f"Selected {name}"
            else:
                message = f"Unknown group {name!r}"


def resolve_unsaved_progress(
    dirty: bool,
    database: CollectorDatabase,
    run_id: str,
    transactions: list[Transaction],
    model: LearningModel,
    config: CollectorConfig,
    config_path: Path,
) -> str:
    if not dirty:
        return "unchanged"
    choice = prompt_text("Unsaved progress: save, discard, or cancel", "cancel").casefold()
    if choice in {"save", "s", "yes", "y"}:
        save_current_run(database, run_id, transactions, model, config, config_path)
        return "saved"
    if choice in {"discard", "d", "no", "n"}:
        return "discarded"
    return "cancel"


def printable_runs(database: CollectorDatabase) -> list[RunRecord]:
    runs = [run for run in database.list_runs() if run.transaction_count > 0]
    if not runs:
        print("No saved runs found.")
    for index, run in enumerate(runs, start=1):
        print(
            f"{index:>3}. {run.label} | {run.transaction_count} transactions | "
            f"{run.id[:12]} | {run.started_at}"
        )
    return runs


def select_saved_run(database: CollectorDatabase) -> RunRecord | None:
    runs = printable_runs(database)
    if not runs:
        return None
    selection = prompt_text("Run number or ID prefix")
    if selection.isdigit():
        index = int(selection)
        if 1 <= index <= len(runs):
            return runs[index - 1]
    matches = [run for run in runs if run.id.startswith(selection)]
    if len(matches) == 1:
        return matches[0]
    raise ValueError("Select one valid run number or a unique ID prefix")


def interactive_import(
    model: LearningModel,
    offline: bool,
    database: CollectorDatabase,
    run_id: str,
) -> list[Transaction]:
    path = prompt_text("Statement path", complete_paths=True)
    source = prompt_text("Source (AMEX/MC/VISA)").upper()
    return load_inputs([(source, path)], model, offline, database, run_id)


def curses_prompt(screen: curses.window, label: str, initial: str = "") -> str:
    height, width = screen.getmaxyx()
    prompt_row = height - 2
    screen.move(prompt_row, 0)
    screen.clrtoeol()
    prompt = f"{label}: {initial}"
    screen.addstr(prompt_row, 0, prompt[: max(0, width - 1)])
    input_column = min(max(0, width - 2), len(label) + 2)
    screen.move(prompt_row, input_column)
    curses.echo()
    curses.curs_set(1)
    try:
        max_length = max(1, width - input_column - 1)
        encoded = screen.getstr(prompt_row, input_column, max_length)
        entered = encoded.decode("utf-8").strip()
        return entered or initial
    except (UnicodeDecodeError, curses.error):
        return initial
    finally:
        curses.noecho()
        curses.curs_set(0)


REVIEW_SORT_FIELDS = {
    "date": "Date",
    "description": "Description",
    "amount": "Amount SEK",
    "group": "Group",
    "owner": "Owner",
    "source": "Source",
}
FILTER_FIELDS = {
    "date": "date",
    "description": "description",
    "amount": "amount_sek",
    "source": "source",
    "currency": "original_currency",
    "reference": "reference",
    "cardholder": "cardholder",
    "group": "group",
    "owner": "owner",
    "cardowner": "owner",
    "status": "status",
}


def build_transaction_filter(
    transaction: Transaction,
    field_names: Iterable[str],
) -> dict[str, str]:
    criteria: dict[str, str] = {}
    for raw_field in field_names:
        field = raw_field.strip().casefold()
        if not field:
            continue
        if field not in FILTER_FIELDS:
            raise ValueError(f"Unknown filter field {field!r}; choose one of: {', '.join(FILTER_FIELDS)}")
        value = str(getattr(transaction, FILTER_FIELDS[field]) or "").strip()
        if not value:
            raise ValueError(f"Cannot filter on {field!r}: the selected transaction has no value")
        criteria[field] = value
    if not criteria:
        raise ValueError("Select at least one filter field")
    return criteria


def transaction_filter_matches(
    transaction: Transaction,
    criteria: dict[str, str],
    match_mode: str,
) -> bool:
    if match_mode not in {"exact", "contains"}:
        raise ValueError("Filter match must be 'exact' or 'contains'")
    for field, expected in criteria.items():
        actual = str(getattr(transaction, FILTER_FIELDS[field]) or "").strip()
        if not actual or not expected:
            return False
        if match_mode == "exact":
            if actual.casefold() != expected.casefold():
                return False
        elif expected.casefold() not in actual.casefold():
            return False
    return True


def apply_transaction_filter(
    transactions: Iterable[Transaction],
    criteria: dict[str, str],
    match_mode: str,
    included: bool,
) -> list[Transaction]:
    matches = [
        transaction
        for transaction in transactions
        if transaction_filter_matches(transaction, criteria, match_mode)
    ]
    for transaction in matches:
        transaction.included = included
        transaction.manually_classified = True
        transaction.learn_pending = True
    return matches


def sort_review_transactions(
    transactions: list[Transaction],
    field: str,
    direction: str,
) -> None:
    field = field.casefold()
    if field not in REVIEW_SORT_FIELDS:
        raise ValueError(f"Sort field must be one of: {', '.join(REVIEW_SORT_FIELDS)}")
    if direction not in {"asc", "desc"}:
        raise ValueError("Sort direction must be 'asc' or 'desc'")
    attribute = "amount_sek" if field == "amount" else field
    transactions.sort(
        key=lambda transaction: (
            str(getattr(transaction, attribute) or "").strip().casefold()
            if field not in {"date", "amount"}
            else getattr(transaction, attribute),
            transaction.description.casefold(),
        ),
        reverse=direction == "desc",
    )


def transaction_detail(
    screen: curses.window,
    transaction: Transaction,
) -> None:
    height, width = screen.getmaxyx()
    screen.clear()
    screen.addstr(0, 0, " Transaction details "[: width - 1], curses.A_REVERSE)
    rows = (
        ("Date", transaction.date.isoformat()),
        ("Description", transaction.description),
        ("Amount SEK", str(transaction.amount_sek)),
        ("Source", transaction.source),
        ("Original currency", transaction.original_currency),
        ("Original amount", "" if transaction.original_amount is None else str(transaction.original_amount)),
        ("Reference", transaction.reference),
        ("Cardholder", transaction.cardholder),
        ("Included", "ja" if transaction.included else "nej"),
        ("Group", transaction.group),
        ("Comment", transaction.comment),
        ("Split", "ja" if transaction.split else "nej"),
        ("Owner", transaction.owner),
        ("Status", transaction.status),
        ("Suggestion", transaction.suggestion),
        ("Manual classification", "ja" if transaction.manually_classified else "nej"),
    )
    for row_index, (label, value) in enumerate(rows, start=2):
        if row_index >= height - 2:
            break
        screen.addstr(row_index, 0, f"{label:22} {value}"[: width - 1])
    screen.addstr(
        height - 1,
        0,
        "Press any key to return; classify this row from the list with i/x/g/c/s/p",
        curses.A_DIM,
    )
    screen.refresh()
    screen.getch()


def assign_group_interactively(
    screen: curses.window,
    database: CollectorDatabase,
    model: LearningModel,
    initial: str,
) -> str | None:
    entered = curses_prompt(screen, "Group", initial).strip()
    if not entered:
        return ""
    existing = next(
        (group for group in database.group_names() if group.casefold() == entered.casefold()),
        None,
    )
    if existing is not None:
        return existing
    confirmation = curses_prompt(
        screen,
        f"Create group {entered!r}? Type yes",
    ).casefold()
    if confirmation != "yes":
        return None
    parent = curses_prompt(screen, "Parent group (blank for root)").strip()
    database.save_group(entered, parent)
    model.groups = database.group_names()
    return next(
        (group for group in model.groups if group.casefold() == entered.casefold()),
        entered,
    )


def classify_screen(
    screen: curses.window,
    transactions: list[Transaction],
    model: LearningModel,
    database: CollectorDatabase,
    run_id: str,
    config: CollectorConfig,
    config_path: Path,
) -> bool:
    selected = 0
    offset = 0
    sort_field = "date"
    sort_direction = "desc"
    last_classification = ""
    dirty = False
    curses.curs_set(0)
    screen.keypad(True)

    while True:
        height, width = screen.getmaxyx()
        if height < 8 or width < 45:
            screen.clear()
            screen.addstr(0, 0, "Terminal too small; resize to at least 45x8.")
            screen.refresh()
            key = screen.getch()
            if key in (ord("q"), 27):
                return dirty
            continue

        screen.clear()
        screen.addstr(0, 0, " Expense classification "[: width - 1], curses.A_REVERSE)
        screen.addstr(
            1,
            0,
            f"{len(transactions)} transactions | sort: {sort_field} {sort_direction} | "
            f"{last_classification or 'weights ready'}",
        )
        list_height = height - 6
        if selected < offset:
            offset = selected
        elif selected >= offset + list_height:
            offset = selected - list_height + 1

        for row, index in enumerate(range(offset, min(len(transactions), offset + list_height)), start=3):
            transaction = transactions[index]
            mark = "x" if not transaction.included else "+"
            group = f" [{transaction.group}]" if transaction.group else ""
            suggested = " *AI" if transaction.suggestion and not transaction.manually_classified else ""
            value = f"{mark} {transaction.date.isoformat()} {transaction.amount_sek:>10.2f} {transaction.description}{group}{suggested}"
            if index == selected:
                attributes = curses.A_REVERSE
            elif not transaction.included:
                attributes = curses.A_DIM
            else:
                attributes = curses.A_NORMAL
            screen.addstr(row, 0, value[: width - 1], attributes)

        current = transactions[selected]
        help_line = "a classify all | f filter | o sort | i include | x exclude | g group | d description | c comment | Enter review"
        detail = (
            f"Source: {current.source} | Valuta: {current.original_currency} | "
            f"Split: {'ja' if current.split else 'nej'} | Owner: {current.owner or '-'}"
        )
        screen.addstr(height - 3, 0, detail[: width - 1])
        screen.addstr(height - 2, 0, help_line[: width - 1], curses.A_DIM)
        screen.refresh()

        key = screen.getch()
        if key in (ord("q"), 27):
            return dirty
        if key == curses.KEY_UP:
            selected = max(0, selected - 1)
        elif key == curses.KEY_DOWN:
            selected = min(len(transactions) - 1, selected + 1)
        elif key == curses.KEY_PPAGE:
            selected = max(0, selected - list_height)
        elif key == curses.KEY_NPAGE:
            selected = min(len(transactions) - 1, selected + list_height)
        elif key == ord("a"):
            result = model.apply_suggestions(transactions)
            dirty = dirty or result["applied"] > 0
            last_classification = (
                f"classified {result['applied']} with saved weights; "
                f"kept {result['skipped_manual']} manual"
            )
        elif key == ord("f"):
            selected_fields = curses_prompt(
                screen,
                f"Filter fields ({', '.join(FILTER_FIELDS)})",
                "description",
            )
            match_mode = curses_prompt(
                screen,
                "Match (exact/contains)",
                "exact",
            ).casefold()
            action = curses_prompt(
                screen,
                "Action (include/exclude)",
                "exclude",
            ).casefold()
            try:
                criteria = build_transaction_filter(current, selected_fields.split(","))
                if action not in {"include", "exclude"}:
                    raise ValueError("Filter action must be 'include' or 'exclude'")
                matches = apply_transaction_filter(
                    transactions,
                    criteria,
                    match_mode,
                    action == "include",
                )
                dirty = dirty or bool(matches)
                last_classification = (
                    f"filter {action}d {len(matches)} row(s); "
                    f"fields: {', '.join(criteria)}"
                )
            except ValueError as exc:
                last_classification = str(exc)
        elif key == ord("o"):
            sort_field = curses_prompt(
                screen,
                f"Sort ({', '.join(REVIEW_SORT_FIELDS)})",
                sort_field,
            ).casefold()
            sort_direction = curses_prompt(
                screen,
                "Direction (asc/desc)",
                sort_direction,
            ).casefold()
            try:
                sort_review_transactions(transactions, sort_field, sort_direction)
                selected = 0
                offset = 0
            except ValueError as exc:
                last_classification = str(exc)
        elif key in (ord("x"), ord("e")):
            current.included = False
            current.manually_classified = True
            current.learn_pending = True
            dirty = True
        elif key in (10, curses.KEY_ENTER):
            transaction_detail(screen, current)
        elif key in (ord("i"), ord("+")):
            current.included = True
            current.manually_classified = True
            current.learn_pending = True
            dirty = True
        elif key == ord("g"):
            try:
                group = assign_group_interactively(screen, database, model, current.group)
                if group is None:
                    last_classification = "Group creation cancelled"
                    continue
                current.group = group
                current.included = True
                current.manually_classified = True
                current.learn_pending = True
                dirty = True
            except ValueError as exc:
                last_classification = str(exc)
        elif key == ord("d"):
            description = curses_prompt(screen, "Description", current.description).strip()
            if not description:
                last_classification = "Description cannot be empty"
                continue
            current.description = description
            dirty = True
        elif key == ord("c"):
            current.comment = curses_prompt(screen, "Comment", current.comment)
            dirty = True
        elif key == ord("s"):
            current.split = not current.split
            dirty = True
        elif key == ord("p"):
            current.owner = curses_prompt(screen, "Owner", current.owner)
            dirty = True


def analysis_lines(
    transactions: list[Transaction],
    groups: list[dict[str, object]],
    include_excluded: bool,
) -> list[str]:
    scope = transactions if include_excluded else [item for item in transactions if item.included]
    analysis = analyze_transactions(scope, groups)
    excluded_total = sum(1 for item in transactions if not item.included)
    lines = [
        f"TOTAL  rows={analysis.overall.count:<4} amount={format_decimal(analysis.overall.amount):>12} SEK"
    ]
    if not include_excluded:
        lines.append(f"Excluded hidden: {excluded_total}")
    lines.append("")
    lines.append("BY SOURCE")
    for source, total in analysis.by_source.items():
        lines.append(
            f"  {source:<12} rows={total.count:<4} amount={format_decimal(total.amount):>12} SEK"
        )
    lines.append("")
    lines.append("BY GROUP / SUBGROUP")
    group_by_name = {str(group["name"]).casefold(): group for group in groups}
    group_order = {str(group["name"]).casefold(): index for index, group in enumerate(groups)}
    present_groups = set(analysis.by_group)
    for group in groups:
        name = str(group["name"])
        if name not in present_groups and name not in analysis.group_rollups:
            continue
        direct = analysis.by_group.get(name)
        rollup = analysis.group_rollups.get(name)
        total = direct or rollup
        if total is None:
            continue
        prefix = "  " * (int(group.get("depth", 0)) + 1)
        marker = "+" if group.get("parent_id") is None else "-"
        own = direct.count if direct else 0
        rolled = rollup.count if rollup else own
        amount = rollup.amount if rollup else total.amount
        lines.append(
            f"{prefix}{marker} {name:<28} own={own:<4} subtotal={rolled:<4} "
            f"amount={format_decimal(amount):>12} SEK"
        )
    ungrouped = analysis.by_group.get("Ungruppiert")
    if ungrouped:
        lines.append(
            f"  - {'Ungruppiert':<28} own={ungrouped.count:<4} subtotal={ungrouped.count:<4} "
            f"amount={format_decimal(ungrouped.amount):>12} SEK"
        )
    lines.append("")
    lines.append("BY SOURCE + GROUP")
    for (source, group), total in analysis.by_source_group.items():
        lines.append(
            f"  {source:<10} {group:<25} rows={total.count:<4} "
            f"amount={format_decimal(total.amount):>12} SEK"
        )
    return lines


def analysis_screen(
    screen: curses.window,
    transactions: list[Transaction],
    database: CollectorDatabase,
) -> None:
    include_excluded = False
    offset = 0
    groups = database.list_groups()
    curses.curs_set(0)
    screen.keypad(True)
    while True:
        height, width = screen.getmaxyx()
        lines = analysis_lines(transactions, groups, include_excluded)
        screen.clear()
        scope = "included + excluded" if include_excluded else "included only"
        screen.addstr(0, 0, f" Transaction analysis ({scope}) "[: width - 1], curses.A_REVERSE)
        visible_height = max(1, height - 3)
        offset = min(offset, max(0, len(lines) - visible_height))
        for row, line in enumerate(lines[offset : offset + visible_height], start=1):
            screen.addstr(row, 0, line[: max(0, width - 1)])
        screen.addstr(
            height - 1,
            0,
            "up/down page up/down scroll | e show/hide excluded | q return"[: max(0, width - 1)],
            curses.A_DIM,
        )
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), 27):
            return
        if key == curses.KEY_UP:
            offset = max(0, offset - 1)
        elif key == curses.KEY_DOWN:
            offset = min(max(0, len(lines) - visible_height), offset + 1)
        elif key == curses.KEY_PPAGE:
            offset = max(0, offset - visible_height)
        elif key == curses.KEY_NPAGE:
            offset = min(max(0, len(lines) - visible_height), offset + visible_height)
        elif key == ord("e"):
            include_excluded = not include_excluded
            offset = 0


def export_interactive(transactions: list[Transaction], config: CollectorConfig) -> Path:
    default_path = f"artifacts/{date.today():%Y-%m}/expenses_{date.today():%Y-%m-%d}.xlsx"
    path = prompt_text("Export path (.csv/.xlsx)", default_path, complete_paths=True)
    sort_column = prompt_text(
        f"Sort column ({', '.join(config.export_columns)})",
        config.sort_column,
    )
    sort_direction = prompt_text("Sort direction (asc/desc)", config.sort_direction)
    return export_transactions(
        transactions,
        path,
        config,
        sort_column=sort_column,
        sort_direction=sort_direction,
    )


def run_command(args: argparse.Namespace) -> int:
    config = CollectorConfig.load(args.config)
    database = CollectorDatabase(args.database or config.database.target)
    LOGGER.info("Using database %s", database.display_target)
    model = load_learning_model(database, config, args.config)
    LOGGER.debug("Loaded %d learned examples and %d groups", len(model.examples), len(model.groups))
    run_id = database.start_run()
    transactions = load_inputs(args.input, model, args.offline, database, run_id)
    dirty = False

    while True:
        run = database.get_run(run_id)
        print("\nExpense Collector")
        print(f"Run: {run.label} | Transactions in memory: {len(transactions)}")
        print(f"Database: {database.display_target}")
        print("[i] import  [c] classify  [a] analysis  [s] save  [l] list  [r] load  [e] export  [t] settings  [q] quit")
        choice = input("> ").strip().casefold()
        try:
            if choice == "i":
                transactions = deduplicate(
                    [*transactions, *interactive_import(model, args.offline, database, run_id)]
                )
            elif choice == "c":
                if not transactions:
                    print("Import at least one statement first.")
                    continue
                review_dirty = bool(
                    curses.wrapper(
                        classify_screen,
                        transactions,
                        model,
                        database,
                        run_id,
                        config,
                        args.config,
                    )
                )
                dirty = review_dirty or dirty
                if review_dirty:
                    outcome = resolve_unsaved_progress(
                        dirty, database, run_id, transactions, model, config, args.config
                    )
                    if outcome == "saved":
                        dirty = False
                    elif outcome == "discarded":
                        transactions[:] = database.load_transactions(run_id)
                        dirty = False
            elif choice in ("a", "analysis"):
                if not transactions:
                    print("Import or load transactions before opening analysis.")
                    continue
                curses.wrapper(analysis_screen, transactions, database)
            elif choice in ("s", "save"):
                saved = save_current_run(
                    database,
                    run_id,
                    transactions,
                    model,
                    config,
                    args.config,
                )
                dirty = False
                print(f"Saved run {run_id}: {saved} transactions")
            elif choice in ("l", "list"):
                printable_runs(database)
            elif choice in ("r", "load"):
                if resolve_unsaved_progress(
                    dirty, database, run_id, transactions, model, config, args.config
                ) == "cancel":
                    continue
                dirty = False
                selected = select_saved_run(database)
                if selected is None:
                    continue
                if run_id != selected.id:
                    database.delete_run_if_empty(run_id)
                run_id = selected.id
                transactions = database.load_transactions(run_id)
                print(f"Loaded run {run_id}: {selected.label} ({len(transactions)} transactions)")
                review_dirty = bool(
                    curses.wrapper(
                        classify_screen,
                        transactions,
                        model,
                        database,
                        run_id,
                        config,
                        args.config,
                    )
                )
                dirty = review_dirty or dirty
                if review_dirty:
                    outcome = resolve_unsaved_progress(
                        dirty, database, run_id, transactions, model, config, args.config
                    )
                    if outcome == "saved":
                        dirty = False
                    elif outcome == "discarded":
                        transactions[:] = database.load_transactions(run_id)
                        dirty = False
            elif choice in ("t", "settings"):
                curses.wrapper(settings_screen, database, model)
                model.groups = database.group_names()
            elif choice in ("e", "export"):
                if not transactions:
                    print("Import, load, or classify at least one statement first.")
                    continue
                output = export_interactive(transactions, config)
                print(f"Exported {sum(item.included for item in transactions)} transactions to {output}")
            elif choice in ("q", "quit", "exit"):
                if resolve_unsaved_progress(
                    dirty, database, run_id, transactions, model, config, args.config
                ) == "cancel":
                    continue
                database.delete_run_if_empty(run_id)
                print(f"Session ended; saved data remains in {database.display_target}.")
                return 0
            else:
                print("Choose i, c, a, s, l, r, e, t, or q.")
        except (ImportErrorDetail, OSError, ValueError) as exc:
            LOGGER.warning("%s", exc)
            print(f"Error: {exc}", file=sys.stderr)


def initialize_settings(force: bool = False) -> int:
    config_path = DEFAULT_CONFIG_PATH.expanduser().resolve()
    database_path = DEFAULT_DATABASE_PATH.expanduser().resolve()

    if force:
        try:
            confirmation = input(
                f"Overwrite both {config_path} and {database_path}? Type 'yes' to continue: "
            ).strip()
        except EOFError:
            confirmation = ""
        if confirmation != "yes":
            print("Initialization cancelled; existing files were not changed.")
            return 1

    config_path.parent.mkdir(parents=True, exist_ok=True)
    if force or not config_path.exists():
        CollectorConfig().validated().save(config_path)
        print(f"Created configuration: {config_path}")
    else:
        print(f"Configuration already exists: {config_path}")

    if database_path.exists() and force:
        if database_path.is_file():
            database_path.unlink()
        else:
            raise ImportErrorDetail(f"Cannot replace database path because it is not a file: {database_path}")
    if database_path.exists():
        print(f"Database already exists: {database_path}")
    else:
        CollectorDatabase(database_path)
        print(f"Created database: {database_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import, classify, and consolidate AMEX, Mastercard, and Visa statements."
    )
    parser.add_argument(
        "--initialize",
        action="store_true",
        help="create ~/.expenses/config.json and ~/.expenses/db if missing",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="with --initialize, confirm before overwriting config and database files",
    )
    parser.add_argument("--log", choices=LOG_LEVELS, default="WARN", help="logging level (default: WARN)")
    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run", help="open the interactive import/classify/export session")
    run_parser.add_argument("--input", action="append", type=parse_import_spec, default=[], metavar="SOURCE=PATH")
    run_parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="JSON settings file")
    run_parser.add_argument(
        "--database", default=None, help="override the configured database file or SQLAlchemy URL"
    )
    run_parser.add_argument("--offline", action="store_true", help="do not query live FX rates")
    run_parser.add_argument("--log", choices=LOG_LEVELS, default=argparse.SUPPRESS, help="logging level")
    run_parser.set_defaults(handler=run_command)

    batch_parser = subparsers.add_parser("batch", help="import and export without the cursor interface")
    batch_parser.add_argument("--input", action="append", type=parse_import_spec, required=True, metavar="SOURCE=PATH")
    batch_parser.add_argument("--output", required=True, help="consolidated .csv or .xlsx output path")
    batch_parser.add_argument("--sort", help="export column to sort by")
    batch_parser.add_argument("--sort-direction", choices=("asc", "desc"), help="sort direction")
    batch_parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="JSON settings file")
    batch_parser.add_argument(
        "--database", default=None, help="override the configured database file or SQLAlchemy URL"
    )
    batch_parser.add_argument("--offline", action="store_true", help="do not query live FX rates")
    batch_parser.add_argument("--log", choices=LOG_LEVELS, default=argparse.SUPPRESS, help="logging level")
    batch_parser.set_defaults(handler=batch_command)

    learn_parser = subparsers.add_parser(
        "learn",
        help="train group classification weights from a labelled XLSX or CSV dump",
    )
    learn_parser.add_argument("file", type=Path, help="file containing Beskrivning and Grupp columns")
    learn_parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="JSON settings file")
    learn_parser.add_argument(
        "--database", default=None, help="override the configured database file or SQLAlchemy URL"
    )
    learn_parser.add_argument("--log", choices=LOG_LEVELS, default=argparse.SUPPRESS, help="logging level")
    learn_parser.set_defaults(handler=learn_command)

    groups_parser = subparsers.add_parser("groups", help="import or export the group hierarchy")
    group_actions = groups_parser.add_subparsers(dest="groups_action", required=True)
    groups_export = group_actions.add_parser("export", help="export groups to versioned JSON")
    groups_export.add_argument("file", type=Path, help="destination JSON file")
    groups_export.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    groups_export.add_argument("--database", default=None)
    groups_export.add_argument("--log", choices=LOG_LEVELS, default=argparse.SUPPRESS)
    groups_export.set_defaults(handler=groups_export_command)
    groups_import = group_actions.add_parser("import", help="import/upsert groups from versioned JSON")
    groups_import.add_argument("file", type=Path, help="source JSON file")
    groups_import.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    groups_import.add_argument("--database", default=None)
    groups_import.add_argument("--log", choices=LOG_LEVELS, default=argparse.SUPPRESS)
    groups_import.set_defaults(handler=groups_import_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        arguments = ["run"]
    args = parser.parse_args(arguments)
    configure_logging(args.log)
    if args.force and not args.initialize:
        parser.error("--force can only be used with --initialize")
    if args.initialize:
        return initialize_settings(args.force)
    if not hasattr(args, "handler"):
        parser.print_help()
        return 2
    try:
        return args.handler(args)
    except (ImportErrorDetail, OSError) as exc:
        LOGGER.error("%s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
