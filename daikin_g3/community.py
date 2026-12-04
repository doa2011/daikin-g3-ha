import asyncio
import urllib.request
import urllib.parse
import urllib.error
import json
import struct
from .auth import auth_headers
from .protocol import encode_command, decode_object, decode_result, ProtocolError, CommandError, AlbumPreempted, AlbumExited

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class CommunityAdapter:
    def __init__(self, base_url, password=None, timeout=10):
        url = urllib.parse.urlsplit(base_url)
        if url.scheme not in ("http","https") or not url.hostname or url.username or url.password or url.path not in ("","/") or url.query or url.fragment:
            raise ValueError("expected device origin")
        self.base_url = base_url.rstrip("/")
        self.headers = auth_headers(password)
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def _request(self, path, body=None, *, content_type="application/msgpack", timeout=None):
        headers = {**self.headers, "Accept":"application/msgpack"}
        if body is not None:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers)
        try:
            response = self.opener.open(request, timeout=self.timeout if timeout is None else timeout)
        except urllib.error.HTTPError as exc:
            # Keep bounded response details for diagnostics. Never log request
            # headers or credentials, and never downgrade an HTTP error to
            # MessagePack. The exact JSON busy signal remains non-retryable.
            try:
                payload = exc.read(4097)
            except OSError:
                payload = b""
            headers = exc.headers
            content_type = headers.get_content_type() if headers else ""
            exc.g3_status = exc.code
            exc.g3_path = urllib.parse.urlsplit(exc.url).path
            exc.g3_content_type = content_type
            exc.g3_body = payload[:512].decode("utf-8", errors="replace")
            exc.g3_body_truncated = len(payload) > 512
            if content_type == "application/json" and len(payload) <= 4096:
                try:
                    error = json.loads(payload)
                except (ValueError, UnicodeDecodeError):
                    error = None
                if isinstance(error, dict) and error.get("code") == "busy":
                    raise CommandError("busy") from exc
            raise
        with response:
            if response.headers.get_content_type() != "application/msgpack":
                raise ProtocolError("unexpected response encoding")
            data = response.read(1048577)
            if len(data) > 1048576:
                raise ProtocolError("response too large")
            return data

    async def _get(self, path):
        try:
            return decode_object(await asyncio.to_thread(self._request, path))
        except urllib.error.HTTPError as exc:
            exc.g3_action = "GET " + path
            raise

    async def info(self):
        return await self._get("/api/v1/info")

    async def status(self):
        return await self._get("/api/v1/status")

    async def capabilities(self):
        # G3 firmware exposes capability discovery as the read-only
        # capabilities.get command. Do not use GET /api/v1/capabilities:
        # that route is not registered by the BRY88BBA15G HTTP server.
        result = await self.call("capabilities.get", {})
        data = result.get("data")
        if not isinstance(data, dict):
            raise ProtocolError("invalid capabilities response")
        actions = data.get("actions")
        if not isinstance(actions, list) or not all(isinstance(x, str) and x for x in actions):
            raise ProtocolError("unsupported actions format")
        return frozenset(actions)

    async def call(self, action, params):
        request_id, body = encode_command(action, params)
        try:
            result = await asyncio.to_thread(self._request, "/api/v1/command", body)
        except urllib.error.HTTPError as exc:
            exc.g3_action = action
            raise
        return decode_result(result, request_id)

    async def upload_jpeg(self, image_id, image):
        # Keep the same credential/redirect policy as regular commands.
        # The device streams this body in 512-byte blocks; no JPEG-sized
        # allocation on ESP32. An uncertain failure is not retried here.
        header = struct.pack("<IIIHH", image_id, len(image.data), image.crc32,
                             image.width, image.height)
        try:
            result = decode_object(await asyncio.to_thread(
                self._request, "/api/v1/screen/media/jpeg",
                header + image.data, content_type="application/octet-stream",
                timeout=max(self.timeout, 130)))
        except urllib.error.HTTPError as exc:
            exc.g3_action = "screen.media.jpeg"
            raise
        if not isinstance(result, dict) or result.get("code") != "ok":
            raise ProtocolError("binary JPEG upload rejected")
        data = result.get("data")
        if not isinstance(data, dict):
            raise ProtocolError("invalid binary JPEG receipt")
        return data

    async def upload_album_batches(self, image_id, image, epoch, batch_bytes):
        if type(epoch) is not int or not 0 < epoch <= 0xffffffff:
            raise ProtocolError("invalid album epoch")
        if type(batch_bytes) is not int or not 512 <= batch_bytes <= 4096 or batch_bytes % 512:
            raise ProtocolError("invalid binary batch limit")
        for offset in range(0, len(image.data), batch_bytes):
            chunk = image.data[offset:offset+batch_bytes]
            end = offset + len(chunk)
            header = struct.pack("<IIIHHII", image_id, len(image.data), image.crc32,
                                 image.width, image.height, offset, epoch)
            for attempt in range(8):
                try:
                    reply = decode_object(await asyncio.to_thread(
                        self._request, "/api/v1/screen/media/jpeg/batch",
                        header+chunk, content_type="application/octet-stream",
                        timeout=max(self.timeout, 45)))
                    break
                except urllib.error.HTTPError as exc:
                    exc.g3_action = "screen.media.jpeg.batch"
                    try:
                        error = json.loads(getattr(exc, "g3_body", ""))
                        code = error.get("code") if isinstance(error, dict) else None
                    except (ValueError, AttributeError):
                        code = None
                    if code == "album_preempted":
                        raise AlbumPreempted("album preempted by device") from exc
                    if code == "album_stopped":
                        raise AlbumExited("album exited by device battery timeout") from exc
                    # The ESP32 returns this exact code before consuming the
                    # HTTP body when the transport gate is held by baud
                    # negotiation or another short-lived owner. Retrying the
                    # same offset is safe because no batch bytes were accepted.
                    if code == "busy" and attempt < 7:
                        await asyncio.sleep(min(.1 * (attempt + 1), .8))
                        continue
                    raise
            receipt = reply.get("data")
            expected = "ready" if end == len(image.data) else "receiving"
            if (reply.get("code") != "ok" or not isinstance(receipt, dict) or
                    (receipt.get("id"), receipt.get("total"), receipt.get("crc32"),
                     receipt.get("offset"), receipt.get("album_epoch"),
                     receipt.get("state")) !=
                    (image_id, len(image.data), image.crc32, end, epoch, expected)):
                raise ProtocolError("binary batch integrity mismatch")
            # Each completed request releases the device HTTP server. Never
            # replay an uncertain batch or switch to the old protocol.
            await asyncio.sleep(0)
        return receipt
