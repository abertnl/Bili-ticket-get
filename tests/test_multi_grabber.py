"""多目标运行贯穿预热、监控、下单与停止条件的离线回归。"""

from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.bili import ticket
from app.config import MonitorTargetConfig
from app.grab_clock import GrabClock
from app.grabber import Grabber
from tests.helpers import FakeBiliClient, GrabberTestCase, ok_prepare


class MultiGrabberTests(GrabberTestCase):
    def setUp(self) -> None:
        self.config = self.make_config()
        self.config.return_monitor_enabled = True
        self.config.return_monitor_continue_after_success = True
        self.config.monitor_end_time = self.future_time()
        self.config.payment_link_enabled = False
        self.config.max_attempts = 20
        self.config.return_monitor_targets = [
            MonitorTargetConfig(project_id=100, screen_id=201, sku_id=300),
            MonitorTargetConfig(project_id=101, screen_id=200, sku_id=300),
        ]
        self.projects = {
            100: ticket.Project(100, "演出 A", [
                ticket.Screen(200, "周六", [ticket.TicketSku(300, "一档", 10000, "销售中", 5)]),
                ticket.Screen(201, "周日", [ticket.TicketSku(300, "二档", 20000, "销售中", 5)]),
            ]),
            101: ticket.Project(101, "演出 B", [
                ticket.Screen(200, "周六", [ticket.TicketSku(300, "三档", 30000, "销售中", 5)]),
            ]),
        }
        self.events = []
        self.grabber = Grabber(self.config, on_event=self.events.append)
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("app.grabber.TELEMETRY_DIR", Path(directory)))
        self.enterContext(patch("app.grabber.BiliClient", FakeBiliClient))
        self.enterContext(patch("app.grabber.ticket.get_buyers", new=AsyncMock(
            return_value=[ticket.Buyer(1, "姓名", "13800000000", "id")],
        )))
        self.project = self.enterContext(patch("app.grabber.ticket.get_project", new=AsyncMock(
            side_effect=lambda client, pid: self.projects[pid],
        )))
        self.prepare = self.enterContext(patch("app.grabber.ticket.prepare_order", new=AsyncMock(
            return_value=ok_prepare(),
        )))
        self.create = self.enterContext(patch("app.grabber.ticket.create_order", new=AsyncMock(
            side_effect=lambda client, pid, screen, sku, *args, **kwargs: ticket.CreateResult(
                code=0, message="成功", order_id=f"{pid}-{screen}-{sku}",
            ),
        )))
        self.enterContext(patch("app.grabber.notify.send_all", new=AsyncMock()))
        self.enterContext(patch("app.grabber.asyncio.sleep", new=AsyncMock()))

    async def test_successful_targets_are_removed_and_all_orders_retained(self) -> None:
        await self.grabber._run()
        attempts = [call.args[1:4] for call in self.create.await_args_list]
        self.assertCountEqual(attempts, [(100, 200, 300), (100, 201, 300), (101, 200, 300)])
        self.assertEqual(len(attempts), 3)
        prices = {call.args[1:3]: call.args[7] for call in self.create.await_args_list}
        self.assertEqual(prices, {(100, 200): 10000, (100, 201): 20000, (101, 200): 30000})
        self.assertEqual(len(self.grabber.status.orders), 3)
        self.assertEqual(len(self.grabber.status.target_results), 3)
        self.assertEqual(self.grabber.status.finished_reason, "所有目标订单已生成")
        self.assertTrue(any(e.get("running") and len(e.get("orders", [])) == 1 for e in self.events))
        self.assertEqual(self.grabber.report()["orders"], self.grabber.status.orders)

    async def test_stop_on_first_success_remains_available(self) -> None:
        self.config.return_monitor_continue_after_success = False
        await self.grabber._run()
        self.create.assert_awaited_once()
        self.assertEqual(len(self.grabber.status.orders), 1)

    async def test_missing_primary_during_prewarm_does_not_stop_other_targets(self) -> None:
        self.projects[100].screens[0].skus.clear()
        await self.grabber._run()
        self.assertEqual(len(self.grabber.status.orders), 2)
        self.assertEqual(self.grabber.status.finished_reason, "所有目标均已处理")
        self.assertEqual(self.create.await_count, 2)
        self.assertTrue(any(r["status"] == "failed" and r["screen_id"] == 200
                            and r["project_id"] == 100 for r in self.grabber.status.target_results))

    async def test_invalid_primary_price_does_not_stop_other_targets(self) -> None:
        self.projects[100].screens[0].skus[0].price = 0
        await self.grabber._run()
        self.assertEqual(len(self.grabber.status.orders), 2)
        self.assertEqual(self.create.await_count, 2)

    async def test_invalid_extra_target_price_does_not_submit_zero_price(self) -> None:
        self.projects[101].screens[0].skus[0].price = 0
        await self.grabber._run()
        self.assertEqual(len(self.grabber.status.orders), 2)
        self.assertTrue(all(call.args[1] != 101 for call in self.create.await_args_list))
        self.assertEqual(self.grabber.status.finished_reason, "所有目标均已处理")

    async def test_target_specific_failure_does_not_stop_other_targets(self) -> None:
        def create(client, pid, screen, sku, *args, **kwargs):
            if (pid, screen) == (100, 200):
                return ticket.CreateResult(code=100017, message="票种不可售")
            return ticket.CreateResult(code=0, message="成功", order_id=f"{pid}-{screen}")

        self.create.side_effect = create
        await self.grabber._run()
        self.assertEqual(len(self.grabber.status.orders), 2)
        self.assertEqual(self.grabber.status.finished_reason, "所有目标均已处理")
        self.assertEqual(sum(r["status"] == "failed" for r in self.grabber.status.target_results), 1)

    async def test_account_failure_stops_globally_but_keeps_prior_order(self) -> None:
        self.create.side_effect = [
            ticket.CreateResult(code=0, message="成功", order_id="first"),
            ticket.CreateResult(code=-101, message="账号未登录"),
        ]
        await self.grabber._run()
        self.assertEqual(self.create.await_count, 2)
        self.assertEqual([o["order_id"] for o in self.grabber.status.orders], ["first"])
        self.assertEqual(self.grabber.status.finished_reason, "账号未登录")

    async def test_risk_token_is_not_sent_to_next_target(self) -> None:
        async def risk(voucher, params):
            params["gaia_vtoken"] = "first-target-only"
            return True

        self.grabber._handle_risk = risk
        self.create.side_effect = [
            ticket.CreateResult(code=100044, message="验证", v_voucher="voucher"),
            ticket.CreateResult(code=0, message="成功", order_id="first"),
            ticket.CreateResult(code=0, message="成功", order_id="second"),
            ticket.CreateResult(code=0, message="成功", order_id="third"),
        ]
        # Mock retains mutable kwargs references, so snapshot them at invocation time.
        submitted = []
        results = iter(self.create.side_effect)

        def create(*args, **kwargs):
            submitted.append(dict(kwargs.get("extra_params") or {}))
            return next(results)

        self.create.side_effect = create
        await self.grabber._run()
        self.assertEqual(submitted, [{}, {"gaia_vtoken": "first-target-only"}, {}, {}])

    async def test_attempt_budget_is_shared_and_partial_success_is_preserved(self) -> None:
        self.config.max_attempts = 2
        await self.grabber._run()
        self.assertEqual(self.create.await_count, 2)
        self.assertEqual(len(self.grabber.status.orders), 2)
        self.assertEqual(self.grabber.status.finished_reason, "达到最大尝试次数")

    async def test_prepare_failures_yield_to_other_projects(self) -> None:
        self.config.sold_out_burst_attempts = 2

        def prepare(client, pid, screen, *args):
            if (pid, screen) == (100, 201):
                return ticket.PrepareResult(code=900001, message="拥堵")
            return ok_prepare()

        self.prepare.side_effect = prepare
        await self.grabber._run()
        self.assertEqual(len(self.grabber.status.orders), 2)
        project_ids = [call.args[1] for call in self.prepare.await_args_list]
        self.assertLess(project_ids.index(101), 5)
        self.assertEqual(self.grabber.status.finished_reason, "达到最大尝试次数")

    async def test_pending_payment_yields_without_completing_wrong_target(self) -> None:
        def prepare(client, pid, screen, *args):
            if (pid, screen) == (100, 201):
                return ticket.PrepareResult(code=100048, message="存在待支付订单")
            return ok_prepare()

        self.prepare.side_effect = prepare
        await self.grabber._run()
        self.assertEqual(len(self.grabber.status.orders), 2)
        self.assertEqual(len(self.grabber.status.target_results), 2)
        self.assertNotIn((100, 201), [(o["project_id"], o["screen_id"]) for o in self.grabber.status.orders])
        project_ids = [call.args[1] for call in self.prepare.await_args_list]
        self.assertLess(project_ids.index(101), 4)

    async def test_deadline_during_pause_prevents_another_target_attempt(self) -> None:
        now = 0.0
        remaining = self.config.interval_ms / 2000.0

        async def sleep(delay):
            nonlocal now
            now += delay

        with (
            patch("app.grab_monitor.time", SimpleNamespace(monotonic=lambda: now)),
            patch.object(GrabClock, "remaining_seconds", side_effect=lambda deadline: remaining - now),
            patch("app.grabber.asyncio.sleep", side_effect=sleep) as pause,
        ):
            await self.grabber._run()

        pause.assert_awaited_once_with(remaining)
        self.project.assert_awaited_once()  # Only the prewarm query; no post-deadline stock check.
        self.prepare.assert_awaited_once()
        self.create.assert_awaited_once()
        self.assertEqual(self.grabber.status.finished_reason, "达到监控截止时间")
