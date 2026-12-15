import re
from collections.abc import Iterable, Mapping

MASK = "********"
TOKENS = re.compile(
    r"(?:github_pat_|ghp_|sk-)[A-Za-z0-9_.-]+|Bearer[ \t]+[^\s,;\"']+|https?://[^/\s@]+@",
    re.IGNORECASE,
)


class Redactor:
    def __init__(self, secrets: Iterable[str] = ()):
        if isinstance(secrets, Mapping):
            secrets = secrets.values()
        elif isinstance(secrets, str):
            secrets = (secrets,)
        self.secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def redact(self, value: str) -> str:
        spans = [match.span() for match in TOKENS.finditer(value)]
        for secret in self.secrets:
            start = value.find(secret)
            while start >= 0:
                spans.append((start, start + len(secret)))
                start = value.find(secret, start + 1)
        parts: list[str] = []
        end = 0
        for start, stop in sorted(spans):
            if start >= end:
                parts.extend((value[end:start], MASK))
            end = max(end, stop)
        return "".join(parts) + value[end:]


class StreamingRedactor(Redactor):
    """Release complete lines. Fail closed for an oversized unfinished record."""

    limit = 256 * 1024

    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__(secrets)
        self.pending = ""
        self.suppressed = False

    def feed(self, chunk: str) -> str:
        if self.suppressed:
            return ""
        self.pending += chunk
        # A multiline dictionary value can span any line boundary.
        safe = (
            0 if any("\n" in s for s in self.secrets) else self.pending.rfind("\n") + 1
        )
        result = self.redact(self.pending[:safe])
        self.pending = self.pending[safe:]
        if len(self.pending) > self.limit:
            self.pending = ""
            self.suppressed = True
            return result + MASK
        return result

    def flush(self) -> str:
        result = self.redact(self.pending)
        self.pending = ""
        self.suppressed = False
        return result
