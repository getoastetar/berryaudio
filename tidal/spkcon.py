"""Async Unix-domain socket client for tidal-connect-ng's spkcon protocol.

Framing matches src/spkcon/SpkconPacket.cpp:
    0xFF 0x02 | uint16 big-endian length | UTF-8 JSON payload | 0xFF 0x03
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

MAX_PAYLOAD = 0xFFFF
FRAME_START = b"\xff\x02"
FRAME_END = b"\xff\x03"


def encode_frame(payload: dict[str, Any] | str) -> bytes:
    """Encode a JSON object or string into a framed spkcon packet."""
    raw = (
        payload.encode("utf-8")
        if isinstance(payload, str)
        else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    if len(raw) > MAX_PAYLOAD:
        raise ValueError(f"spkcon payload exceeds {MAX_PAYLOAD} bytes: {len(raw)}")
    return FRAME_START + len(raw).to_bytes(2, "big") + raw + FRAME_END


class FrameDecoder:
    """Incremental decoder for framed spkcon packets."""

    _START1 = 0
    _START2 = 1
    _LEN1 = 2
    _LEN2 = 3
    _PAYLOAD = 4
    _END1 = 5
    _END2 = 6

    def __init__(self, on_frame: Callable[[str], None]):
        self._on_frame = on_frame
        self._state = self._START1
        self._length = 0
        self._buf = bytearray()

    def reset(self) -> None:
        self._state = self._START1
        self._length = 0
        self._buf.clear()

    def feed(self, data: bytes) -> None:
        for b in data:
            if self._state == self._START1:
                if b == 0xFF:
                    self._state = self._START2
            elif self._state == self._START2:
                if b == 0x02:
                    self._state = self._LEN1
                elif b != 0xFF:
                    self._state = self._START1
            elif self._state == self._LEN1:
                self._length = b << 8
                self._state = self._LEN2
            elif self._state == self._LEN2:
                self._length |= b
                self._buf.clear()
                self._state = self._END1 if self._length == 0 else self._PAYLOAD
            elif self._state == self._PAYLOAD:
                self._buf.append(b)
                if len(self._buf) == self._length:
                    self._state = self._END1
            elif self._state == self._END1:
                if b == 0xFF:
                    self._state = self._END2
                else:
                    logger.warning("spkcon: expected frame end 0xFF, got 0x%02x", b)
                    self.reset()
            elif self._state == self._END2:
                if b == 0x03:
                    payload = bytes(self._buf).decode("utf-8", errors="replace")
                    self.reset()
                    self._on_frame(payload)
                else:
                    logger.warning("spkcon: expected frame end 0x03, got 0x%02x", b)
                    self.reset()


class SpkconClient:
    """Async Unix socket client managing reconnects, requests, and inbound events."""

    def __init__(
        self,
        socket_path: str,
        on_packet: Callable[[dict[str, Any]], Awaitable[None]],
        on_connected: Callable[[bool], Awaitable[None]] | None = None,
    ):
        self._socket_path = socket_path
        self._on_packet = on_packet
        self._on_connected = on_connected
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._running = False
        self._task: asyncio.Task | None = None
        self._next_req_id = 1
        self._pending: dict[int, asyncio.Future[int]] = {}

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._running = False
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        await self._close_transport()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def send_command(
        self,
        command: str,
        *,
        wait_result: bool = False,
        timeout: float = 5.0,
        **fields: Any,
    ) -> int | None:
        """Send a controller command packet; optionally wait for notifyRequestResult."""
        if not self.connected or self._writer is None:
            logger.debug("spkcon: cannot send %s (not connected)", command)
            return None

        req_id = self._next_req_id
        self._next_req_id += 1
        payload: dict[str, Any] = {"command": command, "requestId": req_id, **fields}

        fut: asyncio.Future[int] | None = None
        if wait_result:
            fut = asyncio.get_running_loop().create_future()
            self._pending[req_id] = fut

        try:
            self._writer.write(encode_frame(payload))
            await self._writer.drain()
            if fut is None:
                return None
            return await asyncio.wait_for(fut, timeout=timeout)
        except Exception as exc:
            self._pending.pop(req_id, None)
            logger.warning("spkcon: command %s failed: %s", command, exc)
            return None

    async def _close_transport(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        self._writer = None
        self._reader = None

    async def _run_loop(self) -> None:
        packets: list[str] = []
        decoder = FrameDecoder(packets.append)

        while self._running:
            try:
                self._reader, self._writer = await asyncio.open_unix_connection(
                    self._socket_path
                )
                logger.info("Connected to spkcon socket %s", self._socket_path)
                if self._on_connected:
                    await self._on_connected(True)

                decoder.reset()
                while self._running:
                    chunk = await self._reader.read(4096)
                    if not chunk:
                        break
                    packets.clear()
                    decoder.feed(chunk)
                    for raw in packets:
                        await self._dispatch_raw(raw)
            except asyncio.CancelledError:
                break
            except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
                logger.debug("spkcon connection waiting (%s): %s", self._socket_path, exc)
            finally:
                was_connected = self._writer is not None
                await self._close_transport()
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(ConnectionError("spkcon disconnected"))
                self._pending.clear()
                if was_connected and self._on_connected:
                    try:
                        await self._on_connected(False)
                    except Exception:
                        pass

            if self._running:
                await asyncio.sleep(1.0)

    async def _dispatch_raw(self, raw: str) -> None:
        try:
            pkt = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.warning("spkcon: invalid JSON payload: %s", exc)
            return

        if pkt.get("command") == "notifyRequestResult":
            req_id = pkt.get("requestId")
            fut = self._pending.pop(req_id, None)
            if fut and not fut.done():
                fut.set_result(int(pkt.get("resultCode", -1)))

        try:
            await self._on_packet(pkt)
        except Exception as exc:
            logger.exception("spkcon: packet handler error: %s", exc)
