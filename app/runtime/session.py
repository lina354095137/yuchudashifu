#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 会话持久化与断点恢复（B4 / PRD §7 可靠性）。

- 原子写：先写同目录 .tmp 并 fsync，再 os.replace 覆盖——断电不会留下半个 JSON；
- 损坏容忍：读不到 / 不是 JSON / 版本不对 → 当作无会话，返回 None，绝不抛给主循环；
- 恢复失败（菜谱已不在库里、step_i 越界）：明确回 IDLE 让用户重来，不猜。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

SESSION_VERSION = 1


def save_session(path, snapshot: dict, extra: Optional[dict] = None) -> bool:
    """原子写会话文件。写盘失败只返回 False（不中断做菜），由调用方记日志。"""
    p = Path(path)
    payload = {
        "version": SESSION_VERSION,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "fsm": dict(snapshot or {}),
    }
    if extra:
        payload.update(extra)
    tmp = p.with_name(p.name + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return True
    except OSError as e:
        print("[会话] 保存失败：%s" % e, file=sys.stderr)
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return False


def load_session(path) -> Optional[dict]:
    """读会话快照。任何异常都当作「没有会话」。"""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("version") != SESSION_VERSION:
        return None
    snap = data.get("fsm")
    return snap if isinstance(snap, dict) else None


def restore_into(fsm, path, library=None) -> bool:
    """把磁盘会话恢复到 FSM。返回是否真的恢复成功。"""
    snap = load_session(path)
    if snap is None:
        return False
    return bool(fsm.restore(snap, library=library))


def save_from(fsm, path, extra: Optional[dict] = None) -> bool:
    return save_session(path, fsm.snapshot(), extra=extra)
