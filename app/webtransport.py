"""A single certificate-pinned bidirectional WebTransport stream over QUIC."""

import asyncio
import hmac
import ssl
from contextlib import asynccontextmanager

from aioquic.asyncio import QuicConnectionProtocol, connect
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import HeadersReceived, WebTransportStreamDataReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ConnectionTerminated, ProtocolNegotiated, StreamReset
from cryptography.hazmat.primitives import hashes


class Session(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.http = None
        self.reader = asyncio.StreamReader()
        self.accepted = asyncio.get_running_loop().create_future()
        self.stream_id = self.control = None

    def quic_event_received(self, event):
        if isinstance(event, ProtocolNegotiated):
            self.http = H3Connection(self._quic, enable_webtransport=True)
        if isinstance(event, (ConnectionTerminated, StreamReset)):
            if not self.accepted.done():
                self.accepted.set_result(False)
            self.reader.feed_eof()
            return
        if not self.http:
            return
        for message in self.http.handle_event(event):
            if isinstance(message, HeadersReceived) and message.stream_id == self.control:
                if not self.accepted.done():
                    self.accepted.set_result(dict(message.headers).get(b":status") == b"200")
            if isinstance(message, WebTransportStreamDataReceived) and message.stream_id == self.stream_id:
                if not self.reader.at_eof():
                    self.reader.feed_data(message.data)
                    if message.stream_ended:
                        self.reader.feed_eof()

    async def open(self, url, pin):
        # Only the leaf digest from an authenticated OCR1 response is trusted.
        chain = self._quic.tls.peer_certificates
        if not chain or not hmac.compare_digest(chain[0].fingerprint(hashes.SHA256()).hex(), pin):
            raise ConnectionError("Unexpected WebTransport certificate")
        self.control = self._quic.get_next_available_stream_id()
        self.http.send_headers(self.control, [
            (b":method", b"CONNECT"), (b":protocol", b"webtransport"), (b":scheme", b"https"),
            (b":authority", url.netloc.encode("ascii")), (b":path", b"/stream/v1"),
            (b"origin", b"https://" + url.netloc.encode("ascii")),
            (b"sec-webtransport-http3-draft", b"draft02"),
        ])
        self.transmit()
        if not await self.accepted:
            raise ConnectionError("WebTransport session rejected")
        self.stream_id = self.http.create_webtransport_stream(self.control)

    async def send(self, data):
        self._quic.send_stream_data(self.stream_id, data)
        self.transmit()


@asynccontextmanager
async def webtransport(url, pin):
    # No public CA is needed for the broker's rotating pinned leaf.
    config = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN,
                               max_datagram_frame_size=65536, verify_mode=ssl.CERT_NONE)
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
    async with connect(host, url.port or 443, configuration=config, create_protocol=Session) as conn:
        await conn.open(url, pin)
        yield conn.reader, conn.send
