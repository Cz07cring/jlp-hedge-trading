"""
Maker 执行端到端: 真实客户端 + 策略对接内存交易所。

共同底线 (每个场景都检查): 同一交易对最多一张活单, 任何时刻不越过目标, 结束后没有残留挂单。
"""

import asyncio
import contextlib
import unittest
from decimal import Decimal as D

from services.maker_order_config import MakerOrderConfig
from services.maker_order_executor import MakerExecutionStatus as Status
from services.maker_order_executor import MakerOrderExecutor
from services.position_manager import PositionDelta
from tests.fake_exchange import PAIRS, make_client, make_strategy, run

SOL = "SOLUSDT"
PRICE = {"SOL": D("100"), "ETH": D("2000"), "BTC": D("50000")}


def move(change, current=0, symbol="SOL"):
    change, current = D(str(change)), D(str(current))
    return PositionDelta(symbol=symbol, target=current + change, current=current, delta=change,
                         delta_value_usd=change * PRICE[symbol])


class ExchangeCase(unittest.TestCase):
    def leg(self, change, setup=None, start=0, dual=False, **config):
        """执行一条 SOL 腿 (默认不拆单), 返回 (结果, 交易所)"""
        config.setdefault("split_order_enabled", False)

        async def scenario(ex):
            if setup:
                setup(ex)
            executor = MakerOrderExecutor(make_client(), MakerOrderConfig(**config))
            return await executor.execute_delta(move(change, start))

        result, ex = run(scenario, shorts={SOL: start}, dual=dual)
        self.assert_safe(ex, SOL, D(str(start)), D(str(start)) + D(str(change)))
        return result, ex

    def assert_safe(self, ex, pair, start, target):
        self.assertEqual([o for o in ex.live(pair) if o["clientOrderId"] not in ex.unfindable], [], "有残留挂单")
        self.assertLessEqual(ex.max_live[pair], 1, "同时存在多张活单")
        low, high = ex.extremes[pair]
        self.assertGreaterEqual(low, min(start, target), "减过头")
        self.assertLessEqual(high, max(start, target), "开过头")


class PlacementTest(ExchangeCase):
    def test_opens_and_reduces_exactly(self):
        for start, change, side in ((0, 10, "SELL"), (10, -4, "BUY")):
            for dual in (False, True):
                with self.subTest(change=change, dual=dual):
                    result, ex = self.leg(change, start=start, dual=dual)
                    self.assertEqual(result.status, Status.SUCCESS)
                    self.assertEqual(result.filled_quantity, abs(change))
                    self.assertEqual(ex.short[SOL], start + change)
                    self.assertEqual(len(ex.posts()), 1)
                    order = result.orders[0]
                    self.assertEqual((order.side, order.status, order.filled_quantity), (side, "FILLED", abs(change)))
                    self.assertEqual(result.average_price, D("100.01") if change > 0 else D("100.00"))

    def test_lost_response_adopts_the_order_that_landed(self):
        result, ex = self.leg(10, lambda ex: ex.faults.append(("POST", "/order", "lost")))
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(len(ex.posts()), 1)

    def test_unknown_outcome_is_never_resent(self):
        for kind in ("timeout", "503"):
            with self.subTest(kind=kind):
                result, ex = self.leg(10, lambda ex: ex.faults.append(("POST", "/order", kind)))
                self.assertEqual(len(ex.posts()), 1)
                self.assertEqual(result.status, Status.PARTIAL)
                self.assertEqual(result.filled_quantity, 0)
                self.assertIn("下单结果未知", result.error)

    def test_connection_failure_is_retried(self):
        result, ex = self.leg(10, lambda ex: ex.faults.append(("POST", "/order", "connect")))
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(len(ex.orders), 1)

    def test_expired_post_only_orders_are_replaced(self):
        result, ex = self.leg(10, lambda ex: setattr(ex, "expire_next", 2))
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual([o.status for o in result.orders], ["EXPIRED", "EXPIRED", "FILLED"])

    def test_persistent_rejection_stops(self):
        result, ex = self.leg(10, lambda ex: setattr(ex, "reject_code", -2019))
        self.assertEqual(result.status, Status.FAILED)
        self.assertLessEqual(len(ex.posts()), 5)
        self.assertIn("insufficient", result.error)

    def test_open_below_exchange_minimum_is_skipped_but_reduce_is_not(self):
        result, ex = self.leg(0.03)
        self.assertEqual(result.status, Status.SKIPPED)
        self.assertEqual(ex.posts(), [])
        result, ex = self.leg(-0.03, start=10)
        self.assertEqual(result.status, Status.SUCCESS)

    def test_large_order_is_split_without_dust_tail(self):
        split = dict(split_order_enabled=True, split_order_threshold=500, split_order_min_value=300,
                     split_order_max_value=800)
        result, ex = self.leg(30, **split)
        self.assertEqual(ex.short[SOL], 30)
        sizes = [o.quantity for o in result.orders]
        self.assertGreaterEqual(len(sizes), 4)
        self.assertLessEqual(max(sizes), D("8.06"))
        self.assertGreaterEqual(min(sizes), D("0.05"))
        # 804 美元按 800 拆: 剩下 4 美元低于交易所最小额, 必须并入同一张单
        result, ex = self.leg(8.04, **dict(split, split_order_min_value=800))
        self.assertEqual([o.quantity for o in result.orders], [D("8.04")])


class RestingTest(ExchangeCase):
    def test_order_at_best_price_keeps_its_queue_position(self):
        result, ex = self.leg(10, lambda ex: ex.fill_after.update({SOL: 60}), order_timeout=5)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(len(ex.posts()), 1)
        self.assertEqual(ex.sent("DELETE", "/order"), [])

    def test_slightly_behind_waits_then_requotes(self):
        def drift(ex):
            ex.fill_after[SOL] = 20
            ex.at(2, ex.set_bid, SOL, "99.99")

        result, ex = self.leg(10, drift, order_timeout=5)
        self.assertEqual(result.status, Status.SUCCESS)
        (cancel,) = ex.sent("DELETE", "/order")
        self.assertGreaterEqual(cancel[0], 7)
        self.assertLess(cancel[0], 9.5)

    def test_slightly_behind_and_back_is_left_alone(self):
        def dip(ex):
            ex.fill_after[SOL] = 20
            ex.at(2, ex.set_bid, SOL, "99.99")
            ex.at(5, ex.set_bid, SOL, "100.00")

        result, ex = self.leg(10, dip, order_timeout=5)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(ex.sent("DELETE", "/order"), [])

    def test_far_behind_requotes_at_once(self):
        def jump(ex):
            ex.fill_after[SOL] = 20
            ex.at(2, ex.set_bid, SOL, "99.90")

        result, ex = self.leg(10, jump, order_timeout=5)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertLess(ex.sent("DELETE", "/order")[0][0], 4)

    def test_total_timeout_leaves_nothing_resting(self):
        result, ex = self.leg(10, lambda ex: ex.fill_after.update({SOL: None}), total_timeout=30)
        self.assertEqual(result.status, Status.PARTIAL)
        self.assertEqual(result.filled_quantity, 0)
        self.assertLess(result.elapsed_seconds, 35)

    def test_rate_limit_does_not_look_like_a_missing_order(self):
        def limit(ex):
            ex.fill_after[SOL] = 20
            ex.faults += [("GET", "/order", "429")] * 3

        result, ex = self.leg(10, limit)
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(len(ex.posts()), 1)


class CancelRaceTest(ExchangeCase):
    """价格在 2 秒处远离挂单, 触发撤单; 成交与撤单抢跑"""

    def race(self, extra, **config):
        def setup(ex):
            ex.fill_after[SOL] = 20
            ex.at(2, ex.set_bid, SOL, "99.90")
            extra(ex)

        return self.leg(10, setup, **config)

    def test_filled_before_cancel_arrives(self):
        result, ex = self.race(lambda ex: ex.hooks.append(("DELETE", "/order", lambda: ex.fill(SOL))))
        self.assertEqual(result.filled_quantity, 10)
        self.assertEqual(len(ex.posts()), 1)

    def test_partial_fill_before_cancel_is_counted_once(self):
        result, ex = self.race(lambda ex: ex.hooks.append(("DELETE", "/order", lambda: ex.fill(SOL, 4))))
        self.assertEqual([o.quantity for o in result.orders], [10, 6])
        self.assertEqual(ex.short[SOL], 10)
        self.assertEqual(result.average_price, (D("100.01") * 4 + D("99.91") * 6) / 10)

    def test_cancel_response_lost(self):
        result, ex = self.race(lambda ex: ex.faults.append(("DELETE", "/order", "lost")))
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(ex.short[SOL], 10)

    def test_unconfirmed_cancel_stops_instead_of_placing_again(self):
        def outage(ex):
            ex.at(2, ex.stuck_faults.extend, [("DELETE", "/order", "429"), ("GET", "/order", "429")])
            ex.at(200, ex.stuck_faults.clear)
            ex.at(200.5, ex.fill, SOL)

        async def scenario(ex):
            ex.fill_after[SOL] = None
            ex.at(2, ex.set_bid, SOL, "99.90")
            outage(ex)
            executor = MakerOrderExecutor(make_client(), MakerOrderConfig(total_timeout=60))
            return await executor.execute_delta(move(10))

        result, ex = run(scenario)
        self.assertEqual(result.status, Status.PARTIAL)
        self.assertEqual(len(ex.posts()), 1)


class RoundTest(ExchangeCase):
    """整轮: 策略读目标、下单、上报"""

    TARGETS = {"SOL": 100.0, "ETH": 1.0, "BTC": 0.1}

    def rounds(self, setup, count=1, shorts=None, maker=None, dual=False):
        """从接近目标的仓位开始跑 count 轮, 返回 (策略, 每轮结果, 交易所)"""

        async def scenario(ex):
            ex.targets = dict(self.TARGETS)
            setup(ex)
            strategy = make_strategy(maker)
            return strategy, [await strategy.run_once() for _ in range(count)]

        shorts = shorts or {SOL: 90, "ETHUSDT": 1.1, "BTCUSDT": 0.1}
        (strategy, oks), ex = run(scenario, shorts=shorts, dual=dual)
        for symbol, target in self.TARGETS.items():
            self.assert_safe(ex, symbol + "USDT", D(str(shorts[symbol + "USDT"])), D(str(target)))
        return strategy, oks, ex

    def test_vanished_order_never_overshoots(self):
        # 交易所确认过的单忽然查不到: 可能全成、部分成、没成。停手, 下一轮按真实持仓继续
        for dual in (False, True):
            for executed in (0, 4, 10):
                with self.subTest(dual=dual, executed=executed):
                    _, oks, ex = self.rounds(lambda ex: setattr(ex, "vanish_next", executed), count=2, dual=dual,
                                             shorts={SOL: 90, "ETHUSDT": 1, "BTCUSDT": 0.1})
                    self.assertEqual(oks, [True, True])
                    self.assertEqual(ex.short[SOL], 100)

    def test_one_stuck_symbol_does_not_delay_the_others(self):
        async def scenario(ex):
            ex.fill_after[SOL] = None
            seen = {}
            ex.at(30, lambda: seen.update(ex.short))
            await make_strategy({"total_timeout": 120}).run_once()
            return seen

        seen, ex = run(scenario, shorts={SOL: 90, "ETHUSDT": 1.1, "BTCUSDT": 0.09})
        self.assertEqual((seen["ETHUSDT"], seen["BTCUSDT"]), (1, D("0.1")))
        self.assertEqual(ex.live(), [])

    def test_no_new_orders_while_an_old_one_cannot_be_cancelled(self):
        def leftover(ex):
            ex._place(SOL, {"quantity": "10", "side": "SELL", "price": "0", "pegPriceType": "QUEUE_1",
                            "timeInForce": "GTX", "newClientOrderId": "maker_old"})
            ex.fill_after[SOL] = None
            ex.stuck_faults.append(("DELETE", "/order", "429"))

        async def scenario(ex):
            leftover(ex)
            strategy = make_strategy()
            return strategy, await strategy.run_once()

        (strategy, ok), ex = run(scenario, shorts={SOL: 90, "ETHUSDT": 1.1, "BTCUSDT": 0.1})
        self.assertFalse(ok)
        self.assertEqual(ex.posts(), [])
        self.assertEqual(strategy.data_reporter._alert_queue[-1]["alert_type"], "execution_failed")

    def test_unfinished_round_is_resumed_after_a_minute(self):
        async def scenario(ex):
            ex.fill_after[SOL] = None
            ex.at(5, ex.fill, SOL, 4)
            ex.at(40, ex.fill_after.update, {SOL: 1})
            strategy = make_strategy({"total_timeout": 30, "split_order_enabled": False})
            loop_task = asyncio.ensure_future(strategy.run_loop())
            await asyncio.sleep(120)
            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_task

        _, ex = run(scenario, shorts={SOL: 90, "ETHUSDT": 1, "BTCUSDT": 0.1})
        self.assertEqual(ex.short[SOL], 100)
        self.assertEqual([D(p[3]["quantity"]) for p in ex.posts()], [10, 6])

    def test_reports_match_the_exchange(self):
        strategy, _, ex = self.rounds(lambda ex: None)
        rows = {r["symbol"]: r for r in strategy.data_reporter._rebalance_queue}
        sol, eth = rows[SOL], rows["ETHUSDT"]
        # 加空是卖出, 减空是买入
        self.assertEqual((sol["side"], sol["amount"], sol["before_position"], sol["after_position"], sol["price"],
                          sol["status"]), ("sell", 10.0, 90.0, 100.0, 100.01, "success"))
        self.assertEqual((eth["side"], eth["amount"], eth["after_position"], eth["status"]),
                         ("buy", 0.1, 1.0, "success"))
        orders = {o["client_order_id"]: o for o in strategy.data_reporter._order_queue}
        self.assertEqual(set(orders), set(ex.orders))
        for cid, order in ex.orders.items():
            self.assertEqual((orders[cid]["symbol"], orders[cid]["side"], orders[cid]["filled_amount"],
                              orders[cid]["status"]),
                             (order["symbol"], order["side"].lower(), float(order["executedQty"]), "filled"))
        self.assertAlmostEqual(strategy.data_reporter._equity_data["hedge_ratio"], 1.0, places=6)

    def test_failed_symbol_does_not_taint_the_others(self):
        def no_margin(ex):
            place = ex._place
            ex._place = lambda pair, params: ((400, {"code": -2019, "msg": "Margin is insufficient."})
                                              if pair == SOL else place(pair, params))

        strategy, _, ex = self.rounds(no_margin)
        rows = {r["symbol"]: r for r in strategy.data_reporter._rebalance_queue}
        self.assertEqual((rows[SOL]["status"], rows[SOL]["after_position"]), ("failed", 90.0))
        self.assertIn("insufficient", rows[SOL]["reason"])
        self.assertEqual(rows["ETHUSDT"]["status"], "success")

    def test_shutdown_in_the_middle_of_an_order(self):
        async def scenario(ex):
            for pair in PAIRS:
                ex.fill_after[pair] = None
            strategy = make_strategy()
            task = asyncio.ensure_future(strategy.run_loop())
            await asyncio.sleep(10)
            resting = len(ex.live())
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await strategy.cancel_own_orders()
            return resting

        resting, ex = run(scenario, shorts={SOL: 90, "ETHUSDT": 1.1, "BTCUSDT": 0.09})
        self.assertEqual(resting, 3)
        self.assertEqual(ex.live(), [])


if __name__ == "__main__":
    unittest.main()
