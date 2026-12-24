"""Terminal endpoint for the internal player controller."""

import asyncio
import sys

from control_model import Action
from diagnostics import active_logging


def show_queue(state):
    if not state.queue_known:
        print("Waiting for a queue snapshot.")
        return
    for row in state.queue:
        marker = ">" if row.id == state.current_item_id else " "
        track = row.track
        print(f"{marker} {row.id}: {track.title or track.id}"
              + (f" — {track.artist}" if track.artist else ""))


def logging_command(line):
    manager = active_logging()
    if manager is None:
        print("Logging unavailable.")
        return
    args = line.split()[1:]
    try:
        if not args:
            pass
        elif args == ["on"] or args == ["off"]:
            manager.set_enabled(args == ["on"])
        elif args[0] == "tail" and len(args) <= 2:
            print(manager.tail(int(args[1]) if len(args) == 2 else 30))
            return
        elif len(args) == 2 and args[0] == "qobuz":
            manager.set_qobuz_level(args[1])
        elif len(args) == 1:
            manager.set_console_level(args[0])
        else:
            raise ValueError("Invalid logging command")
    except ValueError:
        print("Use logs [on|off|debug|info|warning|error|qobuz <level>|tail [1–500]].")
        return
    print(manager.status())


class Console:
    def __init__(self, player):
        self.player = player

    async def command(self, line):
        if line == "logs" or line.startswith("logs "):
            logging_command(line)
            return
        if line == "display" or line.startswith("display "):
            from streamdeck_endpoint import DISPLAY_MODES, next_display_mode
            current = getattr(self.player, "display_mode", None)
            if current is None:
                print("Stream Deck display unavailable.")
                return
            mode = next_display_mode(current) if line in ("display", "display toggle") else line.split(maxsplit=1)[1]
            if mode not in DISPLAY_MODES:
                print("Use display [toggle|now_playing|spectrum_title|spectrum|spectrum_colour].")
                return
            self.player.display_mode = mode
            print(f"Display: {mode}")
            return
        state = self.player.get_state()
        if line == "source":
            print("Source:", state.active.source, state.active.current_item_id or "")
            return
        if line == "state":
            current = state.active
            print(f"{current.source}: {current.status.value}"
                  + (f" · {current.track.title}" if current.track else ""))
            print("Position:", current.position_ms, "ms · format:", current.audio_format)
            print("Capabilities:", ", ".join(sorted(a.value for a in current.capabilities)),
                  "· transport available:", current.transport_available)
            return
        if line in ("queue", "radio", "qobuz queue"):
            show_queue(state.active if line == "queue" else
                       self.player.source_state("radio" if line == "radio" else "qobuz"))
            return
        if line in ("titles", "refresh", "session-check"):
            await self.player.qobuz_diagnostic(line)
            return
        if line == "dsp":
            print(f"DSP: {state.dsp_profile if state.dsp_enabled else 'off (bit-perfect bypass)'}"
                  f" · profiles: {', '.join(state.dsp_profiles)}")
            return
        if line == "qobuz":
            result = await self.player.select_source("qobuz")
        elif line.startswith("radio "):
            result = await self.player.select_source("radio", line.split(maxsplit=1)[1])
        elif line.startswith("dsp "):
            value = line.split(maxsplit=1)[1]
            if value == "off":
                result = await self.player.set_dsp(enabled=False)
            elif value in state.dsp_profiles:
                result = await self.player.set_dsp(profile=value)
            else:
                print("Use dsp <profile> or dsp off. Available profiles:",
                      ", ".join(state.dsp_profiles))
                return
        elif line.startswith("seek "):
            try:
                position = int(line.split(maxsplit=1)[1])
            except ValueError:
                print("Use seek <milliseconds>.")
                return
            result = await self.player.seek(position)
        else:
            try:
                action = Action(line)
            except ValueError:
                print("Commands: state, source, qobuz, radio, queue, play, pause, next, prev, seek <ms>, dsp, dsp <profile|off>, titles, refresh, session-check, display [mode], logs [options], quit.")
                return
            result = await self.player.execute(action)
        if result.message:
            print(result.message)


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
