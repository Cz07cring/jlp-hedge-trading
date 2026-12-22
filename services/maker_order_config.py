"""
Maker 订单配置
"""

from dataclasses import dataclass


@dataclass
class MakerOrderConfig:
    """Maker 订单执行器配置"""

    # 挂单落后于最优价多久后撤单重挂 (秒); 还在最优价就一直排队
    order_timeout: float = 5.0

    # 查询挂单和盘口的间隔 (毫秒)
    check_interval_ms: int = 1000

    # 落后最优价超过此比例立即撤单重挂
    price_tolerance: float = 0.0002  # 0.02%

    # 连续多少次重挂都没有成交就停止, 等待下一轮
    max_iterations: int = 120

    # 总超时时间 (秒)，超时后撤单并结束本次调仓，由下一轮继续
    total_timeout: float = 600  # 10分钟

    # 部分成交阈值，达到此比例视为成功
    partial_fill_threshold: float = 0.95  # 95%

    # 拆单配置
    split_order_enabled: bool = True           # 是否启用拆单
    split_order_threshold: float = 1500.0      # 拆单阈值 (USD)，超过此金额拆单
    split_order_min_value: float = 300.0       # 单笔最小金额 (USD)
    split_order_max_value: float = 800.0       # 单笔最大金额 (USD)
    split_order_random: bool = True            # 是否随机拆分金额
