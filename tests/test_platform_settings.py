"""
平台策略参数端到端: 真实 HedgeBot + 云端客户端 + 策略, 对接内存版 SaaS 和交易所。

会出错的方式:
1. 平台对没设置过的用户也返回一整套系统默认值 (间隔 300, SOL 最小下单 1.0), 照搬会让
   所有账户调仓更频繁、单子更小, 多付手续费。
2. 用户改了参数但执行器不生效: 启动时已改过的, 或运行中才改的。
3. 运行中的变更打断正在执行的调仓, 或撤掉正在排队的挂单。
4. 平台故障、返回缺 strategy 时, 把已生效的设置冲掉。
5. 用户改回默认值后, 本地原来的参数回不来。
6. 一个字段无效, 连累其它字段或让主循环停掉。
7. 拆单最小值大于最大值。
8. 多账户时只有一个账户生效, 或账户之间互相串改。
9. 交易所拒绝改杠杆一次之后就不再设置。
"""

import asyncio
import os
import unittest
from unittest.mock import patch

import main as main_module
from config.settings import AccountConfig, AppConfig, CloudConfig, GlobalConfig
from tests.fake_exchange import KEY, SIGNER, USER, run

SOL = "SOLUSDT"
HEDGED = {SOL: 100, "ETHUSDT": 1, "BTCUSDT": 0.1}
# 平台系统默认值, 与 SaaS 的 get-config 一致
DEFAULTS = {
    "rebalanceThreshold": "0.02",
    "rebalanceInterval": 300,
    "leverage": 1,
    "useMakerOrder": True,
    "orderTimeout": 60,
    "splitOrderEnabled": True,
    "splitOrderThreshold": "1500",
    "splitOrderMinValue": "300",
    "splitOrderMaxValue": "800",
    "minOrderSizeSol": "8.0",
    "minOrderSizeEth": "0.1",
    "minOrderSizeBtc": "0.01",
}


def platform(**changed):
    return {"strategy": {**DEFAULTS, **changed}, "notification": {}, "preferences": {}}


def local_config(accounts=1):
    """安装脚本写出的本地配置: 间隔 600, SOL 最小下单 8.0"""
    return AppConfig(
        accounts=[
            AccountConfig.from_dict({
                "name": f"acct-{i}",
                "asterdex": {"user_address": USER, "signer_address": SIGNER, "private_key": KEY},
                "trading": {"leverage": 1, "min_order_size": {"SOL": 8.0, "ETH": 0.1, "BTC": 0.01}},
            })
            for i in range(accounts)
        ],
        global_config=GlobalConfig(hedge_api_url="http://hedge.test", asterdex_base_url="https://aster.test"),
        cloud=CloudConfig(enabled=True, api_url="https://saas.test", license_key="K"),
    )


class PlatformCase(unittest.TestCase):
    def bot(self, setup, seconds, accounts=1):
        """启动执行器并运行 seconds 秒, 返回 (HedgeBot, 交易所)"""

        async def scenario(ex):
            ex.platform = platform()
            setup(ex)
            bot = main_module.HedgeBot()
            self.assertTrue(await bot.initialize())
            task = asyncio.ensure_future(bot.run())
            await asyncio.sleep(seconds)
            bot.stop()
            await task
            return bot

        config = local_config(accounts)
        with patch.object(main_module, "get_config", lambda: config), patch.dict(os.environ, {"DEVICE_ID": "d"}):
            return run(scenario, shorts=HEDGED)

    def rounds(self, ex):
        """各轮调仓开始的时刻 (去掉启动和退出时的撤单检查)"""
        return [r[0] for r in ex.sent("GET", "/openOrders", SOL)][1:-1]

    def gaps(self, ex):
        times = self.rounds(ex)
        return [round(b - a, -1) for a, b in zip(times, times[1:])]

    def leverages(self, ex, pair=SOL):
        return [r[3]["leverage"] for r in ex.sent("POST", "/leverage", pair)]


class UntouchedPlatformTest(PlatformCase):
    def test_system_defaults_never_replace_local_settings(self):
        for min_sol in ("1.0", "8.0"):
            with self.subTest(min_sol=min_sol):
                def setup(ex):
                    ex.platform = platform(minOrderSizeSol=min_sol)
                    ex.targets["SOL"] = 105.0  # 差 5 个: 超过 2% 阈值, 小于本地最小下单 8.0

                bot, ex = self.bot(setup, 2000)
                self.assertEqual(ex.posts(), [])
                self.assertEqual(self.gaps(ex), [600, 600, 600])
                self.assertEqual(self.leverages(ex), ["1"])
                self.assertEqual(bot.strategies[0].settings.maker_order.order_timeout, 5.0)


class ChangedPlatformTest(PlatformCase):
    def test_settings_changed_before_startup_apply_from_the_first_round(self):
        def setup(ex):
            ex.platform = platform(rebalanceInterval=900, leverage=3, minOrderSizeSol="4")
            ex.targets["SOL"] = 105.0

        _, ex = self.bot(setup, 2000)
        self.assertEqual(self.leverages(ex), ["3"])
        self.assertEqual(self.gaps(ex), [900, 900])
        self.assertEqual(float(ex.short[SOL]), 105.0)

    def test_threshold_and_market_mode(self):
        def setup(ex):
            ex.platform = platform(rebalanceThreshold="0.15")
            ex.targets["SOL"] = 110.0

        _, ex = self.bot(setup, 100)
        self.assertEqual(ex.posts(), [])

        def market(ex):
            ex.platform = platform(useMakerOrder=False)
            ex.targets["SOL"] = 110.0

        _, ex = self.bot(market, 100)
        self.assertEqual([o["type"] for o in ex.orders.values()], ["MARKET"])
        self.assertEqual(float(ex.short[SOL]), 110.0)

    def test_change_while_running_waits_for_the_round_in_progress(self):
        def setup(ex):
            ex.targets["SOL"] = 110.0
            ex.fill_after[SOL] = 400  # 第一轮的挂单一直排队到 400 秒
            ex.at(100, setattr, ex, "platform", platform(rebalanceInterval=1200, leverage=2, useMakerOrder=False))

        _, ex = self.bot(setup, 2500)
        self.assertEqual(len(ex.posts(SOL)), 1)
        self.assertEqual(ex.sent("DELETE", "/order"), [])
        self.assertEqual([o["type"] for o in ex.orders.values()], ["LIMIT"])
        self.assertEqual(self.leverages(ex), ["1", "2"])
        second = self.rounds(ex)[1]
        self.assertGreater(ex.sent("POST", "/leverage", SOL)[1][0], 400)
        self.assertLess(ex.sent("POST", "/leverage", SOL)[1][0], second)
        self.assertEqual(self.gaps(ex)[1:], [1200])

    def test_outage_or_incomplete_response_keeps_the_applied_settings(self):
        for broken in (None, {}, {"notification": {}}, {"strategy": None, "notification": {}}):
            with self.subTest(broken=broken):
                def setup(ex):
                    ex.platform = platform(rebalanceInterval=900)
                    ex.at(200, setattr, ex, "platform", broken)

                _, ex = self.bot(setup, 4000)
                self.assertEqual(self.gaps(ex), [900] * 4)

    def test_restoring_the_default_returns_to_local_settings(self):
        def setup(ex):
            ex.platform = platform(rebalanceInterval=900, leverage=2, orderTimeout=120)
            ex.at(200, setattr, ex, "platform", platform())

        bot, ex = self.bot(setup, 2500)
        self.assertEqual(self.gaps(ex), [900, 600, 600][: len(self.gaps(ex))])
        self.assertEqual(self.leverages(ex), ["2", "1"])
        self.assertEqual(bot.strategies[0].settings.maker_order.order_timeout, 5.0)

    def test_invalid_fields_are_skipped_one_by_one(self):
        def setup(ex):
            ex.platform = platform(
                rebalanceInterval=5, rebalanceThreshold="abc", leverage=125, useMakerOrder="no",
                minOrderSizeSol="0", minOrderSizeEth="nan", splitOrderThreshold=[], orderTimeout=120,
            )

        bot, ex = self.bot(setup, 1300)
        settings = bot.strategies[0].settings
        self.assertEqual(self.gaps(ex), [600, 600])
        self.assertEqual(self.leverages(ex), ["1"])
        self.assertEqual(settings.rebalance_threshold, 0.02)
        self.assertEqual(settings.min_order_size, {"SOL": 8.0, "ETH": 0.1, "BTC": 0.01})
        self.assertTrue(settings.maker_order.enabled)
        self.assertEqual(settings.maker_order.split_order_threshold, 1500.0)
        self.assertEqual(settings.maker_order.order_timeout, 120)

    def test_inverted_split_range_is_ignored(self):
        for changed, expected in (
            ({"splitOrderMinValue": "900"}, (300.0, 800.0)),
            ({"splitOrderMinValue": "900", "splitOrderMaxValue": "2000"}, (900.0, 2000.0)),
        ):
            with self.subTest(changed=changed):
                bot, _ = self.bot(lambda ex: setattr(ex, "platform", platform(**changed)), 10)
                maker = bot.strategies[0].settings.maker_order
                self.assertEqual((maker.split_order_min_value, maker.split_order_max_value), expected)

    def test_every_account_applies_the_change_without_touching_local_config(self):
        def setup(ex):
            ex.at(100, setattr, ex, "platform", platform(minOrderSizeSol="20", splitOrderThreshold="3000"))

        bot, _ = self.bot(setup, 1300, accounts=2)
        self.assertEqual(len(bot.strategies), 2)
        for strategy in bot.strategies:
            self.assertEqual(strategy.position_manager.min_order_sizes["SOL"], 20)
            self.assertEqual(strategy.order_executor.maker_executor.config.split_order_threshold, 3000)
            self.assertEqual(strategy.account_config.trading.min_order_size["SOL"], 8.0)
            self.assertEqual(strategy.account_config.trading.maker_order.split_order_threshold, 1500.0)

    def test_rejected_leverage_change_is_retried_next_round(self):
        def setup(ex):
            ex.platform = platform(leverage=2)
            ex.faults.append(("POST", "/leverage", "429"))

        _, ex = self.bot(setup, 1300)
        self.assertEqual(self.leverages(ex), ["2", "2"])
        self.assertEqual(self.leverages(ex, "ETHUSDT"), ["2"])


if __name__ == "__main__":
    unittest.main()
