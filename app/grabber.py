"""抢票状态机：定时开抢、请求间隔、重试、风控接入、抢中停止。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from . import grab_targets
# 现有测试通过 ``app.grabber.notify`` 定位推送模块，保留该导入入口。
from . import notify  # noqa: F401
from .bili import ticket
from .bili.captcha import ManualSolver, build_solver
from .bili.client import BiliClient
from .bili.errors import ResultKind
from .bili.risk import RiskHandler
from .config import AppConfig
from .grab_clock import GrabClock
from .grab_context import GrabContext
from .grab_monitor import ReturnTicketMonitor
from .grab_order import OrderExecutor
from .grab_models import AttemptOutcome, AttemptResult, BurstDecision, BurstState, GrabPhase, GrabberStatus, TicketTarget
from .grab_pacing import PacingController, PrepareTokenCache
from .grab_strategy import BalancedStrategyController
from .grab_reporting import RunRecorder

# 保持原有类型导入入口。
__all__ = [
    "Grabber", "GrabPhase", "GrabberStatus", "AttemptOutcome", "AttemptResult",
    "BurstDecision", "BurstState", "TicketTarget", "BalancedStrategyController",
]

# 日志事件回调：接收一个 dict 事件（type/level/message/...）
EventCallback = Callable[[dict[str, Any]], None]

TELEMETRY_DIR = Path("runtime/grab-runs")

# 时间同步最多会发 5 次、每次 2s 超时；剩余时间不足时跳过，避免耽误开抢。
MIN_SECONDS_FOR_TIME_SYNC = 12.0
# 启动时已晚于开抢点超过该秒数，且首发票档显示无票时，跳过首发冲刺直接监控回流。
_LATE_START_SKIP_SECONDS = 5.0


class Grabber:
    """单账号抢票任务。"""

    def __init__(self, config: AppConfig, on_event: EventCallback | None = None) -> None:
        self.config = config
        self.on_event = on_event or (lambda e: None)
        self.solver = build_solver(config.captcha_mode, config.rrocr_token, on_change=self._captcha_state_changed)
        self.risk = RiskHandler(self.solver)
        self._task: asyncio.Task | None = None
        self._reset_run_state()

    # ---- 日志 ----
    def _emit(self, message: str, level: str = "info", **extra: Any) -> None:
        event = {
            "type": "log",
            "level": level,
            "message": message,
            "time": datetime.now().strftime("%H:%M:%S"),
            **extra,
        }
        self.on_event(event)

    def _emit_status(self) -> None:
        self.on_event({"type": "status", **self.status.to_dict()})

    async def _send_notification(self, title: str, body: str) -> None:
        """发送一条推送；推送失败只记日志，不改变抢票结果。"""

        try:
            await notify.send_all(self.config.notify, title, body)
        except Exception as exc:  # noqa: BLE001
            self._emit(f"推送失败: {exc}", "warn")

    def _set_phase(self, phase: GrabPhase) -> None:
        self.status.phase = self.strategy.set_phase(phase)

    def _start_burst(self, phase: GrabPhase, target: TicketTarget | None = None) -> None:
        self._pacing.decay_if_idle()
        self.strategy.start_burst(
            phase, self.config.sold_out_burst_attempts,
            bound_prepare_attempts=self._ctx.multi_target_mode,
        )
        self.status.phase = phase
        if target is not None:
            self._ctx.set_active_target(target)
        self._recorder.record(
            self.status,
            "burst_start",
            attempt=self.status.attempts,
            outcome=phase.value,
            diagnostics=self._start_delta_diagnostics(),
        )

    def _start_delta_diagnostics(self) -> dict[str, Any]:
        """相对开抢时刻的毫秒偏移（负数表示提前），便于复盘对齐开售边界。"""

        if self._start_target is None:
            return {}
        return {"delta_from_start_ms": int(round(-self._clock.remaining_seconds(self._start_target) * 1000))}

    def report(self) -> dict[str, Any]:
        return self._recorder.report(self.status)

    @property
    def _client(self) -> BiliClient | None:
        """HTTP 客户端由上下文持有，监控与下单共用同一个实例。"""

        return self._ctx.client

    @_client.setter
    def _client(self, value: BiliClient | None) -> None:
        self._ctx.client = value

    # ---- 人工验证码交互（供 server 调用） ----
    def _captcha_state_changed(self) -> None:
        # 只在挑战可读取后通知前端；提交、超时及取消也同步清理弹窗。
        self.status.waiting_captcha = self.captcha_pending() is not None
        self._emit_status()

    def captcha_pending(self) -> dict[str, str] | None:
        if isinstance(self.solver, ManualSolver):
            cur = self.solver.current()
            if cur:
                return {"gt": cur.gt, "challenge": cur.challenge}
        return None

    def submit_captcha(self, validate: str, seccode: str) -> bool:
        if isinstance(self.solver, ManualSolver):
            return self.solver.submit(validate, seccode)
        return False

    # ---- 生命周期 ----
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.is_running():
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.status.running = False
        self._emit_status()

    # ---- 主流程 ----
    async def _resolve_buyers(self) -> list[ticket.Buyer]:
        assert self._client is not None
        wanted_ids = list(dict.fromkeys(self.config.buyer_ids))
        if len(wanted_ids) != len(self.config.buyer_ids):
            raise RuntimeError("购票人不能重复选择")
        all_buyers = await ticket.get_buyers(self._client)
        wanted = set(wanted_ids)
        chosen = [b for b in all_buyers if b.buyer_id in wanted]
        if len(chosen) != len(wanted):
            found = {b.buyer_id for b in chosen}
            missing = [str(buyer_id) for buyer_id in wanted_ids if buyer_id not in found]
            raise RuntimeError(f"未匹配到购票人: {', '.join(missing)}，请重新加载购票人")
        if len(chosen) != self.config.count:
            raise RuntimeError("购票人数必须与购买数量一致")
        return chosen

    async def _resolve_price(self) -> int:
        assert self._client is not None
        try:
            project = await ticket.get_project(self._client, self.config.project_id)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"获取演出信息失败: {exc}") from exc
        self._ctx.last_project = project
        try:
            target = grab_targets.find_target(self.config, project, self.config.sku_id, 0)
            if target.price <= 0:
                raise RuntimeError("票价无效，请重新加载演出并选择票档")
        except RuntimeError as exc:
            if not self._ctx.multi_target_mode:
                raise
            target = TicketTarget(
                self.config.screen_id, self.config.sku_id, f"票档 {self.config.sku_id}", 0,
                project_id=self.config.project_id, project_name=project.name,
            )
            self._ctx.fail_target(target, str(exc))
            self._emit(f"首发目标不可用：{exc}，将继续其余目标", "warn")
        self._primary_target = target
        return target.price

    async def _resolve_prewarm_data(self) -> tuple[list[ticket.Buyer], int]:
        """预热阶段解析购票人与票价；遇瞬态错误时有限次重试，配置类错误立即抛出。

        日志中曾出现单次 ``获取演出信息失败: Expecting value`` 让整个抢票崩溃，这里在
        预热窗口内重试若干次，避免一次网络/响应抖动让任务中断。
        """

        max_resolve = 3
        for attempt in range(1, max_resolve + 1):
            try:
                buyers, pay_money = await asyncio.gather(
                    self._resolve_buyers(), self._resolve_price()
                )
                if pay_money <= 0 and not self._primary_target_failed():
                    raise RuntimeError("票价无效，请重新加载演出并选择票档")
                return buyers, pay_money
            except Exception as exc:  # noqa: BLE001
                if _is_permanent_resolve_error(exc) or attempt >= max_resolve:
                    raise
                self._emit(f"预热数据获取失败，重试（{attempt}/{max_resolve}）: {exc}", "warn")
                await asyncio.sleep(min(1.0 * attempt, 3.0))
        raise RuntimeError("预热数据获取失败")  # 理论不可达，满足类型检查

    def _primary_target_failed(self) -> bool:
        key = (self.config.project_id, self.config.screen_id, self.config.sku_id)
        return self._ctx.multi_target_mode and any(
            (item.get("project_id"), item.get("screen_id"), item.get("sku_id")) == key
            and item.get("status") == "failed"
            for item in self.status.target_results
        )

    def _clear_retry_status(self) -> None:
        self._ctx.clear_retry_status()

    def _remaining_delay(self, delay: float, deadline: datetime | None) -> float:
        if deadline is not None:
            return max(0.0, min(delay, self._clock.remaining_seconds(deadline)))
        return max(0.0, delay)

    async def _sleep_before_retry(self, result: AttemptResult, deadline: datetime | None = None) -> None:
        delay = self._remaining_delay(result.retry_delay, deadline)
        if delay <= 0:
            return
        if result.kind is ResultKind.RISK:
            if result.retry_reason == "风控处理失败":
                self._set_phase(GrabPhase.RATE_LIMIT_COOLDOWN)
            elif self.strategy.burst is not None:
                self._set_phase(self.strategy.burst.phase)
        delay_ms = int(round(delay * 1000))
        self.status.retry_delay_ms = delay_ms
        await self._ctx.sleep_with_telemetry(
            delay,
            delay_ms,
            result.retry_reason,
            f"等待 {delay_ms}ms 后重试（{result.retry_reason}）",
            attempt=self.status.attempts,
            code=result.code,
            retry_delay_ms=delay_ms,
            retry_reason=result.retry_reason,
        )

    async def _sleep_continue_burst(
        self,
        deadline: datetime | None = None,
        *,
        code: int | None = None,
    ) -> None:
        """库存不足但尚未达到回监控的冲刺轮数时，给一个自适应间隔再继续冲刺。"""

        delay = self._remaining_delay(self._pacing.retry_delay(), deadline)
        if delay <= 0:
            return
        delay_ms = int(round(delay * 1000))
        await self._ctx.sleep_with_telemetry(
            delay,
            delay_ms,
            "库存不足继续冲刺",
            f"库存不足，继续冲刺（{delay_ms}ms 后重试）",
            attempt=self.status.attempts,
            code=code,
        )

    def _record_burst_finish(self, decision: BurstDecision) -> None:
        self._recorder.record(
            self.status,
            "burst_finish",
            endpoint=self.status.last_endpoint,
            attempt=self.status.attempts,
            code=self.status.last_code,
            outcome=decision.reason,
            burst_attempts=decision.burst_attempts,
            burst_rate_limits=decision.burst_rate_limits,
            burst_sold_outs=decision.burst_sold_outs,
        )
        self._emit(
            (
                "本轮冲刺结束："
                f"{decision.reason}，下单 {decision.burst_attempts} 次，"
                f"限流 {decision.burst_rate_limits} 次，库存不足 {decision.burst_sold_outs} 次"
            ),
            "info",
        )

    def _burst_pause_seconds(self, result: AttemptResult, *, return_burst: bool) -> float:
        # 单轮额度耗尽不应缩短此次响应要求的限流/网络/风控退避。
        # 回流冲刺期间已消耗的监控间隔由监控调度器扣除，不从这里重新计时。
        interval = self._pacing.retry_delay() if return_burst else self.config.monitor_interval_ms / 1000.0
        return max(interval, result.retry_delay)

    async def _sleep_between_bursts(self, delay: float, deadline: datetime | None) -> None:
        delay = self._remaining_delay(delay, deadline)
        if delay <= 0:
            return

        delay_ms = int(round(delay * 1000))
        await self._ctx.sleep_with_telemetry(
            delay,
            delay_ms,
            "burst 间隔等待",
            f"等待 {delay_ms}ms 后进入下一轮监控/冲刺",
        )

    def _reset_run_state(self, *, running: bool = False) -> None:
        """初始化每次运行拥有的状态，避免上一次运行的数据残留。"""

        self.status = GrabberStatus(running=running)
        self.strategy = BalancedStrategyController()
        self._attempt_ms_total = 0
        self._pacing = PacingController(self.config, self.status)
        if running:
            self.status.dynamic_interval_ms = int(round(self._pacing.dynamic_interval * 1000))
        self._tokens = PrepareTokenCache()
        self._clock = GrabClock(self.config, self._emit, self._set_phase)
        self._recorder = RunRecorder()
        self._captcha_notified = False
        self._ctx = GrabContext(
            config=self.config,
            status=self.status,
            recorder=self._recorder,
            pacing=self._pacing,
            tokens=self._tokens,
            clock=self._clock,
            emit=self._emit,
            emit_status=self._emit_status,
            set_phase=self._set_phase,
        )
        self._monitor = ReturnTicketMonitor(self._ctx)
        self._executor = OrderExecutor(self._ctx, self._invoke_risk_handler)
        self._primary_target: TicketTarget | None = None
        self._start_target: datetime | None = None
        self._skip_start_burst = False

    async def _sync_server_time(self, label: str) -> None:
        """同步服务端时间偏移；失败时保留当前偏移，不影响抢票。"""

        if not self.config.time_sync_enabled or self._client is None:
            return
        if not hasattr(self._client, "sync_server_time"):
            return
        try:
            offset_ms = await self._client.sync_server_time()
        except Exception as exc:  # noqa: BLE001
            self._emit(f"{label}服务端时间同步失败，保留当前偏移: {exc}", "warn")
            self._record_time_sync(label, "failed")
            return
        if offset_ms is None:
            self._emit(f"{label}服务端时间同步不可信，保留当前偏移", "warn")
            self._record_time_sync(label, "untrusted")
            return
        self._emit(f"{label}服务端时间偏移估算 {offset_ms}ms", "info")
        self.status.time_offset_ms = offset_ms
        self._clock.set_offset_ms(offset_ms)
        self._record_time_sync(label, "ok")
        self._emit_status()

    def _record_time_sync(self, label: str, outcome: str) -> None:
        self._recorder.record(
            self.status,
            "time_sync",
            endpoint="time_sync",
            outcome=outcome,
            diagnostics={"label": label},
        )

    def _hot_project_hint(self, project: ticket.Project | None) -> None:
        """热门项目的 createV2 常被网关 429；只提示，不改动请求协议。"""

        if project is None or not project.hot_project:
            return
        cookies = getattr(self._client, "cookies", None) or {}
        missing = [name for name in ("buvid3", "_uuid") if not cookies.get(name)]
        message = "该演出为热门项目（hotProject），下单接口可能被网关直接 429 拦截"
        if missing:
            message += f"；当前 Cookie 缺少 {'、'.join(missing)}，建议从浏览器完整复制 Cookie"
        self._emit(message, "warn")

    def _should_skip_start_burst(self, late_seconds: float, primary_target: TicketTarget) -> bool:
        """已错过开售且首发票档快照显示无票时，首发冲刺只会白白消耗限流额度。"""

        if not self.config.return_monitor_enabled or self._start_target is None:
            return False
        if late_seconds <= _LATE_START_SKIP_SECONDS or self._primary_target is None:
            return False
        if self._primary_target_failed():
            return False
        return not grab_targets.looks_available(self.config, primary_target)

    async def _prepare_run(self) -> tuple[list[ticket.Buyer], TicketTarget, datetime | None]:
        """预热连接、解析购票信息，然后等待开抢。"""

        assert self._client is not None
        start_target = self._clock.parse(self.config.start_time, "开抢时间")
        self._start_target = start_target
        late_seconds = -self._clock.remaining_seconds(start_target) if start_target is not None else 0.0
        # 立即开抢或剩余时间太短时不等待时间同步，优先保证首单请求。
        if start_target is not None and self._clock.remaining_seconds(start_target) > MIN_SECONDS_FOR_TIME_SYNC:
            await self._sync_server_time("启动时")

        self._set_phase(GrabPhase.PREWARM)
        await self._clock.wait_until_prewarm(start_target)
        self._emit("开始抢票预热", "info")
        if self.config.connection_prewarm_enabled and hasattr(self._client, "prewarm_connection"):
            try:
                self.status.prewarm_ok = await self._client.prewarm_connection()
            except Exception as exc:  # noqa: BLE001
                self.status.prewarm_ok = False
                self._emit(f"会员购连接预热异常，将继续抢票: {exc}", "warn")
                self._emit_status()
            else:
                if self.status.prewarm_ok:
                    self._emit(f"会员购连接已预热（{self.status.transport or 'http'}）", "info")
                else:
                    self._emit("会员购连接预热失败，将继续抢票", "warn")
                self._emit_status()

        if await self._client.gen_bili_ticket():
            self._emit("bili_ticket 已刷新", "info")
        else:
            self._emit("bili_ticket 生成失败，将继续抢票", "warn")

        deadline: datetime | None = None
        if self.config.return_monitor_enabled:
            deadline = self._clock.parse(self.config.monitor_end_time, "监控截止时间")
            if deadline is None:
                raise RuntimeError("启用回流票监控时必须设置监控截止时间")
            if self._clock.now(deadline) >= deadline:
                raise RuntimeError("监控截止时间已过期")

        buyers, pay_money = await self._resolve_prewarm_data()
        self._hot_project_hint(self._ctx.last_project)
        if start_target is not None:
            remaining = self._clock.remaining_seconds(start_target)
            if remaining > MIN_SECONDS_FOR_TIME_SYNC:
                # 预热/解析数据可能耗时，开抢前再校准一次，避免使用过期的偏移。
                await self._sync_server_time("开抢前")
        self._ctx.current_pay_money = pay_money
        primary_target = self._primary_target or TicketTarget(
            project_id=self.config.project_id,
            screen_id=self.config.screen_id,
            sku_id=self.config.sku_id,
            desc=f"sku_id={self.config.sku_id}",
            price=pay_money,
        )
        self._ctx.set_active_target(primary_target)
        if self.config.return_monitor_enabled:
            project = self._ctx.last_project
            if project is None:
                assert self._client is not None
                project = await ticket.get_project(self._client, self.config.project_id)
                self._ctx.last_project = project
            monitor_targets = self._ctx.monitor_targets(project)
            self.status.last_monitor_candidates = grab_targets.format_monitor_candidates(monitor_targets)
            self._emit(
                f"回流监控目标共 {len(grab_targets.monitor_target_refs(self.config))} 个，"
                f"当前演出：{self.status.last_monitor_candidates}",
                "info",
            )
            self._emit_status()
        self._emit(
            (
                f"购票人 {len(buyers)} 人，首发票档 {primary_target.desc} "
                f"票价 {primary_target.price / 100:.2f} 元"
            ) if not self._primary_target_failed() else f"购票人 {len(buyers)} 人，将直接监控其余有效目标",
            "info",
        )
        self._skip_start_burst = self._should_skip_start_burst(late_seconds, primary_target)
        prewarm_project = self._ctx.last_project
        self._recorder.record(
            self.status,
            "prewarm_done",
            stock_status=grab_targets.format_stock_status(primary_target) if self._primary_target else "",
            outcome="skip_start_burst" if self._skip_start_burst else "ready",
            diagnostics={
                "hot_project": True if prewarm_project is not None and prewarm_project.hot_project else None,
                **self._start_delta_diagnostics(),
            },
        )

        await self._clock.wait_until_start(start_target)
        if self._skip_start_burst:
            self._emit(
                f"开售已过 {late_seconds:.0f}s 且首发票档显示无票，跳过首发冲刺，直接进入回流监控",
                "warn",
            )
            self._recorder.record(
                self.status,
                "start_burst_skipped",
                stock_status=grab_targets.format_stock_status(primary_target),
                outcome="late_sold_out",
                diagnostics=self._start_delta_diagnostics(),
            )
            return buyers, primary_target, deadline

        self._set_phase(GrabPhase.START_BURST)
        self._emit("开始抢票", "info")
        if self.config.return_monitor_enabled:
            self._emit("回流票监控已启用；先对首发票档短冲刺，之后低频监控候选票档", "info")

        return buyers, primary_target, deadline

    async def _run_order_loop(
        self,
        buyers: list[ticket.Buyer],
        primary_target: TicketTarget,
        deadline: datetime | None,
    ) -> None:
        """执行首发冲刺与回流监控，直到停止或达到尝试上限。"""

        extra_params: dict[str, Any] = {}
        previous_target_key: tuple[int, int, int] | None = None
        initial_burst_pending = (
            self.config.return_monitor_enabled
            and not self._primary_target_failed()
            and not self._skip_start_burst
        )
        next_burst_pause = 0.0

        while self.status.attempts < self.config.max_attempts:
            if self._monitor_finished(deadline):
                return
            burst_targets = [primary_target]
            if self.config.return_monitor_enabled:
                if initial_burst_pending:
                    initial_burst_pending = False
                    self._start_burst(GrabPhase.START_BURST, primary_target)
                else:
                    assert deadline is not None
                    monitor_result = await self._monitor.wait_for_return_ticket(deadline)
                    if not monitor_result:
                        return
                    burst_targets = list(monitor_result)
                    self._start_burst(GrabPhase.RETURN_BURST, burst_targets[0])
            else:
                if next_burst_pause > 0:
                    await self._sleep_between_bursts(next_burst_pause, None)
                    next_burst_pause = 0.0
                self._start_burst(GrabPhase.START_BURST, primary_target)

            target_index = 0
            refreshed_return_targets = False
            while self.status.attempts < self.config.max_attempts:
                if self._monitor_finished(deadline):
                    return
                target = burst_targets[min(target_index, len(burst_targets) - 1)]
                target_key = (target.project_id or self.config.project_id, target.screen_id, target.sku_id)
                if target_key != previous_target_key:
                    # gaia_vtoken 只随本目标的重试使用，不携带到另一个演出或场次。
                    extra_params.clear()
                    previous_target_key = target_key
                if self.strategy.burst is not None:
                    self._set_phase(self.strategy.burst.phase)
                self._ctx.set_active_target(target)
                self._clear_retry_status()
                self.status.effective_delay_ms = 0
                self._emit_status()
                result = await self._executor.attempt(buyers, target, extra_params)
                if result.outcome is AttemptOutcome.SUCCESS:
                    if not self._ctx.multi_target_mode:
                        return
                    if self._monitor_finished(deadline):
                        return
                    self.status.finished_reason = ""
                    self._clear_retry_status()
                    self._emit("此目标订单已生成，继续监控其余目标，请及时付款", "success")
                    self._emit_status()
                    next_burst_pause = self._pacing.interval_seconds()
                    break
                if result.outcome is AttemptOutcome.STOP:
                    if self._ctx.multi_target_mode and result.code in {100016, 100017, 209001}:
                        self._ctx.fail_target(target, self.status.last_message)
                        self.status.finished_reason = ""
                        self._emit("此目标不可购买，继续监控其余目标", "warn")
                        self._emit_status()
                        next_burst_pause = self._pacing.interval_seconds()
                        break
                    return
                if self._ctx.multi_target_mode and result.retry_reason == "等待已有订单支付":
                    # 一个目标被待支付订单阻塞时，让监控轮转到其他演出。
                    next_burst_pause = result.retry_delay
                    break
                return_burst_active = (
                    self.config.return_monitor_enabled and self.strategy.in_return_burst()
                )
                burst_decision = self.strategy.record_attempt(result)
                # 冲刺额度先于候选切换生效，避免结束后继续使用已清空的 burst。
                if burst_decision.finished:
                    self._record_burst_finish(burst_decision)
                    next_burst_pause = self._burst_pause_seconds(result, return_burst=return_burst_active)
                    if (
                        return_burst_active
                        and not self._ctx.multi_target_mode
                        and burst_decision.reason in {"rate_limit_wall", "attempt_wall"}
                    ):
                        # 额度耗尽说明这个演出刚有回流；下一轮监控先复查它，再恢复轮转。
                        # 多目标模式按单次冲刺公平轮转，不做粘滞。
                        self._monitor.prefer_project_once(target.project_id or self.config.project_id)
                    break
                sold_out_result = (
                    result.outcome is AttemptOutcome.SOLD_OUT or result.kind is ResultKind.SOLD_OUT
                )
                if sold_out_result and return_burst_active:
                    if target_index + 1 < len(burst_targets):
                        previous = target
                        target_index += 1
                        next_target = burst_targets[target_index]
                        self._emit(
                            (
                                f"{previous.desc} 库存不足，改试候选票档 "
                                f"{next_target.desc}（sku_id={next_target.sku_id}）"
                            ),
                            "warn",
                        )
                        await self._sleep_continue_burst(deadline, code=result.code)
                        continue
                    if self.status.attempts < self.config.max_attempts:
                        await self._sleep_continue_burst(deadline, code=result.code)
                        continue
                if result.code == 100001 and return_burst_active and not refreshed_return_targets:
                    refreshed_return_targets = True
                    self._monitor.defer_next_check(result.retry_delay, reason=result.retry_reason)
                    refreshed_targets = await self._monitor.refresh_return_targets(
                        deadline,
                        project_id=target.project_id or self.config.project_id,
                    )
                    if refreshed_targets:
                        burst_targets = refreshed_targets
                        target_index = 0
                        self._emit(
                            (
                                "接口提示暂无可售/状态波动，已复检项目详情并切到 "
                                f"{burst_targets[0].desc}（sku_id={burst_targets[0].sku_id}）"
                            ),
                            "info",
                        )
                        continue
                    # 复检失败/已售罄后丢弃旧候选；特别是监控触发限流时，
                    # 不能拿旧的拥堵重试间隔继续 create 绕过共享冷却。
                    # 复检已经消耗下单退避；后续间隔/冷却由监控自身保留。
                    next_burst_pause = 0.0
                    break
                if sold_out_result and self.config.return_monitor_enabled:
                    if self.status.attempts < self.config.max_attempts:
                        await self._sleep_continue_burst(deadline, code=result.code)
                    continue
                if self.status.attempts < self.config.max_attempts:
                    await self._sleep_before_retry(result, deadline)

            if self.config.return_monitor_enabled:
                self.strategy.end_burst()
                self._monitor.defer_next_check(
                    next_burst_pause,
                    reason=result.retry_reason,
                    rate_limited=(
                        result.kind is ResultKind.RATE_LIMIT or result.retry_reason == "风控处理失败"
                    ),
                )
                next_burst_pause = 0.0

        self.status.finished_reason = "达到最大尝试次数"
        self._clear_retry_status()
        self._emit("已达到最大尝试次数，停止", "warn")

    def _monitor_finished(self, deadline: datetime | None) -> bool:
        """每轮监控与每次下单前检查共享终止条件。"""

        if self._ctx.multi_target_mode and not self._ctx.has_pending_targets():
            failed = sum(item.get("status") == "failed" for item in self.status.target_results)
            self.status.finished_reason = "所有目标均已处理" if failed else "所有目标订单已生成"
            self._clear_retry_status()
            return True
        if deadline is not None and self._clock.remaining_seconds(deadline) <= 0:
            self.status.finished_reason = "达到监控截止时间"
            self._clear_retry_status()
            return True
        return False

    async def _run(self) -> None:
        self._reset_run_state(running=True)
        self._recorder.start(self.status, TELEMETRY_DIR)
        self._emit_status()
        try:
            self._client = BiliClient(self.config.cookie, http2_enabled=self.config.http2_enabled)
            self.status.transport = getattr(self._client, "transport", "")
            if not self._client.is_logged_in:
                self._emit("Cookie 不完整或未登录，无法抢票", "error")
                self.status.finished_reason = "未登录"
                return
            buyers, primary_target, deadline = await self._prepare_run()
            await self._run_order_loop(buyers, primary_target, deadline)
        except asyncio.CancelledError:
            self.status.finished_reason = "已手动停止"
            self._emit("已手动停止", "warn")
            raise
        except Exception as exc:  # noqa: BLE001
            self._emit(f"运行异常: {exc}", "error")
            self.status.finished_reason = str(exc)
        finally:
            self.status.running = False
            self._clear_retry_status()
            self.status.effective_delay_ms = 0
            self._set_phase(GrabPhase.FINISHED)
            self._recorder.record(self.status, "run_finish", outcome=self.status.finished_reason or "finished")
            self._emit_status()
            unfinished_multi = self._ctx.multi_target_mode and self._ctx.has_pending_targets()
            if (not self.status.success or unfinished_multi) and self.status.finished_reason != "已手动停止":
                reason = self.status.finished_reason or "任务已结束"
                await self._send_notification(
                    "会员购抢票任务结束",
                    f"{reason}\n已尝试 {self.status.attempts} 次，已生成 {len(self.status.orders)} 笔订单。",
                )
            if self._client:
                await self._client.aclose()
                self._client = None

    async def _handle_risk(self, v_voucher: str, extra_params: dict[str, Any]) -> bool:
        if not v_voucher:
            self._emit("触发风控但未获得 v_voucher，稍后重试", "warn")
            return False
        self._emit("触发风控，开始人机验证…", "warn")
        self._set_phase(GrabPhase.CAPTCHA)
        self._emit_status()
        if isinstance(self.solver, ManualSolver) and not self._captcha_notified:
            self._captcha_notified = True
            await self._send_notification(
                "会员购抢票需要人工验证",
                "抢票触发风控，请尽快打开抢票页面完成验证，否则本次尝试会失败。",
            )
        try:
            assert self._client is not None
            grisk_id = await self.risk.handle(self._client, v_voucher)
            extra_params["gaia_vtoken"] = grisk_id
            self._emit("人机验证通过，恢复抢票", "success")
            return True
        except Exception as exc:  # noqa: BLE001
            # 风控只是单次尝试失败，不能因此终止整个抢票任务。
            self._emit(f"风控处理失败: {exc}", "error")
            return False
        finally:
            self.status.waiting_captcha = False
            self._emit_status()

    async def _invoke_risk_handler(self, v_voucher: str, extra_params: dict[str, Any]) -> bool:
        """交给下单执行器的风控入口。

        每次调用时才解析 ``_handle_risk``，因此子类或测试替换该方法后立即生效；
        若在装配执行器时就绑定，替换会被已捕获的旧方法挡住。
        """

        return await self._handle_risk(v_voucher, extra_params)


_PERMANENT_RESOLVE_KEYWORDS = (
    "未匹配",
    "不能重复",
    "必须与购买数量",
    "票价无效",
    "未发售",
)


def _is_permanent_resolve_error(exc: Exception) -> bool:
    message = str(exc)
    return any(keyword in message for keyword in _PERMANENT_RESOLVE_KEYWORDS)
