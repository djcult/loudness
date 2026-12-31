"""Integrated renderer and controller MVP (ADR-006)."""

import argparse
import asyncio
import logging
from pathlib import Path
import sys
from dual_role import ControllerService, install_dual_role
from qobuz import QobuzSource, create_app, loudness_factory
from audio.pcm import AlsaPcm
from audio.dsp import DspOutput, load_dsp
from sources import SourceManager, load_stations
from capture import CaptureLoop, capture_settings
from player_control import PlayerController, QobuzMediaSource
from console import Console, read_commands
from console_output import console_print
from infrared import IrAmplifierController, load_infrared_settings
from diagnostics import active_logging

log = logging.getLogger("loudness.main")

async def orchestrate(app, player, interactive=True, sources=None, streamdeck=False, streamdeck_config=None):
    renderer = asyncio.create_task(app.run())
    endpoint = Console(player)
    observer = asyncio.create_task(player.observe())
    display = None
    if streamdeck:
        from streamdeck_endpoint import run_streamdeck
        display = asyncio.create_task(run_streamdeck(player, config_path=streamdeck_config))

    async def command(line):
        try:
            await endpoint.command(line)
        except Exception as exc:
            log.error("Source command failed (%s).", type(exc).__name__)
            console_print("Command failed. Type logs tail for diagnostics.")

    console = asyncio.create_task(read_commands(command, endpoint)) if interactive else None
    try:
        if console:
            done, _ = await asyncio.wait((renderer, console), return_when=asyncio.FIRST_COMPLETED)
            if console in done:
                try:
                    if console.result():
                        app._shutdown_event.set()
                except Exception as exc:
                    log.warning("Console unavailable (%s). Playback remains available.", type(exc).__name__)
        await renderer
    finally:
        observer.cancel()
        tasks = [observer]
        if display:
            display.cancel()
            tasks.append(display)
        if console:
            console.cancel()
            tasks.append(console)
        await asyncio.gather(*tasks, return_exceptions=True)
        if sources:
            await sources.shutdown()
        if not renderer.done():
            app._shutdown_event.set()
            await renderer


async def run(args):
    app = create_app(args.config, args.device, args.decoder, args.quiet_qobuz,
                     logging_config=args.logging_config, log_level=args.log_level,
                     qobuz_log_level=args.qobuz_log_level)
    service = ControllerService(app)
    async def stop_qobuz():
        for speaker in list(app._speakers):
            player = speaker._player
            backend = speaker._backend
            if isinstance(backend, QobuzSource):
                # Invalidate pending upstream commands and report a normal stop.
                # A superseded upstream stop must still release the backend.
                if player:
                    player.invalidate_pending_commands()
                try:
                    if player:
                        await player.stop_playback()
                finally:
                    await backend.stop()

    dsp = load_dsp(args.dsp)
    device = args.device or app._config.speakers[0].audio_device
    output = AlsaPcm(device)
    spectrum = None
    display_mode = None
    volume_target = "auto"
    if args.streamdeck:
        from streamdeck_endpoint import load_streamdeck_settings
        try:
            settings = load_streamdeck_settings(args.streamdeck_config)
            from artwork_spectrum import SpectrumTap
            spectrum = SpectrumTap(output, settings)
            output = spectrum
            display_mode = settings.display_mode
            volume_target = settings.volume_target
        except Exception as exc:
            log.warning("Spectrum unavailable (%s); playback continues.", type(exc).__name__)
    pcm = DspOutput(output, dsp)
    from audio.capture_input import PyavCapture
    captures = {key: (PyavCapture(settings, pcm) if settings.backend == "pyav"
                      else CaptureLoop(settings, device)) for key, settings in
                capture_settings(args.config.with_name("capture.yaml"), args.capture_config).items()}
    def renderer_session():
        for speaker in app._speakers:
            handler = speaker._playback_handler
            if handler and handler._active:
                return handler, handler._generation
        return None

    sources = SourceManager(pcm, load_stations(args.radio), stop_qobuz, renderer_session, dsp, captures)
    def backend():
        return next((speaker._backend for speaker in app._speakers
                     if isinstance(speaker._backend, QobuzSource)), None)

    amplifier = IrAmplifierController(load_infrared_settings(args.infrared_config))
    player = PlayerController(sources, QobuzMediaSource(sources, service, backend),
                              volume_controllers={"amplifier": amplifier},
                              volume_target=volume_target)
    player.spectrum = spectrum
    player.display_mode = display_mode
    volume_result = await player.sync_dsp_volume_adjustment()
    if not volume_result.accepted and dsp.active_volume_adjustment_steps:
        log.warning("DSP volume adjustment unavailable (%s).", volume_target)
    log.info("DSP: %s", dsp.active or "off (bit-perfect bypass)")
    if sys.stdin.isatty():
        console_print("Sources: qobuz, radio <preset>, radio" + (", capture " + "|".join(captures) if captures else "")
                      + ", source, state. Type logs for logging status.")
    with loudness_factory(app, args.device, args.decoder, sources), install_dual_role():
        await orchestrate(app, player, interactive=sys.stdin.isatty(), sources=sources,
                          streamdeck=args.streamdeck, streamdeck_config=args.streamdeck_config)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--device")
    parser.add_argument("--radio", type=Path, default=Path("config.example/radio.yaml"))
    parser.add_argument("--capture-config", type=Path, help="Override optional capture.yaml next to ALSA config")
    parser.add_argument("--dsp", type=Path, default=Path("config.example/dsp.yaml"))
    parser.add_argument("--infrared-config", type=Path, default=Path("config.example/infrared.yaml"),
                        help="Optional IR-Droid amplifier transmitter settings")
    parser.add_argument("--decoder", choices=("pyav", "flac"), default="pyav")
    parser.add_argument("--streamdeck", action="store_true", help="Enable the 15-key Stream Deck display and hidden controls")
    parser.add_argument("--streamdeck-config", type=Path, help="Stream Deck settings YAML")
    parser.add_argument("--logging-config", type=Path, help="Logging settings YAML")
    parser.add_argument("--log-level", type=str.upper, choices=("DEBUG", "INFO", "WARNING", "ERROR"),
                        help="Override the general console logging level")
    parser.add_argument("--qobuz-log-level", type=str.upper, choices=("DEBUG", "INFO", "WARNING", "ERROR"),
                        help="Override Qobuz proxy console logging level")
    parser.add_argument("--quiet-qobuz", action="store_true", help="Deprecated alias for --qobuz-log-level WARNING")
    try:
        asyncio.run(run(parser.parse_args()))
    except Exception:
        if active_logging() is None:
            raise  # Invalid logging configuration: retain the direct startup traceback.
        log.exception("Loudness stopped unexpectedly.")
        sys.exit(1)
