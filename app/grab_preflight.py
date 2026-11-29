"""开始抢票前的网络预检：登录态、演出票档、购票人一次性校验。"""

from __future__ import annotations

import asyncio

import httpx

from . import grab_targets
from .bili import auth, ticket
from .bili.client import BiliClient
from .config import AppConfig


async def preflight_grab_config(config: AppConfig) -> str | None:
    """返回用户可读的错误信息；全部通过时返回 None。

    预检只在点击“开始抢票”时执行一次，避免定时任务一直等到开抢前才
    发现 Cookie 失效、票档被删除或购票人不匹配。开抢前的预热解析仍会
    重新拉取一次数据，网络抖动不会因为预检失败而被永久拒绝。
    """

    missing = auth.missing_required_cookie_keys(config.cookie)
    if missing:
        return f"Cookie 缺少必要字段: {', '.join(missing)}，请重新登录"

    try:
        nav = await auth.get_nav_info(config.cookie)
    except Exception as exc:  # noqa: BLE001
        return f"登录状态检查失败，请检查网络后重试: {exc}"
    if not nav.get("is_login"):
        return "Cookie 已失效，请重新登录"

    client = BiliClient(config.cookie, http2_enabled=config.http2_enabled)
    try:
        results = await asyncio.gather(
            ticket.get_project(client, config.project_id),
            ticket.get_buyers(client),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        project, buyers = results
        try:
            target = grab_targets.find_target(config, project, config.sku_id, 0)
            if target.price <= 0:
                raise RuntimeError("票价无效，请重新加载演出并选择票档")
        except RuntimeError:
            # 多目标由运行阶段逐项记录失效目标，主票档失效不妨碍其他目标启动。
            if not (config.return_monitor_enabled and config.return_monitor_continue_after_success):
                raise
        buyer_error = _validate_buyers(config, buyers)
        if buyer_error:
            return buyer_error
    except RuntimeError as exc:
        return str(exc)
    except httpx.HTTPError as exc:
        return f"抢票前检查失败，请检查网络后重试: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"抢票前检查失败: {exc}"
    finally:
        await client.aclose()
    return None


def _validate_buyers(config: AppConfig, buyers: list[ticket.Buyer]) -> str | None:
    """校验配置中的购票人都在当前账号下，且数量与购买数量一致。"""

    wanted_ids = list(dict.fromkeys(config.buyer_ids))
    if len(wanted_ids) != len(config.buyer_ids):
        return "购票人不能重复选择"
    wanted = set(wanted_ids)
    chosen = [buyer for buyer in buyers if buyer.buyer_id in wanted]
    if len(chosen) != len(wanted):
        found = {buyer.buyer_id for buyer in chosen}
        missing = [str(buyer_id) for buyer_id in wanted_ids if buyer_id not in found]
        return f"未匹配到购票人: {', '.join(missing)}，请重新加载购票人"
    if len(chosen) != config.count:
        return "购票人数必须与购买数量一致"
    return None
