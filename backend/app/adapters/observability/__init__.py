import json
import logging
from app.core.context import AccessContext
from app.core.redaction import Redactor
from app.adapters.protocols import RedactedEvent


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
