"""
AsterDex 永续合约 API 客户端

实现账户查询、持仓查询、下单等功能
"""

import logging
import asyncio
from typing import Dict, List, Optional, Any, Iterable
from decimal import Decimal
from dataclasses import dataclass
from enum import Enum
import httpx

from utils.signer import AsterDexSigner

logger = logging.getLogger(__name__)


class OrderSide(Enum):
    """订单方向"""
    BUY = "BUY"
    SELL = "SELL"


class OrderType(Enum):
    """订单类型"""
    LIMIT = "LIMIT"
    MARKET = "MARKET"
    STOP = "STOP"
    STOP_MARKET = "STOP_MARKET"
    TAKE_PROFIT = "TAKE_PROFIT"
    TAKE_PROFIT_MARKET = "TAKE_PROFIT_MARKET"


class PositionSide(Enum):
    """持仓方向"""
    LONG = "LONG"
    SHORT = "SHORT"
    BOTH = "BOTH"


class TimeInForce(Enum):
    """有效期类型"""
    GTC = "GTC"  # Good Till Cancel
    IOC = "IOC"  # Immediate or Cancel
    FOK = "FOK"  # Fill or Kill
    GTX = "GTX"  # Good Till Crossing (Post Only)


@dataclass
class Balance:
    """账户余额"""
    asset: str
    balance: Decimal
    available_balance: Decimal
    cross_wallet_balance: Decimal
    cross_unrealized_pnl: Decimal


@dataclass
class Position:
    """持仓信息"""
    symbol: str
    position_side: str
    quantity: Decimal
    entry_price: Decimal
    mark_price: Decimal
    unrealized_pnl: Decimal
    leverage: int
    margin_type: str
    isolated_margin: Decimal


@dataclass
class OrderResult:
    """下单结果"""
    success: bool
    order_id: Optional[str] = None
    client_order_id: Optional[str] = None
    symbol: Optional[str] = None
    side: Optional[str] = None
    type: Optional[str] = None
    quantity: Optional[Decimal] = None
    price: Optional[Decimal] = None
    filled_quantity: Optional[Decimal] = None
    average_price: Optional[Decimal] = None
    status: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[int] = None
    # 请求可能已到达交易所: 必须按 client_order_id 查清楚, 不能直接重下
    outcome_unknown: bool = False


@dataclass
class FundingRate:
    """资金费率"""
    symbol: str
    funding_rate: Decimal
    funding_time: int
    mark_price: Decimal


# 2026-09-01 起 V3 账户/交易接口要求主钱包先完成入金, 未入金返回此错误码
DEPOSIT_REQUIRED_CODE = -5050

ORDER_NOT_FOUND_CODE = -2013  # 查询不存在的订单
MIN_NOTIONAL_CODE = -4164  # 开仓单金额低于交易所下限

# 交易所返回这些错误码时, 请求是否执行未知
_UNKNOWN_OUTCOME_CODES = (-1000, -1006, -1007)

# 建立连接阶段失败: 请求肯定没有到达交易所, 下单也可以安全重试
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError)


def _api_error_message(code: Any, msg: str) -> str:
    """把交易所错误转成可操作的提示; 其余错误保持原文"""
    if code == DEPOSIT_REQUIRED_CODE:
        return f"主钱包未完成入金 (code {DEPOSIT_REQUIRED_CODE}): {msg}。V3 交易接口要求先从主钱包入金"
    return msg


class AsterDexError(Exception):
    """AsterDex API 错误"""

    def __init__(self, message: str, code: Optional[int] = None):
        self.message = message
        self.code = code
        super().__init__(self.message)


class OrderOutcomeUnknown(AsterDexError):
    """下单请求已发出但没有拿到明确结果: 订单可能已经在交易所"""


class AsterDexClient:
    """AsterDex 永续合约 API 客户端 - 支持 EVM 和 Solana 两种模式"""

    def __init__(
        self,
        user_address: str,
        # EVM 模式参数
        signer_address: Optional[str] = None,
        private_key: Optional[str] = None,
        # Solana/HMAC 模式参数
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        # 通用参数
        chain: str = "evm",
        base_url: str = "https://fapi.asterdex.com",
        timeout: float = 10.0,
        max_retries: int = 3,
    ):
        """
        初始化客户端

        EVM 模式:
            user_address: 主钱包地址 (EOA)
            signer_address: API 钱包地址
            private_key: API 钱包私钥

        Solana/HMAC 模式:
            user_address: Solana 钱包地址
            api_key: API 密钥
            api_secret: API 秘密密钥
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.chain = chain.lower()

        # 根据链类型选择 API 版本: Solana 用 v1, EVM 用 v3
        self.api_version = "v1" if self.chain == "solana" else "v3"

        # 账户持仓模式 (True=双向, False=单向), 第一次 v3 下单前向交易所查询后缓存
        self._dual_side_position: Optional[bool] = None

        # 复用连接: 每次请求重新握手会让撤单重挂慢 3 倍左右
        self._http: Optional[httpx.AsyncClient] = None
        self._http_loop: Optional[asyncio.AbstractEventLoop] = None

        # 初始化签名器
        self.signer = AsterDexSigner(
            user_address=user_address,
            signer_address=signer_address,
            private_key=private_key,
            api_key=api_key,
            api_secret=api_secret,
            chain=chain,
        )

        logger.info(f"AsterDex 客户端初始化: base_url={base_url}, chain={chain}, api={self.api_version}, mode={self.signer.mode}")

    def _http_client(self) -> httpx.AsyncClient:
        """当前事件循环的共享 HTTP 客户端 (连接不能跨事件循环使用)"""
        loop = asyncio.get_running_loop()
        if self._http is None or self._http_loop is not loop:
            self._http = httpx.AsyncClient(timeout=self.timeout)
            self._http_loop = loop
        return self._http

    async def aclose(self):
        """关闭 HTTP 连接"""
        client, self._http = self._http, None
        if client is not None:
            await client.aclose()

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = True,
    ) -> Dict[str, Any]:
        """
        发送 HTTP 请求

        下单 (POST /order) 只在连接没有建立时重试。请求发出后超时、5xx 或应答无法解析时
        订单可能已经落单, 抛 OrderOutcomeUnknown 由调用方核对, 避免重复下单。

        Args:
            method: HTTP 方法 (GET, POST, DELETE)
            endpoint: API 端点
            params: 请求参数
            signed: 是否需要签名

        Returns:
            API 响应数据
        """
        url = f"{self.base_url}{endpoint}"
        request_params = params or {}

        # 获取签名器提供的请求头 (HMAC 模式需要 X-MBX-APIKEY)
        base_headers = self.signer.get_headers()
        places_order = method == "POST" and endpoint.endswith("/order")

        last_error: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            try:
                # 签名每次重试前重新生成 (v1 含毫秒 timestamp, v3 含 nonce)。
                raw_query: Optional[str] = None
                params = None
                if signed and getattr(self.signer, "mode", None) == "evm":
                    raw_query = self.signer.sign_query_string(request_params)
                else:
                    params = self.signer.sign_simple(request_params) if signed else dict(request_params)

                client = self._http_client()
                if raw_query is not None:
                    # v3 的签名覆盖原始查询串，必须原样发送，不能再经 params/data 二次编码
                    form_headers = {"Content-Type": "application/x-www-form-urlencoded"}
                    form_headers.update(base_headers)
                    if method == "GET":
                        response = await client.get(f"{url}?{raw_query}", headers=base_headers)
                    elif method == "POST":
                        response = await client.post(url, content=raw_query, headers=form_headers)
                    elif method == "DELETE":
                        response = await client.delete(f"{url}?{raw_query}", headers=base_headers)
                    else:
                        raise ValueError(f"不支持的 HTTP 方法: {method}")
                elif method == "GET":
                    response = await client.get(url, params=params, headers=base_headers)
                elif method == "POST":
                    # AsterDex 要求 POST 使用 form-urlencoded 格式
                    headers = {"Content-Type": "application/x-www-form-urlencoded"}
                    headers.update(base_headers)
                    response = await client.post(url, data=params, headers=headers)
                elif method == "DELETE":
                    response = await client.delete(url, params=params, headers=base_headers)
                else:
                    raise ValueError(f"不支持的 HTTP 方法: {method}")

                # 检查响应状态
                if response.status_code == 429:
                    raise AsterDexError("请求频率超限", code=429)
                elif response.status_code == 418:
                    raise AsterDexError("IP 被临时封禁", code=418)
                elif response.status_code >= 400:
                    # 非 JSON 错误页 (如网关 404 HTML) 不能让 json() 的 ValueError 漏到通用重试分支
                    try:
                        error_data = response.json() if response.text else {}
                    except ValueError:
                        error_type = OrderOutcomeUnknown if places_order and response.status_code >= 500 else AsterDexError
                        raise error_type(
                            f"HTTP {response.status_code} {method} {endpoint}: 非 JSON 响应",
                            code=response.status_code,
                        )
                    error_code = error_data.get("code", response.status_code)
                    message = _api_error_message(error_code, error_data.get("msg", f"HTTP {response.status_code}"))
                    if places_order and (response.status_code >= 500 or error_code in _UNKNOWN_OUTCOME_CODES):
                        raise OrderOutcomeUnknown(message, code=error_code)
                    raise AsterDexError(message, code=error_code)

                data = response.json()
                logger.debug(f"API 响应: {endpoint} -> {data}")
                return data

            except _NOT_SENT_ERRORS as e:
                last_error = AsterDexError(f"连接失败: {e}")
                logger.warning(f"连接失败 (尝试 {attempt}/{self.max_retries})")

            except httpx.TimeoutException:
                last_error = AsterDexError(f"请求超时 ({self.timeout}s)")
                logger.warning(f"请求超时 (尝试 {attempt}/{self.max_retries})")
                if places_order:
                    raise OrderOutcomeUnknown(last_error.message)

            except AsterDexError:
                raise

            except Exception as e:
                last_error = AsterDexError(f"未知错误: {e}")
                logger.error(f"未知错误 (尝试 {attempt}/{self.max_retries}): {e}")
                if places_order:
                    raise OrderOutcomeUnknown(last_error.message)

            # 重试等待
            if attempt < self.max_retries:
                wait_time = 2 ** (attempt - 1)
                await asyncio.sleep(wait_time)

        raise last_error or AsterDexError("请求失败")

    # ==================== 行情接口 (无需签名) ====================

    async def get_ticker_price(self, symbol: str) -> Dict[str, Any]:
        """
        获取最新价格

        Args:
            symbol: 交易对 (如 SOLUSDT)

        Returns:
            价格数据
        """
        return await self._request(
            "GET",
            f"/fapi/{self.api_version}/ticker/price",
            {"symbol": symbol},
            signed=False
        )

    async def get_mark_price(self, symbol: str) -> Dict[str, Any]:
        """
        获取标记价格

        Args:
            symbol: 交易对

        Returns:
            标记价格数据
        """
        return await self._request(
            "GET",
            f"/fapi/{self.api_version}/premiumIndex",
            {"symbol": symbol},
            signed=False
        )

    async def get_funding_rate(self, symbol: str) -> FundingRate:
        """
        获取资金费率

        Args:
            symbol: 交易对

        Returns:
            FundingRate: 资金费率信息
        """
        data = await self._request(
            "GET",
            f"/fapi/{self.api_version}/premiumIndex",
            {"symbol": symbol},
            signed=False
        )

        return FundingRate(
            symbol=data.get("symbol", symbol),
            funding_rate=Decimal(str(data.get("lastFundingRate", "0"))),
            funding_time=int(data.get("nextFundingTime", 0)),
            mark_price=Decimal(str(data.get("markPrice", "0")))
        )

    async def get_depth(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
        """
        获取深度数据

        Args:
            symbol: 交易对
            limit: 深度档位

        Returns:
            深度数据
        """
        return await self._request(
            "GET",
            f"/fapi/{self.api_version}/depth",
            {"symbol": symbol, "limit": limit},
            signed=False
        )

    async def get_book_ticker(self, symbol: str) -> Dict[str, Any]:
        """
        获取最优买卖价 (bidPrice / askPrice)
        """
        return await self._request(
            "GET",
            f"/fapi/{self.api_version}/ticker/bookTicker",
            {"symbol": symbol},
            signed=False
        )

    # ==================== 账户接口 ====================

    async def get_balance(self) -> List[Balance]:
        """
        获取账户余额

        Returns:
            List[Balance]: 余额列表
        """
        data = await self._request("GET", f"/fapi/{self.api_version}/balance", {})

        balances = []
        for item in data:
            # v1 和 v3 API 返回字段名不同
            balance = Decimal(str(item.get("balance", "0")))
            # v1: withdrawAvailable, v3: availableBalance
            available = Decimal(str(item.get("availableBalance") or item.get("withdrawAvailable", "0")))
            cross_wallet = Decimal(str(item.get("crossWalletBalance", "0")))
            cross_pnl = Decimal(str(item.get("crossUnPnl", "0")))

            balances.append(Balance(
                asset=item["asset"],
                balance=balance,
                available_balance=available,
                cross_wallet_balance=cross_wallet,
                cross_unrealized_pnl=cross_pnl
            ))

        return balances

    async def get_account(self) -> Dict[str, Any]:
        """
        获取账户信息

        Returns:
            账户详情
        """
        return await self._request("GET", f"/fapi/{self.api_version}/account", {})

    async def get_positions(
        self,
        symbol: Optional[str] = None,
        required_symbols: Iterable[str] = (),
    ) -> List[Position]:
        """
        获取持仓信息

        Args:
            symbol: 交易对 (可选，不传则返回所有持仓)
            required_symbols: 响应里必须出现的交易对。接口对没有持仓的交易对也返回一行 0,
                缺行说明数据不完整, 不能当成没有持仓

        Returns:
            List[Position]: 持仓列表

        Raises:
            AsterDexError: 请求失败, 或补查后仍缺少 required_symbols
        """
        params = {}
        if symbol:
            params["symbol"] = symbol

        data = await self._request("GET", f"/fapi/{self.api_version}/positionRisk", params)
        returned = {item["symbol"] for item in data}
        for missing in [s for s in required_symbols if s not in returned]:
            logger.warning(f"持仓接口没有返回 {missing}, 单独补查")
            rows = await self._request("GET", f"/fapi/{self.api_version}/positionRisk", {"symbol": missing})
            if not any(item["symbol"] == missing for item in rows):
                raise AsterDexError(f"持仓数据不完整: 接口没有返回 {missing}")
            data = data + rows

        positions = []
        for item in data:
            qty = Decimal(str(item.get("positionAmt", "0")))
            if qty == 0:
                continue  # 跳过空仓位

            positions.append(Position(
                symbol=item["symbol"],
                position_side=item.get("positionSide", "BOTH"),
                quantity=qty,
                entry_price=Decimal(str(item.get("entryPrice", "0"))),
                mark_price=Decimal(str(item.get("markPrice", "0"))),
                unrealized_pnl=Decimal(str(item.get("unRealizedProfit", "0"))),
                leverage=int(item.get("leverage", 1)),
                margin_type=item.get("marginType", "cross"),
                isolated_margin=Decimal(str(item.get("isolatedMargin", "0")))
            ))

        return positions

    # ==================== 交易接口 ====================

    async def set_leverage(self, symbol: str, leverage: int) -> Dict[str, Any]:
        """
        设置杠杆倍数

        Args:
            symbol: 交易对
            leverage: 杠杆倍数

        Returns:
            设置结果
        """
        return await self._request(
            "POST",
            f"/fapi/{self.api_version}/leverage",
            {"symbol": symbol, "leverage": leverage}
        )

    async def place_order(
        self,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        quantity: Decimal,
        price: Optional[Decimal] = None,
        position_side: PositionSide = PositionSide.BOTH,
        time_in_force: TimeInForce = TimeInForce.GTC,
        reduce_only: bool = False,
        client_order_id: Optional[str] = None,
        peg_price_type: Optional[str] = None,
    ) -> OrderResult:
        """
        下单

        Args:
            symbol: 交易对
            side: 买卖方向
            order_type: 订单类型
            quantity: 数量
            price: 价格 (限价单必填)
            position_side: 持仓方向
            time_in_force: 有效期类型
            reduce_only: 是否只减仓
            client_order_id: 客户端订单ID
            peg_price_type: 由撮合端定价 (QUEUE_1 = 己方最优价), 此时 price 传 0

        Returns:
            OrderResult: 下单结果
        """
        params = {
            "symbol": symbol,
            "side": side.value,
            "type": order_type.value,
            "quantity": str(quantity),
        }

        # 参数取决于账户在交易所的持仓模式, 而不是调用方传入的 position_side:
        # - 单向持仓: 不发 positionSide (默认 BOTH), reduceOnly 照常发送。
        # - 双向持仓 (仅 v3): 必须发 LONG/SHORT, 不能发 reduceOnly。
        # v1 路径保持原行为: 不发 positionSide。
        dual_side = False
        if self.api_version == "v3":
            try:
                dual_side = await self.get_dual_side_position()
            except AsterDexError as e:
                logger.error(f"下单失败: 无法确认持仓模式: {e.message}")
                return OrderResult(success=False, error=f"无法确认持仓模式: {e.message}")

        if dual_side:
            if position_side not in (PositionSide.LONG, PositionSide.SHORT):
                error = f"双向持仓账户下单必须指定 LONG/SHORT, 收到 {position_side.value}"
                logger.error(f"下单失败: {error}")
                return OrderResult(success=False, error=error)
            params["positionSide"] = position_side.value
        elif reduce_only:
            params["reduceOnly"] = "true"

        if order_type == OrderType.LIMIT:
            if price is None:
                return OrderResult(success=False, error="限价单必须指定价格")
            params["price"] = str(price)
            params["timeInForce"] = time_in_force.value
            if peg_price_type:
                params["pegPriceType"] = peg_price_type

        if client_order_id:
            params["newClientOrderId"] = client_order_id

        try:
            data = await self._request("POST", f"/fapi/{self.api_version}/order", params)

            # 解析成交数量 (市价单可能立即成交)
            orig_qty = Decimal(str(data.get("origQty", "0")))
            exec_qty = Decimal(str(data.get("executedQty", "0")))

            # 对于市价单，如果 executedQty 为 0，可能还没返回成交信息，用 origQty 作为预估
            if order_type == OrderType.MARKET and exec_qty == 0:
                exec_qty = orig_qty

            logger.info(f"下单成功: {data.get('symbol')} {data.get('side')} qty={orig_qty} filled={exec_qty} status={data.get('status')}")

            return OrderResult(
                success=True,
                order_id=str(data.get("orderId", "")),
                client_order_id=data.get("clientOrderId"),
                symbol=data.get("symbol"),
                side=data.get("side"),
                type=data.get("type"),
                quantity=orig_qty,
                price=Decimal(str(data.get("price", "0"))),
                filled_quantity=exec_qty,
                average_price=Decimal(str(data.get("avgPrice") or "0")),
                status=data.get("status"),
            )

        except AsterDexError as e:
            if e.code == -4061:
                # 持仓方向与账户设置不符: 模式可能在运行中被改过, 下次下单重新查询
                self._dual_side_position = None
            unknown = isinstance(e, OrderOutcomeUnknown)
            logger.error(f"{'下单结果未知' if unknown else '下单失败'}: {e.message}")
            return OrderResult(
                success=False,
                client_order_id=client_order_id,
                error=e.message,
                error_code=e.code,
                outcome_unknown=unknown,
            )

    async def get_dual_side_position(self) -> bool:
        """
        查询账户持仓模式 (True=双向, False=单向), 成功后缓存; 失败抛 AsterDexError 且不缓存
        """
        if self._dual_side_position is None:
            data = await self._request("GET", f"/fapi/{self.api_version}/positionSide/dual", {})
            value = data.get("dualSidePosition") if isinstance(data, dict) else None
            if isinstance(value, str):
                value = value.lower() == "true"
            if not isinstance(value, bool):
                raise AsterDexError(f"持仓模式响应无法解析: {data!r}")
            self._dual_side_position = value
            logger.info(f"账户持仓模式: {'双向' if value else '单向'}")
        return self._dual_side_position

    async def cancel_order(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        撤销订单

        Args:
            symbol: 交易对
            order_id: 订单ID
            client_order_id: 客户端订单ID

        Returns:
            撤单回执 (含最终状态和已成交数量); 撤单失败返回 None
        """
        params = {"symbol": symbol}

        if order_id:
            params["orderId"] = order_id
        elif client_order_id:
            params["origClientOrderId"] = client_order_id
        else:
            raise ValueError("必须指定 order_id 或 client_order_id")

        try:
            return await self._request("DELETE", f"/fapi/{self.api_version}/order", params)
        except AsterDexError as e:
            logger.warning(f"撤单失败: {e.message}")
            return None

    async def get_order(
        self,
        symbol: str,
        order_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        查询订单

        Args:
            symbol: 交易对
            order_id: 订单ID
            client_order_id: 客户端订单ID

        Returns:
            订单详情
        """
        params = {"symbol": symbol}

        if order_id:
            params["orderId"] = order_id
        elif client_order_id:
            params["origClientOrderId"] = client_order_id
        else:
            raise ValueError("必须指定 order_id 或 client_order_id")

        return await self._request("GET", f"/fapi/{self.api_version}/order", params)

    async def get_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        获取当前挂单

        Args:
            symbol: 交易对 (可选)

        Returns:
            挂单列表
        """
        params = {}
        if symbol:
            params["symbol"] = symbol

        return await self._request("GET", f"/fapi/{self.api_version}/openOrders", params)

    # ==================== 便捷方法 ====================

    async def market_sell(
        self,
        symbol: str,
        quantity: Decimal,
        position_side: PositionSide = PositionSide.SHORT,
        reduce_only: bool = False,
    ) -> OrderResult:
        """
        市价卖出 (开空/平多)

        Args:
            symbol: 交易对
            quantity: 数量
            position_side: 持仓方向
            reduce_only: 是否只减仓

        Returns:
            OrderResult: 下单结果
        """
        return await self.place_order(
            symbol=symbol,
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            quantity=quantity,
            position_side=position_side,
            reduce_only=reduce_only,
        )

    async def market_buy(
        self,
        symbol: str,
        quantity: Decimal,
        position_side: PositionSide = PositionSide.LONG,
        reduce_only: bool = False,
    ) -> OrderResult:
        """
        市价买入 (开多/平空)

        Args:
            symbol: 交易对
            quantity: 数量
            position_side: 持仓方向
            reduce_only: 是否只减仓

        Returns:
            OrderResult: 下单结果
        """
        return await self.place_order(
            symbol=symbol,
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=quantity,
            position_side=position_side,
            reduce_only=reduce_only,
        )
