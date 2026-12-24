"""Styled terminal responses, separate from operational logging."""
import sys

from diagnostics import active_logging, console_colour_enabled


def styled(text, colour, stream=None):
    stream = sys.stdout if stream is None else stream
    manager = active_logging()
    policy = manager.settings.colour if manager else "auto"
    return f"\033[{colour}m{text}\033[0m" if console_colour_enabled(policy, stream) else text


def console_print(*values, sep=" ", end="\n", file=None, flush=False):
    stream = sys.stdout if file is None else file
    print(styled(sep.join(map(str, values)), "1;37", stream),
          end=end, file=stream, flush=flush)


def show_prompt():
    print(styled("loudness> ", "1;35"), end="", flush=True)
