"""Request-body limits shared by the HTTP surfaces (the REST facade and the FHIR API)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

# One body of this many bytes is read and parsed at most. Measured on the REST
# facade before it had a limit: a request within every per-item cap cost
# +1.8 GB of resident memory to materialize and still answered 200.
MAX_REQUEST_BODY_BYTES = 10_000_000

# One batch Bundle carries at most this many entries. Each entry runs an
# operation in turn on the single database connection, so an unbounded
# Bundle holds it for as long as its entries take.
MAX_BATCH_ENTRIES = 1000

JSON_MEDIA_TYPES = frozenset({"application/json", "application/fhir+json"})

UnreadableHandler = Callable[
    [MutableMapping[str, Any], Callable[[], Awaitable[dict[str, Any]]],
     Callable[[dict[str, Any]], Awaitable[None]], int, str],
    Awaitable[None],
]


def is_json_media_type(media_type: str) -> bool:
    """True for the JSON media types a request body may carry."""
    return media_type in JSON_MEDIA_TYPES or media_type.endswith("+json")


def _header(scope: MutableMapping[str, Any], name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return ""


class RequestBodyGuard:
    """Pure ASGI middleware that reads each body-carrying request up to ``max_bytes``.

    Before any handler runs, a body whose media type is not JSON is answered
    with 415 and one larger than ``max_bytes`` (declared or measured) with 413.
    Both go through ``on_unreadable``, which supplies the response so each
    surface keeps its own error shape. A body within the limit is replayed to
    the application unchanged.

    An absent ``Content-Type`` is passed on: the applications behind this
    guard answer a body without one with their own 422, as they always have.
    """

    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        max_bytes: int,
        on_unreadable: UnreadableHandler,
        *,
        json_hint: str = "application/fhir+json",
        too_large_hint: str = "",
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.on_unreadable = on_unreadable
        self.json_hint = json_hint
        self.too_large_hint = too_large_hint

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        media_type = _header(scope, b"content-type").split(";", 1)[0].strip().lower()
        if media_type and not is_json_media_type(media_type):
            await self.on_unreadable(
                scope, receive, send, 415,
                f"Unsupported Media Type {media_type!r}: request bodies must be "
                f"JSON ({self.json_hint}).",
            )
            return

        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                # The client is gone; there is nobody to answer.
                return
            chunk = message.get("body", b"")
            chunks.append(chunk)
            size += len(chunk)
            if size > self.max_bytes:
                await self.on_unreadable(
                    scope, receive, send, 413,
                    f"Request body exceeds {self.max_bytes} bytes."
                    + (f" {self.too_large_hint}" if self.too_large_hint else ""),
                )
                return
            if not message.get("more_body"):
                break

        body = b"".join(chunks)
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            # Later calls are the application asking whether the client went away.
            return await receive()

        await self.app(scope, replay, send)
