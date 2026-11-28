from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import mimetypes
import os
import secrets
import threading
import webbrowser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse, urlsplit

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .i18n import (
    LANGUAGES,
    LANGUAGE_ENV,
    browser_language,
    current_language,
    dashboard_strings,
    language_tag,
    user_text,
)

logger = logging.getLogger(__name__)

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORTS = tuple(range(18711, 18721))
COOKIE_NAME = "wt_insights_local"
LANGUAGE_COOKIE = "wt_insights_local_language"
WEB_ROOT = Path(__file__).resolve().parent / "web"
STATIC_FILES = {
    "/static/companion.css": WEB_ROOT / "static" / "companion.css",
    "/static/companion.js": WEB_ROOT / "static" / "companion.js",
}


class DashboardError(RuntimeError):
    pass


class _DashboardHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _validated_remote_base(value: str) -> str:
    parsed = urlparse(value)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("dashboard remote base URL is invalid")
    if parsed.scheme == "http" and parsed.hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise ValueError("dashboard remote base URL must use HTTPS")
    return f"{parsed.scheme}://{parsed.netloc}"


class LocalDashboardServer:
    """Loopback-only settings and diagnostics console.

    The configured server displays rosters and threat grades. This page shows
    whether 8111 answers, how many rows OCR read, and whether the upload
    landed. It also manages local settings.
    No VPS credential is ever sent to the browser.
    """

    def __init__(
        self,
        diagnostics_provider: Callable[[], dict[str, Any]],
        *,
        remote_base_url: str,
        ports: tuple[int, ...] = DEFAULT_PORTS,
        browser_open: Callable[[str], Any] = webbrowser.open,
        access_token: str | None = None,
        settings_provider: Callable[[], dict[str, Any]] | None = None,
        settings_updater: (
            Callable[[Any], dict[str, Any]] | None
        ) = None,
    ) -> None:
        if not ports:
            raise ValueError("at least one dashboard port is required")
        if (settings_provider is None) != (settings_updater is None):
            raise ValueError(
                "dashboard settings provider and updater must be paired"
            )
        self.diagnostics_provider = diagnostics_provider
        self.settings_provider = settings_provider
        self.settings_updater = settings_updater
        self.remote_base_url = _validated_remote_base(remote_base_url)
        self.ports = ports
        self.browser_open = browser_open
        self.access_token = access_token or secrets.token_urlsafe(24)
        self.cookie_value = secrets.token_urlsafe(24)
        self._server: _DashboardHttpServer | None = None
        self._thread: threading.Thread | None = None
        self._bootstrap_lock = threading.Lock()
        self._bootstrap_consumed = False
        self._language_override = language_tag(os.getenv(LANGUAGE_ENV))
        self._pages = {language: self._render_page(language) for language in LANGUAGES}

    @property
    def port(self) -> int | None:
        return self._server.server_port if self._server else None

    @property
    def base_url(self) -> str | None:
        return (
            f"http://{LOOPBACK_HOST}:{self.port}"
            if self.port is not None
            else None
        )

    @property
    def bootstrap_url(self) -> str | None:
        base = self.base_url
        return f"{base}/bootstrap?token={self.access_token}" if base else None

    def _asset_version(self) -> str:
        digest = hashlib.sha256()
        for path in STATIC_FILES.values():
            digest.update(path.read_bytes())
        return digest.hexdigest()[:12]

    def _render_page(self, language: str) -> bytes:
        environment = Environment(
            loader=FileSystemLoader(str(WEB_ROOT / "templates")),
            autoescape=select_autoescape(("html", "xml")),
        )
        template = environment.get_template("companion.html")
        strings = dashboard_strings(language)
        return template.render(
            v=self._asset_version(),
            diagnostics_endpoint="/api/diagnostics",
            settings_endpoint=(
                "/api/settings" if self.settings_provider else None
            ),
            remote_base_url=self.remote_base_url,
            language=language,
            languages=LANGUAGES,
            s=strings,
            js_strings={
                key.removeprefix("js."): value
                for key, value in strings.items()
                if key.startswith("js.")
            } | {key: strings[key] for key in ("auto", "awaiting_profile", "nickname", "no_session")},
        ).encode("utf-8")

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "WTInsightsLocal/1"
            sys_version = ""

            def log_message(self, fmt: str, *args: Any) -> None:
                logger.debug("dashboard: " + fmt, *args)

            def _security_headers(self) -> None:
                self.send_header("Cache-Control", "no-store")
                self.send_header("Pragma", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self'; "
                    "style-src 'self'; img-src 'self' data:; "
                    "connect-src 'self'; frame-ancestors 'none'; "
                    "base-uri 'none'; form-action 'none'",
                )

            def _send(
                self,
                status: int,
                body: bytes,
                content_type: str,
                *,
                cookie: str | None = None,
                location: str | None = None,
                language: str | None = None,
                remember_language: bool = False,
            ) -> None:
                self.send_response(status)
                self._security_headers()
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                if cookie:
                    self.send_header(
                        "Set-Cookie",
                        f"{COOKIE_NAME}={cookie}; Path=/; HttpOnly; "
                        "SameSite=Strict; Max-Age=86400",
                    )
                if location:
                    self.send_header("Location", location)
                if language:
                    self.send_header("Content-Language", language)
                if remember_language:
                    self.send_header(
                        "Set-Cookie",
                        f"{LANGUAGE_COOKIE}={language}; Path=/; HttpOnly; "
                        "SameSite=Strict; Max-Age=31536000",
                    )
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _request_origin_allowed(
                self,
                *,
                require_origin: bool = False,
            ) -> bool:
                try:
                    address = ipaddress.ip_address(self.client_address[0])
                except ValueError:
                    return False
                if not address.is_loopback:
                    return False
                port = dashboard.port
                allowed_hosts = {
                    f"{LOOPBACK_HOST}:{port}",
                    f"localhost:{port}",
                }
                if (self.headers.get("Host") or "").lower() not in allowed_hosts:
                    return False
                origin = self.headers.get("Origin")
                if require_origin and not origin:
                    return False
                if origin and origin.lower() not in {
                    f"http://{LOOPBACK_HOST}:{port}",
                    f"http://localhost:{port}",
                }:
                    return False
                return True

            def _send_json(
                self,
                status: int,
                payload: dict[str, Any],
            ) -> None:
                self._send(
                    status,
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            def _cookies(self) -> SimpleCookie:
                cookie = SimpleCookie()
                try:
                    cookie.load(self.headers.get("Cookie", ""))
                except Exception:  # noqa: BLE001 - malformed cookie is unauthenticated
                    cookie.clear()
                return cookie

            def _authenticated(self) -> bool:
                supplied = self._cookies().get(COOKIE_NAME)
                return bool(
                    supplied
                    and hmac.compare_digest(
                        supplied.value, dashboard.cookie_value
                    )
                )

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
                if not self._request_origin_allowed():
                    self._send(
                        HTTPStatus.FORBIDDEN,
                        b"forbidden",
                        "text/plain; charset=utf-8",
                    )
                    return
                parsed = urlsplit(self.path)
                if parsed.path == "/bootstrap":
                    supplied = parse_qs(parsed.query).get("token", [""])[0]
                    with dashboard._bootstrap_lock:
                        allowed = (
                            not dashboard._bootstrap_consumed
                            and hmac.compare_digest(
                                supplied, dashboard.access_token
                            )
                        )
                        if allowed:
                            dashboard._bootstrap_consumed = True
                    if not allowed:
                        self._send(
                            HTTPStatus.FORBIDDEN,
                            b"forbidden",
                            "text/plain; charset=utf-8",
                        )
                        return
                    self._send(
                        HTTPStatus.SEE_OTHER,
                        b"",
                        "text/plain; charset=utf-8",
                        cookie=dashboard.cookie_value,
                        location="/",
                    )
                    return
                if not self._authenticated():
                    self._send(
                        HTTPStatus.UNAUTHORIZED,
                        b"open this page from WT Insights Companion",
                        "text/plain; charset=utf-8",
                    )
                    return
                if parsed.path == "/":
                    requested = language_tag(parse_qs(parsed.query).get("lang", [None])[0])
                    saved = self._cookies().get(LANGUAGE_COOKIE)
                    language = (
                        requested
                        or language_tag(saved.value if saved else None)
                        or dashboard._language_override
                        or browser_language(self.headers.get("Accept-Language", ""))
                        or current_language()
                    )
                    self._send(
                        HTTPStatus.OK,
                        dashboard._pages[language],
                        "text/html; charset=utf-8",
                        language=language,
                        remember_language=requested is not None,
                    )
                    return
                if parsed.path == "/api/diagnostics":
                    try:
                        payload = dashboard.diagnostics_provider()
                        body = json.dumps(
                            payload,
                            ensure_ascii=False,
                            allow_nan=False,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    except Exception:  # noqa: BLE001 - never leak local errors
                        logger.exception("本地控制台读取采集诊断失败")
                        self._send(
                            HTTPStatus.SERVICE_UNAVAILABLE,
                            b'{"detail":"diagnostics unavailable"}',
                            "application/json; charset=utf-8",
                        )
                        return
                    self._send(
                        HTTPStatus.OK,
                        body,
                        "application/json; charset=utf-8",
                    )
                    return
                if parsed.path == "/api/settings":
                    if dashboard.settings_provider is None:
                        self._send(
                            HTTPStatus.NOT_FOUND,
                            b"not found",
                            "text/plain; charset=utf-8",
                        )
                        return
                    try:
                        payload = dashboard.settings_provider()
                    except Exception:  # noqa: BLE001 - do not leak paths
                        logger.exception("本机设置读取失败")
                        self._send_json(
                            HTTPStatus.SERVICE_UNAVAILABLE,
                            {"detail": "settings unavailable"},
                        )
                        return
                    self._send_json(HTTPStatus.OK, payload)
                    return
                asset = STATIC_FILES.get(parsed.path)
                if asset is not None:
                    content_type = (
                        mimetypes.guess_type(asset.name)[0]
                        or "application/octet-stream"
                    )
                    self._send(
                        HTTPStatus.OK,
                        asset.read_bytes(),
                        content_type,
                    )
                    return
                self._send(
                    HTTPStatus.NOT_FOUND,
                    b"not found",
                    "text/plain; charset=utf-8",
                )

            def do_PUT(self) -> None:  # noqa: N802 - stdlib handler contract
                if not self._request_origin_allowed(
                    require_origin=True
                ):
                    self._send(
                        HTTPStatus.FORBIDDEN,
                        b"forbidden",
                        "text/plain; charset=utf-8",
                    )
                    return
                if not self._authenticated():
                    self._send(
                        HTTPStatus.UNAUTHORIZED,
                        b"open this page from WT Insights Companion",
                        "text/plain; charset=utf-8",
                    )
                    return
                parsed = urlsplit(self.path)
                if (
                    parsed.path != "/api/settings"
                    or parsed.query
                    or dashboard.settings_updater is None
                ):
                    self._send(
                        HTTPStatus.NOT_FOUND,
                        b"not found",
                        "text/plain; charset=utf-8",
                    )
                    return
                content_type = (
                    self.headers.get("Content-Type", "")
                    .split(";", 1)[0]
                    .strip()
                    .casefold()
                )
                if content_type != "application/json":
                    self._send_json(
                        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                        {"detail": "application/json required"},
                    )
                    return
                try:
                    content_length = int(
                        self.headers.get("Content-Length", "")
                    )
                except ValueError:
                    content_length = -1
                if not 1 <= content_length <= 4096:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"detail": "invalid request size"},
                    )
                    return
                try:
                    payload = json.loads(
                        self.rfile.read(content_length).decode("utf-8")
                    )
                    assert dashboard.settings_updater is not None
                    result = dashboard.settings_updater(payload)
                except (
                    UnicodeDecodeError,
                    json.JSONDecodeError,
                    ValueError,
                ) as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"detail": str(exc)[:200] or "invalid settings"},
                    )
                    return
                except Exception:  # noqa: BLE001 - never leak local paths
                    logger.exception("本机设置保存失败")
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"detail": "settings save failed"},
                    )
                    return
                self._send_json(HTTPStatus.OK, result)

        return Handler

    def start(self, *, open_browser: bool = True) -> str:
        if self._server is not None:
            assert self.bootstrap_url is not None
            return self.bootstrap_url
        with self._bootstrap_lock:
            self._bootstrap_consumed = False
        last_error: OSError | None = None
        for port in self.ports:
            try:
                self._server = _DashboardHttpServer(
                    (LOOPBACK_HOST, port), self._handler()
                )
                break
            except OSError as exc:
                last_error = exc
        if self._server is None:
            raise DashboardError(
                f"could not bind a loopback dashboard port: {last_error}"
            )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="wt-local-dashboard",
            daemon=True,
        )
        self._thread.start()
        assert self.base_url is not None
        assert self.bootstrap_url is not None
        logger.info(user_text(
            "本机控制台已启动：%s",
            "Local console started: %s",
            "Локальная консоль запущена: %s",
        ), self.base_url)
        try:
            opened = open_browser and self.browser_open(self.bootstrap_url) is not False
        except Exception:  # noqa: BLE001 - the dashboard can still be opened manually
            opened = False
        if not opened:
            logger.warning(user_text(
                "请在本机浏览器打开此一次性授权链接：%s",
                "Open this one-time link in a browser on this computer: %s",
                "Откройте эту одноразовую ссылку в браузере на этом компьютере: %s",
            ), self.bootstrap_url)
        return self.bootstrap_url

    def stop(self, timeout: float = 5.0) -> None:
        server = self._server
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None
        self._server = None
