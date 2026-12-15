"""One certificate-pinned QUIC stream for signed broker frames."""

import hmac
import ssl
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from aioquic.asyncio import QuicConnectionProtocol, connect
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import HandshakeCompleted, StreamDataReceived
from cryptography.hazmat.primitives import hashes

ALPN = "aa-stream-v1"


class WorkerSession(QuicConnectionProtocol):
    handshake = None

    def quic_event_received(self, event):
        if isinstance(event, HandshakeCompleted):
            self.handshake = event
        elif isinstance(event, StreamDataReceived) and event.stream_id != 0:
            self.close(reason_phrase="Unexpected QUIC stream")
            return
        super().quic_event_received(event)

    def verify(self, pin):
        event = self.handshake
        if not event or event.alpn_protocol != ALPN or not event.peer_certificates:
            raise ConnectionError("Invalid QUIC handshake")
        cert = event.peer_certificates[0]
        digest = cert.fingerprint(hashes.SHA256()).hex()
        if not hmac.compare_digest(digest, pin) or not (
            cert.not_valid_before_utc <= datetime.now(timezone.utc) <= cert.not_valid_after_utc
        ):
            raise ConnectionError("Unexpected or expired QUIC certificate")


@asynccontextmanager
async def quic(url, pin):
    # The rotating leaf is pinned by the signed OCR1 bootstrap, before any application data.
    config = QuicConfiguration(is_client=True, alpn_protocols=[ALPN], verify_mode=ssl.CERT_NONE)
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
    port = url.port or (443 if url.scheme == "https" else 80)
    async with connect(host, port, configuration=config, create_protocol=WorkerSession) as connection:
        connection.verify(pin)
        reader, writer = await connection.create_stream()

        async def send(data):
            writer.write(data)
            await writer.drain()

        try:
            yield reader, send
        finally:
            writer.close()
