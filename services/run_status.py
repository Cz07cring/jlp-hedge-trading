"""
运行状态文件

服务器上的更新程序读这个文件, 判断现在能不能切换版本, 以及新版本是否已经能读到仓位。
文件里没有账户名、地址或密钥。
"""

import json
import logging
import os
import time
from pathlib import Path
from typing import Dict, Iterable, Optional

logger = logging.getLogger(__name__)


class RunStatus:
    """常驻进程的运行状态; 每次变化都整体替换文件, 读取方不会看到写了一半的内容"""

    def __init__(self, path: Path, version: str):
        self._path = Path(path)
        self._version = version
        self._started_at = int(time.time())
        self._positions_ok_at: Dict[str, Optional[int]] = {}
        self._working: set = set()
        self._write_failed = False
        # 启动时先写一次, 清掉上次被强杀留下的 busy=true
        self._write()

    def set_accounts(self, names: Iterable[str]) -> None:
        self._positions_ok_at = {name: None for name in names}
        self._write()

    def round_started(self, name: str) -> None:
        """开始一轮调仓检查, 期间可能有挂单"""
        self._working.add(name)
        self._write()

    def positions_read(self, name: str) -> None:
        """已从交易所和对冲 API 读到完整的仓位和目标"""
        self._positions_ok_at[name] = int(time.time())
        self._write()

    def round_finished(self, name: str) -> None:
        self._working.discard(name)
        self._write()

    def _write(self) -> None:
        times = list(self._positions_ok_at.values())
        state = {
            "version": self._version,
            "started_at": self._started_at,
            "busy": bool(self._working),
            # 所有账户里最早的一次; 有账户还没读到仓位就是 null
            "positions_ok_at": min(times) if times and None not in times else None,
        }
        temp = self._path.with_name(self._path.name + ".tmp")
        try:
            temp.write_text(json.dumps(state))
            os.replace(temp, self._path)
            self._write_failed = False
        except OSError as e:
            # 状态文件只供更新程序使用, 写不进去不能影响交易
            if not self._write_failed:
                logger.warning(f"运行状态写入失败, 不影响交易: {e}")
            self._write_failed = True
