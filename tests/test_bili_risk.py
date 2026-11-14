"""风控流程的异常边界测试。"""

from __future__ import annotations

import unittest

import httpx

from app.bili.captcha import GeetestChallenge, GeetestResult
from app.bili.risk import REGISTER_URL, VALIDATE_URL, RiskError, RiskHandler


class FakeClient:
    csrf = "csrf"

    def __init__(self, *, register_error: Exception | None = None) -> None:
        self.register_error = register_error
        self.cookies: dict[str, str] = {}

    async def post_json(self, url: str, **kwargs):
        if self.register_error is not None and url == REGISTER_URL:
            raise self.register_error
        if url == REGISTER_URL:
            return {
                "code": 0,
                "data": {
                    "type": "geetest",
                    "geetest": {"gt": "gt", "challenge": "challenge"},
                    "token": "token",
                },
            }
        if url == VALIDATE_URL:
            return {"code": 0, "data": {"is_valid": True, "grisk_id": "grisk-id"}}
        raise AssertionError(url)

    def set_cookie(self, name: str, value: str) -> None:
        self.cookies[name] = value


class GoodSolver:
    async def solve(self, challenge: GeetestChallenge) -> GeetestResult:
        return GeetestResult(validate="validate", seccode="seccode")


class FailingSolver:
    async def solve(self, challenge: GeetestChallenge) -> GeetestResult:
        raise RuntimeError("第三方打码失败: quota exceeded")


class RiskHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_handle_returns_gaia_vtoken_on_success(self) -> None:
        client = FakeClient()

        result = await RiskHandler(GoodSolver()).handle(client, "v-voucher")

        self.assertEqual(result, "grisk-id")
        self.assertEqual(client.cookies["x-bili-gaia-vtoken"], "grisk-id")

    async def test_wraps_solver_failure_as_risk_error(self) -> None:
        with self.assertRaises(RiskError) as cm:
            await RiskHandler(FailingSolver()).handle(FakeClient(), "v-voucher")

        self.assertIn("风控处理异常", str(cm.exception))
        self.assertIsInstance(cm.exception.__cause__, RuntimeError)

    async def test_wraps_network_failure_as_risk_error(self) -> None:
        client = FakeClient(register_error=httpx.ConnectError("network down"))

        with self.assertRaises(RiskError) as cm:
            await RiskHandler(GoodSolver()).handle(client, "v-voucher")

        self.assertIn("风控处理异常", str(cm.exception))
        self.assertIsInstance(cm.exception.__cause__, httpx.ConnectError)


if __name__ == "__main__":
    unittest.main()
