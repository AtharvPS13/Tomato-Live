import logging
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from tomato import api
from tomato.progress import MAX_AGE, Progress, healthy


def test_heartbeat_requires_every_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    path = tmp_path / "progress"
    progress = Progress(path)
    assert not healthy(path)
    for name in ("m1", "m2", "expiry"):
        progress.tick(name)
    assert not healthy(path)
    progress.tick("maintenance")
    assert healthy(path)
    now += MAX_AGE
    for name in ("m1", "m2", "expiry"):
        progress.tick(name)
    assert not healthy(path)
    now += 1
    progress.tick("maintenance")
    assert healthy(path)
    for content in ("corrupt", "nan", "999999"):
        path.write_text(content)
        assert not healthy(path)


@pytest.mark.anyio
async def test_stale_worker_has_no_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    path = tmp_path / "progress"
    monkeypatch.setenv("WORKER_HEARTBEAT", str(path))
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    app = api.create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local") as client:
        assert (await client.get("/health/live")).status_code == 200
        for stamp in (None, 0.0):
            if stamp is not None:
                path.write_text(str(time.monotonic() - 100))
            response = await client.get("/health/ready")
            assert response.status_code == 503
            assert "Worker unavailable" in response.text
    assert caplog.text.count('"state": "worker_unavailable"') == 1
    assert '"fallbacks"' in caplog.text and "unused" not in caplog.text
