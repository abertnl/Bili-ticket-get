"""跨项目目标的配置持久化、API白名单与状态快照。"""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import server
from app.config import ADMIN_TOKEN_ENV, AppConfig, ServerConfig, load_config, save_config
from app.grab_models import GrabberStatus
from app.grab_reporting import build_report


class MultiConfigTests(unittest.TestCase):
    def test_targets_round_trip_without_migrating_old_configs(self) -> None:
        old = AppConfig(project_id=100, screen_id=200, sku_id=300)
        self.assertFalse(old.return_monitor_continue_after_success)
        self.assertEqual(old.return_monitor_targets, [])
        ref = {"project_id": 101, "screen_id": 201, "sku_id": 301, "project_name": "演出"}
        config = AppConfig(return_monitor_targets=[ref, ref], return_monitor_continue_after_success=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            save_config(config, path)
            restored = load_config(path)
        self.assertEqual(len(restored.return_monitor_targets), 1)
        self.assertEqual(restored.return_monitor_targets[0].project_name, "演出")
        self.assertTrue(restored.return_monitor_continue_after_success)

    def test_invalid_target_identity_is_rejected(self) -> None:
        for field in ("project_id", "screen_id", "sku_id"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                AppConfig(return_monitor_targets=[{
                    "project_id": 1, "screen_id": 2, "sku_id": 3, field: 0,
                }])

    def test_config_api_round_trip_and_invalid_update(self) -> None:
        config = AppConfig(server=ServerConfig(admin_token="multi-target-test-token"))
        ref = {"project_id": 101, "screen_id": 201, "sku_id": 301}
        with (
            patch.object(server.state, "config", config),
            patch.dict("os.environ", {ADMIN_TOKEN_ENV: ""}),
            patch("app.server.save_config"),
        ):
            client = TestClient(server.app, headers={"X-Admin-Token": "multi-target-test-token"})
            response = client.post("/api/config", json={
                "return_monitor_targets": [ref], "return_monitor_continue_after_success": True,
            })
            self.assertEqual(response.status_code, 200)
            public = client.get("/api/config").json()
            self.assertTrue(public["return_monitor_continue_after_success"])
            self.assertEqual(public["return_monitor_targets"][0]["screen_id"], 201)
            response = client.post("/api/config", json={"return_monitor_targets": [{**ref, "sku_id": -1}]})
            self.assertEqual(response.status_code, 422)
            self.assertEqual(server.state.config.return_monitor_targets[0].sku_id, 301)

    def test_websocket_and_report_snapshots_keep_order_history(self) -> None:
        status = GrabberStatus(orders=[{"order_id": "first", "payment_url": ""}])
        snapshot = status.to_dict()
        report = build_report(status)
        status.orders[0]["payment_url"] = "https://show.bilibili.com/first"
        status.orders.append({"order_id": "second"})
        self.assertEqual(snapshot["orders"], [{"order_id": "first", "payment_url": ""}])
        self.assertEqual(report["orders"], snapshot["orders"])
