"""Compare and import sources, and read the local operation journal."""

from ...services import ServiceError, source_library
from ...services import sources as source_service
from ._utils import ResultDict, error_result, get_client, unlogged_tool


@unlogged_tool()
def library_compare(notebook_id: str, items: list[dict[str, str]]) -> ResultDict:
    """Compare source_id, url, or filename entries with the selected notebook."""
    try:
        client = get_client()
        sources = source_service.source_catalogue(client, notebook_id)
        return {"status": "success", **source_library.compare_catalogue(items, sources)}
    except ServiceError as error:
        return error_result(error.user_message, hint=error.hint)


@unlogged_tool()
def library_import(notebook_id: str, items: list[dict[str, str]]) -> ResultDict:
    """Import selected PDF, text, and URL sources. Stop on an unconfirmed result.

    Each item uses an operation_id UUID and one source_type. Use file_path for
    file, text and title for text, or url for url. Keep the operation IDs if a
    later call inspects the receipts or uses the same inputs again.
    """
    try:
        client = get_client()
        result = source_service.import_source_catalogue(client, notebook_id, items)
        status = (
            "success" if all(item["outcome"] == "ok" for item in result["items"]) else "partial"
        )
        return {"status": status, **result}
    except ServiceError as error:
        return error_result(error.user_message, hint=error.hint)


@unlogged_tool()
def operations_get(notebook_id: str, operation_id: str) -> ResultDict:
    """Read one saved receipt for the selected notebook and account."""
    try:
        journal, scope = source_service.source_operation_context(get_client(), notebook_id)
        receipt = journal.get(scope, operation_id)
        if receipt is None:
            return error_result("The operation was not found for the selected notebook.")
        return {"status": "success", "receipt": receipt}
    except ServiceError as error:
        return error_result(error.user_message, hint=error.hint)


@unlogged_tool()
def operations_list(
    notebook_id: str, limit: int = 50, before: str | None = None, unfinished_only: bool = False
) -> ResultDict:
    """List saved receipts for the selected notebook and account."""
    try:
        journal, scope = source_service.source_operation_context(get_client(), notebook_id)
        result = journal.list(scope, limit=limit, before=before, unfinished_only=unfinished_only)
        return {"status": "success", **result}
    except ServiceError as error:
        return error_result(error.user_message, hint=error.hint)


@unlogged_tool()
def operations_reconcile(notebook_id: str, operation_id: str) -> ResultDict:
    """Read the current state of the source ID saved in a receipt."""
    try:
        client = get_client()
        journal, scope = source_service.source_operation_context(client, notebook_id)
        result = journal.reconcile(
            scope, operation_id, lambda: source_service.source_catalogue(client, scope.notebook_id)
        )
        return {"status": "success", **result}
    except ServiceError as error:
        return error_result(error.user_message, hint=error.hint)
