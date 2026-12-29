#!/usr/bin/env python3
"""PhoneMirror sidecar bridge.

Wraps pymobiledevice3's CoreDevice services (iOS 17+; live video needs iOS 27+)
behind two localhost TCP channels so the PhoneMirror macOS app can drive an
iPhone without sharing an Apple ID:

  * cmd channel   — NDJSON request/response (plus server-pushed events)
  * video channel — binary frames: [4-byte BE length][1-byte type][payload]

The app spawns ``bridge.py --state-file <path>``; the bridge writes
``{"cmdPort", "videoPort", "token", "pid"}`` to the state file once its
sockets are bound. Both channels require a first frame/message carrying the
token before anything else is accepted.

Video frames (types on the video channel):
  0x00  key access unit     — payload: length-prefixed NALUs (4-byte BE len + NAL)
  0x01  delta access unit   — same layout
  0x02  config (JSON)       — {"hvcC", "vps", "sps", "pps" (base64), "width", "height"}
  0x03  info (JSON)         — periodic stats + display info
  0xFF  hello (JSON)        — client → server, first frame on the video channel

Commands on the cmd channel ({"id", "cmd", "args"} → {"id", "ok", "data"/"error"}):
  ping, list_devices, pair, ensure_ready, device_info,
  start_stream, stop_stream, status,
  tap, drag, button, type_text, key, touch,
  clipboard_set, clipboard_get, screenshot,
  record_start, record_stop (MP4/MOV via ScreenCaptureService; verify signature
  against the installed pymobiledevice3 before relying on it)

Design notes (verified against pymobiledevice3 11.78.1 source):
  * The device pushes RTP/HEVC to a UDP socket we bind BEFORE
    DisplayService.start_video_stream(); it reaps sessions that receive no
    RTCP receiver report, so an RR (+SDES) loop runs every second.
  * RTP gaps drop the whole access unit and fire a PLI; deltas are held
    until the next keyframe so the decoder never sees broken references.
  * Access units are emitted as length-prefixed NALUs (hvcC / ISO 14496-15
    sample format, lengthSizeMinusOne=3) paired with the hvcC config record —
    the same framing pymobiledevice3's web/VNC viewers use, which is the
    no-tearing path through VideoToolbox.
  * Touch via IndigoHIDService (normalized 0..1 coordinates, no media-stream
    auth gate). Multitouch + virtual keyboard via UniversalHIDServiceService
    (requires the video stream to be running — the app always streams).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import os
import platform
import secrets
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("phonemirror.bridge")

# ---------------------------------------------------------------------------
# pymobiledevice3 imports (all verified present in 11.78.1)
# ---------------------------------------------------------------------------
from pymobiledevice3 import usbmux as usbmuxd
from pymobiledevice3.exceptions import (
    DeviceNotFoundError,
    DeviceVersionNotSupportedError,
    NoDeviceConnectedError,
    UserspaceTunnelUnavailableError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote import native_tunnel, userspace_tunnel
from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
from pymobiledevice3.remote.core_device.display_service import (
    MEDIA_IN_USE_MESSAGE,
    DisplayService,
    is_media_in_use_error,
)
from pymobiledevice3.remote.core_device.hid_service import (
    ASCII_TO_HID,
    HID_BUTTON_STATE_DOWN,
    HID_BUTTON_STATE_UP,
    KEY_BACKSPACE,
    KEY_DOWN,
    KEY_ENTER,
    KEY_ESC,
    KEY_LEFT,
    KEY_LEFT_SHIFT,
    KEY_RIGHT,
    KEY_TAB,
    KEY_UP,
    IndigoHIDService,
    TouchscreenContact,
    UniversalHIDServiceService,
)
from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService
from pymobiledevice3.remote.core_device.rtp import (
    extend_sequence,
    rtcp_pli,
    rtcp_receiver_report,
    rtcp_sdes,
)
from pymobiledevice3.remote.core_device.screen_capture_service import ScreenCaptureService
from pymobiledevice3.remote.core_device.screen_stream import (
    depacketize_hevc,
    hevc_decoder_configuration_record,
    is_key_nal,
    open_media_receiver,
)
from pymobiledevice3.services.mobile_image_mounter import (
    MobileImageMounterService,
    auto_mount,
)

BRIDGE_VERSION = "0.1.0"

# Named iOS hardware buttons → (usage_page, usage_code, hold_seconds).
# Copied from pymobiledevice3's core_device CLI (Consumer page 0x0C).
NAMED_BUTTONS: dict[str, tuple[int, int, float]] = {
    "home": (0x0C, 0x40, 0.05),
    "lock": (0x0C, 0x30, 0.05),
    "volume-up": (0x0C, 0xE9, 0.05),
    "volume-down": (0x0C, 0xEA, 0.05),
    "mute": (0x0C, 0xE2, 0.05),
    "siri": (0x0C, 0xCF, 1.0),
}

# Named keys for the virtual-keyboard HID surface.
NAMED_KEYS: dict[str, int] = {
    "backspace": KEY_BACKSPACE,
    "enter": KEY_ENTER,
    "escape": KEY_ESC,
    "tab": KEY_TAB,
    "left": KEY_LEFT,
    "right": KEY_RIGHT,
    "up": KEY_UP,
    "down": KEY_DOWN,
}

# Video-channel frame types.
FRAME_KEY_AU = 0x00
FRAME_DELTA_AU = 0x01
FRAME_CONFIG = 0x02
FRAME_INFO = 0x03
FRAME_HELLO = 0xFF

# RTCP / stream tuning (mirrors pymobiledevice3's ScreenStreamServer defaults).
RTCP_INTERVAL_SECONDS = 1.0
PLI_MIN_INTERVAL_SECONDS = 0.5
INFO_INTERVAL_SECONDS = 2.0

# HEVC NAL types we cache for the decoder-configuration record.
HEVC_NAL_VPS = 32
HEVC_NAL_SPS = 33
HEVC_NAL_PPS = 34


class BridgeError(Exception):
    """Command-level error with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _sps_dimensions(sps_nal: bytes) -> Optional[tuple[int, int]]:
    """(width, height) from an SPS NAL via the package's SPS parser."""
    try:
        from pymobiledevice3.remote.core_device.hevc_rps import (
            parse_sps,
            remove_emulation_prevention,
        )

        sps_rbsp = remove_emulation_prevention(sps_nal[2:])
        state = parse_sps(sps_rbsp)
        width = int(state.pic_width_in_luma_samples)
        height = int(state.pic_height_in_luma_samples)
        if width > 0 and height > 0:
            return width, height
    except Exception as exc:  # noqa: BLE001 — diagnostics only, never fatal
        logger.debug("SPS parse failed: %s", exc)
    return None


def _display_size(display: dict[str, Any]) -> Optional[tuple[int, int]]:
    """Best-effort (width, height) from a DeviceInfoService display entry."""
    mode = display.get("currentMode") or {}
    size = mode.get("size")
    if isinstance(size, dict):
        w, h = size.get("width"), size.get("height")
        if isinstance(w, (int, float)) and isinstance(h, (int, float)):
            return int(w), int(h)
    if isinstance(size, (list, tuple)) and len(size) == 2:
        return int(size[0]), int(size[1])
    return None


def _rtp_payload(packet: bytes) -> Optional[bytes]:
    """RTP payload past header/extension, or None for RTCP / short packets."""
    if len(packet) < 12:
        return None
    if 64 <= packet[1] & 0x7F <= 95:  # RTCP
        return None
    header_len = 12 + (packet[0] & 0x0F) * 4
    if packet[0] & 0x10:  # header extension
        ext_words = int.from_bytes(packet[header_len + 2 : header_len + 4], "big")
        header_len += 4 + ext_words * 4
    return packet[header_len:]


# ---------------------------------------------------------------------------
# Video stream session
# ---------------------------------------------------------------------------
class StreamSession:
    """Owns one DisplayService video stream: UDP receiver, depacketizer, RTCP."""

    def __init__(self, bridge: "Bridge", display_id: Optional[int]):
        self._bridge = bridge
        self._display_id = display_id
        self._rsd = bridge.rsd
        self._sender_ip = bridge.rsd.service.address[0]  # device IPv6 over the tunnel

        self._service: Optional[DisplayService] = None
        self._transport: Any = None
        self._recv_task: Optional[asyncio.Task[None]] = None
        self._rtcp_task: Optional[asyncio.Task[None]] = None
        self._info_task: Optional[asyncio.Task[None]] = None

        # RTCP feedback bookkeeping (device perspective: LocalSSRC = device's,
        # RemoteSSRC = ours; in an RR the sender SSRC is ours).
        self._rtcp_dest: Optional[tuple[str, int]] = None
        self._our_ssrc = 0
        self._device_ssrc = 0
        self._highest_seq = 0
        self._packets_received = 0

        # Depacketizer state.
        self._fu_buffer = bytearray()
        self._current_au: list[bytes] = []
        self._au_is_key = False
        self._au_corrupt = False
        self._last_seq: Optional[int] = None
        self._needs_key = False

        # Parameter sets + last-sent config.
        self._vps: Optional[bytes] = None
        self._sps: Optional[bytes] = None
        self._pps: Optional[bytes] = None
        self._sent_paramsets: Optional[tuple[bytes, bytes, bytes]] = None
        self._dimensions: Optional[tuple[int, int]] = None

        # Stats.
        self._aus_sent = 0
        self._aus_dropped = 0
        self._fps_window_start = time.monotonic()
        self._fps_window_count = 0
        self._last_pli_t = 0.0
        self.started_at = time.monotonic()

        self.width: Optional[int] = None
        self.height: Optional[int] = None
        self.display_id: Optional[int] = None
        self.rotation: int = 0

    # ----- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        rsd = self._rsd
        service = DisplayService(rsd)
        await service.connect()
        self._service = service

        # Resolve the display to stream (None → built-in display in use).
        if self._display_id is None:
            async with DeviceInfoService(rsd) as info:
                display = select_display(await info.get_display_info())
            self.display_id = int(display["displayId"])
            size = _display_size(display)
            if size:
                self.width, self.height = size
        else:
            self.display_id = self._display_id

        transport, receiver_ip = open_media_receiver(self._service, (8 * 1024 * 1024, 4 * 1024 * 1024))
        self._transport = transport
        client_session_id = uuid.uuid4()
        try:
            answer = await self._service.start_video_stream(
                receiver_ip=receiver_ip,
                receiver_port=transport.port,
                sender_ip=self._sender_ip,
                display_id=self.display_id,
                client_session_id=client_session_id,
            )
        except DeviceVersionNotSupportedError as exc:
            await self._fail_start(service)
            raise BridgeError("ios_too_old", str(exc)) from exc
        except Exception as exc:
            await self._fail_start(service)
            if is_media_in_use_error(exc):
                raise BridgeError("media_in_use", MEDIA_IN_USE_MESSAGE) from exc
            raise BridgeError("stream_start_failed", f"{type(exc).__name__}: {exc}") from exc

        stream_cfg = answer.get("connection", {}).get("streamConfig", {})
        source_port = int(stream_cfg.get("SourcePort", 0) or 0)
        self._our_ssrc = int(stream_cfg.get("RemoteSSRC", 0) or 0)
        self._device_ssrc = int(stream_cfg.get("LocalSSRC", 0) or 0)
        if source_port and self._our_ssrc and self._device_ssrc:
            self._rtcp_dest = (self._sender_ip, source_port)
        else:
            logger.warning(
                "RTCP feedback disabled (streamConfig missing fields: SourcePort=%s LocalSSRC=%s RemoteSSRC=%s)",
                stream_cfg.get("SourcePort"),
                stream_cfg.get("LocalSSRC"),
                stream_cfg.get("RemoteSSRC"),
            )

        self._recv_task = asyncio.create_task(self._recv_loop(), name="stream-recv")
        if self._rtcp_dest:
            self._rtcp_task = asyncio.create_task(self._rtcp_loop(), name="stream-rtcp")
        self._info_task = asyncio.create_task(self._info_loop(), name="stream-info")
        logger.info(
            "video stream started: display=%s %sx%s rtcp=%s",
            self.display_id,
            self.width,
            self.height,
            self._rtcp_dest,
        )

    async def _fail_start(self, service: DisplayService) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        with contextlib.suppress(Exception):
            await service.close()
        self._service = None

    async def stop(self) -> None:
        tasks = [self._info_task, self._rtcp_task, self._recv_task]
        self._info_task = self._rtcp_task = self._recv_task = None
        for task in tasks:
            if task:
                task.cancel()
        for task in tasks:
            if task:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

        if self._service is not None:
            # Teardown so the device releases the session (and stops showing
            # its "observed remotely" indicator).
            with contextlib.suppress(Exception):
                await self._service.stop_media_stream(stop_all=True)
            with contextlib.suppress(Exception):
                await self._service.close()
            self._service = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        # The universal-HID auth gate dies with the media stream.
        self._bridge.reset_hid_caches()

    # ----- receive loop -------------------------------------------------------
    async def _recv_loop(self) -> None:
        transport = self._transport
        if transport is None:
            return
        while True:
            try:
                data = await transport.recv(65535)
            except (OSError, asyncio.CancelledError):
                return
            except Exception:
                logger.exception("recv loop crashed")
                return

            payload = _rtp_payload(data)
            if payload is None:
                # RTCP from the device (sender reports) — liveness signal only.
                continue
            marker = (data[1] >> 7) & 1
            seq = int.from_bytes(data[2:4], "big")

            self._packets_received += 1
            self._highest_seq = extend_sequence(self._highest_seq, seq)

            # Gap / reorder → the in-flight NAL can't be reassembled and every
            # delta referencing the lost slice is corrupt: drop the whole AU.
            if self._last_seq is not None and seq != ((self._last_seq + 1) & 0xFFFF):
                self._fu_buffer.clear()
                self._au_corrupt = True
                self._aus_dropped += 1
            if self._last_seq is None or ((seq - self._last_seq) & 0xFFFF) < 0x8000:
                self._last_seq = seq

            nals: list[bytes] = []
            depacketize_hevc(payload, self._fu_buffer, nals)
            for nal in nals:
                if not nal:
                    continue
                nal_type = (nal[0] >> 1) & 0x3F
                if nal_type == HEVC_NAL_VPS:
                    self._vps = nal
                elif nal_type == HEVC_NAL_SPS:
                    self._sps = nal
                    dims = _sps_dimensions(nal)
                    if dims:
                        self._dimensions = dims
                elif nal_type == HEVC_NAL_PPS:
                    self._pps = nal
                if is_key_nal(nal_type):
                    self._au_is_key = True
                self._current_au.append(nal)

            if marker:
                await self._flush_au()

    async def _flush_au(self) -> None:
        nals = self._current_au
        self._current_au = []
        is_key = self._au_is_key
        corrupt = self._au_corrupt
        self._au_is_key = False
        self._au_corrupt = False

        if not nals:
            return
        if corrupt:
            # Ask the encoder for a fresh IDR; hold deltas until it lands so
            # the decoder never references slices we never delivered.
            self._needs_key = True
            self._maybe_send_pli()
            return

        if is_key:
            # Parameter sets may have changed (resolution switch, fold/unfold):
            # re-emit the config whenever they differ from what we last sent.
            if self._vps and self._sps and self._pps:
                paramsets = (self._vps, self._sps, self._pps)
                if paramsets != self._sent_paramsets:
                    self._sent_paramsets = paramsets
                    await self._send_config()
            self._needs_key = False

        if self._needs_key and not is_key:
            return

        au_data = b"".join(len(nal).to_bytes(4, "big") + nal for nal in nals)
        frame_type = FRAME_KEY_AU if is_key else FRAME_DELTA_AU
        await self._bridge.send_video_frame(frame_type, au_data)
        self._aus_sent += 1
        self._fps_window_count += 1

    def _maybe_send_pli(self) -> None:
        now = time.monotonic()
        if now - self._last_pli_t < PLI_MIN_INTERVAL_SECONDS:
            return
        if self._rtcp_dest is None or not (self._our_ssrc and self._device_ssrc):
            return
        self._last_pli_t = now
        asyncio.create_task(self._send_pli())

    async def _send_pli(self) -> None:
        transport = self._transport
        if transport is None or self._rtcp_dest is None:
            return
        try:
            await transport.sendto(rtcp_pli(self._our_ssrc, self._device_ssrc), *self._rtcp_dest)
            logger.debug("sent RTCP PLI (requested fresh keyframe)")
        except OSError as exc:
            logger.debug("PLI send failed: %s", exc)

    async def _send_config(self) -> None:
        if not (self._vps and self._sps and self._pps):
            return
        hvcc = hevc_decoder_configuration_record(self._vps, self._sps, self._pps)
        width, height = self._dimensions or (self.width or 0, self.height or 0)
        self.width, self.height = width, height
        config = {
            "hvcC": _b64(hvcc),
            "vps": _b64(self._vps),
            "sps": _b64(self._sps),
            "pps": _b64(self._pps),
            "width": width,
            "height": height,
            "nalUnitHeaderLength": 4,
        }
        await self._bridge.send_video_frame(FRAME_CONFIG, json.dumps(config).encode("utf-8"))

    async def _rtcp_loop(self) -> None:
        """Receiver Report every second (compound with SDES, like Xcode's mirror).

        Without this the device reaps the session once its RTCP timeout fires.
        """
        transport = self._transport
        if transport is None:
            return
        while True:
            try:
                await asyncio.sleep(RTCP_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                return
            if self._rtcp_dest is None or self._packets_received == 0:
                continue
            packet = rtcp_receiver_report(self._our_ssrc, self._device_ssrc, self._highest_seq)
            packet += rtcp_sdes(self._our_ssrc)
            try:
                await transport.sendto(packet, *self._rtcp_dest)
            except OSError as exc:
                logger.debug("RTCP send failed; socket torn down: %s", exc)
                return

    async def _info_loop(self) -> None:
        """Periodic stats/info frames so the app can show fps + resolution."""
        last_fps = 0.0
        while True:
            try:
                await asyncio.sleep(INFO_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                return
            now = time.monotonic()
            elapsed = now - self._fps_window_start
            if elapsed >= 1.0:
                last_fps = self._fps_window_count / elapsed
                self._fps_window_start = now
                self._fps_window_count = 0
            info = {
                "type": "stats",
                "streaming": True,
                "fps": round(last_fps, 1),
                "aus_sent": self._aus_sent,
                "aus_dropped": self._aus_dropped,
                "packets": self._packets_received,
                "width": self.width,
                "height": self.height,
                "display_id": self.display_id,
                "rotation": self.rotation,
                "uptime": round(now - self.started_at, 1),
            }
            await self._bridge.send_video_frame(FRAME_INFO, json.dumps(info).encode("utf-8"))

    @property
    def running(self) -> bool:
        return self._service is not None

    def current_fps(self) -> float:
        elapsed = time.monotonic() - self._fps_window_start
        if elapsed < 1.0:
            return 0.0
        return self._fps_window_count / elapsed


# ---------------------------------------------------------------------------
# Bridge
# ---------------------------------------------------------------------------
class Bridge:
    def __init__(self, state_file: Path, udid: Optional[str] = None):
        self.state_file = state_file
        self.default_udid = udid
        self.token = secrets.token_hex(16)

        self.cmd_server: Optional[asyncio.Server] = None
        self.video_server: Optional[asyncio.Server] = None
        self.cmd_writer: Optional[asyncio.StreamWriter] = None
        self.video_writer: Optional[asyncio.StreamWriter] = None
        self._video_write_lock = asyncio.Lock()

        self.rsd: Any = None  # RemoteServiceDiscoveryService
        self.lockdown: Any = None
        self.udid: Optional[str] = None
        self.ios_version: Optional[str] = None
        self.device_name: Optional[str] = None
        self.stream: Optional[StreamSession] = None
        self._stream_lock = asyncio.Lock()
        self._recording_path: Optional[Path] = None


        # Universal-HID caches (reset when the stream restarts — the device
        # re-publishes HID surfaces under fresh IDs after each media stream).
        self._uhs: Optional[UniversalHIDServiceService] = None
        self._kb_service_id: Optional[int] = None

        self._handlers: dict[str, Any] = {
            "ping": self.cmd_ping,
            "list_devices": self.cmd_list_devices,
            "pair": self.cmd_pair,
            "ensure_ready": self.cmd_ensure_ready,
            "device_info": self.cmd_device_info,
            "start_stream": self.cmd_start_stream,
            "stop_stream": self.cmd_stop_stream,
            "status": self.cmd_status,
            "tap": self.cmd_tap,
            "drag": self.cmd_drag,
            "button": self.cmd_button,
            "type_text": self.cmd_type_text,
            "key": self.cmd_key,
            "touch": self.cmd_touch,
            "clipboard_set": self.cmd_clipboard_set,
            "clipboard_get": self.cmd_clipboard_get,
            "screenshot": self.cmd_screenshot,
            "record_start": self.cmd_record_start,
            "record_stop": self.cmd_record_stop,
        }

    # ----- sockets -------------------------------------------------------------
    async def serve(self) -> None:
        self.cmd_server = await asyncio.start_server(self._handle_cmd_client, host="127.0.0.1", port=0)
        self.video_server = await asyncio.start_server(self._handle_video_client, host="127.0.0.1", port=0)
        cmd_port = self.cmd_server.sockets[0].getsockname()[1]
        video_port = self.video_server.sockets[0].getsockname()[1]
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "cmdPort": cmd_port,
                    "videoPort": video_port,
                    "token": self.token,
                    "pid": os.getpid(),
                    "version": BRIDGE_VERSION,
                }
            )
        )
        logger.info("bridge listening: cmd=%d video=%d (state file %s)", cmd_port, video_port, self.state_file)

    async def _handle_cmd_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # One command client at a time: a new connection replaces the old one.
        if self.cmd_writer is not None and self.cmd_writer is not writer:
            with contextlib.suppress(Exception):
                self.cmd_writer.close()
        self.cmd_writer = writer
        peer = writer.get_extra_info("peername")
        logger.info("cmd client connected: %s", peer)
        try:
            hello = await reader.readline()
            if not hello:
                return
            try:
                hello_obj = json.loads(hello)
            except json.JSONDecodeError:
                return
            if hello_obj.get("hello") != self.token:
                logger.warning("cmd client failed token check from %s", peer)
                return
            await self._write_cmd(
                {"ok": True, "data": {"hello": "phonemirror-bridge", "version": BRIDGE_VERSION}}
            )
            async for line in reader:
                if not line.strip():
                    continue
                try:
                    request = json.loads(line)
                except json.JSONDecodeError:
                    continue
                asyncio.create_task(self._dispatch(request, writer))
            logger.info("cmd client disconnected: %s", peer)
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        finally:
            if self.cmd_writer is writer:
                self.cmd_writer = None
            with contextlib.suppress(Exception):
                writer.close()

    async def _handle_video_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.video_writer is not None and self.video_writer is not writer:
            with contextlib.suppress(Exception):
                self.video_writer.close()
        self.video_writer = writer
        peer = writer.get_extra_info("peername")
        logger.info("video client connected: %s", peer)
        try:
            # First frame: hello [len][0xFF][JSON {"token": ...}].
            header = await reader.readexactly(5)
            length = int.from_bytes(header[:4], "big")
            if header[4] != FRAME_HELLO or not (0 < length < 4096):
                logger.warning("video client sent bad hello from %s", peer)
                return
            payload = await reader.readexactly(length)
            try:
                token_obj = json.loads(payload)
            except json.JSONDecodeError:
                return
            if token_obj.get("token") != self.token:
                logger.warning("video client failed token check from %s", peer)
                return
            # Re-send config + info so a (re)connecting client can sync at once.
            if self.stream is not None and self.stream.running:
                await self.stream._send_config()
                await self._send_info_now()
            # Drain whatever the client sends (nothing expected) until EOF.
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            if self.video_writer is writer:
                self.video_writer = None
            with contextlib.suppress(Exception):
                writer.close()

    async def _send_info_now(self) -> None:
        stream = self.stream
        if stream is None or not stream.running:
            return
        info = {
            "type": "stats",
            "streaming": True,
            "fps": round(stream.current_fps(), 1),
            "aus_sent": stream._aus_sent,
            "aus_dropped": stream._aus_dropped,
            "packets": stream._packets_received,
            "width": stream.width,
            "height": stream.height,
            "display_id": stream.display_id,
            "rotation": stream.rotation,
            "uptime": round(time.monotonic() - stream.started_at, 1),
        }
        await self.send_video_frame(FRAME_INFO, json.dumps(info).encode("utf-8"))

    async def send_video_frame(self, frame_type: int, payload: bytes) -> None:
        writer = self.video_writer
        if writer is None:
            return
        frame = len(payload).to_bytes(4, "big") + bytes([frame_type]) + payload
        async with self._video_write_lock:
            try:
                writer.write(frame)
                await writer.drain()
            except (ConnectionResetError, BrokenPipeError, OSError):
                logger.debug("video client write failed; detaching")
                self.video_writer = None

    async def _write_cmd(self, obj: dict[str, Any]) -> None:
        writer = self.cmd_writer
        if writer is None:
            return
        try:
            writer.write((json.dumps(obj, default=str) + "\n").encode("utf-8"))
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass

    def send_event(self, event: str, **fields: Any) -> None:
        asyncio.create_task(self._write_cmd({"event": event, **fields}))

    async def _dispatch(self, request: dict[str, Any], writer: asyncio.StreamWriter) -> None:
        request_id = request.get("id")
        cmd = request.get("cmd")
        args = request.get("args") or {}
        handler = self._handlers.get(cmd) if isinstance(cmd, str) else None
        if handler is None:
            await self._respond(
                writer, request_id, ok=False, error=f"unknown command: {cmd}", code="unknown_command"
            )
            return
        try:
            data = await handler(args)
        except BridgeError as exc:
            await self._respond(writer, request_id, ok=False, error=exc.message, code=exc.code)
        except NoDeviceConnectedError:
            await self._respond(writer, request_id, ok=False, error="no iPhone connected", code="no_device")
        except DeviceNotFoundError as exc:
            await self._respond(writer, request_id, ok=False, error=f"device not found: {exc}", code="no_device")
        except DeviceVersionNotSupportedError as exc:
            await self._respond(writer, request_id, ok=False, error=str(exc), code="ios_too_old")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — surface everything to the app
            logger.exception("command %s failed", cmd)
            await self._respond(
                writer, request_id, ok=False, error=f"{type(exc).__name__}: {exc}", code="error"
            )
        else:
            await self._respond(writer, request_id, ok=True, data=data)

    async def _respond(
        self,
        writer: asyncio.StreamWriter,
        request_id: Any,
        *,
        ok: bool,
        data: Any = None,
        error: Optional[str] = None,
        code: Optional[str] = None,
    ) -> None:
        if writer is not self.cmd_writer:
            return  # client replaced/disconnected mid-command
        response: dict[str, Any] = {"id": request_id, "ok": ok}
        if ok:
            response["data"] = data if data is not None else {}
        else:
            response["error"] = error
            if code:
                response["code"] = code
        await self._write_cmd(response)

    # ----- device management ----------------------------------------------------
    async def _require_rsd(self) -> Any:
        if self.rsd is None:
            raise BridgeError("not_ready", "call ensure_ready first")
        return self.rsd

    async def cmd_ping(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"pong": True, "version": BRIDGE_VERSION, "python": platform.python_version()}

    async def cmd_list_devices(self, args: dict[str, Any]) -> dict[str, Any]:
        devices = await usbmuxd.select_devices_by_connection_type(connection_type="USB")
        out: list[dict[str, Any]] = []
        for device in devices:
            entry: dict[str, Any] = {"udid": device.serial, "paired": False}
            try:
                lockdown = await create_using_usbmux(serial=device.serial, autopair=False)
                try:
                    values = getattr(lockdown, "values", {}) or {}
                    entry["name"] = values.get("DeviceName")
                    entry["version"] = values.get("ProductVersion")
                    entry["type"] = values.get("ProductType")
                    entry["paired"] = bool(getattr(lockdown, "paired", False))
                finally:
                    with contextlib.suppress(Exception):
                        await lockdown.close()
            except Exception:  # noqa: BLE001 — listing must never fail on one device
                logger.debug("could not read values for %s", device.serial, exc_info=True)
            out.append(entry)
        return {"devices": out}

    async def cmd_pair(self, args: dict[str, Any]) -> dict[str, Any]:
        udid = args.get("udid") or self.default_udid
        try:
            lockdown = await create_using_usbmux(serial=udid, autopair=True)
        except Exception as exc:  # noqa: BLE001 — pairing errors are varied
            raise BridgeError(
                "not_paired",
                f"pairing failed ({type(exc).__name__}: {exc}). "
                "Unlock the iPhone, tap 'Trust' on the trust dialog, and retry.",
            ) from exc
        values = getattr(lockdown, "values", {}) or {}
        self.udid = lockdown.identifier
        self.ios_version = values.get("ProductVersion")
        self.device_name = values.get("DeviceName")
        self.lockdown = lockdown
        return {"udid": self.udid, "name": self.device_name, "version": self.ios_version}

    async def cmd_ensure_ready(self, args: dict[str, Any]) -> dict[str, Any]:
        """Pair (if needed), check Developer Mode, mount DDI, establish tunnel."""
        udid = args.get("udid") or self.default_udid
        # 1. Lockdown + pairing (blocks for the Trust dialog on first pairing).
        try:
            lockdown = await create_using_usbmux(serial=udid, autopair=True)
        except Exception as exc:  # noqa: BLE001
            raise BridgeError(
                "not_paired",
                f"cannot reach device ({type(exc).__name__}: {exc}). "
                "Connect the iPhone over USB, unlock it, and tap 'Trust'.",
            ) from exc
        values = getattr(lockdown, "values", {}) or {}
        self.udid = lockdown.identifier
        self.ios_version = values.get("ProductVersion")
        self.device_name = values.get("DeviceName")
        self.lockdown = lockdown

        # 2. Developer Mode status.
        developer_mode: Any = None
        try:
            async with MobileImageMounterService(lockdown=lockdown) as mounter:
                developer_mode = await mounter.query_developer_mode_status()
        except Exception as exc:  # noqa: BLE001
            logger.warning("developer-mode query failed: %s", exc)

        # 3. RSD tunnel (no root: userspace PyTCP stack; native remoted fallback
        #    for iOS 17.0-17.3 which lacks CoreDeviceProxy).
        try:
            self.rsd = await userspace_tunnel.establish_userspace_rsd(serial=self.udid)
        except UserspaceTunnelUnavailableError:
            self.rsd = await native_tunnel.establish_native_rsd(serial=self.udid)
        except Exception as exc:  # noqa: BLE001
            if self.rsd is not None:
                with contextlib.suppress(Exception):
                    await self.rsd.close()
                self.rsd = None
            raise BridgeError("tunnel_failed", f"{type(exc).__name__}: {exc}") from exc

        # 4. Developer Disk Image (core-device services always need it mounted).
        ddi: Any = None
        try:
            await auto_mount(self.rsd, replace=False)
            ddi = "mounted"
        except Exception as exc:  # noqa: BLE001
            logger.debug("auto_mount via RSD failed: %s", exc, exc_info=True)
            try:
                await auto_mount(lockdown, replace=False)
                ddi = "mounted (via lockdown)"
            except Exception as exc2:  # noqa: BLE001
                ddi = f"failed: {type(exc2).__name__}: {exc2}"
                logger.warning("DDI auto-mount failed (%s / %s)", exc, exc2)

        return {
            "udid": self.udid,
            "name": self.device_name,
            "ios_version": self.ios_version,
            "developer_mode": developer_mode,
            "ddi": ddi,
        }

    async def cmd_device_info(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.lockdown is None:
            raise BridgeError("not_ready", "call ensure_ready first")
        values = getattr(self.lockdown, "values", {}) or {}
        return {
            "udid": self.udid,
            "name": self.device_name,
            "ios_version": self.ios_version,
            "value_keys": sorted(str(k) for k in values.keys())[:60],
        }

    # ----- stream lifecycle -------------------------------------------------------
    async def cmd_start_stream(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._require_rsd()
        display_id = args.get("display_id")
        async with self._stream_lock:
            if self.stream is not None:
                await self.stream.stop()
                self.stream = None
            session = StreamSession(self, int(display_id) if display_id is not None else None)
            self.stream = session
            try:
                await session.start()
            except Exception:
                self.stream = None
                raise
        self.send_event("stream_started", display_id=session.display_id)
        return {
            "display_id": session.display_id,
            "width": session.width,
            "height": session.height,
        }

    async def cmd_stop_stream(self, args: dict[str, Any]) -> dict[str, Any]:
        async with self._stream_lock:
            if self.stream is not None:
                await self.stream.stop()
                self.stream = None
        return {"stopped": True}

    async def cmd_status(self, args: dict[str, Any]) -> dict[str, Any]:
        stream = self.stream
        running = stream is not None and stream.running
        return {
            "ready": self.rsd is not None,
            "udid": self.udid,
            "ios_version": self.ios_version,
            "device_name": self.device_name,
            "streaming": bool(running),
            "fps": round(stream.current_fps(), 1) if running else 0.0,
            "aus_sent": stream._aus_sent if running else 0,
            "aus_dropped": stream._aus_dropped if running else 0,
            "width": stream.width if running else None,
            "height": stream.height if running else None,
            "display_id": stream.display_id if running else None,
        }

    # ----- screen recording (MP4 via ScreenCaptureService) ---------------------------
    async def cmd_record_start(self, args: dict[str, Any]) -> dict[str, Any]:
        """Start an MP4 recording of the active display.

        Uses pymobiledevice3's ScreenCaptureService record endpoint (iOS 17+),
        which writes .mov/.mp4 on the device; returns the file's local path via
        the mounter once recording stops. Unlike the video channel this needs no
        RTCP and works when the app is not streaming.
        """
        rsd = await self._require_rsd()
        out_dir = Path(args.get("out_dir") or (Path.home() / "Movies" / "PhoneMirror"))
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_path = out_dir / f"phonemirror-{stamp}.mp4"
        # NOTE: the exact signature/return of the record endpoint differs across
        # pymobiledevice3 releases; verify against the installed version before
        # trusting this. Real playback is verified in M1, not here.
        async with ScreenCaptureService(rsd) as capture:
            unique_id = await capture.active_display_unique_id()
            await capture.start_recording(unique_id, str(out_path))
        self._recording_path = out_path
        return {"path": str(out_path), "started": True}

    async def cmd_record_stop(self, args: dict[str, Any]) -> dict[str, Any]:
        rsd = await self._require_rsd()
        path = getattr(self, "_recording_path", None)
        if path is None:
            raise BridgeError("not_recording", "no recording is active")
        async with ScreenCaptureService(rsd) as capture:
            await capture.stop_recording()
        self._recording_path = None
        return {"path": str(path), "stopped": True}

    # ----- HID input ----------------------------------------------------------------
    async def cmd_tap(self, args: dict[str, Any]) -> dict[str, Any]:
        rsd = await self._require_rsd()
        x = float(args["x"])
        y = float(args["y"])
        hold = float(args.get("hold", 0.05))
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise BridgeError("bad_args", f"coordinates must be 0..1, got ({x}, {y})")
        async with IndigoHIDService(rsd) as hid:
            await hid.tap(x, y, hold=hold)
        return {"tapped": [x, y]}

    async def cmd_drag(self, args: dict[str, Any]) -> dict[str, Any]:
        rsd = await self._require_rsd()
        x1, y1 = float(args["x1"]), float(args["y1"])
        x2, y2 = float(args["x2"]), float(args["y2"])
        steps = int(args.get("steps", 20))
        duration = float(args.get("duration", 0.3))
        for name, value in (("x1", x1), ("y1", y1), ("x2", x2), ("y2", y2)):
            if not (0.0 <= value <= 1.0):
                raise BridgeError("bad_args", f"{name} must be 0..1, got {value}")
        async with IndigoHIDService(rsd) as hid:
            await hid.drag(x1, y1, x2, y2, steps=steps, duration=duration)
        return {"dragged": [x1, y1, x2, y2]}

    async def cmd_button(self, args: dict[str, Any]) -> dict[str, Any]:
        rsd = await self._require_rsd()
        name = str(args.get("name", "home"))
        state = str(args.get("state", "press"))
        if name not in NAMED_BUTTONS:
            raise BridgeError("bad_args", f"unknown button: {name} (have: {sorted(NAMED_BUTTONS)})")
        page, code, hold = NAMED_BUTTONS[name]
        async with IndigoHIDService(rsd) as hid:
            if state == "press":
                await hid.send_button(page, code, HID_BUTTON_STATE_DOWN)
                await asyncio.sleep(hold)
                await hid.send_button(page, code, HID_BUTTON_STATE_UP)
            elif state == "down":
                await hid.send_button(page, code, HID_BUTTON_STATE_DOWN)
            elif state == "up":
                await hid.send_button(page, code, HID_BUTTON_STATE_UP)
            else:
                raise BridgeError("bad_args", f"unknown state: {state} (press|down|up)")
        return {"button": name, "state": state}

    async def cmd_type_text(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._require_rsd()
        text = str(args.get("text", ""))
        char_delay = float(args.get("char_delay", 0.04))
        inter_delay = float(args.get("inter_delay", 0.02))
        uhs = await self._open_uhs()
        kb_id = await self._ensure_keyboard(uhs)
        unsupported = [ch for ch in text if ch not in ASCII_TO_HID]
        if unsupported:
            raise BridgeError(
                "unsupported_char",
                f"virtual keyboard covers printable ASCII only; unsupported: {''.join(unsupported)!r}",
            )
        for ch in text:
            usage, needs_shift = ASCII_TO_HID[ch]
            if needs_shift:
                # iOS can drop a Shift that arrives with the character key;
                # establish the modifier in an earlier report first.
                await uhs.send_keyboard(kb_id, (KEY_LEFT_SHIFT,))
                await asyncio.sleep(char_delay)
            usages = (KEY_LEFT_SHIFT, usage) if needs_shift else (usage,)
            await uhs.send_keyboard(kb_id, usages)
            await asyncio.sleep(char_delay)
            await uhs.send_keyboard(kb_id, ())
            await asyncio.sleep(inter_delay)
        return {"typed": len(text)}

    async def cmd_key(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._require_rsd()
        name = str(args.get("name", ""))
        if name not in NAMED_KEYS:
            raise BridgeError("bad_args", f"unknown key: {name} (have: {sorted(NAMED_KEYS)})")
        count = max(1, int(args.get("count", 1)))
        uhs = await self._open_uhs()
        kb_id = await self._ensure_keyboard(uhs)
        for _ in range(count):
            await uhs.send_keyboard(kb_id, (NAMED_KEYS[name],))
            await asyncio.sleep(0.04)
            await uhs.send_keyboard(kb_id, ())
            await asyncio.sleep(0.02)
        return {"key": name, "count": count}

    async def cmd_touch(self, args: dict[str, Any]) -> dict[str, Any]:
        """Raw multitouch via universal HID. Coordinates normalized 0..1.

        contacts: [{"x": 0..1, "y": 0..1, "identity": 0-4, "phase": down|move|up}]
        Every report carries every contact still down; "up" lifts that contact.
        Requires the video stream (the dtuhidd auth gate).
        """
        await self._require_rsd()
        raw_contacts = args.get("contacts") or []
        if not raw_contacts:
            raise BridgeError("bad_args", "contacts must be a non-empty list")
        if len(raw_contacts) > 5:
            raise BridgeError("bad_args", "at most 5 contacts")
        contacts: list[TouchscreenContact] = []
        down_identities: set[int] = set()
        for raw in raw_contacts:
            x = int(round(float(raw["x"]) * 65535))
            y = int(round(float(raw["y"]) * 65535))
            identity = int(raw.get("identity", 0))
            phase = str(raw.get("phase", "down"))
            if not (0 <= identity < 5):
                raise BridgeError("bad_args", f"identity must be 0..4, got {identity}")
            if phase not in ("down", "move", "up"):
                raise BridgeError("bad_args", f"phase must be down|move|up, got {phase}")
            if phase == "down":
                if identity in down_identities:
                    raise BridgeError("bad_args", f"duplicate down identity {identity}")
                down_identities.add(identity)
            elif phase == "up":
                down_identities.discard(identity)
            contacts.append(TouchscreenContact(identity, x, y, touching=(phase != "up")))
        uhs = await self._open_uhs()
        service_id = await uhs.active_touchscreen_service_id()
        await uhs.send_multitouch(contacts, service_id)
        return {"contacts": len(contacts)}

    async def _open_uhs(self) -> UniversalHIDServiceService:
        rsd = await self._require_rsd()
        if self._uhs is None:
            self._uhs = UniversalHIDServiceService(rsd)
            await self._uhs.connect()
        return self._uhs

    async def _ensure_keyboard(self, uhs: UniversalHIDServiceService) -> int:
        if self._kb_service_id is None:
            self._kb_service_id = await uhs.create_keyboard_service()
            logger.info("virtual keyboard registered (service id %s)", self._kb_service_id)
        return self._kb_service_id

    def reset_hid_caches(self) -> None:
        self._uhs = None
        self._kb_service_id = None

    # ----- clipboard / screenshot ----------------------------------------------------
    async def cmd_clipboard_set(self, args: dict[str, Any]) -> dict[str, Any]:
        rsd = await self._require_rsd()
        text = str(args.get("text", ""))
        async with PasteboardService(rsd) as pasteboard:
            await pasteboard.set_text(text)
        return {"set": len(text)}

    async def cmd_clipboard_get(self, args: dict[str, Any]) -> dict[str, Any]:
        rsd = await self._require_rsd()
        async with PasteboardService(rsd) as pasteboard:
            text = await pasteboard.get_text()
        return {"text": text}

    async def cmd_screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        rsd = await self._require_rsd()
        async with ScreenCaptureService(rsd) as capture:
            unique_id = await capture.active_display_unique_id()
            result = await capture.capture_screenshot(unique_id)
        image = result.get("image")
        if not isinstance(image, (bytes, bytearray)):
            raise BridgeError("screenshot_failed", "device returned no image bytes")
        return {"png": _b64(bytes(image))}

    # ----- shutdown / self-test ---------------------------------------------------------
    async def shutdown(self) -> None:
        logger.info("shutting down")
        async with self._stream_lock:
            if self.stream is not None:
                with contextlib.suppress(Exception):
                    await self.stream.stop()
                self.stream = None
        if self._recording_process is not None:
            with contextlib.suppress(Exception):
                self._recording_process.terminate()
            self._recording_process = None
        if self._uhs is not None:
            with contextlib.suppress(Exception):
                await self._uhs.close()
            self._uhs = None
        for server in (self.cmd_server, self.video_server):
            if server is not None:
                server.close()
                with contextlib.suppress(Exception):
                    await server.wait_closed()
        if self.rsd is not None:
            with contextlib.suppress(Exception):
                await self.rsd.close()
            self.rsd = None
        if self.lockdown is not None:
            with contextlib.suppress(Exception):
                await self.lockdown.close()
            self.lockdown = None
        with contextlib.suppress(FileNotFoundError):
            self.state_file.unlink()

    async def self_test(self) -> int:
        """Headless checks: no device required. Returns a process exit code."""
        results: dict[str, Any] = {"ok": True}
        results["ping"] = await self.cmd_ping({})
        try:
            results["list_devices"] = await self.cmd_list_devices({})
        except Exception as exc:  # noqa: BLE001
            results["list_devices"] = {"error": f"{type(exc).__name__}: {exc}"}
            results["ok"] = False

        # Verify every library symbol the bridge depends on actually exists.
        symbols = {
            "DisplayService.start_video_stream": hasattr(DisplayService, "start_video_stream"),
            "DisplayService.stop_media_stream": hasattr(DisplayService, "stop_media_stream"),
            "open_media_receiver": callable(open_media_receiver),
            "depacketize_hevc": callable(depacketize_hevc),
            "hevc_decoder_configuration_record": callable(hevc_decoder_configuration_record),
            "is_key_nal": callable(is_key_nal),
            "rtcp_receiver_report": callable(rtcp_receiver_report),
            "rtcp_sdes": callable(rtcp_sdes),
            "rtcp_pli": callable(rtcp_pli),
            "extend_sequence": callable(extend_sequence),
            "IndigoHIDService.tap": hasattr(IndigoHIDService, "tap"),
            "IndigoHIDService.drag": hasattr(IndigoHIDService, "drag"),
            "IndigoHIDService.send_button": hasattr(IndigoHIDService, "send_button"),
            "UniversalHIDServiceService.create_keyboard_service": hasattr(
                UniversalHIDServiceService, "create_keyboard_service"
            ),
            "UniversalHIDServiceService.send_keyboard": hasattr(UniversalHIDServiceService, "send_keyboard"),
            "UniversalHIDServiceService.send_multitouch": hasattr(UniversalHIDServiceService, "send_multitouch"),
            "UniversalHIDServiceService.active_touchscreen_service_id": hasattr(
                UniversalHIDServiceService, "active_touchscreen_service_id"
            ),
            "PasteboardService.set_text": hasattr(PasteboardService, "set_text"),
            "PasteboardService.get_text": hasattr(PasteboardService, "get_text"),
            "ScreenCaptureService.capture_screenshot": hasattr(ScreenCaptureService, "capture_screenshot"),
            "DeviceInfoService.get_display_info": hasattr(DeviceInfoService, "get_display_info"),
            "select_display": callable(select_display),
            "auto_mount": callable(auto_mount),
            "MobileImageMounterService.query_developer_mode_status": hasattr(
                MobileImageMounterService, "query_developer_mode_status"
            ),
            "userspace_tunnel.establish_userspace_rsd": hasattr(userspace_tunnel, "establish_userspace_rsd"),
            "native_tunnel.establish_native_rsd": hasattr(native_tunnel, "establish_native_rsd"),
            "create_using_usbmux": callable(create_using_usbmux),
            "usbmux.select_devices_by_connection_type": hasattr(usbmuxd, "select_devices_by_connection_type"),
        }
        missing = [name for name, present in symbols.items() if not present]
        results["api_symbols"] = {"checked": len(symbols), "missing": missing}
        if missing:
            results["ok"] = False

        results["state_file"] = {
            "exists": self.state_file.exists(),
            "cmd_port": self.cmd_server.sockets[0].getsockname()[1] if self.cmd_server else None,
            "video_port": self.video_server.sockets[0].getsockname()[1] if self.video_server else None,
        }
        print(json.dumps(results, indent=2, default=str))
        return 0 if results["ok"] else 1


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PhoneMirror sidecar bridge")
    parser.add_argument("--state-file", type=Path, required=True, help="where to write the ports/token JSON")
    parser.add_argument("--udid", help="default target device UDID")
    parser.add_argument("--log-file", type=Path, help="also log to this file")
    parser.add_argument("--verbose", "-v", action="count", default=0, help="-v info, -vv debug")
    parser.add_argument("--self-test", action="store_true", help="headless checks, then exit")
    return parser.parse_args(argv)


def configure_logging(args: argparse.Namespace) -> None:
    level = logging.WARNING - min(args.verbose * 10, 20)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log_file))
    logging.basicConfig(
        level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers, force=True
    )
    # pymobiledevice3 is chatty at INFO; keep it quiet unless asked.
    for name in ("pymobiledevice3", "pmd", "pytcp", "asyncio"):
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


async def run_bridge(bridge: Bridge, args: argparse.Namespace) -> int:
    await bridge.serve()
    if args.self_test:
        try:
            return await bridge.self_test()
        finally:
            await bridge.shutdown()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    logger.info("ready (state file: %s)", bridge.state_file)
    try:
        await stop.wait()
    finally:
        await bridge.shutdown()
    return 0


def main() -> int:
    args = parse_args()
    configure_logging(args)
    logger.info(
        "PhoneMirror bridge %s starting (python %s on %s)",
        BRIDGE_VERSION,
        platform.python_version(),
        platform.system(),
    )
    bridge = Bridge(state_file=args.state_file, udid=args.udid)
    try:
        return asyncio.run(run_bridge(bridge, args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())