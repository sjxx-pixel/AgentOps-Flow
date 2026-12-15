from collections import deque
from threading import Lock
from time import monotonic
from app.core.errors import ServiceError


class LoginThrottle:
    def __init__(self):
        self.attempts: deque[tuple[float, str]] = deque()
        self.lock = Lock()

    def check(self, source: str):
        with self.lock:
            now = monotonic()
            while self.attempts and self.attempts[0][0] < now - 60:
                self.attempts.popleft()
            if (
                len(self.attempts) >= 1000
                or sum(host == source for _, host in self.attempts) >= 20
            ):
                raise ServiceError(429, "RATE_LIMITED", "Too many login attempts")
            self.attempts.append((now, source))
