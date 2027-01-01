"""Interactive terminal presentation; never owns playback or file logging."""
import os
import re
import sys
import time
from colorsys import hsv_to_rgb

from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from diagnostics import active_logging, console_colour_enabled


def clock(ms):
    seconds = max(0, int(ms or 0) // 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"


def clean(value):
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", value or "")


def fit(value, width):
    result = ""
    for char in value:
        if get_cwidth(result + char) > width:
            break
        result += char
    return result


def rainbow(index, width, bright):
    r, g, b = hsv_to_rgb(index / max(1, width) * .83, .85, 1 if bright else .25)
    return "fg:#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


def radio_bitrate(fmt):
    if fmt and fmt.measured_bitrate and fmt.measured_bitrate > 0:
        return f"{fmt.measured_bitrate / 1000:.0f} kbps"
    if fmt and fmt.source_bitrate and fmt.source_bitrate > 0:
        return f"~{fmt.source_bitrate / 1000:.0f} kbps"
    return "— kbps"


def capture_format(fmt):
    if fmt is None:
        return "— kHz / —-bit"
    return f"{fmt.sample_rate / 1000:g} kHz / {fmt.source_bits or fmt.bits_per_sample}-bit"


def timeline(state, columns, colour=True, phase=0, reserve_title=False):
    """Build a single width-bounded toolbar from a read-only state snapshot."""
    status = state.status.value
    symbol, shade = {
        "playing": ("▶", "#39ef91"), "paused": ("Ⅱ", "#ffbd45"),
        "loading": ("◌", "#45dfff"), "switching": ("◌", "#45dfff"),
    }.get(status, ("■", "#aaaaaa"))
    track = state.track
    title = clean(" — ".join(filter(None, (track.artist, track.title)))) if track else ""
    if status == "reconnecting":
        return FormattedText([("fg:#ffbd45 bold" if colour else "",
                               fit(f"◌ RECONNECTING · {title or state.source}", columns))])
    pos = max(0, state.position_ms or 0)
    duration = track.duration_ms if track else None
    live = state.source in ("radio", "capture")
    known = not live and duration is not None and duration > 0
    if known:
        pos = min(pos, duration)
    if state.source == "radio":
        label = radio_bitrate(state.audio_format)
    elif state.source == "capture":
        label = capture_format(state.audio_format)
    else:
        label = clock(pos)
    left = f"{symbol} {label}"
    right = f" −{clock(duration - pos)}" if known else " LIVE" if state.source in ("radio", "capture") else ""
    if not track or status not in ("playing", "paused", "loading"):
        return FormattedText([("", fit(f"{symbol} {state.source} · {status}", columns))])
    available = columns - get_cwidth(left + right) - 3
    if reserve_title and title and available >= 24:
        available -= min(12, get_cwidth(title))
    width = max(0, min(48, available))
    if width < 4:
        return FormattedText([("", fit(left + right, columns))])
    fragments = [("fg:" + shade if colour else "", left + " ")]
    head = min(width - 1, int(pos / duration * width)) if known else phase % width
    for i in range(width):
        bright = i <= head if known else (head - i) % width < 5
        glyph = "┃" if i == head else "━" if bright else "─"
        style = ("fg:#ffffff bold" if i == head else rainbow(i, width, bright)) if colour else ""
        fragments.append((style, glyph))
    fragments.append(("", right))
    remaining = columns - sum(get_cwidth(value) for _, value in fragments) - 1
    if remaining > 3 and title:
        fragments.append(("", " " + fit(title, remaining)))
    return FormattedText(fragments)


def now_playing(state, columns, colour=True, phase=0):
    """Keep the DSP state visible to the right of the playback timeline."""
    columns = max(0, columns)
    profile = clean(state.dsp_profile) or "on"
    label = "DSP: " + (profile if state.dsp_enabled else "off")
    # Prioritise the setting even on narrow terminals, leaving space for
    # transport information when possible.
    label = fit(label, max(min(columns, 12), columns - 16))
    style = ("fg:#39ef91 bold" if state.dsp_enabled else "fg:#aaaaaa") if colour else ""
    remaining = columns - get_cwidth(label)
    if remaining < 3:
        return FormattedText([(style, label)])
    parts = list(timeline(state.active, remaining - 2, colour, phase, reserve_title=True))
    padding = columns - get_cwidth(label) - sum(get_cwidth(value) for _, value in parts)
    return FormattedText(parts + [("", " " * padding), (style, label)])


async def interactive_commands(command, endpoint):
    manager = active_logging()
    policy = manager.settings.colour if manager else "auto"
    colour = console_colour_enabled(policy, sys.stdout)
    depth = (ColorDepth.DEPTH_24_BIT if colour and
             (policy == "always" or os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"))
             else None if colour else ColorDepth.DEPTH_1_BIT)
    session = PromptSession(
        message=FormattedText([("bold fg:ansimagenta" if colour else "", "loudness> ")]),
        style=Style.from_dict({"bottom-toolbar": "noreverse", "bottom-toolbar.text": "noreverse"}),
        color_depth=depth, refresh_interval=1,
    )

    def toolbar():
        if not endpoint.progress:
            return None
        return now_playing(endpoint.player.get_state(),
                        max(1, session.app.output.get_size().columns - 1),
                        colour, int(time.monotonic()))

    # Existing logging handlers retain their original stream, so explicitly
    # redirect only the console handler. The rotating file handler is untouched.
    with patch_stdout(raw=True):
        original = manager.console.setStream(sys.stdout) if manager else None
        try:
            while True:
                try:
                    line = await session.prompt_async(bottom_toolbar=toolbar if endpoint.progress else None)
                except EOFError:
                    return False
                except KeyboardInterrupt:
                    continue
                cmd = line.strip()
                if cmd.lower() == "quit":
                    return True
                if cmd.lower() == "clear":
                    # The prompt has finished; clear the viewport directly.
                    # Do not truncate persistent logs or terminal history.
                    sys.stdout.flush()
                    session.app.output.erase_screen()
                    session.app.output.cursor_goto(0, 0)
                    session.app.output.flush()
                    continue
                await command(cmd)
        finally:
            if manager:
                manager.console.setStream(original)
