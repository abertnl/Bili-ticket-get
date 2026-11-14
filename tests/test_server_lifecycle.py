"""启动、停止和 WebSocket 重连的并发回归测试。"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import WebSocketDisconnect

from app import server
from app.api_schemas import ConfigUpdate
from app.config import AppConfig
from app.grab_models import GrabberStatus


class _FakeSocket:
    def __init__(self) -> None:
        self.accept = AsyncMock()
        self.send_json = AsyncMock()
        self.receive_text = AsyncMock(side_effect=WebSocketDisconnect())


class ServerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        config = AppConfig(
            cookie="SESSDATA=test; bili_jct=test; DedeUserID=1",
            project_id=100,
            screen_id=200,
            sku_id=300,
            buyer_ids=[1],
        )
        with patch("app.server.load_config", return_value=config):
            self.state = server.AppState()
        self.enterContext(patch.object(server, "state", self.state))
        self.enterContext(patch("app.server.save_config"))
        self.enterContext(patch.object(server.admin_auth, "websocket_authorized", return_value=True))
        self.state.loop = asyncio.get_running_loop()

    async def test_start_uses_one_deep_config_snapshot_for_preflight_and_run(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        checked = []

        async def preflight(config):
            checked.append(config)
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=2)

        grabber = SimpleNamespace(start=AsyncMock())
        with (
            patch("app.server.preflight_grab_config", side_effect=preflight),
            patch("app.server.Grabber", return_value=grabber) as create_grabber,
        ):
            start = asyncio.create_task(server.grab_start())
            await asyncio.wait_for(entered.wait(), timeout=2)
            self.state.config.buyer_ids.append(2)
            await asyncio.wait_for(server.update_config(ConfigUpdate(project_id=999)), timeout=2)
            release.set()
            self.assertEqual(await asyncio.wait_for(start, timeout=2), {"ok": True})

        used_config = create_grabber.call_args.args[0]
        self.assertIs(used_config, checked[0])
        self.assertEqual(used_config.project_id, 100)
        self.assertEqual(used_config.buyer_ids, [1])

    async def test_stop_during_preflight_prevents_later_start(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def preflight(config):
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=2)

        with (
            patch("app.server.preflight_grab_config", side_effect=preflight),
            patch("app.server.Grabber", return_value=SimpleNamespace(start=AsyncMock())) as create_grabber,
        ):
            start = asyncio.create_task(server.grab_start())
            await asyncio.wait_for(entered.wait(), timeout=2)
            self.assertEqual(await asyncio.wait_for(server.grab_stop(), timeout=2), {"ok": True})
            release.set()
            result = await asyncio.wait_for(start, timeout=2)

        self.assertFalse(result["ok"])
        create_grabber.assert_not_called()
        self.assertFalse(self.state.starting)

    async def test_second_start_is_rejected_while_preflight_is_running(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def preflight(config):
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=2)

        with (
            patch("app.server.preflight_grab_config", side_effect=preflight) as check,
            patch("app.server.Grabber", return_value=SimpleNamespace(start=AsyncMock())) as create_grabber,
        ):
            first = asyncio.create_task(server.grab_start())
            await asyncio.wait_for(entered.wait(), timeout=2)
            self.assertFalse((await asyncio.wait_for(server.grab_start(), timeout=2))["ok"])
            release.set()
            self.assertTrue((await asyncio.wait_for(first, timeout=2))["ok"])
        check.assert_awaited_once()
        create_grabber.assert_called_once()

    async def test_cancelled_start_request_cleans_up_preflight(self) -> None:
        entered = asyncio.Event()

        async def preflight(config):
            entered.set()
            await asyncio.wait_for(asyncio.Event().wait(), timeout=2)

        with (
            patch("app.server.preflight_grab_config", side_effect=preflight),
            patch("app.server.Grabber") as create_grabber,
        ):
            start = asyncio.create_task(server.grab_start())
            await asyncio.wait_for(entered.wait(), timeout=2)
            start.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(start, timeout=2)
        create_grabber.assert_not_called()
        self.assertFalse(self.state.starting)
        self.assertIsNone(self.state.start_task)

    async def test_concurrent_stop_requests_finish_before_restart(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        old_grabber = SimpleNamespace(running=True)

        async def stop():
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=2)
            old_grabber.running = False

        old_grabber.stop = AsyncMock(side_effect=stop)
        old_grabber.is_running = lambda: old_grabber.running
        self.state.grabber = old_grabber
        first = asyncio.create_task(server.grab_stop())
        await asyncio.wait_for(entered.wait(), timeout=2)
        second = asyncio.create_task(server.grab_stop())
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(first, timeout=2)
        self.assertFalse((await asyncio.wait_for(server.grab_start(), timeout=2))["ok"])
        release.set()
        self.assertTrue((await asyncio.wait_for(second, timeout=2))["ok"])
        old_grabber.stop.assert_awaited_once()
        with (
            patch("app.server.preflight_grab_config", return_value=None),
            patch("app.server.Grabber", return_value=SimpleNamespace(start=AsyncMock())) as create_grabber,
        ):
            self.assertTrue((await asyncio.wait_for(server.grab_start(), timeout=2))["ok"])
        create_grabber.assert_called_once()

    async def test_shutdown_cancels_pending_preflight(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def preflight(config):
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=2)

        with (
            patch("app.server.preflight_grab_config", side_effect=preflight),
            patch("app.server.Grabber") as create_grabber,
        ):
            async with asyncio.timeout(2), server.lifespan(server.app):
                start = asyncio.create_task(server.grab_start())
                await asyncio.wait_for(entered.wait(), timeout=2)
            release.set()
            self.assertFalse((await asyncio.wait_for(start, timeout=2))["ok"])
        create_grabber.assert_not_called()
        self.assertIsNone(self.state.loop)

    async def test_new_websocket_receives_idle_snapshot(self) -> None:
        websocket = _FakeSocket()
        await asyncio.wait_for(server.ws_endpoint(websocket), timeout=2)
        websocket.send_json.assert_awaited_once_with({"type": "status", **GrabberStatus().to_dict()})

    async def test_reconnected_websocket_receives_finished_payment_snapshot(self) -> None:
        self.state.grabber = SimpleNamespace(status=GrabberStatus(
            success=True,
            order_id="order-123",
            payment_url="https://example.test/pay/order-123",
        ))
        websocket = _FakeSocket()
        await asyncio.wait_for(server.ws_endpoint(websocket), timeout=2)
        websocket.send_json.assert_awaited_once_with({"type": "status", **self.state.grabber.status.to_dict()})

    async def test_initial_snapshot_cannot_overwrite_a_newer_broadcast(self) -> None:
        status = GrabberStatus(running=True, attempts=1)
        self.state.grabber = SimpleNamespace(status=status)
        snapshot_entered, release_snapshot = asyncio.Event(), asyncio.Event()
        update_entered, update_sent, disconnect = asyncio.Event(), asyncio.Event(), asyncio.Event()
        delivered = []

        async def send(payload):
            if payload["attempts"] == 1:
                snapshot_entered.set()
                await asyncio.wait_for(release_snapshot.wait(), timeout=2)
            delivered.append(payload)
            if payload["attempts"] == 2:
                update_sent.set()

        async def receive():
            await asyncio.wait_for(disconnect.wait(), timeout=2)
            raise WebSocketDisconnect()

        original_send = self.state._send_event

        async def send_update(websocket, event):
            update_entered.set()
            await asyncio.wait_for(original_send(websocket, event), timeout=2)

        websocket = _FakeSocket()
        websocket.send_json.side_effect = send
        websocket.receive_text.side_effect = receive
        with patch.object(self.state, "_send_event", side_effect=send_update):
            endpoint = asyncio.create_task(server.ws_endpoint(websocket))
            await asyncio.wait_for(snapshot_entered.wait(), timeout=2)
            status.attempts = 2
            self.state.broadcast({"type": "status", **status.to_dict()})
            await asyncio.wait_for(update_entered.wait(), timeout=2)
            self.assertEqual(delivered, [])
            release_snapshot.set()
            await asyncio.wait_for(update_sent.wait(), timeout=2)
            disconnect.set()
            await asyncio.wait_for(endpoint, timeout=2)
        self.assertEqual([event["attempts"] for event in delivered], [1, 2])
        self.assertNotIn(websocket, self.state.clients)
        self.assertNotIn(websocket, self.state.client_send_locks)
