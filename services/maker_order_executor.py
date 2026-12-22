"""
Maker 订单执行器

只挂 post-only (GTX) 单, 价格由撮合端定在己方最优价 (pegPriceType=QUEUE_1)。

- 每个交易对同一时间最多一张挂单, 全程用 client_order_id 跟踪。
- 挂单还在最优价就一直排队; 只有落后于最优价才撤单重挂, 撤单等于重新排到队尾。
- 上一张单的最终成交量确认之后才下新单。确认不了就停手, 由策略重新读取持仓再继续。
"""

import asyncio
import logging
import random
import uuid
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from clients.asterdex_client import (
    MIN_NOTIONAL_CODE,
    ORDER_NOT_FOUND_CODE,
    AsterDexClient,
    AsterDexError,
    OrderResult,
    OrderSide,
    OrderType,
    PositionSide,
    TimeInForce,
)
from services.maker_order_config import MakerOrderConfig
from services.position_manager import PositionDelta

logger = logging.getLogger(__name__)

# 本执行器挂单的 clientOrderId 前缀, 用于启动/退出时只撤自己的单
MAKER_CLIENT_ORDER_PREFIX = "maker_"

# 订单不会再变化的状态
TERMINAL_STATUSES = frozenset({"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"})

# 开仓单最小金额 (USD): 交易所下限 5, 留出下单瞬间的价格波动
MIN_OPEN_VALUE = Decimal("5.5")

MAX_CONSECUTIVE_REJECTS = 5
CONFIRM_ATTEMPTS = 5  # 撤单或下单结果不明时最多核对几次
NOT_FOUND_LIMIT = 3  # 已确认的挂单连续查不到几次后停手
QUERY_RETRY_DELAY = 5.0  # 查询失败 (含限频) 后的等待秒数


class OrderStateUnknown(Exception):
    """挂单的最终状态无法确认: 继续下单可能超量, 必须停手并重新读取持仓"""


async def cancel_own_open_orders(client, trading_pairs, strict: bool = False) -> int:
    """
    撤销本执行器遗留的挂单 (clientOrderId 以 maker_ 开头), 别人的单只告警不动。
    撤完会重新列单, 直到确认没有残留。

    Args:
        strict: True 时查询失败或仍有残留就抛 OrderStateUnknown; False 时只记日志并继续其它交易对

    Returns:
        int: 撤销的数量
    """
    cancelled = 0
    for pair in trading_pairs:
        problem = f"{pair} 仍有本执行器的挂单没有撤掉"
        for attempt in range(4):
            try:
                orders = await client.get_open_orders(pair)
            except Exception as e:
                problem = f"{pair} 查询挂单失败: {e}"
                break
            own = [o for o in orders if str(o.get("clientOrderId") or "").startswith(MAKER_CLIENT_ORDER_PREFIX)]
            if attempt == 0 and len(own) < len(orders):
                logger.warning(
                    f"[Maker] {pair} 有 {len(orders) - len(own)} 笔非本执行器的挂单, 未处理。"
                    f"同一账户只能由一个执行器交易, 请确认没有其它程序或旧容器在运行"
                )
            if not own:
                problem = None
                break
            if attempt == 3:
                break
            for order in own:
                if await client.cancel_order(pair, order_id=str(order["orderId"])):
                    cancelled += 1
                    logger.info(f"[Maker] 撤销遗留挂单 {pair} #{order['orderId']} ({order['clientOrderId']})")
        if problem and strict:
            raise OrderStateUnknown(problem)
        if problem:
            logger.error(f"[Maker] {problem}")
    return cancelled


class MakerExecutionStatus(Enum):
    """Maker 订单执行状态"""
    SUCCESS = "success"  # 完成 (达到 partial_fill_threshold)
    PARTIAL = "partial"  # 未完成或状态不明, 应尽快重新读取持仓再继续
    FAILED = "failed"  # 被交易所连续拒单且没有成交
    SKIPPED = "skipped"  # 数量或金额低于交易所下限


@dataclass
class MakerExecutionResult:
    """Maker 订单执行结果"""
    symbol: str
    status: MakerExecutionStatus
    target_quantity: Decimal
    filled_quantity: Decimal
    average_price: Decimal
    iterations: int  # 撤单重挂次数
    elapsed_seconds: float
    error: Optional[str] = None
    orders: List[OrderResult] = field(default_factory=list)


@dataclass
class _WorkingOrder:
    """当前这张挂单"""
    client_order_id: str
    order_id: str
    quantity: Decimal
    price: Decimal
    status: str
    executed: Decimal


@dataclass
class _Leg:
    """一个交易对本轮的执行进度"""
    trading_pair: str
    side: OrderSide
    target: Decimal
    price: Decimal  # 估算金额用的参考价, 有挂单后换成挂单价
    deadline: float
    filled: Decimal = Decimal("0")
    value: Decimal = Decimal("0")
    rejects: int = 0  # 连续被拒次数
    idle_requotes: int = 0  # 连续没有成交的重挂次数
    requotes: int = 0
    below_minimum: bool = False
    error: Optional[str] = None
    orders: List[OrderResult] = field(default_factory=list)

    @property
    def remaining(self) -> Decimal:
        return self.target - self.filled

    @property
    def opening(self) -> bool:
        return self.side == OrderSide.SELL


class MakerOrderExecutor:
    """Maker 订单执行器"""

    # 交易对映射
    SYMBOL_MAPPING = {
        "SOL": "SOLUSDT",
        "ETH": "ETHUSDT",
        "BTC": "BTCUSDT",
    }

    # 数量精度 (小数位数)
    QUANTITY_PRECISION = {
        "SOLUSDT": 2,   # SOL: 0.01
        "ETHUSDT": 3,   # ETH: 0.001
        "BTCUSDT": 3,   # BTC: 0.001
    }

    # 最小下单数量
    MIN_QUANTITY = {
        "SOLUSDT": Decimal("0.01"),
        "ETHUSDT": Decimal("0.001"),
        "BTCUSDT": Decimal("0.001"),
    }

    def __init__(
        self,
        asterdex_client: AsterDexClient,
        config: Optional[MakerOrderConfig] = None,
    ):
        """
        初始化 Maker 订单执行器

        Args:
            asterdex_client: AsterDex 客户端
            config: 配置参数
        """
        self.client = asterdex_client
        self.config = config or MakerOrderConfig()

        logger.info(
            f"Maker 订单执行器初始化: "
            f"order_timeout={self.config.order_timeout}s, "
            f"total_timeout={self.config.total_timeout}s, "
            f"price_tolerance={self.config.price_tolerance:.4%}"
        )

    def _get_trading_pair(self, symbol: str) -> str:
        """获取交易对名称"""
        return self.SYMBOL_MAPPING.get(symbol, f"{symbol}USDT")

    def _round_quantity(self, trading_pair: str, quantity: Decimal) -> Decimal:
        """根据交易对精度要求格式化数量"""
        precision = self.QUANTITY_PRECISION.get(trading_pair, 2)
        factor = Decimal(10) ** precision
        # 向下取整: 减仓时不能超过实际持仓, 开仓时不超过目标
        rounded = (quantity * factor).to_integral_value(rounding=ROUND_DOWN) / factor

        min_qty = self.MIN_QUANTITY.get(trading_pair, Decimal("0.001"))
        if rounded < min_qty:
            return Decimal("0")

        return rounded

    def _next_quantity(self, leg: _Leg) -> Decimal:
        """下一张单的数量; 0 表示这条腿已经完成或剩余部分低于交易所下限"""
        remaining = self._round_quantity(leg.trading_pair, leg.remaining)
        value = remaining * leg.price
        if leg.below_minimum or (leg.opening and value < MIN_OPEN_VALUE):
            return Decimal("0")

        cfg = self.config
        largest = Decimal(str(cfg.split_order_max_value))
        if (
            not cfg.split_order_enabled
            or leg.target * leg.price < Decimal(str(cfg.split_order_threshold))
            or value <= largest
        ):
            return remaining

        low, high = cfg.split_order_min_value, cfg.split_order_max_value
        size = random.uniform(low, high) if cfg.split_order_random else (low + high) / 2
        quantity = self._round_quantity(leg.trading_pair, Decimal(str(size)) / leg.price)
        # 尾单低于交易所下限会下不出去, 并进这一张
        if quantity == 0 or (remaining - quantity) * leg.price < MIN_OPEN_VALUE:
            return remaining
        return quantity

    async def _place(self, leg: _Leg, quantity: Decimal) -> Optional[_WorkingOrder]:
        """
        在己方最优价挂一张 post-only 单

        Returns:
            挂单; 被交易所拒绝时返回 None 并累计 leg.rejects

        Raises:
            OrderStateUnknown: 请求发出后没有结果, 按 client_order_id 也查不到
        """
        cid = f"{MAKER_CLIENT_ORDER_PREFIX}{uuid.uuid4().hex[:16]}"
        result = await self.client.place_order(
            symbol=leg.trading_pair,
            side=leg.side,
            order_type=OrderType.LIMIT,
            quantity=quantity,
            price=Decimal("0"),  # 价格由 QUEUE_1 决定, 但接口要求必须传 price
            position_side=PositionSide.SHORT,
            time_in_force=TimeInForce.GTX,
            reduce_only=not leg.opening,
            client_order_id=cid,
            peg_price_type="QUEUE_1",
        )

        if result.outcome_unknown:
            info = await self._find_after_unknown_outcome(leg, cid, result.error)
            order = _WorkingOrder(
                client_order_id=cid,
                order_id=str(info.get("orderId", "")),
                quantity=quantity,
                price=Decimal(str(info["price"])),
                status=info["status"],
                executed=Decimal(str(info.get("executedQty", "0"))),
            )
        elif result.success:
            order = _WorkingOrder(
                client_order_id=cid,
                order_id=result.order_id,
                quantity=quantity,
                price=result.price,
                status=result.status,
                executed=result.filled_quantity,
            )
        else:
            leg.error = result.error
            if result.error_code == MIN_NOTIONAL_CODE:
                leg.below_minimum = True
            else:
                leg.rejects += 1
            return None

        leg.price = order.price
        logger.info(f"[Maker] {leg.trading_pair} 挂单: {leg.side.value} {quantity} @ {order.price}")
        return order

    async def _find_after_unknown_outcome(self, leg: _Leg, cid: str, reason: Optional[str]) -> Dict[str, Any]:
        """下单请求没有明确结果时, 按 client_order_id 查它是否已经在交易所"""
        for attempt in range(CONFIRM_ATTEMPTS):
            await asyncio.sleep(1 + attempt)
            try:
                info = await self.client.get_order(leg.trading_pair, client_order_id=cid)
                logger.info(f"[Maker] {leg.trading_pair} 下单应答丢失, 已找到该挂单, 继续跟踪")
                return info
            except AsterDexError as e:
                logger.warning(f"[Maker] {leg.trading_pair} 核对下单结果: {e.message}")
        raise OrderStateUnknown(f"下单结果未知 ({reason})")

    async def _best_price(self, leg: _Leg) -> Optional[Decimal]:
        """己方最优价; 查不到返回 None"""
        try:
            book = await self.client.get_book_ticker(leg.trading_pair)
            return Decimal(str(book["askPrice"] if leg.opening else book["bidPrice"]))
        except (AsterDexError, KeyError, ArithmeticError) as e:
            logger.warning(f"[Maker] {leg.trading_pair} 获取盘口失败: {e}")
            return None

    def _requote_reason(
        self, leg: _Leg, order: _WorkingOrder, best: Optional[Decimal], behind_since: Optional[float]
    ) -> Tuple[Optional[str], Optional[float]]:
        """
        对比盘口判断要不要重挂

        Returns:
            (重挂原因或 None, 从何时开始落后于最优价或 None)
        """
        now = asyncio.get_running_loop().time()
        if now >= leg.deadline:
            return "总超时", behind_since
        if best is None:
            return None, behind_since

        # 卖单: 有人挂得更低就是落后; 买单: 有人挂得更高就是落后
        gap = (order.price - best if leg.opening else best - order.price) / order.price
        if gap <= 0:
            return None, None
        if gap > Decimal(str(self.config.price_tolerance)):
            return f"落后最优价 {float(gap):.4%} ({order.price} -> {best})", behind_since
        behind_since = now if behind_since is None else behind_since
        if now - behind_since >= self.config.order_timeout:
            return f"落后最优价超过 {self.config.order_timeout:g}s ({order.price} -> {best})", behind_since
        return None, behind_since

    async def _work(self, leg: _Leg, order: _WorkingOrder) -> None:
        """跟踪一张挂单直到它结束, 并把成交量计入 leg"""
        cancelled_by_us = False
        try:
            cancelled_by_us = await self._watch(leg, order)
        finally:
            # 不是自己撤的又没有成交 (GTX 作废等): 按被拒处理, 连续多次就停
            self._settle(leg, order, rejected=order.executed == 0 and not cancelled_by_us)

    async def _watch(self, leg: _Leg, order: _WorkingOrder) -> bool:
        """等挂单结束; 落后于盘口或到期时撤单。返回是否由自己撤单"""
        interval = self.config.check_interval_ms / 1000
        delay = interval
        behind_since = None
        not_found = 0

        while order.status not in TERMINAL_STATUSES:
            await asyncio.sleep(delay)
            delay = interval
            info, best = await asyncio.gather(
                self.client.get_order(leg.trading_pair, client_order_id=order.client_order_id),
                self._best_price(leg),
                return_exceptions=True,
            )
            if isinstance(info, dict):
                self._update(order, info)
                if order.status in TERMINAL_STATUSES:
                    break
                not_found = 0
                leg.rejects = 0
            elif not isinstance(info, AsterDexError):
                raise info
            elif info.code == ORDER_NOT_FOUND_CODE:
                not_found += 1
                if not_found >= NOT_FOUND_LIMIT:
                    raise OrderStateUnknown("交易所查不到已确认的挂单")
                continue
            else:
                logger.warning(f"[Maker] {leg.trading_pair} 查询挂单失败, 稍后重试: {info.message}")
                delay = QUERY_RETRY_DELAY
                if asyncio.get_running_loop().time() < leg.deadline:
                    continue

            reason, behind_since = self._requote_reason(leg, order, best, behind_since)
            if reason:
                logger.info(f"[Maker] {leg.trading_pair} 撤单: {reason}")
                await self._cancel(leg, order)
                leg.requotes += 1
                return True
        return False

    async def _cancel(self, leg: _Leg, order: _WorkingOrder) -> None:
        """撤单并确认最终成交量; 确认不了抛 OrderStateUnknown"""
        for attempt in range(CONFIRM_ATTEMPTS):
            if attempt:
                await asyncio.sleep(attempt)
            receipt = await self.client.cancel_order(leg.trading_pair, client_order_id=order.client_order_id)
            if not receipt:
                # 撤不掉多半是已经成交, 以查询结果为准
                try:
                    receipt = await self.client.get_order(leg.trading_pair, client_order_id=order.client_order_id)
                except AsterDexError as e:
                    logger.warning(f"[Maker] {leg.trading_pair} 核对撤单结果: {e.message}")
                    continue
            self._update(order, receipt)
            if order.status in TERMINAL_STATUSES:
                return
        raise OrderStateUnknown("撤单结果无法确认")

    @staticmethod
    def _update(order: _WorkingOrder, info: Dict[str, Any]) -> None:
        order.status = info["status"]
        # 成交量只会增加; 防止乱序的旧应答把它改小
        order.executed = max(order.executed, Decimal(str(info.get("executedQty", "0"))))

    @staticmethod
    def _settle(leg: _Leg, order: _WorkingOrder, rejected: bool) -> None:
        """把挂单计入这条腿。状态不明而中断时, 计入的是已知成交量 (下限)"""
        leg.filled += order.executed
        leg.value += order.executed * order.price  # post-only 单只会按挂单价成交
        if order.executed > 0:
            leg.rejects = 0
            leg.idle_requotes = 0
        else:
            leg.idle_requotes += 1
            if rejected:
                leg.rejects += 1
                leg.error = f"挂单未成交即失效 ({order.status})"
        leg.orders.append(OrderResult(
            success=True,
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            symbol=leg.trading_pair,
            side=leg.side.value,
            type=OrderType.LIMIT.value,
            quantity=order.quantity,
            price=order.price,
            filled_quantity=order.executed,
            average_price=order.price if order.executed > 0 else None,
            status=order.status,
        ))
        logger.info(
            f"[Maker] {leg.trading_pair} 挂单结束 {order.status}: 成交 {order.executed}/{order.quantity}, "
            f"累计 {leg.filled}/{leg.target}"
        )

    async def _run_leg(self, leg: _Leg) -> bool:
        """
        逐张挂单直到完成

        Returns:
            bool: False 表示因连续被拒而放弃
        """
        loop = asyncio.get_running_loop()
        while True:
            quantity = self._next_quantity(leg)
            if quantity == 0:
                return True
            if loop.time() >= leg.deadline:
                leg.error = f"总超时 ({self.config.total_timeout:g}s)"
                return True
            if leg.idle_requotes >= self.config.max_iterations:
                leg.error = f"连续重挂 {leg.idle_requotes} 次没有成交"
                return True

            order = await self._place(leg, quantity)
            if order:
                await self._work(leg, order)
            if leg.rejects >= MAX_CONSECUTIVE_REJECTS:
                logger.error(f"[Maker] {leg.trading_pair} 连续 {leg.rejects} 次被拒, 停止: {leg.error}")
                return False
            if leg.rejects:
                await asyncio.sleep(0.5 * 2 ** (leg.rejects - 1))

    async def execute_delta(self, delta: PositionDelta) -> MakerExecutionResult:
        """
        执行单个调仓

        Args:
            delta: 仓位差异

        Returns:
            MakerExecutionResult: 执行结果
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        pair = self._get_trading_pair(delta.symbol)
        target = self._round_quantity(pair, abs(delta.delta))
        leg = _Leg(
            trading_pair=pair,
            side=OrderSide.SELL if delta.delta > 0 else OrderSide.BUY,
            target=target,
            price=abs(delta.delta_value_usd / delta.delta) if delta.delta else Decimal("0"),
            deadline=started + self.config.total_timeout,
        )

        if self._next_quantity(leg) == 0:
            logger.info(f"[Maker] {delta.symbol} 差异 {delta.delta:+f} 低于交易所下限，跳过")
            return MakerExecutionResult(
                symbol=pair,
                status=MakerExecutionStatus.SKIPPED,
                target_quantity=abs(delta.delta),
                filled_quantity=Decimal("0"),
                average_price=Decimal("0"),
                iterations=0,
                elapsed_seconds=0,
                error="数量小于最小下单量",
            )

        logger.info(f"[Maker] 执行调仓: {delta.symbol} {leg.side.value} {target}")
        accepted = True
        interrupted = False
        try:
            accepted = await self._run_leg(leg)
        except Exception as e:
            # 状态不明时不再下单; 尽力撤掉可能还在的挂单, 由策略重新读取持仓后继续
            interrupted = True
            leg.error = str(e)
            if isinstance(e, OrderStateUnknown):
                logger.error(f"[Maker] {pair} 停止本轮: {e}")
            else:
                logger.exception(f"[Maker] {pair} 执行异常, 停止本轮")
            await cancel_own_open_orders(self.client, [pair])

        enough = target * Decimal(str(self.config.partial_fill_threshold))
        if interrupted:
            status, error = MakerExecutionStatus.PARTIAL, leg.error
        elif leg.filled >= enough or self._next_quantity(leg) == 0:
            status, error = MakerExecutionStatus.SUCCESS, None
        elif not accepted and leg.filled == 0:
            status, error = MakerExecutionStatus.FAILED, leg.error
        else:
            status, error = MakerExecutionStatus.PARTIAL, leg.error

        result = MakerExecutionResult(
            symbol=pair,
            status=status,
            target_quantity=target,
            filled_quantity=leg.filled,
            average_price=leg.value / leg.filled if leg.filled > 0 else Decimal("0"),
            iterations=leg.requotes,
            elapsed_seconds=loop.time() - started,
            error=error,
            orders=leg.orders,
        )
        logger.info(
            f"[Maker] {pair} 执行完成 ({status.value}): 成交 {leg.filled}/{target}, 均价 {result.average_price:.4f}, "
            f"耗时 {result.elapsed_seconds:.1f}s, 挂单 {len(leg.orders)} 张, 重挂 {leg.requotes} 次"
        )
        return result
