"""
一轮调仓实际使用的策略参数 = 本地配置 + 用户在平台上改过的字段

平台的 get-config 对没设置过的用户也返回一整套系统默认值, 而且和安装脚本写进本地的值不同
(调仓间隔 300 对 600, SOL 最小下单 1.0 对 8.0)。整套照搬会让这些账户调仓更频繁、单子更小, 多付手续费。
所以只采用和系统默认值不同的字段。SaaS 修改默认值时, 新默认值必须先加进 PLATFORM_FIELDS 再发布。
"""

import logging
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping

from config.settings import GlobalConfig, MakerOrderSettings, TradingConfig

logger = logging.getLogger(__name__)


def _number(low: float, high: float, whole: bool = False):
    def parse(value: Any):
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
        # NaN 的比较结果总是 False, 也会在这里被拒绝
        if not low <= number <= high or (whole and number != int(number)):
            raise ValueError
        return int(number) if whole else number

    return parse


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError
    return value


# 平台字段 -> (平台用过的系统默认值, 解析并校验范围)
PLATFORM_FIELDS = {
    "rebalanceThreshold": ((0.02,), _number(0.001, 0.5)),
    "rebalanceInterval": ((300,), _number(60, 3600, whole=True)),
    "leverage": ((1,), _number(1, 10, whole=True)),
    "useMakerOrder": ((True,), _flag),
    "orderTimeout": ((60,), _number(10, 300)),
    "splitOrderEnabled": ((True,), _flag),
    "splitOrderThreshold": ((1500,), _number(10, 1_000_000)),
    "splitOrderMinValue": ((300,), _number(10, 1_000_000)),
    "splitOrderMaxValue": ((800,), _number(10, 1_000_000)),
    "minOrderSizeSol": ((1.0, 8.0), _number(0.01, 10_000)),
    "minOrderSizeEth": ((0.1,), _number(0.001, 1_000)),
    "minOrderSizeBtc": ((0.01,), _number(0.001, 100)),
}

_MAKER_FIELDS = {
    "useMakerOrder": "enabled",
    "orderTimeout": "order_timeout",
    "splitOrderEnabled": "split_order_enabled",
    "splitOrderThreshold": "split_order_threshold",
    "splitOrderMinValue": "split_order_min_value",
    "splitOrderMaxValue": "split_order_max_value",
}
_MIN_SIZE_FIELDS = {"minOrderSizeSol": "SOL", "minOrderSizeEth": "ETH", "minOrderSizeBtc": "BTC"}


def parse_overrides(strategy: Mapping[str, Any]) -> Dict[str, Any]:
    """取出用户在平台上改过的字段; 无效字段单独忽略并告警"""
    overrides = {}
    for name, (defaults, parse) in PLATFORM_FIELDS.items():
        raw = strategy.get(name)
        if raw is None:
            continue
        try:
            value = parse(raw)
        except (TypeError, ValueError):
            logger.warning(f"平台策略参数 {name}={raw!r} 无效, 已忽略, 使用本地配置")
            continue
        if value not in defaults:
            overrides[name] = value
    return overrides


@dataclass(frozen=True)
class StrategySettings:
    """一轮调仓实际使用的参数"""
    rebalance_threshold: float
    rebalance_interval: int
    leverage: int
    min_order_size: Dict[str, float]
    maker_order: MakerOrderSettings

    @classmethod
    def build(
        cls, trading: TradingConfig, global_config: GlobalConfig, overrides: Mapping[str, Any]
    ) -> "StrategySettings":
        """在本地配置的副本上套用平台字段, 不修改本地配置"""
        local = trading.maker_order
        maker = replace(local, **{field: overrides[name] for name, field in _MAKER_FIELDS.items() if name in overrides})
        if maker.split_order_min_value > maker.split_order_max_value:
            logger.warning(
                f"拆单金额范围 {maker.split_order_min_value:g}-{maker.split_order_max_value:g} 无效, 使用本地配置"
            )
            maker = replace(
                maker,
                split_order_min_value=local.split_order_min_value,
                split_order_max_value=local.split_order_max_value,
            )
        return cls(
            rebalance_threshold=overrides.get("rebalanceThreshold", global_config.rebalance_threshold),
            rebalance_interval=overrides.get("rebalanceInterval", global_config.rebalance_interval),
            leverage=overrides.get("leverage", trading.leverage),
            min_order_size={
                **trading.min_order_size,
                **{symbol: overrides[name] for name, symbol in _MIN_SIZE_FIELDS.items() if name in overrides},
            },
            maker_order=maker,
        )
