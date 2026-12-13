"""OCR1 multiplexing for a worker, its lease monitor, and broker work hints."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import io
import json
import logging
import secrets
import ssl
import struct
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from urllib.parse import urlsplit

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
logger = logging.getLogger(__name__)


class BrokerError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def retry_delay(elapsed):
    period = 60 if elapsed < 600 else 600 if elapsed < 3600 else 3600
    return period - elapsed % period


@asynccontextmanager
async def tcp(url):
    tls = url.scheme == "https"
    reader, writer = await asyncio.open_connection(
        url.hostname, url.port or (443 if tls else 80), ssl=ssl.create_default_context() if tls else None)
    try:
        writer.write((f"GET /stream/v1 HTTP/1.1\r\nHost: {url.netloc}\r\n"
                      "Connection: Upgrade\r\nUpgrade: aa-stream-v1\r\n\r\n").encode("ascii"))
        await writer.drain()
        header = (await reader.readuntil(b"\r\n\r\n")).lower()
        if not header.startswith(b"http/1.1 101 ") or b"\r\nupgrade: aa-stream-v1\r\n" not in header:
            raise ConnectionError("TCP upgrade unavailable")

        async def send(data):
            writer.write(data)
            await writer.drain()

        yield reader, send
    finally:
        writer.close()
        with suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), 1)


class Channel:
    def __init__(self, owner, mode):
        self.owner = owner
        self.mode = mode
        self.pending = {}
        self.stack = AsyncExitStack()
        self.reader_task = None
        self.seq = 0
        self.nonce = None
        self.closed = asyncio.Event()

    async def open(self):
        url = urlsplit(self.owner.url)
        enter = self.stack.enter_async_context
        if self.mode == "websocket":
            from websockets.asyncio.client import connect
            scheme = "wss" if url.scheme == "https" else "ws"
            self.ws = await enter(connect(f"{scheme}://{url.netloc}/stream/v1", proxy=None, compression=None,
                                          ping_interval=None, close_timeout=1, max_size=MAX_RESPONSE_BYTES + 4096))
        elif self.mode == "tcp":
            self.reader, self.send = await enter(tcp(url))
        else:
            from app.webtransport import webtransport
            self.reader, self.send = await enter(webtransport(url, self.owner.pin))
        self.reader_task = asyncio.create_task(self.receive())
        info = await self.call("POST", "/socket/open", {"role": "worker", "kinds": ["voice"]})
        if info.get("service") != "ocr-broker" or info.get("transport") != self.mode:
            raise ConnectionError("Invalid broker identity")
        return info.get("certificateHash")

    async def close(self):
        self.closed.set()
        if self.reader_task:
            self.reader_task.cancel()
            await asyncio.gather(self.reader_task, return_exceptions=True)
        with suppress(Exception):
            await asyncio.wait_for(self.stack.aclose(), 2)

    async def read(self):
        if self.mode == "websocket":
            return await self.ws.recv()
        n = struct.unpack("!I", await self.reader.readexactly(4))[0]
        if not 0 < n <= MAX_RESPONSE_BYTES + 4096:
            raise ConnectionError("Invalid frame size")
        return await self.reader.readexactly(n)

    async def receive(self):
        try:
            while True:
                frame = await self.read()
                head, sep, body = frame.partition(b"\n")
                if not sep or len(head) > 4096:
                    raise ConnectionError("Invalid frame")
                meta = json.loads(head)
                event = meta.get("event")
                nonce = self.nonce if event else meta.get("id")
                if not event and nonce not in self.pending:
                    continue
                if meta.get("gzip"):
                    with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                        body = stream.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ConnectionError("Oversize broker response")
                expected = self.owner.sign(nonce + "\n" + hashlib.sha256(body).hexdigest())
                if not hmac.compare_digest(expected, meta.get("sig", "")):
                    raise ConnectionError("Broker signature mismatch")
                value = json.loads(body)
                if event:
                    if value.get("type") == "work" and value["sequence"] > self.seq:
                        self.seq = value["sequence"]
                        self.owner.work.set()
                else:
                    f = self.pending.pop(nonce)
                    if not f.done():
                        f.set_result((meta["status"], value))
        except Exception as exc:
            logger.debug("Broker stream ended: %s", exc)
        finally:
            self.closed.set()
            for f in self.pending.values():
                if not f.done():
                    f.set_exception(ConnectionError("Broker disconnected"))
            self.pending.clear()

    async def call(self, method, path, payload):
        if self.closed.is_set():
            raise ConnectionError("Broker offline")
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        zipped = False
        if len(body) >= 1024:
            compressed = gzip.compress(body, compresslevel=1, mtime=0)
            if len(compressed) < len(body) * 0.95:
                body, zipped = compressed, True
        nonce = secrets.token_hex(12)
        if path == "/socket/open":
            self.nonce = nonce
        stamp = str(int(time.time() * 1000))
        signature = self.owner.sign("\n".join((method, path, stamp, nonce, hashlib.sha256(body).hexdigest())))
        meta = dict(method=method, path=path, id=nonce, gzip=zipped,
                    auth=f"OCR1 ts={stamp},nonce={nonce},sig={signature}")
        frame = json.dumps(meta, separators=(",", ":")).encode() + b"\n" + body
        waiter = self.pending[nonce] = asyncio.get_running_loop().create_future()
        try:
            if self.mode == "websocket":
                await self.ws.send(frame)
            else:
                await self.send(struct.pack("!I", len(frame)) + frame)
            status, value = await asyncio.wait_for(waiter, 75 if path == "/queue/sync" else 60)
        except BaseException:
            self.closed.set()
            raise
        finally:
            self.pending.pop(nonce, None)
        if status not in (200, 201):
            raise BrokerError(status, f"broker {status}: {str(value)[:200]}")
        return value


class Broker:
    def __init__(self, url: str, secret: str):
        if not secret:
            raise ValueError("OCR_BROKER_SECRET is required")
        self.url = url.rstrip("/")
        self.secret = secret.encode()
        self.pin = self.live = None
        self.work = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.task = self.loop.create_task(self.supervise())
        self.thread = threading.Thread(target=self.run, daemon=True, name="broker-session")
        self.thread.start()

    def run(self):
        try:
            self.loop.run_until_complete(self.task)
        except asyncio.CancelledError:
            pass
        finally:
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    def sign(self, value):
        return hmac.new(self.secret, value.encode(), hashlib.sha256).hexdigest()

    async def dial(self, mode):
        channel = Channel(self, mode)
        try:
            digest = await asyncio.wait_for(channel.open(), 6 if mode == "webtransport" else 10)
            return channel, digest
        except BaseException:
            await channel.close()
            raise

    async def negotiate(self):
        if self.pin:
            try:
                return (await self.dial("webtransport"))[0]
            except Exception as exc:
                logger.info("WebTransport reconnect unavailable: %s", exc)
        try:
            transport, digest = await self.dial("tcp")
        except Exception:
            transport, digest = await self.dial("websocket")
        if digest and digest != self.pin:
            self.pin = digest
            try:
                preferred, _ = await self.dial("webtransport")
            except asyncio.CancelledError:
                await transport.close()
                raise
            except Exception as exc:
                logger.info("WebTransport unavailable, using %s: %s", transport.mode, exc)
            else:
                await transport.close()
                return preferred
        return transport

    async def supervise(self):
        since = None
        while True:
            started = time.monotonic()
            try:
                channel = self.live = await self.negotiate()
                since = None
                self.work.set()
                logger.info("Broker connected via %s", channel.mode)
                while not channel.closed.is_set():
                    try:
                        await asyncio.wait_for(channel.closed.wait(), 20)
                    except asyncio.TimeoutError:
                        await asyncio.wait_for(channel.call("POST", "/socket/ping", {}), 15)
            except Exception as exc:
                logger.warning("Broker connection interrupted: %s", exc)
            finally:
                if self.live:
                    since = time.monotonic()
                    current, self.live = self.live, None
                    await current.close()
            if since is None:
                since = started
            await asyncio.sleep(retry_delay(time.monotonic() - since))

    def wait(self):
        while not self.work.wait(1):
            if not self.thread.is_alive():
                raise ConnectionError("Broker session stopped")
        self.work.clear()

    def request(self, method: str, target: str, payload: dict | None = None) -> dict:
        async def send():
            if not self.live:
                raise ConnectionError("Broker offline")
            return await self.live.call(method, target, payload)
        pending = asyncio.run_coroutine_threadsafe(send(), self.loop)
        try:
            return pending.result(timeout=80)
        except TimeoutError:
            pending.cancel()
            raise

    def close(self):
        if self.thread.is_alive():
            self.loop.call_soon_threadsafe(self.task.cancel)
            self.thread.join(5)
