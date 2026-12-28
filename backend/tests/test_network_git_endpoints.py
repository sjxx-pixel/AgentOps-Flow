"""Explicit live-network verification tests for external Git hosts.

Excluded from the default repeatable offline backend regression via `pyproject.toml`
(`-m 'not network'`). Run explicitly when external internet/DNS connectivity is available:
    pytest -m network tests/test_network_git_endpoints.py
"""

from __future__ import annotations

import pytest

from app.core.security_guards import resolve_endpoint


@pytest.mark.network
@pytest.mark.parametrize("url", ["https://github.com/octocat/Hello-World", "https://gitee.com/oschina/git-osc"])
def test_live_public_git_host_dns_resolution(url: str):
    """Verify real DNS resolution + SSRF guard acceptance for public GitHub/Gitee hosts."""
    resolved_ip = resolve_endpoint(url, allow_benchmark_fakeip=True)
    assert resolved_ip and "." in resolved_ip or ":" in resolved_ip
