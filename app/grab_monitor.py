"""回流票监控：低频轮询项目详情，发现疑似可售的候选票档就交回冲刺。"""

from __future__ import annotations

# 保留既有测试的 sleep 替换入口；GrabContext 使用同一个 asyncio 模块。
import asyncio  # noqa: F401
from datetime import datetime
import random
import re
import time

from . import grab_targets
from .bili import ticket
from .grab_context import GrabContext
from .grab_models import GrabPhase, TicketTarget

_MONITOR_RATE_LIMIT_REASON = "监控请求过频/风控拦截"
# 自适应监控：开售后 30 分钟内或最近 5 分钟见过回流时用 2–3s；其余长尾时段放慢到 15–30s。
_ADAPTIVE_ACTIVE_AFTER_START_SECONDS = 30 * 60.0
_ADAPTIVE_ACTIVE_AFTER_AVAILABLE_SECONDS = 5 * 60.0
_ADAPTIVE_ACTIVE_MIN_SECONDS = 2.0
_ADAPTIVE_ACTIVE_MAX_SECONDS = 3.0
_ADAPTIVE_TAIL_MIN_SECONDS = 15.0
_ADAPTIVE_TAIL_MAX_SECONDS = 30.0
_ADAPTIVE_TAIL_JITTER = 0.1


def rate_limit_code_from_exception(exc: Exception) -> int | None:
    match = re.search(r"\b(412|429)\b", str(exc))
    if not match:
        return None
    return int(match.group(1))


class ReturnTicketMonitor:
    """按 ``monitor_interval_ms`` 轮询，直到出现可售候选或到达截止时间。"""

    def __init__(self, ctx: GrabContext) -> None:
        self._ctx = ctx
        self._last_project_id: int | None = None
        self._last_candidate: dict[int, tuple[int, int, int]] = {}
        self._next_check_at = 0.0
        self._wait_reason = ""
        self._cooldown_until = 0.0
        self._deadline: datetime | None = None
        self._sticky_project_id: int | None = None
        self._created_at = time.monotonic()
        self._last_available_at: float | None = None

    def prefer_project_once(self, project_id: int) -> None:
        """下一次监控优先查询该项目一次，之后恢复正常轮转。"""

        self._sticky_project_id = project_id

    def _monitor_interval(self) -> float:
        config = self._ctx.config
        base = config.monitor_interval_ms / 1000.0
        if not config.adaptive_monitor_enabled:
            return base
        if self._in_active_window():
            return max(_ADAPTIVE_ACTIVE_MIN_SECONDS, min(base, _ADAPTIVE_ACTIVE_MAX_SECONDS))
        tail = min(max(base * 3, _ADAPTIVE_TAIL_MIN_SECONDS), _ADAPTIVE_TAIL_MAX_SECONDS)
        return tail * random.uniform(1 - _ADAPTIVE_TAIL_JITTER, 1 + _ADAPTIVE_TAIL_JITTER)

    def _in_active_window(self) -> bool:
        now = time.monotonic()
        if (
            self._last_available_at is not None
            and now - self._last_available_at < _ADAPTIVE_ACTIVE_AFTER_AVAILABLE_SECONDS
        ):
            return True
        try:
            start = self._ctx.clock.parse(self._ctx.config.start_time, "开抢时间")
        except RuntimeError:
            start = None
        if start is None:
            return now - self._created_at < _ADAPTIVE_ACTIVE_AFTER_START_SECONDS
        return -self._ctx.clock.remaining_seconds(start) < _ADAPTIVE_ACTIVE_AFTER_START_SECONDS

    def defer_next_check(self, delay: float, *, reason: str = "", rate_limited: bool = False) -> None:
        """合并下单退避与监控间隔；已消耗的等待不会在切换阶段后重新计时。"""

        if delay <= 0:
            return
        ready_at = time.monotonic() + delay
        if ready_at >= self._next_check_at:
            self._next_check_at = ready_at
            self._wait_reason = reason
        if rate_limited:
            self._cooldown_until = max(self._cooldown_until, ready_at)

    async def _wait_for_check(self, deadline: datetime) -> None:
        ctx = self._ctx
        now = time.monotonic()
        delay = min(max(0.0, self._next_check_at - now), max(0.0, ctx.clock.remaining_seconds(deadline)))
        cooling = now < self._cooldown_until
        ctx.set_phase(GrabPhase.RATE_LIMIT_COOLDOWN if cooling else GrabPhase.SOLD_OUT_MONITOR)
        if delay <= 0:
            ctx.clear_retry_status()
            ctx.status.effective_delay_ms = 0
            return
        delay_ms = int(round(delay * 1000))
        reason = self._wait_reason or (_MONITOR_RATE_LIMIT_REASON if cooling else "回流监控间隔")
        ctx.status.retry_reason = reason
        ctx.status.retry_delay_ms = delay_ms
        try:
            await ctx.sleep_with_telemetry(
                delay, delay_ms, reason, f"等待 {delay_ms}ms 后检查回流库存（{reason}）",
                record_telemetry=cooling or bool(self._wait_reason),
            )
        finally:
            ctx.clear_retry_status()
            ctx.status.effective_delay_ms = 0

    def _deadline_reached(self, deadline: datetime) -> bool:
        ctx = self._ctx
        if ctx.clock.remaining_seconds(deadline) > 0:
            return False
        ctx.clear_retry_status()
        ctx.status.effective_delay_ms = 0
        if ctx.status.finished_reason == "达到监控截止时间":
            return True
        ctx.status.finished_reason = "达到监控截止时间"
        ctx.emit("已达到监控截止时间，停止", "warn")
        ctx.emit_status()
        return True

    def _next_project(self, preferred_project_id: int | None = None) -> int | None:
        ctx = self._ctx
        project_ids = list(dict.fromkeys(ref.project_id for ref in grab_targets.monitor_target_refs(ctx.config)))
        pending = {ref.project_id for ref in ctx.pending_target_refs()}
        if preferred_project_id in project_ids and preferred_project_id in pending:
            return preferred_project_id
        if self._last_project_id in project_ids:
            start = project_ids.index(self._last_project_id) + 1
            project_ids = project_ids[start:] + project_ids[:start]
        return next((project_id for project_id in project_ids if project_id in pending), None)

    def _rotate_candidates(self, project_id: int, targets: list[TicketTarget]) -> list[TicketTarget]:
        if not targets or not self._ctx.multi_target_mode:
            return targets
        previous = self._last_candidate.get(project_id)
        keys = [target.key for target in targets]
        if previous in keys:
            start = keys.index(previous) + 1
            targets = targets[start:] + targets[:start]
        self._last_candidate[project_id] = targets[0].key
        return targets

    async def wait_for_return_ticket(self, deadline: datetime) -> list[TicketTarget]:
        ctx = self._ctx
        assert ctx.client is not None
        self._deadline = deadline
        while ctx.has_pending_targets():
            targets = await self._check_next_project(deadline, "monitor_check")
            if targets:
                return targets
            if self._deadline_reached(deadline):
                return []
        ctx.status.finished_reason = "所有目标均已处理"
        ctx.emit_status()
        return []

    async def _check_next_project(
        self,
        deadline: datetime,
        event: str,
        preferred_project_id: int | None = None,
    ) -> list[TicketTarget]:
        """所有监控与复检共用轮转游标和下一次允许请求的时刻。"""

        ctx = self._ctx
        if self._deadline_reached(deadline):
            return []
        if preferred_project_id is None:
            preferred_project_id = self._sticky_project_id
        project_id = self._next_project(preferred_project_id)
        if project_id is None:
            ctx.status.finished_reason = "所有目标均已处理"
            ctx.emit_status()
            return []
        await self._wait_for_check(deadline)
        if self._deadline_reached(deadline):
            return []
        project_id = self._next_project(preferred_project_id)
        self._sticky_project_id = None
        if project_id is None:
            ctx.status.finished_reason = "所有目标均已处理"
            ctx.emit_status()
            return []
        ctx.set_phase(GrabPhase.SOLD_OUT_MONITOR)

        self._last_project_id = project_id
        interval = self._monitor_interval()
        ctx.status.monitor_checks += 1
        ctx.status.last_endpoint = "project"
        ctx.emit_status()
        try:
            project = await ticket.get_project(ctx.client, project_id)
        except Exception as exc:  # noqa: BLE001
            self._handle_check_error(exc, interval, project_id)
            return []
        self._next_check_at = time.monotonic() + interval
        self._wait_reason = ""
        self._cooldown_until = 0.0
        # 请求耗时可能跨过截止时间，过期库存不能交给下单执行器。
        if self._deadline_reached(deadline):
            return []
        ctx.last_project = project
        available_targets = ctx.available_monitor_targets(project)
        if not ctx.has_pending_targets():
            ctx.status.finished_reason = "所有目标均已处理"
        available_targets = self._rotate_candidates(project_id, available_targets)
        if available_targets:
            self._last_available_at = time.monotonic()
        ctx.status.last_stock_status = ctx.status.last_monitor_candidates
        ctx.recorder.record(
            ctx.status, event, endpoint="project", code=0,
            stock_status=ctx.status.last_stock_status,
            outcome="available" if available_targets else "unavailable",
        )
        ctx.emit(
            f"[监控 {ctx.status.monitor_checks}] 项目 {project_id}（{project.name}）："
            f"{ctx.status.last_stock_status}",
            "info",
        )
        ctx.emit_status()
        if available_targets:
            chosen = available_targets[0]
            ctx.emit(
                (
                    "发现回流候选票档疑似可售："
                    f"{chosen.desc}（项目={chosen.project_id}，场次={chosen.screen_id}，"
                    f"sku_id={chosen.sku_id}，库存提示 {chosen.num}），"
                    f"本轮监控候选 {len(available_targets)} 个"
                ),
                "success",
            )
        return available_targets

    def _handle_check_error(self, exc: Exception, interval: float, project_id: int) -> None:
        """项目失败后继续轮转；限流冷却对所有项目生效。"""

        ctx = self._ctx
        rate_limit_code = rate_limit_code_from_exception(exc)
        delay = interval
        reason = "监控请求异常"
        if rate_limit_code is not None:
            ctx.set_phase(GrabPhase.RATE_LIMIT_COOLDOWN)
            ctx.status.last_code = rate_limit_code
            ctx.status.last_message = f"HTTP {rate_limit_code}"
            delay = max(interval, ctx.pacing.rate_limit_retry_delay())
            reason = _MONITOR_RATE_LIMIT_REASON
        self.defer_next_check(delay, reason=reason, rate_limited=rate_limit_code is not None)
        ctx.status.retry_reason = reason
        ctx.status.retry_delay_ms = int(round(delay * 1000))
        ctx.status.effective_delay_ms = int(round(delay * 1000))
        ctx.status.last_stock_status = f"项目 {project_id} 监控异常: {exc}"
        ctx.recorder.record(
            ctx.status,
            "monitor_check",
            endpoint="project",
            code=rate_limit_code,
            delay_ms=ctx.status.effective_delay_ms,
            stock_status=ctx.status.last_stock_status,
            outcome="error",
        )
        ctx.emit(f"[监控 {ctx.status.monitor_checks}] 项目 {project_id} 获取票档失败: {exc}", "warn")
        ctx.emit_status()

    async def refresh_return_targets(
        self,
        deadline: datetime | None = None,
        *,
        project_id: int | None = None,
    ) -> list[TicketTarget]:
        """优先复检触发目标的项目，但不绕过轮转调度、请求间隔、冷却或截止时间。"""

        ctx = self._ctx
        assert ctx.client is not None
        deadline = deadline or self._deadline or ctx.clock.parse(ctx.config.monitor_end_time, "监控截止时间")
        if deadline is None:
            ctx.emit("未设置监控截止时间，跳过回流复检", "warn")
            return []
        self._deadline = deadline
        return await self._check_next_project(deadline, "monitor_refresh", preferred_project_id=project_id)
