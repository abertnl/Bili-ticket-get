"""多目标轮换不能覆盖下单或复检产生的共享冷却。"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.bili import ticket
from app.config import MonitorTargetConfig
from app.grab_models import TicketTarget
from app.grabber import Grabber
from tests.helpers import FakeBiliClient, GrabberTestCase, ok_prepare


class MultiTargetPacingTests(GrabberTestCase):
    def setUp(self) -> None:
        self.config = self.make_config()
        self.config.return_monitor_enabled = True
        self.config.return_monitor_continue_after_success = True
        self.config.return_monitor_targets = [MonitorTargetConfig(project_id=101, screen_id=201, sku_id=301)]
        self.config.monitor_end_time = self.future_time()
        self.config.monitor_interval_ms = 1000
        self.config.sold_out_burst_attempts = 1
        self.config.max_attempts = 6
        self.config.payment_link_enabled = False
        self.grabber = Grabber(self.config)
        self.grabber._client = FakeBiliClient(self.config.cookie)
        self.primary = TicketTarget(200, 300, "primary", 8800, project_id=100)
        self.other = TicketTarget(201, 301, "other", 6800, project_id=101)
        self.buyers = [ticket.Buyer(1, "Alice", "13800000000", "id")]
        self.deadline = datetime.now().astimezone() + timedelta(minutes=5)
        self.now = 0.0
        self.end_at = 300.0
        self.grabber._clock.remaining_seconds = lambda deadline: self.end_at - self.now
        self.projects = {
            target.project_id: ticket.Project(target.project_id, "show", [
                ticket.Screen(target.screen_id, "screen", [
                    ticket.TicketSku(target.sku_id, target.desc, target.price, "销售中", 1),
                ]),
            ])
            for target in (self.primary, self.other)
        }

        async def sleep(delay):
            self.now += delay

        self.enterContext(patch("app.grabber.asyncio.sleep", side_effect=sleep))
        self.enterContext(patch("app.grab_monitor.time", SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch("app.grabber.ticket.prepare_order", new=AsyncMock(return_value=ok_prepare())))
        self.enterContext(patch("app.grabber.notify.send_all", new=AsyncMock()))

    async def test_one_attempt_bursts_keep_rate_limit_delay_across_projects(self) -> None:
        codes = iter([100009, 100009, 429, 429, 429, 429])
        created = []

        async def create(client, project_id, *args, **kwargs):
            code = next(codes)
            created.append((project_id, self.now, code))
            return ticket.CreateResult(code=code, message="HTTP 429" if code == 429 else "库存不足")

        with (
            patch("app.grabber.ticket.get_project", new=AsyncMock(
                side_effect=lambda client, project_id: self.projects[project_id],
            )),
            patch("app.grabber.ticket.create_order", new=AsyncMock(side_effect=create)),
        ):
            await asyncio.wait_for(
                self.grabber._run_order_loop(self.buyers, self.primary, self.deadline), timeout=2,
            )

        self.assertEqual([project_id for project_id, _, _ in created[2:]], [100, 101, 100, 101])
        self.assertGreaterEqual(round((created[3][1] - created[2][1]) * 1000), self.config.rate_limit_backoff_ms)
        self.assertGreaterEqual(round((created[4][1] - created[3][1]) * 1000), self.config.rate_limit_backoff_ms)
        self.assertGreaterEqual(round((created[5][1] - created[4][1]) * 1000), self.config.rate_limit_cooldown_ms)

    async def test_return_burst_time_counts_toward_next_monitor_interval(self) -> None:
        self.config.max_attempts = 4
        checks = []
        created = []

        async def get_project(client, project_id):
            checks.append((project_id, self.now))
            return self.projects[project_id]

        async def create(client, project_id, *args, **kwargs):
            created.append((project_id, self.now))
            if len(created) == 3:
                # The first return burst spends 400 ms awaiting its order response.
                self.now += 0.4
            return ticket.CreateResult(code=100009, message="库存不足")

        with (
            patch("app.grabber.ticket.get_project", new=AsyncMock(side_effect=get_project)),
            patch("app.grabber.ticket.create_order", new=AsyncMock(side_effect=create)),
        ):
            await asyncio.wait_for(
                self.grabber._run_order_loop(self.buyers, self.primary, self.deadline), timeout=2,
            )

        self.assertEqual([project_id for project_id, _ in checks], [100, 101])
        # Initial sold-out attempts retain their 100 ms pacing plus the first full
        # monitor interval. The next query only waits the remaining 600 ms.
        self.assertAlmostEqual(checks[0][1], 1.1)
        self.assertAlmostEqual(checks[1][1], 2.1)
        self.assertAlmostEqual(created[-1][1] - (created[-2][1] + 0.4), 0.6)

    async def test_rate_limited_empty_refresh_ends_burst_before_retrying_old_target(self) -> None:
        self.config.sold_out_burst_attempts = 3
        self.end_at = 7.0
        calls = []
        checks = []

        async def get_project(client, project_id):
            checks.append((project_id, self.now))
            if len(checks) == 3:
                raise RuntimeError("HTTP 429")
            if len(checks) == 2:
                return self.projects[project_id]
            target = self.primary if project_id == 100 else self.other
            return ticket.Project(project_id, "show", [
                ticket.Screen(target.screen_id, "screen", [
                    ticket.TicketSku(target.sku_id, target.desc, target.price, "已售罄", 0),
                ]),
            ])

        async def create(client, project_id, *args, **kwargs):
            calls.append(project_id)
            if len(calls) <= 2:
                return ticket.CreateResult(code=100009, message="库存不足")
            if len(calls) == 3:
                return ticket.CreateResult(code=100001, message="系统繁忙")
            return ticket.CreateResult(code=0, message="成功", order_id="should-not-create")

        with (
            patch("app.grabber.ticket.get_project", new=AsyncMock(side_effect=get_project)),
            patch("app.grabber.ticket.create_order", new=AsyncMock(side_effect=create)),
        ):
            await asyncio.wait_for(
                self.grabber._run_order_loop(self.buyers, self.primary, self.deadline), timeout=2,
            )

        self.assertEqual(calls, [100, 100, 101])
        self.assertEqual([project_id for project_id, _ in checks[:4]], [100, 101, 101, 100])
        self.assertGreaterEqual(round((checks[3][1] - checks[2][1]) * 1000), self.config.rate_limit_backoff_ms)
        self.assertEqual(self.grabber.status.rate_limit_count, 1)
        self.assertEqual(self.grabber.status.finished_reason, "达到监控截止时间")
        self.assertEqual(self.grabber.status.orders, [])
