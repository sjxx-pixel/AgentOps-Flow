from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.core.config import installation_secret


def test_concurrent_secret_publication_without_hard_links(tmp_path, monkeypatch):
    def denied(*args):
        raise PermissionError("Hard links unavailable")

    monkeypatch.setattr("app.core.config.os.link", denied)
    path = tmp_path / "master.key"
    ready = Barrier(2)

    def create(candidate):
        def generate():
            ready.wait(timeout=5)
            return candidate

        return installation_secret(path, generate)

    candidates = (b"first complete secret", b"second complete secret")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, candidates))

    published = path.read_bytes()
    assert published in candidates
    assert results == [published, published]
    assert (
        installation_secret(path, lambda: b"replacement", replace=True)
        == b"replacement"
    )
    assert list(tmp_path.iterdir()) == [path]
