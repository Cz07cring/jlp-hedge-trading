"""
Delta-Neutral 对冲策略

核心逻辑:
1. 撤销上一轮残留的挂单
2. 获取 JLP 余额, 计算目标对冲仓位, 对比当前仓位
3. 大幅变动先确认 (防止异常读数造成平仓再开回)
4. 执行调仓
5. 风险监控
6. 数据上报（云端模式）
"""

import logging
import asyncio
from typing import Any, Dict, Iterable, List, Optional, TYPE_CHECKING
from datetime import datetime
from decimal import Decimal

from clients.asterdex_client import AsterDexClient
from services.position_manager import HedgeStatus, LargeChangeGuard, PositionDelta, PositionManager
from services.order_executor import ExecutionResult, ExecutionStatus, OrderExecutor
from services.maker_order_config import MakerOrderConfig
from services.maker_order_executor import cancel_own_open_orders
from services.risk_monitor import RiskMonitor, AlertLevel
from config.settings import AccountConfig, GlobalConfig, MakerOrderSettings
from config.strategy_settings import StrategySettings

# 类型提示，避免循环导入
if TYPE_CHECKING:
    from cloud.client import CloudClient
    from cloud.data_reporter import DataReporter
    from services.run_status import RunStatus

logger = logging.getLogger(__name__)

HEDGE_PAIRS = ["SOLUSDT", "ETHUSDT", "BTCUSDT"]

# 等待大幅变动确认, 或上一轮没有做完时, 多少秒后复查
RECHECK_DELAY = 60

# 交易所订单状态 -> SaaS 订单状态
REPORTED_ORDER_STATUS = {
    "NEW": "pending",
    "PARTIALLY_FILLED": "partial",
    "FILLED": "filled",
    "CANCELED": "canceled",
    "EXPIRED": "canceled",
    "EXPIRED_IN_MATCH": "canceled",
}


class DeltaNeutralStrategy:
    """Delta-Neutral 对冲策略"""

    def __init__(
        self,
        account_config: AccountConfig,
        global_config: GlobalConfig,
        cloud_client: Optional["CloudClient"] = None,
        data_reporter: Optional["DataReporter"] = None,
        license_manager=None,
        run_status: Optional["RunStatus"] = None,
    ):
        """
        初始化策略

        Args:
            account_config: 账户配置
            global_config: 全局配置
            cloud_client: 云端客户端（可选）
            data_reporter: 数据上报器（可选）
            run_status: 运行状态文件（可选），供更新程序判断能否切换版本
        """
        self.account_name = account_config.name
        self.account_config = account_config
        self.global_config = global_config
        
        # 云端组件
        self.cloud_client = cloud_client
        self.data_reporter = data_reporter
        self.license_manager = license_manager
        self.run_status = run_status

        # 当前生效的策略参数; 平台上改过的字段由 set_platform_overrides 传入, 每轮开始前采用
        self.settings = StrategySettings.build(account_config.trading, global_config, {})
        self._overrides: Dict[str, Any] = {}
        self._next_overrides: Dict[str, Any] = {}
        self._leverage_todo: List[str] = []  # 还没有设置成功的交易对

        # 初始化 AsterDex 客户端 (支持 EVM 和 Solana 两种模式)
        asterdex_cfg = account_config.asterdex
        self.client = AsterDexClient(
            user_address=asterdex_cfg.user_address,
            signer_address=asterdex_cfg.signer_address,
            private_key=asterdex_cfg.private_key,
            api_key=asterdex_cfg.api_key,
            api_secret=asterdex_cfg.api_secret,
            chain=asterdex_cfg.chain,
            base_url=global_config.asterdex_base_url,
        )

        # 初始化仓位管理器
        # 从 cloud_client 获取 license_key 用于调用 Hedge API
        license_key = cloud_client.config.license_key if cloud_client else ""
        self.position_manager = PositionManager(
            asterdex_client=self.client,
            hedge_api_url=global_config.hedge_api_url,
            rebalance_threshold=self.settings.rebalance_threshold,
            min_order_sizes=self.settings.min_order_size,
            license_key=license_key,
        )

        # 初始化订单执行器
        self.order_executor = self._build_order_executor(self.settings.maker_order)

        # 初始化风险监控
        license_key = cloud_client.config.license_key if cloud_client else None
        self.risk_monitor = RiskMonitor(
            asterdex_client=self.client,
            hedge_api_url=global_config.hedge_api_url,
            license_key=license_key,
            max_funding_rate=global_config.max_funding_rate,
            min_margin_ratio=global_config.min_margin_ratio,
            max_daily_loss=global_config.max_daily_loss,
        )

        # 运行状态
        self.is_running = False
        self.last_rebalance_time: Optional[datetime] = None
        self.rebalance_count = 0
        self.change_guard = LargeChangeGuard()
        self._recheck_soon = False
        # 同一次异常只告警一次, 恢复后重置
        self._hold_alerted = False
        self._jlp_missing_alerted = False

        logger.info(f"策略初始化完成: {self.account_name}")

    def _build_order_executor(self, maker_settings: MakerOrderSettings) -> OrderExecutor:
        """按配置创建 Maker 或市价单执行器"""
        if not maker_settings.enabled:
            logger.info(f"[{self.account_name}] 使用市价单模式")
            return OrderExecutor(
                asterdex_client=self.client,
                slippage=self.account_config.trading.slippage,
                use_market_order=True,
            )
        maker_config = MakerOrderConfig(
            order_timeout=maker_settings.order_timeout,
            total_timeout=maker_settings.total_timeout,
            check_interval_ms=maker_settings.check_interval_ms,
            price_tolerance=maker_settings.price_tolerance,
            max_iterations=maker_settings.max_iterations,
            # 拆单配置
            split_order_enabled=maker_settings.split_order_enabled,
            split_order_threshold=maker_settings.split_order_threshold,
            split_order_min_value=maker_settings.split_order_min_value,
            split_order_max_value=maker_settings.split_order_max_value,
        )
        logger.info(f"[{self.account_name}] 使用 Maker 挂单模式 (拆单: {maker_config.split_order_enabled})")
        return OrderExecutor(
            asterdex_client=self.client,
            use_maker_order=True,
            maker_config=maker_config,
        )

    def set_platform_overrides(self, overrides: Dict[str, Any]) -> None:
        """记下用户在平台上改过的参数, 下一轮开始前生效, 不打断进行中的调仓"""
        self._next_overrides = overrides

    def _refresh_settings(self) -> None:
        """采用最近一次收到的平台参数"""
        if self._next_overrides == self._overrides:
            return
        self._overrides = self._next_overrides
        old = self.settings
        new = StrategySettings.build(self.account_config.trading, self.global_config, self._overrides)
        self.settings = new
        self.position_manager.rebalance_threshold = new.rebalance_threshold
        self.position_manager.min_order_sizes = new.min_order_size
        if new.maker_order != old.maker_order:
            self.order_executor = self._build_order_executor(new.maker_order)
        if new.leverage != old.leverage:
            self._leverage_todo = list(HEDGE_PAIRS)

        changes = ", ".join(f"{name}={value}" for name, value in self._overrides.items())
        logger.info(f"[{self.account_name}] 采用平台策略参数: {changes or '无, 全部使用本地配置'}")

    async def _set_leverage(self) -> None:
        """设置杠杆; 失败的交易对留到下一轮重试"""
        leverage = self.settings.leverage
        for symbol in list(self._leverage_todo):
            try:
                await self.client.set_leverage(symbol, leverage)
                self._leverage_todo.remove(symbol)
                logger.info(f"设置 {symbol} 杠杆为 {leverage}x")
            except Exception as e:
                logger.warning(f"设置 {symbol} 杠杆失败, 下一轮重试: {e}")

    async def initialize(self):
        """策略初始化 (设置杠杆等)"""
        logger.info(f"[{self.account_name}] 初始化策略...")

        self._refresh_settings()
        self._leverage_todo = list(HEDGE_PAIRS)
        await self._set_leverage()

        # 撤销上次运行遗留的挂单 (崩溃/强杀后可能残留 GTX 单)
        await self.cancel_own_orders()

        # 获取初始 JLP 余额
        jlp_amount = await self.position_manager.get_jlp_balance()
        logger.info(f"JLP 余额: {jlp_amount}")
        
        # 上报启动状态到云端
        if self.data_reporter:
            self.data_reporter.add_alert(
                alert_type="startup",
                level="info",
                title=f"策略启动 - {self.account_name}",
                message=f"JLP 余额: {jlp_amount:.4f}",
            )
            
            # 获取 JLP 价格和真正的账户净值用于初始上报
            if jlp_amount > 0:
                try:
                    api_result = await self.position_manager.get_target_positions(jlp_amount)
                    logger.info(f"Hedge API 返回: JLP价格=${api_result.jlp_price:.4f}, JLP价值=${api_result.jlp_value_usd:.2f}")
                    # 获取真正的账户净值（JLP价值 + USDT余额 + 空单未实现盈亏）
                    total_equity = await self.risk_monitor.get_account_equity()
                    if total_equity > 0:
                        unrealized_pnl = float(total_equity) - float(api_result.jlp_value_usd)
                        
                        self.data_reporter.update_equity(
                            jlp_amount=float(jlp_amount),
                            jlp_price=float(api_result.jlp_price),
                            jlp_value_usd=float(api_result.jlp_value_usd),
                            total_equity_usd=float(total_equity),  # 真正的总净值
                            unrealized_pnl=unrealized_pnl,
                            margin_ratio=0,
                            hedge_ratio=0,
                            positions={},
                        )
                        logger.info(f"初始净值数据已设置: JLP=${api_result.jlp_value_usd:.2f}, 总净值=${total_equity:.2f}")
                    else:
                        logger.warning("账户净值未取到，跳过初始上报")
                except Exception as e:
                    logger.warning(f"获取初始价格失败: {e}")
            else:
                logger.warning(f"JLP 余额为 0，跳过初始上报")
        else:
            logger.warning(f"data_reporter 未初始化，跳过初始上报")

    async def run_once(self) -> bool:
        """
        执行一次调仓检查

        Returns:
            bool: 是否执行成功
        """
        logger.info(f"[{self.account_name}] 开始调仓检查...")
        self._recheck_soon = False
        if self.run_status:
            self.run_status.round_started(self.account_name)

        try:
            # 上一轮已经结束, 此时换参数不会影响进行中的挂单
            self._refresh_settings()
            await self._set_leverage()

            # 1. 先撤干净自己的挂单再读持仓: 残留挂单随时可能成交, 会让这一轮重复下单
            await cancel_own_open_orders(self.client, HEDGE_PAIRS, strict=True)
            status = await self.position_manager.get_hedge_status()
            if self.run_status:
                self.run_status.positions_read(self.account_name)

            if status.jlp_amount <= 0:
                self._handle_missing_jlp(status)
                return True
            self._jlp_missing_alerted = False

            logger.info(
                f"JLP: {status.jlp_amount:.4f} (${status.jlp_value_usd:.2f}), "
                f"对冲比例: {status.hedge_ratio:.2%}"
            )

            # 2. 过滤需要调仓的差异
            planned = self.position_manager.filter_significant_deltas(
                status.deltas,
                status.target_positions,
            )

            # License 运行中失效: 只允许减仓, 不再开新仓
            planned = self._apply_license_gate(planned)

            # 3. 执行调仓
            shorts = {symbol: delta.current for symbol, delta in status.deltas.items()}
            held = self._hold_large_changes(planned, status)
            if held:
                self._recheck_soon = True
            elif planned:
                logger.info(f"需要调仓 {len(planned)} 个品种")
                deltas = list(planned.values())
                results = await self.order_executor.execute_all(deltas)
                for delta, result in zip(deltas, results):
                    shorts[delta.symbol] = self._short_after(delta, result)
                self.rebalance_count += 1
                self._recheck_soon = any(r.status == ExecutionStatus.PARTIAL for r in results)
                self._report_executions(deltas, results)
            else:
                logger.info("仓位偏差在阈值内，无需调仓")

            # 4. 风险检查 (用成交后的仓位; 等待确认期间目标本身存疑, 不报仓位偏差)
            hedged_value = sum(shorts[s] * target.price for s, target in status.target_positions.items())
            hedge_ratio = float(hedged_value / status.total_target_value)
            risk_metrics = await self.risk_monitor.check_all(0.0 if held else abs(1 - hedge_ratio))

            # 处理告警（上报到云端）
            if risk_metrics.alerts:
                for alert in risk_metrics.alerts:
                    logger.warning(f"风险告警: [{alert.level.value}] {alert.alert_type.value} - {alert.message}")
                    
                    # 上报告警到云端
                    if self.data_reporter:
                        self.data_reporter.add_alert(
                            alert_type=alert.alert_type.value,
                            level=alert.level.value,
                            title=f"风险告警 - {self.account_name}",
                            message=alert.message,
                        )
                    
                    # 严重告警：考虑紧急平仓
                    if alert.level == AlertLevel.CRITICAL and alert.alert_type.value == "margin_low":
                        logger.critical("保证金率过低，建议人工介入！")

            self.last_rebalance_time = datetime.now()
            
            # 上报净值数据到云端
            if self.data_reporter:
                # 获取真正的账户净值（JLP价值 + USDT余额 + 空单未实现盈亏）
                total_equity = await self.risk_monitor.get_account_equity()
                if total_equity <= 0:
                    logger.warning("账户净值未取到，本轮不上报净值")
                    return True
                # 计算未实现盈亏 = 总净值 - JLP价值
                unrealized_pnl = float(total_equity) - float(status.jlp_value_usd)
                
                self.data_reporter.update_equity(
                    jlp_amount=float(status.jlp_amount),
                    jlp_price=float(status.jlp_price),
                    jlp_value_usd=float(status.jlp_value_usd),
                    total_equity_usd=float(total_equity),  # 真正的总净值
                    unrealized_pnl=unrealized_pnl,  # 空单盈亏 + USDT余额
                    margin_ratio=float(risk_metrics.margin_ratio),
                    hedge_ratio=hedge_ratio,
                    positions={
                        symbol: {
                            "target": float(target.amount),
                            "current": float(shorts[symbol]),
                            "delta": float(target.amount - shorts[symbol]),
                        }
                        for symbol, target in status.target_positions.items()
                    },
                )
            
            return True

        except Exception as e:
            logger.exception(f"[{self.account_name}] 调仓失败: {e}")
            
            # 上报告警到云端
            if self.data_reporter:
                self.data_reporter.add_alert(
                    alert_type="execution_failed",
                    level="critical",
                    title=f"调仓执行失败 - {self.account_name}",
                    message=str(e),
                )
            
            return False

        finally:
            if self.run_status:
                self.run_status.round_finished(self.account_name)

    async def run_loop(self):
        """运行主循环"""
        self.is_running = True

        logger.info(f"[{self.account_name}] 开始主循环，间隔 {self.settings.rebalance_interval} 秒")

        while self.is_running:
            try:
                await self.run_once()
            except Exception as e:
                logger.exception(f"[{self.account_name}] 循环执行异常: {e}")

            # 等待下一次
            interval = self.settings.rebalance_interval
            await asyncio.sleep(min(RECHECK_DELAY, interval) if self._recheck_soon else interval)

    def _handle_missing_jlp(self, status: HedgeStatus) -> None:
        """JLP 余额为 0: 不动仓位 (可能只是读数异常); 还有空单时告警一次, 由人判断"""
        logger.warning("JLP 余额为 0，跳过调仓")
        if not status.current_positions or self._jlp_missing_alerted:
            return
        self._jlp_missing_alerted = True
        shorts = ", ".join(f"{s} {abs(p.quantity)}" for s, p in status.current_positions.items())
        message = f"JLP 余额为 0, 但仍有空单: {shorts}。执行器不会自动平仓, 请确认 JLP 是否已转出, 并自行处理空单"
        logger.error(f"[{self.account_name}] {message}")
        if self.data_reporter:
            self.data_reporter.add_alert(
                alert_type="jlp_missing",
                level="critical",
                title=f"JLP 余额为 0 - {self.account_name}",
                message=message,
            )

    def _hold_large_changes(self, planned: Dict[str, PositionDelta], status: HedgeStatus) -> bool:
        """
        大幅变动确认期间返回 True, 本轮不交易。已有仓位时告警一次; 首次开仓属于正常流程, 只写日志
        """
        guard = self.change_guard
        pending = guard.pending(planned, status.target_positions)
        if not pending:
            if guard.readings == 0:
                self._hold_alerted = False
            return False

        changes = ", ".join(f"{s} {planned[s].current} -> {planned[s].target:.4f}" for s in pending)
        logger.warning(
            f"[{self.account_name}] 仓位变动超过 {guard.MAX_CHANGE:.0%}, 等待确认 "
            f"({guard.readings}/{guard.CONFIRMATIONS}): {changes}"
        )
        if self.data_reporter and not self._hold_alerted and status.current_positions:
            self._hold_alerted = True
            self.data_reporter.add_alert(
                alert_type="rebalance_hold",
                level="warning",
                title=f"大幅调仓等待确认 - {self.account_name}",
                message=(
                    f"对冲空单需要大幅变动: {changes}。连续 {guard.CONFIRMATIONS} 次读数一致后自动执行, "
                    f"期间仓位保持不变"
                ),
            )
        return True

    @staticmethod
    def _short_after(delta: PositionDelta, result: ExecutionResult) -> Decimal:
        """按实际成交量推算执行后的空单"""
        return delta.current + (result.filled_quantity if delta.delta > 0 else -result.filled_quantity)

    def _report_executions(self, deltas: Iterable[PositionDelta], results: List[ExecutionResult]) -> None:
        """
        上报调仓记录和逐张订单。加空是 sell, 减空是 buy。
        SaaS 每收到一条调仓记录就发一次通知, 所以没有成交也没有失败的不报
        """
        if not self.data_reporter:
            return
        for delta, result in zip(deltas, results):
            failed = result.status == ExecutionStatus.FAILED
            if result.filled_quantity > 0 or failed:
                self.data_reporter.add_rebalance(
                    symbol=f"{delta.symbol}USDT",
                    side="sell" if delta.delta > 0 else "buy",
                    amount=float(result.target_quantity if failed else result.filled_quantity),
                    price=float(result.average_price) if result.average_price else None,
                    status=result.status.value,
                    before_position=float(delta.current),
                    after_position=float(self._short_after(delta, result)),
                    reason=f"rebalance: {result.error}" if result.error else "rebalance",
                )
            for order in result.order_results:
                if not order.success or order.order_id == "SKIPPED":
                    continue
                self.data_reporter.add_order(
                    order_id=order.order_id,
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side.lower(),
                    order_type="maker" if self.order_executor.use_maker_order else "market",
                    amount=float(order.quantity),
                    price=float(order.price) if order.price else None,
                    filled_amount=float(order.filled_quantity),
                    avg_price=float(order.average_price) if order.average_price else None,
                    status=REPORTED_ORDER_STATUS.get(order.status, "failed"),
                )

    def _apply_license_gate(self, deltas: dict) -> dict:
        """
        License 失效 (服务端明确拒绝) 时停止开新仓 (加空), 只保留减仓;
        现有仓位不主动平掉, 避免裸露敞口。本地模式 (无 license_manager) 不受限。
        """
        lm = getattr(self, "license_manager", None)
        if lm is None or lm.is_valid:
            return deltas

        blocked = [s for s, d in deltas.items() if d.delta > 0]
        if blocked:
            message = (
                f"License 已失效, 停止开新仓: 跳过 {', '.join(blocked)} 加仓; 现有仓位保留。"
                f"请在 SaaS 平台续费或更换 License 后重启"
            )
            logger.warning(f"[{self.account_name}] {message}")
            if self.data_reporter:
                self.data_reporter.add_alert(
                    alert_type="license_invalid",
                    level="warning",
                    title=f"License 失效 - {self.account_name}",
                    message=message,
                )
        return {s: d for s, d in deltas.items() if d.delta <= 0}

    async def cancel_own_orders(self) -> int:
        """撤销本执行器在该账户上的挂单"""
        n = await cancel_own_open_orders(self.client, HEDGE_PAIRS)
        if n:
            logger.info(f"[{self.account_name}] 已撤销 {n} 笔本执行器挂单")
        return n

    def stop(self):
        """停止策略"""
        logger.info(f"[{self.account_name}] 停止策略...")
        self.is_running = False

    async def get_status(self) -> dict:
        """获取策略状态"""
        try:
            status = await self.position_manager.get_hedge_status()
            risk_metrics = await self.risk_monitor.check_all()

            return {
                "account_name": self.account_name,
                "is_running": self.is_running,
                "jlp_amount": float(status.jlp_amount),
                "jlp_value_usd": float(status.jlp_value_usd),
                "hedge_ratio": status.hedge_ratio,
                "target_positions": {
                    symbol: {
                        "amount": float(pos.amount),
                        "value_usd": float(pos.value_usd),
                    }
                    for symbol, pos in status.target_positions.items()
                },
                "current_positions": {
                    symbol: {
                        "amount": float(abs(pos.quantity)),
                        "unrealized_pnl": float(pos.unrealized_pnl),
                    }
                    for symbol, pos in status.current_positions.items()
                },
                "margin_ratio": risk_metrics.margin_ratio,
                "daily_pnl": float(risk_metrics.daily_pnl),
                "funding_rates": risk_metrics.funding_rates,
                "alerts": [
                    {
                        "type": alert.alert_type.value,
                        "level": alert.level.value,
                        "message": alert.message,
                    }
                    for alert in risk_metrics.alerts
                ],
                "last_rebalance": self.last_rebalance_time.isoformat() if self.last_rebalance_time else None,
                "rebalance_count": self.rebalance_count,
            }
        except Exception as e:
            logger.error(f"获取状态失败: {e}")
            return {
                "account_name": self.account_name,
                "error": str(e),
            }
