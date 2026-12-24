# 御厨大师傅 · 板端主应用（yuchu/）

松果 CAM（MaixCAM2）「御厨大师傅」的板端 Python 服务。技术方案依据 `../yuchu-dashifu/02-architecture/architecture.md`；分批开发规划见 `../开发进度规划-v1.md`。

## 批次进度

- [x] B0 工程骨架与基线
- [x] B1 菜谱数据层与荐菜匹配（50 道本地菜）
- [x] B2 状态机 + 指令词表 + 话术
- [x] B3 F7 联网找做法（Mock → 博查）
- [x] B4 dev 运行时（屏幕渲染 / 计时 / 会话恢复）
- [x] B5 语音链路（MiniCPM-o Realtime 协议 + 指令标记 + 可打断播报）
- [x] B6 视觉链路（MiniCPM-V 食材识别 / 看火单帧）
- [x] **B7 真机部署（当前，板 10.48.187.141 已验证）**
- [ ] B8 联调 + 断网降级 + 演示彩排

## 板端部署（B7 已在真机跑通）

```bash
# 1) 从电脑把 yuchu/ 拷到板上（示例用 sftp/scp，目标 /root/yuchu）
# 2) 板上安装并开机自启（会停用官方 launcher，让它让出屏幕）
cd /root/yuchu && sh deploy/install.sh

# 3) 验收
journalctl -u yuchu -f                 # 应看到「首屏就绪」，实测 1.5–3.1s
python3 -m app.main --profile device --self-test   # 无人值守走通一道菜
sh deploy/install.sh --off             # 卸载自启、恢复 launcher
```

真机事实（2026-12-24 实测）：
- 屏幕 640×480，**必须 `systemctl stop launcher`** 才能 `display.Display()`；
- `LD_LIBRARY_PATH` 必须含 `/usr/local/lib`（否则 `libonnxruntime.so.1` 找不到）；
- 中文字体用 `/maixapp/share/font/SourceHanSansCN-Regular.otf`（系统 DejaVu 无中文字形）；
- 板端自带 Pillow 12 + numpy 2.2 + cv2 4.12：**真屏与 dev 共用同一套排版代码**；
- 播报走 `aplay` 管道（`maix.audio.Player` 播放时持 GIL，会卡住采集与主循环）。

## 未配置 Key 时的行为

- 没有 `YQ_API_KEY`：**不起语音线程**，屏幕 + 触摸全流程照常（日志明说「语音未配置」）；
- 没有 `YQ_BOCHA_API_KEY`：F7 走本地保底，不编造步骤。


## 目录（架构 §6.1）

```
yuchu/
├── app/
│   ├── main.py        # 装配入口 + 主循环（后续批次填充）
│   ├── config.py      # .env / profile / 常量
│   ├── domain/        # 纯业务逻辑：只用标准库，x86 可全测
│   ├── runtime/       # 设备 I/O：屏幕/音频/摄像头/触摸/计时
│   ├── dialogue/      # 语音协议与分发
│   ├── vision/        # 视觉识别
│   └── services/      # F7 检索与抽取 / 文本模型 / 网络
├── data/              # 菜谱 JSON / 话术 / 预渲染 WAV
├── tools/             # 菜谱校验 / TTS 预渲染脚本
├── deploy/            # systemd 服务与安装脚本（B7）
└── tests/             # pytest（每批门槛所在）
```

## 本机运行（dev）

需 Python 3.10+（板端 Python 3.13，本机 3.11 亦验证通过）：

```bash
cd yuchu
python -m pip install pytest pillow   # 本机只这两项；numpy 可选
python -m pytest                      # 测试必须全绿
python -m app.main                    # dev：页面渲染到 run/screens，键盘操作
python -m app.main --profile device --self-test   # 自检：走通一道菜
YQ_DEV_INGREDIENTS=土豆,青椒 python -m app.main    # dev 下模拟识别到的食材
```

dev 键盘：`a` 开始荐菜、`1/2/3` 选菜、`d` 备好了、`n` 下一步、`b` 上一步、
`p` 停下、`c` 继续、`w` 看火、`e` 结束、`q` 退出。

## 纪律

1. **批次门槛制**：每批测试全绿才进下一批，不绿不合入。
2. **分层隔离**：`domain/` 零外部依赖；`runtime/` 不认识菜谱语义；Key 只进 `.env`。
3. **不冒充能力**：mock 一律显式标注；F7 检索失败不编造步骤（PRD C7/R9）。
