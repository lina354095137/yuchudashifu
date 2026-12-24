#!/bin/sh
# 御厨大师傅 · 板端安装脚本（在板子上执行，不在这台电脑上执行）
#
# 前置：整个 yuchu/ 目录已经拷到板上，例如 /root/yuchu
# 用法：
#     cd /root/yuchu && sh deploy/install.sh          # 安装并开机自启
#     cd /root/yuchu && sh deploy/install.sh --off    # 停止并恢复官方 launcher
#
# 脚本只做四件事：检查依赖 → 建运行目录 → 装 systemd 单元 → 让 launcher 让位。
# 不写死任何 Key；Key 放在 /root/yuchu/.env（可选），单元文件只引用它。
set -e

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_SRC="$APP_DIR/deploy/yuchu.service"
UNIT_DST="/etc/systemd/system/yuchu.service"

if [ "$1" = "--off" ]; then
    echo "== 停止御厨大师傅，恢复官方 launcher =="
    systemctl stop yuchu 2>/dev/null || true
    systemctl disable yuchu 2>/dev/null || true
    systemctl enable launcher 2>/dev/null || true
    systemctl start launcher 2>/dev/null || true
    echo "已恢复。"
    exit 0
fi

echo "== 1/4 检查运行环境 =="
command -v python3 >/dev/null || { echo "缺少 python3"; exit 1; }
python3 - <<'PY'
import sys
print("python:", sys.version.split()[0])
for m in ("maix", "PIL", "numpy"):
    try:
        __import__(m)
        print("  %-6s OK" % m)
    except Exception as e:
        print("  %-6s 缺失（%s）" % (m, e))
PY
command -v aplay >/dev/null && echo "aplay OK" || echo "警告：无 aplay，播报会静音"

echo "== 2/4 建立运行目录 =="
mkdir -p "$APP_DIR/run/wav" "$APP_DIR/run/screens"
echo "工作目录：$APP_DIR"

echo "== 3/4 安装 systemd 单元 =="
sed "s#/root/yuchu#$APP_DIR#g" "$UNIT_SRC" > "$UNIT_DST"
systemctl daemon-reload
systemctl enable yuchu

echo "== 4/4 让 launcher 让位并启动 =="
systemctl stop launcher 2>/dev/null || true
systemctl disable launcher 2>/dev/null || true
systemctl restart yuchu
sleep 2
systemctl --no-pager --lines=12 status yuchu || true

echo
echo "装好了。常用命令："
echo "  journalctl -u yuchu -f          看日志"
echo "  systemctl restart yuchu         重启应用"
echo "  sh deploy/install.sh --off      卸载自启、恢复 launcher"
