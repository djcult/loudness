"""Qobuz Connect controller protocol and queue mirror (no socket ownership)."""

import asyncio
from console_output import console_print
import logging
import re
import uuid

from qobuz_proxy.proto import common, payload
from control_model import Action, CommandResult, Track


log = logging.getLogger("loudness.controller")


def clean(value):
    return "".join(c for c in value if c.isprintable())[:120]


class ControllerJoinRejected(RuntimeError):
    """The Qobuz server returned a protocol error before the join completed."""


class ControllerSessionMismatch(RuntimeError):
    """The server did not confirm the explicit controller session."""


class Controller:
    def __init__(self, session_uuid):
        self.expected_session_uuid = session_uuid
        self.session = None
        self.active = self.current = self.version = self.playing = None
        self.rows = []
        self.names = {}
        self.tracks = {}
        self.joined = asyncio.Event()

    async def send(self, message):
        raise NotImplementedError("Controller requires a session transport")

    async def refresh(self, reason="unspecified"):
        log.debug("Queue refresh: reason=%s version=%s current_item=%r rows=%d", reason,
                  self.version, self.current, len(self.rows))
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
            console_print("Waiting for a queue snapshot.")
            return
        console_print(f"Queue {self.version.major}.{self.version.minor} · {len(self.rows)} tracks")
        for i, (item, track) in enumerate(self.rows, 1):
            marker = ">" if item == self.current else " "
            console_print(f"{marker} {i:3}  item {item}  track {track}  {self.names.get(track, '')}")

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
            log.log(logging.WARNING if self.joined.is_set() else logging.ERROR,
                    "Qobuz protocol error: code=%s%s", code, suffix)
            if not self.joined.is_set():
                raise ControllerJoinRejected("Qobuz rejected the controller join")
        elif kind in (81, 86):
            # The pinned schema calls tag 2 sessionId. Newer clients interpret
            # it as the active renderer ID. Never use tag 4 as a track index.
            if kind == 81:
                session = msg.srvrCtrlSessionState
                if self.expected_session_uuid is not None and (
                        not session.HasField("sessionUuid")
                        or session.sessionUuid != self.expected_session_uuid):
                    # A mismatched or unconfirmed account session must not
                    # be refreshed or used for transport.
                    raise ControllerSessionMismatch("Server did not confirm requested session")
                self.session = session
                rid = self.session.sessionId if self.session.HasField("sessionId") else -1
                self.joined.set()
                log.info("Joined Qobuz Connect.")
            else:
                change = msg.srvrCtrlActiveRendererChanged
                rid = change.rendererId if change.HasField("rendererId") else -1
            log.debug("Renderer change: message=%s previous_item=%r version=%s", kind, self.current, self.version)
            self.active = rid if 0 <= rid < 2**31 else None
            self.current = self.playing = None
            log.info("Active renderer ID: %s", self.active)
            await self.refresh(reason=f"renderer message {kind}")
        elif kind == 83:
            add = msg.srvrCtrlAddRenderer
            log.debug("Renderer %s %s", add.rendererId, clean(add.renderer.friendlyName))
        elif kind == 85 and msg.srvrCtrlRemoveRenderer.rendererId == self.active:
            log.debug("Renderer removed: previous_item=%r version=%s", self.current, self.version)
            self.active = self.current = self.playing = None
            log.info("Active renderer left.")
        elif kind == 82:
            report = msg.srvrCtrlRendererStateUpdated
            if report.rendererId == self.active and report.HasField("state"):
                state = report.state
                # Tag 5 is an item ID on current servers despite the old name.
                item = state.currentQueueIndex if state.HasField("currentQueueIndex") else None
                # The renderer can omit the scalar default (zero) on the wire.
                # Only infer item zero from an active playback report and a
                # validated queue containing exactly one such item.
                if (item is None and state.currentQueueIndex == 0
                        and state.playingState in (common.PLAYING_STATE_PLAYING,
                                                   common.PLAYING_STATE_PAUSED)
                        and self.version is not None
                        and sum(i == 0 for i, _ in self.rows) == 1):
                    item = 0
                    log.debug("Resolved omitted currentQueueIndex to queue item 0")
                log.debug("Renderer state: previous_item=%r item=%r field_present=%s raw_index=%r playing=%s",
                          self.current, item, state.HasField("currentQueueIndex"),
                          state.currentQueueIndex, state.playingState)
                if (item, state.playingState) != (self.current, self.playing):
                    log.debug("%s item %s", common.PlayingState.Name(state.playingState), item)
                self.current, self.playing = item, state.playingState
        elif kind == 90:
            q = msg.srvrCtrlQueueState
            if self.version is not None and (q.queueVersion.major, q.queueVersion.minor) < (
                    self.version.major, self.version.minor):
                return
            self.version = None
            if not q.HasField("queueVersion"):
                log.warning("Missing queue version. Try refresh.")
                return
            rows = [(t.queueItemId & 0xffffffff, t.trackId) for t in q.tracks]
            if q.shuffleMode:
                order = list(q.shuffledTrackIndexes)
                if sorted(order) != list(range(len(rows))):
                    log.warning("Incomplete shuffle order. Try refresh.")
                    return
                rows = [rows[i] for i in order]
            self.rows, self.version = rows, q.queueVersion
            ids = [item for item, _ in rows]
            log.debug("Queue snapshot: version=%d.%d current_item=%r present=%s first_item=%r unique_ids=%s",
                      self.version.major, self.version.minor, self.current, self.current in ids,
                      ids[0] if ids else None, len(set(ids)) == len(ids))
            # Keep the mirror current without dumping every track on each update.
            log.debug(f"Queue {self.version.major}.{self.version.minor} · {len(rows)} tracks"
                  f" · shuffle {'on' if q.shuffleMode else 'off'}"
                  f" · autoplay extras {len(q.autoplayTracks)}")
        elif kind == 88:
            log.debug("Queue rejected: previous_version=%s current_item=%r", self.version, self.current)
            self.version = None
            log.warning("Queue request rejected. Use refresh.")
        elif kind in (89, 91, 92, 93, 94, 95, 96, 102, 103, 104, 105):
            if kind == 105 and self.version == msg.srvrCtrlQueueVersionChanged.queueVersion:
                return
            log.debug("Queue changed: message=%s previous_item=%r version=%s", kind, self.current, self.version)
            self.current = None
            await self.refresh(reason=f"queue message {kind}")
    async def command(self, line, api):
        if line == "queue":
            return self.show()
        if line == "refresh":
            return await self.refresh(reason="manual command")
        if line == "titles":
            if self.version is None:
                return self.show()
            tracks = list(dict.fromkeys(track for _, track in self.rows[:30]))
            console_print(f"Looking up titles for {len(tracks)} distinct tracks…")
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
                    console_print(f"No title returned for track {track}.")
            console_print(f"Resolved {sum(t in self.names for t in tracks)}/{len(tracks)} titles.")
            return self.show()
        console_print("Qobuz diagnostics: queue, titles, refresh.")

    async def transport(self, action: Action, position_ms=None):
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
                log.debug("%s rejected: version=%s current_item=%r present=%s rows=%d unique_ids=%s first_item=%r",
                          action.value, self.version, self.current, self.current in ids, len(ids),
                          len(set(ids)) == len(ids), ids[0] if ids else None)
                return CommandResult(False, "No confirmed queue position. Try refresh.")
            target = ids.index(self.current) + (1 if action is Action.NEXT else -1)
            if not 0 <= target < len(ids):
                return CommandResult(False, "Queue boundary reached.")
            state.currentPosition = 0
            state.currentQueueItem.id = ids[target]
            state.currentQueueItem.queueVersion.CopyFrom(self.version)
        await self.send(msg)
        return CommandResult(True, f"Requested {action.value} · waiting for server state")
