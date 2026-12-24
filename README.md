# 御厨大师傅 · 板端主应用（yuchu/）

松果 CAM（MaixCAM2）「御厨大师傅」的板端 Python 服务。技术方案依据 `../yuchu-dashifu/02-architecture/architecture.md`；分批开发规划见 `../开发进度规划-v1.md`。

## 批次进度

- [x] **B0 工程骨架与基线**（当前）
- [ ] B1 菜谱数据层与荐菜匹配
- [ ] B2 状态机 + 指令词表 + 话术
- [ ] B3 F7 联网找做法（Mock → 博查）
- [ ] B4 dev 运行时（屏幕渲染 / 计时 / 会话恢复）
- [ ] B5 语音链路（MiniCPM-o Realtime + 工具分发）
- [ ] B6 视觉链路（MiniCPM-V 食材识别 / 看火单帧）
- [ ] B7 真机部署 + 探针回填
- [ ] B8 联调 + 断网降级 + 演示彩排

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

## 本机运行（B0）

需 Python 3.10+（板端 Ubuntu 22.04 自带 3.10；本机 3.11 验证通过）：

```bash
cd yuchu
python -m pip install pytest        # B0 仅此一项必需
python -m pytest                    # 测试必须全绿
python -m app.main                  # 启动骨架（dev profile，纯本地）
```

## 纪律

1. **批次门槛制**：每批测试全绿才进下一批，不绿不合入。
2. **分层隔离**：`domain/` 零外部依赖；`runtime/` 不认识菜谱语义；Key 只进 `.env`。
3. **不冒充能力**：mock 一律显式标注；F7 检索失败不编造步骤（PRD C7/R9）。
