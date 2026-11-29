"""复盘记录的事件归因与重复监控采样回归。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.config import AppConfig
from tests.helpers import make_context


class GrabReportingTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_sleep_records_only_its_explicit_error_code(self) -> None:
        ctx = make_context(AppConfig(), client=object())
        with tempfile.TemporaryDirectory() as tmp:
            ctx.recorder.start(ctx.status, Path(tmp))
            ctx.status.last_code = 429
            with patch("app.grab_context.asyncio.sleep", new=AsyncMock()):
                await ctx.sleep_with_telemetry(0, 0, "monitor interval", "wait")
                await ctx.sleep_with_telemetry(
                    0, 0, "retry", "retry", attempt=7, code=100001,
                )
                await ctx.sleep_with_telemetry(
                    0, 0, "monitor interval", "wait", record_telemetry=False,
                )

            rows = [
                json.loads(line)
                for line in Path(ctx.status.telemetry_path).read_text(encoding="utf-8").splitlines()
            ]

        self.assertEqual(rows[1]["event"], "retry_sleep")
        self.assertIsNone(rows[1]["code"])
        self.assertIsNone(rows[1]["attempt"])
        self.assertEqual(rows[2]["code"], 100001)
        self.assertEqual(rows[2]["attempt"], 7)
        self.assertEqual(len(rows), 3)

    def test_repeated_monitor_events_are_sampled_and_counted(self) -> None:
        ctx = make_context(AppConfig(), client=object())
        ctx.status.last_monitor_candidates = "show / screen / ticket"
        with tempfile.TemporaryDirectory() as tmp:
            ctx.recorder.start(ctx.status, Path(tmp))
            with patch("app.grab_reporting.time.monotonic", side_effect=[0.0, 1.0, 60.0]):
                for _ in range(3):
                    ctx.recorder.record(
                        ctx.status,
                        "monitor_check",
                        endpoint="project",
                        code=0,
                        stock_status=ctx.status.last_monitor_candidates,
                        outcome="unavailable",
                    )

            rows = [
                json.loads(line)
                for line in Path(ctx.status.telemetry_path).read_text(encoding="utf-8").splitlines()
            ]

        monitor_rows = [row for row in rows if row["event"] == "monitor_check"]
        self.assertEqual(len(monitor_rows), 2)
        self.assertEqual(monitor_rows[-1]["suppressed_monitor_events"], 1)
        self.assertNotIn("monitor_candidates", monitor_rows[-1])

    def test_failure_diagnostics_are_recorded_and_segments_rotate(self) -> None:
        ctx = make_context(AppConfig(), client=object())
        with tempfile.TemporaryDirectory() as tmp, patch("app.grab_reporting._MAX_SEGMENT_BYTES", 2048):
            ctx.recorder.start(ctx.status, Path(tmp))
            ctx.recorder.record(
                ctx.status,
                "attempt_result",
                endpoint="create",
                code=429,
                diagnostics={"http_status": 429, "trace_id": "trace-1", "retry_after": "", "event": "spoof"},
            )
            for _ in range(10):
                ctx.recorder.record(ctx.status, "retry_sleep", outcome="x" * 200)

            first = Path(ctx.status.telemetry_path)
            segments = sorted(Path(tmp).glob("*.jsonl"))
            rows = [json.loads(line) for line in first.read_text(encoding="utf-8").splitlines()]
            sizes = [segment.stat().st_size for segment in segments]

        self.assertEqual(rows[1]["http_status"], 429)
        self.assertEqual(rows[1]["trace_id"], "trace-1")
        self.assertNotIn("retry_after", rows[1])
        self.assertEqual(rows[1]["event"], "attempt_result")
        self.assertGreater(len(segments), 1)
        self.assertIn(first.with_name(first.name.replace(".jsonl", ".2.jsonl")), segments)
        self.assertTrue(all(size <= 2048 for size in sizes))
