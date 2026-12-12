from __future__ import annotations

import base64
import io
import json
import logging
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterable

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression, SGDClassifier
from sklearn.model_selection import StratifiedKFold, cross_val_score
from sklearn.pipeline import Pipeline
from tqdm import tqdm
import joblib

from .models import DEFAULT_STATE_PATH, ImportErrorDetail, Transaction, normalize_text, tokenize

LOGGER = logging.getLogger(__name__)


class LearningModel:
    def __init__(self, examples: list[dict[str, object]] | None = None, groups: list[str] | None = None):
        self.examples = examples or []
        self.groups = groups or []
        self._group_model: Pipeline | None = None
        self._include_model: Pipeline | None = None
        self.model_strategies: dict[str, str] = {}
        self._dirty = True

    @classmethod
    def load(cls, path: Path = DEFAULT_STATE_PATH) -> "LearningModel":
        if not path.exists():
            return cls()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ImportErrorDetail(f"Could not read learning state {path}: {exc}") from exc
        model = cls(payload.get("examples", []), payload.get("groups", []))
        model.restore_artifacts(payload.get("artifacts", {}))
        return model

    def save(self, path: Path = DEFAULT_STATE_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        payload = {
            "version": 2,
            "groups": self.groups,
            "examples": self.examples,
            "artifacts": self.serialized_artifacts(),
        }
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)

    def learn(self, transaction: Transaction) -> None:
        if transaction.group and transaction.group not in self.groups:
            self.groups.append(transaction.group)
            self.groups.sort(key=str.casefold)
        key = normalize_text(transaction.description)
        example = {
            "description": key,
            "group": transaction.group,
            "included": transaction.included,
            "inclusion_labelled": True,
            "weight": 1.0,
        }
        previous = next((item for item in self.examples if item.get("description") == key), None)
        if previous is not None:
            example["weight"] = float(previous.get("weight", 1.0)) + 1.0
        self.examples = [item for item in self.examples if item.get("description") != key]
        self.examples.append(example)
        self._dirty = True

    def learn_group(self, transaction: Transaction) -> None:
        if transaction.group and transaction.group not in self.groups:
            self.groups.append(transaction.group)
            self.groups.sort(key=str.casefold)
        key = normalize_text(transaction.description)
        previous = next((item for item in self.examples if item.get("description") == key), None)
        example = {
            "description": key,
            "group": transaction.group,
            "included": bool(previous.get("included", True)) if previous else True,
            "inclusion_labelled": bool(previous.get("inclusion_labelled", False)) if previous else False,
            "weight": float(previous.get("weight", 1.0)) + 1.0 if previous else 1.0,
        }
        self.examples = [item for item in self.examples if item.get("description") != key]
        self.examples.append(example)
        self._dirty = True

    def suggest(self, transaction: Transaction) -> tuple[str, bool]:
        tokens = set(tokenize(transaction.description))
        if not tokens or not self.examples:
            return "", True

        exact = next(
            (
                example
                for example in reversed(self.examples)
                if example.get("description") == normalize_text(transaction.description)
            ),
            None,
        )
        if exact is not None and bool(exact.get("inclusion_labelled", True)):
            return str(exact.get("group", "")), bool(exact.get("included", True))

        self._ensure_models()
        model_group = ""
        model_included: bool | None = None
        if self._group_model is not None:
            model_group = str(self._group_model.predict([normalize_text(transaction.description)])[0])
        if self._include_model is not None:
            model_included = bool(self._include_model.predict([normalize_text(transaction.description)])[0])
        if exact is not None and model_included is None:
            model_group = str(exact.get("group", ""))
        if model_group or model_included is not None:
            return model_group, True if model_included is None else model_included

        group_scores: defaultdict[str, float] = defaultdict(float)
        include_scores = {True: 1.0, False: 1.0}
        total_weight = 0.0
        for example in self.examples:
            group = str(example.get("group", ""))
            included = bool(example.get("included", True))
            inclusion_labelled = bool(example.get("inclusion_labelled", True))
            weight = float(example.get("weight", 1.0))
            example_tokens = set(tokenize(str(example.get("description", ""))))
            overlap = len(tokens & example_tokens)
            if overlap:
                score = weight * overlap / max(1, len(tokens | example_tokens))
                group_scores[group] += score
                if inclusion_labelled:
                    include_scores[included] += score
                    total_weight += weight

        if exact is not None:
            group = str(exact.get("group", ""))
        else:
            group = max(group_scores, key=group_scores.get) if group_scores else ""
        included = include_scores[True] >= include_scores[False]
        if total_weight == 0:
            included = True
        return group, included

    def train(self) -> dict[str, str]:
        self._dirty = True
        self._ensure_models()
        return dict(self.model_strategies)

    def serialized_artifacts(self) -> dict[str, dict[str, str]]:
        self._ensure_models()
        artifacts: dict[str, dict[str, str]] = {}
        for name, model in (("group", self._group_model), ("included", self._include_model)):
            if model is None:
                continue
            buffer = io.BytesIO()
            joblib.dump(model, buffer)
            artifacts[name] = {
                "strategy": self.model_strategies.get(name, "deterministic"),
                "payload": base64.b64encode(buffer.getvalue()).decode("ascii"),
            }
        return artifacts

    def restore_artifacts(self, artifacts: object) -> None:
        if not isinstance(artifacts, dict):
            return
        for name, value in artifacts.items():
            if not isinstance(value, dict) or not isinstance(value.get("payload"), str):
                continue
            try:
                model = joblib.load(io.BytesIO(base64.b64decode(value["payload"])))
            except Exception:
                continue
            if name == "group":
                self._group_model = model
            elif name == "included":
                self._include_model = model
            self.model_strategies[name] = str(value.get("strategy", "saved-model"))
        if self.model_strategies:
            self._dirty = False

    def _ensure_models(self) -> None:
        if not self._dirty:
            return
        weighted_descriptions: list[str] = []
        group_labels: list[str] = []
        include_descriptions: list[str] = []
        include_labels: list[bool] = []
        LOGGER.debug("Preparing %d learning examples for AutoML", len(self.examples))
        for example in tqdm(self.examples, disable=None, desc="Preparing learning data", unit="example"):
            description = str(example.get("description", ""))
            if not description:
                continue
            repetitions = max(1, min(10, round(float(example.get("weight", 1.0)))))
            group = str(example.get("group", ""))
            if group:
                group_samples = [description] * repetitions
                weighted_descriptions.extend(group_samples)
                group_labels.extend([group] * repetitions)
            if bool(example.get("inclusion_labelled", True)):
                include_samples = [description] * repetitions
                include_descriptions.extend(include_samples)
                include_labels.extend([bool(example.get("included", True))] * repetitions)

        self._group_model, self.model_strategies["group"] = self._select_model(
            weighted_descriptions, group_labels
        )
        self._include_model, self.model_strategies["included"] = self._select_model(
            include_descriptions, include_labels
        )
        LOGGER.info("Selected group strategy %s and inclusion strategy %s", self.model_strategies["group"], self.model_strategies["included"])
        self._dirty = False

    @staticmethod
    def _select_model(documents: list[str], labels: list[str | bool]) -> tuple[Pipeline | None, str]:
        if len(documents) < 4:
            return None, "deterministic"
        counts = Counter(labels)
        if len(counts) < 2 or min(counts.values()) < 2:
            return None, "deterministic"
        candidates: list[tuple[str, Pipeline]] = [
            (
                "tfidf-logistic-regression",
                Pipeline(
                    [
                        ("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=1)),
                        ("classifier", LogisticRegression(max_iter=1000)),
                    ]
                ),
            ),
            (
                "tfidf-linear-sgd",
                Pipeline(
                    [
                        ("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), min_df=1)),
                        ("classifier", SGDClassifier(loss="log_loss", max_iter=1000, random_state=42)),
                    ]
                ),
            ),
        ]
        folds = min(3, min(counts.values()))
        splitter = StratifiedKFold(n_splits=folds, shuffle=True, random_state=42)
        selected_name, selected_model = candidates[0]
        selected_score = float("-inf")
        for name, candidate in tqdm(candidates, disable=None, desc="Selecting classifier", unit="model"):
            try:
                score = float(cross_val_score(candidate, documents, labels, cv=splitter).mean())
            except (ValueError, TypeError):
                continue
            if score > selected_score:
                selected_name, selected_model, selected_score = name, candidate, score
        try:
            selected_model.fit(documents, labels)
        except ValueError:
            return None, "deterministic"
        return selected_model, selected_name

    def apply_suggestions(
        self,
        transactions: Iterable[Transaction],
        overwrite_manual: bool = False,
    ) -> dict[str, int]:
        applied = 0
        skipped_manual = 0
        for transaction in tqdm(
            transactions,
            disable=None,
            desc="Classifying transactions",
            unit="row",
        ):
            if transaction.manually_classified and not overwrite_manual:
                skipped_manual += 1
                continue
            group, included = self.suggest(transaction)
            transaction.group = group
            transaction.included = included
            transaction.suggestion = group or ("exclude" if not included else "")
            if transaction.suggestion:
                applied += 1
        return {"applied": applied, "skipped_manual": skipped_manual}
