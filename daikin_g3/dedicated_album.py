"""Dedicated MCU album session; never select an ordinary scene page."""
import asyncio
import secrets
from .native_album import NativeAlbum
from .continuous_album import ContinuousAlbum
from .protocol import ProtocolError, AlbumPreempted, AlbumExited

DEDICATED_REQUIRED = {"screen.album.mode.get", "screen.album.mode.start", "screen.album.mode.stop",
                      "screen.album.mode.frame", "screen.media.get", "screen.link.get"}


class DedicatedAlbum(NativeAlbum):
    def __init__(self, media):
        super().__init__(media)
        self.mode_id = None

    def _owned(self, state):
        self._check_epoch(state)
        mode = state.get("album_mode", {})
        if mode.get("session") != self.mode_id or mode.get("active") is not True:
            raise AlbumExited("album mode was exited on device")
        return mode

    async def check_ownership(self):
        state = await self.media.status()
        if self.entered:
            self._owned(state)
        else:
            self._check_epoch(state)

    async def wait_link_ready(self, timeout=30):
        """Do not upload JPEG batches while ESP32 and MCU are changing UART baud."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            state = await self.media.status()
            if self.entered:
                self._owned(state)
            else:
                self._check_epoch(state)
            receipt = await self.media.adapter.call("screen.link.get", {})
            link = receipt.get("data", {}) if isinstance(receipt, dict) else {}
            actual_rate = link.get("actual_rate")
            if (receipt.get("code") == "ok" and link.get("available") is True
                    and link.get("state") == "ready"
                    and link.get("negotiation_phase", 0) == 0
                    and link.get("album_rate_ready") is True
                    and actual_rate in (921600, 460800, 230400, 115200)):
                return link
            if asyncio.get_running_loop().time() >= deadline:
                raise ProtocolError("screen UART link negotiation did not become ready")
            await asyncio.sleep(.1)

    async def enter(self, *, wake=True):
        if self.entered:
            await self.check_ownership()
            await self.wait_link_ready()
            return
        async with self.media.lock:
            state = await self.media.status()
            self._check_epoch(state)
            if state.get("dedicated_album_supported") is not True:
                raise ProtocolError("dedicated album unavailable")
            if state.get("album_mode", {}).get("active"):
                raise ProtocolError("another dedicated album session is active")
            if self.mode_id is None:
                self.mode_id = secrets.randbelow(0x7fffffff) + 1
            # MCU start always wakes once; its own policy controls all later frames.
            state = await self.media.command("screen.album.mode.start", {"id": self.mode_id})
            self._owned(state)
            self.entered = True
        # The MCU displays its album placeholder immediately. Wait for the
        # ESP32/MCU baud handshake to finish before the first JPEG batch.
        await self.wait_link_ready()

    async def prepare(self, source):
        await self.enter()
        await self.check_ownership()
        await self.wait_link_ready()
        try:
            image = await ContinuousAlbum.prepare(self, source)
        except AlbumPreempted:
            self.preempted = True
            raise
        await self.check_ownership()
        return image

    async def present(self, *, brightness, wake):
        if self.pending is None:
            raise ProtocolError("album image not prepared")
        ident, image = self.pending
        old = self.current
        deadline = asyncio.get_running_loop().time() + 30
        while True:
            async with self.media.lock:
                state = await self.media.status()
                self._owned(state)
                if not state.get("active_id") and not state.get("queue") and not state.get("suspended"):
                    self.attempted = ident
                    state = await self.media.command("screen.album.mode.frame",
                                                     {"id": self.mode_id, "image_id": ident})
                    if self._owned(state).get("image_id") != ident:
                        raise ProtocolError("album image identity mismatch")
                    self.current, self.pending, self.attempted = ident, None, None
                    break
            if asyncio.get_running_loop().time() >= deadline:
                raise ProtocolError("dedicated album paused by notification")
            await asyncio.sleep(.25)
        if old is not None:
            await self.media.cancel(old)
        return image.data

    async def close(self):
        if self.mode_id is None:
            return
        state = await self.media.status()
        try:
            self._check_epoch(state)
        except AlbumPreempted:
            self.preempted = True
        mode = state.get("album_mode", {})
        if not self.preempted and mode.get("session") == self.mode_id:
            if mode.get("active"):
                try:
                    await self.wait_link_ready()
                except AlbumExited:
                    mode = {"active": False}
                if mode.get("active"):
                    async with self.media.lock:
                        state = await self.media.status()
                        mode = self._owned(state)
                        if mode.get("active"):
                            await self.media.command("screen.album.mode.stop", {"id": self.mode_id})
            # A manual exit still permits cleanup of our unpinned images.
            for ident in dict.fromkeys(i for i in (self.current, self.attempted,
                                      self.pending[0] if self.pending else None) if i):
                await self.media.cancel(ident)
        self.mode_id = self.current = self.attempted = self.pending = None
        self.entered = False
