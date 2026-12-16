"""Refuse request bodies over a size limit before they are read into memory (413).

A chat request is a few KB; without a limit, anyone who can reach the gateway can make it buffer and parse
a body of any size. The Content-Length header is checked first; a chunked body without one is counted as
it arrives and cut off at the limit.
"""

from __future__ import annotations

import json


class BodyLimit:
    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH") or not self.max_bytes:
            return await self.app(scope, receive, send)
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    too_big = int(value) > self.max_bytes
                except ValueError:
                    too_big = False
                if too_big:
                    return await self._refuse(send)
        seen = 0
        refused = False

        async def counted():
            nonlocal seen, refused
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.max_bytes:
                    refused = True
                    raise BodyTooLarge
            return message

        started = False

        async def tracked_send(message):
            # Frameworks turn an error while reading the body into their own 400; once we've cut the body
            # off, answer 413 in its place.
            nonlocal started
            if refused:
                if not started:
                    started = True
                    await self._refuse(send)
                return
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, counted, tracked_send)
        except BodyTooLarge:
            if not started:
                await self._refuse(send)
        except Exception:
            if not refused:
                raise
            if not started:  # the app wrapped our exception in its own; the cause is still the size
                await self._refuse(send)

    async def _refuse(self, send):
        body = json.dumps({"error": {
            "message": f"request body is over the {self.max_bytes}-byte limit", "type": "request_too_large",
        }}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


class BodyTooLarge(Exception):
    pass
