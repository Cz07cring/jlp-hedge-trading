"""E10: risk_monitor 取 JLP 价格改用 httpx (与其它模块一致, 不依赖 web3 间接带进来的 aiohttp)"""

import asyncio
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

import services.risk_monitor as rm


def _patched_client(handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(rm.httpx, "AsyncClient", factory)


class JlpPriceTest(unittest.TestCase):
    def _monitor(self):
        return rm.RiskMonitor(asterdex_client=None, hedge_api_url="https://hedge.test", license_key="K")

    def test_reads_virtual_price_and_sends_license_header(self):
        seen = {}

        def handler(request):
            seen["key"] = request.headers.get("X-License-Key")
            seen["amount"] = request.url.params.get("jlp_amount")
            return httpx.Response(200, json={"success": True, "data": {"jlp_stats": {"virtual_price": "4.25"}}})

        with _patched_client(handler):
            price = asyncio.run(self._monitor()._get_jlp_price(Decimal("10")))

        self.assertEqual(price, Decimal("4.25"))
        self.assertEqual(seen, {"key": "K", "amount": "10.0"})

    def test_falls_back_to_cache_on_error(self):
        monitor = self._monitor()
        monitor._jlp_price_cache = Decimal("4.00")
        with _patched_client(lambda request: httpx.Response(503)):
            price = asyncio.run(monitor._get_jlp_price(Decimal("10")))
        self.assertEqual(price, Decimal("4.00"))

    def test_module_does_not_use_aiohttp(self):
        self.assertFalse(hasattr(rm, "aiohttp"))


if __name__ == "__main__":
    unittest.main()
