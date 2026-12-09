import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl

sys.path.insert(0, str(Path(__file__).parent.parent))

from clients.asterdex_client import AsterDexClient, AsterDexError, OrderSide, OrderType, PositionSide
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

    def fake_exchange(self, client, dual_side, mode_errors=0):
        """按端点应答: 持仓模式查询返回 dual_side, 下单返回成功; 记录所有调用"""
        calls = []
        failures = {"left": mode_errors}

        async def fake_request(method, endpoint, params=None, signed=True):
            calls.append((method, endpoint, dict(params or {})))
            if endpoint.endswith("/positionSide/dual"):
                if failures["left"] > 0:
                    failures["left"] -= 1
                    raise AsterDexError("timeout")
                return {"dualSidePosition": dual_side}
            return FakeOkResponse().json()

        client._request = fake_request
        return calls

    @staticmethod
    def order_calls(calls):
        return [c for c in calls if c[0] == "POST" and c[1].endswith("/order")]

    async def test_one_way_account_closing_short_keeps_reduce_only_and_omits_position_side(self):
        # 生产账户 1 的实际情况: 单向持仓, 策略按 SHORT + reduce_only 平空
        client = self.make_client()
        calls = self.fake_exchange(client, dual_side=False)

        result = await client.place_order(
            "BTCUSDT", OrderSide.BUY, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.SHORT, reduce_only=True,
        )

        self.assertTrue(result.success)
        params = self.order_calls(calls)[0][2]
        self.assertEqual(params["reduceOnly"], "true")
        self.assertNotIn("positionSide", params)

    async def test_one_way_account_opening_short_sends_neither_flag(self):
        client = self.make_client()
        calls = self.fake_exchange(client, dual_side=False)

        await client.place_order(
            "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.SHORT,
        )

        params = self.order_calls(calls)[0][2]
        self.assertNotIn("positionSide", params)
        self.assertNotIn("reduceOnly", params)

    async def test_hedge_account_sends_position_side_and_drops_reduce_only(self):
        client = self.make_client()
        calls = self.fake_exchange(client, dual_side=True)

        await client.place_order(
            "BTCUSDT", OrderSide.BUY, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.SHORT, reduce_only=True,
        )

        params = self.order_calls(calls)[0][2]
        self.assertEqual(params["positionSide"], "SHORT")
        self.assertNotIn("reduceOnly", params)

    async def test_hedge_account_rejects_order_without_long_or_short(self):
        client = self.make_client()
        calls = self.fake_exchange(client, dual_side=True)

        result = await client.place_order(
            "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.BOTH,
        )

        self.assertFalse(result.success)
        self.assertEqual(self.order_calls(calls), [])

    async def test_position_mode_is_queried_once_and_cached(self):
        client = self.make_client()
        calls = self.fake_exchange(client, dual_side=False)

        for _ in range(3):
            await client.place_order(
                "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("0.03"),
                position_side=PositionSide.SHORT,
            )

        mode_calls = [c for c in calls if c[1].endswith("/positionSide/dual")]
        self.assertEqual(len(mode_calls), 1)
        self.assertEqual(mode_calls[0][0], "GET")
        self.assertEqual(len(self.order_calls(calls)), 3)

    async def test_unknown_position_mode_fails_closed_and_is_retried_later(self):
        client = self.make_client()
        calls = self.fake_exchange(client, dual_side=False, mode_errors=1)

        first = await client.place_order(
            "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.SHORT,
        )
        self.assertFalse(first.success)
        self.assertEqual(self.order_calls(calls), [])

        second = await client.place_order(
            "BTCUSDT", OrderSide.SELL, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.SHORT,
        )
        self.assertTrue(second.success)
        self.assertEqual(len(self.order_calls(calls)), 1)


class DepositRequiredResponse:
    status_code = 400
    text = '{"code":-5050,"msg":"This function can only be used after deposit"}'

    def json(self):
        return {"code": -5050, "msg": "This function can only be used after deposit"}


class DepositRequiredAsyncClient(CapturingAsyncClient):
    async def post(self, url, content=None, data=None, headers=None):
        CapturingAsyncClient.captured = {"url": url}
        return DepositRequiredResponse()


@unittest.skipUnless(HAS_ETH, "eth-account 未安装，跳过 v3 签名测试")
class V3DepositRequiredTests(unittest.IsolatedAsyncioTestCase):
    async def test_deposit_required_error_is_explained_and_not_retried(self):
        account = Account.create()
        client = AsterDexClient(
            user_address=USER_ADDRESS,
            signer_address=account.address,
            private_key=account.key.hex(),
            chain="evm",
        )

        with patch("clients.asterdex_client.httpx.AsyncClient", DepositRequiredAsyncClient), patch(
            "clients.asterdex_client.asyncio.sleep", no_sleep
        ):
            with self.assertRaises(AsterDexError) as ctx:
                await client._request("POST", "/fapi/v3/order", {"symbol": "BTCUSDT"})

        self.assertEqual(ctx.exception.code, -5050)
        self.assertIn("入金", ctx.exception.message)
        self.assertIn("after deposit", ctx.exception.message)


class V1OrderParamsTests(unittest.IsolatedAsyncioTestCase):
    async def test_v1_does_not_query_position_mode_and_keeps_reduce_only(self):
        client = AsterDexClient(
            user_address="SoLanaAddr", api_key="key", api_secret="secret", chain="solana",
        )
        client._request = AsyncMock(return_value=FakeOkResponse().json())

        await client.place_order(
            "BTCUSDT", OrderSide.BUY, OrderType.MARKET, Decimal("0.03"),
            position_side=PositionSide.SHORT, reduce_only=True,
        )

        self.assertEqual(client._request.await_count, 1)
        method, endpoint, params = client._request.call_args.args[:3]
        self.assertEqual((method, endpoint), ("POST", "/fapi/v1/order"))
        self.assertEqual(params["reduceOnly"], "true")
        self.assertNotIn("positionSide", params)


if __name__ == "__main__":
    unittest.main()
