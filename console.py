"""Terminal endpoint for the internal player controller."""

import asyncio
import sys

from control_model import Action
from diagnostics import active_logging
from console_output import console_print, show_prompt


def show_queue(state):
    if not state.queue_known:
        console_print("Waiting for a queue snapshot.")
        return
    for row in state.queue:
        marker = ">" if row.id == state.current_item_id else " "
        track = row.track
        console_print(f"{marker} {row.id}: {track.title or track.id}"
              + (f" — {track.artist}" if track.artist else ""))


def logging_command(line):
    manager = active_logging()
    if manager is None:
        console_print("Logging unavailable.")
        return
    args = line.split()[1:]
    try:
        if not args:
            pass
        elif args == ["on"] or args == ["off"]:
            manager.set_enabled(args == ["on"])
        elif args[0] == "tail" and len(args) <= 2:
            console_print(manager.tail(int(args[1]) if len(args) == 2 else 30))
            return
        elif len(args) == 2 and args[0] == "loudness":
            manager.set_console_level(args[1])
        elif len(args) == 2 and args[0] == "qobuz":
            manager.set_qobuz_level(args[1])
        elif len(args) == 2 and args[0] == "file":
            manager.set_file_level(args[1])
        elif len(args) == 1:
            manager.set_console_level(args[0])
        else:
            raise ValueError("Invalid logging command")
    except ValueError as exc:
        if str(exc) == "Persistent diagnostic log unavailable.":
            console_print(str(exc))
            return
        console_print("Use logs [on|off|debug|info|warning|error|loudness <level>|qobuz <level>|file <level>|tail [1–500]].")
        return
    console_print(manager.status())


class Console:
    def __init__(self, player):
        self.player = player
        self.progress = True

    async def command(self, line):
        # Commands and preset IDs are case-insensitive; URL paths and names are not.
        line = line.strip()
        parts = line.split(maxsplit=2)
        if parts and parts[0].lower() == "radio" and len(parts) > 1:
            if parts[1].lower() == "save" and len(parts) > 2:
                args = parts[2].split(maxsplit=1)
                result = await self.player.save_radio(args[0].lower(), args[1] if len(args) > 1 else None)
                if result.message:
                    console_print(result.message)
                return
            if parts[1].lower() == "save" and len(parts) == 2:
                console_print("Use radio save <id> [name].")
                return
            value = line.split(maxsplit=1)[1]
            line = "radio " + (value if "://" in value else value.lower())
        else:
            line = line.lower()
        if line in ("progress", "progress on", "progress off"):
            if line != "progress":
                self.progress = line.endswith("on")
            console_print(f"Progress: {'on' if self.progress else 'off'}")
            return
        if line == "logs" or line.startswith("logs "):
            logging_command(line)
            return
        if line == "display" or line.startswith("display "):
            from streamdeck_endpoint import DISPLAY_MODES, next_display_mode
            current = getattr(self.player, "display_mode", None)
            if current is None:
                console_print("Stream Deck display unavailable.")
                return
            mode = next_display_mode(current) if line in ("display", "display toggle") else line.split(maxsplit=1)[1]
            if mode not in DISPLAY_MODES:
                console_print("Use display [toggle|now_playing|spectrum_title|spectrum|spectrum_colour].")
                return
            self.player.display_mode = mode
            console_print(f"Display: {mode}")
            return
        state = self.player.get_state()
        if line == "source":
            console_print("Source:", state.active.source, state.active.current_item_id or "")
            return
        if line == "state":
            current = state.active
            console_print(f"{current.source}: {current.status.value}"
                  + (f" · {current.track.title}" if current.track else ""))
            console_print("Position:", current.position_ms, "ms · format:", current.audio_format)
            console_print("Capabilities:", ", ".join(sorted(a.value for a in current.capabilities)),
                  "· transport available:", current.transport_available)
            return
        if line in ("queue", "radio", "qobuz queue"):
            show_queue(state.active if line == "queue" else
                       self.player.source_state("radio" if line == "radio" else "qobuz"))
            return
        if line in ("titles", "refresh", "session-check"):
            await self.player.qobuz_diagnostic(line)
            return
        if line in ("dsp", "dsp status"):
            console_print(f"DSP: {state.dsp_profile if state.dsp_enabled else 'off (bit-perfect bypass)'}"
                  f" · profiles: {', '.join(state.dsp_profiles)}")
            return
        if line == "qobuz":
            result = await self.player.select_source("qobuz")
        elif line == "device":
            devices = getattr(self.player, "capture_devices", {})
            if not devices:
                console_print("No capture devices configured (capture.yaml).")
            for key, name in devices.items():
                console_print(f"{key}: {name}")
            return
        elif line.startswith("device "):
            result = await self.player.select_source("capture", line.split(maxsplit=1)[1])
        elif line.startswith("radio "):
            result = await self.player.select_source("radio", line.split(maxsplit=1)[1])
        elif line.startswith("dsp "):
            value = line.split(maxsplit=1)[1]
            if value == "off":
                result = await self.player.set_dsp(enabled=False)
            elif value in state.dsp_profiles:
                result = await self.player.set_dsp(profile=value)
            elif value in ("room on", "room off", "loudness on", "loudness off"):
                component, action = value.split()
                result = await self.player.set_dsp(component=component, enabled=action == "on")
            else:
                console_print("Use dsp <profile> or dsp off; dsp room|loudness on|off. Available profiles:",
                      ", ".join(state.dsp_profiles))
                return
        elif line.startswith("seek "):
            try:
                position = int(line.split(maxsplit=1)[1])
            except ValueError:
                console_print("Use seek <milliseconds>.")
                return
            result = await self.player.seek(position)
        else:
            try:
                action = Action(line)
            except ValueError:
                console_print("Commands: state, source, qobuz, radio [preset|URL], radio save <id> [name], device [name], queue, play, pause, next, prev, seek <ms>, dsp [status|<profile>|off], dsp room|loudness on|off, titles, refresh, session-check, display [mode], logs [options], progress [on|off], clear, quit.")
                return
            result = await self.player.execute(action)
        if result.message:
            console_print(result.message)


async def read_commands(command, endpoint=None):
    if endpoint is not None and sys.stdin.isatty() and sys.stdout.isatty():
        from terminal_ui import interactive_commands
        return await interactive_commands(command, endpoint)
    return await read_plain_commands(command)


async def read_plain_commands(command):
    reader = asyncio.StreamReader()
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    try:
        while True:
            show_prompt()
            line = await reader.readline()
            if not line:
                return False
            cmd = line.decode().strip()
            if cmd.lower() == "quit":
                return True
            await command(cmd)
        return False
    finally:
        transport.close()
