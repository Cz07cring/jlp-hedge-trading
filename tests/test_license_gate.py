"""
E6: 运行中 License 失效 -> 停止开新仓 (只允许减仓), 保留现有仓位 (Q2 推荐方案 A)。
只有服务端明确拒绝才算失效; 网络错误 / 5xx / 429 属于暂时故障, 保持上次结果并尽快重试。
"""

import asyncio
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from cloud.client import CloudClient, CloudConfig
from cloud.license_manager import LicenseManager
from services.position_manager import PositionDelta
from strategies.delta_neutral import DeltaNeutralStrategy

VALID = {"valid": True, "plan_type": "pro", "max_accounts": 1}


class FakeHttp:
    def __init__(self, status_code=None, body=None, exc=None):
        self.status_code, self.body, self.exc = status_code, body, exc

    async def post(self, url, json=None):
        if self.exc:
            raise self.exc
        return SimpleNamespace(status_code=self.status_code, json=lambda: self.body)


def _verify_with(http):
    with patch.dict(os.environ, {"DEVICE_ID": "test-device"}):
        client = CloudClient(CloudConfig(license_key="K"))

    async def get_client():
        return http

    client._get_client = get_client
    return asyncio.run(client.verify_license())


class VerifyLicenseClassificationTest(unittest.TestCase):
    def test_server_errors_and_network_failures_are_transient(self):
        for http in (FakeHttp(503), FakeHttp(502), FakeHttp(429), FakeHttp(exc=ConnectionError("down"))):
            result = _verify_with(http)
            self.assertFalse(result["valid"])
            self.assertTrue(result.get("transient"), result)

    def test_explicit_rejection_is_not_transient(self):
        result = _verify_with(FakeHttp(401, {"valid": False, "error": "License not found"}))
        self.assertFalse(result["valid"])
        self.assertFalse(result.get("transient", False))


class FakeCloud:
    def __init__(self, results):
        self.results = list(results)

    async def verify_license(self):
        return self.results.pop(0)


class LicenseManagerTest(unittest.TestCase):
    def test_transient_failure_keeps_previous_valid_state(self):
        lm = LicenseManager(FakeCloud([VALID, {"valid": False, "error": "HTTP 503", "transient": True}]))
        self.assertTrue(asyncio.run(lm.verify()))
        asyncio.run(lm.verify())
        self.assertTrue(lm.is_valid)
        # 暂时故障后 5 分钟内重试, 而不是等 1 小时
        self.assertLessEqual(lm.next_check_delay(), 300)

    def test_explicit_rejection_invalidates(self):
        lm = LicenseManager(FakeCloud([VALID, {"valid": False, "error": "License not found"}]))
        asyncio.run(lm.verify())
        self.assertFalse(asyncio.run(lm.verify()))
        self.assertFalse(lm.is_valid)

    def test_transient_failure_at_startup_is_not_valid(self):
        lm = LicenseManager(FakeCloud([{"valid": False, "error": "down", "transient": True}]))
        self.assertFalse(asyncio.run(lm.verify()))


def _delta(symbol, delta):
    d = Decimal(str(delta))
    return PositionDelta(symbol=symbol, target=Decimal("10"), current=Decimal("10") - d, delta=d, delta_value_usd=d * 100)


def _strategy(license_manager):
    s = DeltaNeutralStrategy.__new__(DeltaNeutralStrategy)
    s.account_name = "acct-1"
    s.data_reporter = None
    s.license_manager = license_manager
    return s


class StrategyLicenseGateTest(unittest.TestCase):
    DELTAS = {"SOL": _delta("SOL", 5), "ETH": _delta("ETH", -1)}

    def test_invalid_license_blocks_opening_but_allows_reducing(self):
        s = _strategy(SimpleNamespace(is_valid=False))
        with self.assertLogs("strategies.delta_neutral", level="WARNING") as logs:
            allowed = s._apply_license_gate(dict(self.DELTAS))
        self.assertEqual(list(allowed), ["ETH"])
        self.assertTrue(any("License" in line for line in logs.output), logs.output)

    def test_valid_license_allows_all(self):
        s = _strategy(SimpleNamespace(is_valid=True))
        self.assertEqual(set(s._apply_license_gate(dict(self.DELTAS))), {"SOL", "ETH"})

    def test_local_mode_without_license_manager_allows_all(self):
        s = _strategy(None)
        self.assertEqual(set(s._apply_license_gate(dict(self.DELTAS))), {"SOL", "ETH"})


if __name__ == "__main__":
    unittest.main()
