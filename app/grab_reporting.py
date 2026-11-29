"""运行复盘记录及统一的报告序列化。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from .grab_models import GrabberStatus

_MONITOR_EVENTS = frozenset({"monitor_check", "monitor_refresh"})
_MONITOR_SAMPLE_SECONDS = 60.0
# 单个复盘分段上限；超过后写入 <run_id>.2.jsonl、.3.jsonl……
_MAX_SEGMENT_BYTES = 20 * 1024 * 1024


# 对外报告的字段白名单：GrabberStatus 里其余字段属于内部节奏控制，不下发。
# 新增状态字段时，只有在这里登记后才会出现在报告里。
_REPORT_FIELDS: tuple[str, ...] = (
    "run_id",
    "phase",
    "running",
    "success",
    "finished_reason",
    "attempts",
    "monitor_checks",
    "effective_order_attempts",
    "rate_limit_count",
    "congestion_count",
    "sold_out_count",
    "network_errors",
    "telemetry_path",
    "order_id",
    "payment_url",
    "pay_qrcode_url",
    "time_offset_ms",
    "prewarm_ok",
    "transport",
    "target_sku_id",
    "target_sku_desc",
    "monitor_target_count",
    "last_monitor_candidates",
    "target_project_id",
    "target_screen_id",
    "orders",
    "target_results",
)


def build_report(status: GrabberStatus | None = None, *, elapsed_ms: int = 0) -> dict[str, Any]:
    """无任务时也使用相同的字段和默认值。"""

    if status is None:
        status = GrabberStatus()
    snapshot = status.to_dict()
    report: dict[str, Any] = {name: snapshot[name] for name in _REPORT_FIELDS}
    report["elapsed_ms"] = elapsed_ms
    return report


class RunRecorder:
    """仅写入允许的复盘字段；磁盘错误不影响抢票。"""

    def __init__(self) -> None:
        self.path: Path | None = None
        self.started_at: float | None = None
        self._last_monitor_signature: tuple[str, str, int | None, str, str] | None = None
        self._last_monitor_record_at: float | None = None
        self._suppressed_monitor_events = 0
        self._segment_path: Path | None = None
        self._segment_index = 1
        self._segment_bytes = 0

    def start(self, status: GrabberStatus, directory: Path) -> None:
        run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
        status.run_id = run_id
        self.path = directory / f"{run_id}.jsonl"
        status.telemetry_path = str(self.path)
        self.started_at = time.perf_counter()
        self._last_monitor_signature = None
        self._last_monitor_record_at = None
        self._suppressed_monitor_events = 0
        self._segment_path = self.path
        self._segment_index = 1
        self._segment_bytes = 0
        self.record(status, "run_start", outcome="running")

    def report(self, status: GrabberStatus) -> dict[str, Any]:
        elapsed_ms = 0
        if self.started_at is not None:
            elapsed_ms = int(round((time.perf_counter() - self.started_at) * 1000))
        return build_report(status, elapsed_ms=elapsed_ms)

    def record(
        self,
        status: GrabberStatus,
        event: str,
        *,
        endpoint: str = "",
        attempt: int | None = None,
        code: int | None = None,
        kind: str = "",
        delay_ms: int | None = None,
        elapsed_ms: int | None = None,
        stock_status: str = "",
        outcome: str = "",
        burst_attempts: int | None = None,
        burst_rate_limits: int | None = None,
        burst_sold_outs: int | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        if not self.path:
            return
        monitor_signature: tuple[str, str, int | None, str, str] | None = None
        monitor_record_at: float | None = None
        if event in _MONITOR_EVENTS:
            monitor_signature = (event, endpoint, code, outcome, stock_status)
            monitor_record_at = time.monotonic()
            if (
                monitor_signature == self._last_monitor_signature
                and self._last_monitor_record_at is not None
                and monitor_record_at - self._last_monitor_record_at < _MONITOR_SAMPLE_SECONDS
            ):
                self._suppressed_monitor_events += 1
                return

        payload: dict[str, Any] = {
            "run_id": status.run_id,
            "time": datetime.now().isoformat(timespec="milliseconds"),
            "event": event,
            "phase": status.phase,
            "endpoint": endpoint,
            "attempt": attempt,
            "code": code,
            "kind": kind,
            "delay_ms": delay_ms,
            "elapsed_ms": elapsed_ms,
            "dynamic_interval_ms": status.dynamic_interval_ms,
            "consecutive_rate_limits": status.consecutive_rate_limits,
            "stock_status": stock_status,
            "outcome": outcome,
            "time_offset_ms": status.time_offset_ms,
            "prewarm_ok": status.prewarm_ok,
            "transport": status.transport,
            "payment_url_present": bool(status.payment_url),
            "target_sku_id": status.target_sku_id or None,
            "target_project_id": status.target_project_id or None,
            "target_screen_id": status.target_screen_id or None,
            "completed_orders": len(status.orders),
            "target_sku_desc": status.target_sku_desc,
            "monitor_target_count": status.monitor_target_count,
        }
        if event in {"run_start", "run_finish"}:
            payload["monitor_candidates"] = status.last_monitor_candidates
        if event in _MONITOR_EVENTS and self._suppressed_monitor_events:
            payload["suppressed_monitor_events"] = self._suppressed_monitor_events
        if burst_attempts is not None:
            payload["burst_attempts"] = burst_attempts
        if burst_rate_limits is not None:
            payload["burst_rate_limits"] = burst_rate_limits
        if burst_sold_outs is not None:
            payload["burst_sold_outs"] = burst_sold_outs
        if diagnostics:
            for name, value in diagnostics.items():
                if value is not None and value != "" and name not in payload:
                    payload[name] = value
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            path = self._writable_segment(len(line.encode("utf-8")))
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
            self._segment_bytes += len(line.encode("utf-8"))
            if monitor_signature is not None:
                self._last_monitor_signature = monitor_signature
                self._last_monitor_record_at = monitor_record_at
                self._suppressed_monitor_events = 0
        except OSError:
            # 抢票流程优先，复盘文件写入失败不应中断下单。
            return

    def _writable_segment(self, line_bytes: int) -> Path:
        assert self.path is not None
        if self._segment_path is None:
            self._segment_path = self.path
        if self._segment_bytes > 0 and self._segment_bytes + line_bytes > _MAX_SEGMENT_BYTES:
            self._segment_index += 1
            self._segment_bytes = 0
            run_stem = self.path.name.removesuffix(".jsonl")
            self._segment_path = self.path.with_name(f"{run_stem}.{self._segment_index}.jsonl")
        return self._segment_path
