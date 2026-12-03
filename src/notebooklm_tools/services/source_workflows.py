"""Prepare source writes for a batch or pipeline."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid5

from ..core.client import NotebookLMClient
from ..utils.plugin_settings import PluginSettings
from .errors import ConflictError, ValidationError
from .source_journal import (
    SourceJournal,
    SourceJournalUnavailable,
    SourceReceipt,
    SourceScope,
    receipt,
    request_digest,
    validate_operation_id,
)
from .source_library import prepare_source
from .sources import (
    AddSourceResult,
    _active_plugin_settings,
    _record_prepared_source,
    _saved_source_result,
    source_operation_context,
    source_operation_message,
)


@dataclass(frozen=True)
class WorkflowSource:
    """A source write with a notebook scope and a stable operation ID."""

    journal: SourceJournal
    scope: SourceScope
    operation_id: str
    options: dict[str, Any]
    request: dict[str, object]
    settings: PluginSettings | None
    previous: SourceReceipt | None

    def saved_result(self, saved: SourceReceipt) -> AddSourceResult:
        """Read a successful result from its saved receipt."""
        return _saved_source_result(self.options, saved)

    def send(self, client: NotebookLMClient) -> tuple[SourceReceipt, AddSourceResult | None, bool]:
        """Send the write once. Indicate whether this call sent the write."""
        try:
            saved, result = _record_prepared_source(
                client,
                self.journal,
                self.scope,
                self.operation_id,
                self.options,
                self.request,
                settings=self.settings,
                wait=False,
                wait_timeout=120.0,
            )
        except ConflictError:
            return receipt(self.operation_id, "conflict"), None, False
        except SourceJournalUnavailable:
            return receipt(self.operation_id, "journal_unavailable"), None, False
        if saved["outcome"] != "ok":
            return saved, None, False
        if result is None:
            return saved, self.saved_result(saved), False
        return saved, result, True


def prepare_workflow_sources(
    client: NotebookLMClient,
    operation_id: str | None,
    plan: dict[str, object],
    sources: Sequence[tuple[str, dict[str, object]]],
) -> list[WorkflowSource]:
    """Check each source and existing receipt before the first write."""
    if operation_id is None:
        raise ValidationError("Supply an operation ID for this workflow.")
    identifier = validate_operation_id(operation_id)
    namespace = UUID(identifier)
    settings = _active_plugin_settings()
    try:
        plan_digest = request_digest(plan)
    except (TypeError, ValueError):
        raise ValidationError("Use valid workflow parameters.") from None

    prepared = []
    for index, (notebook_id, source) in enumerate(sources):
        child_id = identifier if index == 0 else str(uuid5(namespace, f"source:{index}"))
        options, request = prepare_source(
            source, allowed_file_roots=None if settings is None else settings.allowed_file_roots
        )
        request["workflow"] = plan_digest
        journal, scope = source_operation_context(client, notebook_id)
        previous = journal.check_request(scope, child_id, request)
        prepared.append(
            WorkflowSource(journal, scope, child_id, options, request, settings, previous)
        )
    return prepared


def workflow_source_error(saved: SourceReceipt) -> str:
    """Describe why a workflow stopped a source write."""
    messages = {
        "conflict": "The operation ID belongs to a different request.",
        "journal_unavailable": "The source operation journal is unavailable.",
        "not_attempted": "The workflow stopped before this source write.",
    }
    return messages.get(saved["outcome"]) or source_operation_message(saved)[0]
