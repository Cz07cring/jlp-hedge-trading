"""E8: HEDGE_API_URL / LOG_LEVEL 环境变量真正生效; 下单数量向下取整"""

import json
import logging
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import load_config
from services.maker_order_executor import MakerOrderExecutor
from services.order_executor import OrderExecutor

ACCOUNT = {
    "name": "acc",
    "enabled": True,
    "asterdex": {
        "chain": "evm",
        "user_address": "0x" + "11" * 20,
        "signer_address": "0x" + "22" * 20,
        "private_key": "0x" + "ab" * 32,
    },
    "trading": {},
}

CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in {"HEDGE_API_URL", "LICENSE_KEY", "LOG_LEVEL"}}


def _load(global_cfg=None, **env):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "accounts.json"
        data = {"accounts": [ACCOUNT]}
        if global_cfg is not None:
            data["global"] = global_cfg
        path.write_text(json.dumps(data))
        with patch.dict(os.environ, {**CLEAN_ENV, **env}, clear=True):
            return load_config(path)


class HedgeApiUrlEnvTest(unittest.TestCase):
    def test_env_overrides_file(self):
        cfg = _load({"hedge_api_url": "https://from-file.example"}, HEDGE_API_URL="https://from-env.example/")
        self.assertEqual(cfg.global_config.hedge_api_url, "https://from-env.example")

    def test_empty_env_keeps_file_value(self):
        # compose 传 HEDGE_API_URL=${HEDGE_API_URL:-} 时为空串, 不应覆盖文件
        cfg = _load({"hedge_api_url": "https://from-file.example"}, HEDGE_API_URL="")
        self.assertEqual(cfg.global_config.hedge_api_url, "https://from-file.example")

    def test_default_when_unset(self):
        cfg = _load()
        self.assertEqual(cfg.global_config.hedge_api_url, "https://api.jlp.finance")


class LogLevelTest(unittest.TestCase):
    def test_log_level_from_env(self):
        import main as main_module

        self.assertEqual(main_module.resolve_log_level("DEBUG"), logging.DEBUG)
        self.assertEqual(main_module.resolve_log_level("warning"), logging.WARNING)
        self.assertEqual(main_module.resolve_log_level(None), logging.INFO)
        self.assertEqual(main_module.resolve_log_level("nonsense"), logging.INFO)


class RoundDownTest(unittest.TestCase):
    def test_maker_quantity_rounds_down(self):
        ex = MakerOrderExecutor(asterdex_client=None)
        # SOL 精度 2 位: 5.005 银行家舍入是 5.00, 5.015 会进位到 5.02; 向下取整都应为 5.00 / 5.01
        self.assertEqual(ex._round_quantity("SOLUSDT", Decimal("5.015")), Decimal("5.01"))
        self.assertEqual(ex._round_quantity("SOLUSDT", Decimal("5.0199")), Decimal("5.01"))
        self.assertEqual(ex._round_quantity("ETHUSDT", Decimal("0.0019")), Decimal("0.001"))

    def test_taker_quantity_rounds_down(self):
        ex = OrderExecutor(asterdex_client=None)
        self.assertEqual(ex._round_quantity("SOLUSDT", Decimal("5.0199")), Decimal("5.01"))
        self.assertEqual(ex._round_quantity("BTCUSDT", Decimal("0.0019")), Decimal("0.001"))


if __name__ == "__main__":
    unittest.main()
