"""
配置文件

支持多用户 JSON 配置 + 环境变量覆盖（Docker 友好）
"""

import os
import re
import json
import logging
from pathlib import Path
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

_EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def is_solana_address(value: str) -> bool:
    """base58 解码后正好 32 字节 (私钥是 64 字节, 不会被当成地址)"""
    if not 32 <= len(value) <= 44 or any(c not in _BASE58_ALPHABET for c in value):
        return False
    number = 0
    for char in value:
        number = number * 58 + _BASE58_ALPHABET.index(char)
    leading_zeros = len(value) - len(value.lstrip("1"))
    return leading_zeros + (number.bit_length() + 7) // 8 == 32


def get_env(key: str, default: Any = None, cast_type: type = str) -> Any:
    """从环境变量获取配置，支持类型转换"""
    value = os.environ.get(key)
    if value is None:
        return default
    if cast_type == bool:
        return value.lower() in ('true', '1', 'yes', 'on')
    if cast_type == int:
        return int(value)
    if cast_type == float:
        return float(value)
    return value

# 配置文件路径
CONFIG_DIR = Path(__file__).parent
DATA_DIR = Path(__file__).parent.parent / "data"


def get_accounts_file() -> Path:
    """
    获取配置文件路径
    
    优先级:
    1. 环境变量 ACCOUNTS_FILE
    2. data/accounts.json (Docker 挂载)
    3. config/accounts.json (本地开发)
    """
    # 环境变量指定
    env_path = os.environ.get("ACCOUNTS_FILE")
    if env_path:
        return Path(env_path)
    
    # Docker 挂载路径
    data_config = DATA_DIR / "accounts.json"
    if data_config.exists():
        return data_config
    
    # 本地开发路径
    return CONFIG_DIR / "accounts.json"


# 延迟计算，在实际使用时才确定路径
ACCOUNTS_FILE = None  # 由 load_config 动态确定


@dataclass
class MakerOrderSettings:
    """Maker 订单配置"""
    enabled: bool = True                  # 是否启用 Maker 模式
    order_timeout: float = 5.0            # 挂单落后于最优价多久后重挂 (秒)
    total_timeout: float = 600            # 总超时 (秒)
    check_interval_ms: int = 1000         # 查询挂单和盘口的间隔 (毫秒)
    price_tolerance: float = 0.0002       # 落后最优价超过此比例立即重挂 (0.02%)
    max_iterations: int = 120             # 连续多少次重挂都没有成交就停止
    # 拆单配置
    split_order_enabled: bool = True      # 是否启用拆单
    split_order_threshold: float = 1500.0  # 拆单阈值 (USD)
    split_order_min_value: float = 300.0   # 单笔最小金额 (USD)
    split_order_max_value: float = 800.0   # 单笔最大金额 (USD)


@dataclass
class TradingConfig:
    """交易配置"""
    leverage: int = 1
    slippage: float = 0.001
    min_order_size: Dict[str, float] = field(default_factory=lambda: {
        "SOL": 0.01,
        "ETH": 0.001,
        "BTC": 0.0001
    })
    maker_order: MakerOrderSettings = field(default_factory=MakerOrderSettings)


@dataclass
class AsterDexConfig:
    """
    AsterDex 账户配置

    chain 表示签名方式, 不是主钱包所在的链: V3 一律用 EVM 格式的 API 钱包签名 (chain=evm),
    主钱包 user_address 可以是 EVM 地址, 也可以是 Solana 地址。
    """
    user_address: str
    # EVM 模式
    signer_address: Optional[str] = None
    private_key: Optional[str] = None
    # Solana/HMAC 模式
    api_key: Optional[str] = None
    api_secret: Optional[str] = None
    # 链类型
    chain: str = "evm"

    def validate_for_deployment(self, account_name: str) -> None:
        """
        新版执行器只接受 AsterDex V3 账户 (EVM 格式 API 钱包签名)。
        Solana/HMAC (V1) 代码路径保留但不再允许新部署; 错误信息不包含私钥, 也不回显填错的值。
        """
        prefix = f"账户 {account_name}"
        if (self.chain or "").lower() != "evm":
            raise ValueError(
                f"{prefix}: 新版执行器只支持 chain=evm (AsterDex V3)，收到 chain={self.chain}。"
                f"Solana 主钱包也填 chain=evm，并在 AsterDex 创建 API 钱包；或把该账户设为 enabled=false"
            )
        user_address = self.user_address or ""
        if not (_EVM_ADDRESS.match(user_address) or is_solana_address(user_address)):
            raise ValueError(
                f"{prefix}: user_address 必须是主钱包地址: 0x 开头的 40 位十六进制 EVM 地址，或 Solana 地址"
            )
        if not _EVM_ADDRESS.match(self.signer_address or ""):
            raise ValueError(
                f"{prefix}: signer_address 必须是 0x 开头的 40 位十六进制 API 钱包地址 (Solana 主钱包也一样)"
            )
        if not self.private_key:
            raise ValueError(f"{prefix}: 缺少 private_key (API 钱包私钥，只写在服务器上)")

    def is_hmac_mode(self) -> bool:
        """是否使用 HMAC 签名模式"""
        # 与 AsterDexSigner 一致: evm 一律 EIP-712, 即使残留了 api_key
        return self.chain.lower() == "solana" or (
            self.chain.lower() != "evm" and bool(self.api_key and self.api_secret)
        )


@dataclass
class AccountConfig:
    """单个账户配置"""
    name: str
    enabled: bool
    asterdex: AsterDexConfig
    trading: TradingConfig

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AccountConfig":
        trading_data = data.get("trading", {})
        maker_order_data = trading_data.pop("maker_order", {}) if "maker_order" in trading_data else {}

        # 解析 maker_order 配置
        maker_order = MakerOrderSettings(**maker_order_data) if maker_order_data else MakerOrderSettings()

        # 构建 TradingConfig
        trading = TradingConfig(
            leverage=trading_data.get("leverage", 1),
            slippage=trading_data.get("slippage", 0.001),
            min_order_size=trading_data.get("min_order_size", {"SOL": 0.01, "ETH": 0.001, "BTC": 0.0001}),
            maker_order=maker_order,
        )

        account = cls(
            name=data.get("name", "未命名"),
            enabled=data.get("enabled", True),
            asterdex=AsterDexConfig(**data.get("asterdex", {})),
            trading=trading,
        )
        # 只校验启用的账户: 禁用的旧格式账户可以留在文件里, 不影响启动
        if account.enabled:
            account.asterdex.validate_for_deployment(account.name)
        return account


@dataclass
class GlobalConfig:
    """全局配置"""
    hedge_api_url: str = "https://api.jlp.finance"  # 对冲计算 API
    asterdex_base_url: str = "https://fapi.asterdex.com"
    asterdex_ws_url: str = "wss://fstream.asterdex.com"
    rebalance_interval: int = 600  # 调仓检查间隔（秒）
    rebalance_threshold: float = 0.02  # 调仓阈值（2%）
    max_funding_rate: float = 0.001  # 最大资金费率
    min_margin_ratio: float = 0.1  # 最低保证金率
    max_daily_loss: float = 0.02  # 最大日亏损
    log_level: str = "INFO"


@dataclass
class CloudConfig:
    """云端配置"""
    enabled: bool = False  # 是否启用云端功能
    api_url: str = "https://jlp.finance"  # SaaS 平台 URL
    license_key: str = ""  # License Key
    report_interval: int = 300  # 数据上报间隔（秒）
    sync_interval: int = 300  # 配置同步间隔（秒）
    timeout: float = 30.0  # API 超时时间


@dataclass
class AppConfig:
    """应用总配置"""
    accounts: List[AccountConfig]
    global_config: GlobalConfig
    cloud: CloudConfig = field(default_factory=CloudConfig)

    def get_enabled_accounts(self) -> List[AccountConfig]:
        """获取启用的账户列表"""
        return [acc for acc in self.accounts if acc.enabled]

    def get_account_by_name(self, name: str) -> Optional[AccountConfig]:
        """根据名称获取账户"""
        for acc in self.accounts:
            if acc.name == name:
                return acc
        return None


def load_config(config_file: Path = None) -> AppConfig:
    """
    加载配置文件

    Args:
        config_file: 配置文件路径

    Returns:
        AppConfig: 应用配置
    """
    # 动态确定配置文件路径
    if config_file is None:
        config_file = get_accounts_file()
    
    if not config_file.exists():
        raise FileNotFoundError(f"配置文件不存在: {config_file}")

    with open(config_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    accounts = [
        AccountConfig.from_dict(acc_data)
        for acc_data in data.get("accounts", [])
    ]

    global_config = GlobalConfig(**data.get("global", {}))

    # 对冲 API 地址: 非空环境变量覆盖配置文件 (compose 默认传空串, 不覆盖)
    hedge_api_url = (os.environ.get("HEDGE_API_URL") or "").strip()
    if hedge_api_url:
        global_config.hedge_api_url = hedge_api_url
    global_config.hedge_api_url = global_config.hedge_api_url.rstrip("/")
    
    # 加载云端配置（支持环境变量覆盖，Docker 友好）
    cloud_data = data.get("cloud", {})
    cloud = CloudConfig(
        enabled=get_env("CLOUD_ENABLED", cloud_data.get("enabled", False), bool),
        api_url=get_env("CLOUD_API_URL", cloud_data.get("api_url", "https://jlp.finance")),
        license_key=get_env("LICENSE_KEY", cloud_data.get("license_key", "")),
        report_interval=get_env("REPORT_INTERVAL", cloud_data.get("report_interval", 300), int),
        sync_interval=get_env("SYNC_INTERVAL", cloud_data.get("sync_interval", 300), int),
        timeout=get_env("CLOUD_TIMEOUT", cloud_data.get("timeout", 30.0), float),
    )
    
    # 如果有 LICENSE_KEY 环境变量，自动启用云端
    if os.environ.get("LICENSE_KEY") and not cloud.enabled:
        cloud.enabled = True
        logger.info("检测到 LICENSE_KEY 环境变量，自动启用云端功能")

    # 环境变量覆盖拆单配置（Docker 友好）
    split_enabled = os.environ.get("SPLIT_ORDER_ENABLED")
    split_threshold = os.environ.get("SPLIT_ORDER_THRESHOLD")
    split_min = os.environ.get("SPLIT_ORDER_MIN_VALUE")
    split_max = os.environ.get("SPLIT_ORDER_MAX_VALUE")
    
    if any([split_enabled, split_threshold, split_min, split_max]):
        for acc in accounts:
            if split_enabled is not None:
                acc.trading.maker_order.split_order_enabled = split_enabled.lower() in ('true', '1', 'yes')
            if split_threshold is not None:
                acc.trading.maker_order.split_order_threshold = float(split_threshold)
            if split_min is not None:
                acc.trading.maker_order.split_order_min_value = float(split_min)
            if split_max is not None:
                acc.trading.maker_order.split_order_max_value = float(split_max)
        logger.info(f"拆单配置已覆盖: enabled={split_enabled}, threshold={split_threshold}, min={split_min}, max={split_max}")

    # 环境变量覆盖最小下单数量（Docker 友好）
    min_sol = os.environ.get("MIN_ORDER_SIZE_SOL")
    min_eth = os.environ.get("MIN_ORDER_SIZE_ETH")
    min_btc = os.environ.get("MIN_ORDER_SIZE_BTC")
    
    if any([min_sol, min_eth, min_btc]):
        for acc in accounts:
            if min_sol is not None:
                acc.trading.min_order_size["SOL"] = float(min_sol)
            if min_eth is not None:
                acc.trading.min_order_size["ETH"] = float(min_eth)
            if min_btc is not None:
                acc.trading.min_order_size["BTC"] = float(min_btc)
        logger.info(f"最小下单数量已覆盖: SOL={min_sol}, ETH={min_eth}, BTC={min_btc}")

    logger.info(f"配置文件: {config_file}")
    logger.info(f"加载配置: {len(accounts)} 个账户")
    if cloud.enabled:
        logger.info(f"云端功能已启用: {cloud.api_url}")
        # 安全日志：只显示 License Key 前几位
        if cloud.license_key:
            masked_key = cloud.license_key[:8] + "..." if len(cloud.license_key) > 8 else "***"
            logger.info(f"License Key: {masked_key}")

    return AppConfig(
        accounts=accounts,
        global_config=global_config,
        cloud=cloud,
    )


def save_config(config: AppConfig, config_file: Path = None):
    """保存配置到文件"""
    if config_file is None:
        config_file = get_accounts_file()
    
    data = {
        "accounts": [
            {
                "name": acc.name,
                "enabled": acc.enabled,
                "asterdex": {
                    "user_address": acc.asterdex.user_address,
                    "signer_address": acc.asterdex.signer_address,
                    "private_key": acc.asterdex.private_key,
                },
                "trading": {
                    "leverage": acc.trading.leverage,
                    "slippage": acc.trading.slippage,
                    "min_order_size": acc.trading.min_order_size,
                },
            }
            for acc in config.accounts
        ],
        "global": {
            "hedge_api_url": config.global_config.hedge_api_url,
            "rebalance_interval": config.global_config.rebalance_interval,
            "rebalance_threshold": config.global_config.rebalance_threshold,
            "max_funding_rate": config.global_config.max_funding_rate,
            "min_margin_ratio": config.global_config.min_margin_ratio,
            "max_daily_loss": config.global_config.max_daily_loss,
        },
    }

    with open(config_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# 全局配置实例 (延迟加载)
_config: Optional[AppConfig] = None


def get_config() -> AppConfig:
    """获取全局配置实例"""
    global _config
    if _config is None:
        _config = load_config()
    return _config
