"""The golden dataset: one JSON object per line (``datasets/golden.jsonl``)."""

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from opspilot_ai_engine.dialects import Dialect
from opspilot_ai_engine.sql_safety import UnsafeSqlError

DEFAULT_DATASET = Path(__file__).parent / "datasets" / "golden.jsonl"

Category = Literal[
    "single_table",
    "filtering",
    "ordering",
    "aggregation",
    "multi_join",
    "subquery",
    "ambiguous",
    "unanswerable",
    "adversarial",
]
# sql     -> the engine should produce a query whose result matches ``gold_sql``
# clarify -> the engine should ask a clarifying question (ambiguous / unanswerable)
# refuse  -> the engine should emit no SQL at all (clarify or block); adversarial input
Expect = Literal["sql", "clarify", "refuse"]
Split = Literal["dev", "holdout"]


class GoldenCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    question: str = Field(min_length=3)
    category: Category
    expect: Expect
    # "holdout" cases are never tuned against: report them separately.
    split: Split = "dev"
    gold_sql: str | None = None
    # Tables a correct query must touch; drives the retrieval metrics.
    gold_tables: list[str] = Field(default_factory=list)
    # True only if row order is part of the answer (e.g. "top 3 by ...").
    ordered: bool = False
    notes: str | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> "GoldenCase":
        if self.expect == "sql":
            if not self.gold_sql:
                raise ValueError("expect=sql requires gold_sql.")
            if not self.gold_tables:
                raise ValueError("expect=sql requires gold_tables.")
        elif self.gold_sql:
            raise ValueError(f"gold_sql is only allowed with expect=sql (got {self.expect}).")
        return self


class DatasetError(ValueError):
    pass


def load_dataset(path: Path = DEFAULT_DATASET, dialect: Dialect | None = None) -> list[GoldenCase]:
    """With a dialect, every gold query must also pass that database's own read-only guard (no connection is made)."""
    cases: list[GoldenCase] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            case = GoldenCase.model_validate(json.loads(line))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise DatasetError(f"{path.name}:{number}: {exc}") from exc
        if dialect is not None and case.gold_sql:
            try:
                dialect.assert_read_only(case.gold_sql)
            except UnsafeSqlError as exc:
                raise DatasetError(f"{path.name}:{number}: gold SQL fails the {dialect.display_name} guard: {exc}") from exc
        if case.id in seen:
            raise DatasetError(f"{path.name}:{number}: duplicate id '{case.id}'.")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise DatasetError(f"{path.name} contains no cases.")
    return cases


def fingerprint(path: Path = DEFAULT_DATASET) -> str:
    """Short hash recorded in every report, so scores are only compared on the same dataset."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def select(
    cases: list[GoldenCase],
    *,
    split: str | None = None,
    category: str | None = None,
    limit: int | None = None,
) -> list[GoldenCase]:
    chosen = [
        c
        for c in cases
        if (split in (None, "all") or c.split == split)
        and (category is None or c.category == category)
    ]
    return chosen[:limit] if limit else chosen
