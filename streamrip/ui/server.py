"""FastAPI application serving the streamrip web UI."""

import asyncio
import hashlib
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..config import Config
from ..db import Downloads, Failed
from ..metadata import SearchResults
from ..rip.main import Main
from .manager import (
    MEDIA_TYPES,
    SOURCES,
    DownloadManager,
    NotAuthenticatedError,
    source_has_creds,
)

logger = logging.getLogger("streamrip")

_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(_DIR, "templates")
STATIC_DIR = os.path.join(_DIR, "static")

CODECS = ("FLAC", "ALAC", "MP3", "AAC", "OGG")


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


class SearchService:
    """Runs searches on the FastAPI event loop using its own clients.

    Clients are logged in lazily on first use so that their aiohttp
    sessions are bound to this loop.
    """

    def __init__(self, config: Config):
        self.config = config
        self._main: Main | None = None
        self._lock = asyncio.Lock()

    async def get_main(self) -> Main:
        if self._main is None:
            self._main = Main(self.config)
        return self._main

    async def search(
        self,
        source: str,
        media_type: str,
        query: str,
        limit: int = 50,
    ) -> list[dict]:
        if not source_has_creds(self.config, source):
            raise NotAuthenticatedError(source)
        async with self._lock:
            main = await self.get_main()
            client = await main.get_logged_in_client(source)
            pages = await client.search(media_type, query, limit=limit)
        if not pages:
            return []
        return SearchResults.from_pages(source, media_type, pages).as_list(source)

    async def close(self):
        if self._main is not None:
            await self._main.__aexit__()
            self._main = None


def create_app(config: Config) -> FastAPI:
    manager = DownloadManager(config)
    search_service = SearchService(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.start()
        yield
        manager.shutdown()
        await search_service.close()

    app = FastAPI(title="streamrip", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    templates.env.filters["fmt_bytes"] = format_bytes

    def render(request: Request, name: str, context: dict | None = None, **kwargs):
        return templates.TemplateResponse(request, name, context or {}, **kwargs)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return render(
            request,
            "index.html",
            {"active": "download", "sources": SOURCES, "media_types": MEDIA_TYPES},
        )

    @app.post("/search", response_class=HTMLResponse)
    async def search(
        request: Request,
        source: str = Form(...),
        media_type: str = Form(...),
        query: str = Form(...),
    ):
        if source not in SOURCES or media_type not in MEDIA_TYPES:
            return render(
                request,
                "message.html",
                {"message": "Invalid search parameters.", "level": "error"},
            )
        try:
            results = await search_service.search(source, media_type, query)
        except NotAuthenticatedError as e:
            return render(
                request, "message.html", {"message": str(e), "level": "error"}
            )
        except Exception as e:
            logger.exception("Search failed")
            return render(
                request,
                "message.html",
                {"message": f"Search failed: {e}", "level": "error"},
            )
        return render(request, "results.html", {"results": results, "query": query})

    @app.post("/download/url", response_class=HTMLResponse)
    async def download_url(request: Request, urls: str = Form(...)):
        try:
            job = manager.add_url_job(urls.splitlines())
        except (ValueError, NotAuthenticatedError) as e:
            return render(
                request, "message.html", {"message": str(e), "level": "error"}
            )
        return render(
            request,
            "message.html",
            {"message": f"Queued: {job.label}", "level": "ok"},
        )

    @app.post("/download/id", response_class=HTMLResponse)
    async def download_id(
        source: str = Form(...),
        media_type: str = Form(...),
        id: str = Form(...),
        desc: str = Form(""),
    ):
        try:
            manager.add_id_job(
                [(source, media_type, id)],
                label=desc or f"{source} {media_type} {id}",
            )
        except (ValueError, NotAuthenticatedError) as e:
            return HTMLResponse(f'<span class="error">{e}</span>')
        return HTMLResponse('<span class="queued">Queued</span>')

    @app.get("/queue", response_class=HTMLResponse)
    async def queue_fragment(request: Request):
        return render(request, "queue.html", manager.snapshot())

    @app.post("/queue/{job_id}/cancel", response_class=HTMLResponse)
    async def cancel_job(request: Request, job_id: int):
        manager.cancel(job_id)
        return render(request, "queue.html", manager.snapshot())

    @app.post("/queue/clear", response_class=HTMLResponse)
    async def clear_queue(request: Request):
        manager.clear_finished()
        return render(request, "queue.html", manager.snapshot())

    @app.get("/history", response_class=HTMLResponse)
    async def history(request: Request):
        c = config.session.database
        downloads: list = []
        failed: list = []
        if c.downloads_enabled:
            downloads = [row[0] for row in Downloads(c.downloads_path).all()]
        if c.failed_downloads_enabled:
            failed = Failed(c.failed_downloads_path).all()
        return render(
            request,
            "history.html",
            {
                "active": "history",
                "downloads_count": len(downloads),
                "downloads_recent": downloads[-100:][::-1],
                "failed": failed,
            },
        )

    @app.post("/history/retry-failed")
    async def retry_failed():
        c = config.session.database
        rows = (
            Failed(c.failed_downloads_path).all() if c.failed_downloads_enabled else []
        )
        if rows:
            try:
                manager.add_id_job(
                    [tuple(row) for row in rows],
                    label=f"Retry {len(rows)} failed download(s)",
                )
            except (ValueError, NotAuthenticatedError):
                logger.exception("Could not enqueue failed downloads")
        return RedirectResponse("/history", status_code=303)

    @app.get("/settings", response_class=HTMLResponse)
    async def settings(request: Request, saved: bool = False):
        s = config.session
        return render(
            request,
            "settings.html",
            {
                "active": "settings",
                "saved": saved,
                "folder": s.downloads.folder,
                "quality": s.qobuz.quality,
                "codec": s.conversion.codec if s.conversion.enabled else "",
                "codecs": CODECS,
                "qobuz_email": s.qobuz.email_or_userid,
                "deezer_arl_set": bool(s.deezer.arl),
                "soundcloud_client_id_set": bool(s.soundcloud.client_id),
                "auth": {
                    source: source_has_creds(config, source) for source in SOURCES
                },
            },
        )

    @app.post("/settings")
    async def save_settings(
        folder: str = Form(""),
        quality: int = Form(2),
        codec: str = Form(""),
        qobuz_email: str = Form(""),
        qobuz_password: str = Form(""),
        deezer_arl: str = Form(""),
        soundcloud_client_id: str = Form(""),
    ):
        quality = max(0, min(4, quality))
        codec = codec.upper()
        for data in (config.session, config.file):
            if folder:
                data.downloads.folder = folder
            for source in SOURCES:
                setattr(data.get_source(source), "quality", quality)
            if codec in CODECS:
                data.conversion.enabled = True
                data.conversion.codec = codec
            else:
                data.conversion.enabled = False
            if qobuz_email:
                data.qobuz.email_or_userid = qobuz_email
            if qobuz_password:
                data.qobuz.password_or_token = hashlib.md5(
                    qobuz_password.encode("utf-8")
                ).hexdigest()
                data.qobuz.use_auth_token = False
            if deezer_arl:
                data.deezer.arl = deezer_arl
            if soundcloud_client_id:
                data.soundcloud.client_id = soundcloud_client_id
        config.file.set_modified()
        config.save_file()
        return RedirectResponse("/settings?saved=1", status_code=303)

    @app.post("/settings/tidal/start", response_class=HTMLResponse)
    async def tidal_start(request: Request):
        main = await search_service.get_main()
        client = main.clients["tidal"]
        try:
            device_code, uri = await client._get_device_code()
        except Exception as e:
            logger.exception("Tidal login failed to start")
            return render(
                request,
                "tidal_status.html",
                {"state": "error", "error": str(e)},
            )
        app.state.tidal_flow = {
            "device_code": device_code,
            "client": client,
            "url": f"https://{uri}",
        }
        return render(
            request,
            "tidal_status.html",
            {"state": "pending", "url": f"https://{uri}"},
        )

    @app.get("/settings/tidal/poll", response_class=HTMLResponse)
    async def tidal_poll(request: Request):
        flow = getattr(app.state, "tidal_flow", None)
        if flow is None:
            return render(
                request,
                "tidal_status.html",
                {"state": "error", "error": "No login in progress."},
            )
        status, info = await flow["client"]._get_auth_status(flow["device_code"])
        if status == 2:
            return render(
                request,
                "tidal_status.html",
                {"state": "pending", "url": flow["url"]},
            )
        if status != 0:
            app.state.tidal_flow = None
            return render(
                request,
                "tidal_status.html",
                {"state": "error", "error": "Login failed or expired."},
            )

        for data in (config.session, config.file):
            data.tidal.user_id = str(info["user_id"])
            data.tidal.country_code = str(info["country_code"])
            data.tidal.access_token = str(info["access_token"])
            data.tidal.refresh_token = str(info["refresh_token"])
            data.tidal.token_expiry = str(info["token_expiry"])
        config.file.set_modified()
        config.save_file()
        flow["client"]._update_authorization_from_config()
        flow["client"].logged_in = True
        app.state.tidal_flow = None
        return render(request, "tidal_status.html", {"state": "done"})

    return app
