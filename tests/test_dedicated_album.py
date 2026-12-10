import unittest
import urllib.error
import msgpack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from daikin_g3.dedicated_album import DedicatedAlbum, DEDICATED_REQUIRED, AlbumExited
from daikin_g3.native_album import NATIVE_REQUIRED
from daikin_g3.album_player import select_album_session
from daikin_g3.community import CommunityAdapter
from daikin_g3.protocol import AlbumExited
from test_native_album import NativeMedia, photo

class DedicatedMedia(NativeMedia):
    def __init__(self):
        super().__init__()
        self.mode = {"session": 0, "active": False, "image_id": 0}
        self.epoch = 11
        self.link_states = []
        self.link_events = []

    async def call(self, action, params):
        if action == "screen.link.get":
            state = self.link_states.pop(0) if self.link_states else {
                "available": True, "state": "ready", "negotiation_phase": 0,
                "actual_rate": 921600, "rate": 921600, "album_rate_ready": True,
            }
            self.link_events.append(state["state"])
            return {"code": "ok", "data": state}
        return await super().call(action, params)

    async def capabilities(self):
        return NATIVE_REQUIRED | DEDICATED_REQUIRED

    async def status(self):
        state = await super().status()
        state.update(dedicated_album_supported=True, native_album_supported=True,
                     available=True, album_epoch=self.epoch, binary_album_batch_bytes=4096,
                     album_protocol_version=6, album_mode=dict(self.mode))
        return state

    async def upload(self, image_id, image, *, album_epoch=None):
        assert album_epoch == self.epoch
        return await super().upload(image_id, image)

    async def command(self, action, params):
        self.events.append((action, params["id"], self.active))
        if action.endswith(".start"):
            self.mode.update(session=params["id"], active=True)
        elif action.endswith(".frame"):
            self.mode["image_id"] = params["image_id"]
        elif action.endswith(".stop"):
            self.mode.update(active=False, image_id=0)
        else:
            raise AssertionError(action)
        return await self.status()

class TestAlbumTimeoutTransport(unittest.IsolatedAsyncioTestCase):
    async def test_busy_before_batch_acceptance_retries_same_offset(self):
        adapter = CommunityAdapter("http://127.0.0.1")
        busy = urllib.error.HTTPError("http://device", 503, "Busy", {}, __import__("io").BytesIO(b'{"code":"busy"}'))
        busy.g3_body = '{"code":"busy"}'
        receipt = msgpack.packb({"code":"ok","data":{"id":7,"total":1,"crc32":1,
            "offset":1,"album_epoch":11,"state":"ready"}}, use_bin_type=True)
        image = SimpleNamespace(data=b"x", crc32=1, width=1, height=1)
        with patch("daikin_g3.community.asyncio.to_thread",
                   new=AsyncMock(side_effect=[busy, receipt])) as request:
            result = await adapter.upload_album_batches(7, image, 11, 512)
        self.assertEqual(result["state"], "ready")
        self.assertEqual(request.await_count, 2)

    async def test_album_stopped_http_response_is_a_normal_exit(self):
        adapter = CommunityAdapter("http://127.0.0.1")
        error = urllib.error.HTTPError("http://device", 409, "Conflict", {}, None)
        error.g3_body = '{"code":"album_stopped"}'
        image = SimpleNamespace(data=b"x", crc32=1, width=1, height=1)
        with patch("daikin_g3.community.asyncio.to_thread",
                   new=AsyncMock(side_effect=error)):
            with self.assertRaises(AlbumExited):
                await adapter.upload_album_batches(7, image, 11, 512)


class TestDedicated(unittest.IsolatedAsyncioTestCase):
    async def test_first_image_waits_for_uart_negotiation(self):
        media = DedicatedMedia()
        media.link_states = [
            {"available": False, "state": "negotiating", "negotiation_phase": 2,
             "actual_rate": 115200, "album_rate_ready": False},
            {"available": True, "state": "ready", "negotiation_phase": 0,
             "actual_rate": 921600, "album_rate_ready": True},
        ]
        album = DedicatedAlbum(media)
        await album.enter()
        await album.prepare(photo("red"))
        self.assertEqual(media.link_events[:2], ["negotiating", "ready"])
        self.assertTrue(any(isinstance(event, tuple) and event[0] == "upload" for event in media.events))
        await album.close()

    async def test_ready_at_base_baud_is_not_enough_until_album_fallback_is_confirmed(self):
        media = DedicatedMedia()
        media.link_states = [
            {"available": True, "state": "ready", "negotiation_phase": 0,
             "actual_rate": 115200, "album_rate_ready": False},
            {"available": True, "state": "ready", "negotiation_phase": 0,
             "actual_rate": 115200, "album_rate_ready": True},
        ]
        album = DedicatedAlbum(media)
        await album.enter()
        self.assertEqual(media.link_events[:2], ["ready", "ready"])
        await album.close()

    async def test_each_image_waits_for_a_later_uart_renegotiation(self):
        media = DedicatedMedia()
        album = DedicatedAlbum(media)
        await album.enter()
        await album.prepare(photo("red"))
        await album.present(brightness=30, wake=True)
        media.link_states = [
            {"available": False, "state": "negotiating", "negotiation_phase": 1,
             "actual_rate": 115200, "album_rate_ready": False},
            {"available": True, "state": "ready", "negotiation_phase": 0,
             "actual_rate": 460800, "album_rate_ready": True},
        ]
        before = len(media.link_events)
        await album.prepare(photo("blue"))
        self.assertEqual(media.link_events[before:before+2], ["negotiating", "ready"])
        await album.close()

    async def test_dedicated_does_not_touch_ordinary_page(self):
        media = DedicatedMedia()
        media.page = 2
        album = await select_album_session(media)
        self.assertIsInstance(album, DedicatedAlbum)
        await album.enter()
        await album.prepare(photo("red"))
        await album.present(brightness=30, wake=True)
        old = album.current
        await album.prepare(photo("blue"))
        self.assertEqual(media.mode["image_id"], old)
        await album.present(brightness=30, wake=True)
        self.assertEqual(media.cancelled, [old])
        self.assertEqual(media.page, 2)
        self.assertNotIn("screen.page.set", media.events)
        await album.close()
        self.assertFalse(media.mode["active"])

    async def test_battery_timeout_is_detected_by_ownership_poll(self):
        media = DedicatedMedia()
        album = DedicatedAlbum(media)
        await album.enter()
        await album.prepare(photo("red"))
        await album.present(brightness=30, wake=True)
        current = album.current
        media.mode["active"] = False  # MCU publishes inactive after battery timeout.
        with self.assertRaises(AlbumExited):
            await album.check_ownership()
        await album.close()
        self.assertFalse(media.mode["active"])
        self.assertIn(current, media.cancelled)

    async def test_manual_exit_does_not_restart(self):
        media = DedicatedMedia()
        album = DedicatedAlbum(media)
        await album.enter()
        await album.prepare(photo("red"))
        media.mode["active"] = False
        with self.assertRaises(AlbumExited):
            await album.present(brightness=30, wake=True)
        await album.close()
        self.assertFalse(media.mode["active"])
        self.assertEqual(sum(isinstance(e, tuple) and e[0].endswith(".start")
                             for e in media.events), 1)
