"""单次下单尝试：预下单、创建订单、按错误码决定下一步动作。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import time
from typing import Any

from . import notify
from .bili import ticket
from .bili.errors import NOT_OPEN_CODES, ResultKind, classify_response, describe
from .grab_context import GrabContext
from .grab_models import AttemptOutcome, AttemptResult, GrabPhase, TicketTarget

# 风控处理需要 Grabber 持有的验证码 solver，由外部注入。
RiskHandlerCallback = Callable[[str, dict[str, Any]], Awaitable[bool]]

# 开售边界“未开售”的快速重试：只在开抢冲刺内，连续最多 8 次。
_NOT_OPEN_FAST_RETRY_LIMIT = 8
_NOT_OPEN_FAST_RETRY_SECONDS = 0.1
_NOT_OPEN_RETRY_REASON = "未到开售时刻，快速重试"
# 服务端 Retry-After 只在合理范围内采纳，避免异常值把任务挂起。
_RETRY_AFTER_MIN_SECONDS = 1.0
_RETRY_AFTER_MAX_SECONDS = 60.0


def has_pending_order(message: str, code: int | None = None) -> bool:
    """会员购在已锁单/待支付时可能只返回提示文案，而不是标准成功码。"""

    return code in {100003, 100048, 100079} or "尚未完成订单" in message or "待支付" in message


def retry_after_seconds(value: str) -> float:
    """解析秒数形式的 Retry-After；无效值返回 0，有效值限制在 [1s, 60s]。"""

    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return 0.0
    if seconds != seconds or seconds <= 0:
        return 0.0
    return min(max(seconds, _RETRY_AFTER_MIN_SECONDS), _RETRY_AFTER_MAX_SECONDS)


def response_diagnostics(result: ticket.PrepareResult | ticket.CreateResult) -> dict[str, Any]:
    """失败响应写入复盘的网关诊断；只保留非空字段，不写凭据本身。"""

    diagnostics: dict[str, Any] = {
        "http_status": result.http_status or None,
        "retry_after": result.retry_after,
        "trace_id": result.trace_id,
        "bili_status_code": result.bili_status_code,
        "error_preview": result.error_preview,
        "v_voucher_present": bool(result.v_voucher) or None,
    }
    return {name: value for name, value in diagnostics.items() if value not in (None, "")}


class OrderExecutor:
    """执行下单尝试并把结果翻译成状态机动作。"""

    def __init__(self, ctx: GrabContext, handle_risk: RiskHandlerCallback) -> None:
        self._ctx = ctx
        self._handle_risk = handle_risk
        self._attempt_ms_total = 0
        self._not_open_streak = 0

    # ---- 结果构造 ----
    def _retry_result(
        self,
        reason: str,
        delay: float,
        *,
        code: int | None = None,
        kind: ResultKind | None = None,
        endpoint: str = "",
    ) -> AttemptResult:
        self._ctx.status.retry_reason = reason
        self._ctx.status.retry_delay_ms = int(round(delay * 1000))
        return AttemptResult(
            AttemptOutcome.RETRY,
            retry_delay=delay,
            retry_reason=reason,
            code=code,
            kind=kind,
            endpoint=endpoint,
        )

    def _outcome_result(
        self,
        outcome: AttemptOutcome,
        *,
        code: int | None = None,
        kind: ResultKind | None = None,
        endpoint: str = "",
    ) -> AttemptResult:
        if outcome is not AttemptOutcome.RETRY:
            self._ctx.clear_retry_status()
        return AttemptResult(outcome, code=code, kind=kind, endpoint=endpoint)

    def _rate_limit_delay(self, retry_after: str = "") -> float:
        return self._ctx.pacing.rate_limit_retry_delay(retry_after_seconds(retry_after))

    def _track_not_open(self, code: int) -> None:
        if code not in NOT_OPEN_CODES:
            self._not_open_streak = 0

    def _not_open_retry(self, code: int, kind: ResultKind, endpoint: str) -> AttemptResult | None:
        """开抢冲刺内的“未开售”只说明略早于服务端开放，不计入拥堵也不调整 AIMD。"""

        if code not in NOT_OPEN_CODES or self._ctx.status.phase is not GrabPhase.START_BURST:
            return None
        if self._not_open_streak >= _NOT_OPEN_FAST_RETRY_LIMIT:
            return None
        self._not_open_streak += 1
        return self._retry_result(
            _NOT_OPEN_RETRY_REASON,
            _NOT_OPEN_FAST_RETRY_SECONDS,
            code=code,
            kind=kind,
            endpoint=endpoint,
        )

    # ---- 计时 ----
    def elapsed_ms(self, started_at: float) -> int:
        return max(0, int(round((time.perf_counter() - started_at) * 1000)))

    def _record_attempt_timing(self, started_at: float) -> None:
        status = self._ctx.status
        elapsed = self.elapsed_ms(started_at)
        status.last_attempt_ms = elapsed
        self._attempt_ms_total += elapsed
        if status.attempts > 0:
            status.avg_attempt_ms = int(round(self._attempt_ms_total / status.attempts))

    # ---- 主流程 ----
    async def attempt(
        self,
        buyers: list[ticket.Buyer],
        target: TicketTarget,
        extra_params: dict[str, Any],
    ) -> AttemptResult:
        ctx = self._ctx
        config, status = ctx.config, ctx.status
        assert ctx.client is not None
        ctx.set_active_target(target)
        project_id = target.project_id or config.project_id
        status.attempts += 1
        attempt = status.attempts
        attempt_started_at = time.perf_counter()
        status.last_prepare_ms = 0
        status.last_create_ms = 0
        status.retry_reason = ""
        status.retry_delay_ms = 0
        status.effective_delay_ms = 0

        token = ctx.tokens.reusable(target)
        ptoken = ""
        if token:
            ptoken = ctx.tokens.ptoken
            ctx.emit(f"[{attempt}] 复用 {target.desc} prepare token，跳过预下单", "info")
        else:
            try:
                status.last_endpoint = "prepare"
                prepare_started_at = time.perf_counter()
                prep = await ticket.prepare_order(
                    ctx.client,
                    project_id,
                    target.screen_id,
                    target.sku_id,
                    config.count,
                    buyers,
                )
                status.last_prepare_ms = self.elapsed_ms(prepare_started_at)
                self._track_not_open(prep.code)
                ctx.recorder.record(
                    status,
                    "prepare_result",
                    endpoint="prepare",
                    attempt=attempt,
                    code=prep.code,
                    kind=classify_response(prep.code, prep.v_voucher).value,
                    elapsed_ms=status.last_prepare_ms,
                    outcome="token" if prep.token else "no_token",
                    diagnostics=response_diagnostics(prep) if prep.code != 0 else None,
                )
            except Exception as exc:  # noqa: BLE001 网络抖动等
                status.last_prepare_ms = self.elapsed_ms(prepare_started_at)
                ctx.tokens.clear()
                status.network_errors += 1
                ctx.pacing.on_network_error()
                self._record_attempt_timing(attempt_started_at)
                status.last_endpoint = "prepare"
                ctx.recorder.record(
                    status,
                    "attempt_result",
                    endpoint="prepare",
                    attempt=attempt,
                    elapsed_ms=status.last_prepare_ms,
                    outcome="network_error",
                )
                ctx.emit(f"[{attempt}] prepare 异常: {exc}", "warn")
                ctx.emit_status()
                return self._retry_result(
                    "prepare 网络异常",
                    ctx.pacing.network_retry_delay(),
                    endpoint="prepare",
                )

            if not prep.token:
                ctx.tokens.clear()
                ctx.pacing.on_network_ok()
                self._record_attempt_timing(attempt_started_at)
                return await self.handle_prepare_failure(prep, attempt, extra_params, target=target)

            token = prep.token
            ptoken = prep.ptoken
            ctx.tokens.store(target, token, ptoken)

        if config.return_monitor_enabled:
            deadline = ctx.clock.parse(config.monitor_end_time, "监控截止时间")
            if deadline is not None and ctx.clock.remaining_seconds(deadline) <= 0:
                ctx.tokens.clear()
                self._record_attempt_timing(attempt_started_at)
                status.finished_reason = "达到监控截止时间"
                ctx.emit("已达到监控截止时间，不再创建新订单", "warn")
                ctx.emit_status()
                return self._outcome_result(AttemptOutcome.STOP, endpoint="prepare")

        try:
            status.last_endpoint = "create"
            status.effective_order_attempts += 1
            create_started_at = time.perf_counter()
            result = await ticket.create_order(
                ctx.client,
                project_id,
                target.screen_id,
                target.sku_id,
                config.count,
                token,
                buyers,
                target.price,
                extra_params=extra_params or None,
                ptoken=ptoken,
                contact_name=config.contact_name,
                contact_tel=config.contact_tel,
            )
            status.last_create_ms = self.elapsed_ms(create_started_at)
            ctx.pacing.on_network_ok()
        except Exception as exc:  # noqa: BLE001 网络抖动等
            status.last_create_ms = self.elapsed_ms(create_started_at)
            ctx.tokens.clear()
            status.network_errors += 1
            ctx.pacing.on_network_error()
            self._record_attempt_timing(attempt_started_at)
            status.last_endpoint = "create"
            ctx.recorder.record(
                status,
                "attempt_result",
                endpoint="create",
                attempt=attempt,
                elapsed_ms=status.last_create_ms,
                outcome="network_error",
            )
            ctx.emit(f"[{attempt}] create 异常: {exc}", "warn")
            ctx.emit_status()
            return self._retry_result(
                "create 网络异常",
                ctx.pacing.network_retry_delay(),
                endpoint="create",
            )

        self._record_attempt_timing(attempt_started_at)

        # 默认让 token 失效；仅在拥堵可重试时短时复用（见末尾分支）
        ctx.tokens.clear()

        status.last_code = result.code
        status.last_message = result.message or describe(result.code)
        self._track_not_open(result.code)
        kind = classify_response(result.code, result.v_voucher)
        ctx.recorder.record(
            status,
            "attempt_result",
            endpoint="create",
            attempt=attempt,
            code=result.code,
            kind=kind.value,
            elapsed_ms=status.last_attempt_ms,
            outcome=result.message or describe(result.code),
            diagnostics=response_diagnostics(result) if result.code != 0 else None,
        )
        ctx.emit(
            f"[{attempt}] code={result.code} {status.last_message}",
            "info",
            code=result.code,
        )
        ctx.emit_status()

        pending_order = has_pending_order(result.message, result.code)
        if ctx.multi_target_mode and pending_order and kind is not ResultKind.SUCCESS:
            return self._wait_for_existing_order(result.code, kind, "create", target)
        if kind is ResultKind.SUCCESS or pending_order:
            return await self._handle_created_order(result, target, kind)

        if kind is ResultKind.FATAL:
            status.finished_reason = status.last_message
            ctx.emit(f"致命错误，停止抢票: {status.last_message}", "error")
            return self._outcome_result(
                AttemptOutcome.STOP,
                code=result.code,
                kind=kind,
                endpoint="create",
            )

        if kind is ResultKind.RISK:
            if classify_response(result.code) is ResultKind.RATE_LIMIT:
                ctx.emit(f"[{attempt}] HTTP {result.code} 携带风控凭据，转入人机验证", "warn")
            ok = await self._handle_risk(result.v_voucher, extra_params)
            if ok:
                return self._retry_result(
                    "风控验证通过",
                    ctx.pacing.interval_seconds(),
                    code=result.code,
                    kind=kind,
                    endpoint="create",
                )
            return self._retry_result(
                "风控处理失败",
                self._rate_limit_delay(result.retry_after),
                code=result.code,
                kind=kind,
                endpoint="create",
            )

        if result.code == 100051:
            return self._retry_result(
                "prepare token 过期，重新预下单",
                ctx.pacing.interval_seconds(),
                code=result.code,
                kind=kind,
                endpoint="create",
            )

        if result.code == 100034 and self.apply_corrected_pay_money(result.pay_money, target):
            return self._retry_result(
                "票价已刷新，重新预下单",
                ctx.pacing.interval_seconds(),
                code=result.code,
                kind=kind,
                endpoint="create",
            )

        if config.return_monitor_enabled and kind is ResultKind.SOLD_OUT:
            status.sold_out_count += 1
            ctx.emit("下单时库存不足", "warn")
            return self._outcome_result(
                AttemptOutcome.SOLD_OUT,
                code=result.code,
                kind=kind,
                endpoint="create",
            )

        if kind is ResultKind.SOLD_OUT:
            status.sold_out_count += 1
            return self._retry_result(
                "库存不足/已售罄",
                ctx.pacing.retry_delay(),
                code=result.code,
                kind=kind,
                endpoint="create",
            )

        if kind is ResultKind.RATE_LIMIT:
            ctx.set_phase(GrabPhase.RATE_LIMIT_COOLDOWN)
            return self._retry_result(
                "请求过频/风控拦截",
                self._rate_limit_delay(result.retry_after),
                code=result.code,
                kind=kind,
                endpoint="create",
            )

        not_open = self._not_open_retry(result.code, kind, "create")
        if not_open is not None:
            ctx.tokens.store(target, token, ptoken)
            return not_open

        status.congestion_count += 1
        ctx.set_phase(GrabPhase.CONGESTION_RETRY)
        ctx.pacing.on_retryable()
        ctx.tokens.store(target, token, ptoken)  # 拥堵可重试，短时复用该 token
        return self._retry_result(
            "接口返回可重试",
            ctx.pacing.retry_delay(),
            code=result.code,
            kind=kind,
            endpoint="create",
        )

    async def handle_prepare_failure(
        self,
        prep: ticket.PrepareResult,
        attempt: int,
        extra_params: dict[str, Any],
        *,
        target: TicketTarget | None = None,
    ) -> AttemptResult:
        """prepare 未拿到 token 时，按错误码决定停止/风控/回流监控/重试。"""

        ctx = self._ctx
        config, status = ctx.config, ctx.status
        code = prep.code
        message = prep.message or describe(code)
        status.last_code = code
        status.last_message = message
        ctx.emit(f"[{attempt}] prepare 失败: {message}", "warn", code=code)
        ctx.emit_status()

        kind = classify_response(code, prep.v_voucher)
        if has_pending_order(message, code):
            if ctx.multi_target_mode:
                return self._wait_for_existing_order(code, kind, "prepare", target)
            status.success = True
            status.finished_reason = "订单已生成"
            ctx.emit(
                f"{message} 请尽快前往 B 站完成支付",
                "success",
            )
            await self._notify_payment_required("", message, target=target)
            return self._outcome_result(
                AttemptOutcome.STOP,
                code=code,
                kind=kind,
                endpoint="prepare",
            )

        if kind is ResultKind.FATAL:
            status.finished_reason = message
            ctx.emit(f"致命错误，停止抢票: {message}", "error")
            return self._outcome_result(
                AttemptOutcome.STOP,
                code=code,
                kind=kind,
                endpoint="prepare",
            )

        if kind is ResultKind.RISK:
            if classify_response(code) is ResultKind.RATE_LIMIT:
                ctx.emit(f"[{attempt}] HTTP {code} 携带风控凭据，转入人机验证", "warn")
            ok = await self._handle_risk(prep.v_voucher, extra_params)
            if ok:
                return self._retry_result(
                    "风控验证通过",
                    ctx.pacing.interval_seconds(),
                    code=code,
                    kind=kind,
                    endpoint="prepare",
                )
            return self._retry_result(
                "风控处理失败",
                self._rate_limit_delay(prep.retry_after),
                code=code,
                kind=kind,
                endpoint="prepare",
            )

        if kind is ResultKind.SOLD_OUT:
            status.sold_out_count += 1
            if config.return_monitor_enabled:
                ctx.emit("预下单时库存不足", "warn")
                return self._outcome_result(
                    AttemptOutcome.SOLD_OUT,
                    code=code,
                    kind=kind,
                    endpoint="prepare",
                )
            return self._retry_result(
                "库存不足/已售罄",
                ctx.pacing.interval_seconds(),
                code=code,
                kind=kind,
                endpoint="prepare",
            )

        if kind is ResultKind.RATE_LIMIT:
            ctx.set_phase(GrabPhase.RATE_LIMIT_COOLDOWN)
            return self._retry_result(
                "请求过频/风控拦截",
                self._rate_limit_delay(prep.retry_after),
                code=code,
                kind=kind,
                endpoint="prepare",
            )

        not_open = self._not_open_retry(code, kind, "prepare")
        if not_open is not None:
            return not_open

        status.congestion_count += 1
        ctx.set_phase(GrabPhase.CONGESTION_RETRY)
        ctx.pacing.on_retryable()
        return self._retry_result(
            "接口返回可重试",
            ctx.pacing.retry_delay(),
            code=code,
            kind=kind,
            endpoint="prepare",
        )

    def _target_label(self, target: TicketTarget | None) -> str:
        ctx = self._ctx
        project_id = (target.project_id if target else ctx.status.target_project_id) or ctx.config.project_id
        screen_id = target.screen_id if target else ctx.status.target_screen_id or ctx.config.screen_id
        sku_id = target.sku_id if target else ctx.status.target_sku_id or ctx.config.sku_id
        project_name = target.project_name if target else ""
        screen_name = target.screen_name if target else ""
        sku_name = target.desc if target else ctx.status.target_sku_desc
        return (
            f"演出 {project_name or project_id}（ID {project_id}） / "
            f"场次 {screen_name or screen_id}（ID {screen_id}） / "
            f"票档 {sku_name or sku_id}（ID {sku_id}）"
        )

    def _wait_for_existing_order(
        self,
        code: int,
        kind: ResultKind,
        endpoint: str,
        target: TicketTarget | None,
    ) -> AttemptResult:
        ctx = self._ctx
        message = "检测到已有订单，当前目标尚未确认下单；请先核对并完成支付，之后继续尝试"
        ctx.status.last_message = message
        ctx.status.finished_reason = ""
        delay = max(
            ctx.config.monitor_interval_ms / 1000.0,
            ctx.config.rate_limit_backoff_ms / 1000.0,
            ctx.pacing.retry_delay(),
        )
        result = self._retry_result("等待已有订单支付", delay, code=code, kind=kind, endpoint=endpoint)
        ctx.emit(f"{self._target_label(target)}：{message}", "warn")
        ctx.emit_status()
        return result

    async def _handle_created_order(
        self, result: ticket.CreateResult, target: TicketTarget, kind: ResultKind
    ) -> AttemptResult:
        ctx = self._ctx
        status = ctx.status
        project_id = target.project_id or ctx.config.project_id
        target_key = (project_id, target.screen_id, target.sku_id)
        if ctx.multi_target_mode and not result.order_id:
            status.finished_reason = "下单返回成功但缺少订单号，结果待核实；已停止自动下单，请检查 B 站订单页"
            status.last_message = status.finished_reason
            ctx.emit(f"{self._target_label(target)}：{status.finished_reason}", "error")
            ctx.emit_status()
            return self._outcome_result(
                AttemptOutcome.STOP, code=result.code, kind=kind, endpoint="create"
            )

        if result.order_id:
            existing = next((order for order in status.orders if order["order_id"] == result.order_id), None)
            if existing is not None:
                existing_key = (existing["project_id"], existing["screen_id"], existing["sku_id"])
                if existing_key != target_key:
                    return self._wait_for_existing_order(result.code, kind, "create", target)
                return self._outcome_result(
                    AttemptOutcome.SUCCESS, code=result.code, kind=kind, endpoint="create"
                )

        status.success = True
        status.order_id = result.order_id
        status.payment_url = ""
        status.pay_qrcode_url = ""
        status.finished_reason = "" if ctx.multi_target_mode else "订单已生成"
        order: dict[str, Any] | None = None
        if result.order_id:
            order = {
                "project_id": project_id,
                "screen_id": target.screen_id,
                "sku_id": target.sku_id,
                "project_name": target.project_name,
                "screen_name": target.screen_name,
                "sku_name": target.desc,
                "order_id": result.order_id,
                "payment_url": "",
                "pay_qrcode_url": "",
            }
            # 在任何付款信息/推送 await 前保存已确认订单，取消任务也不能丢失已锁单结果。
            status.orders.append(order)
            ctx.complete_target(target, order)
        success_message = result.message or "订单已生成，请在 10 分钟内完成支付"
        ctx.emit(
            f"{self._target_label(target)}：{success_message} 请尽快前往 B 站完成支付",
            "success",
            order_id=result.order_id,
        )
        ctx.emit_status()
        await self._prepare_payment_info(result.order_id, order)
        await self._notify_payment_required(
            result.order_id, success_message, payment_url=status.payment_url, target=target
        )
        return self._outcome_result(
            AttemptOutcome.SUCCESS, code=result.code, kind=kind, endpoint="create"
        )

    # ---- 票价校正 ----
    def apply_corrected_pay_money(self, pay_money: int, target: TicketTarget | None = None) -> bool:
        ctx = self._ctx
        if pay_money <= 0:
            return False
        if ctx.config.count > 1 and pay_money % ctx.config.count == 0:
            pay_money = pay_money // ctx.config.count
        current_price = target.price if target is not None else ctx.current_pay_money
        if pay_money <= 0 or pay_money == current_price:
            return False
        if target is not None:
            target.price = pay_money
        ctx.current_pay_money = pay_money
        target_label = f"{target.desc} " if target is not None else ""
        ctx.emit(f"{target_label}票价已按接口提示刷新为 {pay_money / 100:.2f} 元", "warn")
        return True

    # ---- 抢中后的支付信息与推送 ----
    async def _prepare_payment_info(self, order_id: str, order: dict[str, Any] | None = None) -> None:
        ctx = self._ctx
        ctx.status.payment_url = ""
        ctx.status.pay_qrcode_url = ""
        if not ctx.config.payment_link_enabled or not order_id:
            return
        ctx.status.payment_url = ticket.get_order_detail_url(order_id)
        if order is not None:
            order["payment_url"] = ctx.status.payment_url
        try:
            assert ctx.client is not None
            ctx.status.pay_qrcode_url = await ticket.get_pay_qrcode_url(ctx.client, order_id)
        except Exception as exc:  # noqa: BLE001
            ctx.emit(f"支付二维码获取失败: {exc}", "warn")
        finally:
            if order is not None:
                order["pay_qrcode_url"] = ctx.status.pay_qrcode_url
            ctx.recorder.record(
                ctx.status,
                "payment_info",
                endpoint="payment",
                attempt=ctx.status.attempts,
                code=ctx.status.last_code,
                outcome="ready" if ctx.status.payment_url else "unavailable",
            )
            ctx.emit_status()

    async def _notify_payment_required(
        self,
        order_id: str,
        message: str = "订单已生成",
        *,
        payment_url: str = "",
        target: TicketTarget | None = None,
    ) -> None:
        ctx = self._ctx
        try:
            title = "会员购订单待支付"
            body = (
                f"订单 {order_id} 已生成，请在 10 分钟内支付"
                if order_id
                else f"{message} 请尽快前往 B 站订单页支付"
            )
            body = f"{self._target_label(target)}\n{body}"
            if payment_url:
                body = f"{body}\n付款页：{payment_url}"
            await notify.send_all(
                ctx.config.notify,
                title=title,
                body=body,
            )
        except Exception as exc:  # noqa: BLE001
            ctx.emit(f"推送失败: {exc}", "warn")
