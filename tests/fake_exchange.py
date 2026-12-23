"""内存版 AsterDex V3 + 对冲 API + SaaS 平台: 真实 HTTP 客户端和策略都参与, 时间是虚拟的"""

import asyncio
import json
import sys
from collections import defaultdict
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from clients.asterdex_client import AsterDexClient
from cloud.data_reporter import DataReporter
from config.settings import AccountConfig, GlobalConfig
from strategies.delta_neutral import DeltaNeutralStrategy

PAIRS = ("SOLUSDT", "ETHUSDT", "BTCUSDT")
TICK = {"SOLUSDT": D("0.01"), "ETHUSDT": D("0.01"), "BTCUSDT": D("0.1")}
LIVE = ("NEW", "PARTIALLY_FILLED")
KEY = "0x" + "11" * 32
SIGNER = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
USER = "0x" + "22" * 20


class VirtualClockLoop(asyncio.SelectorEventLoop):
    """没有就绪事件时直接把时间拨到下一个定时器, 10 分钟的场景几毫秒跑完"""

    def __init__(self):
        super().__init__()
        self._virtual_now = 0.0
        real_select = self._selector.select

        def select(timeout):
            events = real_select(0)
            if not events:
                if timeout is None:
                    raise RuntimeError("事件循环没有任何待办, 被测代码卡死")
                self._virtual_now += timeout
            return events

        self._selector.select = select

    def time(self):
        return self._virtual_now


class FakeExchange:
    LATENCY = 0.1

    def __init__(self, shorts=None, dual=False):
        self.loop = asyncio.get_running_loop()
        self.bid = {"SOLUSDT": D("100.00"), "ETHUSDT": D("2000.00"), "BTCUSDT": D("50000.0")}
        self.short = {p: D(str((shorts or {}).get(p, 0))) for p in PAIRS}
        self.dual = dual
        self.jlp = D("5000")
        self.jlp_price = 4.0
        # 对冲 API 的目标; hedge_override 可以整体改写响应体
        self.targets = {"SOL": 100.0, "ETH": 1.0, "BTC": 0.1}
        self.hedge_override = None
        # 挂在最优价多少秒后全部成交; None 表示一直不成交
        self.fill_after = {p: 1.0 for p in PAIRS}
        self.orders = {}
        self.unfindable = set()  # 查询/撤单都返回 "不存在" 的 cid
        self.vanish_next = None  # 下一张单成交这么多后就查不到
        self.expire_next = 0  # 接下来几张 GTX 单因隐藏流动性作废
        self.reject_code = None  # 持续拒单
        self.missing_rows = set()  # positionRisk 漏掉的交易对
        self.faults = []  # (方法, 路径结尾, 故障类型), 命中一次即移除
        self.stuck_faults = []  # 同上, 但一直生效
        self.hooks = []  # (方法, 路径结尾, 函数), 交易所处理请求之前执行一次
        self.requests = []
        self.max_live = defaultdict(int)
        self.extremes = {p: [self.short[p], self.short[p]] for p in PAIRS}
        self.platform = {}  # get-config 返回的 data; None 表示接口报 500
        self.reports = []  # 上报到平台的数据
        self.log_answer = 200  # 日志接口的状态码; "refused" 连不上, "hang" 不回应, "lost" 已保存但回应丢失
        self.log_posts = []  # (时间, 设备, 行数)
        self.logs = {}  # 平台收下的日志: id -> 行

    # ---- 场景控制 ----

    def at(self, when, fn, *args):
        self.loop.call_at(when, fn, *args)

    def ask(self, pair):
        return self.bid[pair] + TICK[pair]

    def set_bid(self, pair, price):
        """移动盘口; 价格穿过挂单时挂单成交"""
        self.bid[pair] = D(str(price))
        for order in self.live(pair):
            crossed = order["price"] <= self.bid[pair] if order["side"] == "SELL" else order["price"] >= self.ask(pair)
            if crossed:
                self.fill(pair)

    def live(self, pair=None):
        return [o for o in self.orders.values() if o["status"] in LIVE and pair in (None, o["symbol"])]

    def fill(self, pair, quantity=None):
        for order in self.live(pair):
            left = order["origQty"] - order["executedQty"]
            done = left if quantity is None else min(D(str(quantity)), left)
            order["executedQty"] += done
            order["status"] = "FILLED" if order["executedQty"] == order["origQty"] else "PARTIALLY_FILLED"
            self.short[pair] += done if order["side"] == "SELL" else -done
            self.extremes[pair][0] = min(self.extremes[pair][0], self.short[pair])
            self.extremes[pair][1] = max(self.extremes[pair][1], self.short[pair])

    def sent(self, method, path, pair=None):
        return [r for r in self.requests if r[1] == method and r[2].endswith(path) and pair in (None, r[3].get("symbol"))]

    def posts(self, pair=None):
        return self.sent("POST", "/order", pair)

    # ---- HTTP ----

    async def handle(self, request):
        raw = request.content if request.method == "POST" else request.url.query
        params = dict(parse_qsl(raw.decode()))
        path = request.url.path
        if request.url.host == "hedge.test":
            await asyncio.sleep(self.LATENCY)
            return httpx.Response(200, content=json.dumps(self._hedge(D(params["jlp_amount"]))))
        if request.url.host == "saas.test":
            await asyncio.sleep(self.LATENCY)
            if path.endswith("/executor/logs"):
                return await self._receive_logs(request)
            return self._saas(path, request)

        self.requests.append((self.loop.time(), request.method, path, params))
        await asyncio.sleep(self.LATENCY)
        kind = None
        for fault in self.stuck_faults + self.faults:
            if request.method == fault[0] and path.endswith(fault[1]):
                kind = fault[2]
                if fault in self.faults:
                    self.faults.remove(fault)
                break
        if kind == "connect":
            raise httpx.ConnectError("connection refused", request=request)
        if kind == "timeout":
            await asyncio.sleep(10)
            raise httpx.ReadTimeout("timeout", request=request)
        if kind == "503":
            return httpx.Response(503, text="<html>Service Unavailable</html>")
        if kind == "429":
            return httpx.Response(429, json={"code": -1003, "msg": "Too many requests"})

        for hook in list(self.hooks):
            if request.method == hook[0] and path.endswith(hook[1]):
                self.hooks.remove(hook)
                hook[2]()
                break
        status, body = self._route(request.method, path, params)
        if kind == "lost":
            await asyncio.sleep(10)
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(status, json=body)

    def _saas(self, path, request):
        if path.endswith("/hedge/verify"):
            return httpx.Response(200, json={"valid": True, "plan_type": "lifetime", "max_accounts": 100})
        if path.endswith("/executor/get-config"):
            if self.platform is None:
                return httpx.Response(500, json={"success": False, "message": "Internal server error"})
            return httpx.Response(200, json={"success": True, "data": self.platform})
        self.reports.append(json.loads(request.content))
        return httpx.Response(200, json={"success": True, "data": {"saved": 1}})

    async def _receive_logs(self, request):
        body = json.loads(request.content)
        self.log_posts.append((self.loop.time(), body["device_id"], len(body["lines"])))
        answer = self.log_answer(body["lines"]) if callable(self.log_answer) else self.log_answer
        if answer == "refused":
            raise httpx.ConnectError("connection refused", request=request)
        if answer == "hang":
            await asyncio.sleep(request.extensions["timeout"]["read"])
            raise httpx.ReadTimeout("timeout", request=request)
        if answer in (200, "lost"):
            for line in body["lines"]:
                self.logs.setdefault(line["id"], line)
        if answer == "lost":
            raise httpx.ReadError("connection reset", request=request)
        return httpx.Response(answer, json={"success": answer == 200})

    def _hedge(self, jlp_amount):
        prices = {"SOL": 100.0, "ETH": 2000.0, "BTC": 50000.0}
        body = {
            "success": True,
            "data": {
                "input_jlp_amount": float(jlp_amount),
                "input_jlp_value_usd": float(jlp_amount) * self.jlp_price,
                "jlp_stats": {"virtual_price": self.jlp_price},
                "hedge_positions": {
                    s: {"symbol": s, "amount": a, "value_usd": a * prices[s], "price": prices[s], "weight": 0.3}
                    for s, a in self.targets.items()
                },
            },
        }
        if self.hedge_override:
            self.hedge_override(body)
        return body

    def _route(self, method, path, params):
        pair = params.get("symbol")
        if path.endswith("/order"):
            if method == "POST":
                return self._place(pair, params)
            return self._lookup(method, params)
        if path.endswith("/openOrders"):
            return 200, [self._view(o) for o in self.live(pair) if o["clientOrderId"] not in self.unfindable]
        if path.endswith("/ticker/bookTicker"):
            return 200, {"symbol": pair, "bidPrice": str(self.bid[pair]), "bidQty": "5",
                         "askPrice": str(self.ask(pair)), "askQty": "5"}
        if path.endswith("/positionSide/dual"):
            return 200, {"dualSidePosition": self.dual}
        if path.endswith("/positionRisk"):
            return 200, self._position_rows(pair)
        if path.endswith("/balance"):
            return 200, [{"asset": "JLP", "balance": str(self.jlp)}, {"asset": "USDT", "balance": "100"}]
        if path.endswith("/account"):
            return 200, {"totalInitialMargin": "1000", "availableBalance": "9000", "totalMaintMargin": "100",
                         "totalUnrealizedProfit": "5", "assets": [{"asset": "USDT", "walletBalance": "100"}]}
        if path.endswith("/premiumIndex"):
            return 200, {"symbol": pair, "lastFundingRate": "0.0001", "markPrice": str(self.bid[pair])}
        if path.endswith("/leverage"):
            return 200, {}
        raise AssertionError(f"未模拟的接口: {method} {path}")

    def _position_rows(self, pair):
        rows = []
        for p in PAIRS + ("ADAUSDT",):
            if p in self.missing_rows or pair not in (None, p):
                continue
            short = self.short.get(p, D(0))
            sides = (("LONG", D(0)), ("SHORT", -short)) if self.dual else (("BOTH", -short),)
            for side, amount in sides:
                rows.append({"symbol": p, "positionSide": side, "positionAmt": str(amount), "entryPrice": "1",
                             "markPrice": str(self.bid.get(p, D(1))), "unRealizedProfit": "0", "leverage": "1"})
        return rows

    def _place(self, pair, params):
        quantity = D(params["quantity"])
        side = params["side"]
        closing = side == "BUY"
        if self.reject_code:
            return 400, {"code": self.reject_code, "msg": "Margin is insufficient."}
        if closing:
            assert self.dual or params.get("reduceOnly") == "true", "平空单没有只减仓标记"
            if quantity > self.short[pair]:
                return 400, {"code": -2022, "msg": "ReduceOnly Order is rejected."}
        if params.get("type") == "MARKET":
            order = {"orderId": len(self.orders) + 1, "clientOrderId": f"market_{len(self.orders) + 1}",
                     "symbol": pair, "side": side, "type": "MARKET", "origQty": quantity, "executedQty": D(0),
                     "price": self.bid[pair], "status": "NEW", "time": self.loop.time()}
            self.orders[order["clientOrderId"]] = order
            self.fill(pair)
            return 200, self._view(order)
        price = D(params["price"])
        best = self.bid[pair] if closing else self.ask(pair)
        if params.get("pegPriceType") == "QUEUE_1":
            price = best
        if not closing and price * quantity < 5:
            return 400, {"code": -4164, "msg": "Order's notional must be no smaller than 5"}
        assert params["timeInForce"] == "GTX", "Maker 单必须是 post-only"
        cid = params["newClientOrderId"]
        order = {"orderId": len(self.orders) + 1, "clientOrderId": cid, "symbol": pair, "side": side, "type": "LIMIT",
                 "origQty": quantity, "executedQty": D(0), "price": price, "status": "NEW", "time": self.loop.time()}
        self.orders[cid] = order
        view = self._view(order)
        self.max_live[pair] = max(self.max_live[pair], len(self.live(pair)))
        if self.expire_next:
            self.expire_next -= 1
            order["status"] = "EXPIRED"
        elif self.vanish_next is not None:
            self.fill(pair, self.vanish_next)
            order["status"] = "CANCELED"
            self.unfindable.add(cid)
            self.vanish_next = None
        else:
            self._schedule_fill(order)
        return 200, view

    def _schedule_fill(self, order):
        delay = self.fill_after[order["symbol"]]
        if delay is not None:
            self.loop.call_later(delay, self._fill_if_best, order)

    def _fill_if_best(self, order):
        if order["status"] not in LIVE:
            return
        pair = order["symbol"]
        best = self.ask(pair) if order["side"] == "SELL" else self.bid[pair]
        if order["price"] == best:
            self.fill(pair)
        else:
            self._schedule_fill(order)

    def _lookup(self, method, params):
        cid = params.get("origClientOrderId") or next(
            (c for c, o in self.orders.items() if str(o["orderId"]) == params.get("orderId")), None)
        order = self.orders.get(cid)
        if order is None or cid in self.unfindable:
            return 400, ({"code": -2013, "msg": "Order does not exist."} if method == "GET"
                         else {"code": -2011, "msg": "Unknown order sent."})
        if method == "DELETE":
            if order["status"] not in LIVE:
                return 400, {"code": -2011, "msg": "Unknown order sent."}
            order["status"] = "CANCELED"
        return 200, self._view(order)

    @staticmethod
    def _view(order):
        view = {k: str(v) if isinstance(v, D) else v for k, v in order.items()}
        view["avgPrice"] = str(order["price"]) if order["executedQty"] else "0.000000"
        return view


def make_client():
    return AsterDexClient(user_address=USER, signer_address=SIGNER, private_key=KEY, base_url="https://aster.test")


def make_strategy(maker=None, **global_cfg):
    account = AccountConfig.from_dict({
        "name": "acct",
        "asterdex": {"user_address": USER, "signer_address": SIGNER, "private_key": KEY},
        "trading": {"maker_order": dict(maker or {})},
    })
    config = GlobalConfig(hedge_api_url="http://hedge.test", asterdex_base_url="https://aster.test", **global_cfg)
    return DeltaNeutralStrategy(account, config, data_reporter=DataReporter(None))


def run(scenario, **exchange):
    """在虚拟时间里运行 scenario(exchange), 返回 (scenario 的结果, exchange)"""
    real = httpx.AsyncClient

    async def body():
        ex = FakeExchange(**exchange)
        with patch("httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(ex.handle), **kw)):
            return await scenario(ex), ex

    loop = VirtualClockLoop()
    try:
        return loop.run_until_complete(body())
    finally:
        loop.close()
