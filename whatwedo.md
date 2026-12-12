# Expense Collector

## Product Goal

Provide a small Python terminal tool that consolidates personal or household card expenses into one reviewable table.

The tool should:

- Import AMEX, Mastercard (MC), and Visa exports from XLSX or CSV.
- Normalize purchases to SEK and exclude settlements/payment and currency-exchange records.
- Let the user include or exclude transactions one at a time.
- Persist reusable expense classes and learned inclusion/classification decisions.
- Store each run and its normalized transaction records in a local SQLite database by default.
- Support PostgreSQL or MySQL through the same repository layer when a database server is configured.
- Export a configurable consolidated table to CSV or XLSX.

This is an expense-review and classification tool, not an accounting, SIEM, or full financial automation platform.

## Inputs

### Supported Sources

- AMEX transaction exports
- Mastercard transaction exports
- Visa transaction exports

Real examples are kept in `examples/` and serve as parser fixtures.

### Source Mapping

Each provider has separate field mapping logic in `expense_collector/imports.py`:

- AMEX: `Datum`, `Beskrivning`, `Belopp`, member, and reference
- Interactive import and export path prompts use readline Tab completion, including `~` expansion and names containing spaces
- Mastercard: repeated `Datum`, `Specifikation`, `Valuta`, foreign amount, and `Belopp` sections
- Visa: transaction date, text, type, currency, original amount, and SEK amount

Unsupported or incomplete rows are skipped. Repeated provider headers, summary rows, and payments do not become expenses.

### Currency Rules

- Prefer the SEK amount supplied by the statement.
- Normalize purchases to positive amounts.
- Exclude payment/settlement descriptions and transaction types.
- Exclude explicit currency-exchange transaction types.
- If a source only provides a foreign amount, obtain a current SEK rate from Frankfurter.
- `--offline` prevents network-based FX lookup.

## Run Model

Every import session creates a persisted run.

A run is identified by the earliest and latest transaction dates after all imported sources are combined. For example, a run may be labelled:

```text
2024-01-03 through 2024-12-01
```

The active run remains in memory during terminal classification. Imports, date boundaries, transaction records, classes, and learning weights are persisted in the configured database.

## Default Storage

Initialization creates missing local settings:

```bash
expense-collector --initialize
```

Default paths:

- `~/.expenses/config.json`
- `~/.expenses/db`

Without `--force`, initialization never overwrites an existing file. With `--force`, the CLI requires an exact `yes` confirmation and then recreates both the configuration and database.

SQLite is the zero-setup backend. Local-file handling does not require connection credentials; server databases do.

## Database Configuration

`~/.expenses/config.json` is the only configuration file.

Local SQLite:

```json
{
  "database": {
    "backend": "sqlite",
    "path": "/home/user/.expenses/db"
  }
}
```

PostgreSQL:

```json
{
  "database": {
    "backend": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database": "expense_collector",
    "username": "expense_user",
    "password": "replace-me",
    "query": {"sslmode": "prefer"}
  }
}
```

MySQL:

```json
{
  "database": {
    "backend": "mysql",
    "host": "127.0.0.1",
    "port": 3306,
    "database": "expense_collector",
    "username": "expense_user",
    "password": "replace-me",
    "query": {"charset": "utf8mb4"}
  }
}
```

SQLAlchemy constructs the connection URL. Passwords are retained only in the config and redacted when database targets are displayed.

## Stored Objects

The database schema contains:

- `runs`: run ID, label, first/last transaction dates, counts, and timestamps
- `source_imports`: source provider, original file, import count, and timestamp
- `expense_classes`: reusable classification groups
- `transactions`: normalized transaction data and the current review state
- `learning_weights`: normalized merchant description, inclusion choice, class, and weight

Transactions are unique within a run by a stable fingerprint based on source, date, normalized description, SEK amount, and reference.

## Classification

The curses terminal view supports cursor movement and one-row decisions:

- Include or exclude
- Assign a group
- Add a comment
- Toggle split
- Set the `Owner` field, identifying who should have paid the expense

Manual choices update the run transaction immediately. Assigning an unknown group with `g` prompts for creation confirmation and an optional parent, then creates it in the hierarchy before assigning it. Pressing `s`/`save` snapshots the run and updates global learning weights from its manually classified rows. Repeated saved decisions increase the corresponding weight. Weights are not linked to individual runs. Future imports load and apply the learned weights before review, but suggestions are never mandatory and can be changed manually. Pressing Enter opens a read-only detail view without changing inclusion or learning state.

Review edits stay in memory until the user explicitly saves. Leaving review with changes prompts for save, discard, or cancel. The review screen supports `a` to apply persisted weights to all unreviewed rows, `f` to create a field-based include/exclude filter from the selected transaction; selected fields must contain values so an empty owner/cardowner cannot match every missing value, and `o` to sort by date, description, amount, group, owner, or source. Suggested results are marked with `*AI`; manually classified rows are never overwritten by classify-all. The interactive menu also supports explicit `save`, `list`, and `load` operations. It provides `t` for Settings, where users can inspect selected model strategies and manage hierarchical groups. Selected groups can be deleted after confirmation when they have no child groups. Existing transaction and learning-weight references are cleared atomically while the transaction/weight records remain intact. Group names preserve their original canonical language and spelling, including Swedish. Group identity is case-insensitive, so capitalization variants such as `Bil` and `bil` refer to the same group and legacy duplicates are merged. A `learn FILE` command imports `Beskrivning` and `Grupp` from XLSX/CSV; it trains grouping only and ignores status fields. Saving requires at least one transaction in memory. Listing filters out empty session runs. Loading a prior run by number or unique ID prefix restores its transactions and immediately reopens the classification screen.

The learning layer is local AutoML built on `scikit-learn`. It evaluates TF-IDF logistic regression and TF-IDF linear SGD classifiers with stratified cross-validation when there are enough labelled examples, then fits the stronger pipeline. With sparse or single-class data it falls back to exact normalized descriptions and weighted token overlap. This avoids requiring a hosted ML service while still adapting to repeated classifications.

## Export Contract

The default columns are:

| Datum | Beskrivning | Valuta | Belopp | Grupp | Kommentar 
|---|---|---|---|---|---|---|---|---|
| 2025-09-06 | Travel expense | SEK | 10976 | Resor m.m. | 

The order and selection are configured in `config.json`.

Additional columns can use fixed values or transaction templates:

```json
{
  "export": {
    "columns": ["Datum", "Beskrivning", "Belopp", "Källa", "Kostnadsställe"],
    "additional_columns": {
      "Källa": "{source}",
      "Kostnadsställe": "Privat"
    }
  }
}
```

CSV and XLSX use the same configured column definition. Exports can be ordered by any selected standard or additional column, ascending or descending. The sort default is stored under `export.sort`; interactive and batch exports can override it. Dates and numeric amounts use natural ordering, while blank values remain last.

## Module Structure

The installable `expense_collector` package separates concerns:

- `cli.py`: commands and terminal orchestration
- `config.py`: local/server settings, export schema, and weight location
- `models.py`: transaction data model and normalization helpers
- `imports.py`: provider parsers and FX behavior
- `classification.py`: suggestion and learning logic
- `database.py`: SQLAlchemy persistence abstraction
- `export.py`: configurable CSV/XLSX generation

`expense-collector-cli.py` is a compatibility entry point and should not contain application behavior.

## Delivery And Validation

- Python 3.12+
- pip/setuptools package with a console entry point
- SQLite, PostgreSQL, and MySQL database compatibility
- Unit and integration tests using the real example workbooks
- Target test coverage: at least 80% with statement and branch coverage

Run validation with:

```bash
python -m unittest discover -s tests -v
python -m coverage run --branch --source=expense_collector -m unittest discover -s tests
python -m coverage report -m
```
 