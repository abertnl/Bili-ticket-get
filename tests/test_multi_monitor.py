"""跨演出、跨场次回流监控的分组、调度与目标隔离回归。"""

import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import grab_targets
from app.bili import ticket
from app.config import AppConfig, MonitorTargetConfig
from app.grab_models import TicketTarget
from app.grab_monitor import ReturnTicketMonitor
from app.grab_pacing import PrepareTokenCache
from tests.helpers import make_context


class MultiMonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.config = AppConfig(
            project_id=100, screen_id=200, sku_id=300,
            return_monitor_enabled=True,
            return_monitor_continue_after_success=True,
            return_monitor_targets=[
                MonitorTargetConfig(project_id=100, screen_id=201, sku_id=400),
                MonitorTargetConfig(project_id=101, screen_id=202, sku_id=500),
            ],
        )
        self.projects = {
            100: ticket.Project(100, "show-a", [
                ticket.Screen(200, "morning", [ticket.TicketSku(300, "primary", 8800, "销售中", 5)]),
                ticket.Screen(201, "evening", [ticket.TicketSku(400, "second", 6800, "销售中", 1)]),
            ]),
            101: ticket.Project(101, "show-b", [
                ticket.Screen(202, "screen-b", [ticket.TicketSku(500, "third", 9800, "销售中", 2)]),
            ]),
        }
        self.logs = []
        self.ctx = make_context(
            self.config,
            client=object(),
            emit=lambda message, level="info", **extra: self.logs.append(message),
        )
        self.monitor = ReturnTicketMonitor(self.ctx)
        self.deadline = datetime.now().astimezone() + timedelta(seconds=60)
        self.now = 0.0
        self.ctx.clock.remaining_seconds = lambda deadline: 60.0 - self.now

        async def sleep(delay):
            self.now += delay

        self.enterContext(patch("app.grab_monitor.time", SimpleNamespace(monotonic=lambda: self.now), create=True))
        self.sleep = self.enterContext(patch("app.grab_monitor.asyncio.sleep", side_effect=sleep))
        self.get_project = self.enterContext(patch(
            "app.grab_monitor.ticket.get_project",
            new=AsyncMock(side_effect=lambda client, project_id: self.projects[project_id]),
        ))

    async def monitor_once(self):
        return await asyncio.wait_for(self.monitor.wait_for_return_ticket(self.deadline), timeout=2)

    def test_target_refs_merge_legacy_primary_and_explicit_targets(self) -> None:
        self.config.return_monitor_sku_ids = [301, 300]
        self.config.return_monitor_targets.append(MonitorTargetConfig(project_id=100, screen_id=200, sku_id=300))
        refs = grab_targets.monitor_target_refs(self.config)
        self.assertEqual([ref.key for ref in refs], [
            (100, 200, 301), (100, 200, 300), (100, 201, 400), (101, 202, 500),
        ])

    async def test_one_project_query_covers_multiple_screens(self) -> None:
        targets = await self.monitor_once()
        self.assertEqual({target.key for target in targets}, {(100, 200, 300), (100, 201, 400)})
        self.get_project.assert_awaited_once_with(self.ctx.client, 100)
        self.assertEqual(self.ctx.status.monitor_target_count, 3)

    async def test_realtime_logs_identify_each_polled_project(self) -> None:
        await self.monitor_once()
        await self.monitor_once()
        self.assertTrue(any(message.startswith("[监控 1] 项目 100") for message in self.logs), self.logs)
        self.assertTrue(any(message.startswith("[监控 2] 项目 101") for message in self.logs), self.logs)

    async def test_project_and_target_rotation_remain_fair_across_calls(self) -> None:
        first = await self.monitor_once()
        second = await self.monitor_once()
        third = await self.monitor_once()
        self.assertEqual([call.args[1] for call in self.get_project.await_args_list], [100, 101, 100])
        self.assertEqual(first[0].key, (100, 200, 300))
        self.assertEqual(second[0].key, (101, 202, 500))
        self.assertEqual(third[0].key, (100, 201, 400))
        self.assertGreaterEqual(self.now, 10.0)

    def test_completed_and_failed_targets_are_removed_without_duplicating_orders(self) -> None:
        primary = TicketTarget(200, 300, "primary", 8800)
        self.ctx.complete_target(primary, {"order_id": "order-a", "payment_url": "https://example.test/pay"})
        self.ctx.fail_target(TicketTarget(201, 400, "second", 6800, project_id=100), "该目标已停售")
        self.assertEqual([ref.key for ref in self.ctx.pending_target_refs()], [(101, 202, 500)])
        self.assertEqual(self.ctx.status.orders, [])
        self.assertEqual(self.ctx.status.target_results[0]["project_id"], 100)
        self.assertEqual(self.ctx.status.target_results[0]["status"], "success")
        self.assertEqual(self.ctx.status.target_results[0]["order_id"], "order-a")
        self.assertNotIn("payment_url", self.ctx.status.target_results[0])
        self.assertTrue(self.ctx.has_pending_targets())

    async def test_completed_targets_are_not_polled_again_and_all_completed_exits(self) -> None:
        targets = await self.monitor_once()
        for index, target in enumerate(targets):
            self.ctx.complete_target(target, {"order_id": str(index)})
        remaining = await self.monitor_once()
        self.assertEqual([target.key for target in remaining], [(101, 202, 500)])
        self.ctx.complete_target(remaining[0], {"order_id": "last"})
        self.assertEqual(await self.monitor_once(), [])
        self.assertEqual([call.args[1] for call in self.get_project.await_args_list], [100, 101])
        self.assertEqual(self.ctx.status.finished_reason, "所有目标均已处理")

    async def test_legacy_mode_keeps_stock_priority(self) -> None:
        self.config.return_monitor_continue_after_success = False
        first = await self.monitor_once()
        await self.monitor_once()
        third = await self.monitor_once()
        self.assertEqual(first[0].key, third[0].key)

    def test_missing_one_screen_does_not_discard_other_targets(self) -> None:
        self.projects[100].screens.pop()
        targets = self.ctx.available_monitor_targets(self.projects[100])
        self.assertEqual([target.sku_id for target in targets], [300])
        self.assertEqual(len(self.ctx.status.target_results), 1)
        self.assertEqual(self.ctx.status.target_results[0]["screen_id"], 201)
        self.assertEqual(self.ctx.status.target_results[0]["status"], "failed")
        self.assertEqual([ref.project_id for ref in self.ctx.pending_target_refs()], [100, 101])

    async def test_failed_project_does_not_block_next_project(self) -> None:
        async def get_project(client, project_id):
            if project_id == 100:
                raise RuntimeError("temporary unavailable")
            return self.projects[project_id]

        self.get_project.side_effect = get_project
        targets = await self.monitor_once()
        self.assertEqual([target.key for target in targets], [(101, 202, 500)])
        self.assertEqual([call.args[1] for call in self.get_project.await_args_list], [100, 101])
        self.assertGreaterEqual(self.now, 5)
        self.assertEqual(self.ctx.status.target_results, [])

    async def test_rate_limit_cooldown_is_shared_across_projects(self) -> None:
        self.config.monitor_interval_ms = 1000

        async def get_project(client, project_id):
            if project_id == 100:
                raise RuntimeError("HTTP 429")
            return self.projects[project_id]

        self.get_project.side_effect = get_project
        targets = await self.monitor_once()
        self.assertEqual(targets[0].project_id, 101)
        self.assertGreaterEqual(self.now, 2)
        self.assertEqual(self.ctx.status.rate_limit_count, 1)

    async def test_refresh_uses_the_same_project_rotation_and_request_interval(self) -> None:
        await self.monitor_once()
        targets = await asyncio.wait_for(self.monitor.refresh_return_targets(self.deadline), timeout=2)
        self.assertEqual(targets[0].project_id, 101)
        self.assertEqual([call.args[1] for call in self.get_project.await_args_list], [100, 101])
        self.assertGreaterEqual(self.now, 5)

    async def test_refresh_prefers_triggering_project_without_bypassing_interval(self) -> None:
        await self.monitor_once()

        targets = await asyncio.wait_for(
            self.monitor.refresh_return_targets(self.deadline, project_id=100),
            timeout=2,
        )

        self.assertEqual(targets[0].project_id, 100)
        self.assertEqual([call.args[1] for call in self.get_project.await_args_list], [100, 100])
        self.assertEqual([call.args[0] for call in self.sleep.await_args_list], [5.0])

    async def test_response_that_arrives_after_deadline_cannot_start_an_order(self) -> None:
        async def get_project(client, project_id):
            self.now = 61
            return self.projects[project_id]

        self.get_project.side_effect = get_project
        self.assertEqual(await self.monitor_once(), [])
        self.get_project.assert_awaited_once()

    async def test_deadline_during_monitor_wait_prevents_the_next_request(self) -> None:
        await self.monitor_once()
        self.ctx.clock.remaining_seconds = lambda deadline: 4 - self.now
        self.assertEqual(await self.monitor_once(), [])
        self.get_project.assert_awaited_once()
        self.assertEqual(self.ctx.status.finished_reason, "达到监控截止时间")

    async def test_targets_completed_while_waiting_prevent_the_next_request(self) -> None:
        await self.monitor_once()

        async def finish_during_sleep(delay):
            self.now += delay
            for ref in self.ctx.pending_target_refs():
                self.ctx.fail_target(
                    TicketTarget(ref.screen_id, ref.sku_id, "target", 0, project_id=ref.project_id),
                    "target unavailable",
                )

        self.sleep.side_effect = finish_during_sleep
        self.assertEqual(await self.monitor_once(), [])
        self.get_project.assert_awaited_once()
        self.assertEqual(self.ctx.status.finished_reason, "所有目标均已处理")

    def test_prepare_token_and_active_target_use_the_full_target_identity(self) -> None:
        first = TicketTarget(200, 300, "primary", 8800, project_id=100)
        other_show = TicketTarget(200, 300, "other", 8800, project_id=101)
        other_screen = TicketTarget(201, 300, "other screen", 8800, project_id=100)
        tokens = PrepareTokenCache()
        tokens.store(first, "token", "ptoken")
        self.assertEqual(tokens.reusable(first), "token")
        self.assertEqual(tokens.reusable(other_show), "")
        self.assertEqual(tokens.reusable(other_screen), "")
        tokens.store(300, "legacy-token", "ptoken")
        self.assertEqual(tokens.reusable(first), "legacy-token")
        self.assertEqual(tokens.reusable(other_show), "")
        self.assertEqual(tokens.reusable(other_screen), "")
        self.ctx.set_active_target(first)
        self.ctx.tokens.store(first, "token", "ptoken")
        self.ctx.set_active_target(other_show)
        self.assertEqual(self.ctx.tokens.token, "")
        self.assertEqual(self.ctx.status.target_project_id, 101)
        self.assertEqual(self.ctx.status.target_screen_id, 200)
