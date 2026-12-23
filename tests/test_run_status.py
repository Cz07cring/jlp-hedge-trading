"""运行状态文件端到端: 真实 HedgeBot 和策略对接内存版交易所。

服务器上的更新程序靠这个文件判断能否切换版本。会出错的方式:
1. 正在挂单时显示空闲, 更新程序在下单中途换容器, 留下半成交的仓位, 多付手续费。
2. 上次被强杀时留下 busy=true, 之后一直显示忙, 永远升级不了。
3. 读仓失败的版本也被当成升级成功, 坏版本留在生产上。
4. 一轮异常退出后 busy 没有复位。
5. 多账户时一个账户正常就算全部正常。
6. 状态文件写不进去 (磁盘满, 权限不对), 影响交易。
7. docker exec 运行 --status / --once 时改写常驻进程的状态。
8. 更新程序读到写了一半的文件。
"""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import main as main_module
from services.run_status import RunStatus
from tests.fake_exchange import run
from tests.test_platform_settings import HEDGED, SOL, local_config, platform


class RunStatusTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "status.json"

    def read(self):
        return json.loads(self.path.read_text())

    def bot(self, setup, seconds, accounts=1, path=None):
        """运行执行器 seconds 秒; 返回 (按时间记录的状态, 交易所)"""
        seen = {}

        async def scenario(ex):
            ex.platform = platform()
            setup(ex, lambda when: ex.at(when, lambda: seen.__setitem__(when, self.read())))
            bot = main_module.HedgeBot(run_status=RunStatus(path or self.path, "9.9.9"))
            self.assertTrue(await bot.initialize())
            task = asyncio.ensure_future(bot.run())
            await asyncio.sleep(seconds)
            bot.stop()
            await task
            return seen

        config = local_config(accounts)
        with patch.object(main_module, "get_config", lambda: config), patch.dict(os.environ, {"DEVICE_ID": "d"}):
            return run(scenario, shorts=HEDGED)

    def test_busy_only_while_a_round_is_working(self):
        def setup(ex, look):
            ex.targets["SOL"] = 110.0
            ex.fill_after[SOL] = 200  # 挂单排队到 200 秒才成交
            look(100)
            look(400)

        before = int(time.time())
        seen, ex = self.bot(setup, 500)
        self.assertEqual(float(ex.short[SOL]), 110.0)
        self.assertTrue(seen[100]["busy"])
        self.assertFalse(seen[400]["busy"])
        self.assertEqual(seen[400]["version"], "9.9.9")
        self.assertGreaterEqual(seen[400]["positions_ok_at"], before)
        self.assertGreaterEqual(seen[400]["positions_ok_at"], seen[400]["started_at"])

    def test_stopping_in_the_middle_of_an_order_leaves_no_busy_flag(self):
        def setup(ex, look):
            ex.targets["SOL"] = 110.0
            ex.fill_after[SOL] = None
            look(100)

        seen, ex = self.bot(setup, 150)
        self.assertTrue(seen[100]["busy"])
        self.assertEqual(ex.live(), [])
        self.assertFalse(self.read()["busy"])

    def test_state_left_by_a_killed_process_is_cleared_at_startup(self):
        self.path.write_text('{"version": "9.9.8", "busy": true, "positions_ok_at": 1}')
        RunStatus(self.path, "9.9.9")
        state = self.read()
        self.assertEqual((state["version"], state["busy"], state["positions_ok_at"]), ("9.9.9", False, None))

    def test_failed_position_reads_end_idle_and_never_count_as_ok(self):
        def setup(ex, look):
            ex.stuck_faults.append(("GET", "/positionRisk", "503"))
            look(500)

        seen, _ = self.bot(setup, 550)
        self.assertFalse(seen[500]["busy"])
        self.assertIsNone(seen[500]["positions_ok_at"])

    def test_every_account_must_have_read_its_positions(self):
        status = RunStatus(self.path, "9.9.9")
        status.set_accounts(["a", "b"])
        status.round_started("a")
        status.round_started("b")
        status.positions_read("a")
        status.round_finished("a")
        self.assertEqual((self.read()["busy"], self.read()["positions_ok_at"]), (True, None))
        status.positions_read("b")
        status.round_finished("b")
        self.assertFalse(self.read()["busy"])
        self.assertIsNotNone(self.read()["positions_ok_at"])

    def test_two_accounts_end_to_end(self):
        seen, _ = self.bot(lambda ex, look: look(300), 350, accounts=2)
        self.assertFalse(seen[300]["busy"])
        self.assertIsNotNone(seen[300]["positions_ok_at"])

    def test_unwritable_file_does_not_stop_trading(self):
        def setup(ex, look):
            ex.targets["SOL"] = 110.0

        with self.assertLogs("services.run_status", level="WARNING") as logs:
            _, ex = self.bot(setup, 1300, path=self.path.parent / "missing" / "status.json")
        self.assertEqual(float(ex.short[SOL]), 110.0)
        self.assertEqual(len(logs.records), 1)

    def test_file_is_replaced_as_a_whole_and_holds_no_account_details(self):
        RunStatus(self.path, "9.9.9")
        with self.path.open() as reader:  # 读取方打开旧文件后, 新内容写在另一个文件里
            RunStatus(self.path, "9.9.10").set_accounts(["Main Account"])
            self.assertEqual(json.load(reader)["version"], "9.9.9")
        self.assertEqual(set(self.read()), {"version", "started_at", "busy", "positions_ok_at"})
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["status.json"])


class EntryPointTest(unittest.TestCase):
    """main() 只在常驻模式写状态文件"""

    def started_with(self, *argv):
        created = []

        async def stop_here(bot):
            created.append(bot.run_status)
            return False

        async def no_wait(_):
            pass

        with tempfile.TemporaryDirectory() as folder, patch.object(
            main_module, "STATUS_FILE", Path(folder) / "status.json"
        ), patch.object(main_module.HedgeBot, "initialize", stop_here), patch.object(
            sys, "argv", ["main.py", *argv]
        ), patch.object(main_module.asyncio, "sleep", no_wait):
            asyncio.run(main_module.main())
            return created[0], (Path(folder) / "status.json").exists()

    def test_only_the_resident_process_writes(self):
        status, written = self.started_with()
        self.assertIsNotNone(status)
        self.assertTrue(written)
        for flag in ("--once", "--status"):
            self.assertEqual(self.started_with(flag), (None, False))


if __name__ == "__main__":
    unittest.main()
