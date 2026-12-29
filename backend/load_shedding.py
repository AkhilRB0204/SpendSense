"""
Load shedding: cap how many requests the app works on at once.

Without a cap, an overloaded server accepts every request and queues it for its worker threads,
including requests whose clients have already given up. When load drops, that backlog can take
minutes to drain, and new requests wait behind it (the stress test saw the server unresponsive
for over a minute). With a cap, requests beyond it get an immediate 503 "busy, try again", the
backlog stays small, and the server is responsive again within seconds of load dropping.

MAX_IN_FLIGHT defaults to 32: measured locally (evaluation/performance.md), 16 shed requests
already at 100 users, 64 let admitted requests queue for the 10 database connections and
successful throughput under overload fell to ~11 req/s, 32 kept ~405 req/s of successful
requests under 2-3x overload with no errors at normal load. The health check (GET /) is never shed.
"""
import json
import os

SERVER_BUSY = "The server is busy right now, please try again in a moment."
MAX_IN_FLIGHT = int(os.getenv("MAX_IN_FLIGHT", "32"))


class InFlightLimit:
    def __init__(self, app, limit: int = MAX_IN_FLIGHT, exempt=("/",)):
        self.app, self.limit, self.exempt = app, limit, set(exempt)
        self.active = 0          # one event loop per worker: a plain counter is safe
        self.shed = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.exempt or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        if self.active >= self.limit:
            self.shed += 1
            body = json.dumps({"detail": SERVER_BUSY}).encode()
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"), (b"retry-after", b"5"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        self.active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.active -= 1
