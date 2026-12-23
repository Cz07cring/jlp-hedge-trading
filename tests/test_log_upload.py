"""日志上传端到端: 真实的 main() 对接内存版平台和交易所。

用户靠平台上的日志判断执行器出了什么问题。会出错的方式:
1. 平台慢或连不上时, 下单被拖慢, 或退出超过 Docker 给的 30 秒被强杀, 留下挂单。
2. 启动失败的日志没有上传: 配置写错, License 被拒, 程序崩溃。这些恰好最需要看。
3. 私钥, 签名, License Key, Bot Token 随日志离开用户的服务器。
4. 平台故障期间内存一直涨; 或丢了日志却不说, 让人以为当时没有事情发生。
5. 平台已保存但回应丢失, 重传后同一行出现两次。
6. 有一行平台不接受 (空字符, 超长, 残缺的字符), 后面的日志全部卡住。
7. 上传失败本身又写日志, 日志再触发上传, 无限循环。
8. 退出前最后几行丢失。
9. docker exec 运行 --status / --once 时也上传, 和常驻进程混在一起。
10. 同一微秒的两行, 或系统时间被往回调, 编号重复, 后一行被平台当成重复丢掉。
11. 用户关闭了上传, 仍然上传。
12. 超长的报错只留下开头, 最关键的最后一行被截掉。
"""

import asyncio
import logging
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import main as main_module
from cloud.log_upload import LogUploader
from tests.fake_exchange import KEY, USER, run
from tests.test_platform_settings import HEDGED, SOL, local_config, platform

LICENSE = "JLP-AAAA-BBBB-CCCC-1234"
log = logging.getLogger("test.executor")


class LogUploadCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = logging.getLogger()
        self.addCleanup(root.setLevel, root.level)
        self.addCleanup(lambda: self.assertFalse([h for h in root.handlers if isinstance(h, LogUploader)]))
        root.setLevel(logging.INFO)
        self.status_file = Path(folder.name) / "status.json"

    def start(self, setup=lambda ex: None, seconds=400, argv=(), env=None, config=None):
        """运行真实的 main() seconds 秒再发 SIGTERM; 返回 (退出码, 退出用时, 交易所)"""

        async def scenario(ex):
            ex.platform = platform()
            setup(ex)
            task = asyncio.ensure_future(main_module.main())
            await asyncio.wait([task], timeout=seconds)
            stopping = ex.loop.time()
            if not task.done():
                signal.raise_signal(signal.SIGTERM)
            code = await task
            return code, ex.loop.time() - stopping

        variables = {"DEVICE_ID": "server-1", "LICENSE_KEY": LICENSE, "CLOUD_API_URL": "https://saas.test", **(env or {})}
        with patch.object(main_module, "get_config", config or local_config), patch.object(
            main_module, "STATUS_FILE", self.status_file
        ), patch.object(sys, "argv", ["main.py", *argv]), patch.dict(os.environ, variables):
            (code, stop_time), ex = run(scenario, shorts=HEDGED)
        return code, stop_time, ex

    @staticmethod
    def text(ex):
        return "\n".join(line["message"] for _, line in sorted(ex.logs.items()))


class NormalRunTest(LogUploadCase):
    def test_lines_arrive_while_running_and_the_last_ones_on_exit(self):
        early = []
        before = time.time()
        code, _, ex = self.start(lambda ex: ex.at(100, lambda: early.append(self.text(ex))))
        self.assertEqual(code, 0)
        self.assertIn("机器人开始运行", early[0])
        self.assertNotIn("正在停止机器人", early[0])
        self.assertIn("正在停止机器人", self.text(ex))
        self.assertEqual({post[1] for post in ex.log_posts}, {"server-1"})
        line = next(line for line in ex.logs.values() if "机器人开始运行" in line["message"])
        self.assertEqual((line["level"], line["logger"]), ("INFO", "main"))
        # 编号就是写日志的时刻 (微秒)
        self.assertTrue(before - 1 <= line["id"] / 1e6 <= time.time() + 1)

    def test_quiet_periods_send_nothing(self):
        _, _, ex = self.start(seconds=3000)
        # 每 30 秒一次会是 100 次; 一轮调仓检查只有几行日志
        self.assertLess(len(ex.log_posts), 40)

    def test_only_the_resident_process_uploads(self):
        _, _, ex = self.start(argv=["--once"])
        self.assertEqual(ex.log_posts, [])

    def test_switched_off(self):
        for env in ({"LOG_UPLOAD": "false"}, {"LOG_UPLOAD": "0"}, {"CLOUD_ENABLED": "false"}, {"LICENSE_KEY": ""}):
            with self.subTest(env=env):
                _, _, ex = self.start(env=env, seconds=100)
                self.assertEqual(ex.log_posts, [])


class StartupFailureTest(LogUploadCase):
    def test_wrong_config_is_uploaded_before_the_process_exits(self):
        def broken():
            raise ValueError("账户 Main Account: signer_address 必须是 0x 开头")

        code, _, ex = self.start(config=broken)
        self.assertEqual(code, 1)
        self.assertIn("signer_address 必须是 0x 开头", self.text(ex))

    def test_a_crash_is_uploaded_with_its_traceback(self):
        def missing():
            raise FileNotFoundError("配置文件不存在: /app/data/accounts.json")

        code, _, ex = self.start(config=missing)
        self.assertEqual(code, 1)
        self.assertIn("Traceback", self.text(ex))
        self.assertIn("配置文件不存在", self.text(ex))


class TradingFirstTest(LogUploadCase):
    def test_a_dead_log_endpoint_changes_neither_orders_nor_exit(self):
        def market(ex):
            ex.targets["SOL"] = 110.0
            ex.fill_after[SOL] = 20

        def orders(ex):
            return [(round(r[0], 1), r[3]["side"], r[3]["quantity"]) for r in ex.posts()]

        _, normal_stop, normal = self.start(market)
        self.assertTrue(orders(normal))
        for answer in ("hang", "refused", 500):
            with self.subTest(answer=answer):
                def broken(ex):
                    market(ex)
                    ex.log_answer = answer

                _, stop_time, ex = self.start(broken)
                self.assertEqual(orders(ex), orders(normal))
                self.assertEqual(float(ex.short[SOL]), 110.0)
                self.assertLess(stop_time - normal_stop, 4)

    def test_failures_are_logged_once_on_the_server_and_never_uploaded(self):
        def setup(ex):
            ex.log_answer = 503
            ex.at(900, setattr, ex, "log_answer", 200)

        # 不用 assertLogs: 它会切断日志向上传递, 看不出这些行有没有进入上传队列
        local = []
        listener = logging.Handler(logging.WARNING)
        listener.emit = lambda record: local.append(record.getMessage())
        logging.getLogger("log_upload").addHandler(listener)
        self.addCleanup(logging.getLogger("log_upload").removeHandler, listener)
        _, _, ex = self.start(setup, seconds=1500)
        self.assertEqual(len(local), 1, local)
        self.assertIn("日志上传失败 (503)", local[0])
        self.assertNotIn("日志上传失败", self.text(ex))
        self.assertIn("机器人开始运行", self.text(ex))
        # 故障期间放慢重试
        self.assertLess(len([p for p in ex.log_posts if p[0] < 900]), 8)


class QueueTest(LogUploadCase):
    """直接写日志, 覆盖正常运行时难以触发的内容和数量"""

    def write(self, produce, setup=lambda ex: None, seconds=400):
        def both(ex):
            setup(ex)
            ex.at(5, produce)

        return self.start(both, seconds=seconds)[2]

    def test_secrets_stay_on_the_server(self):
        raw = KEY[2:]
        webhook_key = "693a91f6-aaaa-4bc4-97a0-0ec2sifa5aaa"
        secrets = [
            KEY,
            raw,
            raw[:-1],  # 少复制一位的私钥同样要遮住
            "ab" * 65,  # 签名
            LICENSE,
            "4" * 87,  # Solana 私钥
            "7123456789:" + "AAH-fake_" * 4,  # Telegram Bot Token, 拼接而成, 免得密钥扫描误报
        ]

        def produce():
            for secret in secrets:
                log.error("bad value %s here", secret)
            log.error("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=%s&debug=1", webhook_key)
            log.error('{"api_secret": "s3cr3t", "note": "ok"}')
            log.info("wallet %s", USER)
            log.info("x" * 500 + KEY + "y" * 9000)  # 私钥跨过截断位置

        text = self.text(self.write(produce))
        for secret in [*secrets, webhook_key, "s3cr3t", raw[:20]]:
            self.assertNotIn(secret, text)
        self.assertIn(USER, text)  # 地址是公开信息, 排查要用
        self.assertIn("debug=1", text)
        self.assertIn('"note": "ok"', text)

    def test_a_lost_answer_does_not_duplicate_lines(self):
        def setup(ex):
            ex.log_answer = "lost"
            ex.at(200, setattr, ex, "log_answer", 200)

        text = self.text(self.write(lambda: log.info("only once"), setup))
        self.assertEqual(text.count("only once"), 1)
        self.assertEqual(text.count("机器人开始运行"), 1)

    def test_unusual_lines_do_not_block_the_queue(self):
        def answer(lines):
            for line in lines:
                if "\x00" in line["message"] or len(line["message"]) > 4000:
                    return 500
                line["message"].encode("utf-8")
            return 200

        def produce():
            log.info("nul \x00 byte")
            log.info("half \ud83d char")
            log.info("first words %s last words", "y" * 9000)
            log.info("%d broken arguments", "not a number")
            log.info("the next line")

        with patch.object(logging, "raiseExceptions", False):
            text = self.text(self.write(produce, lambda ex: setattr(ex, "log_answer", answer)))
        for expected in ("nul ", "half ", "first words", "last words", "the next line"):
            self.assertIn(expected, text)

    def test_a_refused_batch_is_dropped_and_reported(self):
        def answer(lines):
            return 400 if any("refuse me" in line["message"] for line in lines) else 200

        text = self.text(self.write(lambda: log.info("refuse me"), lambda ex: setattr(ex, "log_answer", answer)))
        self.assertIn("行日志没有上传", text)
        self.assertIn("正在停止机器人", text)

    def test_a_long_outage_keeps_the_newest_lines_and_says_what_is_missing(self):
        def setup(ex):
            ex.log_answer = "refused"
            ex.at(200, setattr, ex, "log_answer", 200)

        def produce():
            for i in range(5000):
                log.info("line %d.", i)

        ex = self.write(produce, setup, seconds=900)
        text = self.text(ex)
        self.assertLessEqual(len(ex.logs), 2200)
        self.assertIn("line 4999.", text)
        self.assertNotIn("line 10.", text)
        self.assertRegex(text.split("\n")[0], r"有 \d{4} 行日志没有上传")
        self.assertEqual(text.count("行日志没有上传"), 1)

    def test_line_numbers_only_increase(self):
        def produce():
            for created in (1000.0, 1000.0, 999.0):
                record = log.makeRecord(log.name, logging.INFO, "", 0, "same time", (), None)
                record.created = created
                logging.getLogger().handle(record)

        self.assertEqual(self.text(self.write(produce)).count("same time"), 3)


if __name__ == "__main__":
    unittest.main()
