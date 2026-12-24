# 御厨大师傅 · dialogue 层：实时语音（全双工）/ 指令分发 / 播报队列
# - realtime_o.py：MiniCPM-o 实时协议（以板端官方套件实读为准，含状态机与传输）
# - tools.py     ：<<CMD:xxx>> 指令标记解析 + 工具注册表，分发到状态机
# - speech.py    ：播报队列（可打断 / 三档音量 / 告警优先）
#
# 与规划文档的偏差（验收时以此为准）：
# 板端协议没有 tool-call 通道，也没有独立 ASR/TTS 接口——ASR 在 o 模型内部完成，
# TTS 由板端 VoxCPM 套件承担。因此本层不提供 asr.py / tts.py 的假实现，
# 只保留 speech.py 的播报队列接口；B7 接真机时把播放后端换成 maix Player 即可。
