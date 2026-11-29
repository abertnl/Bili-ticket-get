"""开始抢票前预检的回归测试。"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.bili import ticket
from app.config import AppConfig
from app.grab_preflight import preflight_grab_config

COOKIE = "SESSDATA=secret; bili_jct=csrf; DedeUserID=1"


def make_config() -> AppConfig:
    return AppConfig(
        cookie=COOKIE,
        project_id=100,
        screen_id=200,
        sku_id=300,
        buyer_ids=[1],
        count=1,
    )


def make_project() -> ticket.Project:
    return ticket.Project(
        project_id=100,
        name="show",
        screens=[
            ticket.Screen(
                screen_id=200,
                name="screen",
                skus=[ticket.TicketSku(300, "vip", 8800, "sale", 1)],
            )
        ],
    )


class GrabPreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_missing_cookie_before_network(self) -> None:
        with patch("app.grab_preflight.auth.get_nav_info", new=AsyncMock()) as get_nav:
            error = await preflight_grab_config(AppConfig())

        self.assertIn("Cookie 缺少必要字段", error or "")
        get_nav.assert_not_awaited()

    async def test_rejects_logged_out_cookie(self) -> None:
        with patch(
            "app.grab_preflight.auth.get_nav_info",
            new=AsyncMock(return_value={"is_login": False}),
        ):
            error = await preflight_grab_config(make_config())

        self.assertIn("Cookie 已失效", error or "")

    async def test_accepts_matching_project_and_buyers(self) -> None:
        client = AsyncMock()
        buyers = [ticket.Buyer(1, "Alice", "13800000000", "id")]
        with (
            patch(
                "app.grab_preflight.auth.get_nav_info",
                new=AsyncMock(return_value={"is_login": True}),
            ),
            patch("app.grab_preflight.BiliClient", return_value=client),
            patch("app.grab_preflight.ticket.get_project", new=AsyncMock(return_value=make_project())),
            patch("app.grab_preflight.ticket.get_buyers", new=AsyncMock(return_value=buyers)),
        ):
            error = await preflight_grab_config(make_config())

        self.assertIsNone(error)
        client.aclose.assert_awaited_once()

    async def test_rejects_missing_buyer(self) -> None:
        client = AsyncMock()
        buyers = [ticket.Buyer(2, "Bob", "13800000001", "id")]
        with (
            patch(
                "app.grab_preflight.auth.get_nav_info",
                new=AsyncMock(return_value={"is_login": True}),
            ),
            patch("app.grab_preflight.BiliClient", return_value=client),
            patch("app.grab_preflight.ticket.get_project", new=AsyncMock(return_value=make_project())),
            patch("app.grab_preflight.ticket.get_buyers", new=AsyncMock(return_value=buyers)),
        ):
            error = await preflight_grab_config(make_config())

        self.assertIn("未匹配到购票人: 1", error or "")

    async def test_wraps_network_errors_for_user(self) -> None:
        client = AsyncMock()
        with (
            patch(
                "app.grab_preflight.auth.get_nav_info",
                new=AsyncMock(return_value={"is_login": True}),
            ),
            patch("app.grab_preflight.BiliClient", return_value=client),
            patch(
                "app.grab_preflight.ticket.get_project",
                new=AsyncMock(side_effect=httpx.ConnectError("network down")),
            ),
            patch(
                "app.grab_preflight.ticket.get_buyers",
                new=AsyncMock(return_value=[]),
            ),
        ):
            error = await preflight_grab_config(make_config())

        self.assertIn("检查失败", error or "")
        client.aclose.assert_awaited_once()

    async def test_multi_target_preflight_allows_primary_to_expire(self) -> None:
        config = make_config()
        config.return_monitor_enabled = True
        config.return_monitor_continue_after_success = True
        project = make_project()
        project.screens.clear()
        with (
            patch("app.grab_preflight.auth.get_nav_info", new=AsyncMock(return_value={"is_login": True})),
            patch("app.grab_preflight.BiliClient", return_value=AsyncMock()),
            patch("app.grab_preflight.ticket.get_project", new=AsyncMock(return_value=project)),
            patch("app.grab_preflight.ticket.get_buyers", new=AsyncMock(
                return_value=[ticket.Buyer(1, "Alice", "13800000000", "id")],
            )),
        ):
            self.assertIsNone(await preflight_grab_config(config))
            config.return_monitor_continue_after_success = False
            self.assertIn("未匹配", await preflight_grab_config(config))


if __name__ == "__main__":
    unittest.main()
