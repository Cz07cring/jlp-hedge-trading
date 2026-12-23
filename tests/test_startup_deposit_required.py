"""E1: 主钱包未入金 (-5050) 时启动不能崩溃循环, 要给出明确提示并以非 0 退出码结束"""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import main as main_module
from clients.asterdex_client import AsterDexError, DEPOSIT_REQUIRED_CODE


def _fake_config():
    account = SimpleNamespace(name="acct-1")
    return SimpleNamespace(
        cloud=SimpleNamespace(enabled=False),
        global_config=SimpleNamespace(),
        get_enabled_accounts=lambda: [account],
    )


def _strategy_raising(exc):
    class FakeStrategy:
        def __init__(self, **kwargs):
            pass

        async def initialize(self):
            raise exc

    return FakeStrategy


class DepositRequiredStartupTest(unittest.TestCase):
    def setUp(self):
        # main() 会写运行状态文件, 不要写进仓库的 data/
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        status_file = patch.object(main_module, "STATUS_FILE", Path(folder.name) / "status.json")
        status_file.start()
        self.addCleanup(status_file.stop)

    def test_initialize_returns_false_with_deposit_hint(self):
        err = AsterDexError("主钱包未完成入金", code=DEPOSIT_REQUIRED_CODE)
        with patch.object(main_module, "get_config", _fake_config), patch.object(
            main_module, "DeltaNeutralStrategy", _strategy_raising(err)
        ):
            bot = main_module.HedgeBot()
            with self.assertLogs(main_module.logger, level="ERROR") as logs:
                ok = asyncio.run(bot.initialize())

        self.assertFalse(ok)
        self.assertTrue(any("入金" in line for line in logs.output), logs.output)
        self.assertEqual(bot.strategies, [])

    def test_other_exchange_errors_are_reported_without_a_crash(self):
        err = AsterDexError("No agent found", code=-1000)
        with patch.object(main_module, "get_config", _fake_config), patch.object(
            main_module, "DeltaNeutralStrategy", _strategy_raising(err)
        ):
            bot = main_module.HedgeBot()
            with self.assertLogs(main_module.logger, level="ERROR") as logs:
                self.assertFalse(asyncio.run(bot.initialize()))
        self.assertTrue(any("No agent found" in line for line in logs.output), logs.output)
        self.assertFalse(any("入金" in line for line in logs.output), logs.output)

    def test_main_waits_then_exits_nonzero_when_initialize_fails(self):
        async def failing_initialize(self):
            return False

        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        with patch.object(main_module.HedgeBot, "initialize", failing_initialize), patch.object(
            sys, "argv", ["main.py"]
        ), patch.object(main_module.asyncio, "sleep", fake_sleep):
            code = asyncio.run(main_module.main())

        self.assertEqual(code, 1)
        # 常驻模式失败要先等待, 限制 Docker 重启频率
        self.assertEqual(slept, [main_module.STARTUP_FAILURE_DELAY])
        self.assertGreaterEqual(main_module.STARTUP_FAILURE_DELAY, 30)

    def test_once_mode_exits_without_waiting(self):
        async def failing_initialize(self):
            return False

        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        with patch.object(main_module.HedgeBot, "initialize", failing_initialize), patch.object(
            sys, "argv", ["main.py", "--once"]
        ), patch.object(main_module.asyncio, "sleep", fake_sleep):
            code = asyncio.run(main_module.main())

        self.assertEqual(code, 1)
        self.assertEqual(slept, [])


if __name__ == "__main__":
    unittest.main()
