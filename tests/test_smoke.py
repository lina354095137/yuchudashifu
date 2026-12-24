# -*- coding: utf-8 -*-
"""B0 冒烟测试：配置加载规则 + 工程可导入 + 入口可运行。

B0 门槛：本文件全部用例通过（pytest 全绿）。
"""
import logging

import pytest

from app.config import AppConfig, ConfigError, find_env_file, load_config, parse_env_file


# --------------------------------------------------------------------------
# 配置默认值与 profile
# --------------------------------------------------------------------------
def test_default_dev_profile_is_offline():
    cfg = load_config(env={})
    assert cfg.profile == "dev"
    assert cfg.offline is True
    assert cfg.session_path == "run/session.json"
    assert cfg.search_timeout == 8
    assert cfg.silence_timeout == 90


def test_device_profile_is_online_and_session_path_switches():
    cfg = load_config(env={"YQ_PROFILE": "device"})
    assert cfg.profile == "device"
    assert cfg.offline is False
    assert cfg.session_path == "/root/yuchu/run/session.json"


def test_offline_flag_overrides_profile_default():
    assert load_config(env={"YQ_PROFILE": "device", "YQ_OFFLINE": "1"}).offline is True
    assert load_config(env={"YQ_PROFILE": "dev", "YQ_OFFLINE": "0"}).offline is False


def test_invalid_profile_rejected():
    with pytest.raises(ConfigError):
        load_config(env={"YQ_PROFILE": "prod"})


def test_invalid_log_level_rejected():
    with pytest.raises(ConfigError):
        load_config(env={"YQ_LOG_LEVEL": "verbose"})


def test_invalid_offline_flag_rejected():
    with pytest.raises(ConfigError):
        load_config(env={"YQ_OFFLINE": "maybe"})


def test_non_positive_timeout_rejected():
    with pytest.raises(ConfigError):
        load_config(env={"YQ_SEARCH_TIMEOUT": "0"})
    with pytest.raises(ConfigError):
        load_config(env={"YQ_SILENCE_TIMEOUT": "-5"})


# --------------------------------------------------------------------------
# .env 文件解析与优先级
# --------------------------------------------------------------------------
def test_parse_env_file_basic(tmp_path):
    f = tmp_path / ".env"
    f.write_text(
        "# 注释行\n"
        "\n"
        "YQ_MODEL_O=MiniCPM-o-5.5\n"
        'YQ_BOCHA_ENDPOINT="https://api.bocha.cn/v1/web-search"\n'
        "export YQ_LOG_LEVEL=INFO\n"
        "BROKEN_LINE_NO_EQUALS\n",
        encoding="utf-8",
    )
    values = parse_env_file(f)
    assert values["YQ_MODEL_O"] == "MiniCPM-o-5.5"
    assert values["YQ_BOCHA_ENDPOINT"] == "https://api.bocha.cn/v1/web-search"
    assert values["YQ_LOG_LEVEL"] == "INFO"
    assert len(values) == 3


def test_env_file_missing_is_ok(tmp_path):
    cfg = load_config(env={}, env_file=tmp_path / "nope.env")
    assert cfg.profile == "dev"
    assert cfg.env_file_used == ""


def test_env_file_used_records_path(tmp_path):
    f = tmp_path / ".env"
    f.write_text("YQ_MODEL_O=MiniCPM-o-5.5\n", encoding="utf-8")
    cfg = load_config(env={}, env_file=f)
    assert cfg.model_o == "MiniCPM-o-5.5"
    assert cfg.env_file_used == str(f)


def test_environ_overrides_env_file(tmp_path):
    f = tmp_path / ".env"
    f.write_text("YQ_MODEL_O=MiniCPM-o-4.5\n", encoding="utf-8")
    from_file = load_config(env={}, env_file=f)
    from_env = load_config(env={"YQ_MODEL_O": "MiniCPM-o-5.5"}, env_file=f)
    assert from_file.model_o == "MiniCPM-o-4.5"
    assert from_env.model_o == "MiniCPM-o-5.5"


def test_empty_string_value_treated_as_unset(tmp_path):
    f = tmp_path / ".env"
    f.write_text("YQ_BOCHA_API_KEY=\n", encoding="utf-8")
    cfg = load_config(env={"YQ_BOCHA_API_KEY": ""}, env_file=f)
    assert cfg.bocha_api_key == ""


def test_find_env_file_none_when_absent(tmp_path):
    assert find_env_file(root=tmp_path) is None


# --------------------------------------------------------------------------
# 安全与工程可导入
# --------------------------------------------------------------------------
def test_key_never_leaks_into_startup_summary():
    cfg = load_config(env={"YQ_BOCHA_API_KEY": "sk-secret-value-123"})
    from app.main import build_startup_summary
    summary = build_startup_summary(cfg)
    assert "sk-secret-value-123" not in summary
    assert "已配置" in summary


def test_all_packages_importable():
    import app
    import app.config
    import app.main
    import app.domain
    import app.runtime
    import app.dialogue
    import app.vision
    import app.services
    assert app.__doc__  # 包文档存在


def test_main_entry_returns_zero():
    """B7 起 main() 会进入真实主循环，自检入口改为 --check（只验配置与装配可达）。"""
    from app.main import main
    assert main(["--check"]) == 0


def test_config_is_immutable():
    cfg = load_config(env={})
    with pytest.raises(Exception):
        cfg.profile = "device"  # frozen dataclass 不允许改
