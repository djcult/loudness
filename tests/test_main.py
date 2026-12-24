import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from main import orchestrate


class IntegratedTest(unittest.IsolatedAsyncioTestCase):
    async def test_quit_stops_renderer_and_state_observer(self):
        stopped = asyncio.Event()
        observer_stopped = asyncio.Event()
        shutdown = asyncio.Event()

        async def renderer():
            await shutdown.wait()
            stopped.set()

        async def observer():
            try:
                await asyncio.Future()
            finally:
                observer_stopped.set()

        app = SimpleNamespace(run=renderer, _shutdown_event=shutdown)
        player = SimpleNamespace(observe=observer)
        with patch("main.read_commands", AsyncMock(return_value=True)):
            await asyncio.wait_for(orchestrate(app, player), 2)
        self.assertTrue(stopped.is_set())
        self.assertTrue(observer_stopped.is_set())

    async def test_console_eof_leaves_renderer_running(self):
        shutdown = asyncio.Event()
        player = SimpleNamespace(observe=shutdown.wait)
        app = SimpleNamespace(run=shutdown.wait, _shutdown_event=shutdown)
        with patch("main.read_commands", AsyncMock(return_value=False)):
            task = asyncio.create_task(orchestrate(app, player))
            await asyncio.sleep(.02)
            self.assertFalse(task.done())
            shutdown.set()
            await asyncio.wait_for(task, 2)


    async def test_optional_display_stops_with_player(self):
        shutdown = asyncio.Event()
        display_started = asyncio.Event()
        display_stopped = asyncio.Event()

        async def display(player, config_path=None):
            try:
                display_started.set()
                await asyncio.Future()
            finally:
                display_stopped.set()

        async def console(command):
            await display_started.wait()
            return True

        app = SimpleNamespace(run=shutdown.wait, _shutdown_event=shutdown)
        player = SimpleNamespace(observe=shutdown.wait)
        with patch("main.read_commands", side_effect=console), patch(
                "streamdeck_endpoint.run_streamdeck", side_effect=display):
            await asyncio.wait_for(orchestrate(app, player, streamdeck=True), 2)
        self.assertTrue(display_stopped.is_set())
