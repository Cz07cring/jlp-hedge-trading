"""
对冲目标或持仓读数异常时不能动仓位。

会造成磨损的方式: 目标短暂变成 0 / 缺币种 / 骤降后恢复 -> 先平仓再开回来;
持仓接口漏行或短暂报 0 -> 在已有空单上重复开仓。
"""

import asyncio
import contextlib
import unittest

from tests.fake_exchange import make_strategy, run

HEDGED = {"SOLUSDT": 100, "ETHUSDT": 1, "BTCUSDT": 0.1}
TARGETS = {"SOL": 100.0, "ETH": 1.0, "BTC": 0.1}


def scaled(**factors):
    return {s: a * factors.get(s, 1) for s, a in TARGETS.items()}


class GuardCase(unittest.TestCase):
    def watch(self, setup, seconds, shorts=None):
        """主循环跑 seconds 秒 (间隔 10 分钟, 待确认时 60 秒复查), 返回 (策略, 交易所)"""

        async def scenario(ex):
            setup(ex)
            strategy = make_strategy()
            task = asyncio.ensure_future(strategy.run_loop())
            await asyncio.sleep(seconds)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            return strategy

        return run(scenario, shorts=HEDGED if shorts is None else shorts)

    def assert_untouched(self, ex, shorts=HEDGED):
        self.assertEqual(ex.posts(), [])
        self.assertEqual({p: float(q) for p, q in ex.short.items()}, {p: float(q) for p, q in shorts.items()})

    def alerts(self, strategy, kind):
        return [a for a in strategy.data_reporter._alert_queue if a["alert_type"] == kind]


class BadHedgeDataTest(GuardCase):
    def test_invalid_response_never_trades(self):
        def positions(body):
            return body["data"]["hedge_positions"]

        cases = {
            "一个币种为 0": lambda b: positions(b)["SOL"].update(amount=0.0),
            "全部为 0": lambda b: [p.update(amount=0.0) for p in positions(b).values()],
            "负数": lambda b: positions(b)["ETH"].update(amount=-1.0),
            "NaN": lambda b: positions(b)["BTC"].update(amount=float("nan")),
            "空值": lambda b: positions(b)["BTC"].update(amount=None),
            "价格为 0": lambda b: positions(b)["SOL"].update(price=0.0),
            "缺一个币种": lambda b: positions(b).pop("BTC"),
            "没有仓位": lambda b: b["data"].update(hedge_positions={}),
            "目标大于 JLP 价值": lambda b: positions(b)["SOL"].update(amount=400.0),
            "JLP 价格为 0": lambda b: b["data"]["jlp_stats"].update(virtual_price=0.0),
            "JLP 价值对不上": lambda b: b["data"].update(input_jlp_value_usd=1.0),
            "没有 data": lambda b: b.pop("data"),
            "success=false": lambda b: b.update(success=False, error={"message": "down"}),
        }
        for name, corrupt in cases.items():
            with self.subTest(name):
                strategy, ex = self.watch(lambda ex: setattr(ex, "hedge_override", corrupt), 1300)
                self.assert_untouched(ex)
                self.assertTrue(self.alerts(strategy, "execution_failed"))
                self.assertIsNone(strategy.data_reporter._equity_data)


class SuddenChangeTest(GuardCase):
    def test_short_dip_is_ignored(self):
        def dip(ex):
            ex.targets = scaled(SOL=0.5)
            ex.at(90, setattr, ex, "targets", dict(TARGETS))

        _, ex = self.watch(dip, 1300)
        self.assert_untouched(ex)

    def test_unstable_readings_are_never_confirmed(self):
        def wander(ex):
            for i in range(60):
                ex.at(i * 50, setattr, ex, "targets", scaled(SOL=0.3 if i % 2 else 0.6))

        _, ex = self.watch(wander, 2000)
        self.assert_untouched(ex)

    def test_lasting_change_trades_after_three_readings(self):
        strategy, ex = self.watch(lambda ex: setattr(ex, "targets", scaled(SOL=0.5)), 500)
        self.assertEqual(float(ex.short["SOLUSDT"]), 50)
        self.assertGreaterEqual(ex.posts()[0][0], 120)
        self.assertLess(ex.posts()[0][0], 140)
        (alert,) = self.alerts(strategy, "rebalance_hold")
        self.assertIn("SOL", alert["message"])

    def test_confirmed_change_is_not_reconfirmed_after_a_partial_fill(self):
        def slow(ex):
            ex.targets = scaled(SOL=0.5)
            ex.fill_after["SOLUSDT"] = None
            ex.at(200, ex.fill, "SOLUSDT", 5)
            ex.at(760, ex.fill_after.update, {"SOLUSDT": 1})

        _, ex = self.watch(slow, 830)
        self.assertEqual(float(ex.short["SOLUSDT"]), 50)

    def test_small_change_trades_immediately(self):
        _, ex = self.watch(lambda ex: setattr(ex, "targets", scaled(SOL=1.05)), 30)
        self.assertEqual(float(ex.short["SOLUSDT"]), 105)

    def test_first_open_waits_for_three_readings_without_alerting(self):
        flat = {p: 0 for p in HEDGED}
        strategy, ex = self.watch(lambda ex: None, 500, shorts=flat)
        self.assertEqual({p: float(q) for p, q in ex.short.items()}, {p: float(q) for p, q in HEDGED.items()})
        self.assertGreaterEqual(ex.posts()[0][0], 120)
        self.assertEqual(list(strategy.data_reporter._alert_queue), [])


class BadPositionDataTest(GuardCase):
    def test_missing_position_row_is_not_zero(self):
        strategy, ex = self.watch(lambda ex: ex.missing_rows.add("SOLUSDT"), 1300)
        self.assert_untouched(ex)
        self.assertTrue(self.alerts(strategy, "execution_failed"))

    def test_position_briefly_reported_as_zero(self):
        def blink(ex):
            rows = ex._position_rows
            ex._position_rows = lambda pair: [dict(r, positionAmt="0") for r in rows(pair)]
            ex.at(30, setattr, ex, "_position_rows", rows)

        _, ex = self.watch(blink, 1300)
        self.assert_untouched(ex)

    def test_jlp_balance_zero_keeps_shorts_and_alerts_once(self):
        strategy, ex = self.watch(lambda ex: setattr(ex, "jlp", 0), 2000)
        self.assert_untouched(ex)
        self.assertEqual(len(self.alerts(strategy, "jlp_missing")), 1)

    def test_equity_is_not_reported_as_zero(self):
        strategy, ex = self.watch(lambda ex: ex.stuck_faults.append(("GET", "/account", "429")), 30)
        self.assertIsNone(strategy.data_reporter._equity_data)


if __name__ == "__main__":
    unittest.main()
