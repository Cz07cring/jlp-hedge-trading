"""
执行器日志上传

把日志行送到平台, 用户在网页上就能看到执行器出了什么问题, 不用登录服务器。
日志只在内存里排队, 上传慢或失败都不影响交易。
"""

import asyncio
import logging
import os
import re
from collections import deque
from typing import Optional

from cloud.client import CloudClient, CloudConfig

# 上传本身的日志只留在本机; 如果也上传, 平台故障时每次失败都会产生新的待上传日志
logger = logging.getLogger("log_upload")

# 能动用资金或冒充用户的内容不离开服务器; 钱包地址 (40 位) 是公开信息, 保留给排查用
_SECRETS = (
    (re.compile(r"(?:0x)?[0-9a-fA-F]{41,}"), "***"),  # 私钥, 签名
    (re.compile(r"[1-9A-HJ-NP-Za-km-z]{80,}"), "***"),  # Solana 私钥
    (re.compile(r"JLP(?:-[A-Z0-9]{4}){4}"), "JLP-***"),  # License Key
    (re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}"), "***"),  # Telegram Bot Token
    (re.compile(r"(?i)((?:key|token|secret|signature|password)[\"']?\s*[=:]\s*[\"']?)[^\s\"'&,}]+"), r"\1***"),
)


class LogUploader(logging.Handler):
    INTERVAL = 30  # 上传间隔 (秒)
    MAX_INTERVAL = 300  # 平台故障时最长的重试间隔
    BATCH_LINES = 50
    QUEUE_LINES = 2000  # 平台故障时最多保留的行数, 超过后丢掉最早的
    LINE_LENGTH = 4000
    EXIT_TIMEOUT = 3  # 退出时最多等待多久; 撤单最多用 20 秒, Docker 30 秒后强杀

    def __init__(self, client: CloudClient):
        super().__init__()
        self._client = client
        self._queue: deque = deque(maxlen=self.QUEUE_LINES)
        self._last_id = 0
        self._lost = 0  # 没能上传的行数, 恢复后告诉用户
        self._failing = False
        self._task: Optional[asyncio.Task] = None
        self.addFilter(lambda record: record.name != logger.name)

    def start(self) -> None:
        logging.getLogger().addHandler(self)
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """停止收集, 并在限定时间内送出最后几行"""
        logging.getLogger().removeHandler(self)
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        try:
            await asyncio.wait_for(self._flush(), self.EXIT_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("退出前的最后几行日志没有上传: 平台没有及时响应")
        await self._client.close()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self._clean(self.format(record))
        except Exception:
            self.handleError(record)
            return
        # 编号是写日志的时刻 (微秒), 只增不减: 平台按编号排序, 并忽略重复上传的行
        self._last_id = max(self._last_id + 1, int(record.created * 1_000_000))
        if len(self._queue) == self.QUEUE_LINES:
            self._lost += 1
        self._queue.append(
            {"id": self._last_id, "level": record.levelname, "logger": record.name, "message": message}
        )

    @classmethod
    def _clean(cls, text: str) -> str:
        # 先遮住密钥再截断, 否则截断处会留下半个私钥
        for pattern, replacement in _SECRETS:
            text = pattern.sub(replacement, text)
        if len(text) > cls.LINE_LENGTH:
            # 报错的关键在最后一行, 开头和结尾都保留
            text = f"{text[:1000]} ...... {text[-(cls.LINE_LENGTH - 1010):]}"
        # 数据库不接受空字符, 残缺的 Unicode 字符无法编码
        return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")

    async def _run(self) -> None:
        delay = self.INTERVAL
        while True:
            await asyncio.sleep(delay)
            delay = self.INTERVAL if await self._flush() else min(delay * 2, self.MAX_INTERVAL)

    async def _flush(self) -> bool:
        """上传现有的日志; 平台暂时不可用时返回 False, 日志留在队列里"""
        newest = self._last_id
        while self._queue and self._queue[0]["id"] <= newest:
            batch = [self._queue[i] for i in range(min(len(self._queue), self.BATCH_LINES))]
            lost = self._lost
            notice = {
                "id": batch[0]["id"] - 1,
                "level": "WARNING",
                "logger": logger.name,
                "message": f"有 {lost} 行日志没有上传, 请在服务器上用 docker logs 查看",
            }
            status = await self._client.upload_logs([notice, *batch] if lost else batch)
            # 平台认为内容无效: 重试也不会成功, 丢掉这一批, 让后面的日志继续
            refused = status in (400, 413)
            if status != 200 and not refused:
                if not self._failing:
                    logger.warning(f"日志上传失败 ({status or '连不上平台'}), 会自动重试, 不影响交易")
                self._failing = True
                return False
            self._failing = False
            self._lost += len(batch) if refused else -lost
            while self._queue and self._queue[0]["id"] <= batch[-1]["id"]:
                self._queue.popleft()
        return True


def start_log_upload() -> Optional[LogUploader]:
    """按环境变量启动; 在读取 accounts.json 之前调用, 配置写错时也能上传"""
    config = CloudConfig(
        api_url=os.environ.get("CLOUD_API_URL", CloudConfig.api_url),
        license_key=os.environ.get("LICENSE_KEY", ""),
    )
    switches = (os.environ.get(name, "true").strip().lower() for name in ("CLOUD_ENABLED", "LOG_UPLOAD"))
    if not config.license_key or any(value in ("false", "0", "no", "off") for value in switches):
        return None
    uploader = LogUploader(CloudClient(config))
    uploader.start()
    logger.info("运行日志会上传到平台 (不含私钥); 在 .env 设置 LOG_UPLOAD=false 可关闭")
    return uploader
