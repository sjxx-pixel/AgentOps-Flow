from abc import ABC, abstractmethod
import base64
from collections.abc import Callable
from datetime import datetime
import json
import re
import ssl
from typing import Any, Literal
from urllib.parse import quote

import httpx

from app.adapters.protocols import Branch, Commit, ConnectionStatus, Page, PageRequest
from app.core.errors import ServiceError, missing

from .files import (
    Blob,
    JenkinsfileSnapshot,
    ManifestScan,
    MAX_FILE_BYTES,
    TreeSnapshot,
    canonical_tree_digest,
    invalid_repository,
    normalize_relpath,
    paginate,
    scan_files,
    source_changed,
    unavailable,
    validate_branch_name,
    validate_sha,
)

MAX_METADATA_BYTES = 32 * 1024 * 1024
MAX_BLOB_RESPONSE = 2 * MAX_FILE_BYTES
REST_PAGE_SIZE = 100
MAX_GITLAB_TREE_PAGES = 50
_LINK_LAST_PAGE = re.compile(r'<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="last"')


def build_ssl_context(ca_bundle_pem: str | None) -> ssl.SSLContext | bool:
    if not ca_bundle_pem or not ca_bundle_pem.strip():
        return True
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cadata=ca_bundle_pem)
    return ctx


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


def _parse_gitlab_commit_batch(batch: Any) -> list[Commit]:
    if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
        raise unavailable()
    commits: list[Commit] = []
    for row in batch:
        sha = validate_sha(row["id"])
        raw_title = row.get("title")
        if isinstance(raw_title, str) and raw_title:
            subject = raw_title.splitlines()[0]
        else:
            msg = row.get("message") or ""
            if not isinstance(msg, str):
                raise ValueError
            lines = msg.splitlines()
            subject = lines[0] if lines else ""
        raw_date = row.get("committed_date") or row["created_at"]
        date = datetime.fromisoformat(raw_date)
        if date.tzinfo is None:
            raise ValueError
        commits.append(Commit(sha, subject, date))
    return commits


def _estimate_commit_total(
    headers: httpx.Headers, *, page_num: int, per_page: int, batch_len: int
) -> int:
    observed = (page_num - 1) * per_page + batch_len
    raw_total = (
        headers.get("total_count")
        or headers.get("x-total")
        or headers.get("x-total-count")
    )
    if raw_total and raw_total.isdigit():
        parsed = int(raw_total)
        if parsed >= observed:
            return parsed
    if "x-next-page" in headers and headers.get("x-next-page", "").strip() == "":
        return observed
    if batch_len < per_page:
        return observed
    match = _LINK_LAST_PAGE.search(headers.get("link", ""))
    if match:
        return max(int(match.group(1)) * per_page, observed)
    return observed + 1


class PinnedGitTransport(httpx.HTTPTransport):
    """Connect to the validated address while verifying TLS for the Git host."""

    def __init__(self, address: str, *, verify: ssl.SSLContext | bool = True):
        super().__init__(verify=verify, trust_env=False)
        self.address = address

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        headers = request.headers.copy()
        headers["Host"] = request.url.netloc.decode("ascii")
        if (
            headers.get("User-Agent", "").startswith("python-httpx/")
            or "User-Agent" not in headers
        ):
            headers["User-Agent"] = "AgentOpsFlow/0.1"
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


class _BaseHttpGitRepository(ABC):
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

    @staticmethod
    def _decode_base64_blob(payload: Any) -> bytes | None:
        try:
            if not isinstance(payload, dict):
                raise ValueError
            declared = payload.get("size", 0)
            if isinstance(declared, int) and declared > MAX_FILE_BYTES:
                return None
            if payload["encoding"] != "base64":
                raise ValueError
            content = base64.b64decode(
                "".join(payload["content"].split()), validate=True
            )
            return content if len(content) <= MAX_FILE_BYTES else None
        except (AttributeError, KeyError, TypeError, ValueError):
            raise unavailable() from None

    def _paged_commits(
        self,
        path: str,
        *,
        ref_param: str,
        head: str,
        per_page_param: str,
        page: PageRequest,
        parser: Callable[[Any], list[Commit]],
    ) -> Page[Commit]:
        if page.page_size <= REST_PAGE_SIZE:
            batch, headers = self._get_with_headers(
                path,
                params={
                    ref_param: head,
                    "page": page.page,
                    per_page_param: page.page_size,
                },
            )
            commits = parser(batch)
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
                path,
                params={
                    ref_param: head,
                    "page": rest_page,
                    per_page_param: REST_PAGE_SIZE,
                },
            )
            parsed = parser(batch)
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

    def test_connection(self) -> ConnectionStatus:
        if not isinstance(self._get(absent=False), dict):
            raise unavailable()
        return ConnectionStatus(True)

    @abstractmethod
    def _tree(self, sha: str, *, recursive: bool) -> tuple[list[Blob], bool]: ...

    @abstractmethod
    def read_blob(self, blob: Blob) -> bytes | None: ...

    def _read(self, blob: Blob) -> bytes | None:
        return self.read_blob(blob)

    def scan(self, sha: str) -> ManifestScan:
        blobs, truncated = self._tree(sha, recursive=True)
        return scan_files(blobs, self.read_blob, truncated)

    def jenkinsfile(self, sha: str, *, read: bool) -> JenkinsfileSnapshot:
        blobs, truncated = self._tree(sha, recursive=False)
        for blob in blobs:
            if blob.path == "Jenkinsfile":
                return JenkinsfileSnapshot(True, self.read_blob(blob) if read else None)
        if truncated:
            raise unavailable()
        return JenkinsfileSnapshot(False)

    def read_file(self, sha: str, relpath: str) -> bytes | None:
        normalized = normalize_relpath(relpath)
        blobs, truncated = self._tree(sha, recursive="/" in normalized)
        for blob in blobs:
            if blob.path == normalized:
                content = self.read_blob(blob)
                if content is None:
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        f"Repository file '{normalized}' exceeds maximum allowed size",
                    )
                return content
        if truncated:
            raise unavailable()
        return None


class RemoteGitRepository(_BaseHttpGitRepository):
    """GitHub, Gitee, and Gitea/Forgejo REST adapter."""

    def __init__(
        self,
        client: httpx.Client,
        endpoint: str,
        headers: dict[str, str],
        *,
        dialect: Literal["github", "gitea"] = "github",
    ):
        super().__init__(client, endpoint, headers)
        self.dialect = dialect
        self._per_page_param = "limit" if dialect == "gitea" else "per_page"
        self._commit_prefix = "/git/commits/" if dialect == "gitea" else "/commits/"

    def _branch_sha(self, row: dict[str, Any]) -> str:
        commit = row["commit"]
        if self.dialect == "gitea":
            raw = commit.get("id") or commit.get("sha")
        else:
            raw = commit["sha"]
        if not isinstance(raw, str):
            raise ValueError
        return validate_sha(raw)

    def _rows(self, path: str, **params: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen_pages: set[tuple[str, ...]] = set()
        page = 1
        while True:
            batch = self._get(
                path,
                params={**params, "page": page, self._per_page_param: REST_PAGE_SIZE},
            )
            if not isinstance(batch, list) or any(
                not isinstance(row, dict) for row in batch
            ):
                raise unavailable()
            rows.extend(batch)
            if len(batch) < REST_PAGE_SIZE:
                return rows
            fingerprint = tuple(str(row.get("sha", row.get("name"))) for row in batch)
            if fingerprint in seen_pages:
                raise unavailable()
            seen_pages.add(fingerprint)
            page += 1

    def branches(self, page: PageRequest) -> Page[Branch]:
        try:
            branches = [
                Branch(row["name"], self._branch_sha(row))
                for row in self._rows("/branches")
            ]
            if any(not isinstance(branch.name, str) for branch in branches):
                raise ValueError
            return paginate(sorted(branches, key=lambda row: row.name), page)
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None

    def branch_head(self, branch: str) -> str:
        validate_branch_name(branch)
        try:
            row = self._get("/branches/" + quote(branch, safe=""))
            if not isinstance(row, dict):
                raise ValueError
            return self._branch_sha(row)
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None

    def commits(self, branch: str, page: PageRequest) -> Page[Commit]:
        head = self.branch_head(branch)
        try:
            return self._paged_commits(
                "/commits",
                ref_param="sha",
                head=head,
                per_page_param=self._per_page_param,
                page=page,
                parser=_parse_commit_batch,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise unavailable() from None

    def _tree(self, sha: str, *, recursive: bool) -> tuple[list[Blob], bool]:
        sha = validate_sha(sha)
        commit = self._get(self._commit_prefix + sha)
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

    def _extract_tree_sha(self, commit: dict[str, Any]) -> str:
        if self.dialect == "gitea" and isinstance(commit.get("tree"), dict):
            raw_tree = commit["tree"]["sha"]
        else:
            raw_tree = commit["commit"]["tree"]["sha"]
        return validate_sha(raw_tree)

    def tree_snapshot(
        self, sha: str, *, expected_direct_parent: str | None = None
    ) -> TreeSnapshot:
        commit_sha = validate_sha(sha)
        commit = self._get(self._commit_prefix + commit_sha)
        entries: dict[str, tuple[str, Blob]] = {}
        try:
            if not isinstance(commit, dict) or commit["sha"] != commit_sha:
                raise source_changed()
            if expected_direct_parent is not None:
                raw_parents = commit.get("parents")
                if not isinstance(raw_parents, list):
                    raise source_changed()
                parent_shas = [
                    p.get("sha")
                    for p in raw_parents
                    if isinstance(p, dict) and isinstance(p.get("sha"), str)
                ]
                if parent_shas != [validate_sha(expected_direct_parent)]:
                    raise source_changed()
            tree = self._extract_tree_sha(commit)
            payload = self._get("/git/trees/" + tree, params={"recursive": 1})
            if payload["sha"] != tree or payload.get("truncated"):
                raise source_changed()
            for item in payload["tree"]:
                if item["type"] == "tree":
                    continue
                path = item["path"]
                size = item.get("size")
                if path in entries or (
                    size is not None and (type(size) is not int or size < 0)
                ):
                    raise source_changed()
                if item["mode"] == "100644" and item["type"] != "blob":
                    raise source_changed()
                entries[path] = (
                    item["mode"],
                    Blob(path, validate_sha(item["sha"]), size),
                )
            return TreeSnapshot(tree, entries)
        except (KeyError, ValueError, TypeError, AttributeError):
            raise unavailable() from None

    def read_blob(self, blob: Blob) -> bytes | None:
        if blob.size is not None and blob.size > MAX_FILE_BYTES:
            return None
        try:
            payload = self._get("/git/blobs/" + blob.oid, limit=MAX_BLOB_RESPONSE)
        except ResponseTooLarge:
            return None
        return self._decode_base64_blob(payload)


class GitLabGitRepository(_BaseHttpGitRepository):
    """Self-hosted and SaaS GitLab REST API v4 adapter."""

    def _gitlab_rows(
        self,
        path: str,
        *,
        params: dict[str, str | int] | None = None,
        max_pages: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        rows: list[dict[str, Any]] = []
        seen_pages: set[tuple[str, ...]] = set()
        page = 1
        while True:
            query: dict[str, str | int] = {
                **(params or {}),
                "page": page,
                "per_page": REST_PAGE_SIZE,
            }
            batch, headers = self._get_with_headers(path, params=query)
            if not isinstance(batch, list) or any(
                not isinstance(row, dict) for row in batch
            ):
                raise unavailable()
            if not batch:
                return rows, False
            fingerprint = tuple(
                str(row.get("id", row.get("name", row.get("path")))) for row in batch
            )
            if fingerprint in seen_pages:
                raise unavailable()
            seen_pages.add(fingerprint)
            rows.extend(batch)
            next_page = headers.get("x-next-page")
            if next_page is not None:
                cleaned = next_page.strip()
                if not cleaned:
                    return rows, False
                if max_pages is not None and page >= max_pages:
                    return rows, True
                if not cleaned.isdigit() or int(cleaned) <= page:
                    raise unavailable()
                page = int(cleaned)
                continue
            if len(batch) < REST_PAGE_SIZE:
                return rows, False
            if max_pages is not None and page >= max_pages:
                return rows, True
            page += 1

    def branches(self, page: PageRequest) -> Page[Branch]:
        try:
            rows, _ = self._gitlab_rows("/repository/branches")
            branches = [
                Branch(row["name"], validate_sha(row["commit"]["id"])) for row in rows
            ]
            if any(not isinstance(branch.name, str) for branch in branches):
                raise ValueError
            return paginate(sorted(branches, key=lambda row: row.name), page)
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None

    def branch_head(self, branch: str) -> str:
        validate_branch_name(branch)
        try:
            row = self._get("/repository/branches/" + quote(branch, safe=""))
            if not isinstance(row, dict):
                raise ValueError
            return validate_sha(row["commit"]["id"])
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None

    def commits(self, branch: str, page: PageRequest) -> Page[Commit]:
        head = self.branch_head(branch)
        try:
            return self._paged_commits(
                "/repository/commits",
                ref_param="ref_name",
                head=head,
                per_page_param="per_page",
                page=page,
                parser=_parse_gitlab_commit_batch,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            raise unavailable() from None

    def _tree(self, sha: str, *, recursive: bool) -> tuple[list[Blob], bool]:
        commit_sha = validate_sha(sha)
        commit = self._get("/repository/commits/" + commit_sha)
        if not isinstance(commit, dict) or commit.get("id") != commit_sha:
            raise unavailable()
        params: dict[str, str | int] = {"ref": commit_sha}
        if recursive:
            params["recursive"] = "true"
        rows, truncated = self._gitlab_rows(
            "/repository/tree", params=params, max_pages=MAX_GITLAB_TREE_PAGES
        )
        try:
            blobs = [
                Blob(row["path"], validate_sha(row["id"]), None)
                for row in rows
                if row["type"] == "blob" and row["mode"] in {"100644", "100755"}
            ]
            if any(not isinstance(blob.path, str) for blob in blobs):
                raise ValueError
            return blobs, truncated
        except (AttributeError, KeyError, TypeError, ValueError):
            raise unavailable() from None

    def tree_snapshot(
        self, sha: str, *, expected_direct_parent: str | None = None
    ) -> TreeSnapshot:
        commit_sha = validate_sha(sha)
        commit = self._get("/repository/commits/" + commit_sha)
        try:
            if not isinstance(commit, dict) or commit["id"] != commit_sha:
                raise source_changed()
            if expected_direct_parent is not None:
                raw_parents = commit.get("parent_ids")
                if not isinstance(raw_parents, list) or any(
                    not isinstance(parent, str) for parent in raw_parents
                ):
                    raise source_changed()
                if raw_parents != [validate_sha(expected_direct_parent)]:
                    raise source_changed()
            rows, truncated = self._gitlab_rows(
                "/repository/tree",
                params={"ref": commit_sha, "recursive": "true"},
                max_pages=MAX_GITLAB_TREE_PAGES,
            )
            if truncated:
                raise source_changed()
            entries: dict[str, tuple[str, Blob]] = {}
            for item in rows:
                if item["type"] == "tree":
                    continue
                path = item["path"]
                mode = item["mode"]
                if not isinstance(path, str) or not isinstance(mode, str):
                    raise ValueError
                if path in entries:
                    raise source_changed()
                if mode == "100644" and item["type"] != "blob":
                    raise source_changed()
                entries[path] = (mode, Blob(path, validate_sha(item["id"]), None))
            return TreeSnapshot(canonical_tree_digest(entries), entries)
        except (KeyError, ValueError, TypeError, AttributeError):
            raise unavailable() from None

    def read_blob(self, blob: Blob) -> bytes | None:
        if blob.size is not None and blob.size > MAX_FILE_BYTES:
            return None
        try:
            payload = self._get(
                "/repository/blobs/" + blob.oid, limit=MAX_BLOB_RESPONSE
            )
        except ResponseTooLarge:
            return None
        return self._decode_base64_blob(payload)
