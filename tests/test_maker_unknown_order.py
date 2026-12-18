"""E2: 订单在交易所查不到 (Unknown order) 时, 不能假定全部成交, 要按持仓核对实际成交量"""

import asyncio
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from clients.asterdex_client import OrderResult, OrderSide, PositionSide
from services.maker_order_config import MakerOrderConfig
from services.maker_order_executor import MakerExecutionStatus, MakerOrderExecutor

PAIR = "SOLUSDT"
TARGET = Decimal("10")


class FakeClient:
    """
    orders: 每次下单后 get_order 的行为列表, 元素为
        ("gone", short_after)  -> get_order 抛 Unknown order, 并把空单持仓设为 short_after
        ("filled", qty)        -> get_order 返回 FILLED / executedQty=qty
    short_size: 初始空单数量; None 表示持仓查询失败
    """

    def __init__(self, orders, short_size=Decimal("0"), positions_fail=False):
        self.orders = list(orders)
        self.short_size = short_size
        self.positions_fail = positions_fail
        self.placed = []
        self.current = None

    async def get_depth(self, symbol, limit=5):
        return {"bids": [["100.00", "1"]], "asks": [["100.01", "1"]]}

    async def place_order(self, **kwargs):
        self.placed.append(kwargs)
        self.current = self.orders.pop(0)
        return OrderResult(success=True, order_id=str(len(self.placed)), status="NEW")

    async def get_order(self, symbol, order_id=None, client_order_id=None):
        kind, value = self.current
        if kind == "gone":
            self.short_size = value
            raise Exception("API 错误 [-2013]: Unknown order sent.")
        return {"status": "FILLED", "executedQty": str(value)}

    async def cancel_order(self, symbol, order_id=None, client_order_id=None):
        return True

    async def get_positions(self, symbol=None):
        if self.positions_fail:
            raise Exception("network down")
        if not self.short_size:
            return []
        return [SimpleNamespace(symbol=PAIR, position_side="SHORT", quantity=-self.short_size)]


def _run(client):
    config = MakerOrderConfig(order_timeout=1.0, check_interval_ms=1, total_timeout=5)
    executor = MakerOrderExecutor(client, config)
    return asyncio.run(
        executor._execute_maker_loop(
            trading_pair=PAIR,
            side=OrderSide.SELL,
            target_quantity=TARGET,
            position_side=PositionSide.SHORT,
        )
    )


class UnknownOrderTest(unittest.TestCase):
    def test_vanished_order_without_position_change_is_not_counted(self):
        # 第一单消失但持仓没变 (如 GTX 过期被清理) -> 不算成交, 重新挂单
        client = FakeClient(orders=[("gone", Decimal("0")), ("filled", TARGET)])
        result = _run(client)

        self.assertEqual(len(client.placed), 2)
        self.assertEqual(result.filled_quantity, TARGET)
        self.assertEqual(result.status, MakerExecutionStatus.SUCCESS)

    def test_vanished_order_counts_actual_position_change(self):
        # 起始空单 5, 订单消失后空单 9 -> 实际成交 4, 剩余 6 重新挂单
        client = FakeClient(
            orders=[("gone", Decimal("9")), ("filled", Decimal("6"))],
            short_size=Decimal("5"),
        )
        result = _run(client)

        self.assertEqual(len(client.placed), 2)
        self.assertEqual(client.placed[1]["quantity"], Decimal("6"))
        self.assertEqual(result.filled_quantity, TARGET)

    def test_vanished_order_fully_filled_by_position(self):
        client = FakeClient(orders=[("gone", TARGET)])
        result = _run(client)

        self.assertEqual(len(client.placed), 1)
        self.assertEqual(result.filled_quantity, TARGET)

    def test_position_unknown_stops_without_claiming_fill(self):
        # 持仓查不到时不猜: 不计成交, 停止本轮, 交给下个周期按真实持仓重算
        client = FakeClient(orders=[("gone", Decimal("0")), ("filled", TARGET)], positions_fail=True)
        result = _run(client)

        self.assertEqual(len(client.placed), 1)
        self.assertEqual(result.filled_quantity, Decimal("0"))
        self.assertEqual(result.status, MakerExecutionStatus.FAILED)


if __name__ == "__main__":
    unittest.main()
