"""Standalone Qobuz Connect controller experiment. No speaker or audio backend."""

import argparse
import asyncio
from collections import Counter
import logging
import re
import sys
import uuid
from pathlib import Path

import yaml

import websockets
from qobuz_proxy.auth import QobuzAPIClient, load_user_token
from qobuz_proxy.auth.oauth import OAUTH_APP_ID, OAUTH_APP_SECRET
from qobuz_proxy.connect.protocol import MessageType, ProtocolCodec, QUALITY_TO_PROTOCOL
from qobuz_proxy.config import DEVICE_TYPES, load_config
from qobuz_proxy.proto import common, envelope, payload
from control_model import Action, CommandResult, Track


def frames(codec, data):
    # One binary WebSocket message can carry several QWS envelopes.
    while data:
        size, start = codec._decode_varint(data, 1)
        if size < 0 or start + size > len(data):
            raise ValueError("Incomplete envelope")
        frame = codec.decode_frame(data[:start + size])
        data = data[start + size:]
        if frame:
            yield frame


def clean(value):
    return "".join(c for c in value if c.isprintable())[:120]


DEFAULT_CONTROLLER_NAME = "Loudness Controller"


def load_controller_name(path: Path):
    if not path.exists():
        return DEFAULT_CONTROLLER_NAME
    config = yaml.safe_load(path.read_text()) or {}
    name = config.get("name", DEFAULT_CONTROLLER_NAME) if isinstance(config, dict) else None
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        raise ValueError("Controller name must be a nonempty printable string")
    return name.strip()


def renderer_device_info(path: Path):
    """Build the renderer's advertised device information for the isolated toy test."""
    if not path.is_file():
        raise SystemExit("Start sh play.sh before attempting the shared-identity experiment.")
    config = load_config(path)
    if len(config.speakers) != 1:
        raise SystemExit("The shared-identity experiment requires exactly one configured renderer.")
    speaker = config.speakers[0]
    info = common.DeviceInfo()
    info.deviceUuid = uuid.UUID(speaker.uuid).bytes
    info.friendlyName = speaker.name
    info.brand = "QobuzProxy"
    info.model = "Python"
    info.softwareVersion = "py-1.0.0"
    info.type = DEVICE_TYPES[speaker.device_type]
    info.capabilities.minAudioQuality = 1
    info.capabilities.maxAudioQuality = QUALITY_TO_PROTOCOL.get(speaker.max_quality, 4)
    info.capabilities.volumeRemoteControl = 1  # Fixed-volume Loudness renderer.
    return info


class ControllerJoinRejected(RuntimeError):
    """The Qobuz server returned a protocol error before the join completed."""


class ControllerSessionMismatch(RuntimeError):
    """The server did not confirm the explicit controller session."""


class Controller:
    def __init__(self, ws, control=False, device_uuid=None, device_name=DEFAULT_CONTROLLER_NAME):
        self.ws = ws
        self.control = control
        self.device_name = device_name
        self.codec = ProtocolCodec(device_uuid or uuid.uuid4().bytes)
        self.session = None
        self.expected_session_uuid = None
        self.experimental_join = False
        self.received_envelopes = Counter()
        self.received_messages = Counter()
        self.active = self.current = self.version = self.playing = None
        self.rows = []
        self.names = {}
        self.tracks = {}
        self.joined = asyncio.Event()
        self.lock = asyncio.Lock()

    async def send(self, message):
        async with self.lock:
            batch = payload.QConnectBatch(messagesTime=self.codec._now_ms(),
                                          messagesId=self.codec._next_batch_id())
            batch.messages.append(message)
            await self.ws.send(self.codec.encode_payload(batch.SerializeToString()))

    async def join(self, jwt, device=False, session_uuid=None, minimal_device=False, shared_info=None):
        if shared_info is not None and (not device or minimal_device or session_uuid is not None
                                       or shared_info.deviceUuid != self.codec.device_uuid):
            raise ValueError("Shared device info must match the controller framing UUID")
        if minimal_device and (not device or session_uuid is not None):
            raise ValueError("Minimal device join requires device info and account subscription")
        if session_uuid is not None:
            if not isinstance(session_uuid, bytes) or len(session_uuid) != 16:
                raise ValueError("Session UUID must be 16 bytes")
            if device:
                raise ValueError("Explicit hidden join must omit device information")
        self.expected_session_uuid = session_uuid
        self.experimental_join = session_uuid is not None or minimal_device or shared_info is not None
        await self.ws.send(self.codec.encode_authenticate(jwt))
        if session_uuid is not None:
            # Explicit session join: listen on the same session channel as
            # the renderer, but keep the independent controller identity.
            await self.ws.send(self.codec.encode_subscribe(session_uuid))
        else:
            # The known-working advertised controller uses account subscription.
            sub = envelope.Subscribe(msgId=self.codec._next_msg_id(),
                                     msgDate=self.codec._now_ms(), proto=1)
            await self.ws.send(self.codec._pack_frame(MessageType.SUBSCRIBE, sub.SerializeToString()))
        msg = payload.QConnectMessage(messageType=61)
        msg.ctrlSrvrJoinSession.SetInParent()
        if session_uuid is not None:
            msg.ctrlSrvrJoinSession.sessionUuid = session_uuid
        if shared_info is not None:
            msg.ctrlSrvrJoinSession.deviceInfo.CopyFrom(shared_info)
        elif device:
            info = msg.ctrlSrvrJoinSession.deviceInfo
            info.deviceUuid = self.codec.device_uuid
            info.friendlyName = self.device_name
            if not minimal_device:
                info.type = common.DEVICE_TYPE_LAPTOP
                info.brand = "Loudness"
                info.model = "Probe"
                info.capabilities.minAudioQuality = 1
                info.capabilities.maxAudioQuality = 4
        await self.send(msg)
        if session_uuid is not None:
            print("Hidden controller: subscribed to renderer session channel; explicit join sent.")
        if shared_info is not None:
            print("Shared identity experiment: controller join sent using renderer device information.")
        if minimal_device:
            print("Minimal controller: UUID and name only; no device type or audio capabilities sent.")
        print("Controller join sent. Waiting for Qobuz session state…")

    async def refresh(self):
        self.version = None
        if self.session is not None:
            msg = payload.QConnectMessage(messageType=76)
            msg.ctrlSrvrAskForQueueState.queueUuid = uuid.uuid4().bytes
            await self.send(msg)
            if self.active is not None:
                msg = payload.QConnectMessage(messageType=77)
                msg.ctrlSrvrAskForRendererState.sessionId = self.active
                await self.send(msg)

    def show(self):
        if self.version is None:
            print("Waiting for a queue snapshot.")
            return
        print(f"Queue {self.version.major}.{self.version.minor} · {len(self.rows)} tracks")
        for i, (item, track) in enumerate(self.rows, 1):
            marker = ">" if item == self.current else " "
            print(f"{marker} {i:3}  item {item}  track {track}  {self.names.get(track, '')}")

    async def handle(self, msg):
        kind = msg.messageType
        if kind == 1:
            # Never print the server's unrestricted error message or payload.
            error = msg.error if msg.HasField("error") else None
            code = error.code if error else ""
            code = code if re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", code) else "unavailable"
            # Give a useful diagnostic without echoing text containing IDs/tokens.
            words = error.message.lower() if error else ""
            hints = []
            for label, pattern in (
                ("device info", r"device.?info|device information|device uuid|deviceuuid"),
                ("capabilities", r"capabilit"),
                ("session", r"session"),
                ("subscription", r"subscrib"),
                ("permission/authentication", r"auth|permission|forbidden"),
                ("missing/required", r"missing|required|mandatory"),
                ("invalid", r"invalid"),
            ):
                if re.search(pattern, words):
                    hints.append(label)
            suffix = f" · categories: {', '.join(hints)}" if hints else ""
            print(f"Qobuz protocol error: code={code}{suffix}")
            if self.experimental_join and not self.joined.is_set():
                raise ControllerJoinRejected("Qobuz rejected the experimental join")
        elif kind in (81, 86):
            # The pinned schema calls tag 2 sessionId. Newer clients interpret
            # it as the active renderer ID. Never use tag 4 as a track index.
            if kind == 81:
                session = msg.srvrCtrlSessionState
                if self.expected_session_uuid is not None and (
                        not session.HasField("sessionUuid")
                        or session.sessionUuid != self.expected_session_uuid):
                    # A mismatched or unconfirmed account session must not
                    # be refreshed or used for transport in hidden mode.
                    raise ControllerSessionMismatch("Server did not confirm requested session")
                self.session = session
                rid = self.session.sessionId if self.session.HasField("sessionId") else -1
                self.joined.set()
                print("Joined Qobuz Connect.")
            else:
                change = msg.srvrCtrlActiveRendererChanged
                rid = change.rendererId if change.HasField("rendererId") else -1
            self.active = rid if 0 <= rid < 2**31 else None
            self.current = self.playing = None
            print("Active renderer ID:", self.active)
            await self.refresh()
        elif kind == 83:
            add = msg.srvrCtrlAddRenderer
            print("Renderer", add.rendererId, clean(add.renderer.friendlyName))
        elif kind == 85 and msg.srvrCtrlRemoveRenderer.rendererId == self.active:
            self.active = self.current = self.playing = None
            print("Active renderer left.")
        elif kind == 82:
            report = msg.srvrCtrlRendererStateUpdated
            if report.rendererId == self.active and report.HasField("state"):
                state = report.state
                # Tag 5 is an item ID on current servers despite the old name.
                item = state.currentQueueIndex if state.HasField("currentQueueIndex") else None
                if (item, state.playingState) != (self.current, self.playing):
                    print(common.PlayingState.Name(state.playingState), "item", item)
                self.current, self.playing = item, state.playingState
        elif kind == 90:
            q = msg.srvrCtrlQueueState
            if self.version is not None and (q.queueVersion.major, q.queueVersion.minor) < (
                    self.version.major, self.version.minor):
                return
            self.version = None
            if not q.HasField("queueVersion"):
                print("Missing queue version. Try refresh.")
                return
            rows = [(t.queueItemId & 0xffffffff, t.trackId) for t in q.tracks]
            if q.shuffleMode:
                order = list(q.shuffledTrackIndexes)
                if sorted(order) != list(range(len(rows))):
                    print("Incomplete shuffle order. Try refresh.")
                    return
                rows = [rows[i] for i in order]
            self.rows, self.version = rows, q.queueVersion
            print("Shuffle", "on" if q.shuffleMode else "off", "· autoplay extras", len(q.autoplayTracks))
            self.show()
        elif kind == 88:
            self.version = None
            print("Queue request rejected. Use refresh.")
        elif kind in (89, 91, 92, 93, 94, 95, 96, 102, 103, 104, 105):
            if kind == 105 and self.version == msg.srvrCtrlQueueVersionChanged.queueVersion:
                return
            print("Queue changed, requesting snapshot.", kind)
            self.current = None
            await self.refresh()
        elif kind in (41, 43):
            print("Unexpected renderer command ignored.", kind)

    async def receive(self):
        async for data in self.ws:
            for frame in frames(self.codec, data):
                if self.experimental_join and not self.joined.is_set():
                    self.received_envelopes[frame.msg_type.name] += 1
                if frame.msg_type in (MessageType.ERROR, MessageType.DISCONNECT):
                    print("Qobuz", frame.msg_type.name, "during controller session.")
                    return
                if frame.msg_type == MessageType.PAYLOAD:
                    batch = self.codec.decode_qconnect_batch(frame.payload)
                    if batch:
                        for msg in batch.messages:
                            if self.experimental_join and not self.joined.is_set():
                                self.received_messages[msg.messageType] += 1
                            await self.handle(msg)
        print("Socket closed.")

    def join_diagnostics(self):
        envelopes = ", ".join(f"{kind}={count}" for kind, count in sorted(self.received_envelopes.items()))
        messages = ", ".join(f"{kind}={count}" for kind, count in sorted(self.received_messages.items()))
        return f"envelopes: {envelopes or 'none'}; message types: {messages or 'none'}"

    async def command(self, line, api):
        if line == "queue":
            return self.show()
        if line == "refresh":
            return await self.refresh()
        if line == "titles":
            if self.version is None:
                return self.show()
            tracks = list(dict.fromkeys(track for _, track in self.rows[:30]))
            print(f"Looking up titles for {len(tracks)} distinct tracks…")
            for track in tracks:
                if track in self.names:
                    continue
                data = await api.get_track_metadata(str(track)) or {}
                title = clean(data.get("title") or "").strip()
                artist = clean(data.get("artist") or "").strip()
                if title:
                    self.names[track] = f"{artist} — {title}" if artist else title
                    self.tracks[track] = Track(str(track), title, artist)
                else:
                    print(f"No title returned for track {track}.")
            print(f"Resolved {sum(t in self.names for t in tracks)}/{len(tracks)} titles.")
            return self.show()
        try:
            action = Action(line)
        except ValueError:
            print("Commands: queue, titles, refresh, quit." + (
                " Also play, pause, next, prev." if self.control else " Transport disabled."))
            return
        result = await self.transport(action)
        print(result.message)

    async def transport(self, action: Action, position_ms=None):
        if not self.control:
            return CommandResult(False, "Transport disabled.")
        if self.active is None or not self.joined.is_set():
            return CommandResult(False, "No active renderer.")
        msg = payload.QConnectMessage(messageType=62)
        state = msg.ctrlSrvrSetPlayerState
        if action is Action.SEEK:
            if (self.current is None or self.playing not in
                    (common.PLAYING_STATE_PLAYING, common.PLAYING_STATE_PAUSED)):
                return CommandResult(False, "No confirmed playing or paused track.")
            if not isinstance(position_ms, int) or not 0 <= position_ms < 2**31:
                return CommandResult(False, "Invalid seek position in milliseconds.")
            # Do not force PLAYING when seeking a paused track.
            state.currentPosition = position_ms
        else:
            state.playingState = (common.PLAYING_STATE_PAUSED if action is Action.PAUSE
                                  else common.PLAYING_STATE_PLAYING)
        if action in (Action.NEXT, Action.PREVIOUS):
            ids = [item for item, _ in self.rows]
            if self.version is None or self.current not in ids or len(set(ids)) != len(ids):
                return CommandResult(False, "No confirmed queue position. Try refresh.")
            target = ids.index(self.current) + (1 if action is Action.NEXT else -1)
            if not 0 <= target < len(ids):
                return CommandResult(False, "Queue boundary reached.")
            state.currentPosition = 0
            state.currentQueueItem.id = ids[target]
            state.currentQueueItem.queueVersion.CopyFrom(self.version)
        await self.send(msg)
        return CommandResult(True, f"Requested {action.value} · waiting for server state")


async def read_commands(command):
    reader = asyncio.StreamReader()
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    try:
        while line := await reader.readline():
            cmd = line.decode().strip().lower()
            if cmd == "quit":
                return True
            await command(cmd)
        return False
    finally:
        transport.close()


async def console(controller, api):
    return await read_commands(lambda cmd: controller.command(cmd, api))


async def signed_in_client(creds):
    # Match the renderer. In proxy 1.9.0 __aenter__ freezes HTTP headers
    # before login. Per-request sessions include the current user token.
    api = QobuzAPIClient(OAUTH_APP_ID, OAUTH_APP_SECRET)
    if not await api.login_with_token(creds["user_id"], creds["user_auth_token"]):
        raise SystemExit("Cached login rejected. Sign into Loudness again.")
    return api


async def run(args):
    info = renderer_device_info(args.renderer_config) if args.renderer_identity else None
    name = load_controller_name(args.controller_config)
    if info is not None:
        print("EXPERIMENT: using the renderer UUID on a separate controller connection. "
              "Stop if renderer playback or selection changes.")
    creds = load_user_token()
    if not creds:
        raise SystemExit("No cached login. Sign into Loudness with sh play.sh first.")
    api = await signed_in_client(creds)
    token = await api.get_ws_token()
    if not token:
        raise SystemExit("Could not mint a controller WebSocket token.")
    async with websockets.connect(token.endpoint, origin="https://play.qobuz.com",
                                  subprotocols=["qws"], ping_interval=25) as ws:
        controller = Controller(ws, args.control, device_uuid=info.deviceUuid if info else None,
                                device_name=name)
        await controller.join(token.jwt, args.device_info or info is not None, shared_info=info)
        tasks = [asyncio.create_task(controller.receive()),
                 asyncio.create_task(controller.joined.wait())]
        try:
            done, _ = await asyncio.wait(tasks, timeout=15, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise SystemExit("No session after 15s. Try sh controller.sh --device-info.")
            if tasks[0] in done:
                tasks[0].result()
                raise SystemExit("Join ended early. Try sh controller.sh --device-info.")
            print("Transport enabled for the active Qobuz output." if args.control else "Read only.")
            await controller.command("help", api)
            tasks[1] = asyncio.create_task(console(controller, api))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--control", action="store_true", help="Enable explicit transport commands")
    parser.add_argument("--device-info", action="store_true", help="Advertise a separate device on join")
    parser.add_argument("--controller-config", type=Path, default=Path(".probe/controller.yaml"))
    parser.add_argument("--renderer-config", type=Path, default=Path(".probe/alsa.yaml"))
    parser.add_argument("--renderer-identity", action="store_true",
                        help="Experimental: use the standalone renderer UUID and device information")
    # Upstream errors may contain response bodies. Only print safe diagnostics.
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        raise SystemExit(f"Controller stopped ({type(exc).__name__}). Restart to reconnect.") from None
