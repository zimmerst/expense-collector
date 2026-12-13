# Expense Collector

Expense Collector is a Python 3.12+ terminal tool for importing AMEX, Mastercard, and Visa statements, normalizing transactions to SEK, classifying expenses, learning repeated decisions, and producing consolidated CSV or XLSX exports.

It is designed for a single user or small local workflow. Runs and transaction records are persisted, while the active session is still held in memory for responsive terminal editing.

## Install

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

Development install:

```bash
python -m pip install -e .
```

SQLite is included with Python and is the default backend. SQLAlchemy is the database abstraction layer, and `scikit-learn` provides the local AutoML classifiers. PostgreSQL and MySQL drivers are optional:

```bash
python -m pip install '.[postgresql]'
python -m pip install '.[mysql]'
```

Installation provides `expense-collector`. The repository launcher [expense-collector-cli.py](expense-collector-cli.py) is retained for direct development use. Long batch operations display `tqdm` progress bars on interactive terminals and disable them automatically in redirected output.

## Initialize Settings

Create the canonical local settings directory:

```bash
expense-collector --initialize
```

This creates missing files:

- `~/.expenses/config.json`
- `~/.expenses/db`

Initialization does not overwrite existing files. To deliberately reset both files, use:

```bash
expense-collector --initialize --force
```

Forced initialization asks for an exact `yes` confirmation. A cancelled or refused prompt leaves the configuration and database untouched.

## Workflow

Start an empty interactive session:

```bash
expense-collector run
```

Import statements at startup:

```bash
expense-collector run \
  --input AMEX=examples/amex.xlsx \
  --input MC=examples/mastercard.xlsx \
  --input VISA=examples/visa.xlsx
```

The interactive menu supports:

- `i`: import another file and identify it as AMEX, MC, or VISA; path prompts support Tab completion for `~/`, directories, and files
- `c`: classify transactions using arrow keys and Page Up/Page Down
- `a`: open analysis for the current in-memory scope, with source, group/subgroup, and source+group totals; press `e` to include/exclude records
- `s`: save all current in-memory transaction changes to the active run
- `l`: list persisted runs
- `r`: load a previous run by number or ID prefix and reopen it in the classifier
- `e`: export the current run
- `t`: open Settings to inspect model strategies and manage hierarchical groups
- `q`: leave the session

Classification controls:

- `Enter`: open the selected transaction detail view without changing its classification
- `a`: apply persisted weights to every unreviewed transaction in the current run
- `f`: create a filter from the selected row, choose comma-separated non-empty fields (`cardowner` aliases `owner`) and exact/contains matching, then bulk include or exclude all matches
- `o`: sort the review list by date, description, amount, group, owner, or source, ascending or descending
- `i`: include a transaction
- `x`: exclude a transaction
- `g`: assign a group/class; unknown names prompt for confirmation and an optional parent group
- `d`: edit the transaction description
- `c`: edit the comment
- `s`: toggle `split`
- `p`: edit `Owner`

## Batch Export

```bash
expense-collector batch \
  --input AMEX=examples/amex.xlsx \
  --input MC=examples/mastercard.xlsx \
  --input VISA=examples/visa.xlsx \
  --output artifacts/expenses.xlsx \
  --sort Belopp \
  --sort-direction desc
```

Batch mode imports all files, applies persisted learning suggestions, stores a dated run, and exports included transactions. Use `--offline` to prohibit live foreign-exchange requests.

Both commands accept `--config PATH`, `--database TARGET`, and `--log DEBUG|INFO|WARN`. The database argument overrides the configured backend for that invocation and can be a local file path or SQLAlchemy URL. Logging defaults to `WARN`; `INFO` reports completed import/training/export operations and `DEBUG` adds input paths, row counts, and model-selection detail. `--log` can be placed before or after the command name.

## Train From A Data Dump

```bash
expense-collector learn examples/transactions.xlsx
```

The learning file must contain `Beskrivning` and `Grupp` columns. Only `Grupp` is used as the target label; `klar`, `prelim`, `ny`, `Status`, and other fields do not train inclusion/exclusion. Repeated descriptions increase group weights, and the selected fitted group model is persisted for later runs.

## Hierarchical Groups

Open Settings with `t` from the main menu. It shows the current group and exclusion model strategies, learned-example count, and a group tree. Groups can be added as roots or assigned to an existing parent, and existing groups can be renamed or moved. Select a leaf group and press `d`, then type `yes`, to delete it. Deletion is blocked while the group has children. Assigned transactions and learned weights remain intact, but their group reference is cleared. Names preserve the canonical display spelling, including Swedish spelling and accents. Group identity is case-insensitive, so `Bil` and `bil` resolve to one group; the first existing spelling is retained. Existing case-only duplicates are merged automatically on database open.

Example hierarchy:

```text
Mat & Dryck
  - Livsmedel
  - Restaurang
```

Transactions and learning weights continue to reference the leaf/full class names, so hierarchy changes do not break model IDs. Cycles and duplicate names are rejected.

## Configuration

`~/.expenses/config.json` is the only application configuration file. Initialization writes defaults equivalent to:

```json
{
  "version": 1,
  "database": {
    "backend": "sqlite",
    "path": "/home/user/.expenses/db"
  },
  "weights_location": "database:learning_weights",
  "source_types": ["AMEX", "MC", "VISA"],
  "export": {
    "columns": [
      "Datum",
      "Beskrivning",
      "Valuta",
      "Belopp",
      "Grupp",
      "Kommentar",
      "split",
      "Owner",
      "Status"
    ],
    "additional_columns": {},
    "sort": {
      "column": "Datum",
      "direction": "asc"
    }
  }
}
```

Relative local paths are resolved from the configuration file's directory. `weights_location` defaults to the database's `learning_weights` table. It can instead be a file path, optionally prefixed with `file:`.

### PostgreSQL

```json
{
  "database": {
    "backend": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database": "expense_collector",
    "username": "expense_user",
    "password": "replace-me",
    "query": {
      "sslmode": "prefer"
    }
  }
}
```

### MySQL

```json
{
  "database": {
    "backend": "mysql",
    "host": "127.0.0.1",
    "port": 3306,
    "database": "expense_collector",
    "username": "expense_user",
    "password": "replace-me",
    "query": {
      "charset": "utf8mb4"
    }
  }
}
```

Server credentials are stored only in the configuration. Internally, the structured block becomes a SQLAlchemy URL; displayed database locations hide the password. Protect `config.json` with appropriate filesystem permissions.

Legacy `database_path` values remain readable so an existing local-file configuration can be migrated without immediately rewriting it.

## Configurable Exports

`export.columns` controls the output order and which columns are emitted. `export.additional_columns` defines fixed or transaction-derived values. A value such as `{source}` expands from the current transaction.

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

Supported template fields include `date`, `description`, `amount_sek`, `source`, `original_currency`, `original_amount`, `reference`, `cardholder`, `included`, `group`, `comment`, `split`, `owner`, and `status`.

Any selected standard or additional export column can drive ordering. Configure persistent defaults under `export.sort`, or override them for one batch export with `--sort COLUMN --sort-direction asc|desc`. Interactive export prompts for the same values. Dates and numeric amounts use natural ordering, text is case-insensitive, and blank values remain last in either direction.

## Normalization And Filtering

- XLSX and CSV input formats are supported.
- AMEX, Mastercard, and Visa use separate provider-field mappings.
- Repeated Mastercard headers are handled as independent transaction sections.
- Purchases are normalized to positive SEK amounts.
- Payment and credit-card settlement records are excluded.
- Currency-exchange transaction types are excluded.
- Statement-provided SEK amounts take precedence.
- If only a foreign amount is available, the tool can request the current SEK rate from Frankfurter. Use `--offline` when network lookup is not allowed.
- Duplicate transactions within a run are suppressed using a stable transaction fingerprint.

## Persistence And Learning

A database run is labelled from its earliest transaction date through its latest transaction date, for example `2024-01-03 through 2024-12-01`.

The schema contains:

- `runs`: run ID, date boundaries, transaction/source counts, and timestamps
- `source_imports`: source file and imported row count for each run
- `expense_classes`: reusable group names
- `transactions`: normalized values plus classification and review metadata
- `learning_weights`: description-based inclusion and class decisions with repeated-use weights

Review classification is an in-memory draft. Suggested groups are displayed in brackets with a `*AI` marker. Pressing `a` reapplies saved weights to all unreviewed rows while preserving manual decisions. Pressing `f` uses the selected transaction as a filter template; choose comma-separated fields, `exact` or `contains` matching, and an include/exclude action. Matching rows are marked as manual decisions in the draft. Leaving review with draft changes prompts for save, discard, or cancel. Only `s`/`save` persists the run and updates global weights; discard restores persisted values and does not update learning. Weights are not linked to an individual run. Future runs load those persisted weights and apply them before transactions are displayed for review. For unseen descriptions, the AutoML layer evaluates TF-IDF logistic regression and TF-IDF linear SGD pipelines with stratified cross-validation, then fits the better model. When there are too few examples or too few distinct outcomes, it uses the deterministic exact/token matcher instead. Future imports receive suggestions, but the user can still override each result.

## Module Layout

- `expense_collector/cli.py`: command-line and interactive application flow
- `expense_collector/config.py`: JSON settings and database connection definition
- `expense_collector/imports.py`: CSV/XLSX readers, provider mappings, filtering, and FX lookup
- `expense_collector/models.py`: transaction model and parsing helpers
- `expense_collector/classification.py`: persisted learning model and suggestions
- `expense_collector/database.py`: SQLAlchemy repositories for local and server databases
- `expense_collector/export.py`: configurable CSV and XLSX rendering

## Tests And Coverage

```bash
python -m unittest discover -s tests -v
python -m coverage run --branch --source=expense_collector -m unittest discover -s tests
python -m coverage report -m
```

The sample AMEX, Mastercard, and Visa workbooks are used for parser regression tests so provider-format assumptions are checked against real statements.
