#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 配置加载（B0）。

约定（架构 §7.3）：
- 只读环境变量与 .env 文件，绝不写入任何配置；
- 取值优先级：真实环境变量 > .env 文件 > 默认值（便于 systemd EnvironmentFile 注入覆盖）；
- 空字符串视为「未设置」，避免空值冒充配置；
- 只依赖标准库，x86 与板端（Ubuntu 22.04 / Python 3.10）均可运行；
- Key 类变量只在内存中流转，日志与摘要一律掩码/不打印。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

PROFILES = ("dev", "device")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class ConfigError(ValueError):
    """配置非法：profile / 日志级别 / 布尔或数值字段不合法。"""


@dataclass(frozen=True)
class AppConfig:
    profile: str = "dev"
    api_base: str = "https://api.modelbest.cn/v1"
    api_key: str = ""   # 模型 Key（o/V/文本共用）；只在内存流转，不打印
    realtime_url: str = "wss://api.modelbest.cn/v1/realtime"
    model_o: str = "MiniCPM-o-5.5"
    model_v: str = "MiniCPM-V-4.7-35B-A3B"
    model_text: str = "MiniCPM5-2B"
    model_tts: str = "VoxCPM2"
    search_provider: str = "bocha"
    bocha_api_key: str = ""
    bocha_endpoint: str = "https://api.bocha.cn/v1/web-search"
    search_timeout: int = 8
    recipe_dir: str = "data/recipes"
    session_path: str = "run/session.json"
    silence_timeout: int = 90
    log_level: str = "INFO"
    offline: bool = True  # dev 默认纯本地；device 默认联网（架构 §7.1 dev profile）
    env_file_used: str = ""


def find_env_file(root: Optional[Path] = None) -> Optional[Path]:
    """定位工程根目录下的 .env；不存在返回 None，绝不创建。"""
    base = root if root is not None else Path(__file__).resolve().parent.parent
    candidate = base / ".env"
    return candidate if candidate.is_file() else None


def parse_env_file(path: Path) -> dict:
    """极简 .env 解析：KEY=VALUE，支持 # 注释、export 前缀、成对引号。"""
    values: dict = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _parse_bool(name: str, raw: str) -> bool:
    v = raw.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ConfigError("%s 取值非法：%r（应为 1/0、true/false、yes/no）" % (name, raw))


def _parse_int(name: str, raw: str, minimum: int = 1) -> int:
    try:
        v = int(raw.strip())
    except ValueError:
        raise ConfigError("%s 取值非法：%r（应为正整数）" % (name, raw))
    if v < minimum:
        raise ConfigError("%s 必须 ≥ %d，当前为 %d" % (name, minimum, v))
    return v


def load_config(env: Optional[Mapping[str, str]] = None,
                env_file: Optional[Path] = None) -> AppConfig:
    """装配配置。

    env：变量来源映射；None 时读 os.environ（测试可传入 {} 做隔离）。
    env_file：.env 路径；None 表示不读文件（main() 里用 find_env_file() 发现）。
    """
    env_map = dict(os.environ if env is None else env)
    file_values: dict = {}
    used = ""
    if env_file is not None:
        file_values = parse_env_file(env_file)
        if file_values or env_file.is_file():
            used = str(env_file)

    def get(name: str, default: str = "") -> str:
        raw = str(env_map.get(name, "") or "").strip()
        if raw:
            return raw
        raw = file_values.get(name, "").strip()
        if raw:
            return raw
        return default

    profile = get("YQ_PROFILE", "dev")
    if profile not in PROFILES:
        raise ConfigError("YQ_PROFILE 取值非法：%r（应为 %s）" % (profile, "/".join(PROFILES)))

    log_level = get("YQ_LOG_LEVEL", "INFO").upper()
    if log_level not in LOG_LEVELS:
        raise ConfigError("YQ_LOG_LEVEL 取值非法：%r（应为 %s）" % (log_level, "/".join(LOG_LEVELS)))

    offline_raw = get("YQ_OFFLINE", "")
    if offline_raw:
        offline = _parse_bool("YQ_OFFLINE", offline_raw)
    else:
        offline = profile == "dev"

    default_session = "/root/yuchu/run/session.json" if profile == "device" else "run/session.json"

    return AppConfig(
        profile=profile,
        api_base=get("YQ_API_BASE", "https://api.modelbest.cn/v1"),
        api_key=get("YQ_API_KEY", ""),
        realtime_url=get("YQ_REALTIME_URL", "wss://api.modelbest.cn/v1/realtime"),
        model_o=get("YQ_MODEL_O", "MiniCPM-o-5.5"),
        model_v=get("YQ_MODEL_V", "MiniCPM-V-4.7-35B-A3B"),
        model_text=get("YQ_MODEL_TEXT", "MiniCPM5-2B"),
        model_tts=get("YQ_MODEL_TTS", "VoxCPM2"),
        search_provider=get("YQ_SEARCH_PROVIDER", "bocha"),
        bocha_api_key=get("YQ_BOCHA_API_KEY", ""),
        bocha_endpoint=get("YQ_BOCHA_ENDPOINT", "https://api.bocha.cn/v1/web-search"),
        search_timeout=_parse_int("YQ_SEARCH_TIMEOUT", get("YQ_SEARCH_TIMEOUT", "8")),
        recipe_dir=get("YQ_RECIPE_DIR", "data/recipes"),
        session_path=get("YQ_SESSION_PATH", default_session),
        silence_timeout=_parse_int("YQ_SILENCE_TIMEOUT", get("YQ_SILENCE_TIMEOUT", "90")),
        log_level=log_level,
        offline=offline,
        env_file_used=used,
    )
