from enum import StrEnum


class Stage(StrEnum):
    """Pipeline stage names; the .NET backend maps them onto its PipelineStage enum."""

    SCHEMA_RETRIEVAL = "SchemaRetrieval"
    EMBEDDING = "Embedding"
    PROMPT_BUILDING = "PromptBuilding"
    SQL_GENERATION = "SqlGeneration"
    SQL_VALIDATION = "SqlValidation"
    DATA_IMPORT = "DataImport"


class EngineError(Exception):
    """An expected pipeline failure, returned to the caller as ``{"error", "stage"}``.

    status_code 422 = the request could not be satisfied (semantic failure);
    502/504 = an upstream model server failed or timed out.
    """

    def __init__(self, stage: Stage, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.status_code = status_code


class DatabaseUnavailable(Exception):
    """The user's database could not be reached or did not answer in time.

    ``reason`` is one short sentence that is safe to show anyone: it names the kind of failure and never the host,
    the user name or the driver's own text.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SqlExecutionError(Exception):
    """A read-only query run through a dialect failed. The message is the database's own, for the operator's eyes."""
