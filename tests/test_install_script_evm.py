"""install.sh 生成 AsterDex V3 (EVM) 配置的行为测试。

只加载脚本函数 (JLP_INSTALL_SOURCE_ONLY=1)，在临时目录里运行 configure_env，
不安装 Docker、不访问网络。子进程无控制终端，私钥提示按空输入处理。
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install.sh"
sys.path.insert(0, str(ROOT))

from config.settings import load_config  # noqa: E402

USER = "0x" + "11" * 20
SIGNER = "0x" + "22" * 20


def run_bash(body: str, env_overrides: dict, cwd: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": cwd, "JLP_INSTALL_SOURCE_ONLY": "1"}
    env.update(env_overrides)
    return subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}"; {body}'],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        start_new_session=True,  # 无控制终端，/dev/tty 不可用
        timeout=30,
    )


def run_configure(tmp: str, **env) -> subprocess.CompletedProcess:
    base = {
        "LICENSE_KEY": "TEST-LICENSE-0000",
        "ASTERDEX_USER_ADDRESS": USER,
        "ASTERDEX_SIGNER_ADDRESS": SIGNER,
    }
    base.update(env)
    body = f'INSTALL_DIR="{tmp}/jlp-hedge"; OS=linux; mkdir -p "$INSTALL_DIR/data" "$INSTALL_DIR/logs"; configure_env'
    return run_bash(body, base, tmp)


class InstallScriptEvmTests(unittest.TestCase):
    def test_generates_evm_accounts_json_with_private_key_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_configure(tmp)
            self.assertEqual(result.returncode, 0, result.stderr)

            install_dir = Path(tmp) / "jlp-hedge"
            accounts_path = install_dir / "data" / "accounts.json"
            data = json.loads(accounts_path.read_text())
            asterdex = data["accounts"][0]["asterdex"]
            self.assertEqual(asterdex["chain"], "evm")
            self.assertEqual(asterdex["user_address"], USER)
            self.assertEqual(asterdex["signer_address"], SIGNER)
            self.assertEqual(asterdex["private_key"], "YOUR_API_WALLET_PRIVATE_KEY")
            self.assertNotIn("api_key", asterdex)
            self.assertNotIn("api_secret", asterdex)

            # SOL/ETH/BTC 三条对冲腿的最小数量都保留
            self.assertEqual(
                set(data["accounts"][0]["trading"]["min_order_size"]), {"SOL", "ETH", "BTC"}
            )

            for path in (accounts_path, install_dir / ".env"):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)

            env_text = (install_dir / ".env").read_text()
            self.assertIn("DOCKER_IMAGE=ring07c/jlphedge:1.2.11", env_text)
            self.assertIn("AUTO_UPDATE=false", env_text)
            self.assertNotIn("ASTERDEX_API", env_text)

            # 生成的配置能通过执行器的 EVM 校验
            config = load_config(accounts_path)
            self.assertEqual(config.accounts[0].asterdex.chain, "evm")

    def test_license_key_not_printed_in_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_configure(tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("TEST-LICENSE-0000", result.stdout + result.stderr)

    def test_accepts_solana_main_wallet(self):
        solana = "So11111111111111111111111111111111111111112"
        with tempfile.TemporaryDirectory() as tmp:
            result = run_configure(tmp, ASTERDEX_USER_ADDRESS=solana)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = load_config(Path(tmp) / "jlp-hedge" / "data" / "accounts.json")
            self.assertEqual(config.accounts[0].asterdex.user_address, solana)
            self.assertEqual(config.accounts[0].asterdex.chain, "evm")

    def test_reinstall_keeps_log_upload_switched_off(self):
        # 重装会重写 .env; 悄悄重新打开上传, 等于没有经过用户同意就外发日志
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "jlp-hedge" / ".env"

            def installed(**env):
                result = run_configure(tmp, **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                return [line for line in env_file.read_text().splitlines() if line.startswith("LOG_UPLOAD")]

            self.assertEqual(installed(), ["LOG_UPLOAD=true"])
            for written in ("LOG_UPLOAD=false", 'LOG_UPLOAD="off"', "LOG_UPLOAD=0\r"):
                with self.subTest(written=written):
                    text = env_file.read_text().replace("LOG_UPLOAD=true", written)
                    env_file.write_bytes(text.encode())
                    self.assertEqual(installed(), ["LOG_UPLOAD=false"])
                    self.assertEqual(installed(LOG_UPLOAD="true"), ["LOG_UPLOAD=true"])
            self.assertEqual(installed(LOG_UPLOAD="false"), ["LOG_UPLOAD=false"])

            # .env 来自旧版本, 没有这一项
            env_file.write_text("LICENSE_KEY=x\n")
            self.assertEqual(installed(), ["LOG_UPLOAD=true"])

    def test_rejects_bad_main_wallet_without_echo(self):
        for bad in ("0x1234", "not-an-address", "5" * 88):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                result = run_configure(tmp, ASTERDEX_USER_ADDRESS=bad)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ASTERDEX_USER_ADDRESS", result.stderr)
                self.assertNotIn(bad, result.stdout + result.stderr)

    def test_rejects_solana_address_as_api_wallet(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_configure(tmp, ASTERDEX_SIGNER_ADDRESS="So11111111111111111111111111111111111111112")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ASTERDEX_SIGNER_ADDRESS", result.stderr)

    def test_rejects_missing_signer_address(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_configure(tmp, ASTERDEX_SIGNER_ADDRESS="")
            self.assertNotEqual(result.returncode, 0)

    def test_rejects_latest_or_untagged_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            for image in ("ring07c/jlphedge:latest", "ring07c/jlphedge"):
                result = run_bash(f'validate_docker_image "{image}"', {}, tmp)
                self.assertNotEqual(result.returncode, 0, image)
                self.assertIn("pinned version tag", result.stderr)

    def test_allows_pinned_image_and_explicit_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok = run_bash('validate_docker_image "ring07c/jlphedge:1.2.7"', {}, tmp)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            registry_port = run_bash('validate_docker_image "registry.local:5000/jlphedge:1.2.7"', {}, tmp)
            self.assertEqual(registry_port.returncode, 0, registry_port.stderr)
            override = run_bash(
                'validate_docker_image "ring07c/jlphedge:latest"', {"ALLOW_UNPINNED_IMAGE": "true"}, tmp
            )
            self.assertEqual(override.returncode, 0, override.stderr)

    def test_defaults_are_pinned_and_auto_update_off(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('DEFAULT_DOCKER_IMAGE="ring07c/jlphedge:1.2.11"', text)
        self.assertIn('PRE_AUTO_UPDATE="${AUTO_UPDATE:-false}"', text)
        self.assertNotIn('"chain": "solana"', text)
        self.assertNotIn("ASTERDEX_API_SECRET", text)

    def test_private_key_format_checked_without_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            for good in ("ab" * 32, "0x" + "AB" * 32):
                result = run_bash(f'validate_private_key "{good}"', {}, tmp)
                self.assertEqual(result.returncode, 0, result.stderr)
            bad = "0xdeadbeefnotakey"
            result = run_bash(f'validate_private_key "{bad}"', {}, tmp)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(bad, result.stdout + result.stderr)


class InstallComposeTests(unittest.TestCase):
    def test_generated_compose_survives_reboot_and_allows_graceful_stop(self):
        # unless-stopped: 主机重启后自动恢复 (on-failure 在 daemon 重启后不会拉起);
        # 启动失败的重试频率由 main.py 退出前等待限制; 退出时要留时间撤挂单
        with tempfile.TemporaryDirectory() as tmp:
            body = f'INSTALL_DIR="{tmp}/jlp-hedge"; mkdir -p "$INSTALL_DIR"; download_files'
            result = run_bash(body, {}, tmp)
            self.assertEqual(result.returncode, 0, result.stderr)

            compose = (Path(tmp) / "jlp-hedge" / "docker-compose.yml").read_text()
            executor = compose.split("watchtower")[0]
            self.assertIn("restart: unless-stopped", executor)
            self.assertNotIn("on-failure", executor)
            self.assertNotIn("restart: always", executor)
            self.assertIn("stop_grace_period: 30s", executor)


if __name__ == "__main__":
    unittest.main()
