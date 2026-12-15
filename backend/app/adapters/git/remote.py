import base64
from datetime import datetime
import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from app.adapters.protocols import Branch, Commit, ConnectionStatus, Page, PageRequest
from app.core.errors import ServiceError, missing

from .files import (
    Blob,
    JenkinsfileSnapshot,
    ManifestScan,
    MAX_FILE_BYTES,
    invalid_repository,
    paginate,
    scan_files,
    unavailable,
    validate_sha,
)

MAX_METADATA_BYTES = 32 * 1024 * 1024
MAX_BLOB_RESPONSE = 2 * MAX_FILE_BYTES
REST_PAGE_SIZE = 100
_LINK_LAST_PAGE = re.compile(r'<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="last"')


def _parse_commit_batch(batch: Any) -> list[Commit]:
    if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
        raise unavailable()
    commits: list[Commit] = []
    for row in batch:
        commit = row["commit"]
        message = commit["message"].splitlines()
        date = datetime.fromisoformat(commit["committer"]["date"])
        if date.tzinfo is None:
            raise ValueError
        commits.append(
            Commit(validate_sha(row["sha"]), message[0] if message else "", date)
        )
    return commits


def _estimate_commit_total(
    headers: httpx.Headers, *, page_num: int, per_page: int, batch_len: int
) -> int:
    observed = (page_num - 1) * per_page + batch_len
    raw_total = headers.get("total_count") or headers.get("x-total")
    if raw_total and raw_total.isdigit():
        parsed = int(raw_total)
        if parsed >= observed:
            return parsed
    if batch_len < per_page:
        return observed
    match = _LINK_LAST_PAGE.search(headers.get("link", ""))
    if match:
        return max(int(match.group(1)) * per_page, observed)
    return observed + 1


class PinnedGitTransport(httpx.HTTPTransport):
    """Connect to the validated address while verifying TLS for the Git host."""

    def __init__(self, address: str):
        super().__init__(trust_env=False)
        self.address = address

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        headers = request.headers.copy()
        headers['Host'] = request.url.netloc.decode('ascii')
        if headers.get('User-Agent', '').startswith('python-httpx/') or 'User-Agent' not in headers:
            headers['User-Agent'] = 'AgentOpsFlow/0.1'
        pinned = httpx.Request(
            method=request.method,
            url=request.url.copy_with(host=self.address),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": request.url.host},
        )
        return super().handle_request(pinned)


class ResponseTooLarge(ServiceError):
    def __init__(self):
        super().__init__(
            503,
            "DEPENDENCY_UNAVAILABLE",
            "Git provider response exceeds its size limit",
        )


class RemoteGitRepository:
    def __init__(self, client: httpx.Client, endpoint: str, headers: dict[str, str]):
        self.client = client
        self.endpoint = endpoint
        self.headers = headers

    def _get_with_headers(
        self,
        path: str = "",
        *,
        limit: int = MAX_METADATA_BYTES,
        absent: bool = True,
        params: dict[str, str | int] | None = None,
    ) -> tuple[Any, httpx.Headers]:
        try:
            with self.client.stream(
                "GET", self.endpoint + path, params=params, headers=self.headers
            ) as response:
                status = response.status_code
                if status == 404 and absent:
                    raise missing()
                if (
                    status in {400, 401, 403, 404, 422}
                    and response.headers.get("x-ratelimit-remaining") != "0"
                ):
                    raise invalid_repository()
                if status != 200:
                    raise unavailable()
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ResponseTooLarge()
                headers = response.headers
            return json.loads(data), headers
        except (httpx.HTTPError, ValueError):
            raise unavailable() from None

    def _get(
        self,
        path: str = "",
        *,
        limit: int = MAX_METADATA_BYTES,
        absent: bool = True,
        params: dict[str, str | int] | None = None,
    ) -> Any:
        return self._get_with_headers(
            path, limit=limit, absent=absent, params=params
        )[0]

    def _rows(self, path: str, **params: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen_pages: set[tuple[str, ...]] = set()
        page = 1
        while True:
            batch = self._get(
                path, params={**params, "page": page, "per_page": REST_PAGE_SIZE}
            )
            if not isinstance(batch, list) or any(
                not isinstance(row, dict) for row in batch
            ):
                raise unavailable()
            rows.extend(batch)
            if len(batch) < REST_PAGE_SIZE:
                return rows
            # A provider that ignores pagination must fail instead of looping.
            fingerprint = tuple(str(row.get("sha", row.get("name"))) for row in batch)
            if fingerprint in seen_pages:
                raise unavailable()
            seen_pages.add(fingerprint)
            page += 1

    def test_connection(self) -> ConnectionStatus:
        if not isinstance(self._get(absent=False), dict):
            raise unavailable()
        return ConnectionStatus(True)

    def branches(self, page: PageRequest) -> Page[Branch]:
        try:
            branches = [
                Branch(row["name"], validate_sha(row["commit"]["sha"]))
                for row in self._rows("/branches")
            ]
            if any(not isinstance(branch.name, str) for branch in branches):
                raise ValueError
            return paginate(sorted(branches, key=lambda row: row.name), page)
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None

    def branch_head(self, branch: str) -> str:
        if not branch or any(ord(ch) < 33 for ch in branch) or branch in {".", ".."}:
            raise missing()
        try:
            row = self._get("/branches/" + quote(branch, safe=""))
            return validate_sha(row["commit"]["sha"])
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None

    def commits(self, branch: str, page: PageRequest) -> Page[Commit]:
        head = self.branch_head(branch)
        try:
            if page.page_size <= REST_PAGE_SIZE:
                batch, headers = self._get_with_headers(
                    "/commits",
                    params={
                        "sha": head,
                        "page": page.page,
                        "per_page": page.page_size,
                    },
                )
                commits = _parse_commit_batch(batch)
                total = _estimate_commit_total(
                    headers,
                    page_num=page.page,
                    per_page=page.page_size,
                    batch_len=len(commits),
                )
                return Page(tuple(commits), total, page.page, page.page_size)

            start = (page.page - 1) * page.page_size
            end = start + page.page_size
            first_rest = start // REST_PAGE_SIZE + 1
            last_rest = (end - 1) // REST_PAGE_SIZE + 1
            window: list[Commit] = []
            seen_pages: set[tuple[str, ...]] = set()
            total = start
            for rest_page in range(first_rest, last_rest + 1):
                batch, headers = self._get_with_headers(
                    "/commits",
                    params={
                        "sha": head,
                        "page": rest_page,
                        "per_page": REST_PAGE_SIZE,
                    },
                )
                parsed = _parse_commit_batch(batch)
                fingerprint = tuple(c.sha for c in parsed)
                if fingerprint and fingerprint in seen_pages:
                    raise unavailable()
                seen_pages.add(fingerprint)
                window.extend(parsed)
                total = _estimate_commit_total(
                    headers,
                    page_num=rest_page,
                    per_page=REST_PAGE_SIZE,
                    batch_len=len(parsed),
                )
                if len(parsed) < REST_PAGE_SIZE:
                    break
            offset = start - (first_rest - 1) * REST_PAGE_SIZE
            return Page(
                tuple(window[offset : offset + page.page_size]),
                total,
                page.page,
                page.page_size,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise unavailable() from None

    def _tree(self, sha: str, *, recursive: bool) -> tuple[list[Blob], bool]:
        sha = validate_sha(sha)
        commit = self._get("/commits/" + sha)
        if not isinstance(commit, dict) or commit.get("sha") != sha:
            raise unavailable()
        payload = self._get(
            "/git/trees/" + sha, params={"recursive": 1} if recursive else None
        )
        try:
            blobs = [
                Blob(row["path"], validate_sha(row["sha"]), row.get("size"))
                for row in payload["tree"]
                if row["type"] == "blob" and row["mode"] in {"100644", "100755"}
            ]
            if any(
                not isinstance(blob.path, str)
                or (
                    blob.size is not None
                    and (type(blob.size) is not int or blob.size < 0)
                )
                for blob in blobs
            ):
                raise ValueError
            return blobs, bool(payload.get("truncated"))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise unavailable() from None

    def _read(self, blob: Blob) -> bytes | None:
        if blob.size is not None and blob.size > MAX_FILE_BYTES:
            return None
        try:
            payload = self._get("/git/blobs/" + blob.oid, limit=MAX_BLOB_RESPONSE)
        except ResponseTooLarge:
            return None
        try:
            if payload.get("size", 0) > MAX_FILE_BYTES:
                return None
            if payload["encoding"] != "base64":
                raise ValueError
            content = base64.b64decode(
                "".join(payload["content"].split()), validate=True
            )
            return content if len(content) <= MAX_FILE_BYTES else None
        except (AttributeError, KeyError, TypeError, ValueError):
            raise unavailable() from None

    def scan(self, sha: str) -> ManifestScan:
        blobs, truncated = self._tree(sha, recursive=True)
        return scan_files(blobs, self._read, truncated)

    def jenkinsfile(self, sha: str, *, read: bool) -> JenkinsfileSnapshot:
        blobs, truncated = self._tree(sha, recursive=False)
        for blob in blobs:
            if blob.path == "Jenkinsfile":
                return JenkinsfileSnapshot(True, self._read(blob) if read else None)
        if truncated:
            raise unavailable()
        return JenkinsfileSnapshot(False)

    def read_file(self, sha: str, relpath: str) -> bytes | None:
        normalized = relpath
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
        blobs, truncated = self._tree(sha, recursive="/" in normalized)
        for blob in blobs:
            if blob.path == normalized:
                content = self._read(blob)
                if content is None:
                    from app.core.errors import ServiceError

                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        f"Repository file '{normalized}' exceeds maximum allowed size",
                    )
                return content
        if truncated:
            raise unavailable()
        return None
