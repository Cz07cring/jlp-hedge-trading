import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import AccountConfig, load_config

USER = "0x" + "11" * 20
SIGNER = "0x" + "22" * 20
SOLANA_USER = "So11111111111111111111111111111111111111112"  # wrapped SOL mint, 公开地址


def account(asterdex, enabled=True, name="acc"):
    return {"name": name, "enabled": enabled, "asterdex": asterdex, "trading": {}}


def evm(**overrides):
    data = {"chain": "evm", "user_address": USER, "signer_address": SIGNER, "private_key": "0x" + "ab" * 32}
    data.update(overrides)
    return data


class EvmOnlyAccountTests(unittest.TestCase):
    def test_enabled_evm_account_loads(self):
        acc = AccountConfig.from_dict(account(evm()))
        self.assertEqual(acc.asterdex.chain, "evm")

    def test_missing_chain_defaults_to_evm(self):
        data = evm()
        del data["chain"]
        acc = AccountConfig.from_dict(account(data))
        self.assertEqual(acc.asterdex.chain, "evm")

    def test_solana_main_wallet_with_evm_api_wallet_loads_unchanged(self):
        acc = AccountConfig.from_dict(account(evm(user_address=SOLANA_USER)))
        self.assertEqual(acc.asterdex.user_address, SOLANA_USER)

    def test_solana_address_is_not_accepted_as_api_wallet(self):
        with self.assertRaises(ValueError) as ctx:
            AccountConfig.from_dict(account(evm(signer_address=SOLANA_USER)))
        self.assertIn("signer_address", str(ctx.exception))

    def test_solana_private_key_in_user_address_is_rejected_without_echo(self):
        secret = "5" * 88  # Solana 私钥是 87-88 位 base58
        with self.assertRaises(ValueError) as ctx:
            AccountConfig.from_dict(account(evm(user_address=secret)))
        self.assertNotIn(secret, str(ctx.exception))

    def test_enabled_solana_account_is_rejected(self):
        legacy = {"chain": "solana", "user_address": "SoLanaAddr", "api_key": "k", "api_secret": "s"}
        with self.assertRaises(ValueError) as ctx:
            AccountConfig.from_dict(account(legacy, name="old"))
        self.assertIn("old", str(ctx.exception))
        self.assertIn("evm", str(ctx.exception))

    def test_disabled_legacy_account_is_ignored(self):
        legacy = {"chain": "solana", "user_address": "SoLanaAddr", "api_key": "k", "api_secret": "s"}
        acc = AccountConfig.from_dict(account(legacy, enabled=False))
        self.assertFalse(acc.enabled)

    def test_bad_addresses_are_rejected(self):
        for field in ("user_address", "signer_address"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError) as ctx:
                    AccountConfig.from_dict(account(evm(**{field: "not-an-address"})))
                self.assertIn(field, str(ctx.exception))

    def test_missing_private_key_is_rejected_without_echoing_secrets(self):
        with self.assertRaises(ValueError) as ctx:
            AccountConfig.from_dict(account(evm(private_key="")))
        self.assertIn("private_key", str(ctx.exception))

    def test_error_message_never_contains_private_key(self):
        secret = "0x" + "cd" * 32
        with self.assertRaises(ValueError) as ctx:
            AccountConfig.from_dict(account(evm(user_address="bad", private_key=secret)))
        self.assertNotIn(secret, str(ctx.exception))

    def test_load_config_mixed_file(self):
        legacy = {"chain": "solana", "user_address": "SoLanaAddr", "api_key": "k", "api_secret": "s"}
        payload = {"accounts": [account(evm(), name="a1"), account(legacy, enabled=False, name="a2")]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            path.write_text(json.dumps(payload))
            cfg = load_config(path)
        self.assertEqual([a.name for a in cfg.get_enabled_accounts()], ["a1"])


if __name__ == "__main__":
    unittest.main()
