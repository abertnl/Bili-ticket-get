"""跨演出下单的目标隔离、订单确认与付款状态回归测试。"""

import asyncio
from unittest.mock import AsyncMock, patch

from app.bili import ticket
from app.config import AppConfig
from app.grab_models import AttemptOutcome, TicketTarget
from app.grab_order import OrderExecutor
from tests.helpers import FakeBiliClient, GrabberTestCase, make_context, ok_prepare


class MultiTargetOrderTests(GrabberTestCase):
    async def asyncSetUp(self) -> None:
        self.config = AppConfig.model_validate({
            **self.make_config().model_dump(),
            "return_monitor_enabled": True,
            "return_monitor_continue_after_success": True,
            "return_monitor_targets": [{"project_id": 999, "screen_id": 200, "sku_id": 300}],
            "monitor_end_time": self.future_time(),
        })
        self.ctx = make_context(self.config, client=FakeBiliClient(self.config.cookie))
        self.executor = OrderExecutor(self.ctx, AsyncMock(return_value=False))
        self.buyers = [ticket.Buyer(1, "Alice", "1", "id")]
        self.first = TicketTarget(
            200, 300, "A票档", 6800, project_id=100, project_name="演出A", screen_name="场次A"
        )
        self.second = TicketTarget(
            200, 300, "B票档", 9800, project_id=999, project_name="演出B", screen_name="场次B"
        )
        self.prepare = self.enterContext(patch(
            "app.grab_order.ticket.prepare_order", new=AsyncMock(return_value=ok_prepare())
        ))
        self.create = self.enterContext(patch(
            "app.grab_order.ticket.create_order", new=AsyncMock()
        ))
        self.qrcode = self.enterContext(patch(
            "app.grab_order.ticket.get_pay_qrcode_url", new=AsyncMock(return_value="https://pay.example/qr")
        ))
        self.notify = self.enterContext(patch(
            "app.grab_order.notify.send_all", new=AsyncMock()
        ))

    async def _confirm_first_order(self) -> None:
        self.create.return_value = ticket.CreateResult(0, "下单成功", order_id="ORDER-A")
        result = await self.executor.attempt(self.buyers, self.first, {})
        self.assertIs(result.outcome, AttemptOutcome.SUCCESS)

    async def test_cross_project_attempts_do_not_share_token_or_price(self) -> None:
        self.prepare.side_effect = [ok_prepare("token-A", "ptoken-A"), ok_prepare("token-B", "ptoken-B")]
        self.create.return_value = ticket.CreateResult(100001, "系统繁忙")

        await self.executor.attempt(self.buyers, self.first, {})
        await self.executor.attempt(self.buyers, self.second, {})

        self.assertEqual([call.args[1:4] for call in self.prepare.await_args_list], [(100, 200, 300), (999, 200, 300)])
        self.assertEqual([call.args[1:4] for call in self.create.await_args_list], [(100, 200, 300), (999, 200, 300)])
        self.assertEqual([call.args[5] for call in self.create.await_args_list], ["token-A", "token-B"])
        self.assertEqual([call.args[7] for call in self.create.await_args_list], [6800, 9800])
        self.assertEqual([call.kwargs["ptoken"] for call in self.create.await_args_list], ["ptoken-A", "ptoken-B"])

    async def test_each_confirmed_order_keeps_its_payment_details_and_target(self) -> None:
        self.create.side_effect = [
            ticket.CreateResult(0, "下单成功", order_id="ORDER-A"),
            ticket.CreateResult(0, "下单成功", order_id="ORDER-B"),
        ]
        self.qrcode.side_effect = ["https://pay.example/qr-A", RuntimeError("QR unavailable")]

        first_result = await self.executor.attempt(self.buyers, self.first, {})
        second_result = await self.executor.attempt(self.buyers, self.second, {})

        self.assertIs(first_result.outcome, AttemptOutcome.SUCCESS)
        self.assertIs(second_result.outcome, AttemptOutcome.SUCCESS)
        first, second = self.ctx.status.orders
        self.assertEqual([first["order_id"], second["order_id"]], ["ORDER-A", "ORDER-B"])
        self.assertEqual([first["project_id"], second["project_id"]], [100, 999])
        self.assertEqual(first["pay_qrcode_url"], "https://pay.example/qr-A")
        self.assertEqual(second["pay_qrcode_url"], "")
        self.assertEqual(first["payment_url"], ticket.get_order_detail_url("ORDER-A"))
        self.assertEqual(second["payment_url"], ticket.get_order_detail_url("ORDER-B"))
        self.assertEqual(self.ctx.status.pay_qrcode_url, "")
        self.assertEqual(len(self.ctx.status.target_results), 2)
        for call, target in zip(self.notify.await_args_list, [self.first, self.second]):
            body = call.kwargs["body"]
            for label in [target.project_name, target.screen_name, target.desc, str(target.project_id)]:
                self.assertIn(label, body)

    async def test_prepare_pending_order_does_not_complete_another_target(self) -> None:
        await self._confirm_first_order()
        self.prepare.return_value = ticket.PrepareResult(100048, "你有尚未完成订单，请先支付")

        result = await self.executor.attempt(self.buyers, self.second, {})

        self.assertIs(result.outcome, AttemptOutcome.RETRY)
        self.assertGreaterEqual(result.retry_delay, self.config.monitor_interval_ms / 1000.0)
        self.assertIn("支付", self.ctx.status.last_message)
        self.assertEqual(self.create.await_count, 1)
        self.assertEqual([order["order_id"] for order in self.ctx.status.orders], ["ORDER-A"])
        self.assertEqual([row["project_id"] for row in self.ctx.status.target_results], [100])

    async def test_create_pending_order_with_an_id_does_not_complete_current_target(self) -> None:
        await self._confirm_first_order()
        self.create.return_value = ticket.CreateResult(100048, "存在待支付订单", order_id="ORDER-A")

        result = await self.executor.attempt(self.buyers, self.second, {})

        self.assertIs(result.outcome, AttemptOutcome.RETRY)
        self.assertGreaterEqual(result.retry_delay, self.config.monitor_interval_ms / 1000.0)
        self.assertEqual([order["order_id"] for order in self.ctx.status.orders], ["ORDER-A"])
        self.assertEqual([row["project_id"] for row in self.ctx.status.target_results], [100])
        self.assertEqual(self.notify.await_count, 1)

    async def test_success_with_a_previous_targets_order_id_waits_without_duplicate_record(self) -> None:
        await self._confirm_first_order()

        result = await self.executor.attempt(self.buyers, self.second, {})

        self.assertIs(result.outcome, AttemptOutcome.RETRY)
        self.assertGreaterEqual(result.retry_delay, self.config.monitor_interval_ms / 1000.0)
        self.assertEqual([order["project_id"] for order in self.ctx.status.orders], [100])
        self.assertEqual([row["project_id"] for row in self.ctx.status.target_results], [100])
        self.assertEqual(self.notify.await_count, 1)

    async def test_repeated_confirmation_for_same_target_is_not_recorded_twice(self) -> None:
        await self._confirm_first_order()

        result = await self.executor.attempt(self.buyers, self.first, {})

        self.assertIs(result.outcome, AttemptOutcome.SUCCESS)
        self.assertEqual(len(self.ctx.status.orders), 1)
        self.assertEqual(len(self.ctx.status.target_results), 1)
        self.assertEqual(self.notify.await_count, 1)

    async def test_success_without_order_id_stops_with_previous_orders_intact(self) -> None:
        await self._confirm_first_order()
        self.create.return_value = ticket.CreateResult(0, "下单成功")

        result = await self.executor.attempt(self.buyers, self.second, {})

        self.assertIs(result.outcome, AttemptOutcome.STOP)
        self.assertIn("待核实", self.ctx.status.finished_reason)
        self.assertEqual([order["order_id"] for order in self.ctx.status.orders], ["ORDER-A"])
        self.assertEqual([row["project_id"] for row in self.ctx.status.target_results], [100])
        self.assertTrue(self.ctx.status.success)

    async def test_legacy_success_without_order_id_keeps_existing_behavior(self) -> None:
        self.config.return_monitor_continue_after_success = False
        self.create.return_value = ticket.CreateResult(0, "下单成功")

        result = await self.executor.attempt(self.buyers, self.first, {})

        self.assertIs(result.outcome, AttemptOutcome.SUCCESS)
        self.assertTrue(self.ctx.status.success)
        self.assertEqual(self.ctx.status.finished_reason, "订单已生成")
        self.assertEqual(self.ctx.status.orders, [])

    async def test_cancellation_during_payment_lookup_preserves_confirmed_order(self) -> None:
        entered = asyncio.Event()

        async def slow_payment(*args):
            entered.set()
            await asyncio.Future()

        self.create.return_value = ticket.CreateResult(0, "下单成功", order_id="ORDER-A")
        self.qrcode.side_effect = slow_payment
        task = asyncio.create_task(self.executor.attempt(self.buyers, self.first, {}))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            self.assertEqual([order["order_id"] for order in self.ctx.status.orders], ["ORDER-A"])
            self.assertEqual([row["project_id"] for row in self.ctx.status.target_results], [100])
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(self.ctx.status.orders[0]["payment_url"], ticket.get_order_detail_url("ORDER-A"))
        self.assertEqual(self.ctx.status.orders[0]["pay_qrcode_url"], "")

    async def test_deadline_crossed_during_prepare_prevents_create(self) -> None:
        async def delayed_prepare(*args):
            self.ctx.clock.remaining_seconds = lambda deadline: -1
            return ok_prepare()

        self.prepare.side_effect = delayed_prepare

        result = await self.executor.attempt(self.buyers, self.first, {})

        self.assertIs(result.outcome, AttemptOutcome.STOP)
        self.assertEqual(self.ctx.status.finished_reason, "达到监控截止时间")
        self.create.assert_not_awaited()
        self.assertEqual(self.ctx.status.effective_order_attempts, 0)

    async def test_create_already_sent_is_recorded_even_if_deadline_passes(self) -> None:
        async def create_after_deadline(*args, **kwargs):
            self.ctx.clock.remaining_seconds = lambda deadline: -1
            return ticket.CreateResult(0, "下单成功", order_id="ORDER-A")

        self.create.side_effect = create_after_deadline

        result = await self.executor.attempt(self.buyers, self.first, {})

        self.assertIs(result.outcome, AttemptOutcome.SUCCESS)
        self.assertEqual([order["order_id"] for order in self.ctx.status.orders], ["ORDER-A"])
