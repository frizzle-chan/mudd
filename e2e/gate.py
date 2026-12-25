"""Relay that runs inside the "gate" container of a test sandbox (stdlib only).

The app under test sits on an internal network without any route out. This
relay is the only other thing there, and it forwards a fixed list of ports:
Discord's names on 443 to the fake Discord, app ports to the test process, and
so on. It never forwards anywhere else, so the app cannot reach the internet.

argv[1] is a JSON list of {"proto", "listen", "host", "port"}.
"""

import asyncio
import json
import sys
import time
from typing import cast

UDP_IDLE_SECONDS = 120


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.close()


async def relay_tcp(listen: int, host: str, port: int) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            up_reader, up_writer = await asyncio.open_connection(host, port)
        except OSError as error:
            print(f"tcp {listen} -> {host}:{port}: {error}", flush=True)
            writer.transport.abort()
            return
        await asyncio.gather(pump(reader, up_writer), pump(up_reader, writer))
        up_writer.close()
        writer.close()

    await asyncio.start_server(serve, "0.0.0.0", listen)


class UdpRelay(asyncio.DatagramProtocol):
    """Gives every client address its own upstream socket, like a NAT."""

    def __init__(self, host: str, port: int) -> None:
        self.upstream = (host, port)
        self.flows: dict[tuple[str, int], UdpFlow] = {}

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        now = time.monotonic()
        for client, flow in list(self.flows.items()):
            if now - flow.used > UDP_IDLE_SECONDS:
                flow.transport and flow.transport.close()
                del self.flows[client]
        flow = self.flows.get(addr)
        if flow is None:
            flow = self.flows[addr] = UdpFlow(self, addr)
            flow.opening = asyncio.ensure_future(flow.open(self.upstream))
        flow.send(data)


class UdpFlow(asyncio.DatagramProtocol):
    def __init__(self, relay: UdpRelay, client: tuple[str, int]) -> None:
        self.relay, self.client = relay, client
        self.used = time.monotonic()
        self.transport: asyncio.DatagramTransport | None = None
        self.opening: asyncio.Future[None] | None = None
        self.waiting: list[bytes] = []

    async def open(self, upstream: tuple[str, int]) -> None:
        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: self, remote_addr=upstream
            )
        except OSError as error:
            print(f"udp -> {upstream}: {error}", flush=True)
            self.relay.flows.pop(self.client, None)
            return
        self.transport = transport
        for data in self.waiting:
            transport.sendto(data)

    def send(self, data: bytes) -> None:
        self.used = time.monotonic()
        if self.transport is None:
            self.waiting.append(data)
        else:
            self.transport.sendto(data)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.used = time.monotonic()
        self.relay.transport.sendto(data, self.client)


async def main() -> None:
    loop = asyncio.get_running_loop()
    for rule in json.loads(sys.argv[1]):
        listen, host, port = rule["listen"], rule["host"], rule["port"]
        if rule["proto"] == "tcp":
            await relay_tcp(listen, host, port)
        else:
            await loop.create_datagram_endpoint(
                lambda host=host, port=port: UdpRelay(host, port),
                local_addr=("0.0.0.0", listen),
            )
    print("gate ready", flush=True)
    await asyncio.Event().wait()


asyncio.run(main())
