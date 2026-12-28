import re
from collections.abc import Iterable, Mapping

MASK = "********"
MIN_SECRET_LENGTH = 4
SHORT_SECRET_BOUNDARY_THRESHOLD = 8
_NON_SECRET_LITERALS = frozenset(
    {"true", "false", "null", "none", "yes", "no", "on", "off"}
)
_PLAIN_SHORT_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]+$")
TOKENS = re.compile(
    r"(?<![A-Za-z0-9])(?:github_pat_|ghp_|glpat-|gldt-|glrt-|sk-|aof_tok_)[A-Za-z0-9_.-]+"
    r"|(?<![A-Za-z0-9_])Bearer[ \t]+[^\s,;\"']+"
    r"|https?://[^/\s@]+@",
    re.IGNORECASE,
)


def _is_token_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("_", "-")


def _is_redactable_secret(secret: str) -> bool:
    stripped = secret.strip()
    if len(stripped) < MIN_SECRET_LENGTH:
        return False
    return stripped.lower() not in _NON_SECRET_LITERALS


def _needs_word_boundaries(secret: str) -> bool:
    return len(secret) < SHORT_SECRET_BOUNDARY_THRESHOLD and bool(
        _PLAIN_SHORT_SECRET_RE.fullmatch(secret)
    )


def _has_token_boundaries(value: str, start: int, stop: int) -> bool:
    if start > 0 and _is_token_char(value[start - 1]):
        return False
    if stop < len(value) and _is_token_char(value[stop]):
        return False
    return True


class Redactor:
    def __init__(self, secrets: Iterable[str] = ()):
        if isinstance(secrets, Mapping):
            secrets = secrets.values()
        elif isinstance(secrets, str):
            secrets = (secrets,)
        self.secrets = sorted(
            {s for s in secrets if isinstance(s, str) and _is_redactable_secret(s)},
            key=len,
            reverse=True,
        )
        self._boundary_secrets = frozenset(
            s for s in self.secrets if _needs_word_boundaries(s)
        )

    def redact(self, value: str) -> str:
        spans = [match.span() for match in TOKENS.finditer(value)]
        for secret in self.secrets:
            bounded = secret in self._boundary_secrets
            start = value.find(secret)
            while start >= 0:
                stop = start + len(secret)
                if not bounded or _has_token_boundaries(value, start, stop):
                    spans.append((start, stop))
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
