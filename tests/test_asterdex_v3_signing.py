import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl

sys.path.insert(0, str(Path(__file__).parent.parent))

from clients.asterdex_client import AsterDexClient, OrderSide, OrderType, PositionSide
from utils.signer import AsterDexSigner

try:
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    import web3  # noqa: F401 - _init_evm 需要

    HAS_ETH = True
except ImportError:  # pragma: no cover - 依赖缺失时跳过
    HAS_ETH = False

USER_ADDRESS = "0x" + "11" * 20
MAINNET_LIKE_CHAIN_ID = 1666


def v3_typed_data(msg: str) -> dict:
    """按 v3 规范独立构造 typed data，用来校验签名器的实现"""
    return {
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
            "name": "AsterSignTransaction",
            "version": "1",
            "chainId": MAINNET_LIKE_CHAIN_ID,
            "verifyingContract": "0x0000000000000000000000000000000000000000",
        },
        "message": {"msg": msg},
    }


class FakeOkResponse:
    status_code = 200
    text = "{}"

    def json(self):
        return {"orderId": 1, "symbol": "BTCUSDT", "side": "SELL", "origQty": "0.03", "executedQty": "0"}


class CapturingAsyncClient:
    captured: dict = {}

    def __init__(self, timeout):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, content=None, data=None, headers=None):
        CapturingAsyncClient.captured = {"url": url, "content": content, "data": data, "headers": headers}
        return FakeOkResponse()


async def no_sleep(_seconds):
    return None


@unittest.skipUnless(HAS_ETH, "eth-account 未安装，跳过 v3 签名测试")
class V3SignerTests(unittest.TestCase):
    def setUp(self):
        account = Account.create()
        self.api_wallet_address = account.address
        self.signer = AsterDexSigner(
            user_address=USER_ADDRESS,
            signer_address=self.api_wallet_address,
            private_key=account.key.hex(),
            chain="evm",
        )

    def test_evm_chain_ignores_leftover_api_keys(self):
        account = Account.create()
        signer = AsterDexSigner(
            user_address=USER_ADDRESS,
            signer_address=account.address,
            private_key=account.key.hex(),
            api_key="leftover-key",
            api_secret="leftover-secret",
            chain="evm",
        )
        self.assertEqual(signer.mode, "evm")
        self.assertEqual(signer.get_headers(), {})

    def test_solana_chain_still_uses_hmac(self):
        signer = AsterDexSigner(api_key="key", api_secret="secret", chain="solana")
        self.assertEqual(signer.mode, "hmac")
        self.assertEqual(signer.get_headers(), {"X-MBX-APIKEY": "key"})

    def test_query_order_is_system_fields_then_params_then_signature(self):
        qs = self.signer.sign_query_string({"symbol": "BTCUSDT", "side": "SELL", "quantity": "0.03"})
        keys = [k for k, _ in parse_qsl(qs, keep_blank_values=True)]
        self.assertEqual(keys, ["nonce", "user", "signer", "symbol", "side", "quantity", "signature"])
        self.assertNotIn("timestamp", keys)
        self.assertNotIn("recvWindow", keys)

    def test_signature_recovers_to_api_wallet(self):
        qs = self.signer.sign_query_string({"symbol": "BTCUSDT", "side": "SELL", "type": "MARKET", "quantity": "0.03"})
        msg, signature = qs.rsplit("&signature=", 1)
        signable = encode_typed_data(full_message=v3_typed_data(msg))
        recovered = Account.recover_message(signable, signature=signature)
        self.assertEqual(recovered.lower(), self.api_wallet_address.lower())

    def test_values_are_encoded_like_encode_uri_component(self):
        qs = self.signer.sign_query_string({"symbol": "BTC USDT", "reduceOnly": False})
        self.assertIn("symbol=BTC%20USDT", qs)
        self.assertIn("reduceOnly=false", qs)

    def test_business_params_cannot_override_system_fields(self):
        with self.assertRaises(ValueError):
            self.signer.sign_query_string({"nonce": "1"})

    def test_nonce_is_strictly_increasing(self):
        nonces = [self.signer.get_nonce() for _ in range(1000)]
        self.assertTrue(all(b > a for a, b in zip(nonces, nonces[1:])))

    def test_sign_refuses_evm_mode_so_body_cannot_be_reencoded(self):
        with self.assertRaises(ValueError):
            self.signer.sign({"symbol": "BTCUSDT"})


@unittest.skipUnless(HAS_ETH, "eth-account 未安装，跳过 v3 签名测试")
class V3ClientTests(unittest.IsolatedAsyncioTestCase):
    def make_client(self):
        account = Account.create()
        return AsterDexClient(
            user_address=USER_ADDRESS,
            signer_address=account.address,
            private_key=account.key.hex(),
            chain="evm",
            base_url="https://fapi.asterdex.com",
        )

    async def test_signed_post_body_is_sent_exactly_as_signed(self):
        client = self.make_client()
        self.assertEqual(client.api_version, "v3")

        with patch("clients.asterdex_client.httpx.AsyncClient", CapturingAsyncClient), patch(
            "clients.asterdex_client.asyncio.sleep", no_sleep
        ):
            await client._request(
                "POST",
                "/fapi/v3/order",
                {"symbol": "BTCUSDT", "side": "SELL", "type": "MARKET", "quantity": "0.03", "positionSide": "SHORT"},
            )

        sent = CapturingAsyncClient.captured
        self.assertEqual(sent["url"], "https://fapi.asterdex.com/fapi/v3/order")
        self.assertIsNone(sent["data"])
        self.assertEqual(sent["headers"]["Content-Type"], "application/x-www-form-urlencoded")
        self.assertIn("&signature=0x", sent["content"])
        self.assertIn("positionSide=SHORT", sent["content"])

    async def test_v3_hedge_mode_does_not_send_reduce_only(self):
        client = self.make_client()
        client._request = AsyncMock(return_value=FakeOkResponse().json())

        await client.place_order(
            "BTCUSDT", OrderSide.BUY, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.SHORT, reduce_only=True,
        )

        params = client._request.call_args.args[2]
        self.assertNotIn("reduceOnly", params)
        self.assertEqual(params["positionSide"], "SHORT")

    async def test_v3_one_way_mode_keeps_reduce_only(self):
        client = self.make_client()
        client._request = AsyncMock(return_value=FakeOkResponse().json())

        await client.place_order(
            "BTCUSDT", OrderSide.BUY, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.BOTH, reduce_only=True,
        )

        params = client._request.call_args.args[2]
        self.assertEqual(params["reduceOnly"], "true")


if __name__ == "__main__":
    unittest.main()
