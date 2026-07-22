import time

import pytest
from fastapi.testclient import TestClient

from streamrip.config import Config, set_user_defaults
from streamrip.ui.manager import (
    CANCELLED,
    DONE,
    QUEUED,
    DownloadManager,
    NotAuthenticatedError,
    source_has_creds,
)
from streamrip.ui.progress import WebProgressManager
from streamrip.ui.server import create_app


@pytest.fixture()
def config(tmp_path):
    config_path = str(tmp_path / "config.toml")
    set_user_defaults(config_path)
    config = Config(config_path)
    config.session.downloads.folder = str(tmp_path / "downloads")
    config.session.database.downloads_path = str(tmp_path / "downloads.db")
    config.session.database.failed_downloads_path = str(tmp_path / "failed.db")
    return config


@pytest.fixture()
def client(config):
    # Lifespan is not run, so the download worker thread is not started
    return TestClient(create_app(config))


class FakeMain:
    def __init__(self, config):
        self.config = config
        self.items = None
        self.urls = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def add_all(self, urls):
        self.urls = urls

    async def add_all_by_id(self, items):
        self.items = items

    async def resolve(self):
        pass

    async def rip(self):
        pass


def test_index(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Download by URL" in resp.text
    assert "Search" in resp.text


def test_search_requires_credentials(client):
    resp = client.post(
        "/search",
        data={"source": "deezer", "media_type": "track", "query": "hello"},
    )
    assert resp.status_code == 200
    assert "Not logged in to deezer" in resp.text


def test_search_invalid_params(client):
    resp = client.post(
        "/search",
        data={"source": "napster", "media_type": "track", "query": "hello"},
    )
    assert "Invalid search parameters" in resp.text


def test_search_returns_results(client, config, mocker):
    config.session.deezer.arl = "fake"
    mocker.patch(
        "streamrip.ui.server.SearchService.search",
        return_value=[
            {"source": "deezer", "media_type": "track", "id": "1", "desc": "Song by A"},
        ],
    )
    resp = client.post(
        "/search",
        data={"source": "deezer", "media_type": "track", "query": "song"},
    )
    assert resp.status_code == 200
    assert "Song by A" in resp.text
    assert 'value="1"' in resp.text


def test_download_url_invalid(client):
    resp = client.post("/download/url", data={"urls": "not a url"})
    assert "Unable to parse URL" in resp.text


def test_download_url_requires_credentials(client):
    resp = client.post(
        "/download/url",
        data={"urls": "https://www.qobuz.com/us-en/album/x/abc"},
    )
    assert "Not logged in to qobuz" in resp.text


def test_download_id_requires_credentials(client):
    resp = client.post(
        "/download/id",
        data={"source": "deezer", "media_type": "track", "id": "1", "desc": "Song"},
    )
    assert "Not logged in to deezer" in resp.text


def test_download_id_enqueues_job(client, config):
    config.session.deezer.arl = "fake"
    resp = client.post(
        "/download/id",
        data={
            "source": "deezer",
            "media_type": "track",
            "id": "1",
            "desc": "Song by A",
        },
    )
    assert "Queued" in resp.text

    resp = client.get("/queue")
    assert resp.status_code == 200
    assert "Song by A" in resp.text
    assert "queued" in resp.text


def test_cancel_queued_job(client, config):
    config.session.deezer.arl = "fake"
    client.post(
        "/download/id",
        data={"source": "deezer", "media_type": "track", "id": "1", "desc": "Song"},
    )
    resp = client.post("/queue/1/cancel")
    assert resp.status_code == 200
    assert CANCELLED in resp.text


def test_history_renders(client, config):
    from streamrip.db import Downloads, Failed

    Downloads(config.session.database.downloads_path).add(("abc123",))
    Failed(config.session.database.failed_downloads_path).add(
        ("deezer", "track", "xyz")
    )
    resp = client.get("/history")
    assert resp.status_code == 200
    assert "abc123" in resp.text
    assert "xyz" in resp.text
    assert "deezer" in resp.text


def test_retry_failed_enqueues_job(client, config):
    from streamrip.db import Failed

    config.session.deezer.arl = "fake"
    Failed(config.session.database.failed_downloads_path).add(
        ("deezer", "track", "xyz")
    )
    resp = client.post("/history/retry-failed", follow_redirects=False)
    assert resp.status_code == 303

    resp = client.get("/queue")
    assert "Retry 1 failed download(s)" in resp.text


def test_settings_page(client):
    resp = client.get("/settings")
    assert resp.status_code == 200
    assert "Settings" in resp.text
    assert "not logged in" in resp.text


def test_settings_save(client, config):
    resp = client.post(
        "/settings",
        data={
            "folder": "/tmp/music",
            "quality": "3",
            "codec": "FLAC",
            "qobuz_email": "me@example.com",
            "qobuz_password": "secret",
            "deezer_arl": "myarl",
            "soundcloud_client_id": "",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    # Session updated
    assert config.session.downloads.folder == "/tmp/music"
    assert config.session.qobuz.quality == 3
    assert config.session.deezer.quality == 3
    assert config.session.conversion.enabled
    assert config.session.conversion.codec == "FLAC"
    assert config.session.deezer.arl == "myarl"
    # Password stored as md5 hash
    assert config.session.qobuz.password_or_token != "secret"
    assert len(config.session.qobuz.password_or_token) == 32

    # Persisted to file
    reloaded = Config(config.path)
    assert reloaded.file.downloads.folder == "/tmp/music"
    assert reloaded.file.qobuz.quality == 3
    assert reloaded.file.deezer.arl == "myarl"
    assert reloaded.file.qobuz.email_or_userid == "me@example.com"


def test_source_has_creds(config):
    assert not source_has_creds(config, "qobuz")
    assert not source_has_creds(config, "tidal")
    assert not source_has_creds(config, "deezer")
    assert source_has_creds(config, "soundcloud")
    assert not source_has_creds(config, "unknown")

    config.session.deezer.arl = "x"
    assert source_has_creds(config, "deezer")


def test_manager_rejects_unauthenticated_source(config):
    manager = DownloadManager(config)
    with pytest.raises(NotAuthenticatedError):
        manager.add_id_job([("qobuz", "track", "1")])


def test_manager_rejects_invalid_url(config):
    manager = DownloadManager(config)
    with pytest.raises(ValueError):
        manager.add_url_job(["https://example.com/foo"])


def test_manager_enqueue_and_cancel(config):
    config.session.deezer.arl = "fake"
    manager = DownloadManager(config)
    job = manager.add_id_job([("deezer", "track", "1")], label="Song")
    assert job.status == QUEUED
    snap = manager.snapshot()
    assert snap["jobs"][0]["label"] == "Song"

    assert manager.cancel(job.id)
    assert not manager.cancel(job.id)

    manager.clear_finished()
    assert manager.snapshot()["jobs"] == []


def test_manager_process_job(config, mocker):
    import streamrip.ui.manager as manager_module

    config.session.deezer.arl = "fake"
    mocker.patch.object(manager_module, "Main", FakeMain)
    manager = DownloadManager(config)
    manager.start()
    try:
        job = manager.add_id_job([("deezer", "track", "1")], label="Song")
        for _ in range(100):
            if job.status == DONE:
                break
            time.sleep(0.05)
        assert job.status == DONE
        assert job.error is None
    finally:
        manager.shutdown()


def test_manager_process_job_error(config, mocker):
    import streamrip.ui.manager as manager_module

    class FailingMain(FakeMain):
        async def resolve(self):
            raise Exception("boom")

    config.session.deezer.arl = "fake"
    mocker.patch.object(manager_module, "Main", FailingMain)
    manager = DownloadManager(config)
    manager.start()
    try:
        job = manager.add_id_job([("deezer", "track", "1")])
        for _ in range(100):
            if job.status == "error":
                break
            time.sleep(0.05)
        assert job.status == "error"
        assert job.error == "boom"
    finally:
        manager.shutdown()


def test_web_progress_manager():
    manager = WebProgressManager()
    handle = manager.get_callback(1000, "Track 1")
    handle.update(250)
    handle.update(250)
    snap = manager.snapshot()
    assert snap["tracks"][0]["downloaded"] == 500
    assert snap["tracks"][0]["percent"] == 50.0
    assert not snap["tracks"][0]["done"]

    handle.done()
    snap = manager.snapshot()
    assert snap["tracks"][0]["done"]
    assert snap["tracks"][0]["downloaded"] == 1000

    manager.add_title("Album")
    manager.add_title("Album2")
    manager.remove_title("Album")
    assert manager.snapshot()["titles"] == ["Album2"]

    manager.cleanup()
    assert manager.snapshot()["tracks"] == []
    assert manager.snapshot()["titles"] == []


def test_web_progress_manager_used_by_media(config):
    """The media pipeline must route progress callbacks to the web manager."""
    import streamrip.progress as progress_module
    from streamrip.progress import get_progress_callback

    manager = DownloadManager(config)
    manager.start()
    try:
        assert progress_module._p is manager.progress
        with get_progress_callback(True, 100, "Track 1") as callback:
            callback(50)
            snap = manager.progress.snapshot()
            assert snap["tracks"][0]["downloaded"] == 50
    finally:
        manager.shutdown()
    assert progress_module._p is not manager.progress
