"""Per-request proxy rotation for chat upstream calls."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from urllib.parse import quote

from core.config_manager import load_config_data

SUPPORTED_PROXY_TYPES = frozenset({"socks5", "http", "https", "url"})
DIRECT_ROUTE_TYPE = "direct"
DIRECT_ROUTE_ID = "direct"
DEFAULT_URL_AUTH_HEADER = "x-proxy-key"


def with_default_direct_route(items) -> list:
    """Return configured routes, adding direct only for legacy configurations."""
    routes = list(items) if isinstance(items, list) else []
    if not any(isinstance(item, dict) and item.get("type") == DIRECT_ROUTE_TYPE for item in routes):
        routes.insert(0, {
            "id": DIRECT_ROUTE_ID,
            "name": "直连",
            "type": DIRECT_ROUTE_TYPE,
            "enabled": True,
        })
    return routes


@dataclass(frozen=True)
class ProxyRoute:
    key: str
    name: str
    proxy_url: str | None
    # URL 代理：经网关 ?target= 包装上游，不走 httpx 标准 proxy=
    url_gateway: str | None = None
    url_auth_token: str | None = None
    url_auth_header: str = DEFAULT_URL_AUTH_HEADER

    @property
    def is_url_proxy(self) -> bool:
        return bool(self.url_gateway)


class ProxyManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._signature = None
        self._routes = [ProxyRoute("direct", "DIRECT", None)]
        self._cursor = 0

    @staticmethod
    def _normalize(data: dict) -> list[ProxyRoute]:
        routes = []
        for index, item in enumerate(with_default_direct_route(data.get("proxies"))):
            if not isinstance(item, dict) or not item.get("enabled", True):
                continue
            proxy_type = str(item.get("type") or "http").lower()
            if proxy_type == DIRECT_ROUTE_TYPE:
                routes.append(ProxyRoute(DIRECT_ROUTE_ID, "直连", None))
                continue
            if proxy_type not in SUPPORTED_PROXY_TYPES:
                continue
            server = str(item.get("server") or "").strip()
            if not server:
                continue
            key = str(item.get("id") or f"proxy-{index}-{server}")
            name = str(item.get("name") or key)
            if proxy_type == "url":
                gateway = normalize_url_gateway(server)
                if not gateway:
                    continue
                token = str(item.get("password") or "").strip() or None
                header = str(item.get("username") or "").strip() or DEFAULT_URL_AUTH_HEADER
                routes.append(
                    ProxyRoute(
                        key,
                        name,
                        proxy_url=None,
                        url_gateway=gateway,
                        url_auth_token=token,
                        url_auth_header=header,
                    )
                )
                continue
            try:
                port = int(item.get("port"))
            except (TypeError, ValueError):
                continue
            if not 1 <= port <= 65535:
                continue
            url = proxy_url_from_config(item)
            routes.append(ProxyRoute(key, name, url))
        return routes

    def routes(self) -> list[ProxyRoute]:
        data = load_config_data()
        signature = repr(data.get("proxies") or [])
        with self._lock:
            if signature != self._signature:
                self._routes = self._normalize(data)
                self._signature = signature
                self._cursor = self._cursor % len(self._routes) if self._routes else 0
            return list(self._routes)

    def candidates(self) -> list[ProxyRoute]:
        routes = self.routes()
        if not routes:
            return []
        with self._lock:
            start = self._cursor % len(routes)
            self._cursor = (start + 1) % len(routes)
        return routes[start:] + routes[:start]

    def reset(self) -> None:
        with self._lock:
            self._signature = None


proxy_manager = ProxyManager()


def normalize_url_gateway(server: str) -> str | None:
    """Normalize URL-gateway base; must be absolute http(s) URL."""
    gateway = str(server or "").strip()
    if not gateway:
        return None
    lower = gateway.lower()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return None
    return gateway.rstrip("?&")


def wrap_via_url_proxy(gateway: str, upstream_url: str) -> str:
    """Build gateway request URL: {gateway}?target={encoded upstream}."""
    sep = "&" if "?" in gateway else "?"
    return f"{gateway}{sep}target={quote(upstream_url, safe='')}"


def proxy_url_from_config(item: dict) -> str:
    proxy_type = str(item.get("type") or "http").lower()
    if proxy_type == "url":
        raise ValueError("URL proxy does not use httpx proxy URL")
    scheme = "socks5h" if proxy_type == "socks5" else proxy_type
    username = str(item.get("username") or "")
    password = str(item.get("password") or "")
    auth = ""
    if username:
        auth = quote(username, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        auth += "@"
    return f"{scheme}://{auth}{str(item.get('server') or '').strip()}:{int(item.get('port'))}"
