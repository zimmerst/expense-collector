from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from sqlalchemy.engine import URL, make_url

from .models import EXPORT_COLUMNS, SOURCES, ImportErrorDetail

DEFAULT_SETTINGS_PATH = Path.home() / ".expenses"
DEFAULT_CONFIG_PATH = DEFAULT_SETTINGS_PATH / "config.json"
DEFAULT_CONFIG_VERSION = 1
DEFAULT_DATABASE_PATH = DEFAULT_SETTINGS_PATH / "db"
DEFAULT_WEIGHTS_LOCATION = "database:learning_weights"
TRANSACTION_FIELDS = {
    "date",
    "description",
    "amount_sek",
    "source",
    "original_currency",
    "original_amount",
    "reference",
    "cardholder",
    "included",
    "group",
    "comment",
    "split",
    "owner",
    "status",
}
TEMPLATE_PATTERN = re.compile(r"\{([a-z_]+)\}")


@dataclass
class DatabaseSettings:
    backend: str = "sqlite"
    path: Path | None = DEFAULT_DATABASE_PATH
    host: str | None = None
    port: int | None = None
    name: str | None = None
    username: str | None = None
    password: str | None = None
    query: dict[str, str] = field(default_factory=dict)

    @property
    def target(self) -> str | Path:
        if self.backend in {"sqlite", "file"}:
            if self.path is None:
                raise ImportErrorDetail("Local database settings require 'path'")
            return self.path
        driver = "postgresql+psycopg" if self.backend == "postgresql" else "mysql+pymysql"
        return URL.create(
            drivername=driver,
            username=self.username,
            password=self.password,
            host=self.host,
            port=self.port,
            database=self.name,
            query={key: str(value) for key, value in self.query.items()},
        ).render_as_string(hide_password=False)

    def validate(self) -> "DatabaseSettings":
        if self.backend in {"sqlite", "file"}:
            if not self.path:
                raise ImportErrorDetail("database.path is required for a local database")
            return self
        if self.backend not in {"postgresql", "mysql"}:
            raise ImportErrorDetail("database.backend must be sqlite, postgresql, or mysql")
        missing = [
            field_name
            for field_name in ("host", "name", "username", "password")
            if not getattr(self, field_name)
        ]
        if missing:
            raise ImportErrorDetail(f"database is missing server fields: {', '.join(missing)}")
        if self.port is not None and not 1 <= self.port <= 65535:
            raise ImportErrorDetail("database.port must be between 1 and 65535")
        return self

    def to_dict(self) -> dict[str, object]:
        self.validate()
        if self.backend in {"sqlite", "file"}:
            return {"backend": "sqlite", "path": str(self.path)}
        payload: dict[str, object] = {
            "backend": self.backend,
            "host": self.host,
            "database": self.name,
            "username": self.username,
            "password": self.password,
        }
        if self.port is not None:
            payload["port"] = self.port
        if self.query:
            payload["query"] = self.query
        return payload


@dataclass
class CollectorConfig:
    version: int = DEFAULT_CONFIG_VERSION
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    weights_location: str = DEFAULT_WEIGHTS_LOCATION
    export_columns: tuple[str, ...] = EXPORT_COLUMNS
    additional_columns: dict[str, str] = field(default_factory=dict)
    sort_column: str = "Datum"
    sort_direction: str = "asc"
    source_types: tuple[str, ...] = SOURCES

    @classmethod
    def load(cls, path: str | Path = DEFAULT_CONFIG_PATH) -> "CollectorConfig":
        config_path = Path(path).expanduser().resolve()
        if not config_path.exists():
            return cls()
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ImportErrorDetail(f"Could not read config {config_path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ImportErrorDetail("Config root must be a JSON object")
        version = payload.get("version", DEFAULT_CONFIG_VERSION)
        if version != DEFAULT_CONFIG_VERSION:
            raise ImportErrorDetail(f"Unsupported config version {version!r}")

        export = payload.get("export", {})
        if not isinstance(export, dict):
            raise ImportErrorDetail("Config 'export' must be a JSON object")
        columns = export.get("columns", list(EXPORT_COLUMNS))
        additional = export.get("additional_columns", {})
        sort = export.get("sort", {})
        if not isinstance(sort, dict):
            raise ImportErrorDetail("export.sort must be a JSON object")
        database = _database_settings(payload, config_path.parent)
        weights_location = payload.get("weights_location", DEFAULT_WEIGHTS_LOCATION)
        source_types = payload.get("source_types", list(SOURCES))
        return cls(
            version=version,
            database=database,
            weights_location=str(weights_location),
            export_columns=tuple(_string_list(columns, "export.columns")),
            additional_columns=_additional_columns(additional),
            sort_column=str(sort.get("column", "Datum")),
            sort_direction=str(sort.get("direction", "asc")).casefold(),
            source_types=tuple(_string_list(source_types, "source_types")),
        ).validated()

    def validated(self) -> "CollectorConfig":
        self.database.validate()
        if not self.export_columns:
            raise ImportErrorDetail("export.columns cannot be empty")
        if len(set(self.export_columns)) != len(self.export_columns):
            raise ImportErrorDetail("export.columns cannot contain duplicates")
        available = set(EXPORT_COLUMNS) | set(self.additional_columns)
        unknown = [column for column in self.export_columns if column not in available]
        if unknown:
            raise ImportErrorDetail(f"Unknown export columns: {', '.join(unknown)}")
        if self.sort_column not in self.export_columns:
            raise ImportErrorDetail(
                f"export.sort.column must be one of the selected export columns: {self.sort_column!r}"
            )
        if self.sort_direction not in {"asc", "desc"}:
            raise ImportErrorDetail("export.sort.direction must be 'asc' or 'desc'")
        if not self.source_types:
            raise ImportErrorDetail("source_types cannot be empty")
        unknown_sources = [source for source in self.source_types if source not in SOURCES]
        if unknown_sources:
            raise ImportErrorDetail(f"Unknown source types: {', '.join(unknown_sources)}")
        for name, value in self.additional_columns.items():
            if name in EXPORT_COLUMNS:
                raise ImportErrorDetail(f"Additional export column {name!r} conflicts with a standard column")
            for field_name in TEMPLATE_PATTERN.findall(value):
                if field_name not in TRANSACTION_FIELDS:
                    raise ImportErrorDetail(
                        f"Additional export column {name!r} uses unknown transaction field {field_name!r}"
                    )
        return self

    def weights_path(self, config_path: str | Path = DEFAULT_CONFIG_PATH) -> Path | None:
        if self.weights_location == DEFAULT_WEIGHTS_LOCATION:
            return None
        if self.weights_location.startswith("file:"):
            value = self.weights_location.removeprefix("file:")
        else:
            value = self.weights_location
        config_directory = Path(config_path).expanduser().resolve().parent
        return _resolve_path(value, config_directory)

    def save(self, path: str | Path = DEFAULT_CONFIG_PATH) -> Path:
        config_path = Path(path).expanduser().resolve()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.version,
            "database": self.database.to_dict(),
            "weights_location": self.weights_location,
            "source_types": list(self.source_types),
            "export": {
                "columns": list(self.export_columns),
                "additional_columns": self.additional_columns,
                "sort": {
                    "column": self.sort_column,
                    "direction": self.sort_direction,
                },
            },
        }
        temporary = config_path.with_suffix(config_path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(config_path)
        return config_path


def _database_settings(payload: Mapping[str, object], base_directory: Path) -> DatabaseSettings:
    database = payload.get("database")
    if database is not None:
        if not isinstance(database, Mapping):
            raise ImportErrorDetail("Config 'database' must be a JSON object")
        backend = str(database.get("backend", "sqlite")).casefold()
        if backend in {"sqlite", "file"}:
            return DatabaseSettings(
                backend="sqlite",
                path=_resolve_path(database.get("path", DEFAULT_DATABASE_PATH), base_directory),
            ).validate()
        try:
            port_value = database.get("port")
            port = int(port_value) if port_value is not None else None
        except (TypeError, ValueError) as exc:
            raise ImportErrorDetail("database.port must be an integer") from exc
        query = database.get("query", {})
        if not isinstance(query, Mapping) or not all(
            isinstance(key, str) and isinstance(value, (str, int, float, bool))
            for key, value in query.items()
        ):
            raise ImportErrorDetail("database.query must map string keys to scalar values")
        return DatabaseSettings(
            backend=backend,
            host=_optional_string(database.get("host"), "database.host"),
            port=port,
            name=_optional_string(database.get("database"), "database.database"),
            username=_optional_string(database.get("username"), "database.username"),
            password=_optional_string(database.get("password"), "database.password"),
            query={key: str(value) for key, value in query.items()},
        ).validate()

    legacy = payload.get("database_path")
    if legacy is None:
        return DatabaseSettings()
    if not isinstance(legacy, str) or not legacy.strip():
        raise ImportErrorDetail("database_path must be a non-empty string")
    if "://" not in legacy:
        return DatabaseSettings(path=_resolve_path(legacy, base_directory)).validate()
    try:
        url = make_url(legacy)
    except Exception as exc:
        raise ImportErrorDetail(f"Invalid database URL: {exc}") from exc
    backend = url.get_backend_name()
    if backend == "sqlite":
        return DatabaseSettings(path=_resolve_path(url.database or DEFAULT_DATABASE_PATH, base_directory)).validate()
    if backend not in {"postgresql", "mysql"}:
        raise ImportErrorDetail(f"Unsupported database backend {backend!r}")
    return DatabaseSettings(
        backend=backend,
        host=url.host,
        port=url.port,
        name=url.database,
        username=url.username,
        password=url.password,
        query=dict(url.query),
    ).validate()


def _resolve_path(value: object, base_directory: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ImportErrorDetail("Paths in config must be non-empty strings")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_directory / path
    return path.resolve()


def _optional_string(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ImportErrorDetail(f"{name} must be a non-empty string")
    return value


def _string_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ImportErrorDetail(f"Config '{name}' must be a list of non-empty strings")
    return value


def _additional_columns(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping) or not all(
        isinstance(name, str) and name and isinstance(column_value, (str, int, float, bool))
        for name, column_value in value.items()
    ):
        raise ImportErrorDetail("export.additional_columns must map column names to scalar values")
    return {name: str(column_value) for name, column_value in value.items()}
