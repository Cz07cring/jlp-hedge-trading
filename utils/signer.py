"""
AsterDex 签名工具

支持两种签名方式:
1. EIP-712 (API v3) - 用于 EVM 链，签名对象为 AsterSignTransaction 域下的 Message.msg
2. HMAC-SHA256 - 用于 Solana 链 (v1 API)

v3 签名细节对照 ccxt 的 aster 实现 (sign 方法)。
"""

import time
import hmac
import hashlib
import logging
from typing import Dict, Any, Optional
from urllib.parse import quote, urlencode

logger = logging.getLogger(__name__)

V3_DOMAIN_NAME = "AsterSignTransaction"
V3_DOMAIN_VERSION = "1"
V3_CHAIN_ID = 1666
V3_VERIFYING_CONTRACT = "0x0000000000000000000000000000000000000000"

# 与 JavaScript encodeURIComponent 保持一致: 这些字符不编码
_URI_SAFE = "-_.!~*'()"


def _encode_value(value: Any) -> str:
    """参数值编码 (与 encodeURIComponent 一致，布尔值为 true/false)"""
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    return quote(text, safe=_URI_SAFE)


class AsterDexSigner:
    """AsterDex 签名器 - 支持 EVM (v3 EIP-712) 和 Solana (HMAC) 两种模式"""

    def __init__(
        self,
        # EVM 模式参数
        user_address: Optional[str] = None,
        signer_address: Optional[str] = None,
        private_key: Optional[str] = None,
        # HMAC 模式参数 (Solana)
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        # 通用参数
        chain: str = "evm"
    ):
        """
        初始化签名器

        EVM 模式 (v3, EIP-712):
            user_address: 主钱包地址 (0x 开头的 EVM 地址, 或 Solana 地址)
            signer_address: API 钱包地址
            private_key: API 钱包私钥

        HMAC 模式 (Solana):
            api_key: API 密钥
            api_secret: API 秘密密钥
            user_address: Solana 钱包地址 (可选)
        """
        self.chain = chain.lower()
        self.user_address = user_address
        self._last_nonce = 0

        # 模式由 chain 决定: solana 用 HMAC; evm 一律用 EIP-712 (即使配置里残留了 api_key)
        if self.chain == "solana" or (self.chain != "evm" and api_key and api_secret):
            # HMAC 模式
            self.mode = "hmac"
            self.api_key = api_key
            self.api_secret = api_secret
            if not api_key or not api_secret:
                raise ValueError("HMAC 模式需要 api_key 和 api_secret")
            logger.info(f"签名器初始化成功 (HMAC 模式): user={user_address}")
        else:
            # EVM 模式
            self.mode = "evm"
            self._init_evm(user_address, signer_address, private_key)

    def _init_evm(self, user_address: str, signer_address: str, private_key: str):
        """初始化 EVM 签名模式"""
        from eth_account import Account
        from web3 import Web3

        # Solana 主钱包地址区分大小写, 原样使用; 只有 EVM 地址转 checksum 格式
        self.user = Web3.to_checksum_address(user_address) if user_address.startswith("0x") else user_address
        self.signer = Web3.to_checksum_address(signer_address)
        self.private_key = private_key

        # 验证私钥与 signer 地址匹配
        try:
            account = Account.from_key(private_key)
        except Exception:
            # 原始异常可能带私钥内容, 不输出
            raise ValueError("private_key 不是有效的 EVM 私钥 (64 位十六进制, 可带 0x)") from None
        if account.address.lower() != signer_address.lower():
            raise ValueError(
                f"私钥与 signer 地址不匹配: {account.address} != {signer_address}"
            )

        logger.info(f"签名器初始化成功 (EVM 模式): user={self.user}, signer={self.signer}")

    def get_timestamp(self) -> int:
        """获取时间戳 (毫秒)"""
        return int(time.time() * 1000)

    def get_nonce(self) -> int:
        """获取 v3 nonce (微秒)，保证严格递增"""
        nonce = int(time.time() * 1_000_000)
        if nonce <= self._last_nonce:
            nonce = self._last_nonce + 1
        self._last_nonce = nonce
        return nonce

    def sign(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """HMAC 模式签名，返回待发送的参数字典 (EVM 模式请用 sign_query_string)"""
        if self.mode != "hmac":
            raise ValueError("EVM (v3) 签名请使用 sign_query_string()")
        return self._sign_hmac(params)

    def _sign_hmac(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        HMAC SHA256 签名 (Solana/v1 API 模式)

        按照官方文档:
        1. 拼接所有参数为查询字符串
        2. 使用 API Secret 作为密钥进行 HMAC SHA256 签名
        3. 不需要 nonce, user, signer 参数
        """
        # 过滤 None 值，创建副本
        my_dict = {key: value for key, value in params.items() if value is not None}

        # 添加时间戳
        my_dict['timestamp'] = self.get_timestamp()
        my_dict['recvWindow'] = 50000

        # 将所有值转为字符串
        str_params = {}
        for k, v in my_dict.items():
            if isinstance(v, bool):
                str_params[k] = str(v).lower()
            else:
                str_params[k] = str(v)

        # 按参数顺序拼接查询字符串 (不排序，按原顺序)
        query_string = urlencode(list(str_params.items()))

        # HMAC SHA256 签名
        signature = hmac.new(
            self.api_secret.encode('utf-8'),
            query_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()

        # 添加签名
        str_params['signature'] = signature

        logger.debug(f"HMAC 签名完成: query={query_string[:80]}...")

        return str_params

    def sign_query_string(self, params: Dict[str, Any]) -> str:
        """
        v3 EIP-712 签名，返回已签名的查询串 (GET 的 query 或 POST 的 form body)。

        顺序: nonce, user, signer, 业务参数 (保持插入顺序，不排序)。
        每个值按 encodeURIComponent 编码；签名的 msg 即为这串编码后的内容。
        签名以 &signature=0x... 追加在末尾。

        调用方必须原样发送返回值，不能再经过 httpx 的 params/data 重新编码。
        """
        if self.mode != "evm":
            raise ValueError("sign_query_string 只用于 EVM (v3) 模式")

        from eth_account import Account
        from eth_account.messages import encode_typed_data

        fields: Dict[str, Any] = {
            "nonce": str(self.get_nonce()),
            "user": self.user,
            "signer": self.signer,
        }
        for key, value in params.items():
            if value is None:
                continue
            if key in fields:
                raise ValueError(f"业务参数不能与系统参数同名: {key}")
            fields[key] = value

        msg = "&".join(f"{key}={_encode_value(value)}" for key, value in fields.items())

        typed_data = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "Message": [{"name": "msg", "type": "string"}],
            },
            "primaryType": "Message",
            "domain": {
                "name": V3_DOMAIN_NAME,
                "version": V3_DOMAIN_VERSION,
                "chainId": V3_CHAIN_ID,
                "verifyingContract": V3_VERIFYING_CONTRACT,
            },
            "message": {"msg": msg},
        }

        signed = Account.sign_message(
            encode_typed_data(full_message=typed_data),
            private_key=self.private_key,
        )
        sig_hex = signed.signature.hex()
        if sig_hex.startswith("0x"):
            sig_hex = sig_hex[2:]
        signature = "0x" + sig_hex

        logger.debug(f"EIP-712 签名完成: nonce={fields['nonce']}")

        return f"{msg}&signature={signature}"

    def sign_simple(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """sign 的别名 (仅 HMAC 模式)"""
        return self.sign(params)

    def get_headers(self) -> Dict[str, str]:
        """获取请求头 (HMAC 模式需要)"""
        if self.mode == "hmac":
            return {"X-MBX-APIKEY": self.api_key}
        return {}
