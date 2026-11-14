"""风控失败不应终止抢票任务。"""

from __future__ import annotations

import asyncio
import contextlib
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.grabber import Grabber

from tests.helpers import FakeBiliClient, GrabberTestCase


class GrabberRiskTests(GrabberTestCase):
    async def test_manual_captcha_is_announced_only_when_challenge_is_ready(self) -> None:
        snapshots = []
        ready = asyncio.Event()

        def on_event(event):
            if event.get("type") == "status":
                pending = grabber.captcha_pending()
                snapshots.append((event["waiting_captcha"], pending))
                if event["waiting_captcha"] and pending:
                    ready.set()

        grabber = Grabber(self.make_config(), on_event=on_event)
        grabber._client = FakeBiliClient("cookie")
        grabber._client.set_cookie = Mock()
        registering = asyncio.Event()
        release_register = asyncio.Event()

        async def register(*args):
            registering.set()
            await release_register.wait()
            return {
                "type": "geetest",
                "geetest": {"gt": "gt-test", "challenge": "challenge-test"},
                "token": "token-test",
            }

        extra = {}
        with (
            patch.object(grabber.risk, "_register", side_effect=register),
            patch.object(grabber.risk, "_validate", new=AsyncMock(return_value="grisk-id")),
            patch("app.grabber.notify.send_all", new=AsyncMock()),
        ):
            task = asyncio.create_task(grabber._handle_risk("v-voucher", extra))
            try:
                await asyncio.wait_for(registering.wait(), timeout=1)
                self.assertFalse(grabber.status.waiting_captcha)
                self.assertIsNone(grabber.captcha_pending())
                release_register.set()
                await asyncio.wait_for(ready.wait(), timeout=1)
                self.assertEqual(grabber.captcha_pending(), {"gt": "gt-test", "challenge": "challenge-test"})
                self.assertTrue(grabber.submit_captcha("validate", "seccode"))
                self.assertTrue(await asyncio.wait_for(task, timeout=1))
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        self.assertEqual(extra["gaia_vtoken"], "grisk-id")
        self.assertTrue(all(pending for waiting, pending in snapshots if waiting))
        self.assertEqual(snapshots[-1], (False, None))

    async def test_manual_captcha_timeout_broadcasts_cleared_state(self) -> None:
        snapshots = []
        grabber = Grabber(self.make_config(), on_event=lambda event: snapshots.append(event))
        grabber._client = FakeBiliClient("cookie")
        grabber.solver.timeout = 0
        registration = {
            "type": "geetest",
            "geetest": {"gt": "gt-test", "challenge": "challenge-test"},
            "token": "token-test",
        }

        with (
            patch.object(grabber.risk, "_register", new=AsyncMock(return_value=registration)),
            patch("app.grabber.notify.send_all", new=AsyncMock()),
        ):
            self.assertFalse(await grabber._handle_risk("v-voucher", {}))

        states = [event["waiting_captcha"] for event in snapshots if event["type"] == "status"]
        self.assertIn(True, states)
        self.assertFalse(states[-1])
        self.assertIsNone(grabber.captcha_pending())
        self.assertFalse(grabber.submit_captcha("expired", "expired"))

    async def test_manual_captcha_cancellation_broadcasts_cleared_state(self) -> None:
        snapshots = []
        ready = asyncio.Event()

        def on_event(event):
            if event.get("type") == "status":
                snapshots.append(event["waiting_captcha"])
                if event["waiting_captcha"]:
                    ready.set()

        grabber = Grabber(self.make_config(), on_event=on_event)
        grabber._client = FakeBiliClient("cookie")
        registration = {
            "type": "geetest",
            "geetest": {"gt": "gt-test", "challenge": "challenge-test"},
            "token": "token-test",
        }
        with (
            patch.object(grabber.risk, "_register", new=AsyncMock(return_value=registration)),
            patch("app.grabber.notify.send_all", new=AsyncMock()),
        ):
            task = asyncio.create_task(grabber._handle_risk("v-voucher", {}))
            try:
                await asyncio.wait_for(ready.wait(), timeout=1)
                self.assertIsNotNone(grabber.captcha_pending())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        self.assertFalse(snapshots[-1])
        self.assertFalse(grabber.status.waiting_captcha)
        self.assertIsNone(grabber.captcha_pending())
        self.assertFalse(grabber.submit_captcha("cancelled", "cancelled"))

    async def test_risk_exception_returns_false_and_clears_waiting_captcha(self) -> None:
        grabber = Grabber(self.make_config())
        grabber._client = FakeBiliClient("cookie")
        grabber.risk.handle = AsyncMock(side_effect=RuntimeError("rrocr unavailable"))

        with patch("app.grabber.notify.send_all", new=AsyncMock()) as send_all:
            result = await grabber._handle_risk("v-voucher", {})

        self.assertFalse(result)
        self.assertFalse(grabber.status.waiting_captcha)
        send_all.assert_awaited_once()

    async def test_manual_captcha_notification_is_sent_only_once_per_run(self) -> None:
        grabber = Grabber(self.make_config())
        grabber._client = FakeBiliClient("cookie")
        grabber.risk.handle = AsyncMock(side_effect=RuntimeError("failed"))

        with patch("app.grabber.notify.send_all", new=AsyncMock()) as send_all:
            await grabber._handle_risk("v-voucher", {})
            await grabber._handle_risk("v-voucher", {})

        send_all.assert_awaited_once()

    async def test_risk_success_returns_gaia_vtoken(self) -> None:
        grabber = Grabber(self.make_config())
        grabber._client = FakeBiliClient("cookie")
        grabber.risk.handle = AsyncMock(return_value="grisk-id")
        extra = {}

        with patch("app.grabber.notify.send_all", new=AsyncMock()):
            result = await grabber._handle_risk("v-voucher", extra)

        self.assertTrue(result)
        self.assertEqual(extra["gaia_vtoken"], "grisk-id")
        self.assertFalse(grabber.status.waiting_captcha)


if __name__ == "__main__":
    unittest.main()
