"""测试全局隔离：所有抢票复盘写入临时目录，不污染仓库。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import grabber


@pytest.fixture(autouse=True)
def isolate_telemetry_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    telemetry_dir = tmp_path / "grab-runs"
    telemetry_dir.mkdir()
    monkeypatch.setattr(grabber, "TELEMETRY_DIR", telemetry_dir)
