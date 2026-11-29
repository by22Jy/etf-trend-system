"""共享持久化、排他进程锁与审计 CSV 工具（live_bot 与 earn_optimizer 唯一共用底座）。"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from zoneinfo import ZoneInfo

from settings import LIVE_DIR, LOCK_FILE, LOGS_DIR

ET_TZ = ZoneInfo("America/New_York")
LOCAL_TZ = ZoneInfo("Asia/Shanghai")

EARN_STATE_FILE: Path = LIVE_DIR / "earn_state.json"
EARN_AUDIT_LOG_FILE: Path = LOGS_DIR / "earn_audit.csv"


@contextlib.contextmanager
def acquire_account_lock(lock_path: Optional[Path] = None, owner_label: str = "live_bot") -> Iterator[None]:
    """非阻塞排他文件锁（live_bot 与 earn_optimizer 共用 .live_bot.lock），杜绝并发资金操作冲突。"""
    target_lock = lock_path or LOCK_FILE
    target_lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"检测到另一个资金进程正在运行（共享锁 {target_lock.name} 被占用），已安全中止！"
            ) from exc
        os.ftruncate(fd, 0)
        os.write(
            fd,
            f"owner={owner_label} pid={os.getpid()} time={datetime.now(LOCAL_TZ).isoformat()}\n".encode("utf-8"),
        )
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """原子写入 JSON（写 .tmp + fsync + os.replace），防止进程中断写坏状态文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def read_json_safe(path: Path, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """读取 JSON 文件；若不存在返回 default 拷贝，若损坏抛出 ValueError。"""
    if not path.exists():
        return dict(default) if default is not None else {}
    return json.loads(path.read_text(encoding="utf-8"))


def append_csv_row(
    log_path: Path,
    headers: List[str],
    row: Dict[str, Any],
    logs_dir: Optional[Path] = None,
) -> None:
    """以 UTF-8 BOM 安全追加一行审计 CSV 记录。"""
    target_dir = logs_dir or log_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    exists = log_path.exists()
    with open(log_path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        if not exists:
            writer.writeheader()
        writer.writerow(row)
