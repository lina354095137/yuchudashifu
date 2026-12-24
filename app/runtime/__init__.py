# 御厨大师傅 · runtime 层：设备 I/O（屏幕/音频/摄像头/触摸/计时），dev profile 用替身
# - screen.py  ：页面模型 + PNG 渲染（device 真屏在 B7 接 maix display）
# - timers.py  ：单调时钟倒计时，到点只提醒不推进
# - session.py ：session.json 原子写 + 断点恢复
# - touch.py   ：触摸/键盘 → 与语音同一套 Intent（架构 D8）
