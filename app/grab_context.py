"""一次抢票运行的共享上下文：协作组件与公共的状态写入。

监控和下单执行各需要六七个依赖，逐个传参会让签名失控；这里把它们聚成一个
对象，同时收拢几处必须保持写入顺序的 status 同步逻辑。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import grab_targets
from .bili import ticket
from .config import AppConfig, MonitorTargetConfig
from .grab_clock import GrabClock
from .grab_models import GrabPhase, GrabberStatus, TicketTarget
from .grab_pacing import PacingController, PrepareTokenCache
from .grab_reporting import RunRecorder


@dataclass
class GrabContext:
    config: AppConfig
    status: GrabberStatus
    recorder: RunRecorder
    pacing: PacingController
    tokens: PrepareTokenCache
    clock: GrabClock
    emit: Callable[..., None]
    emit_status: Callable[[], None]
    set_phase: Callable[[GrabPhase], None]
    client: Any = None
    last_project: ticket.Project | None = field(default=None)
    current_pay_money: int = 0

    async def sleep_with_telemetry(
        self,
        delay: float,
        delay_ms: int,
        outcome: str,
        message: str,
        *,
        emit_status: bool = True,
        record_telemetry: bool = True,
        attempt: int | None = None,
        code: int | None = None,
        **emit_fields: Any,
    ) -> None:
        """各类重试等待共用的记录与休眠：写复盘、播报、再 sleep。"""

        self.status.effective_delay_ms = delay_ms
        if record_telemetry:
            self.recorder.record(
                self.status,
                "retry_sleep",
                attempt=attempt,
                code=code,
                delay_ms=delay_ms,
                outcome=outcome,
            )
        self.emit(message, "info", **emit_fields)
        if emit_status:
            self.emit_status()
        await asyncio.sleep(delay)

    def set_active_target(self, target: TicketTarget) -> None:
        key = self.target_key(target)
        previous = (self.status.target_project_id, self.status.target_screen_id, self.status.target_sku_id)
        if self.status.target_sku_id and previous != key:
            self.tokens.clear()
        self.status.target_project_id, self.status.target_screen_id, _ = key
        self.status.target_sku_id = target.sku_id
        self.status.target_sku_desc = target.desc or str(target.sku_id)

    def target_key(self, target: TicketTarget) -> tuple[int, int, int]:
        return target.project_id or self.config.project_id, target.screen_id, target.sku_id

    @property
    def multi_target_mode(self) -> bool:
        return self.config.return_monitor_enabled and self.config.return_monitor_continue_after_success

    def pending_target_refs(self) -> list[MonitorTargetConfig]:
        completed = {
            (result.get("project_id"), result.get("screen_id"), result.get("sku_id"))
            for result in self.status.target_results
            if result.get("status") in {"success", "failed"}
        }
        return [ref for ref in grab_targets.monitor_target_refs(self.config) if ref.key not in completed]

    def has_pending_targets(self) -> bool:
        return bool(self.pending_target_refs())

    def _record_target_result(self, target: TicketTarget, result: dict[str, Any]) -> None:
        project_id, screen_id, sku_id = self.target_key(target)
        identity = {"project_id": project_id, "screen_id": screen_id, "sku_id": sku_id}
        self.status.target_results = [
            previous for previous in self.status.target_results
            if any(previous.get(name) != value for name, value in identity.items())
        ]
        self.status.target_results.append({
            "project_name": target.project_name,
            "screen_name": target.screen_name,
            "sku_name": target.desc,
            **result,
            **identity,
        })
        self.status.monitor_target_count = len(self.pending_target_refs())

    def complete_target(self, target: TicketTarget, order: dict[str, Any]) -> None:
        """登记成功目标；可继续补充的支付信息只保留在 orders 中。"""

        self._record_target_result(target, {"order_id": order.get("order_id", ""), "status": "success"})

    def fail_target(self, target: TicketTarget, message: str) -> None:
        self._record_target_result(target, {"status": "failed", "message": message})

    def clear_retry_status(self) -> None:
        self.status.retry_reason = ""
        self.status.retry_delay_ms = 0

    def monitor_targets(self, project: ticket.Project) -> list[TicketTarget]:
        """只处理当前项目的未完成目标，缺失目标单独结束。"""

        targets: list[TicketTarget] = []
        for order, ref in enumerate(self.pending_target_refs()):
            if ref.project_id != project.project_id:
                continue
            try:
                target = grab_targets.target_from_ref(ref, project, order)
            except RuntimeError:
                target = TicketTarget(
                    ref.screen_id, ref.sku_id, ref.sku_name or str(ref.sku_id), 0,
                    project_id=ref.project_id, project_name=ref.project_name, screen_name=ref.screen_name,
                )
                message = f"项目 {ref.project_id} 中未找到场次 {ref.screen_id} / 票档 {ref.sku_id}，停止该目标"
                self.fail_target(target, message)
                self.emit(message, "warn")
                continue
            if target.price <= 0:
                message = f"项目 {ref.project_id} / 场次 {ref.screen_id} / 票档 {ref.sku_id} 票价无效，停止该目标"
                self.fail_target(target, message)
                self.emit(message, "warn")
                continue
            targets.append(target)
        self.status.monitor_target_count = len(self.pending_target_refs())
        return targets

    def available_monitor_targets(self, project: ticket.Project) -> list[TicketTarget]:
        targets = self.monitor_targets(project)
        self.status.last_monitor_candidates = grab_targets.format_monitor_candidates(targets)
        return grab_targets.available_targets(self.config, targets)
