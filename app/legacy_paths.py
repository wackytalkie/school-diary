"""Old project URLs (/admin/campaigns/...) keep working after the move to /admin/projects (Round-9 prod feedback).

GET/HEAD → 301 to the same path under /admin/projects, query string kept (bookmarks, links in old e-mails).
Every other method is rewritten in place (no redirect): forms that were open before the deploy still post,
with the same CSRF token and session.
"""
from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

OLD, NEW = "/admin/campaigns", "/admin/projects"


def new_path(path: str) -> str | None:
    if path == OLD or path.startswith(OLD + "/"):
        return NEW + path[len(OLD):]
    return None


class LegacyProjectPathMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        target = new_path(scope.get("path", ""))
        if target is None:
            await self.app(scope, receive, send)
            return
        if scope.get("method") in ("GET", "HEAD"):
            query = scope.get("query_string", b"")
            location = target + ("?" + query.decode("latin-1") if query else "")
            await send({"type": "http.response.start", "status": 301,
                        "headers": [(b"location", location.encode("latin-1")),
                                    (b"content-length", b"0"), (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b""})
            return
        scope = dict(scope)
        scope["path"] = target
        scope["raw_path"] = target.encode("utf-8")
        await self.app(scope, receive, send)
