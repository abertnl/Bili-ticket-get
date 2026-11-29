"""监控、复检与退避共用调度时间，并在等待前广播实际状态。"""

import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.bili import ticket
from app.config import AppConfig
from app.grab_models import GrabPhase
from app.grab_monitor import ReturnTicketMonitor
from tests.helpers import make_context


class MonitorSchedulingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.config = AppConfig(
            project_id=100, screen_id=200, sku_id=300,
            return_monitor_enabled=True, monitor_interval_ms=5000,
        )
        self.ctx = make_context(self.config, client=object())
        self.monitor = ReturnTicketMonitor(self.ctx)
        self.project = ticket.Project(100, "show", [
            ticket.Screen(200, "screen", [ticket.TicketSku(300, "ticket", 8800, "销售中", 1)]),
        ])
        self.now = 0.0
        self.end_at = 60.0
        self.deadline = datetime.now().astimezone() + timedelta(seconds=60)
        self.ctx.clock.remaining_seconds = lambda deadline: self.end_at - self.now
        self.events = []
        self.ctx.emit_status = lambda: self.events.append(self.ctx.status.to_dict())
        self.waits = []
        self.requests = []

        async def sleep(delay):
            self.waits.append((delay, self.ctx.status.to_dict(), self.events[-1] if self.events else None))
            self.now += delay

        async def get_project(client, project_id):
            self.requests.append((self.now, self.ctx.status.to_dict(), self.events[-1] if self.events else None))
            return self.project

        self.enterContext(patch("app.grab_monitor.time", SimpleNamespace(monotonic=lambda: self.now)))
        self.sleep = self.enterContext(patch("app.grab_monitor.asyncio.sleep", side_effect=sleep))
        self.get_project = self.enterContext(patch(
            "app.grab_monitor.ticket.get_project", new=AsyncMock(side_effect=get_project),
        ))

    async def test_overlapping_order_pause_only_waits_for_remaining_monitor_interval(self) -> None:
        await self.monitor.wait_for_return_ticket(self.deadline)
        self.now = 2.0
        self.monitor.defer_next_check(2.0, reason="下单退避")

        await self.monitor.wait_for_return_ticket(self.deadline)

        self.assertEqual([at for at, _, _ in self.requests], [0.0, 5.0])
        self.sleep.assert_awaited_once_with(3.0)

    async def test_longer_order_cooldown_extends_existing_monitor_interval(self) -> None:
        await self.monitor.wait_for_return_ticket(self.deadline)
        self.now = 1.0
        self.monitor.defer_next_check(8.0, reason="下单请求过频", rate_limited=True)
        self.now = 3.0

        await self.monitor.wait_for_return_ticket(self.deadline)

        self.assertEqual([at for at, _, _ in self.requests], [0.0, 9.0])
        self.sleep.assert_awaited_once_with(6.0)
        _, state, broadcast = self.waits[0]
        self.assertEqual(state["phase"], GrabPhase.RATE_LIMIT_COOLDOWN)
        self.assertEqual(state["retry_reason"], "下单请求过频")
        self.assertEqual(state["retry_delay_ms"], 6000)
        self.assertEqual(broadcast, state)

    async def test_normal_monitor_wait_replaces_old_burst_state_before_sleep(self) -> None:
        await self.monitor.wait_for_return_ticket(self.deadline)
        self.ctx.set_phase(GrabPhase.RETURN_BURST)
        self.ctx.status.retry_reason = "接口返回可重试"
        self.ctx.status.retry_delay_ms = 100
        self.now = 2.0

        await self.monitor.wait_for_return_ticket(self.deadline)

        _, state, broadcast = self.waits[0]
        self.assertEqual(state["phase"], GrabPhase.SOLD_OUT_MONITOR)
        self.assertNotEqual(state["retry_reason"], "接口返回可重试")
        self.assertEqual(state["retry_delay_ms"], 3000)
        self.assertEqual(state["effective_delay_ms"], 3000)
        self.assertEqual(broadcast, state)
        _, request_state, request_broadcast = self.requests[-1]
        self.assertEqual(request_state["retry_reason"], "")
        self.assertEqual(request_state["retry_delay_ms"], 0)
        self.assertEqual(request_state["effective_delay_ms"], 0)
        self.assertEqual(request_broadcast, request_state)

    async def test_rate_limited_refresh_keeps_cooldown_when_reentering_monitor(self) -> None:
        self.config.monitor_interval_ms = 1000
        self.config.rate_limit_backoff_ms = 4000
        self.ctx.set_phase(GrabPhase.RETURN_BURST)
        self.get_project.side_effect = RuntimeError("HTTP 429")
        self.assertEqual(await self.monitor.refresh_return_targets(self.deadline), [])
        self.now = 1.0
        self.get_project.side_effect = None
        self.get_project.return_value = self.project

        await self.monitor.wait_for_return_ticket(self.deadline)

        self.sleep.assert_awaited_once_with(3.0)
        _, state, broadcast = self.waits[0]
        self.assertEqual(state["phase"], GrabPhase.RATE_LIMIT_COOLDOWN)
        self.assertEqual(state["retry_delay_ms"], 3000)
        self.assertTrue(state["retry_reason"])
        self.assertEqual(broadcast, state)
        self.assertEqual(self.ctx.status.phase, GrabPhase.SOLD_OUT_MONITOR)
        self.assertEqual(self.ctx.status.retry_reason, "")
        self.assertEqual(self.ctx.status.effective_delay_ms, 0)

    async def test_empty_refresh_does_not_replay_its_already_consumed_wait(self) -> None:
        self.config.monitor_interval_ms = 1000
        self.monitor.defer_next_check(4.0, reason="下单退避")
        self.project.screens[0].skus[0].num = 0
        self.project.screens[0].skus[0].sale_flag = "已售罄"
        self.assertEqual(await self.monitor.refresh_return_targets(self.deadline), [])
        self.project.screens[0].skus[0].num = 1
        self.project.screens[0].skus[0].sale_flag = "销售中"

        await self.monitor.wait_for_return_ticket(self.deadline)

        self.assertEqual([at for at, _, _ in self.requests], [4.0, 5.0])
        self.assertEqual([call.args[0] for call in self.sleep.await_args_list], [4.0, 1.0])

    async def test_deferred_wait_stops_at_deadline_without_requesting_stock(self) -> None:
        self.end_at = 3.0
        self.monitor.defer_next_check(10.0, reason="请求过频", rate_limited=True)

        targets = await self.monitor.wait_for_return_ticket(self.deadline)

        self.assertEqual(targets, [])
        self.sleep.assert_awaited_once_with(3.0)
        self.get_project.assert_not_awaited()
        self.assertEqual(self.ctx.status.finished_reason, "达到监控截止时间")
        _, state, broadcast = self.waits[0]
        self.assertEqual(state["retry_delay_ms"], 3000)
        self.assertEqual(state["effective_delay_ms"], 3000)
        self.assertEqual(broadcast, state)

    async def test_cancellation_during_scheduled_wait_prevents_request(self) -> None:
        self.monitor.defer_next_check(10.0, reason="请求过频", rate_limited=True)
        self.sleep.side_effect = asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await self.monitor.wait_for_return_ticket(self.deadline)

        self.get_project.assert_not_awaited()

    async def test_expired_cooldown_does_not_delay_or_publish_stale_retry(self) -> None:
        self.monitor.defer_next_check(2.0, reason="请求过频", rate_limited=True)
        self.now = 3.0

        await self.monitor.wait_for_return_ticket(self.deadline)

        self.sleep.assert_not_awaited()
        _, state, broadcast = self.requests[0]
        self.assertEqual(state["phase"], GrabPhase.SOLD_OUT_MONITOR)
        self.assertEqual(state["retry_reason"], "")
        self.assertEqual(state["retry_delay_ms"], 0)
        self.assertEqual(state["effective_delay_ms"], 0)
        self.assertEqual(broadcast, state)


class MonitorRotationAndAdaptiveIntervalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.now = 0.0
        self.enterContext(patch("app.grab_monitor.time", SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch("app.grab_monitor.asyncio.sleep", new=AsyncMock()))
        self.deadline = datetime.now().astimezone() + timedelta(hours=2)

    def _project(self, project_id: int, sale_flag: str = "已售罄", num: int = 0) -> ticket.Project:
        return ticket.Project(project_id, f"show-{project_id}", [
            ticket.Screen(200, "screen", [ticket.TicketSku(300, "ticket", 8800, sale_flag, num)]),
        ])

    async def test_preferred_project_is_checked_once_before_rotation_resumes(self) -> None:
        config = AppConfig(
            project_id=100, screen_id=200, sku_id=300, return_monitor_enabled=True,
            return_monitor_targets=[{"project_id": 101, "screen_id": 200, "sku_id": 300}],
        )
        ctx = make_context(config, client=object())
        monitor = ReturnTicketMonitor(ctx)
        queried = []

        async def get_project(client, project_id):
            queried.append(project_id)
            return self._project(project_id)

        with patch("app.grab_monitor.ticket.get_project", new=AsyncMock(side_effect=get_project)):
            await monitor._check_next_project(self.deadline, "monitor_check")
            monitor.prefer_project_once(100)
            for _ in range(3):
                await monitor._check_next_project(self.deadline, "monitor_check")

        self.assertEqual(queried, [100, 100, 101, 100])

    async def test_adaptive_interval_speeds_up_active_window_and_slows_long_tail(self) -> None:
        config = AppConfig(
            project_id=100, screen_id=200, sku_id=300, return_monitor_enabled=True,
            monitor_interval_ms=5000,
        )
        ctx = make_context(config, client=object())
        monitor = ReturnTicketMonitor(ctx)
        self.assertEqual(monitor._monitor_interval(), 5.0)

        config.adaptive_monitor_enabled = True
        with patch("app.grab_monitor.random.uniform", return_value=1.0):
            self.assertEqual(monitor._monitor_interval(), 3.0)
            self.now = 31 * 60.0
            self.assertEqual(monitor._monitor_interval(), 15.0)

            with patch(
                "app.grab_monitor.ticket.get_project",
                new=AsyncMock(return_value=self._project(100, "销售中", 1)),
            ):
                await monitor._check_next_project(self.deadline, "monitor_check")
            self.assertEqual(monitor._monitor_interval(), 3.0)
            self.now += 5 * 60.0
            self.assertEqual(monitor._monitor_interval(), 15.0)

            config.start_time = (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(timespec="seconds")
            self.assertEqual(monitor._monitor_interval(), 3.0)
            config.start_time = (datetime.now().astimezone() - timedelta(minutes=40)).isoformat(timespec="seconds")
            self.assertEqual(monitor._monitor_interval(), 15.0)
