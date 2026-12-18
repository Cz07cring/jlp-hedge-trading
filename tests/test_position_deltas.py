"""
E3: 多头不算对冲 (双向持仓下只统计 SHORT)
E4: 目标为 0 的腿要平仓
"""

import asyncio
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from clients.asterdex_client import Position
from services.position_manager import PositionManager, TargetHedgePosition


def _pos(side, qty, symbol="SOLUSDT"):
    return Position(
        symbol=symbol,
        position_side=side,
        quantity=Decimal(str(qty)),
        entry_price=Decimal("100"),
        mark_price=Decimal("100"),
        unrealized_pnl=Decimal("0"),
        leverage=1,
        margin_type="cross",
        isolated_margin=Decimal("0"),
    )


def _target(amount, symbol="SOL"):
    return TargetHedgePosition(
        symbol=symbol,
        amount=Decimal(str(amount)),
        value_usd=Decimal(str(amount)) * 100,
        price=Decimal("100"),
        weight=0.3,
    )


class FakeClient:
    def __init__(self, positions):
        self.positions = positions

    async def get_positions(self, symbol=None):
        return self.positions


def _manager(positions=(), min_sizes=None):
    return PositionManager(
        FakeClient(list(positions)),
        hedge_api_url="http://hedge.invalid",
        min_order_sizes=min_sizes or {"SOL": 8.0, "ETH": 0.1, "BTC": 0.01},
    )


class LongIsNotHedgeTest(unittest.TestCase):
    def test_short_kept_when_long_listed_after_it(self):
        pm = _manager([_pos("SHORT", -5), _pos("LONG", 3)])
        current = asyncio.run(pm.get_current_positions())
        self.assertEqual(current["SOL"].quantity, Decimal("-5"))

    def test_long_only_is_not_counted_and_warns(self):
        pm = _manager([_pos("LONG", 3)])
        with self.assertLogs("services.position_manager", level="WARNING") as logs:
            current = asyncio.run(pm.get_current_positions())
        self.assertNotIn("SOL", current)
        self.assertTrue(any("多头" in line for line in logs.output), logs.output)

    def test_calculate_deltas_ignores_long_position(self):
        pm = _manager()
        deltas = pm.calculate_deltas({"SOL": _target(10)}, {"SOL": _pos("LONG", 3)})
        self.assertEqual(deltas["SOL"].current, Decimal("0"))
        self.assertEqual(deltas["SOL"].delta, Decimal("10"))


class ZeroTargetTest(unittest.TestCase):
    def test_zero_target_with_short_is_closed_even_below_min_size(self):
        pm = _manager()
        targets = {"SOL": _target(0)}
        deltas = pm.calculate_deltas(targets, {"SOL": _pos("SHORT", -5)})
        significant = pm.filter_significant_deltas(deltas, targets)
        self.assertIn("SOL", significant)
        self.assertEqual(significant["SOL"].delta, Decimal("-5"))

    def test_zero_target_without_position_is_skipped(self):
        pm = _manager()
        targets = {"SOL": _target(0)}
        deltas = pm.calculate_deltas(targets, {})
        self.assertEqual(pm.filter_significant_deltas(deltas, targets), {})

    def test_short_without_target_entry_warns_but_is_not_closed(self):
        pm = _manager()
        targets = {"SOL": _target(10)}
        with self.assertLogs("services.position_manager", level="WARNING") as logs:
            deltas = pm.calculate_deltas(targets, {"SOL": _pos("SHORT", -10), "BTC": _pos("SHORT", -1, "BTCUSDT")})
        self.assertNotIn("BTC", deltas)
        self.assertTrue(any("BTC" in line for line in logs.output), logs.output)

    def test_normal_small_deviation_still_skipped(self):
        pm = _manager()
        targets = {"SOL": _target(100)}
        deltas = pm.calculate_deltas(targets, {"SOL": _pos("SHORT", -99)})
        self.assertEqual(pm.filter_significant_deltas(deltas, targets), {})


if __name__ == "__main__":
    unittest.main()
