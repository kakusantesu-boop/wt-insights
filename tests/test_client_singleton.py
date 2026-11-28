from __future__ import annotations

import concurrent.futures
import threading
import time

from app.web import site


def test_gaijin_client_is_singleton_under_concurrency(monkeypatch) -> None:
    sentinel = object()
    calls = 0
    calls_lock = threading.Lock()

    def build():
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.02)
        return sentinel

    monkeypatch.setattr(site, "_client", None)
    monkeypatch.setattr(site, "_build_client", build)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: site.get_client(), range(16)))
    assert calls == 1
    assert all(result is sentinel for result in results)
