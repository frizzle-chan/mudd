"""A stateful, in-memory Discord (API v10) for black-box testing discord.py bots.

The fake runs its own event loop on a background thread, so tests are ordinary
blocking code that reads like a script::

    discord = FakeDiscord()
    discord.start(ssl_context=ca.server_context(DISCORD_HOSTS))
    alice = discord.add_user("alice")
    guild = discord.add_guild("Test", members=[alice])
    room = discord.add_channel(guild, "general")
    # ... start the bot (see container.py) ...
    discord.wait_ready()
    reply = discord.send_slash_command("ping", user=alice, channel=room)
    assert "Pong" in reply.content
    discord.assert_clean()

Design rules
* Objects are plain dicts in Discord's wire format; ids are decimal strings.
  Anything that takes a user/channel/... accepts such a dict or a bare id.
* Every REST mutation also dispatches the gateway event the real service sends,
  because discord.py's cache is fed by events, not by REST responses.
* Drivers refuse what the Discord client would refuse (invisible channel,
  unknown option, disabled button), so a test cannot do the impossible.
* Unknown routes are answered 404 *and* recorded. ``assert_clean()`` turns
  them, handler crashes and rejected (400/401) requests into test failures.

Deliberately not simulated: rate limits, sharding, the voice websocket/UDP
media plane (see ``voice_endpoint``), user-installed apps, allowed_mentions,
role hierarchy, and most bot-side permission checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import json
import mimetypes
import re
import secrets
import ssl
import struct
import sys
import threading
import time
import zlib
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Concatenate, NoReturn, cast

from aiohttp import BodyPartReader, WSMsgType, web

type Obj = dict[str, Any]
type Ref = int | str | Obj

DISCORD_HOSTS = (
    "discord.com",
    "discordapp.com",
    "gateway.discord.gg",
    "cdn.discordapp.com",
    "media.discordapp.net",
)
DUMMY_TOKEN = "e2e-dummy-token.not-a-real-discord-token"

# Channel types
TEXT, DM, VOICE, CATEGORY, NEWS, STAGE, FORUM, MEDIA = 0, 1, 2, 4, 5, 13, 15, 16
NEWS_THREAD, PUBLIC_THREAD, PRIVATE_THREAD = 10, 11, 12
THREADS = {NEWS_THREAD, PUBLIC_THREAD, PRIVATE_THREAD}

# Permissions
ADD_REACTIONS, ADMINISTRATOR, VIEW_CHANNEL = 1 << 6, 1 << 3, 1 << 10
SEND_MESSAGES, EMBED_LINKS, ATTACH_FILES = 1 << 11, 1 << 14, 1 << 15
READ_HISTORY, CONNECT, SPEAK = 1 << 16, 1 << 20, 1 << 21
USE_COMMANDS, CREATE_THREADS, SEND_IN_THREADS = 1 << 31, 1 << 35, 1 << 38
SEND_POLLS = 1 << 49
ALL_PERMISSIONS = (1 << 53) - 1
EVERYONE_DEFAULT = (
    ADD_REACTIONS | VIEW_CHANNEL | SEND_MESSAGES | EMBED_LINKS | ATTACH_FILES
    | READ_HISTORY | CONNECT | SPEAK | USE_COMMANDS | CREATE_THREADS
    | SEND_IN_THREADS | SEND_POLLS
)  # fmt: skip

# Message flags
EPHEMERAL, LOADING, COMPONENTS_V2 = 1 << 6, 1 << 7, 1 << 15

# Gateway intents, and the intent each event needs (guild event, DM event).
INTENT_MEMBERS, INTENT_CONTENT = 1 << 1, 1 << 15
_EVENT_INTENTS: tuple[tuple[str, int, int], ...] = (
    ("GUILD_MEMBER_", INTENT_MEMBERS, 0),
    ("THREAD_MEMBERS_UPDATE", INTENT_MEMBERS, 0),
    ("GUILD_SCHEDULED_EVENT_", 1 << 16, 0),
    ("MESSAGE_REACTION_", 1 << 10, 1 << 13),
    ("MESSAGE_POLL_VOTE_", 1 << 24, 1 << 25),
    ("MESSAGE_", 1 << 9, 1 << 12),
    ("TYPING_START", 1 << 11, 1 << 14),
    ("VOICE_STATE_UPDATE", 1 << 7, 0),
    ("WEBHOOKS_UPDATE", 1 << 5, 0),
    ("GUILD_", 1, 0),
    ("CHANNEL_", 1, 0),
    ("THREAD_", 1, 0),
)
_DISCORD_EPOCH_MS = 1_420_070_400_000


class DriverError(AssertionError):
    """The test tried something a real Discord client would not allow."""


class BotError(AssertionError):
    """The bot did not do what was waited for, or used the API wrongly."""


class ApiError(Exception):
    """An error response, as Discord would send it."""

    def __init__(self, status: int, code: int, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class File:
    name: str
    data: bytes
    content_type: str | None = None

    @property
    def mime(self) -> str:
        guess = self.content_type or mimetypes.guess_type(self.name)[0]
        return guess or "application/octet-stream"


@dataclass(frozen=True)
class Reply:
    """How the bot answered one interaction (a snapshot)."""

    interaction_id: str
    kind: str  # message | update | modal | autocomplete | deleted | ack
    message: Obj | None = None
    followups: tuple[Obj, ...] = ()
    modal: Obj | None = None
    choices: tuple[Obj, ...] = ()

    @property
    def content(self) -> str:
        return str(self.message["content"]) if self.message else ""

    @property
    def ephemeral(self) -> bool:
        return bool(self.message and self.message["flags"] & EPHEMERAL)


@dataclass
class _Interaction:
    id: str
    token: str
    type: int
    user_id: int
    channel_id: int
    source_message: Obj | None
    created: float = field(default_factory=time.monotonic)
    response_type: int | None = None
    message: Obj | None = None
    deleted: bool = False
    followups: list[Obj] = field(default_factory=list)
    modal: Obj | None = None
    choices: list[Obj] = field(default_factory=list)
    late: bool = False

    @property
    def finished(self) -> bool:
        if self.response_type is None:
            return False
        loading = self.message is not None and self.message["flags"] & LOADING
        return self.response_type != 5 or self.deleted or not loading


@dataclass
class _Session:
    """A gateway session; it outlives its websocket so that RESUME works."""

    id: str
    intents: int
    seq: int = 0
    history: deque[tuple[int, str]] = field(default_factory=lambda: deque(maxlen=5000))
    outbox: asyncio.Queue[str | None] | None = None
    ws: web.WebSocketResponse | None = None


@dataclass
class _Fault:
    method: str
    path: re.Pattern[str]
    status: int
    body: Obj
    remaining: int


@dataclass
class _Request:
    ids: dict[str, int]
    args: dict[str, str]
    query: Mapping[str, str]
    body: Any
    files: dict[int, File]


type _Handler = Callable[["FakeDiscord", _Request], Awaitable[Any]]


def _route(method: str, path: str) -> Callable[[_Handler], _Handler]:
    def mark(handler: _Handler) -> _Handler:
        handler.__dict__.setdefault("routes", []).append((method, path))
        return handler

    return mark


def _driver[**P, R](
    method: Callable[Concatenate[FakeDiscord, P], Awaitable[R]],
) -> Callable[Concatenate[FakeDiscord, P], R]:
    """Expose an async method as a blocking call that runs on the fake's loop.

    Results are deep copies, so tests hold snapshots and never live state.
    """

    @functools.wraps(method)
    def call(self: FakeDiscord, *args: P.args, **kwargs: P.kwargs) -> R:
        async def run() -> R:
            return copy.deepcopy(await method(self, *args, **kwargs))

        return self._submit(run()).result()

    return cast(Callable[Concatenate["FakeDiscord", P], R], call)


def _id(ref: Ref) -> int:
    return int(ref["id"]) if isinstance(ref, dict) else int(ref)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _bad(message: str, code: int = 50035) -> NoReturn:
    raise ApiError(400, code, message)


def png(color: tuple[int, int, int] = (88, 101, 242), size: int = 64) -> bytes:
    """A valid solid-colour PNG, so tests need no imaging library."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\0" + bytes(color) * size) * size)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", pixels)
        + chunk(b"IEND", b"")
    )


def _walk_components(components: Iterable[Obj]) -> Iterable[Obj]:
    for item in components:
        yield item
        yield from _walk_components(item.get("components", ()))
        for key in ("accessory", "component"):
            if key in item:
                yield from _walk_components([item[key]])


class _Compressor:
    """Transport compression, as asked for in the gateway URL.

    zstd-stream (what discord.py asks for on Python 3.14+) needs Python 3.14+
    on this side too; without it the frames are sent as plain text, which
    discord.py accepts regardless of what it asked for.
    """

    def __init__(self, wanted: str | None) -> None:
        self._encode: Callable[[bytes], bytes] | None = None
        self.used: str | None = None
        if wanted == "zlib-stream":
            deflate = zlib.compressobj()
            self._encode = lambda raw: (
                deflate.compress(raw) + deflate.flush(zlib.Z_SYNC_FLUSH)
            )
        elif wanted == "zstd-stream" and sys.version_info >= (3, 14):
            from compression import zstd

            stream = zstd.ZstdCompressor()
            self._encode = lambda raw: stream.compress(
                raw, zstd.ZstdCompressor.FLUSH_BLOCK
            )
        if self._encode is not None:
            self.used = wanted

    async def send(self, ws: web.WebSocketResponse, text: str) -> None:
        if self._encode is None:
            await ws.send_str(text)
        else:
            await ws.send_bytes(self._encode(text.encode()))


class FakeDiscord:
    def __init__(
        self,
        *,
        token: str = DUMMY_TOKEN,
        bot_name: str = "e2e-bot",
        granted_intents: int = (1 << 32) - 1,
        interaction_deadline: float = 3.0,
        voice_endpoint: str | None = None,
        api_host: str = "https://discord.com",
        gateway_url: str = "wss://gateway.discord.gg",
        cdn_url: str = "https://cdn.discordapp.com",
        media_url: str = "https://media.discordapp.net",
    ) -> None:
        self.token = token
        self.port = 0
        self.interaction_deadline = interaction_deadline
        #: host[:port] sent in VOICE_SERVER_UPDATE when the bot joins a channel;
        #: None means the join is recorded but no voice server is offered.
        self.voice_endpoint = voice_endpoint
        self.api_host, self.gateway_url = api_host, gateway_url
        self.cdn_url, self.media_url = cdn_url, media_url
        self._granted_intents = granted_intents

        # What the bot did, for assertions and diagnostics.
        self.requests: list[tuple[str, str, int]] = []
        self.unknown_routes: list[str] = []
        self.rejections: list[str] = []
        self.crashes: list[str] = []
        self.voice_requests: list[Obj] = []
        self.presence: Obj | None = None
        self.tls_names: list[str | None] = []
        #: Called while waiting; should raise if the bot is gone (fail fast).
        self.check_bot_alive: Callable[[], None] = lambda: None
        self.compression: str | None = None  # in use on the latest websocket
        self.identifies = 0
        self.resumes = 0

        self._last_snowflake = 0
        self._last_request = time.monotonic()
        self._users: dict[int, Obj] = {}
        self._guilds: dict[int, Obj] = {}
        self._roles: dict[int, dict[int, Obj]] = {}
        self._members: dict[int, dict[int, Obj]] = {}
        self._voice: dict[int, dict[int, Obj]] = {}
        self._events: dict[int, dict[int, Obj]] = {}
        self._channels: dict[int, Obj] = {}
        self._thread_members: dict[int, dict[int, Obj]] = {}
        self._messages: dict[int, dict[int, Obj]] = {}
        self._pins: dict[int, dict[int, str]] = {}
        self._votes: dict[int, dict[int, list[int]]] = {}
        self._commands: dict[int | None, dict[int, Obj]] = {None: {}}
        self._webhooks: dict[int, Obj] = {}
        self._interactions: dict[str, _Interaction] = {}
        self._files: dict[str, File] = {}
        self._faults: list[_Fault] = []
        self._sessions: dict[str, _Session] = {}

        self.bot = self._make_user(bot_name, bot=True)
        self.app_owner = self._make_user("app-owner")

        self._loop = asyncio.new_event_loop()
        self._thread: threading.Thread | None = None
        self._runner: web.AppRunner | None = None

    # ------------------------------------------------------------------ server

    def start(
        self,
        *,
        host: str | None = None,
        port: int = 0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        """Serve on ``port`` (0 = any free one; see ``self.port`` afterwards).

        On Linux the relay container reaches us through the bridge address, so
        the default there is all interfaces; on macOS the VM forwards to
        loopback, so nothing is exposed to the LAN.
        """
        if ssl_context is not None:
            ssl_context.sni_callback = lambda _sock, name, _ctx: self.tls_names.append(
                name
            )
        host = host or ("127.0.0.1" if sys.platform == "darwin" else "0.0.0.0")
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="fake-discord", daemon=True
        )
        self._thread.start()
        self._submit(self._start(host, port, ssl_context)).result(10)

    async def _start(self, host: str, port: int, ctx: ssl.SSLContext | None) -> None:
        app = web.Application()
        for handler in vars(type(self)).values():
            for method, path in getattr(handler, "routes", ()):
                app.router.add_route(
                    method, "/api/v10" + path, self._endpoint(handler), name=None
                )
        app.router.add_get("/", self._gateway)
        app.router.add_route("*", "/{path:.*}", self._cdn_or_unknown)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port, ssl_context=ctx)
        await site.start()
        self.port = self._runner.addresses[0][1]

    def stop(self) -> None:
        if self._thread is None:
            return
        self._submit(self._stop()).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop.close()
        self._thread = None

    async def _stop(self) -> None:
        for session in self._sessions.values():
            if session.ws is not None:
                await session.ws.close(code=1001)
        if self._runner is not None:
            await self._runner.cleanup()

    def __enter__(self) -> FakeDiscord:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _submit[T](self, coro: Awaitable[T]) -> Future[T]:
        if self._thread is None:
            raise RuntimeError("call FakeDiscord.start() first")
        if threading.current_thread() is self._thread:
            raise RuntimeError("drivers block; do not call them from the fake's loop")
        return asyncio.run_coroutine_threadsafe(cast(Any, coro), self._loop)

    def _endpoint(self, handler: _Handler) -> Callable[[web.Request], Any]:
        async def serve(request: web.Request) -> web.Response:
            status, body = await self._serve(handler, request)
            where = f"{request.method} {request.path}"
            self._last_request = time.monotonic()
            self.requests.append((request.method, request.path, status))
            if status in (400, 401):
                self.rejections.append(f"{where} -> {status} {body.get('message')}")
            if status == 204:
                return web.Response(status=204)
            # discord.py only parses JSON if the type is exactly this, no charset
            return web.Response(
                body=json.dumps(body).encode(),
                status=status,
                content_type="application/json",
            )

        return serve

    async def _serve(self, handler: _Handler, request: web.Request) -> tuple[int, Any]:
        self._last_request = time.monotonic()
        try:
            body, files = await self._read_body(request)
            for fault in self._faults:
                if (
                    fault.remaining
                    and fault.method == request.method
                    and fault.path.search(request.path)
                ):
                    fault.remaining -= 1
                    return fault.status, fault.body
            # Webhook and interaction routes authenticate by the token in the URL.
            url_token = re.match(
                r"/api/v10/(webhooks/\d+/|interactions/)", request.path
            )
            authorized = request.headers.get("Authorization") == f"Bot {self.token}"
            if not url_token and not authorized:
                raise ApiError(401, 0, "401: Unauthorized")
            args = dict(request.match_info)
            ids = {key: int(value) for key, value in args.items() if value.isdigit()}
            result = await handler(
                self, _Request(ids, args, request.query, body, files)
            )
            return (204, None) if result is None else (200, copy.deepcopy(result))
        except ApiError as error:
            return error.status, {"code": error.code, "message": error.message}
        except Exception as error:  # a bug in the fake, or a malformed request
            self.crashes.append(f"{request.method} {request.path}: {error!r}")
            return 500, {"code": 0, "message": f"fake crashed: {error!r}"}

    @staticmethod
    async def _read_body(request: web.Request) -> tuple[Any, dict[int, File]]:
        files: dict[int, File] = {}
        body: Any = {}
        if request.content_type.startswith("multipart/"):
            async for part in await request.multipart():
                if not isinstance(part, BodyPartReader):
                    _bad("nested multipart bodies are not supported")
                name, raw = part.name or "", bytes(await part.read())
                if name == "payload_json":
                    body = json.loads(raw)
                elif match := re.fullmatch(r"files\[(\d+)\]", name):
                    files[int(match[1])] = File(part.filename or "unknown", raw)
        elif request.can_read_body:
            body = await request.json()
        return body, files

    async def _cdn_or_unknown(self, request: web.Request) -> web.Response:
        path = request.path
        if request.method == "GET" and not path.startswith("/api/"):
            stored = self._files.get(path) or self._files.get(path.rsplit(".", 1)[0])
            if stored is None and path.startswith("/embed/avatars/"):
                stored = File("avatar.png", png())
            if stored is not None:
                self.requests.append(("GET", path, 200))
                return web.Response(body=stored.data, content_type=stored.mime)
        self.requests.append((request.method, path, 404))
        self.unknown_routes.append(f"{request.method} {request.host}{path}")
        return web.json_response({"code": 0, "message": "404: Not Found"}, status=404)

    # ----------------------------------------------------------------- gateway

    async def _gateway(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(max_msg_size=0)
        if not ws.can_prepare(request).ok:
            return await self._cdn_or_unknown(request)
        await ws.prepare(request)
        compressor = _Compressor(request.query.get("compress"))
        self.compression = compressor.used
        outbox: asyncio.Queue[str | None] = asyncio.Queue()

        async def write() -> None:
            while (text := await outbox.get()) is not None:
                await compressor.send(ws, text)

        def send(op: int, data: Any = None) -> None:
            outbox.put_nowait(json.dumps({"op": op, "d": data, "s": None, "t": None}))

        writer = asyncio.create_task(write())
        session: _Session | None = None
        send(10, {"heartbeat_interval": 41250})
        try:
            async for frame in ws:
                if frame.type is not WSMsgType.TEXT:
                    continue
                message = frame.json()
                op, data = message["op"], message.get("d")
                if op == 1:
                    send(11)
                elif op == 2:
                    if data["token"] != self.token:
                        await ws.close(code=4004, message=b"Authentication failed.")
                    elif data["intents"] & ~self._granted_intents:
                        await ws.close(code=4014, message=b"Disallowed intent(s).")
                    else:
                        session = self._identify(ws, outbox, data)
                elif op == 6:
                    session = self._resume(ws, outbox, data)
                    if session is None:
                        send(9, False)
                elif session is None:
                    await ws.close(code=4003, message=b"Not authenticated.")
                elif op == 3:
                    self.presence = data
                elif op == 4:
                    self._bot_voice_request(session, data)
                elif op == 8:
                    self._member_chunks(data)
                else:
                    self.crashes.append(f"unhandled gateway opcode {op}")
        finally:
            if session is not None and session.ws is ws:
                session.ws = session.outbox = None
            outbox.put_nowait(None)
            with contextlib.suppress(Exception):
                await writer
        return ws

    def _identify(
        self, ws: web.WebSocketResponse, outbox: asyncio.Queue[str | None], data: Obj
    ) -> _Session:
        # One shard, one session: a new IDENTIFY replaces the old session.
        self._sessions.clear()
        session = _Session(secrets.token_hex(16), data["intents"], outbox=outbox, ws=ws)
        self._sessions[session.id] = session
        self.identifies += 1
        self._send(
            session,
            "READY",
            {
                "v": 10,
                "user": self.bot,
                "guilds": [{"id": str(g), "unavailable": True} for g in self._guilds],
                "private_channels": [],
                "session_id": session.id,
                "resume_gateway_url": self.gateway_url,
                "application": {"id": self.bot["id"], "flags": 0},
                "shard": data.get("shard", [0, 1]),
            },
        )
        for guild_id in self._guilds:
            self._dispatch("GUILD_CREATE", self._full_guild(guild_id), guild_id)
        return session

    def _resume(
        self, ws: web.WebSocketResponse, outbox: asyncio.Queue[str | None], data: Obj
    ) -> _Session | None:
        session = self._sessions.get(data["session_id"])
        if session is None or data["token"] != self.token:
            return None
        self.resumes += 1
        for seq, text in session.history:
            if seq > data["seq"]:
                outbox.put_nowait(text)
        session.ws, session.outbox = ws, outbox
        self._send(session, "RESUMED", {})
        return session

    def _send(self, session: _Session, event: str, data: Obj) -> None:
        session.seq += 1
        text = json.dumps({"op": 0, "t": event, "s": session.seq, "d": data})
        session.history.append((session.seq, text))
        if session.outbox is not None:
            session.outbox.put_nowait(text)

    def _dispatch(self, event: str, data: Obj, guild_id: int | None = None) -> None:
        """Send an event to the bot if its intents entitle it to the event."""
        for session in self._sessions.values():
            payload = data
            for prefix, guild_intent, dm_intent in _EVENT_INTENTS:
                if event.startswith(prefix):
                    needed = guild_intent if guild_id is not None else dm_intent
                    break
            else:
                needed = 0
            own_member = (
                event == "GUILD_MEMBER_UPDATE" and data["user"]["id"] == self.bot["id"]
            )
            if needed and not session.intents & needed and not own_member:
                continue
            if event in ("MESSAGE_CREATE", "MESSAGE_UPDATE") and guild_id is not None:
                payload = self._redact(session, data)
            self._send(session, event, payload)

    def _redact(self, session: _Session, message: Obj) -> Obj:
        """Without the message content intent, guild messages arrive hollow."""
        mentioned = any(u["id"] == self.bot["id"] for u in message["mentions"])
        own = message["author"]["id"] == self.bot["id"]
        if session.intents & INTENT_CONTENT or mentioned or own:
            return message
        hollow = {**message, "content": "", "attachments": [], "embeds": []}
        hollow["components"] = []
        hollow.pop("poll", None)
        return hollow

    def _member_chunks(self, data: Obj) -> None:
        raw = data["guild_id"]
        guild_id = int(raw[0] if isinstance(raw, list) else raw)
        members = list(self._members[guild_id].values())
        wanted = data.get("user_ids")
        not_found: list[str] = []
        if wanted is not None:
            wanted = {
                str(u) for u in (wanted if isinstance(wanted, list) else [wanted])
            }
            members = [m for m in members if m["user"]["id"] in wanted]
            not_found = sorted(wanted - {m["user"]["id"] for m in members})
        elif query := data.get("query"):
            members = [
                m
                for m in members
                if (m["nick"] or m["user"]["username"])
                .lower()
                .startswith(query.lower())
            ]
        if limit := data.get("limit"):
            members = members[:limit]
        chunks = [members[i : i + 1000] for i in range(0, len(members), 1000)] or [[]]
        for index, chunk in enumerate(chunks):
            payload: Obj = {
                "guild_id": str(guild_id),
                "members": chunk,
                "chunk_index": index,
                "chunk_count": len(chunks),
                "not_found": not_found,
            }
            if "nonce" in data:
                payload["nonce"] = data["nonce"]
            for session in self._sessions.values():
                self._send(session, "GUILD_MEMBERS_CHUNK", payload)

    def _bot_voice_request(self, session: _Session, data: Obj) -> None:
        self.voice_requests.append(data)
        guild_id = int(data["guild_id"])
        self._set_voice_state(
            guild_id, int(self.bot["id"]), data["channel_id"], session.id
        )
        if data["channel_id"] is not None and self.voice_endpoint is not None:
            self._dispatch(
                "VOICE_SERVER_UPDATE",
                {
                    "guild_id": str(guild_id),
                    "token": "e2e-voice-token",
                    "endpoint": self.voice_endpoint,
                },
            )

    def _set_voice_state(
        self, guild_id: int, user_id: int, channel: Any, session_id: str
    ) -> None:
        state = {
            "guild_id": str(guild_id),
            "channel_id": None if channel is None else str(channel),
            "user_id": str(user_id),
            "session_id": session_id,
            "deaf": False,
            "mute": False,
            "self_deaf": False,
            "self_mute": False,
            "self_video": False,
            "suppress": False,
            "request_to_speak_timestamp": None,
        }
        if channel is None:
            self._voice[guild_id].pop(user_id, None)
        else:
            self._voice[guild_id][user_id] = state
        member = self._members[guild_id][user_id]
        self._dispatch("VOICE_STATE_UPDATE", {**state, "member": member}, guild_id)

    # ------------------------------------------------------------- world model

    def _snowflake(self) -> str:
        now = (int(time.time() * 1000) - _DISCORD_EPOCH_MS) << 22
        self._last_snowflake = max(now, self._last_snowflake + 1)
        return str(self._last_snowflake)

    def _make_user(
        self, name: str, *, bot: bool = False, avatar: bytes | None = None
    ) -> Obj:
        user_id = self._snowflake()
        user: Obj = {
            "id": user_id,
            "username": name,
            "global_name": None if bot else name.title(),
            "discriminator": "0000" if bot else "0",
            "avatar": None,
            "bot": bot,
            "public_flags": 0,
        }
        if avatar is not None:
            user["avatar"] = secrets.token_hex(16)
            key = f"/avatars/{user_id}/{user['avatar']}"
            self._files[key] = File("avatar.png", avatar)
        self._users[int(user_id)] = user
        return user

    def _make_role(self, guild_id: int, body: Obj, role_id: str | None = None) -> Obj:
        roles = self._roles[guild_id]
        role = {
            "id": role_id or self._snowflake(),
            "name": body.get("name") or "new role",
            "permissions": str(body.get("permissions", EVERYONE_DEFAULT)),
            "position": len(roles),
            "color": body.get("color", 0),
            "colors": body.get("colors")
            or {"primary_color": body.get("color", 0)}
            | {"secondary_color": None, "tertiary_color": None},
            "hoist": body.get("hoist", False),
            "managed": body.get("managed", False),
            "mentionable": body.get("mentionable", False),
            "icon": None,
            "unicode_emoji": None,
            "flags": 0,
        }
        roles[int(role["id"])] = role
        return role

    def _join(self, guild_id: int, user_id: int, roles: Sequence[str] = ()) -> Obj:
        member = {
            "user": self._users[user_id],
            "nick": None,
            "avatar": None,
            "roles": list(roles),
            "joined_at": _now(),
            "premium_since": None,
            "communication_disabled_until": None,
            "deaf": False,
            "mute": False,
            "pending": False,
            "flags": 0,
        }
        self._members[guild_id][user_id] = member
        guild = self._guilds[guild_id]
        guild["member_count"] = len(self._members[guild_id])
        return member

    def _full_guild(self, guild_id: int) -> Obj:
        """The GUILD_CREATE payload.

        As on the real gateway, only the bot itself and voice users are listed
        as members; the rest must be requested with the members intent.
        """
        bot_id = int(self.bot["id"])
        voice = self._voice[guild_id]
        members = self._members[guild_id]
        channels = [
            c for c in self._channels.values() if c.get("guild_id") == str(guild_id)
        ]
        return {
            **self._guilds[guild_id],
            "roles": list(self._roles[guild_id].values()),
            "members": [members[u] for u in members if u == bot_id or u in voice],
            "channels": [c for c in channels if c["type"] not in THREADS],
            "threads": [
                self._thread_for_bot(c)
                for c in channels
                if c["type"] in THREADS and not c["thread_metadata"]["archived"]
            ],
            "voice_states": list(voice.values()),
            "guild_scheduled_events": list(self._events[guild_id].values()),
            "presences": [],
            "stage_instances": [],
            "soundboard_sounds": [],
            "large": False,
            "unavailable": False,
            "joined_at": members[bot_id]["joined_at"],
        }

    def _thread_for_bot(self, thread: Obj) -> Obj:
        member = self._thread_members[_id(thread)].get(int(self.bot["id"]))
        return {**thread, "member": member} if member else thread

    def _guild(self, guild_id: int) -> Obj:
        if guild_id not in self._guilds:
            raise ApiError(404, 10004, "Unknown Guild")
        return self._guilds[guild_id]

    def _channel(self, channel_id: int) -> Obj:
        if channel_id not in self._channels:
            raise ApiError(404, 10003, "Unknown Channel")
        return self._channels[channel_id]

    def _member(self, guild_id: int, user_id: int) -> Obj:
        self._guild(guild_id)
        if user_id not in self._members[guild_id]:
            raise ApiError(404, 10007, "Unknown Member")
        return self._members[guild_id][user_id]

    def _role(self, guild_id: int, role_id: int) -> Obj:
        self._guild(guild_id)
        if role_id not in self._roles[guild_id]:
            raise ApiError(404, 10011, "Unknown Role")
        return self._roles[guild_id][role_id]

    def _message(self, channel_id: int, message_id: int) -> Obj:
        self._channel(channel_id)
        message = self._messages[channel_id].get(message_id)
        if message is None:
            raise ApiError(404, 10008, "Unknown Message")
        return message

    def _permissions(self, user_id: int, channel: Obj) -> int:
        """Effective permissions, following Discord's documented algorithm."""
        if channel["type"] == DM:
            return ALL_PERMISSIONS & ~ADMINISTRATOR
        guild_id = int(channel["guild_id"])
        member = self._members[guild_id].get(user_id)
        if member is None:
            return 0
        if self._guilds[guild_id]["owner_id"] == str(user_id):
            return ALL_PERMISSIONS
        roles = self._roles[guild_id]
        allowed = int(roles[guild_id]["permissions"])
        for role_id in member["roles"]:
            allowed |= int(roles[int(role_id)]["permissions"])
        if allowed & ADMINISTRATOR:
            return ALL_PERMISSIONS
        if channel["type"] in THREADS:
            channel = self._channels[int(channel["parent_id"])]
        overwrites = {o["id"]: o for o in channel["permission_overwrites"]}
        steps = [[str(guild_id)], member["roles"], [str(user_id)]]
        for step in steps:
            hits = [overwrites[i] for i in step if i in overwrites]
            for hit in hits:
                allowed &= ~int(hit["deny"])
            for hit in hits:
                allowed |= int(hit["allow"])
        return allowed if allowed & VIEW_CHANNEL else 0

    def _require_bot(self, channel: Obj, permission: int) -> None:
        held = self._permissions(int(self.bot["id"]), channel)
        if not held & VIEW_CHANNEL:
            raise ApiError(403, 50001, "Missing Access")
        if not held & permission:
            raise ApiError(403, 50013, "Missing Permissions")

    # ---------------------------------------------------------------- messages

    def _store_files(self, channel_id: str, specs: Any, files: dict[int, File]) -> Any:
        attachments = []
        described = {int(s["id"]): s for s in specs or [] if int(s["id"]) in files}
        for index, file in files.items():
            attachment_id = self._snowflake()
            name = described.get(index, {}).get("filename") or file.name
            path = f"/attachments/{channel_id}/{attachment_id}/{name}"
            self._files[path] = File(name, file.data, file.content_type)
            attachment: Obj = {
                "id": attachment_id,
                "filename": name,
                "size": len(file.data),
                "url": f"{self.cdn_url}{path}?ex=e2e&is=e2e&hm=e2e",
                "proxy_url": f"{self.media_url}{path}?ex=e2e&is=e2e&hm=e2e",
                "content_type": File(name, b"", file.content_type).mime,
                "flags": 0,
            }
            if description := described.get(index, {}).get("description"):
                attachment["description"] = description
            if file.data.startswith(b"\x89PNG"):
                size = struct.unpack(">II", file.data[16:24])
                attachment["width"], attachment["height"] = size
            attachments.append(attachment)
        return attachments

    def _fill_message(self, message: Obj, body: Obj, files: dict[int, File]) -> None:
        """Validate a create/edit payload and copy it into ``message``."""
        if "content" in body:
            message["content"] = body["content"] or ""
        if len(message["content"]) > 2000:
            _bad("content: Must be 2000 or fewer in length.")
        # On edits "attachments" lists the ones to keep (plus any new files).
        if "attachments" in body:
            keep = {str(a["id"]) for a in body["attachments"] or []}
            message["attachments"] = [
                a for a in message["attachments"] if a["id"] in keep
            ]
        new = self._store_files(message["channel_id"], body.get("attachments"), files)
        message["attachments"] += new
        if "embeds" in body:
            embeds = copy.deepcopy(body["embeds"] or [])
            if len(embeds) > 10:
                _bad("embeds: Must be 10 or fewer in length.")
            urls = {
                f"attachment://{a['filename']}": a["url"]
                for a in message["attachments"]
            }
            total = 0
            for embed in embeds:
                embed.setdefault("type", "rich")
                texts = [embed.get("title"), embed.get("description")]
                texts += [embed.get("footer", {}).get("text")]
                for item in embed.get("fields", []):
                    texts += [item["name"], item["value"]]
                total += sum(len(t) for t in texts if t)
                if len(embed.get("description") or "") > 4096:
                    _bad("embeds.description: Must be 4096 or fewer in length.")
                for key in ("image", "thumbnail"):
                    if key in embed:
                        url = embed[key]["url"]
                        embed[key]["url"] = urls.get(url, url)
            if total > 6000:
                _bad("embeds: Embed size exceeds maximum size of 6000.")
            message["embeds"] = embeds
        if "components" in body:
            message["components"] = copy.deepcopy(body["components"] or [])
            for number, item in enumerate(_walk_components(message["components"]), 1):
                item.setdefault("id", number)
        if body.get("poll"):
            message["poll"] = self._make_poll(body["poll"])
        filled = ("content", "attachments", "embeds", "components", "poll")
        if not any(message.get(key) for key in filled) and not body.get("sticker_ids"):
            _bad("Cannot send an empty message", 50006)
        text = message["content"]
        message["mentions"] = [
            self._users[int(u)]
            for u in dict.fromkeys(re.findall(r"<@!?(\d+)>", text))
            if int(u) in self._users
        ]
        message["mention_roles"] = re.findall(r"<@&(\d+)>", text)
        message["mention_everyone"] = "@everyone" in text or "@here" in text

    @staticmethod
    def _make_poll(body: Obj) -> Obj:
        if not 1 <= len(body["answers"]) <= 10:
            _bad("poll.answers: Must be between 1 and 10 in length.")
        if len(body["question"]["text"]) > 300:
            _bad("poll.question.text: Must be 300 or fewer in length.")
        if any(len(a["poll_media"].get("text") or "") > 55 for a in body["answers"]):
            _bad("poll.answers.text: Must be 55 or fewer in length.")
        hours = body.get("duration", 24)
        if not 1 <= hours <= 768:
            _bad("poll.duration: Must be between 1 and 768.")
        answers = [{"answer_id": n, **a} for n, a in enumerate(body["answers"], 1)]
        return {
            "question": body["question"],
            "answers": answers,
            "expiry": (datetime.now(UTC) + timedelta(hours=hours)).isoformat(),
            "allow_multiselect": body.get("allow_multiselect", False),
            "layout_type": body.get("layout_type", 1),
            "results": {"is_finalized": False, "answer_counts": []},
        }

    def _new_message(
        self,
        channel: Obj,
        author: Obj,
        body: Obj,
        files: dict[int, File],
        *,
        message_id: str | None = None,
        extra: Obj | None = None,
        validate: bool = True,
    ) -> Obj:
        message: Obj = {
            "id": message_id or self._snowflake(),
            "channel_id": channel["id"],
            "author": author,
            "content": "",
            "timestamp": _now(),
            "edited_timestamp": None,
            "tts": body.get("tts", False),
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "components": [],
            "pinned": False,
            "type": 0,
            "flags": body.get("flags") or 0,
        }
        if "nonce" in body:
            message["nonce"] = body["nonce"]
        if validate:
            self._fill_message(message, body, files)
        if reference := body.get("message_reference"):
            target_channel = int(reference.get("channel_id") or channel["id"])
            target = self._messages.get(target_channel, {}).get(
                int(reference["message_id"])
            )
            if target is None and reference.get("fail_if_not_exists", True):
                _bad("message_reference: Unknown message")
            message["type"] = 19
            message["message_reference"] = {
                "message_id": str(reference["message_id"]),
                "channel_id": str(target_channel),
                "guild_id": channel.get("guild_id"),
            }
            message["referenced_message"] = copy.deepcopy(target)
        message.update(extra or {})
        self._messages[_id(channel)][int(message["id"])] = message
        return message

    def _announce_message(self, channel: Obj, message: Obj) -> None:
        """Bookkeeping plus the events that a new, public message causes."""
        guild_id = self._guild_id(channel)
        if channel["type"] in THREADS:
            channel["message_count"] += 1
            channel["total_message_sent"] += 1
            if channel["thread_metadata"]["archived"]:
                channel["thread_metadata"]["archived"] = False
                self._dispatch("THREAD_UPDATE", channel, guild_id)
        channel["last_message_id"] = message["id"]
        self._dispatch("MESSAGE_CREATE", self._message_event(message), guild_id)

    def _message_event(self, message: Obj) -> Obj:
        channel = self._channels[int(message["channel_id"])]
        event = {**message, "channel_type": channel["type"]}
        if "guild_id" in channel:
            event["guild_id"] = channel["guild_id"]
            members = self._members[int(channel["guild_id"])]
            if member := members.get(int(message["author"]["id"])):
                event["member"] = {k: v for k, v in member.items() if k != "user"}
        return event

    def _message_changed(self, message: Obj) -> None:
        if not message["flags"] & EPHEMERAL:
            channel = self._channels[int(message["channel_id"])]
            event = self._message_event(message)
            self._dispatch("MESSAGE_UPDATE", event, self._guild_id(channel))

    def _edit(self, message: Obj, body: Obj, files: dict[int, File]) -> Obj:
        draft = copy.deepcopy(message)
        self._fill_message(draft, body, files)
        draft["flags"] = (draft["flags"] & ~LOADING) | (body.get("flags") or 0)
        draft["edited_timestamp"] = _now()
        message.clear()
        message.update(draft)
        self._message_changed(message)
        return message

    def _remove_message(self, message: Obj) -> None:
        channel = self._channels[int(message["channel_id"])]
        del self._messages[_id(channel)][int(message["id"])]
        self._pins[_id(channel)].pop(int(message["id"]), None)
        if not message["flags"] & EPHEMERAL:
            event = {"id": message["id"], "channel_id": channel["id"]}
            if "guild_id" in channel:
                event["guild_id"] = channel["guild_id"]
            self._dispatch("MESSAGE_DELETE", event, self._guild_id(channel))

    @staticmethod
    def _guild_id(channel: Obj) -> int | None:
        return int(channel["guild_id"]) if "guild_id" in channel else None

    def _visible(self, channel_id: int) -> list[Obj]:
        """Messages in channel order, without the ephemeral ones."""
        messages = self._messages[channel_id].values()
        return [m for m in messages if not m["flags"] & EPHEMERAL]

    # ---------------------------------------------------------------- channels

    def _make_channel(self, guild_id: int, body: Obj) -> Obj:
        self._guild(guild_id)
        kind = body.get("type", TEXT)
        parent_id = body.get("parent_id")
        siblings = [
            c
            for c in self._channels.values()
            if c.get("guild_id") == str(guild_id) and c["type"] not in THREADS
        ]
        if len(siblings) >= 500:
            _bad("Maximum number of server channels reached (500)", 30013)
        channel: Obj = {
            "id": self._snowflake(),
            "guild_id": str(guild_id),
            "type": kind,
            "position": len(siblings),
            "permission_overwrites": [],
            "parent_id": None,
            "nsfw": False,
            "rate_limit_per_user": 0,
            "last_message_id": None,
            "flags": 0,
        }
        if kind in (TEXT, NEWS, FORUM, MEDIA):
            channel["topic"] = None
        if kind in (VOICE, STAGE):
            channel |= {"bitrate": 64000, "user_limit": 0, "rtc_region": None}
        if kind in (FORUM, MEDIA):
            channel |= {
                "available_tags": [],
                "default_reaction_emoji": None,
                "default_sort_order": None,
                "default_forum_layout": 0,
                "default_thread_rate_limit_per_user": 0,
            }
        body = dict(body)
        if not body.get("permission_overwrites") and parent_id is not None:
            # A channel created without overwrites is synced to its category.
            parent = self._channel(int(parent_id))
            body["permission_overwrites"] = parent["permission_overwrites"]
        self._update_channel(channel, body)
        cid = _id(channel)
        self._channels[cid] = channel
        self._messages[cid], self._pins[cid] = {}, {}
        return channel

    def _update_channel(self, channel: Obj, body: Obj) -> None:
        if "name" in body:
            name = str(body["name"])
            if channel["type"] in (TEXT, NEWS, FORUM, MEDIA):
                name = re.sub(r"\s+", "-", name.strip()).lower()
            if not 1 <= len(name) <= 100:
                _bad("name: Must be between 1 and 100 in length.")
            channel["name"] = name
        limit = 4096 if channel["type"] in (FORUM, MEDIA) else 1024
        if len(body.get("topic") or "") > limit:
            _bad(f"topic: Must be {limit} or fewer in length.")
        parent_id = body.get("parent_id")
        if parent_id is not None and str(parent_id) != channel["parent_id"]:
            parent = self._channel(int(parent_id))
            if parent["type"] != CATEGORY:
                _bad("parent_id: Not a category")
            children = [
                c for c in self._channels.values() if c.get("parent_id") == parent["id"]
            ]
            if len(children) >= 50:
                _bad("parent_id: Maximum number of channels in category reached (50)")
        for key, value in body.items():
            if key == "parent_id":
                channel[key] = None if value is None else str(value)
            elif key == "permission_overwrites":
                channel[key] = [
                    {
                        "id": str(o["id"]),
                        "type": int(o["type"]),
                        "allow": str(o.get("allow") or 0),
                        "deny": str(o.get("deny") or 0),
                    }
                    for o in value or []
                ]
            elif key == "available_tags":
                channel[key] = [
                    {"id": self._snowflake(), "moderated": False}
                    | {"emoji_id": None, "emoji_name": None}
                    | tag
                    for tag in value or []
                ]
            elif key not in ("name", "type"):
                channel[key] = value

    def _remove_channel(self, channel: Obj) -> None:
        guild_id = self._guild_id(channel)
        if channel["type"] in THREADS:
            keys = ("id", "guild_id", "parent_id", "type")
            self._dispatch("THREAD_DELETE", {k: channel[k] for k in keys}, guild_id)
        for child in list(self._channels.values()):
            if child.get("parent_id") == channel["id"]:
                if channel["type"] == CATEGORY:
                    child["parent_id"] = None
                    self._dispatch("CHANNEL_UPDATE", child, guild_id)
                else:
                    self._forget_channel(child)
        self._forget_channel(channel)
        if channel["type"] not in THREADS:
            self._dispatch("CHANNEL_DELETE", channel, guild_id)

    def _forget_channel(self, channel: Obj) -> None:
        for store in (self._channels, self._messages, self._pins, self._thread_members):
            store.pop(_id(channel), None)

    def _make_thread(
        self, parent: Obj, owner: Obj, body: Obj, kind: int, thread_id: str | None
    ) -> Obj:
        if not 1 <= len(str(body["name"])) <= 100:
            _bad("name: Must be between 1 and 100 in length.")
        now = _now()
        thread = {
            "id": thread_id or self._snowflake(),
            "guild_id": parent["guild_id"],
            "parent_id": parent["id"],
            "owner_id": owner["id"],
            "type": kind,
            "name": body["name"],
            "last_message_id": None,
            "message_count": 0,
            "total_message_sent": 0,
            "member_count": 1,
            "rate_limit_per_user": body.get("rate_limit_per_user") or 0,
            "applied_tags": [str(t) for t in body.get("applied_tags") or []],
            "flags": 0,
            "thread_metadata": {
                "archived": False,
                "auto_archive_duration": body.get("auto_archive_duration") or 4320,
                "archive_timestamp": now,
                "create_timestamp": now,
                "locked": False,
                "invitable": body.get("invitable", True),
            },
        }
        tid = _id(thread)
        self._channels[tid] = thread
        self._messages[tid], self._pins[tid] = {}, {}
        self._thread_members[tid] = {}
        self._add_thread_member(thread, _id(owner))
        return thread

    def _announce_thread(self, thread: Obj) -> None:
        event = {**self._thread_for_bot(thread), "newly_created": True}
        self._dispatch("THREAD_CREATE", event, self._guild_id(thread))

    def _add_thread_member(self, thread: Obj, user_id: int) -> Obj:
        member = {
            "id": thread["id"],
            "user_id": str(user_id),
            "join_timestamp": _now(),
            "flags": 0,
        }
        self._thread_members[_id(thread)][user_id] = member
        thread["member_count"] = len(self._thread_members[_id(thread)])
        return member

    # -------------------------------------------------- REST: login, users, app

    @_route("GET", "/gateway/bot")
    async def _get_gateway(self, _: _Request) -> Obj:
        limits = {"total": 1000, "remaining": 999}
        limits |= {"reset_after": 86_400_000, "max_concurrency": 1}
        return {"url": self.gateway_url, "shards": 1, "session_start_limit": limits}

    @_route("GET", "/users/@me")
    async def _get_me(self, _: _Request) -> Obj:
        return self.bot

    @_route("PATCH", "/users/@me")
    async def _patch_me(self, req: _Request) -> Obj:
        self.bot.update({k: v for k, v in req.body.items() if k == "username"})
        return self.bot

    @_route("GET", r"/users/{user:\d+}")
    async def _get_user(self, req: _Request) -> Obj:
        if req.ids["user"] not in self._users:
            raise ApiError(404, 10013, "Unknown User")
        return self._users[req.ids["user"]]

    @_route("GET", "/users/@me/guilds")
    async def _get_my_guilds(self, _: _Request) -> list[Obj]:
        return [{**g, "owner": False} for g in self._guilds.values()]

    @_route("POST", "/users/@me/channels")
    async def _open_dm(self, req: _Request) -> Obj:
        user_id = int(req.body["recipient_id"])
        if user_id not in self._users:
            raise ApiError(404, 10013, "Unknown User")
        return self._dm_channel(user_id)

    def _dm_channel(self, user_id: int) -> Obj:
        user = self._users[user_id]
        for channel in self._channels.values():
            if channel["type"] == DM and channel["recipients"][0]["id"] == user["id"]:
                return channel
        channel = {
            "id": self._snowflake(),
            "type": DM,
            "recipients": [user],
            "last_message_id": None,
            "flags": 0,
        }
        cid = _id(channel)
        self._channels[cid] = channel
        self._messages[cid], self._pins[cid] = {}, {}
        return channel

    @_route("GET", "/oauth2/applications/@me")
    @_route("GET", "/applications/@me")
    async def _get_application(self, _: _Request) -> Obj:
        return {
            "id": self.bot["id"],
            "name": self.bot["username"],
            "icon": None,
            "description": "",
            "summary": "",
            "bot_public": False,
            "bot_require_code_grant": False,
            "verify_key": "0" * 64,
            "flags": 0,
            "owner": self.app_owner,
            "team": None,
        }

    # -------------------------------------------- REST: guilds, roles, members

    @_route("GET", r"/guilds/{guild:\d+}")
    async def _get_guild(self, req: _Request) -> Obj:
        guild = self._guild(req.ids["guild"])
        return {**guild, "roles": list(self._roles[_id(guild)].values())}

    @_route("GET", r"/guilds/{guild:\d+}/channels")
    async def _get_guild_channels(self, req: _Request) -> list[Obj]:
        self._guild(req.ids["guild"])
        return self._full_guild(req.ids["guild"])["channels"]

    @_route("POST", r"/guilds/{guild:\d+}/channels")
    async def _post_guild_channel(self, req: _Request) -> Obj:
        channel = self._make_channel(req.ids["guild"], req.body)
        self._dispatch("CHANNEL_CREATE", channel, req.ids["guild"])
        return channel

    @_route("PATCH", r"/guilds/{guild:\d+}/channels")
    async def _move_channels(self, req: _Request) -> None:
        for move in req.body:
            channel = self._channel(int(move["id"]))
            self._update_channel(
                channel, {k: move[k] for k in ("position", "parent_id") if k in move}
            )
            self._dispatch("CHANNEL_UPDATE", channel, req.ids["guild"])

    @_route("GET", r"/guilds/{guild:\d+}/roles")
    async def _get_roles(self, req: _Request) -> list[Obj]:
        self._guild(req.ids["guild"])
        return list(self._roles[req.ids["guild"]].values())

    @_route("POST", r"/guilds/{guild:\d+}/roles")
    async def _post_role(self, req: _Request) -> Obj:
        self._guild(req.ids["guild"])
        role = self._make_role(req.ids["guild"], req.body)
        event = {"guild_id": str(req.ids["guild"]), "role": role}
        self._dispatch("GUILD_ROLE_CREATE", event, req.ids["guild"])
        return role

    @_route("GET", r"/guilds/{guild:\d+}/roles/{role:\d+}")
    async def _get_role(self, req: _Request) -> Obj:
        return self._role(req.ids["guild"], req.ids["role"])

    @_route("PATCH", r"/guilds/{guild:\d+}/roles/{role:\d+}")
    async def _patch_role(self, req: _Request) -> Obj:
        role = self._role(req.ids["guild"], req.ids["role"])
        role.update({k: v for k, v in req.body.items() if v is not None})
        event = {"guild_id": str(req.ids["guild"]), "role": role}
        self._dispatch("GUILD_ROLE_UPDATE", event, req.ids["guild"])
        return role

    @_route("DELETE", r"/guilds/{guild:\d+}/roles/{role:\d+}")
    async def _delete_role(self, req: _Request) -> None:
        guild_id = req.ids["guild"]
        role = self._role(guild_id, req.ids["role"])
        del self._roles[guild_id][req.ids["role"]]
        for member in self._members[guild_id].values():
            if role["id"] in member["roles"]:
                member["roles"].remove(role["id"])
        event = {"guild_id": str(guild_id), "role_id": role["id"]}
        self._dispatch("GUILD_ROLE_DELETE", event, guild_id)

    @_route("GET", r"/guilds/{guild:\d+}/members")
    async def _get_members(self, req: _Request) -> list[Obj]:
        self._guild(req.ids["guild"])
        after = int(req.query.get("after", 0))
        members = self._members[req.ids["guild"]]
        found = [members[u] for u in sorted(members) if u > after]
        return found[: int(req.query.get("limit", 1))]

    @_route("GET", r"/guilds/{guild:\d+}/members/{user:\d+}")
    async def _get_member(self, req: _Request) -> Obj:
        return self._member(req.ids["guild"], req.ids["user"])

    @_route("PATCH", r"/guilds/{guild:\d+}/members/{user:\d+}")
    async def _patch_member(self, req: _Request) -> Obj:
        guild_id, user_id, body = req.ids["guild"], req.ids["user"], dict(req.body)
        member = self._member(guild_id, user_id)
        if self._guilds[guild_id]["owner_id"] == str(user_id):
            raise ApiError(403, 50013, "Missing Permissions")
        if len(body.get("nick") or "") > 32:
            _bad("nick: Must be 32 or fewer in length.")
        if "channel_id" in body:
            state = self._voice[guild_id].get(user_id)
            if state is None:
                _bad("Target user is not connected to voice.", 40032)
            self._set_voice_state(
                guild_id, user_id, body.pop("channel_id"), state["session_id"]
            )
        if "roles" in body:
            body["roles"] = [
                self._role(guild_id, int(role))["id"] for role in body["roles"]
            ]
        if "nick" in body:
            body["nick"] = body["nick"] or None
        member.update(body)
        self._member_changed(guild_id, member)
        return member

    @_route("PATCH", r"/guilds/{guild:\d+}/members/@me")
    async def _patch_own_member(self, req: _Request) -> Obj:
        member = self._member(req.ids["guild"], int(self.bot["id"]))
        member["nick"] = req.body.get("nick") or None
        self._member_changed(req.ids["guild"], member)
        return member

    def _member_changed(self, guild_id: int, member: Obj) -> None:
        event = {**member, "guild_id": str(guild_id)}
        self._dispatch("GUILD_MEMBER_UPDATE", event, guild_id)

    @_route("DELETE", r"/guilds/{guild:\d+}/members/{user:\d+}")
    async def _kick(self, req: _Request) -> None:
        self._member(req.ids["guild"], req.ids["user"])
        self._leave(req.ids["guild"], req.ids["user"])

    def _leave(self, guild_id: int, user_id: int) -> None:
        self._members[guild_id].pop(user_id)
        self._voice[guild_id].pop(user_id, None)
        self._guilds[guild_id]["member_count"] = len(self._members[guild_id])
        event = {"guild_id": str(guild_id), "user": self._users[user_id]}
        self._dispatch("GUILD_MEMBER_REMOVE", event, guild_id)

    @_route("PUT", r"/guilds/{guild:\d+}/members/{user:\d+}/roles/{role:\d+}")
    async def _add_member_role(self, req: _Request) -> None:
        member = self._member(req.ids["guild"], req.ids["user"])
        role = self._role(req.ids["guild"], req.ids["role"])
        if role["id"] not in member["roles"]:
            member["roles"].append(role["id"])
            self._member_changed(req.ids["guild"], member)

    @_route("DELETE", r"/guilds/{guild:\d+}/members/{user:\d+}/roles/{role:\d+}")
    async def _remove_member_role(self, req: _Request) -> None:
        member = self._member(req.ids["guild"], req.ids["user"])
        role = self._role(req.ids["guild"], req.ids["role"])
        if role["id"] in member["roles"]:
            member["roles"].remove(role["id"])
            self._member_changed(req.ids["guild"], member)

    # ------------------------------------------------- REST: scheduled events

    @_route("GET", r"/guilds/{guild:\d+}/scheduled-events")
    async def _get_events(self, req: _Request) -> list[Obj]:
        self._guild(req.ids["guild"])
        return list(self._events[req.ids["guild"]].values())

    @_route("POST", r"/guilds/{guild:\d+}/scheduled-events")
    async def _post_event(self, req: _Request) -> Obj:
        self._guild(req.ids["guild"])
        event: Obj = {
            "id": self._snowflake(),
            "guild_id": str(req.ids["guild"]),
            "channel_id": None,
            "creator_id": self.bot["id"],
            "creator": self.bot,
            "description": None,
            "scheduled_end_time": None,
            "entity_id": None,
            "entity_metadata": None,
            "status": 1,
            "user_count": 0,
            "image": None,
            "recurrence_rule": None,
        }
        if req.body["entity_type"] == 3:
            place = (req.body.get("entity_metadata") or {}).get("location")
            if not place or not req.body.get("scheduled_end_time"):
                _bad("external events need a location and an end time")
        self._update_event(event, req.body)
        self._events[req.ids["guild"]][_id(event)] = event
        self._dispatch("GUILD_SCHEDULED_EVENT_CREATE", event, req.ids["guild"])
        return event

    def _update_event(self, event: Obj, body: Obj) -> None:
        if not 1 <= len(body.get("name", "x")) <= 100:
            _bad("name: Must be between 1 and 100 in length.")
        if len(body.get("description") or "") > 1000:
            _bad("description: Must be 1000 or fewer in length.")
        start = body.get("scheduled_start_time")
        if start and datetime.fromisoformat(start) <= datetime.now(UTC):
            _bad("scheduled_start_time: Cannot schedule event in the past.")
        status = body.get("status", event["status"])
        if status != event["status"] and (event["status"], status) not in (
            (1, 2),
            (1, 4),
            (2, 3),
        ):
            _bad("Invalid Guild Scheduled Event Status Update", 180000)
        event.update(body)

    def _event(self, req: _Request) -> Obj:
        self._guild(req.ids["guild"])
        event = self._events[req.ids["guild"]].get(req.ids["event"])
        if event is None:
            raise ApiError(404, 10070, "Unknown Guild Scheduled Event")
        return event

    @_route("GET", r"/guilds/{guild:\d+}/scheduled-events/{event:\d+}")
    async def _get_event(self, req: _Request) -> Obj:
        return self._event(req)

    @_route("PATCH", r"/guilds/{guild:\d+}/scheduled-events/{event:\d+}")
    async def _patch_event(self, req: _Request) -> Obj:
        event = self._event(req)
        self._update_event(event, req.body)
        self._dispatch("GUILD_SCHEDULED_EVENT_UPDATE", event, req.ids["guild"])
        return event

    @_route("DELETE", r"/guilds/{guild:\d+}/scheduled-events/{event:\d+}")
    async def _delete_event(self, req: _Request) -> None:
        event = self._events[req.ids["guild"]].pop(_id(self._event(req)))
        self._dispatch("GUILD_SCHEDULED_EVENT_DELETE", event, req.ids["guild"])

    # --------------------------------------------- REST: channels and threads

    @_route("GET", r"/channels/{channel:\d+}")
    async def _get_channel(self, req: _Request) -> Obj:
        channel = self._channel(req.ids["channel"])
        return self._thread_for_bot(channel) if channel["type"] in THREADS else channel

    @_route("PATCH", r"/channels/{channel:\d+}")
    async def _patch_channel(self, req: _Request) -> Obj:
        channel = self._channel(req.ids["channel"])
        if channel["type"] not in THREADS:
            self._update_channel(channel, req.body)
            self._dispatch("CHANNEL_UPDATE", channel, self._guild_id(channel))
            return channel
        if not 1 <= len(req.body.get("name", "x")) <= 100:
            _bad("name: Must be between 1 and 100 in length.")
        for key, value in req.body.items():
            meta = channel["thread_metadata"]
            if key in meta:
                if key == "archived" and value != meta["archived"]:
                    meta["archive_timestamp"] = _now()
                meta[key] = value
            else:
                channel[key] = value
        self._dispatch("THREAD_UPDATE", channel, self._guild_id(channel))
        return channel

    @_route("DELETE", r"/channels/{channel:\d+}")
    async def _delete_channel(self, req: _Request) -> Obj:
        channel = self._channel(req.ids["channel"])
        if channel["type"] != DM:
            self._remove_channel(channel)
        return channel

    @_route("PUT", r"/channels/{channel:\d+}/permissions/{target:\d+}")
    async def _put_overwrite(self, req: _Request) -> None:
        channel = self._channel(req.ids["channel"])
        target = str(req.ids["target"])
        kept = [o for o in channel["permission_overwrites"] if o["id"] != target]
        new = {**req.body, "id": target}
        self._update_channel(channel, {"permission_overwrites": [*kept, new]})
        self._dispatch("CHANNEL_UPDATE", channel, self._guild_id(channel))

    @_route("DELETE", r"/channels/{channel:\d+}/permissions/{target:\d+}")
    async def _delete_overwrite(self, req: _Request) -> None:
        channel = self._channel(req.ids["channel"])
        target = str(req.ids["target"])
        kept = [o for o in channel["permission_overwrites"] if o["id"] != target]
        if len(kept) == len(channel["permission_overwrites"]):
            raise ApiError(404, 10009, "Unknown Overwrite")
        channel["permission_overwrites"] = kept
        self._dispatch("CHANNEL_UPDATE", channel, self._guild_id(channel))

    @_route("POST", r"/channels/{channel:\d+}/typing")
    async def _typing(self, req: _Request) -> None:
        self._channel(req.ids["channel"])

    @_route("POST", r"/channels/{channel:\d+}/threads")
    async def _post_thread(self, req: _Request) -> Obj:
        parent = self._channel(req.ids["channel"])
        if parent["type"] not in (FORUM, MEDIA):
            kind = req.body.get("type", PRIVATE_THREAD)
            thread = self._make_thread(parent, self.bot, req.body, kind, None)
            self._announce_thread(thread)
            return self._thread_for_bot(thread)
        self._require_bot(parent, SEND_MESSAGES)
        thread = self._make_thread(parent, self.bot, req.body, PUBLIC_THREAD, None)
        try:  # the starter message shares the thread's id
            message = self._new_message(
                thread,
                self.bot,
                req.body["message"],
                req.files,
                message_id=thread["id"],
            )
        except ApiError:
            self._forget_channel(thread)
            raise
        parent["last_message_id"] = thread["id"]
        self._announce_thread(thread)
        self._announce_message(thread, message)
        return {**self._thread_for_bot(thread), "message": message}

    @_route("POST", r"/channels/{channel:\d+}/messages/{message:\d+}/threads")
    async def _post_message_thread(self, req: _Request) -> Obj:
        parent = self._channel(req.ids["channel"])
        message = self._message(req.ids["channel"], req.ids["message"])
        if "thread" in message:
            _bad("A thread has already been created for this message", 160004)
        kind = NEWS_THREAD if parent["type"] == NEWS else PUBLIC_THREAD
        thread = self._make_thread(parent, self.bot, req.body, kind, message["id"])
        self._announce_thread(thread)
        message["thread"] = thread
        message["flags"] |= 1 << 5
        self._message_changed(message)
        return self._thread_for_bot(thread)

    @_route("GET", r"/guilds/{guild:\d+}/threads/active")
    async def _get_active_threads(self, req: _Request) -> Obj:
        self._guild(req.ids["guild"])
        threads = self._full_guild(req.ids["guild"])["threads"]
        return {
            "threads": threads,
            "members": [t["member"] for t in threads if "member" in t],
        }

    @_route("GET", r"/channels/{channel:\d+}/threads/archived/{kind:public|private}")
    async def _get_archived_threads(self, req: _Request) -> Obj:
        self._channel(req.ids["channel"])
        private = req.args["kind"] == "private"
        before = datetime.fromisoformat(
            req.query.get("before", "9999-01-01T00:00:00+00:00")
        )

        def archived_at(thread: Obj) -> datetime:
            return datetime.fromisoformat(
                thread["thread_metadata"]["archive_timestamp"]
            )

        found = [
            self._thread_for_bot(c)
            for c in self._channels.values()
            if c["type"] in THREADS
            and c["parent_id"] == str(req.ids["channel"])
            and c["thread_metadata"]["archived"]
            and (c["type"] == PRIVATE_THREAD) is private
            and archived_at(c) < before
        ]
        found.sort(key=archived_at, reverse=True)
        limit = int(req.query.get("limit", 50))
        page = found[:limit]
        return {
            "threads": page,
            "members": [t["member"] for t in page if "member" in t],
            "has_more": len(found) > limit,
        }

    @_route("GET", r"/channels/{channel:\d+}/thread-members")
    async def _get_thread_members(self, req: _Request) -> list[Obj]:
        self._channel(req.ids["channel"])
        return list(self._thread_members[req.ids["channel"]].values())

    @_route("PUT", r"/channels/{channel:\d+}/thread-members/{user:@me|\d+}")
    async def _put_thread_member(self, req: _Request) -> None:
        thread = self._channel(req.ids["channel"])
        user_id = req.ids.get("user", int(self.bot["id"]))
        self._member(int(thread["guild_id"]), user_id)
        if user_id not in self._thread_members[_id(thread)]:
            member = self._add_thread_member(thread, user_id)
            self._thread_members_changed(thread, [member], [])

    @_route("DELETE", r"/channels/{channel:\d+}/thread-members/{user:@me|\d+}")
    async def _delete_thread_member(self, req: _Request) -> None:
        thread = self._channel(req.ids["channel"])
        user_id = req.ids.get("user", int(self.bot["id"]))
        members = self._thread_members[_id(thread)]
        if members.pop(user_id, None) is not None:
            thread["member_count"] = len(members)
            self._thread_members_changed(thread, [], [str(user_id)])

    def _thread_members_changed(
        self, thread: Obj, added: list[Obj], removed: list[str]
    ) -> None:
        event = {
            "id": thread["id"],
            "guild_id": thread["guild_id"],
            "member_count": thread["member_count"],
            "added_members": added,
            "removed_member_ids": removed,
        }
        self._dispatch("THREAD_MEMBERS_UPDATE", event, self._guild_id(thread))

    # ------------------------------------------------------- REST: messages

    @_route("GET", r"/channels/{channel:\d+}/messages")
    async def _get_messages(self, req: _Request) -> list[Obj]:
        self._channel(req.ids["channel"])
        messages = self._visible(req.ids["channel"])  # oldest first
        limit = int(req.query.get("limit", 50))
        if "before" in req.query:
            messages = [m for m in messages if _id(m) < int(req.query["before"])]
        if "after" in req.query:
            messages = [m for m in messages if _id(m) > int(req.query["after"])]
            return messages[:limit][::-1]
        if "around" in req.query:
            pivot = int(req.query["around"])
            older = [m for m in messages if _id(m) <= pivot][-(limit // 2 + 1) :]
            newer = [m for m in messages if _id(m) > pivot][: limit // 2]
            return [*older, *newer][::-1]
        return messages[-limit:][::-1]

    @_route("POST", r"/channels/{channel:\d+}/messages")
    async def _post_message(self, req: _Request) -> Obj:
        channel = self._channel(req.ids["channel"])
        if channel["type"] in (CATEGORY, FORUM, MEDIA):
            _bad("Cannot send messages in a non-text channel", 50008)
        in_thread = channel["type"] in THREADS
        self._require_bot(channel, SEND_IN_THREADS if in_thread else SEND_MESSAGES)
        message = self._new_message(channel, self.bot, req.body, req.files)
        self._announce_message(channel, message)
        return message

    @_route("GET", r"/channels/{channel:\d+}/messages/{message:\d+}")
    async def _get_message(self, req: _Request) -> Obj:
        return self._message(req.ids["channel"], req.ids["message"])

    @_route("PATCH", r"/channels/{channel:\d+}/messages/{message:\d+}")
    async def _patch_message(self, req: _Request) -> Obj:
        message = self._message(req.ids["channel"], req.ids["message"])
        if message["author"]["id"] != self.bot["id"]:
            raise ApiError(403, 50005, "Cannot edit a message by another user")
        return self._edit(message, req.body, req.files)

    @_route("DELETE", r"/channels/{channel:\d+}/messages/{message:\d+}")
    async def _delete_message(self, req: _Request) -> None:
        self._remove_message(self._message(req.ids["channel"], req.ids["message"]))

    @_route("POST", r"/channels/{channel:\d+}/messages/bulk-delete")
    async def _bulk_delete(self, req: _Request) -> None:
        for message_id in req.body["messages"]:
            if int(message_id) in self._messages[req.ids["channel"]]:
                self._remove_message(self._message(req.ids["channel"], int(message_id)))

    @_route("GET", r"/channels/{channel:\d+}/messages/pins")
    async def _get_pins(self, req: _Request) -> Obj:
        self._channel(req.ids["channel"])
        pins = self._pins[req.ids["channel"]]
        items = [
            {"pinned_at": at, "message": self._messages[req.ids["channel"]][message_id]}
            for message_id, at in reversed(pins.items())
        ]
        return {"items": items, "has_more": False}

    @_route("PUT", r"/channels/{channel:\d+}/messages/pins/{message:\d+}")
    @_route("PUT", r"/channels/{channel:\d+}/pins/{message:\d+}")
    async def _pin(self, req: _Request) -> None:
        self._set_pinned(req, True)

    @_route("DELETE", r"/channels/{channel:\d+}/messages/pins/{message:\d+}")
    @_route("DELETE", r"/channels/{channel:\d+}/pins/{message:\d+}")
    async def _unpin(self, req: _Request) -> None:
        self._set_pinned(req, False)

    def _set_pinned(self, req: _Request, pinned: bool) -> None:
        message = self._message(req.ids["channel"], req.ids["message"])
        channel = self._channel(req.ids["channel"])
        pins = self._pins[_id(channel)]
        if pinned and len(pins) >= 250:
            _bad("Maximum number of pins reached (250)", 30003)
        message["pinned"] = pinned
        if pinned:
            pins[_id(message)] = _now()
        else:
            pins.pop(_id(message), None)
        self._message_changed(message)
        event = {"channel_id": channel["id"], "last_pin_timestamp": _now()}
        if "guild_id" in channel:
            event["guild_id"] = channel["guild_id"]
        self._dispatch("CHANNEL_PINS_UPDATE", event, self._guild_id(channel))

    # ------------------------------------------------- REST: reactions, polls

    @_route(
        "PUT", r"/channels/{channel:\d+}/messages/{message:\d+}/reactions/{emoji}/@me"
    )
    async def _put_reaction(self, req: _Request) -> None:
        message = self._message(req.ids["channel"], req.ids["message"])
        self._require_bot(self._channel(req.ids["channel"]), ADD_REACTIONS)
        self._react(message, self.bot, req.args["emoji"])

    @staticmethod
    def _emoji(raw: str) -> Obj:
        name, _, emoji_id = raw.partition(":")
        return {"id": emoji_id or None, "name": name}

    def _react(self, message: Obj, user: Obj, raw: str) -> None:
        emoji = self._emoji(raw)
        reactions = message.setdefault("reactions", [])
        entry = next((r for r in reactions if r["emoji"] == emoji), None)
        if entry is None:
            details = {"burst": 0, "normal": 0}
            entry: Obj = {
                "emoji": emoji,
                "count": 0,
                "me": False,
                "count_details": details,
            }
            entry |= {"me_burst": False, "burst_colors": [], "users": []}
            reactions.append(entry)
        if user["id"] in entry["users"]:
            return
        entry["users"].append(user["id"])
        entry["count"] += 1
        entry["count_details"]["normal"] += 1
        entry["me"] = entry["me"] or user["id"] == self.bot["id"]
        self._reaction_event("MESSAGE_REACTION_ADD", message, user, emoji)

    def _unreact(self, message: Obj, user: Obj, raw: str) -> None:
        emoji = self._emoji(raw)
        for entry in message.get("reactions", []):
            if entry["emoji"] == emoji and user["id"] in entry["users"]:
                entry["users"].remove(user["id"])
                entry["count"] -= 1
                entry["count_details"]["normal"] -= 1
                entry["me"] = self.bot["id"] in entry["users"]
                self._reaction_event("MESSAGE_REACTION_REMOVE", message, user, emoji)
        message["reactions"] = [r for r in message.get("reactions", []) if r["count"]]

    def _reaction_event(self, name: str, message: Obj, user: Obj, emoji: Obj) -> None:
        channel = self._channels[int(message["channel_id"])]
        event = {
            "user_id": user["id"],
            "channel_id": channel["id"],
            "message_id": message["id"],
            "message_author_id": message["author"]["id"],
            "emoji": emoji,
            "burst": False,
            "type": 0,
        }
        if guild_id := self._guild_id(channel):
            event["guild_id"] = str(guild_id)
            event["member"] = self._members[guild_id][int(user["id"])]
        self._dispatch(name, event, guild_id)

    @_route(
        "DELETE",
        r"/channels/{channel:\d+}/messages/{message:\d+}"
        r"/reactions/{emoji}/{user:@me|\d+}",
    )
    async def _delete_reaction(self, req: _Request) -> None:
        message = self._message(req.ids["channel"], req.ids["message"])
        user = self._users[req.ids.get("user", int(self.bot["id"]))]
        self._unreact(message, user, req.args["emoji"])

    @_route("DELETE", r"/channels/{channel:\d+}/messages/{message:\d+}/reactions")
    async def _delete_reactions(self, req: _Request) -> None:
        message = self._message(req.ids["channel"], req.ids["message"])
        message["reactions"] = []
        channel = self._channel(req.ids["channel"])
        event = {"channel_id": channel["id"], "message_id": message["id"]}
        if "guild_id" in channel:
            event["guild_id"] = channel["guild_id"]
        guild_id = self._guild_id(channel)
        self._dispatch("MESSAGE_REACTION_REMOVE_ALL", event, guild_id)

    @_route("GET", r"/channels/{channel:\d+}/messages/{message:\d+}/reactions/{emoji}")
    async def _get_reaction_users(self, req: _Request) -> list[Obj]:
        message = self._message(req.ids["channel"], req.ids["message"])
        emoji = self._emoji(req.args["emoji"])
        for entry in message.get("reactions", []):
            if entry["emoji"] == emoji:
                return [self._users[int(u)] for u in entry["users"]]
        return []

    @_route("GET", r"/channels/{channel:\d+}/polls/{message:\d+}/answers/{answer:\d+}")
    async def _get_voters(self, req: _Request) -> Obj:
        self._message(req.ids["channel"], req.ids["message"])
        voters = self._votes.get(req.ids["message"], {}).get(req.ids["answer"], [])
        return {"users": [self._users[u] for u in voters]}

    @_route("POST", r"/channels/{channel:\d+}/polls/{message:\d+}/expire")
    async def _end_poll(self, req: _Request) -> Obj:
        message = self._message(req.ids["channel"], req.ids["message"])
        if "poll" not in message or message["author"]["id"] != self.bot["id"]:
            _bad("Cannot expire this poll", 520001)
        message["poll"]["expiry"] = _now()
        message["poll"]["results"]["is_finalized"] = True
        self._message_changed(message)
        return message

    # ------------------------------------------- REST: application commands

    @_route("GET", r"/applications/{app:\d+}/commands")
    @_route("GET", r"/applications/{app:\d+}/guilds/{guild:\d+}/commands")
    async def _get_commands(self, req: _Request) -> list[Obj]:
        return list(self._commands.get(req.ids.get("guild"), {}).values())

    @_route("PUT", r"/applications/{app:\d+}/commands")
    @_route("PUT", r"/applications/{app:\d+}/guilds/{guild:\d+}/commands")
    async def _put_commands(self, req: _Request) -> list[Obj]:
        scope = req.ids.get("guild")
        old = {(c["name"], c["type"]): c["id"] for c in self._scope(scope).values()}
        new: dict[int, Obj] = {}
        for body in req.body:
            command_id = old.get((body["name"], body.get("type", 1)))
            command = self._make_command(scope, body, command_id)
            new[_id(command)] = command
        if len({(c["name"], c["type"]) for c in new.values()}) != len(new):
            _bad("Application command names must be unique")
        if len(new) > 110:
            _bad("Maximum number of application commands reached", 30032)
        self._commands[scope] = new
        return list(new.values())

    def _scope(self, guild_id: int | None) -> dict[int, Obj]:
        if guild_id is not None:
            self._guild(guild_id)
        return self._commands.setdefault(guild_id, {})

    def _make_command(
        self, scope: int | None, body: Obj, command_id: str | None
    ) -> Obj:
        kind = body.get("type", 1)
        if kind == 1:
            self._validate_command(body)
        command = {
            "default_member_permissions": None,
            "nsfw": False,
            "description": "",
            "options": [],
            "contexts": None,
            "integration_types": [0],
            "dm_permission": True,
            **body,
            "type": kind,
            "id": command_id or self._snowflake(),
            "application_id": self.bot["id"],
            "version": self._snowflake(),
        }
        if scope is not None:
            command["guild_id"] = str(scope)
        return command

    def _validate_command(self, spec: Obj) -> None:
        name = spec["name"]
        if not re.fullmatch(r"[-_'\w]{1,32}", name) or name != name.lower():
            _bad(f"command or option name {name!r} is invalid")
        if not 1 <= len(spec.get("description", "")) <= 100:
            _bad(f"{name}: description must be 1-100 characters")
        options = spec.get("options") or []
        if len(options) > 25 or len(spec.get("choices") or []) > 25:
            _bad(f"{name}: at most 25 options or choices")
        required = [bool(o.get("required")) for o in options]
        if required != sorted(required, reverse=True):
            _bad(f"{name}: required options must come before optional ones")
        for option in options:
            self._validate_command(option)

    @_route("POST", r"/applications/{app:\d+}/commands")
    @_route("POST", r"/applications/{app:\d+}/guilds/{guild:\d+}/commands")
    async def _post_command(self, req: _Request) -> Obj:
        scope = self._scope(req.ids.get("guild"))
        same = [c["id"] for c in scope.values() if c["name"] == req.body["name"]]
        command = self._make_command(
            req.ids.get("guild"), req.body, same[0] if same else None
        )
        scope[_id(command)] = command
        return command

    @_route("DELETE", r"/applications/{app:\d+}/commands/{command:\d+}")
    @_route(
        "DELETE", r"/applications/{app:\d+}/guilds/{guild:\d+}/commands/{command:\d+}"
    )
    async def _delete_command(self, req: _Request) -> None:
        scope = self._scope(req.ids.get("guild"))
        if scope.pop(req.ids["command"], None) is None:
            raise ApiError(404, 10063, "Unknown application command")

    # ------------------------------------------ REST: interactions, webhooks

    @_route("POST", r"/interactions/{interaction:\d+}/{token}/callback")
    async def _interaction_callback(self, req: _Request) -> Obj | None:
        record = self._interactions.get(req.args["token"])
        if record is None or record.id != req.args["interaction"]:
            raise ApiError(404, 10062, "Unknown interaction")
        if time.monotonic() - record.created > self.interaction_deadline:
            record.late = True
            raise ApiError(404, 10062, "Unknown interaction")
        if record.response_type is not None:
            _bad("Interaction has already been acknowledged.", 40060)
        kind, data = req.body["type"], req.body.get("data") or {}
        channel = self._channel(record.channel_id)
        resource: Obj | None = None
        if kind in (4, 5):
            flags = (data.get("flags") or 0) | (LOADING if kind == 5 else 0)
            record.message = self._new_message(
                channel,
                self.bot,
                {**data, "flags": flags},
                req.files,
                extra=self._interaction_extra(record),
                validate=kind == 4,
            )
            if not flags & EPHEMERAL:
                self._announce_message(channel, record.message)
            resource = {"type": kind, "message": record.message}
        elif kind in (6, 7):
            if record.type not in (3, 5) or record.source_message is None:
                _bad("This response type needs a message component interaction")
            record.message = record.source_message
            if kind == 7:
                self._edit(record.message, data, req.files)
                resource = {"type": kind, "message": record.message}
        elif kind == 8:
            if record.type != 4:
                _bad("Autocomplete choices only answer an autocomplete interaction")
            choices = data["choices"]
            if len(choices) > 25:
                _bad("choices: Must be 25 or fewer in length.")
            for choice in choices:
                if (
                    not 1 <= len(choice["name"]) <= 100
                    or len(str(choice["value"])) > 100
                ):
                    _bad("choices: name and value must be 1-100 characters")
            record.choices = choices
        elif kind == 9:
            if record.type == 5:
                _bad("A modal cannot be opened from a modal submission")
            if len(data["title"]) > 45 or not 1 <= len(data["components"]) <= 5:
                _bad("modal: title up to 45 characters, 1-5 components")
            record.modal = data
        else:
            _bad(f"interaction response type {kind} is not supported")
        record.response_type = kind
        summary: Obj = {"id": record.id, "type": record.type}
        if record.message is not None:
            summary |= {
                "response_message_id": record.message["id"],
                "response_message_loading": kind == 5,
                "response_message_ephemeral": bool(record.message["flags"] & EPHEMERAL),
            }
        if req.query.get("with_response", "").lower() not in ("1", "true"):
            return None
        response: Obj = {"interaction": summary}
        return response | ({"resource": resource} if resource else {})

    def _interaction_extra(self, record: _Interaction) -> Obj:
        meta = {
            "id": record.id,
            "type": record.type,
            "user": self._users[record.user_id],
            "authorizing_integration_owners": {},
        }
        extra: Obj = {
            "webhook_id": self.bot["id"],
            "application_id": self.bot["id"],
            "interaction_metadata": meta,
        }
        return extra | ({"type": 20} if record.type == 2 else {})

    @_route("POST", r"/webhooks/{webhook:\d+}/{token}")
    async def _execute_webhook(self, req: _Request) -> Obj | None:
        record = self._interactions.get(req.args["token"])
        if record is not None:
            if record.response_type is None:
                raise ApiError(404, 10015, "Unknown Webhook")
            channel = self._channel(record.channel_id)
            if record.message is not None and record.message["flags"] & LOADING:
                # The first followup to a deferred response fills in the response.
                return self._edit(record.message, req.body, req.files)
            extra = self._interaction_extra(record)
            message = self._new_message(
                channel, self.bot, req.body, req.files, extra=extra
            )
            record.followups.append(message)
            if not message["flags"] & EPHEMERAL:
                self._announce_message(channel, message)
            return message
        webhook = self._webhook(req)
        channel = self._channel(
            int(req.query.get("thread_id") or webhook["channel_id"])
        )
        author = {
            "id": webhook["id"],
            "username": req.body.get("username") or webhook["name"],
            "discriminator": "0000",
            "avatar": None,
            "bot": True,
        }
        extra = {"webhook_id": webhook["id"]}
        message = self._new_message(channel, author, req.body, req.files, extra=extra)
        self._announce_message(channel, message)
        return message if req.query.get("wait") in ("1", "true") else None

    def _webhook(self, req: _Request) -> Obj:
        webhook = self._webhooks.get(req.ids["webhook"])
        if (
            webhook is None
            or req.args.get("token", webhook["token"]) != webhook["token"]
        ):
            raise ApiError(404, 10015, "Unknown Webhook")
        return webhook

    def _webhook_message(self, req: _Request) -> tuple[_Interaction | None, Obj]:
        record = self._interactions.get(req.args["token"])
        wanted = req.args["message"]
        if record is not None:
            sent = [m for m in (record.message, *record.followups) if m is not None]
            for message in sent:
                original = wanted == "@original" and message is record.message
                if (original or message["id"] == wanted) and _id(
                    message
                ) in self._messages[record.channel_id]:
                    return record, message
        else:
            webhook = self._webhook(req)
            for messages in self._messages.values():
                message = messages.get(req.ids.get("message", 0))
                if message and message.get("webhook_id") == webhook["id"]:
                    return None, message
        raise ApiError(404, 10008, "Unknown Message")

    @_route("GET", r"/webhooks/{webhook:\d+}/{token}/messages/{message:@original|\d+}")
    async def _get_webhook_message(self, req: _Request) -> Obj:
        return self._webhook_message(req)[1]

    @_route(
        "PATCH", r"/webhooks/{webhook:\d+}/{token}/messages/{message:@original|\d+}"
    )
    async def _patch_webhook_message(self, req: _Request) -> Obj:
        return self._edit(self._webhook_message(req)[1], req.body, req.files)

    @_route(
        "DELETE", r"/webhooks/{webhook:\d+}/{token}/messages/{message:@original|\d+}"
    )
    async def _delete_webhook_message(self, req: _Request) -> None:
        record, message = self._webhook_message(req)
        if record is not None and message is record.message:
            record.deleted = True
        self._remove_message(message)

    @_route("POST", r"/channels/{channel:\d+}/webhooks")
    async def _post_webhook(self, req: _Request) -> Obj:
        channel = self._channel(req.ids["channel"])
        webhook = {
            "id": self._snowflake(),
            "type": 1,
            "guild_id": channel["guild_id"],
            "channel_id": channel["id"],
            "user": self.bot,
            "name": req.body["name"],
            "avatar": None,
            "token": f"e2e-webhook-{secrets.token_hex(8)}",
            "application_id": self.bot["id"],
        }
        self._webhooks[_id(webhook)] = webhook
        event = {"guild_id": channel["guild_id"], "channel_id": channel["id"]}
        self._dispatch("WEBHOOKS_UPDATE", event, self._guild_id(channel))
        return webhook

    @_route("GET", r"/channels/{channel:\d+}/webhooks")
    async def _get_webhooks(self, req: _Request) -> list[Obj]:
        channel = self._channel(req.ids["channel"])
        hooks = self._webhooks.values()
        return [w for w in hooks if w["channel_id"] == channel["id"]]

    @_route("GET", r"/webhooks/{webhook:\d+}")
    async def _get_webhook(self, req: _Request) -> Obj:
        return self._webhook(req)

    @_route("DELETE", r"/webhooks/{webhook:\d+}")
    async def _delete_webhook(self, req: _Request) -> None:
        del self._webhooks[_id(self._webhook(req))]

    # ================================================================ test API
    # Everything below blocks the calling (test) thread and returns copies.

    # ------------------------------------------------------ building the world

    @_driver
    async def add_user(
        self, name: str, *, avatar: bytes | None = None, bot: bool = False
    ) -> Obj:
        return self._make_user(name, avatar=avatar, bot=bot)

    @_driver
    async def set_app_owner(self, user: Ref) -> None:
        """Choose who ``Client.application_info().owner`` is."""
        self.app_owner = self._users[_id(user)]

    @_driver
    async def add_guild(
        self,
        name: str,
        *,
        members: Iterable[Ref] = (),
        owner: Ref | None = None,
        guild_id: int | None = None,
        bot_permissions: int = ADMINISTRATOR,
    ) -> Obj:
        """Create a guild that the bot is in (through its own managed role)."""
        gid = str(guild_id or self._snowflake())
        owner_id = self._make_user(f"{name}-owner")["id"] if owner is None else None
        key = int(gid)
        self._guilds[key] = {
            "id": gid,
            "name": name,
            "icon": None,
            "splash": None,
            "description": None,
            "owner_id": owner_id or str(_id(cast(Ref, owner))),
            "afk_channel_id": None,
            "afk_timeout": 300,
            "verification_level": 0,
            "default_message_notifications": 1,
            "explicit_content_filter": 0,
            "emojis": [],
            "stickers": [],
            "features": [],
            "mfa_level": 0,
            "system_channel_id": None,
            "system_channel_flags": 0,
            "rules_channel_id": None,
            "public_updates_channel_id": None,
            "premium_tier": 0,
            "premium_subscription_count": 0,
            "preferred_locale": "en-US",
            "nsfw_level": 0,
            "max_members": 500_000,
            "member_count": 0,
        }
        self._roles[key], self._members[key] = {}, {}
        self._voice[key], self._events[key] = {}, {}
        self._make_role(key, {"name": "@everyone"}, gid)
        bot_role = {"name": self.bot["username"], "managed": True}
        bot_role["permissions"] = bot_permissions
        role = self._make_role(key, bot_role)
        self._join(key, int(self.bot["id"]), [role["id"]])
        self._join(key, int(self._guilds[key]["owner_id"]))
        for user in members:
            self._join(key, _id(user))
        self._dispatch("GUILD_CREATE", self._full_guild(key), key)
        return self._guilds[key]

    @_driver
    async def add_channel(
        self,
        guild: Ref,
        name: str,
        type: int = TEXT,
        *,
        category: Ref | None = None,
        **fields: Any,
    ) -> Obj:
        body = {"name": name, "type": type, **fields}
        if category is not None:
            body["parent_id"] = _id(category)
        channel = self._make_channel(_id(guild), body)
        self._dispatch("CHANNEL_CREATE", channel, _id(guild))
        return channel

    @_driver
    async def add_role(self, guild: Ref, name: str, permissions: int = 0) -> Obj:
        role = self._make_role(_id(guild), {"name": name, "permissions": permissions})
        event = {"guild_id": str(_id(guild)), "role": role}
        self._dispatch("GUILD_ROLE_CREATE", event, _id(guild))
        return role

    @_driver
    async def add_member(self, guild: Ref, user: Ref, roles: Iterable[Ref] = ()) -> Obj:
        """The user joins the guild (the bot sees on_member_join)."""
        member = self._join(_id(guild), _id(user), [str(_id(r)) for r in roles])
        event = {**member, "guild_id": str(_id(guild))}
        self._dispatch("GUILD_MEMBER_ADD", event, _id(guild))
        return member

    @_driver
    async def remove_member(self, guild: Ref, user: Ref) -> None:
        self._leave(_id(guild), _id(user))

    @_driver
    async def delete_channel(self, channel: Ref) -> None:
        """Somebody deletes the channel or thread by hand."""
        self._remove_channel(self._channels[_id(channel)])

    # ---------------------------------------------------- acting as a user

    def _check_user_access(self, user_id: int, channel: Obj, permission: int) -> None:
        if channel["type"] == DM:
            if channel["recipients"][0]["id"] != str(user_id):
                raise DriverError("that DM belongs to another user")
            return
        held = self._permissions(user_id, channel)
        who = self._users[user_id]["username"]
        if not held & VIEW_CHANNEL:
            raise DriverError(f"{who} cannot see #{channel['name']}")
        if not held & permission:
            raise DriverError(f"{who} lacks permission {permission} here")

    def _user_message(
        self,
        user_id: int,
        channel: Obj,
        text: str,
        attachments: Sequence[File],
        reply_to: Ref | None,
    ) -> Obj:
        in_thread = channel["type"] in THREADS
        need = SEND_IN_THREADS if in_thread else SEND_MESSAGES
        self._check_user_access(user_id, channel, need)
        body: Obj = {"content": text, "nonce": self._snowflake()}
        if reply_to is not None:
            body["message_reference"] = {"message_id": _id(reply_to)}
        files = dict(enumerate(attachments))
        try:
            message = self._new_message(channel, self._users[user_id], body, files)
        except ApiError as error:
            raise DriverError(error.message) from None
        self._announce_message(channel, message)
        return message

    @_driver
    async def send_message(
        self,
        user: Ref,
        channel: Ref,
        text: str,
        attachments: Sequence[File] = (),
        *,
        reply_to: Ref | None = None,
    ) -> Obj:
        target = self._channels[_id(channel)]
        return self._user_message(_id(user), target, text, attachments, reply_to)

    @_driver
    async def send_dm(
        self, user: Ref, text: str, attachments: Sequence[File] = ()
    ) -> Obj:
        """The user writes to the bot in private."""
        channel = self._dm_channel(_id(user))
        return self._user_message(_id(user), channel, text, attachments, None)

    @_driver
    async def react(self, user: Ref, message: Obj, emoji: str) -> None:
        channel = self._channels[int(message["channel_id"])]
        self._check_user_access(_id(user), channel, ADD_REACTIONS)
        live = self._message(_id(channel), _id(message))
        self._react(live, self._users[_id(user)], emoji)

    @_driver
    async def unreact(self, user: Ref, message: Obj, emoji: str) -> None:
        live = self._message(int(message["channel_id"]), _id(message))
        self._unreact(live, self._users[_id(user)], emoji)

    @_driver
    async def vote(self, user: Ref, message: Obj, answer_id: int) -> None:
        channel = self._channels[int(message["channel_id"])]
        self._check_user_access(_id(user), channel, VIEW_CHANNEL)
        live = self._message(_id(channel), _id(message))
        poll = live["poll"]
        if poll["results"]["is_finalized"]:
            raise DriverError("the poll is closed")
        if answer_id not in [a["answer_id"] for a in poll["answers"]]:
            raise DriverError(f"the poll has no answer {answer_id}")
        votes = self._votes.setdefault(_id(live), {})
        if _id(user) in votes.setdefault(answer_id, []):
            raise DriverError("already voted for that answer")
        if not poll["allow_multiselect"] and any(
            _id(user) in v for v in votes.values()
        ):
            raise DriverError("already voted; the poll allows one answer")
        votes[answer_id].append(_id(user))
        poll["results"]["answer_counts"] = [
            {"id": a, "count": len(v), "me_voted": False} for a, v in votes.items()
        ]
        event = {
            "user_id": str(_id(user)),
            "channel_id": channel["id"],
            "message_id": live["id"],
            "answer_id": answer_id,
        }
        if "guild_id" in channel:
            event["guild_id"] = channel["guild_id"]
        self._dispatch("MESSAGE_POLL_VOTE_ADD", event, self._guild_id(channel))

    @_driver
    async def set_voice_channel(
        self, guild: Ref, user: Ref, channel: Ref | None
    ) -> None:
        """Move a user into a voice channel, or out of voice with None."""
        target = None if channel is None else _id(channel)
        self._set_voice_state(_id(guild), _id(user), target, secrets.token_hex(16))

    # ---------------------------------------------------------- interactions

    def _find_command(self, name: str, channel: Obj) -> tuple[Obj, list[Obj]]:
        """Resolve "group sub" to the command and its path of subcommands."""
        head, *rest = name.lstrip("/").split()
        guild_id = self._guild_id(channel)
        candidates = [
            c
            for scope in ((guild_id, None) if guild_id is not None else (None,))
            for c in self._commands.get(scope, {}).values()
            if c["type"] == 1 and c["name"] == head
        ]
        if not candidates:
            known = sorted(
                c["name"] for s in self._commands.values() for c in s.values()
            )
            raise BotError(f"the bot has not registered /{head}; it has {known}")
        command = candidates[0]
        context = 1 if guild_id is None else 0
        contexts = command["contexts"]
        if contexts is not None and context not in contexts:
            raise DriverError(f"/{head} is not offered in this kind of channel")
        if contexts is None and guild_id is None and command["dm_permission"] is False:
            raise DriverError(f"/{head} is not offered in DMs")
        path, node = [], command
        for part in rest:
            node = next(
                (
                    o
                    for o in node["options"]
                    if o["name"] == part and o["type"] in (1, 2)
                ),
                None,
            )
            if node is None:
                raise DriverError(f"/{name}: no subcommand {part!r}")
            path.append(node)
        if any(o["type"] in (1, 2) for o in node.get("options") or []):
            raise DriverError(f"/{name} needs a subcommand")
        return command, path

    def _command_data(
        self,
        name: str,
        options: Mapping[str, Any],
        channel: Obj,
        user_id: int,
        focused: str | None = None,
    ) -> Obj:
        command, path = self._find_command(name, channel)
        needed = command["default_member_permissions"]
        if needed is not None and "guild_id" in channel:
            held, need = self._permissions(user_id, channel), int(needed)
            admin = held & ADMINISTRATOR  # "0" hides a command from all others
            if not admin and (need == 0 or held & need != need):
                raise DriverError(f"/{name} is hidden from this user")
        specs = {o["name"]: o for o in (path or [command])[-1].get("options") or []}
        if unknown := set(options) - set(specs):
            raise DriverError(f"/{name} has no options {unknown}; it has {list(specs)}")
        missing = [
            n for n, o in specs.items() if o.get("required") and n not in options
        ]
        if missing and focused is None:
            raise DriverError(f"/{name} requires {missing}")
        resolved: Obj = {}
        values: list[Obj] = []
        for option_name, value in options.items():
            spec = specs[option_name]
            entry: Obj = {"name": option_name, "type": spec["type"]}
            if option_name == focused:
                if not spec.get("autocomplete"):
                    raise DriverError(f"option {option_name!r} has no autocomplete")
                entry |= {"value": str(value), "focused": True}
            else:
                wire = self._option_value(spec, value, channel, resolved)
                entry["value"] = wire
            values.append(entry)
        for node in reversed(path):
            values = [{"name": node["name"], "type": node["type"], "options": values}]
        data = {"id": command["id"], "name": command["name"], "type": 1}
        data |= {"options": values, "resolved": resolved}
        if "guild_id" in command:
            data["guild_id"] = command["guild_id"]
        return data

    def _option_value(self, spec: Obj, value: Any, channel: Obj, resolved: Obj) -> Any:
        kind, name = spec["type"], spec["name"]
        expected = {3: str, 4: int, 5: bool, 10: (int, float), 11: File}.get(kind)
        if expected and not isinstance(value, expected):
            raise DriverError(f"option {name!r} cannot take {value!r}")
        choices = spec.get("choices")
        if choices and value not in [c["value"] for c in choices]:
            raise DriverError(f"option {name!r}: {value!r} is not one of its choices")
        if kind in (3, 4, 10):
            size, what = (len(value), "length") if kind == 3 else (value, "value")
            low, high = spec.get(f"min_{what}"), spec.get(f"max_{what}")
            if (low is not None and size < low) or (high is not None and size > high):
                raise DriverError(f"option {name!r}: {value!r} is out of range")
            return value
        if kind == 5:
            return value
        if kind == 11:
            stored = self._store_files(channel["id"], None, {0: value})[0]
            resolved.setdefault("attachments", {})[stored["id"]] = stored
            return stored["id"]
        self._resolve(_id(value), channel, resolved)
        return str(_id(value))

    def _resolve(self, ref: int, channel: Obj, resolved: Obj) -> None:
        guild_id = self._guild_id(channel) or 0
        if ref in self._users:
            resolved.setdefault("users", {})[str(ref)] = self._users[ref]
            if member := self._members.get(guild_id, {}).get(ref):
                bare = {k: v for k, v in member.items() if k != "user"}
                bare["permissions"] = str(self._permissions(ref, channel))
                resolved.setdefault("members", {})[str(ref)] = bare
        elif ref in self._roles.get(guild_id, {}):
            resolved.setdefault("roles", {})[str(ref)] = self._roles[guild_id][ref]
        elif ref in self._channels:
            found = {**self._channels[ref], "permissions": str(ALL_PERMISSIONS)}
            resolved.setdefault("channels", {})[str(ref)] = found
        else:
            raise DriverError(f"{ref} is not a user, role or channel")

    async def _interact(
        self,
        kind: int,
        data: Obj,
        user_id: int,
        channel: Obj,
        timeout: float,
        message: Obj | None = None,
    ) -> Reply:
        if not any(s.outbox for s in self._sessions.values()):
            raise BotError("the bot is not connected to the gateway")
        record = _Interaction(
            id=self._snowflake(),
            token=f"e2e-interaction-{secrets.token_hex(16)}",
            type=kind,
            user_id=user_id,
            channel_id=_id(channel),
            source_message=message,
        )
        self._interactions[record.token] = record
        event: Obj = {
            "id": record.id,
            "application_id": self.bot["id"],
            "type": kind,
            "token": record.token,
            "version": 1,
            "data": data,
            "channel_id": channel["id"],
            "channel": {
                **channel,
                "permissions": str(self._permissions(user_id, channel)),
            },
            "app_permissions": str(self._permissions(int(self.bot["id"]), channel)),
            "locale": "en-US",
            "entitlements": [],
            "attachment_size_limit": 10 * 1024 * 1024,
        }
        guild_id = self._guild_id(channel)
        if guild_id is None:
            event |= {"user": self._users[user_id], "context": 1}
            event["authorizing_integration_owners"] = {"0": "0"}
        else:
            member = self._members[guild_id][user_id]
            permissions = str(self._permissions(user_id, channel))
            event |= {
                "guild_id": str(guild_id),
                "guild": {"id": str(guild_id), "locale": "en-US", "features": []},
                "guild_locale": "en-US",
                "member": {**member, "permissions": permissions},
                "context": 0,
                "authorizing_integration_owners": {"0": str(guild_id)},
            }
        if message is not None:
            event["message"] = message
        self._dispatch("INTERACTION_CREATE", event)

        what = f"{data.get('name') or data.get('custom_id')!r} interaction"
        deadline = time.monotonic() + timeout
        while not record.finished:
            waited = time.monotonic() - record.created
            overdue = waited > self.interaction_deadline + 0.5
            if record.late or (record.response_type is None and overdue):
                raise BotError(
                    f"{what}: no response within {self.interaction_deadline}s "
                    '(users would see "The application did not respond")'
                )
            if time.monotonic() > deadline:
                raise BotError(f"{what}: deferred, but never completed")
            await asyncio.sleep(0.01)
        return self._reply(record)

    @staticmethod
    def _reply(record: _Interaction) -> Reply:
        kinds = {4: "message", 5: "message", 6: "ack", 7: "update"}
        kinds |= {8: "autocomplete", 9: "modal"}
        kind = "deleted" if record.deleted else kinds[record.response_type or 0]
        return Reply(
            interaction_id=record.id,
            kind=kind,
            message=record.message,
            followups=tuple(record.followups),
            modal=record.modal,
            choices=tuple(record.choices),
        )

    def _interaction_channel(self, user_id: int, channel: Ref | None) -> Obj:
        if channel is None:
            return self._dm_channel(user_id)
        target = self._channels[_id(channel)]
        self._check_user_access(user_id, target, USE_COMMANDS)
        return target

    @_driver
    async def send_slash_command(
        self,
        name: str,
        options: Mapping[str, Any] | None = None,
        *,
        user: Ref,
        channel: Ref | None = None,
        timeout: float = 30,
    ) -> Reply:
        """Run "/name" (or "/group sub") as ``user``; no channel means in a DM.

        Returns once the bot has answered; a deferred answer counts when it is
        filled in. User, role and channel options take ids or objects, and
        attachment options take a ``File``.
        """
        where = self._interaction_channel(_id(user), channel)
        data = self._command_data(name, options or {}, where, _id(user))
        return await self._interact(2, data, _id(user), where, timeout)

    @_driver
    async def autocomplete(
        self,
        name: str,
        option: str,
        typed: str = "",
        *,
        user: Ref,
        channel: Ref | None = None,
        options: Mapping[str, Any] | None = None,
        timeout: float = 30,
    ) -> list[Obj]:
        """The choices the bot offers while the user types into ``option``."""
        where = self._interaction_channel(_id(user), channel)
        filled = {**(options or {}), option: typed}
        data = self._command_data(name, filled, where, _id(user), focused=option)
        reply = await self._interact(4, data, _id(user), where, timeout)
        return list(reply.choices)

    @_driver
    async def click(
        self,
        message: Obj,
        *,
        user: Ref,
        custom_id: str | None = None,
        label: str | None = None,
        values: Sequence[Any] = (),
        timeout: float = 30,
    ) -> Reply:
        """Press a button, or choose ``values`` in a select menu."""
        channel = self._channels[int(message["channel_id"])]
        live = self._message(_id(channel), _id(message))
        self._check_user_access(_id(user), channel, VIEW_CHANNEL)
        found = [
            c
            for c in _walk_components(live["components"])
            if "custom_id" in c
            and (custom_id is None or c["custom_id"] == custom_id)
            and (label is None or c.get("label") == label)
        ]
        if len(found) != 1:
            raise DriverError(f"{len(found)} components match {custom_id or label!r}")
        item = found[0]
        if item.get("disabled"):
            raise DriverError("that component is disabled")
        data: Obj = {"custom_id": item["custom_id"], "component_type": item["type"]}
        data["id"] = item["id"]
        if item["type"] != 2:
            data |= self._selected(item, values, channel)
        return await self._interact(3, data, _id(user), channel, timeout, live)

    def _selected(self, item: Obj, values: Sequence[Any], channel: Obj) -> Obj:
        low, high = item.get("min_values", 1), item.get("max_values", 1)
        if not low <= len(values) <= high:
            raise DriverError(f"choose between {low} and {high} values")
        resolved: Obj = {}
        if item["type"] == 3:
            offered = [o["value"] for o in item["options"]]
            if bad := [v for v in values if v not in offered]:
                raise DriverError(f"{bad} not offered; the menu has {offered}")
            return {"values": list(values)}  # "resolved" is for entity menus only
        for value in values:
            self._resolve(_id(value), channel, resolved)
        return {"values": [str(_id(v)) for v in values], "resolved": resolved}

    @_driver
    async def submit_modal(
        self,
        reply: Reply,
        values: Mapping[str, Any],
        *,
        user: Ref,
        timeout: float = 30,
    ) -> Reply:
        """Submit the modal in ``reply``; keys are labels or custom ids."""
        if reply.modal is None:
            raise DriverError(f"that reply is a {reply.kind}, not a modal")
        opened = next(
            r for r in self._interactions.values() if r.id == reply.interaction_id
        )
        channel = self._channels[opened.channel_id]
        unused = dict(values)

        def fill(item: Obj, label: str | None) -> Obj:
            if item["type"] == 1:
                return {
                    "type": 1,
                    "components": [fill(c, None) for c in item["components"]],
                }
            if item["type"] == 18:
                return {"type": 18, "component": fill(item["component"], item["label"])}
            if "custom_id" not in item:
                return {"type": item["type"]}
            name = item["custom_id"]
            for key in (name, label, item.get("label")):
                if key in unused:
                    value = unused.pop(key)
                    break
            else:
                if item.get("required", True) and not item.get("value"):
                    raise DriverError(f"the modal requires {label or name!r}")
                value = item.get("value", "" if item["type"] == 4 else ())
            filled: Obj = {"type": item["type"], "custom_id": name}
            if item["type"] in (3, 5, 6, 7, 8):
                return filled | {
                    "values": self._selected(item, value, channel)["values"]
                }
            if item["type"] == 4 and not (
                item.get("min_length", 0) <= len(value) <= item.get("max_length", 4000)
            ):
                raise DriverError(f"{label or name!r}: text length out of range")
            return filled | {"value": value}

        components = [fill(c, None) for c in reply.modal["components"]]
        if unused:
            raise DriverError(f"the modal has no fields {list(unused)}")
        data = {"custom_id": reply.modal["custom_id"], "components": components}
        source = opened.source_message
        return await self._interact(5, data, _id(user), channel, timeout, source)

    @_driver
    async def refresh(self, reply: Reply) -> Reply:
        """The same reply as it is now: later edits and followups included."""
        records = self._interactions.values()
        return self._reply(next(r for r in records if r.id == reply.interaction_id))

    # -------------------------------------------------------- reading state

    @_driver
    async def messages(self, channel: Ref) -> list[Obj]:
        """The channel's history, oldest first, without ephemeral messages."""
        return self._visible(_id(channel))

    @_driver
    async def dm_messages(self, user: Ref) -> list[Obj]:
        return self._visible(_id(self._dm_channel(_id(user))))

    @_driver
    async def channels(self, guild: Ref, *, type: int | None = None) -> list[Obj]:
        return [
            c
            for c in self._channels.values()
            if c.get("guild_id") == str(_id(guild))
            and (type is None or c["type"] == type)
        ]

    @_driver
    async def channel(self, guild: Ref, name: str) -> Obj:
        """The one channel or thread with that name."""
        found = [
            c
            for c in self._channels.values()
            if c.get("guild_id") == str(_id(guild)) and c["name"] == name
        ]
        if len(found) != 1:
            raise BotError(f"{len(found)} channels are named {name!r}")
        return found[0]

    @_driver
    async def threads(self, channel: Ref) -> list[Obj]:
        parent = str(_id(channel))
        channels = self._channels.values()
        return [
            c for c in channels if c["type"] in THREADS and c["parent_id"] == parent
        ]

    @_driver
    async def member(self, guild: Ref, user: Ref) -> Obj:
        return self._members[_id(guild)][_id(user)]

    @_driver
    async def roles(self, guild: Ref) -> list[Obj]:
        return list(self._roles[_id(guild)].values())

    @_driver
    async def scheduled_events(self, guild: Ref) -> list[Obj]:
        return list(self._events[_id(guild)].values())

    @_driver
    async def commands(self, guild: Ref | None = None) -> dict[str, Obj]:
        """Registered commands by name: global ones, or those of one guild."""
        scope = self._commands.get(None if guild is None else _id(guild), {})
        return {c["name"]: c for c in scope.values()}

    @_driver
    async def can_view(self, user: Ref, channel: Ref) -> bool:
        target = self._channels[_id(channel)]
        return bool(self._permissions(_id(user), target) & VIEW_CHANNEL)

    @_driver
    async def attachment_bytes(self, attachment: Obj) -> bytes:
        path = attachment["url"].removeprefix(self.cdn_url).partition("?")[0]
        return self._files[path].data

    @_driver
    async def snapshot(self) -> Obj:
        """Everything a failing test might want to print, as one JSON object."""
        return {
            "guilds": [
                {
                    **g,
                    "roles": list(self._roles[k].values()),
                    "members": list(self._members[k].values()),
                    "scheduled_events": list(self._events[k].values()),
                    "voice_states": list(self._voice[k].values()),
                }
                for k, g in self._guilds.items()
            ],
            "channels": list(self._channels.values()),
            "messages": {str(k): list(v.values()) for k, v in self._messages.items()},
            "commands": {
                str(k or "global"): list(v.values()) for k, v in self._commands.items()
            },
            "requests": [list(r) for r in self.requests],
            "unknown_routes": self.unknown_routes,
            "rejections": self.rejections,
            "crashes": self.crashes,
        }

    # ------------------------------------------------------ waiting, checking

    def connected(self) -> bool:
        """Whether the bot has a live, authenticated gateway session."""
        return any(s.ws is not None for s in list(self._sessions.values()))

    def wait_until[T](
        self, condition: Callable[[], T], *, timeout: float = 30, what: str = ""
    ) -> T:
        """Poll ``condition`` (which may call other drivers) until it is truthy."""
        started = checked = time.monotonic()
        while not (result := condition()):
            now = time.monotonic()
            if now - checked > 1:
                self.check_bot_alive()
                checked = now
            if now - started > timeout:
                what = what or getattr(condition, "__name__", "condition")
                raise BotError(f"timed out after {timeout}s: {what}\n{self.diagnose()}")
            time.sleep(0.05)
        return result

    def wait_ready(self, *, timeout: float = 60) -> None:
        """Wait until the bot is logged in and identified on the gateway."""
        self.wait_until(self.connected, timeout=timeout, what="bot to connect")

    def wait_for_message(
        self,
        channel: Ref,
        contains: str = "",
        *,
        after: Obj | None = None,
        where: Callable[[Obj], bool] = lambda _message: True,
        timeout: float = 30,
    ) -> Obj:
        """The first message by the bot that matches, waiting for it if needed."""

        def find() -> Obj | None:
            for message in self.messages(channel):
                newer = after is None or _id(message) > _id(after)
                own = message["author"]["id"] == self.bot["id"]
                if newer and own and contains in message["content"] and where(message):
                    return message
            return None

        what = f"bot message containing {contains!r}"
        return cast(Obj, self.wait_until(find, timeout=timeout, what=what))

    def wait_idle(self, quiet: float = 1.0, *, timeout: float = 120) -> None:
        """Wait until the bot has made no REST request for ``quiet`` seconds."""

        def idle() -> bool:
            return time.monotonic() - self._last_request >= quiet

        self.wait_until(idle, timeout=timeout, what="bot to go quiet")

    def diagnose(self) -> str:
        """Why the bot may not be talking to us; part of every timeout error."""
        if not self.tls_names and not self.requests:
            hint = (
                "nothing ever connected: is the bot running, and on the test network?"
            )
        elif not self.requests:
            hint = (
                f"TLS handshakes for {sorted({str(n) for n in self.tls_names})} but no "
                "HTTP request: the image ignored SSL_CERT_FILE (custom trust store?)"
            )
        else:
            hint = f"last requests: {self.requests[-8:]}"
        problems = self.unknown_routes + self.rejections + self.crashes
        return f"  {hint}\n  problems: {problems or 'none'}"

    def assert_clean(self, *, allow_rejections: bool = False) -> None:
        """Fail if the bot used an API the fake lacks, or used one wrongly."""
        problems = [f"unknown route: {r}" for r in self.unknown_routes]
        problems += [f"fake crashed: {c}" for c in self.crashes]
        if not allow_rejections:
            problems += [f"rejected: {r}" for r in self.rejections]
        if problems:
            raise BotError("\n".join(dict.fromkeys(problems)))

    # --------------------------------------------------------- making trouble

    @_driver
    async def fail_next(
        self,
        method: str,
        path_regex: str,
        *,
        status: int = 500,
        code: int = 0,
        times: int = 1,
    ) -> None:
        """Answer the next matching REST calls with an error."""
        body = {"code": code, "message": "injected by the test"}
        pattern = re.compile(path_regex)
        self._faults.append(_Fault(method, pattern, status, body, times))

    @_driver
    async def drop_connection(
        self, code: int = 4000, *, resumable: bool = True
    ) -> None:
        """Close the bot's websocket, as a Discord deploy or outage would."""
        sockets = [s.ws for s in self._sessions.values() if s.ws is not None]
        if not resumable:
            self._sessions.clear()
        for ws in sockets:
            await ws.close(code=code)

    @_driver
    async def ask_reconnect(self) -> None:
        """Send opcode 7: the bot should reconnect and resume."""
        for session in self._sessions.values():
            if session.outbox is not None:
                session.outbox.put_nowait('{"op": 7, "d": null, "s": null, "t": null}')

    @_driver
    async def dispatch(self, event: str, data: Obj, guild: Ref | None = None) -> None:
        """Escape hatch: send any gateway event."""
        self._dispatch(event, data, None if guild is None else _id(guild))
