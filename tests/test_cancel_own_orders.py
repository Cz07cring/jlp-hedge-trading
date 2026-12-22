"""E5: 启动和 SIGTERM 时撤销本执行器 (clientOrderId 以 maker_ 开头) 的挂单, 不碰别人的单"""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import main as main_module
from services.maker_order_executor import cancel_own_open_orders
from strategies.delta_neutral import DeltaNeutralStrategy


class FakeClient:
    def __init__(self, open_orders, fail_symbols=()):
        self.open_orders = open_orders
        self.fail_symbols = set(fail_symbols)
        self.cancelled = []

    async def get_open_orders(self, symbol=None):
        if symbol in self.fail_symbols:
            raise Exception("network down")
        return [o for o in self.open_orders if o["symbol"] == symbol]

    async def cancel_order(self, symbol, order_id=None, client_order_id=None):
        self.cancelled.append((symbol, order_id))
        self.open_orders = [o for o in self.open_orders if str(o["orderId"]) != order_id]
        return {"status": "CANCELED"}


ORDERS = [
    {"symbol": "SOLUSDT", "orderId": 1, "clientOrderId": "maker_aaaa"},
    {"symbol": "SOLUSDT", "orderId": 2, "clientOrderId": "web_manual"},
    {"symbol": "ETHUSDT", "orderId": 3, "clientOrderId": "maker_bbbb"},
]


class CancelOwnOrdersTest(unittest.TestCase):
    def test_cancels_only_own_orders_and_warns_about_others(self):
        client = FakeClient(ORDERS)
        with self.assertLogs("services.maker_order_executor", level="WARNING") as logs:
            n = asyncio.run(cancel_own_open_orders(client, ["SOLUSDT", "ETHUSDT", "BTCUSDT"]))

        self.assertEqual(n, 2)
        self.assertEqual(sorted(client.cancelled), [("ETHUSDT", "3"), ("SOLUSDT", "1")])
        self.assertTrue(any("非本执行器" in line for line in logs.output), logs.output)

    def test_query_failure_on_one_symbol_does_not_stop_others(self):
        client = FakeClient(ORDERS, fail_symbols={"SOLUSDT"})
        n = asyncio.run(cancel_own_open_orders(client, ["SOLUSDT", "ETHUSDT"]))
        self.assertEqual(n, 1)
        self.assertEqual(client.cancelled, [("ETHUSDT", "3")])

    def test_strategy_initialize_cancels_leftover_orders(self):
        client = FakeClient(ORDERS)
        strategy = DeltaNeutralStrategy.__new__(DeltaNeutralStrategy)
        strategy.account_name = "acct-1"
        strategy.client = client
        strategy.account_config = SimpleNamespace(trading=SimpleNamespace(leverage=1))
        strategy.data_reporter = None

        async def set_leverage(symbol, leverage):
            return None

        async def jlp_balance():
            return 0

        client.set_leverage = set_leverage
        strategy.position_manager = SimpleNamespace(get_jlp_balance=jlp_balance)

        asyncio.run(strategy.initialize())
        self.assertEqual(sorted(client.cancelled), [("ETHUSDT", "3"), ("SOLUSDT", "1")])


class ShutdownTest(unittest.TestCase):
    def test_stop_interrupts_loop_and_cancels_own_orders(self):
        class FakeStrategy:
            data_reporter = None

            def __init__(self):
                self.cleaned = False
                self.stopped = False

            async def run_loop(self):
                await asyncio.sleep(3600)

            def stop(self):
                self.stopped = True

            async def cancel_own_orders(self):
                self.cleaned = True
                return 0

        async def scenario():
            bot = main_module.HedgeBot()
            strategy = FakeStrategy()
            bot.strategies = [strategy]
            task = asyncio.create_task(bot.run())
            await asyncio.sleep(0.05)
            bot.stop()
            await asyncio.wait_for(task, timeout=2)
            return strategy

        strategy = asyncio.run(scenario())
        self.assertTrue(strategy.stopped)
        self.assertTrue(strategy.cleaned)


if __name__ == "__main__":
    unittest.main()
