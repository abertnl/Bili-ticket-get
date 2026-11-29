"""回流调度的截止时间、冲刺恢复及结束状态回归测试。"""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, patch

from app.bili import ticket
from app.grab_clock import GrabClock
from app.grab_models import GrabPhase, TicketTarget
from app.grabber import Grabber
from tests.helpers import FakeBiliClient, GrabberTestCase, ok_prepare


class GrabTransitionTests(GrabberTestCase):
    def setUp(self) -> None:
        self.config = self.make_config()
        self.config.return_monitor_enabled = True
        self.config.monitor_end_time = self.future_time()
        self.config.payment_link_enabled = False
        self.config.interval_ms = 1000
        self.events = []
        self.grabber = Grabber(self.config, on_event=self.events.append)
        self.grabber._client = FakeBiliClient(self.config.cookie)
        self.target = TicketTarget(200, 300, "vip", 8800, project_id=100)
        self.buyers = [ticket.Buyer(1, "Alice", "13800000000", "id")]
        self.deadline = datetime.now().astimezone() + timedelta(minutes=5)
        self.now = 0.0
        self.remaining = 60.0
        self.sleep_delays = []

        async def sleep(delay):
            self.sleep_delays.append(delay)
            self.now += delay

        self.sleep = self.enterContext(patch("app.grabber.asyncio.sleep", side_effect=sleep))
        self.enterContext(patch.object(
            GrabClock, "remaining_seconds", new=lambda clock, deadline: self.remaining - self.now,
        ))
        self.prepare = self.enterContext(patch(
            "app.grabber.ticket.prepare_order", new=AsyncMock(return_value=ok_prepare()),
        ))
        self.create = self.enterContext(patch("app.grabber.ticket.create_order", new=AsyncMock()))
        self.enterContext(patch("app.grabber.notify.send_all", new=AsyncMock()))
        self.enterContext(patch("app.grabber.BiliClient", FakeBiliClient))
        self.enterContext(patch("app.grabber.ticket.get_buyers", new=AsyncMock(return_value=self.buyers)))
        project = ticket.Project(100, "show", screens=[
            ticket.Screen(200, "screen", skus=[ticket.TicketSku(300, "vip", 8800, "销售中", 1)]),
        ])
        self.enterContext(patch("app.grabber.ticket.get_project", new=AsyncMock(return_value=project)))
        telemetry_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("app.grabber.TELEMETRY_DIR", Path(telemetry_dir)))

    async def run_order_loop(self) -> None:
        await self.grabber._run_order_loop(self.buyers, self.target, self.deadline)

    async def test_rate_limit_retry_resumes_initial_burst(self) -> None:
        request_phases = []

        async def create(*args, **kwargs):
            request_phases.append(self.grabber.status.phase)
            if len(request_phases) == 1:
                return ticket.CreateResult(code=429, message="请求过频")
            return ticket.CreateResult(code=0, message="成功", order_id="order-1")

        self.create.side_effect = create
        await self.run_order_loop()

        self.assertEqual(request_phases, [GrabPhase.START_BURST, GrabPhase.START_BURST])
        self.assertGreaterEqual(self.now, self.config.rate_limit_backoff_ms / 1000)
        self.assertTrue(self.grabber.status.success)

    async def test_captcha_retry_resumes_return_burst(self) -> None:
        self.config.max_attempts = 4
        self.config.sold_out_burst_attempts = 3
        request_phases = []
        results = iter([
            ticket.CreateResult(code=100009, message="库存不足"),
            ticket.CreateResult(code=100009, message="库存不足"),
            ticket.CreateResult(code=100044, message="需要验证", v_voucher="voucher"),
            ticket.CreateResult(code=0, message="成功", order_id="order-1"),
        ])

        async def create(*args, **kwargs):
            request_phases.append(self.grabber.status.phase)
            return next(results)

        self.create.side_effect = create
        with (
            patch.object(self.grabber._monitor, "wait_for_return_ticket", new=AsyncMock(return_value=[self.target])),
            patch.object(self.grabber.risk, "handle", new=AsyncMock(return_value="validated")) as solve,
        ):
            await self.run_order_loop()

        solve.assert_awaited_once()
        self.assertEqual(request_phases, [
            GrabPhase.START_BURST, GrabPhase.START_BURST,
            GrabPhase.RETURN_BURST, GrabPhase.RETURN_BURST,
        ])
        self.assertTrue(any(event.get("phase") == "captcha" for event in self.events))
        self.assertEqual(self.create.await_args.kwargs["extra_params"], {"gaia_vtoken": "validated"})
        self.assertTrue(self.grabber.status.success)

    async def test_captcha_success_at_burst_limit_returns_to_monitor_without_cooldown(self) -> None:
        self.config.max_attempts = 4
        self.config.sold_out_burst_attempts = 1
        self.create.side_effect = [
            ticket.CreateResult(code=100009, message="库存不足"),
            ticket.CreateResult(code=100009, message="库存不足"),
            ticket.CreateResult(code=100044, message="需要验证", v_voucher="voucher"),
            ticket.CreateResult(code=0, message="成功", order_id="order-1"),
        ]
        after_captcha_waits = []

        async def sleep(delay):
            if self.create.await_count == 3:
                after_captcha_waits.append(self.grabber.status.phase)
            self.now += delay

        self.sleep.side_effect = sleep
        with patch.object(self.grabber.risk, "handle", new=AsyncMock(return_value="validated")) as solve:
            await self.run_order_loop()

        solve.assert_awaited_once()
        self.assertEqual(after_captcha_waits, [GrabPhase.SOLD_OUT_MONITOR])
        self.assertEqual(self.create.await_count, 4)
        self.assertTrue(self.grabber.status.success)

    async def test_failed_captcha_waits_in_cooldown_before_resuming_burst(self) -> None:
        self.create.side_effect = [
            ticket.CreateResult(code=100044, message="需要验证", v_voucher="voucher"),
            ticket.CreateResult(code=0, message="成功", order_id="order-1"),
        ]
        wait_states = []

        async def sleep(delay):
            wait_states.append((self.grabber.status.phase, self.grabber.status.retry_reason))
            self.now += delay

        self.sleep.side_effect = sleep
        with patch.object(self.grabber.risk, "handle", new=AsyncMock(side_effect=RuntimeError("验证失败"))):
            await self.run_order_loop()

        self.assertEqual(wait_states, [(GrabPhase.RATE_LIMIT_COOLDOWN, "风控处理失败")])
        self.assertGreaterEqual(self.now, self.config.rate_limit_backoff_ms / 1000)
        self.assertTrue(self.grabber.status.success)

    async def test_rate_limit_wait_is_capped_at_monitor_deadline(self) -> None:
        self.remaining = 0.2
        self.create.return_value = ticket.CreateResult(code=429, message="请求过频")

        await self.run_order_loop()

        self.assertEqual(self.sleep_delays, [0.2])
        self.prepare.assert_awaited_once()
        self.create.assert_awaited_once()
        self.assertEqual(self.grabber.status.finished_reason, "达到监控截止时间")

    async def test_sold_out_retry_wait_is_capped_at_monitor_deadline(self) -> None:
        self.remaining = 0.2
        self.create.return_value = ticket.CreateResult(code=100009, message="库存不足")

        await self.run_order_loop()

        self.assertEqual(self.sleep_delays, [0.2])
        self.prepare.assert_awaited_once()
        self.create.assert_awaited_once()
        self.assertEqual(self.grabber.status.finished_reason, "达到监控截止时间")

    def assert_finished_without_wait(self, reason: str) -> None:
        status = self.grabber.status
        self.assertIs(status.phase, GrabPhase.FINISHED)
        self.assertFalse(status.running)
        self.assertEqual(status.finished_reason, reason)
        self.assertEqual(status.retry_reason, "")
        self.assertEqual(status.retry_delay_ms, 0)
        self.assertEqual(status.effective_delay_ms, 0)
        final_event = [event for event in self.events if event["type"] == "status"][-1]
        self.assertEqual(final_event["phase"], "finished")
        self.assertEqual(final_event["retry_reason"], "")
        self.assertEqual(final_event["retry_delay_ms"], 0)
        self.assertEqual(final_event["effective_delay_ms"], 0)
        self.assertEqual(self.grabber.report()["phase"], "finished")
        self.assertEqual(self.grabber.report()["finished_reason"], reason)

    async def test_deadline_finish_clears_waiting_status_and_report(self) -> None:
        self.remaining = 0.2
        self.create.return_value = ticket.CreateResult(code=429, message="请求过频")

        await self.grabber._run()

        self.assertEqual(self.sleep_delays, [0.2])
        self.assert_finished_without_wait("达到监控截止时间")

    async def test_cancel_during_cooldown_clears_waiting_status_and_report(self) -> None:
        sleeping = asyncio.Event()

        async def pending_sleep(delay):
            sleeping.set()
            await asyncio.Event().wait()

        self.sleep.side_effect = pending_sleep
        self.create.return_value = ticket.CreateResult(code=429, message="请求过频")
        await self.grabber.start()
        try:
            await asyncio.wait_for(sleeping.wait(), timeout=2)
            self.assertIs(self.grabber.status.phase, GrabPhase.RATE_LIMIT_COOLDOWN)
            self.assertGreater(self.grabber.status.effective_delay_ms, 0)
        finally:
            await self.grabber.stop()

        self.create.assert_awaited_once()
        self.assert_finished_without_wait("已手动停止")
