from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .auth import Auth, COOKIE, LIFETIME
from .config import Config, writable_path
from .errors import AppError
from .settings import Settings
from .store import Store, Vault
from .subscriptions import Subscriptions


LOGGER = logging.getLogger("piktidy")


class InstanceLock:
    def __init__(self, path):
        self.path = writable_path(Path(path))
        self.stream = None

    def acquire(self):
        if self.stream is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            self.stream.write(b"0")
            self.stream.flush()
        self.stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.stream.close()
            self.stream = None
            raise RuntimeError("PikTidy v2 is already running with this data directory.") from None

    def release(self):
        if self.stream:
            self.stream.close()
            self.stream = None


class Runtime:
    def __init__(self, config, *, openlist_factory=None, search=None, releases=None, subtitle_source=None):
        from .downloads import Downloads
        from .integrations.openlist import OpenList
        from .integrations.releases import ReleaseService
        from .integrations.search import SearchService
        from .subtitles import SubtitleService
        from .worker import Worker
        from .proxy import ProxyManager

        self.config = config
        self.openlist_factory = openlist_factory or OpenList
        if config.database.exists() and not config.key_file.exists():
            raise RuntimeError("The saved database has no matching key. Restore the key backup before starting.")
        self.vault = Vault(config.key_file)
        self.store = Store(config.database)
        self.settings = Settings(self.store, self.vault, self.openlist_factory)
        self.proxy = ProxyManager(self.store, self.vault, config.data_dir)
        self.settings.proxy_manager = self.proxy
        self.auth = Auth(self.store, self.vault, config)
        self.search = search or SearchService(self.store, self.settings)
        self.releases = releases or ReleaseService(self.settings, config.data_dir)
        self.downloads = Downloads(self.store, self.vault, self.settings, self.search, self.openlist_factory)
        self.worker = Worker(self.downloads)
        self.subscriptions = Subscriptions(self.store, self.settings, self.search, self.releases,
                                           automatic=config.worker_enabled)
        self.subtitles = SubtitleService(self.store, self.settings, self.openlist_factory, subtitle_source)
        self.subtitles.workflow_lock = self.downloads.lock
        self.instance = InstanceLock(config.data_dir / "application.lock")
        self.stopping = threading.Event()
        self.subtitle_thread = None
        self.proxy.on_change = self._network_changed

    @classmethod
    def open(cls, config=None, **kwargs):
        return cls(config or Config.from_env(), **kwargs)

    def start(self):
        self.instance.acquire()
        from .inbox_repair import repair_inbox
        repair_inbox(self.store, self.settings, self.subscriptions)
        self.proxy.start()
        if not self.config.worker_enabled:
            return
        if not self.config.local_mode and not self.auth.configured():
            return
        self.worker.start()
        self.subscriptions.start()
        self.stopping.clear()

        def subtitles_loop():
            while not self.stopping.is_set():
                try:
                    self.subtitles.tick()
                except Exception as error:
                    LOGGER.warning("Subtitle background operation deferred (%s)", type(error).__name__)
                self.stopping.wait(4)

        self.subtitle_thread = threading.Thread(target=subtitles_loop, name="piktidy-subtitles", daemon=True)
        self.subtitle_thread.start()

    def _network_changed(self):
        with self.downloads.cache_lock:
            self.downloads.metadata_cache.clear()
        catalog = getattr(self.releases, "catalog", None)
        if catalog is not None:
            invalidate = getattr(catalog, "invalidate_network", None)
            if invalidate:
                invalidate()
            else:
                catalog.next_check = 0
        now = self.subscriptions.clock()
        with self.store.transaction() as conn:
            for health in self.store.all("provider_health", conn):
                if (health.get("provider") or health["id"]) != "metatube" and health.get("status") in {"blocked", "failed", "unavailable", "timeout"}:
                    self.store.delete("provider_health", health["id"], conn)
            active_subs = set()
            for subscription in self.store.all("subscriptions", conn):
                if not subscription.get("paused"):
                    active_subs.add(subscription["id"])
                    if subscription.get("provider") != "metatube":
                        subscription["next_refresh_at"] = now
                        self.store.save("subscriptions", subscription["id"], subscription, conn)
            for item in self.store.all("updates", conn):
                if (item.get("state") == "waiting_candidates" and not item.get("candidates")
                        and set(item.get("subscription_ids", [])) & active_subs):
                    item["next_search_at"] = now
                    self.store.save("updates", item["id"], item, conn)

    def close(self):
        self.stopping.set()
        self.worker.stop()
        self.subscriptions.stop()
        if self.subtitle_thread:
            self.subtitle_thread.join(timeout=3)
        for service in (self.subtitles, self.releases, self.search):
            close = getattr(service, "close", None)
            if close:
                close()
        self.proxy.close()
        threads = (self.worker.thread, self.subscriptions.thread, self.subtitle_thread)
        if not any(thread and thread.is_alive() for thread in threads):
            self.instance.release()


class BodyLimit:
    def __init__(self, app, limit=2 * 1024**2):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            return await self.app(scope, receive, send)
        chunks = bytearray()
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            chunks.extend(event.get("body", b""))
            if len(chunks) > self.limit:
                response = JSONResponse({"code": "FILE_TOO_LARGE", "message": "请求过大；字幕文件最多 1 MiB。"}, 413)
                return await response(scope, receive, send)
            if not event.get("more_body"):
                break
        pending = True

        async def complete_receive():
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": bytes(chunks), "more_body": False}
            return await receive()

        await self.app(scope, complete_receive, send)


def create_app(config=None, *, runtime=None, openlist_factory=None, search=None, releases=None, subtitle_source=None):
    runtime = runtime or Runtime.open(config, openlist_factory=openlist_factory, search=search,
                                      releases=releases, subtitle_source=subtitle_source)
    config = runtime.config

    @asynccontextmanager
    async def lifespan(app):
        runtime.start()
        try:
            yield
        finally:
            runtime.close()

    app = FastAPI(title="PikTidy v2", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.runtime = runtime
    app.state.downloads = runtime.downloads
    app.state.worker = runtime.worker
    app.state.subscriptions = runtime.subscriptions
    app.state.subtitles = runtime.subtitles

    @app.exception_handler(AppError)
    def application_error(request, error):
        return JSONResponse(error.public(), error.status)

    @app.exception_handler(RequestValidationError)
    def validation_error(request, error):
        return JSONResponse({"code": "INVALID_INPUT", "message": "输入格式无效，请检查后继续。"}, 422)

    @app.exception_handler(HTTPException)
    def http_error(request, error):
        return JSONResponse({"code": "NOT_FOUND" if error.status_code == 404 else "HTTP_ERROR",
                             "message": "找不到这个页面或操作。"}, error.status_code)

    @app.middleware("http")
    async def policy(request, call_next):
        origin = request.headers.get("origin")
        site = config.public_origin or f"{request.url.scheme}://{request.url.netloc}"
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin != site:
            return JSONResponse({"code": "ORIGIN_DENIED", "message": "请从 PikTidy 页面执行操作。"}, 403)
        try:
            response = await call_next(request)
        except Exception as error:
            LOGGER.error("Request failed (%s)", type(error).__name__)
            response = JSONResponse({"code": "SERVICE_ERROR", "message": "操作没有完成，请查看当前任务后继续。"}, 500)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        response.headers["Cache-Control"] = "no-store" if not request.url.path.startswith("/assets/") else "public, max-age=86400"
        if config.secure_cookie:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    app.add_middleware(BodyLimit)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(config.allowed_hosts), www_redirect=False)

    def authenticated(request: Request):
        return runtime.auth.require(request)

    def set_session(response, token):
        response.set_cookie(COOKIE, token, max_age=LIFETIME, httponly=True, samesite="strict",
                            secure=config.secure_cookie, path="/")

    @app.get("/healthz")
    def health():
        return {"status": "ok", "product": "PikTidy v2", "version": __version__, "pid": os.getpid()}

    @app.get("/api/session")
    def session(request: Request, response: Response):
        token = request.cookies.get(COOKIE)
        result = runtime.auth.session(token, runtime.auth.local_allowed(request))
        if not result and runtime.auth.local_allowed(request):
            token = runtime.auth.create_session("local")
            set_session(response, token)
            result = runtime.auth.session(token, True)
        return result or {"authenticated": False, "local_mode": False, "password_configured": runtime.auth.configured()}

    @app.post("/api/login")
    def login(request: Request, response: Response, body: dict = Body(...)):
        token = runtime.auth.login(body.get("password"), request.client.host if request.client else "unknown")
        set_session(response, token)
        return runtime.auth.session(token)

    @app.post("/api/logout", dependencies=[Depends(authenticated)])
    def logout(request: Request, response: Response):
        runtime.auth.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path="/")
        return {"authenticated": False}

    @app.post("/api/password", dependencies=[Depends(authenticated)])
    def password(request: Request, body: dict = Body(...)):
        return runtime.auth.change_password(body.get("current_password"), body.get("new_password"), runtime.auth.local_allowed(request))

    @app.get("/api/settings", dependencies=[Depends(authenticated)])
    def read_settings():
        return runtime.settings.public()

    @app.patch("/api/settings", dependencies=[Depends(authenticated)])
    def save_settings(body: dict = Body(...)):
        return runtime.settings.save(body)

    @app.get("/api/proxy", dependencies=[Depends(authenticated)])
    def proxy_status():
        return runtime.proxy.public()

    @app.post("/api/proxy", dependencies=[Depends(authenticated)])
    def configure_proxy(body: dict = Body(...)):
        return runtime.proxy.configure(body)

    @app.post("/api/proxy/refresh", dependencies=[Depends(authenticated)])
    def refresh_proxy(body: dict = Body(default={})):
        return runtime.proxy.refresh(direct=bool((body or {}).get("direct")))

    @app.post("/api/proxy/select", dependencies=[Depends(authenticated)])
    def select_proxy(body: dict = Body(...)):
        return runtime.proxy.select(body.get("node_id"))

    @app.post("/api/proxy/test", dependencies=[Depends(authenticated)])
    def test_proxy():
        return runtime.proxy.test()

    @app.post("/api/cloud/connect", dependencies=[Depends(authenticated)])
    def connect(body: dict = Body(...)):
        return runtime.settings.connect(body)

    @app.post("/api/cloud/test", dependencies=[Depends(authenticated)])
    def test_connection(body: dict = Body(default={})):
        return runtime.settings.test(body)

    @app.post("/api/cloud/browse", dependencies=[Depends(authenticated)])
    def browse(body: dict = Body(default={})):
        from .domain import canonical_path
        from posixpath import dirname
        path = canonical_path(body.get("path") or "/")
        changes = body.get("connection") or body.get("config") or body
        candidate = runtime.settings.draft(changes)
        with runtime.openlist_factory(candidate) as client:
            account = client.identity()
            rows = client.browse(path) if hasattr(client, "browse") else client.list(path)
        return {"path": path, "parent": dirname(path) or "/", "items": [row for row in rows if row["is_dir"] and not row.get("is_link")],
                "account": account}

    @app.post("/api/naming/preview", dependencies=[Depends(authenticated)])
    def naming(body: dict = Body(...)):
        from .domain import preview_paths
        settings = runtime.settings.read(network=False)
        if body.get("naming"):
            settings["naming"] = body["naming"]
        work = body.get("work") or body.get("draft") or {"category": "movie", "title": "示例作品", "year": 2026}
        category = work.get("category", "movie")
        settings["roots"][category] = settings["roots"].get(category) or {"movie": "/电影", "tv": "/剧集", "av": "/演员作品"}[category]
        return {"target": preview_paths(work, settings, body.get("target_dir"), body.get("target_mode") == "flat",
                                       body.get("extension", ".mkv"))}

    @app.post("/api/magnets/parse", dependencies=[Depends(authenticated)])
    def magnets(body: dict = Body(...)):
        from .domain import parse_magnet_batch
        return {"items": parse_magnet_batch(body.get("text") or body.get("lines") or "")}

    @app.post("/api/search", dependencies=[Depends(authenticated)])
    def search_resources(body: dict = Body(...)):
        return runtime.search.search(**{k: v for k, v in body.items() if k in {
            "query", "category", "sort", "cursor", "limit", "show_zero", "show_invalid"}})

    def download_payload(body):
        if body.get("update_id"):
            update = runtime.subscriptions._update(body["update_id"])
            if not any(row["id"] == body.get("candidate_id") for row in update.get("candidates", [])):
                raise AppError("CANDIDATE_CHANGED", "请选择这条更新中保存的一个资源版本。", 409)
        return body

    @app.post("/api/downloads/prepare", dependencies=[Depends(authenticated)])
    def prepare_download(body: dict = Body(...)):
        return runtime.downloads.prepare(download_payload(body))

    @app.post("/api/downloads", dependencies=[Depends(authenticated)])
    def create_download(request: Request, body: dict = Body(...)):
        key = request.headers.get("idempotency-key")
        if not key or len(key) > 120 or not key.isascii() or any(ord(x) < 33 for x in key):
            raise AppError("REQUEST_KEY_NEEDED", "请使用原下载窗口重试这笔订单。", 422)
        # A replay must survive deleted subscriptions, refreshed candidates, and changed defaults.
        if not runtime.store.get("download_requests", key):
            body = download_payload(body)
        task = runtime.downloads.create(body, key)
        if body.get("update_id"):
            runtime.subscriptions.attach(body["update_id"], task, body.get("candidate_id"))
        return task

    @app.get("/api/tasks", dependencies=[Depends(authenticated)])
    def tasks(include_hidden: bool = False):
        return {"items": runtime.downloads.list(include_hidden=include_hidden)}

    @app.get("/api/tasks/{identifier}", dependencies=[Depends(authenticated)])
    def task(identifier: str):
        return runtime.downloads.get(identifier)

    @app.post("/api/tasks/{identifier}/retry", dependencies=[Depends(authenticated)])
    def retry(identifier: str):
        return runtime.downloads.retry(identifier)

    @app.post("/api/tasks/{identifier}/rebind", dependencies=[Depends(authenticated)])
    def rebind(identifier: str):
        return runtime.downloads.rebind(identifier)

    @app.post("/api/tasks/{identifier}/review", dependencies=[Depends(authenticated)])
    def review(identifier: str, body: dict = Body(...)):
        return runtime.downloads.review(identifier, body)

    @app.post("/api/tasks/{identifier}/skip", dependencies=[Depends(authenticated)])
    def skip(identifier: str, body: dict = Body(default={})):
        return runtime.downloads.skip(identifier, body)

    @app.post("/api/tasks/{identifier}/hide", dependencies=[Depends(authenticated)])
    def hide(identifier: str):
        return runtime.downloads.hide(identifier)

    @app.post("/api/tasks/{identifier}/cleanup", dependencies=[Depends(authenticated)])
    def cleanup(identifier: str, body: dict = Body(default={})):
        return runtime.downloads.cleanup(identifier, body)

    @app.post("/api/tasks/{identifier}/reorder", dependencies=[Depends(authenticated)])
    def reorder(identifier: str, body: dict = Body(...)):
        return runtime.downloads.reorder(identifier, body)

    @app.get("/api/tasks/{identifier}/subtitles", dependencies=[Depends(authenticated)])
    def subtitle_jobs(identifier: str, language: str | None = None):
        return runtime.subtitles.list(identifier, language)

    @app.post("/api/tasks/{identifier}/subtitles/search", dependencies=[Depends(authenticated)])
    def find_subtitles(identifier: str, body: dict = Body(default={})):
        return runtime.subtitles.search(identifier, body)

    @app.post("/api/tasks/{identifier}/subtitles/{job_id}/apply", dependencies=[Depends(authenticated)])
    def apply_subtitle(identifier: str, job_id: str, body: dict = Body(...)):
        return runtime.subtitles.apply(identifier, job_id, body)

    @app.post("/api/tasks/{identifier}/subtitles/{job_id}/check", dependencies=[Depends(authenticated)])
    def check_subtitle(identifier: str, job_id: str):
        return runtime.subtitles.check(identifier, job_id)

    @app.post("/api/tasks/{identifier}/subtitles/{job_id}/reset", dependencies=[Depends(authenticated)])
    def reset_subtitle(identifier: str, job_id: str):
        return runtime.subtitles.reset(identifier, job_id)

    @app.post("/api/tasks/{identifier}/subtitles/{job_id}/download", dependencies=[Depends(authenticated)])
    def download_subtitle(identifier: str, job_id: str, body: dict = Body(default={})):
        content, filename = runtime.subtitles.download(identifier, job_id, body)
        return Response(content, media_type="application/octet-stream",
                        headers={"Content-Disposition": f"attachment; filename=\"subtitle{Path(filename).suffix}\"; filename*=UTF-8''{quote(filename)}"})

    @app.get("/api/subscriptions", dependencies=[Depends(authenticated)])
    def subscription_list():
        return runtime.subscriptions.list()

    @app.post("/api/subscriptions", dependencies=[Depends(authenticated)])
    def new_subscription(body: dict = Body(...)):
        return runtime.subscriptions.create(body)

    @app.post("/api/subscriptions/check-all", dependencies=[Depends(authenticated)])
    def check_subscriptions():
        return runtime.subscriptions.check_all()

    @app.patch("/api/subscriptions/{identifier}", dependencies=[Depends(authenticated)])
    def patch_subscription(identifier: str, body: dict = Body(...)):
        return runtime.subscriptions.patch(identifier, body)

    @app.delete("/api/subscriptions/{identifier}", dependencies=[Depends(authenticated)])
    def remove_subscription(identifier: str):
        return runtime.subscriptions.delete(identifier)

    @app.post("/api/subscriptions/{identifier}/check", dependencies=[Depends(authenticated)])
    def check_subscription(identifier: str):
        return runtime.subscriptions.check(identifier)

    @app.get("/api/updates", dependencies=[Depends(authenticated)])
    def updates(state: str | None = None, subscription_id: str | None = None):
        return runtime.subscriptions.updates(state, subscription_id)

    @app.post("/api/updates/{identifier}/search", dependencies=[Depends(authenticated)])
    def search_update(identifier: str, body: dict = Body(default={})):
        return runtime.subscriptions.search_update(identifier, body)

    @app.post("/api/updates/{identifier}/ignore", dependencies=[Depends(authenticated)])
    def ignore_update(identifier: str, body: dict = Body(default={})):
        if body.get("state") == "owned":
            return runtime.subscriptions.ignore(identifier, ignored=False, state="owned")
        return runtime.subscriptions.ignore(identifier, body.get("ignored", body.get("state") != "ready"))

    @app.get("/api/status", dependencies=[Depends(authenticated)])
    def status():
        rows = runtime.downloads.list()
        settings_public = runtime.settings.public()
        return {"active": sum(row["state"] in {"queued", "submitting", "downloading", "scanning", "archiving"} for row in rows),
                "needs_attention": sum(row["state"] in {"needs_review", "recovery_required", "submission_unknown", "failed"} or row.get("cleanup_status") == "failed" for row in rows),
                "worker_enabled": config.worker_enabled, "connected": settings_public["connected"],
                "ready": settings_public["ready"], "version": __version__}

    @app.get("/{path:path}", include_in_schema=False)
    def web(path: str):
        target = (config.web_dir / path).resolve()
        if target.is_relative_to(config.web_dir) and target.is_file():
            return FileResponse(target)
        if path.startswith("api/") or path.startswith("assets/"):
            raise HTTPException(404)
        index = config.web_dir / "index.html"
        if index.exists():
            return FileResponse(index)
        return JSONResponse({"message": "界面尚未构建。请运行启动脚本完成安装。"}, 503)

    return app
