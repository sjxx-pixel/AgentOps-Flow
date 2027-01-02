from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
import logging

from app.adapters.protocols import ConnectionStatus, FailedTraceSample, RedactedEvent
from app.core.context import AccessContext
from app.core.redaction import Redactor


class StructuredLogObservabilityAdapter:
    def __init__(self, redactor: Redactor):
        self.redactor = redactor

    def emit(self, ctx: AccessContext, event: RedactedEvent) -> None:
        attrs = {
            k: self.redactor.redact(str(v))[:256]
            for k, v in event.attributes.items()
            if k in {"status", "code", "resource_type", "duration_ms"}
        }
        logging.getLogger("agentopsflow.events").info(
            json.dumps(
                {
                    "event_id": event.event_id,
                    "name": self.redactor.redact(event.name)[:100],
                    "timestamp": event.timestamp.isoformat(),
                    "attributes": attrs,
                    "correlation_id": ctx.correlation_id,
                    "workspace_id": ctx.workspace_id,
                }
            )
        )

    def test_connection(self, ctx: AccessContext) -> ConnectionStatus:
        return ConnectionStatus(
            connected=False, detail="External observability is disabled"
        )

    def trace_url_for(self, ctx: AccessContext, trace_id: str) -> str | None:
        return None

    def fetch_failed_traces(
        self,
        ctx: AccessContext,
        *,
        limit: int = 20,
        since: datetime | None = None,
        tag: str | None = None,
        max_score: Decimal | None = None,
    ) -> tuple[FailedTraceSample, ...]:
        return ()


from app.adapters.observability.langfuse import (  # noqa: E402
    LANGFUSE_CREDENTIAL_KIND,
    LANGFUSE_MAX_RESPONSE_BYTES,
    LANGFUSE_TIMEOUT_SECONDS,
    LangfuseObservabilityAdapter,
    ObservabilityUnavailable,
    parse_langfuse_credential,
    safe_trace_url,
)
from app.adapters.observability.trace_import import (  # noqa: E402
    FAILURE_LOG_MAX_BYTES,
    MAX_RAW_SPANS_OR_RECORDS,
    MAX_RETURNED_FAILURE_RECORDS,
    NormalizedFailureRecord,
    ParsedFailureBatch,
    parse_failure_logs,
)

__all__ = [
    "FAILURE_LOG_MAX_BYTES",
    "LANGFUSE_CREDENTIAL_KIND",
    "LANGFUSE_MAX_RESPONSE_BYTES",
    "LANGFUSE_TIMEOUT_SECONDS",
    "LangfuseObservabilityAdapter",
    "MAX_RAW_SPANS_OR_RECORDS",
    "MAX_RETURNED_FAILURE_RECORDS",
    "NormalizedFailureRecord",
    "ObservabilityUnavailable",
    "ParsedFailureBatch",
    "StructuredLogObservabilityAdapter",
    "parse_failure_logs",
    "parse_langfuse_credential",
    "safe_trace_url",
]
