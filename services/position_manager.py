"""
仓位管理模块

负责:
1. 获取 JLP 持仓 (从 AsterDex 余额)
2. 获取目标对冲仓位 (从 Hedge API)
3. 获取当前对冲仓位 (从 AsterDex 持仓)
4. 计算仓位差异
5. 目标异常时拒绝使用, 大幅变动先确认再交易
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional, List
from decimal import Decimal
from dataclasses import dataclass
import httpx

from clients.asterdex_client import AsterDexClient, Position

logger = logging.getLogger(__name__)


def _is_short(pos: Position) -> bool:
    """双向持仓看 positionSide; 单向持仓 (BOTH) 看数量正负"""
    if pos.position_side == "SHORT":
        return True
    return pos.position_side == "BOTH" and pos.quantity < 0


@dataclass
class TargetHedgePosition:
    """目标对冲仓位"""
    symbol: str
    amount: Decimal
    value_usd: Decimal
    price: Decimal
    weight: float


@dataclass
class PositionDelta:
    """仓位差异"""
    symbol: str
    target: Decimal
    current: Decimal
    delta: Decimal  # 正数表示需要加仓(做空更多)，负数表示需要减仓(平空)
    delta_value_usd: Decimal


@dataclass
class HedgeApiResult:
    """Hedge API 响应结果"""
    positions: Dict[str, TargetHedgePosition]
    jlp_price: Decimal  # JLP 单价 (从 API 直接获取)
    jlp_value_usd: Decimal  # JLP 总价值


@dataclass
class HedgeStatus:
    """对冲状态"""
    jlp_amount: Decimal
    jlp_value_usd: Decimal
    jlp_price: Decimal  # JLP 单价
    target_positions: Dict[str, TargetHedgePosition]
    current_positions: Dict[str, Position]
    deltas: Dict[str, PositionDelta]
    total_target_value: Decimal
    total_current_value: Decimal
    hedge_ratio: float  # 当前对冲比例


class HedgeDataError(Exception):
    """对冲 API 的响应不完整或互相矛盾: 不能据此交易"""


class LargeChangeGuard:
    """
    大幅调仓确认

    任一币种要变动超过当前空单的 MAX_CHANGE (含首次开仓) 时先不交易, 连续 CONFIRMATIONS 次
    读数的目标都一致才放行。目标或持仓读数短暂出错会在确认期间恢复, 不会造成平仓再开回来的磨损。
    """

    MAX_CHANGE = Decimal("0.2")
    CONFIRMATIONS = 3
    TOLERANCE = Decimal("0.05")  # 各次目标与首次读数的最大相差比例

    def __init__(self):
        self._baseline: Dict[str, Decimal] = {}
        self.readings = 0

    def pending(self, planned: Dict[str, PositionDelta], targets: Dict[str, TargetHedgePosition]) -> List[str]:
        """
        记录一次读数

        Args:
            planned: 本轮打算执行的调仓
            targets: 本轮全部目标仓位

        Returns:
            List[str]: 仍在等待确认的币种; 空列表表示可以交易
        """
        large = [s for s, d in planned.items() if abs(d.delta) > d.current * self.MAX_CHANGE]
        if not large:
            self._baseline = {}
            self.readings = 0
            return []

        amounts = {s: t.amount for s, t in targets.items()}
        stable = amounts.keys() == self._baseline.keys() and all(
            abs(amount - self._baseline[s]) <= self._baseline[s] * self.TOLERANCE for s, amount in amounts.items()
        )
        if stable:
            self.readings += 1
        else:
            self._baseline = amounts
            self.readings = 1
        return large if self.readings < self.CONFIRMATIONS else []


class PositionManager:
    """仓位管理器"""

    # JLP 在 AsterDex 的资产名称 (需要确认实际名称)
    JLP_ASSET_NAME = "JLP"

    # 对冲资产映射 (API 返回的 symbol -> AsterDex 交易对)
    SYMBOL_MAPPING = {
        "SOL": "SOLUSDT",
        "ETH": "ETHUSDT",
        "BTC": "BTCUSDT",
    }

    # 目标总值上限 (相对 JLP 价值): JLP 池里的波动资产不会超过池子本身, 留出计算误差
    MAX_TARGET_TO_JLP_VALUE = Decimal("1.5")

    # 重试配置
    MAX_RETRIES = 3
    RETRY_DELAY = 2  # 秒

    def __init__(
        self,
        asterdex_client: AsterDexClient,
        hedge_api_url: str,
        rebalance_threshold: float = 0.02,
        min_order_sizes: Optional[Dict[str, float]] = None,
        license_key: Optional[str] = None,
    ):
        """
        初始化仓位管理器

        Args:
            asterdex_client: AsterDex 客户端
            hedge_api_url: 对冲计算 API 地址
            rebalance_threshold: 调仓阈值 (2%)
            min_order_sizes: 最小下单量
            license_key: License Key (用于调用 Hedge API)
        """
        self.client = asterdex_client
        self.hedge_api_url = hedge_api_url.rstrip("/")
        self.rebalance_threshold = rebalance_threshold
        self.min_order_sizes = min_order_sizes or {
            "SOL": 0.01,
            "ETH": 0.001,
            "BTC": 0.0001,
        }
        self.license_key = license_key or ""

        logger.info(f"仓位管理器初始化: hedge_api={hedge_api_url}")

    async def get_jlp_balance(self) -> Decimal:
        """
        获取 JLP 持仓数量 (从 AsterDex 余额)

        Returns:
            Decimal: JLP 数量
        """
        balances = await self.client.get_balance()

        for balance in balances:
            if balance.asset.upper() == self.JLP_ASSET_NAME:
                logger.info(f"JLP 余额: {balance.balance}")
                return balance.balance

        logger.warning(f"未找到 {self.JLP_ASSET_NAME} 余额")
        return Decimal("0")

    def _parse_targets(self, data: Any, jlp_amount: Decimal) -> HedgeApiResult:
        """
        解析并校验对冲 API 响应

        Raises:
            HedgeDataError: 缺币种、目标或价格不是正数、与 JLP 价值对不上
        """
        if not isinstance(data, dict) or not data.get("success"):
            error = (data.get("error") if isinstance(data, dict) else None) or {}
            raise HedgeDataError(f"Hedge API 错误: {error.get('message', '未知错误')}")

        def positive(value: Any, name: str) -> Decimal:
            try:
                number = Decimal(str(value))
            except ArithmeticError:
                number = Decimal("NaN")
            if not number.is_finite() or number <= 0:
                raise HedgeDataError(f"对冲 API 的{name}无效: {value}")
            return number

        hedge_data = data.get("data") or {}
        rows = hedge_data.get("hedge_positions") or {}
        positions = {}
        for symbol in self.SYMBOL_MAPPING:
            row = rows.get(symbol)
            if not row:
                raise HedgeDataError(f"对冲 API 没有返回 {symbol} 目标")
            amount = positive(row.get("amount"), f" {symbol} 目标数量")
            price = positive(row.get("price"), f" {symbol} 价格")
            positions[symbol] = TargetHedgePosition(
                symbol=symbol,
                amount=amount,
                value_usd=amount * price,
                price=price,
                weight=row.get("weight", 0),
            )

        jlp_price = positive((hedge_data.get("jlp_stats") or {}).get("virtual_price"), " JLP 价格")
        jlp_value = positive(hedge_data.get("input_jlp_value_usd"), " JLP 价值")
        expected = jlp_amount * jlp_price
        if abs(jlp_value - expected) > expected * Decimal("0.01"):
            raise HedgeDataError(f"对冲 API 的 JLP 价值 {jlp_value:.2f} 与数量乘价格 {expected:.2f} 对不上")
        total = sum(p.value_usd for p in positions.values())
        if total > jlp_value * self.MAX_TARGET_TO_JLP_VALUE:
            raise HedgeDataError(f"对冲目标总值 {total:.2f} 超过 JLP 价值 {jlp_value:.2f} 的合理范围")

        return HedgeApiResult(positions=positions, jlp_price=jlp_price, jlp_value_usd=jlp_value)

    async def get_target_positions(self, jlp_amount: Decimal) -> HedgeApiResult:
        """
        获取目标对冲仓位 (从 Hedge API，带重试机制)

        Args:
            jlp_amount: JLP 持仓数量

        Returns:
            HedgeApiResult: 包含目标仓位、JLP 价格等信息
        """
        if jlp_amount <= 0:
            logger.warning("JLP 数量为 0，无需对冲")
            return HedgeApiResult(
                positions={},
                jlp_price=Decimal("0"),
                jlp_value_usd=Decimal("0"),
            )

        url = f"{self.hedge_api_url}/api/v1/hedge-positions"
        last_error = None
        
        # 构建请求头（携带 License Key）
        headers = {"User-Agent": "JLP-Hedge-Trading/1.0"}
        if self.license_key:
            headers["X-License-Key"] = self.license_key

        for attempt in range(self.MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    response = await client.get(
                        url, 
                        params={"jlp_amount": float(jlp_amount)},
                        headers=headers,
                    )
                    response.raise_for_status()
                    result = self._parse_targets(response.json(), jlp_amount)

                targets = ", ".join(f"{s}={p.amount:.4f}" for s, p in result.positions.items())
                logger.info(f"目标对冲仓位: {targets}")
                return result

            except Exception as e:
                last_error = e
                logger.warning(
                    f"Hedge API 请求失败 (尝试 {attempt + 1}/{self.MAX_RETRIES}): {e}"
                )
                if attempt < self.MAX_RETRIES - 1:
                    await asyncio.sleep(self.RETRY_DELAY)

        # 所有重试都失败
        logger.error(f"Hedge API 请求失败，已重试 {self.MAX_RETRIES} 次: {last_error}")
        raise last_error

    async def get_current_positions(self) -> Dict[str, Position]:
        """
        获取当前对冲仓位 (从 AsterDex)

        Returns:
            Dict[str, Position]: 当前持仓 {symbol: position}

        Raises:
            AsterDexError: 接口没有返回全部对冲交易对 (缺行不能当成没有仓位)
        """
        positions = await self.client.get_positions(required_symbols=tuple(self.SYMBOL_MAPPING.values()))

        # 只保留我们关心的交易对的空单 (双向持仓下同一交易对可能同时有多单和空单)
        result = {}
        for pos in positions:
            # 从交易对名称提取 symbol (SOLUSDT -> SOL)
            for symbol, trading_pair in self.SYMBOL_MAPPING.items():
                if pos.symbol == trading_pair:
                    if _is_short(pos):
                        result[symbol] = pos
                    else:
                        logger.warning(
                            f"{trading_pair} 存在多头仓位 {pos.quantity} ({pos.position_side}), "
                            f"不计入对冲, 执行器不会处理, 请人工确认"
                        )
                    break

        logger.info(f"当前持仓: {list(result.keys())}")
        return result

    def calculate_deltas(
        self,
        target_positions: Dict[str, TargetHedgePosition],
        current_positions: Dict[str, Position],
    ) -> Dict[str, PositionDelta]:
        """
        计算仓位差异

        Args:
            target_positions: 目标仓位
            current_positions: 当前仓位

        Returns:
            Dict[str, PositionDelta]: 仓位差异
        """
        deltas = {}

        for symbol, target in target_positions.items():
            current_pos = current_positions.get(symbol)

            # 当前空头仓位 (取绝对值，因为空头是负数); 多头不算对冲
            current_amount = Decimal("0")
            if current_pos and _is_short(current_pos):
                current_amount = abs(current_pos.quantity)

            # 计算差异
            delta = target.amount - current_amount

            # 计算差异价值
            delta_value = delta * target.price

            deltas[symbol] = PositionDelta(
                symbol=symbol,
                target=target.amount,
                current=current_amount,
                delta=delta,
                delta_value_usd=delta_value,
            )

            logger.debug(
                f"{symbol}: 目标={target.amount:.6f}, "
                f"当前={current_amount:.6f}, 差异={delta:.6f}"
            )

        for symbol, pos in current_positions.items():
            if symbol not in target_positions and _is_short(pos):
                logger.warning(
                    f"{symbol} 有空单 {pos.quantity} 但对冲 API 未返回该币种目标, "
                    f"本轮不处理, 请人工确认"
                )

        return deltas

    def filter_significant_deltas(
        self,
        deltas: Dict[str, PositionDelta],
        target_positions: Dict[str, TargetHedgePosition],
    ) -> Dict[str, PositionDelta]:
        """
        过滤出需要调仓的差异 (超过阈值且超过最小下单量)

        Args:
            deltas: 所有差异
            target_positions: 目标仓位

        Returns:
            Dict[str, PositionDelta]: 需要调仓的差异
        """
        significant = {}

        for symbol, delta in deltas.items():
            target = target_positions.get(symbol)
            if not target:
                continue

            # 有 JLP 就不会有为 0 的目标, 出现即是数据异常, 不能据此平仓
            if target.amount <= 0:
                logger.error(f"{symbol}: 目标为 {target.amount}, 数据异常, 本轮不处理")
                continue

            # 计算偏差比例
            deviation_pct = abs(delta.delta) / target.amount

            # 检查是否超过阈值
            if deviation_pct < self.rebalance_threshold:
                logger.debug(f"{symbol}: 偏差 {deviation_pct:.2%} < {self.rebalance_threshold:.2%}，跳过")
                continue

            # 检查是否超过最小下单量
            min_size = Decimal(str(self.min_order_sizes.get(symbol, 0.001)))
            if abs(delta.delta) < min_size:
                logger.debug(f"{symbol}: 差异 {abs(delta.delta)} < 最小下单量 {min_size}，跳过")
                continue

            significant[symbol] = delta
            logger.info(
                f"{symbol}: 需要调仓 {delta.delta:+.6f} (偏差 {deviation_pct:.2%})"
            )

        return significant

    async def get_hedge_status(self) -> HedgeStatus:
        """
        获取完整的对冲状态

        Returns:
            HedgeStatus: 对冲状态
        """
        # 1. 获取 JLP 余额
        jlp_amount = await self.get_jlp_balance()

        # 2. 获取目标仓位（包含 JLP 价格）
        api_result = await self.get_target_positions(jlp_amount)
        target_positions = api_result.positions

        # 3. 获取当前仓位
        current_positions = await self.get_current_positions()

        # 4. 计算差异
        deltas = self.calculate_deltas(target_positions, current_positions)

        # 5. 计算汇总数据
        total_target_value = sum(
            pos.value_usd for pos in target_positions.values()
        )
        total_current_value = sum(
            abs(pos.quantity) * pos.mark_price
            for pos in current_positions.values()
        )

        # JLP 价格和价值直接从 API 获取
        jlp_price = api_result.jlp_price
        jlp_value = api_result.jlp_value_usd

        # 对冲比例
        hedge_ratio = 0.0
        if total_target_value > 0:
            hedge_ratio = float(total_current_value / total_target_value)

        return HedgeStatus(
            jlp_amount=jlp_amount,
            jlp_value_usd=jlp_value,
            jlp_price=jlp_price,
            target_positions=target_positions,
            current_positions=current_positions,
            deltas=deltas,
            total_target_value=total_target_value,
            total_current_value=total_current_value,
            hedge_ratio=hedge_ratio,
        )

    async def get_rebalance_orders(self) -> List[PositionDelta]:
        """
        获取需要执行的调仓订单

        Returns:
            List[PositionDelta]: 需要调仓的列表
        """
        status = await self.get_hedge_status()

        # 过滤出需要调仓的
        significant_deltas = self.filter_significant_deltas(
            status.deltas,
            status.target_positions,
        )

        return list(significant_deltas.values())
