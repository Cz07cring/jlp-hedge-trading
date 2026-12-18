"""E1: 主钱包未入金 (-5050) 时启动不能崩溃循环, 要给出明确提示并以非 0 退出码结束"""

import asyncio
import sys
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

    def test_other_errors_still_propagate(self):
        err = AsterDexError("boom", code=-1000)
        with patch.object(main_module, "get_config", _fake_config), patch.object(
            main_module, "DeltaNeutralStrategy", _strategy_raising(err)
        ):
            bot = main_module.HedgeBot()
            with self.assertRaises(AsterDexError):
                asyncio.run(bot.initialize())

    def test_main_exits_nonzero_when_initialize_fails(self):
        async def failing_initialize(self):
            return False

        with patch.object(main_module.HedgeBot, "initialize", failing_initialize), patch.object(
            sys, "argv", ["main.py"]
        ):
            code = asyncio.run(main_module.main())

        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
