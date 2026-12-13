from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    LargeBinary,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    ForeignKey,
    create_engine,
    delete,
    func,
    insert,
    select,
    update,
    inspect,
    text,
)
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import NoSuchModuleError, OperationalError
from tqdm import tqdm

from .classification import LearningModel
from .config import DEFAULT_DATABASE_PATH
from .models import ImportErrorDetail, Transaction, format_decimal, normalize_text

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunRecord:
    id: str
    label: str
    started_at: str
    first_transaction_date: date | None
    last_transaction_date: date | None
    source_import_count: int
    transaction_count: int


class CollectorDatabase:
    def __init__(self, target: str | Path = DEFAULT_DATABASE_PATH):
        self.target = target
        self.path = Path(target).expanduser().resolve() if not _is_database_url(target) else None
        self.display_target = self._display_target(target)
        self.engine = self._create_engine(target)
        self.metadata = MetaData()
        self.runs = Table(
            "runs",
            self.metadata,
            Column("id", String(64), primary_key=True),
            Column("label", Text, nullable=False),
            Column("started_at", String(40), nullable=False),
            Column("first_transaction_date", Date),
            Column("last_transaction_date", Date),
            Column("source_import_count", Integer, nullable=False, default=0),
            Column("transaction_count", Integer, nullable=False, default=0),
        )
        self.source_imports = Table(
            "source_imports",
            self.metadata,
            Column("id", Integer, primary_key=True, autoincrement=True),
            Column("run_id", String(64), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False),
            Column("source", String(32), nullable=False),
            Column("source_path", Text, nullable=False),
            Column("imported_count", Integer, nullable=False),
            Column("imported_at", String(40), nullable=False),
        )
        self.expense_classes = Table(
            "expense_classes",
            self.metadata,
            Column("id", Integer, primary_key=True, autoincrement=True),
            Column("name", String(255), nullable=False, unique=True),
            Column("parent_id", Integer, ForeignKey("expense_classes.id", ondelete="SET NULL")),
            Column("sort_order", Integer, nullable=False, default=0),
            Column("created_at", String(40), nullable=False),
        )
        self.transactions = Table(
            "transactions",
            self.metadata,
            Column("id", Integer, primary_key=True, autoincrement=True),
            Column("run_id", String(64), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False),
            Column("fingerprint", String(64), nullable=False),
            Column("transaction_date", Date, nullable=False),
            Column("description", Text, nullable=False),
            Column("amount_sek", String(64), nullable=False),
            Column("source", String(32), nullable=False),
            Column("original_currency", String(16), nullable=False),
            Column("original_amount", String(64)),
            Column("reference", Text, nullable=False, default=""),
            Column("cardholder", Text, nullable=False, default=""),
            Column("included", Boolean, nullable=False, default=True),
            Column("class_id", Integer, ForeignKey("expense_classes.id")),
            Column("comment", Text, nullable=False, default=""),
            Column("split", Boolean, nullable=False, default=False),
            Column("owner", Text, nullable=False, default=""),
            Column("status", String(64), nullable=False, default="ny"),
            Column("manually_classified", Boolean, nullable=False, default=False),
            Column("created_at", String(40), nullable=False),
            Column("updated_at", String(40), nullable=False),
            UniqueConstraint("run_id", "fingerprint", name="uq_transactions_run_fingerprint"),
        )
        self.learning_weights = Table(
            "learning_weights",
            self.metadata,
            Column("description_key", String(512), primary_key=True),
            Column("class_id", Integer, ForeignKey("expense_classes.id")),
            Column("included", Boolean, nullable=False),
            Column("has_inclusion_label", Boolean, nullable=False, default=True),
            Column("weight", String(64), nullable=False, default="1.0"),
            Column("updated_at", String(40), nullable=False),
        )
        self.model_artifacts = Table(
            "learning_model_artifacts",
            self.metadata,
            Column("model_name", String(32), primary_key=True),
            Column("strategy", String(128), nullable=False),
            Column("payload", LargeBinary, nullable=False),
            Column("updated_at", String(40), nullable=False),
        )
        self._initialize()

    @staticmethod
    def _display_target(target: str | Path) -> str:
        if _is_database_url(target):
            return make_url(str(target)).render_as_string(hide_password=True)
        return str(Path(target).expanduser().resolve())

    def _create_engine(self, target: str | Path) -> Engine:
        try:
            if _is_database_url(target):
                return create_engine(str(target), pool_pre_ping=True)
            path = Path(target).expanduser().resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            return create_engine(f"sqlite:///{path}")
        except (ModuleNotFoundError, NoSuchModuleError) as exc:
            scheme = str(target).split(":", 1)[0]
            extra = "postgresql" if scheme.startswith("postgresql") else "mysql" if scheme.startswith("mysql") else ""
            hint = f" Install with `pip install expense-collector[{extra}]`." if extra else ""
            raise ImportErrorDetail(f"Database driver is unavailable for {scheme!r}.{hint}") from exc

    def _initialize(self) -> None:
        try:
            self.metadata.create_all(self.engine)
            columns = {
                column["name"]
                for column in inspect(self.engine).get_columns("learning_weights")
            }
            if "has_inclusion_label" not in columns:
                with self.engine.begin() as connection:
                    connection.execute(
                        text(
                            "ALTER TABLE learning_weights "
                            "ADD COLUMN has_inclusion_label BOOLEAN NOT NULL DEFAULT 1"
                        )
                    )
            class_columns = {
                column["name"]
                for column in inspect(self.engine).get_columns("expense_classes")
            }
            if "parent_id" not in class_columns:
                with self.engine.begin() as connection:
                    connection.execute(text("ALTER TABLE expense_classes ADD COLUMN parent_id INTEGER"))
                    connection.execute(text("ALTER TABLE expense_classes ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0"))
            self.learning_weights = Table("learning_weights", self.metadata, autoload_with=self.engine)
            self.expense_classes = Table("expense_classes", self.metadata, autoload_with=self.engine)
            self._merge_case_duplicate_groups()
        except OperationalError as exc:
            raise ImportErrorDetail(f"Could not initialize database {self.display_target}: {exc}") from exc

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _date(value: object) -> date | None:
        if value is None:
            return None
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))

    def start_run(self) -> str:
        run_id = uuid.uuid4().hex
        with self.engine.begin() as connection:
            connection.execute(
                insert(self.runs).values(id=run_id, label="pending transaction dates", started_at=self._timestamp())
            )
        return run_id

    def save_import(
        self,
        run_id: str,
        source: str,
        source_path: str | Path,
        transactions: Iterable[Transaction],
    ) -> int:
        items = list(transactions)
        timestamp = self._timestamp()
        with self.engine.begin() as connection:
            connection.execute(
                insert(self.source_imports).values(
                    run_id=run_id,
                    source=source,
                    source_path=str(Path(source_path).expanduser().resolve()),
                    imported_count=len(items),
                    imported_at=timestamp,
                )
            )
            for transaction in tqdm(items, disable=None, desc="Saving transactions", unit="row"):
                class_id = self._class_id(connection, transaction.group, timestamp)
                fingerprint = transaction.fingerprint()
                transaction.persisted_fingerprint = fingerprint
                exists = connection.execute(
                    select(self.transactions.c.id).where(
                        self.transactions.c.run_id == run_id,
                        self.transactions.c.fingerprint == transaction.fingerprint(),
                    )
                ).scalar_one_or_none()
                if exists is None:
                    connection.execute(
                        insert(self.transactions).values(
                            run_id=run_id,
                            fingerprint=fingerprint,
                            transaction_date=transaction.date,
                            description=transaction.description,
                            amount_sek=format_decimal(transaction.amount_sek),
                            source=transaction.source,
                            original_currency=transaction.original_currency,
                            original_amount=None
                            if transaction.original_amount is None
                            else format_decimal(transaction.original_amount),
                            reference=transaction.reference,
                            cardholder=transaction.cardholder,
                            included=transaction.included,
                            class_id=class_id,
                            comment=transaction.comment,
                            split=transaction.split,
                            owner=transaction.owner,
                            status=transaction.status,
                            manually_classified=transaction.manually_classified,
                            created_at=timestamp,
                            updated_at=timestamp,
                        )
                    )
            self._refresh_run_summary(connection, run_id)
        return len(items)

    def save_run(self, run_id: str, transactions: Iterable[Transaction]) -> int:
        items = list(transactions)
        if not items:
            raise ValueError("Cannot save a run without transactions")
        timestamp = self._timestamp()
        with self.engine.begin() as connection:
            run_exists = connection.execute(
                select(self.runs.c.id).where(self.runs.c.id == run_id)
            ).scalar_one_or_none()
            if run_exists is None:
                raise ValueError(f"Unknown run {run_id}")
            for transaction in tqdm(items, disable=None, desc="Saving run", unit="row"):
                class_id = self._class_id(connection, transaction.group, timestamp)
                old_fingerprint = transaction.persisted_fingerprint or transaction.fingerprint()
                new_fingerprint = transaction.fingerprint()
                result = connection.execute(
                    update(self.transactions)
                    .where(
                        self.transactions.c.run_id == run_id,
                        self.transactions.c.fingerprint == old_fingerprint,
                    )
                    .values(
                        fingerprint=new_fingerprint,
                        description=transaction.description,
                        included=transaction.included,
                        class_id=class_id,
                        comment=transaction.comment,
                        split=transaction.split,
                        owner=transaction.owner,
                        status=transaction.status,
                        manually_classified=transaction.manually_classified,
                        updated_at=timestamp,
                    )
                )
                if result.rowcount == 0:
                    raise ValueError(
                        f"Transaction {old_fingerprint} is not stored in run {run_id}"
                    )
                transaction.persisted_fingerprint = new_fingerprint
            self._refresh_run_summary(connection, run_id)
        return len(items)

    def delete_run_if_empty(self, run_id: str) -> bool:
        with self.engine.begin() as connection:
            count = connection.execute(
                select(func.count())
                .select_from(self.transactions)
                .where(self.transactions.c.run_id == run_id)
            ).scalar_one()
            if count:
                return False
            connection.execute(delete(self.runs).where(self.runs.c.id == run_id))
        return True

    def save_classification(self, run_id: str, transaction: Transaction) -> None:
        timestamp = self._timestamp()
        with self.engine.begin() as connection:
            class_id = self._class_id(connection, transaction.group, timestamp)
            result = connection.execute(
                update(self.transactions)
                .where(
                    self.transactions.c.run_id == run_id,
                    self.transactions.c.fingerprint == transaction.fingerprint(),
                )
                .values(
                    included=transaction.included,
                    class_id=class_id,
                    comment=transaction.comment,
                    split=transaction.split,
                    owner=transaction.owner,
                    status=transaction.status,
                    manually_classified=True,
                    updated_at=timestamp,
                )
            )
            if result.rowcount == 0:
                raise ValueError(f"Transaction {transaction.fingerprint()} is not stored in run {run_id}")

    def save_metadata(self, run_id: str, transaction: Transaction) -> None:
        with self.engine.begin() as connection:
            result = connection.execute(
                update(self.transactions)
                .where(
                    self.transactions.c.run_id == run_id,
                    self.transactions.c.fingerprint == transaction.fingerprint(),
                )
                .values(
                    comment=transaction.comment,
                    split=transaction.split,
                    owner=transaction.owner,
                    status=transaction.status,
                    updated_at=self._timestamp(),
                )
            )
            if result.rowcount == 0:
                raise ValueError(f"Transaction {transaction.fingerprint()} is not stored in run {run_id}")

    def _class_id(self, connection: Connection, name: str, timestamp: str) -> int | None:
        name = name.strip()
        if not name:
            return None
        class_id = self._group_id_by_name(connection, name)
        if class_id is None:
            result = connection.execute(insert(self.expense_classes).values(name=name, created_at=timestamp))
            class_id = result.inserted_primary_key[0]
        return int(class_id)

    def _refresh_run_summary(self, connection: Connection, run_id: str) -> None:
        summary = connection.execute(
            select(
                func.min(self.transactions.c.transaction_date).label("first_date"),
                func.max(self.transactions.c.transaction_date).label("last_date"),
                func.count().label("transaction_count"),
            ).where(self.transactions.c.run_id == run_id)
        ).mappings().one()
        import_count = connection.execute(
            select(func.count()).select_from(self.source_imports).where(self.source_imports.c.run_id == run_id)
        ).scalar_one()
        first_date = self._date(summary["first_date"])
        last_date = self._date(summary["last_date"])
        label = (
            f"{first_date.isoformat()} through {last_date.isoformat()}"
            if first_date and last_date
            else "pending transaction dates"
        )
        connection.execute(
            update(self.runs)
            .where(self.runs.c.id == run_id)
            .values(
                label=label,
                first_transaction_date=first_date,
                last_transaction_date=last_date,
                source_import_count=int(import_count),
                transaction_count=int(summary["transaction_count"]),
            )
        )

    def load_transactions(self, run_id: str) -> list[Transaction]:
        statement = (
            select(self.transactions, self.expense_classes.c.name.label("group_name"))
            .select_from(
                self.transactions.outerjoin(
                    self.expense_classes,
                    self.expense_classes.c.id == self.transactions.c.class_id,
                )
            )
            .where(self.transactions.c.run_id == run_id)
            .order_by(self.transactions.c.transaction_date, self.transactions.c.description)
        )
        with self.engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        return [
            Transaction(
                date=self._date(row["transaction_date"]) or date.min,
                description=row["description"],
                amount_sek=Decimal(row["amount_sek"]),
                source=row["source"],
                original_currency=row["original_currency"],
                original_amount=Decimal(row["original_amount"]) if row["original_amount"] else None,
                reference=row["reference"],
                cardholder=row["cardholder"],
                included=bool(row["included"]),
                group=row["group_name"] or "",
                comment=row["comment"],
                split=bool(row["split"]),
                owner=row["owner"],
                status=row["status"],
                manually_classified=bool(row["manually_classified"]),
                persisted_fingerprint=row["fingerprint"],
            )
            for row in rows
        ]

    def save_learning_model(self, model: LearningModel) -> None:
        timestamp = self._timestamp()
        model.train()
        with self.engine.begin() as connection:
            LOGGER.info("Saving %d learned examples to %s", len(model.examples), self.display_target)
            for example in tqdm(model.examples, disable=None, desc="Saving learned weights", unit="example"):
                class_id = self._class_id(connection, str(example.get("group", "")), timestamp)
                values = {
                    "class_id": class_id,
                    "included": bool(example.get("included", True)),
                    "has_inclusion_label": bool(example.get("inclusion_labelled", True)),
                    "weight": str(float(example.get("weight", 1.0))),
                    "updated_at": timestamp,
                }
                updated = connection.execute(
                    update(self.learning_weights)
                    .where(
                        self.learning_weights.c.description_key
                        == str(example.get("description", ""))
                    )
                    .values(**values)
                )
                if updated.rowcount == 0:
                    connection.execute(
                        insert(self.learning_weights).values(
                            description_key=str(example.get("description", "")),
                            **values,
                        )
                    )
            for model_name, artifact in tqdm(model.serialized_artifacts().items(), disable=None, desc="Saving model artifacts", unit="model"):
                import base64

                payload = base64.b64decode(artifact["payload"])
                saved = connection.execute(
                    update(self.model_artifacts)
                    .where(self.model_artifacts.c.model_name == model_name)
                    .values(
                        strategy=artifact["strategy"],
                        payload=payload,
                        updated_at=timestamp,
                    )
                )
                if saved.rowcount == 0:
                    connection.execute(
                        insert(self.model_artifacts).values(
                            model_name=model_name,
                            strategy=artifact["strategy"],
                            payload=payload,
                            updated_at=timestamp,
                        )
                    )

    def load_learning_artifacts(self, model: LearningModel) -> LearningModel:
        import base64

        with self.engine.connect() as connection:
            rows = connection.execute(select(self.model_artifacts)).mappings().all()
        model.restore_artifacts(
            {
                row["model_name"]: {
                    "strategy": row["strategy"],
                    "payload": base64.b64encode(row["payload"]).decode("ascii"),
                }
                for row in rows
            }
        )
        return model

    def list_groups(self) -> list[dict[str, object]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(self.expense_classes).order_by(
                    self.expense_classes.c.parent_id,
                    self.expense_classes.c.sort_order,
                    self.expense_classes.c.name,
                )
            ).mappings().all()
        groups = [dict(row) for row in rows]
        by_parent: dict[int | None, list[dict[str, object]]] = {}
        for group in groups:
            by_parent.setdefault(group["parent_id"], []).append(group)
        ordered: list[dict[str, object]] = []

        def append_children(parent_id: int | None, depth: int) -> None:
            for group in by_parent.get(parent_id, []):
                ordered.append({**group, "depth": depth})
                append_children(int(group["id"]), depth + 1)

        append_children(None, 0)
        return ordered

    def export_groups(self, path: str | Path) -> Path:
        output_path = Path(path).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        groups = self.list_groups()
        by_id = {int(group["id"]): str(group["name"]) for group in groups}
        payload = {
            "version": 1,
            "groups": [
                {
                    "name": group["name"],
                    "parent": by_id.get(group["parent_id"], ""),
                    "sort_order": int(group["sort_order"]),
                }
                for group in groups
            ],
        }
        temporary = output_path.with_suffix(output_path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(output_path)
        return output_path

    def import_groups(self, path: str | Path) -> int:
        input_path = Path(path).expanduser().resolve()
        try:
            payload = json.loads(input_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not read group export {input_path}: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError("Group export must be a version 1 JSON object")
        entries = payload.get("groups")
        if not isinstance(entries, list):
            raise ValueError("Group export 'groups' must be a list")
        normalized: list[tuple[str, str, int]] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("Each exported group must be an object")
            name = str(entry.get("name", "")).strip()
            parent = str(entry.get("parent", "")).strip()
            try:
                sort_order = int(entry.get("sort_order", 0))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid sort order for group {name!r}") from exc
            key = name.casefold()
            if not name or key in seen:
                raise ValueError(f"Invalid or duplicate group name {name!r}")
            seen.add(key)
            normalized.append((name, parent, sort_order))
        known = set(seen)
        for name, parent, _ in normalized:
            if parent and parent.casefold() not in known:
                raise ValueError(f"Unknown parent {parent!r} for group {name!r}")

        with self.engine.begin() as connection:
            by_name = {
                str(row["name"]).casefold(): int(row["id"])
                for row in connection.execute(select(self.expense_classes)).mappings()
            }
            timestamp = self._timestamp()
            for name, _, sort_order in normalized:
                key = name.casefold()
                group_id = by_name.get(key)
                if group_id is None:
                    result = connection.execute(
                        insert(self.expense_classes).values(
                            name=name,
                            parent_id=None,
                            sort_order=sort_order,
                            created_at=timestamp,
                        )
                    )
                    by_name[key] = int(result.inserted_primary_key[0])
                else:
                    connection.execute(
                        update(self.expense_classes)
                        .where(self.expense_classes.c.id == group_id)
                        .values(sort_order=sort_order)
                    )
            for name, parent, _ in normalized:
                group_id = by_name[name.casefold()]
                parent_id = by_name[parent.casefold()] if parent else None
                if self._group_would_cycle(connection, group_id, parent_id):
                    raise ValueError(f"Group hierarchy contains a cycle at {name!r}")
                connection.execute(
                    update(self.expense_classes)
                    .where(self.expense_classes.c.id == group_id)
                    .values(parent_id=parent_id)
                )
        return len(normalized)

    def save_group(
        self,
        name: str,
        parent_name: str = "",
        group_id: int | None = None,
        sort_order: int = 0,
    ) -> int:
        name = name.strip()
        parent_name = parent_name.strip()
        if not name:
            raise ValueError("Group name cannot be empty")
        if parent_name.casefold() == name.casefold():
            raise ValueError("A group cannot be its own parent")
        timestamp = self._timestamp()
        with self.engine.begin() as connection:
            parent_id = None
            if parent_name:
                parent_id = self._group_id_by_name(connection, parent_name)
                if parent_id is None:
                    raise ValueError(f"Unknown parent group {parent_name!r}")
            existing = self._group_id_by_name(connection, name)
            if existing is not None and group_id is not None and int(existing) != group_id:
                raise ValueError(f"A group named {name!r} already exists")
            if group_id is None:
                if existing is not None:
                    return int(existing)
                result = connection.execute(
                    insert(self.expense_classes).values(
                        name=name,
                        parent_id=parent_id,
                        sort_order=sort_order,
                        created_at=timestamp,
                    )
                )
                return int(result.inserted_primary_key[0])
            if self._group_would_cycle(connection, group_id, parent_id):
                raise ValueError("Group hierarchy cannot contain a cycle")
            result = connection.execute(
                update(self.expense_classes)
                .where(self.expense_classes.c.id == group_id)
                .values(name=name, parent_id=parent_id, sort_order=sort_order)
            )
            if result.rowcount == 0:
                raise ValueError(f"Unknown group ID {group_id}")
            return group_id

    def _group_id_by_name(self, connection: Connection, name: str) -> int | None:
        key = name.strip().casefold()
        rows = connection.execute(
            select(self.expense_classes.c.id, self.expense_classes.c.name)
        ).all()
        for group_id, existing_name in rows:
            if str(existing_name).casefold() == key:
                return int(group_id)
        return None

    def _merge_case_duplicate_groups(self) -> None:
        with self.engine.begin() as connection:
            rows = connection.execute(
                select(self.expense_classes.c.id, self.expense_classes.c.name)
                .order_by(self.expense_classes.c.id)
            ).all()
            canonical: dict[str, int] = {}
            for group_id, name in rows:
                key = str(name).casefold()
                kept_id = canonical.setdefault(key, int(group_id))
                if kept_id == int(group_id):
                    continue
                connection.execute(
                    update(self.expense_classes)
                    .where(self.expense_classes.c.parent_id == group_id)
                    .values(parent_id=kept_id)
                )
                connection.execute(
                    update(self.transactions)
                    .where(self.transactions.c.class_id == group_id)
                    .values(class_id=kept_id)
                )
                connection.execute(
                    update(self.learning_weights)
                    .where(self.learning_weights.c.class_id == group_id)
                    .values(class_id=kept_id)
                )
                connection.execute(
                    delete(self.expense_classes).where(self.expense_classes.c.id == group_id)
                )

    def delete_group(self, group_id: int) -> str:
        with self.engine.begin() as connection:
            group = connection.execute(
                select(self.expense_classes.c.name).where(self.expense_classes.c.id == group_id)
            ).scalar_one_or_none()
            if group is None:
                raise ValueError(f"Unknown group ID {group_id}")
            child_count = connection.execute(
                select(func.count())
                .select_from(self.expense_classes)
                .where(self.expense_classes.c.parent_id == group_id)
            ).scalar_one()
            if child_count:
                raise ValueError(f"Move or delete the {child_count} child group(s) first")
            connection.execute(
                update(self.transactions)
                .where(self.transactions.c.class_id == group_id)
                .values(class_id=None)
            )
            connection.execute(
                update(self.learning_weights)
                .where(self.learning_weights.c.class_id == group_id)
                .values(class_id=None)
            )
            connection.execute(
                delete(self.expense_classes).where(self.expense_classes.c.id == group_id)
            )
        return str(group)

    def _group_would_cycle(self, connection: Connection, group_id: int, parent_id: int | None) -> bool:
        current = parent_id
        while current is not None:
            if current == group_id:
                return True
            current = connection.execute(
                select(self.expense_classes.c.parent_id).where(
                    self.expense_classes.c.id == current
                )
            ).scalar_one_or_none()
        return False

    def group_names(self) -> list[str]:
        return [str(group["name"]) for group in self.list_groups()]

    def learning_state(self) -> tuple[list[str], list[dict[str, object]]]:
        with self.engine.connect() as connection:
            groups = list(
                connection.execute(
                    select(self.expense_classes.c.name).order_by(self.expense_classes.c.name)
                ).scalars()
            )
            rows = connection.execute(
                select(
                    self.learning_weights.c.description_key,
                    self.learning_weights.c.included,
                    self.learning_weights.c.has_inclusion_label,
                    self.learning_weights.c.weight,
                    self.expense_classes.c.name.label("group_name"),
                )
                .select_from(
                    self.learning_weights.outerjoin(
                        self.expense_classes,
                        self.expense_classes.c.id == self.learning_weights.c.class_id,
                    )
                )
                .order_by(self.learning_weights.c.updated_at, self.learning_weights.c.description_key)
            ).mappings()
            examples = [
                {
                    "description": row["description_key"],
                    "group": row["group_name"] or "",
                    "included": bool(row["included"]),
                    "inclusion_labelled": bool(row["has_inclusion_label"]),
                    "weight": float(row["weight"]),
                }
                for row in rows
            ]
        return groups, examples

    def get_run(self, run_id: str) -> RunRecord:
        with self.engine.connect() as connection:
            row = connection.execute(select(self.runs).where(self.runs.c.id == run_id)).mappings().one_or_none()
        if row is None:
            raise ValueError(f"Unknown run {run_id}")
        return self._run_record(row)

    def list_runs(self) -> list[RunRecord]:
        with self.engine.connect() as connection:
            rows = connection.execute(select(self.runs).order_by(self.runs.c.started_at.desc())).mappings().all()
        return [self._run_record(row) for row in rows]

    @classmethod
    def _run_record(cls, row: object) -> RunRecord:
        return RunRecord(
            id=row["id"],
            label=row["label"],
            started_at=row["started_at"],
            first_transaction_date=cls._date(row["first_transaction_date"]),
            last_transaction_date=cls._date(row["last_transaction_date"]),
            source_import_count=int(row["source_import_count"]),
            transaction_count=int(row["transaction_count"]),
        )


def _is_database_url(target: str | Path) -> bool:
    return isinstance(target, str) and "://" in target
