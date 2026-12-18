"""E10: 镜像只装运行时依赖, 且运行时代码用到的第三方包都在 requirements.txt 里 (版本固定)"""

import ast
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 容器里实际运行的代码 (CMD python main.py)
RUNTIME_PATHS = ["main.py", "app_version.py", "clients", "cloud", "config", "services", "strategies", "utils"]

# import 名 -> pip 包名
IMPORT_TO_PACKAGE = {"eth_account": "eth-account"}

# 只给可选的净值报告脚本用, 不应进交易镜像
REPORTER_ONLY = {"pandas", "matplotlib", "seaborn"}


def _requirements(path: Path) -> dict:
    reqs = {}
    for line in path.read_text().splitlines():
        line = line.split("#")[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[<>=!~\[ ]", line, maxsplit=1)[0].lower()
        reqs[name] = line
    return reqs


def _runtime_third_party_imports() -> set:
    local = {p.stem if p.is_file() else p.name for p in ROOT.iterdir()}
    stdlib = set(sys.stdlib_module_names)
    found = set()
    for rel in RUNTIME_PATHS:
        base = ROOT / rel
        files = [base] if base.is_file() else base.rglob("*.py")
        for f in files:
            for node in ast.walk(ast.parse(f.read_text())):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                else:
                    continue
                for n in names:
                    top = n.split(".")[0]
                    if top not in stdlib and top not in local and top != "__future__":
                        found.add(top)
    return found


class RuntimeRequirementsTest(unittest.TestCase):
    def setUp(self):
        self.reqs = _requirements(ROOT / "requirements.txt")

    def test_runtime_imports_are_declared(self):
        missing = {
            m for m in _runtime_third_party_imports()
            if IMPORT_TO_PACKAGE.get(m, m).lower() not in self.reqs
        }
        self.assertEqual(missing, set())

    def test_reporter_only_packages_not_in_image(self):
        self.assertEqual(REPORTER_ONLY & set(self.reqs), set())
        reporter = _requirements(ROOT / "requirements-reporter.txt")
        self.assertTrue(REPORTER_ONLY <= set(reporter))

    def test_runtime_versions_are_pinned(self):
        for name, line in self.reqs.items():
            self.assertIn("==", line, f"{name} 未固定版本: {line}")


class DockerIgnoreTest(unittest.TestCase):
    def test_secrets_and_runtime_data_excluded_from_build_context(self):
        patterns = {
            line.strip() for line in (ROOT / ".dockerignore").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        }
        for required in ["**/accounts.json", "**/.env", ".env.*", "data/", "logs/", "**/.device_id", "*.pem", "*.key", ".git"]:
            self.assertIn(required, patterns)


if __name__ == "__main__":
    unittest.main()
