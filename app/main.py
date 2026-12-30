#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 主运行时装配入口（B7）。

装配顺序（架构 §6.3）：
    配置 → 菜谱库 → 屏幕（dev=PNG / device=真屏）→ 播报 → 计时 → 状态机 → 编排器 Engine
         → 触摸（device）/ 键盘（dev）→ 语音线程（有 Key 才起）→ 主循环

两种 profile：
    python -m app.main                 # dev：本机 PNG + 键盘，无需 Key、无硬件
    python -m app.main --profile device # 板端：真屏 + 触摸（服务里已设 YQ_PROFILE=device）
    python -m app.main --self-test      # 无人值守自检：把一道本地菜从头走到完成

铁律：
- 没有 Key 就不假装有语音：屏幕与触摸照常可用，日志明说「语音未配置」；
- 摄像头只在「看菜/看火」时开一次抓一帧，抓完立刻关（隐私）；
- 任何外设失败都只记日志，不中断做菜流程。
"""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from .config import AppConfig, ConfigError, find_env_file, load_config
from .domain.fsm import CookingFSM
from .domain.recipes import RecipeLibrary, load_library
from .dialogue.speech import SpeechPlayer
from .events import Intent, RecommendReady, UserIntent, VisionReady
from .runtime.engine import Engine
from .runtime.screen import Screen, font_looks_cjk
from .runtime.timers import TimerService
from .runtime.touch import KEY_INTENTS, TouchMapper, key_to_intent

logger = logging.getLogger("yuchu")
START_TS = time.monotonic()


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stderr,
    )


def build_startup_summary(cfg: AppConfig) -> str:
    """启动摘要。铁律：不打印任何 Key 明文。"""
    bocha_state = "已配置" if cfg.bocha_api_key else "未配置"
    model_key_state = "已配置" if cfg.api_key else "未配置"
    return (
        "御厨大师傅启动 | profile=%s | offline=%s | api_base=%s"
        " | 视觉=%s | 文本=%s | 实时语音=%s | 模型Key=%s | 博查Key=%s"
        % (cfg.profile, "是" if cfg.offline else "否", cfg.api_base,
           cfg.model_v, cfg.model_text, cfg.model_o, model_key_state, bocha_state)
    )


def _log(msg: str) -> None:
    logger.info(msg)


# --------------------------------------------------------------------------
# 公共装配
# --------------------------------------------------------------------------
def load_recipe_library(cfg: AppConfig) -> RecipeLibrary:
    lib = load_library(cfg.recipe_dir)
    if len(lib) == 0:
        _log("警告：菜谱库为空（%s），选菜与做菜将无法进行" % cfg.recipe_dir)
    return lib


def make_sourcing_service(cfg: AppConfig, library: RecipeLibrary, engine_holder: dict):
    """F7：联网找做法。跑在后台线程，结果以事件回投主循环（不阻塞屏幕）。"""
    from .services.search_providers import make_search_provider
    from .services.text_llm import make_text_llm
    from .services.web_recipe import WebRecipeService, fetch_draft_event
    from .events import WebDraftFailed

    def worker(dish: str) -> None:
        engine = engine_holder.get("engine")
        t0 = time.monotonic()
        try:
            if cfg.offline:
                from .services.web_recipe import local_fallbacks
                ev = WebDraftFailed(reason="现在没网", fallbacks=tuple(local_fallbacks(library, dish)))
            else:
                service = WebRecipeService(make_search_provider(cfg), make_text_llm(cfg))
                ev = fetch_draft_event(service, dish, library)
        except Exception as e:      # 网络/服务异常一律回退，不编造
            from .services.web_recipe import local_fallbacks
            _log("联网找做法失败：%s" % e)
            ev = WebDraftFailed(reason=str(e), fallbacks=tuple(local_fallbacks(library, dish)))
        # 失败原因必须落日志：否则只看得到「页面跳回荐菜」，查不出为什么
        spent = time.monotonic() - t0
        if isinstance(ev, WebDraftFailed):
            _log("联网找做法未成功（%.1fs）：%s" % (spent, ev.reason))
        else:
            _log("联网找做法成功（%.1fs）" % spent)
        if engine is not None:
            engine.post(ev)

    def start(dish: str) -> None:
        _log("开始联网找做法：%s" % dish)
        threading.Thread(target=worker, args=(dish,), name="yq-sourcing", daemon=True).start()

    return start


def make_vision_hooks(cfg: AppConfig, library: RecipeLibrary, engine_holder: dict,
                      camera, logger_fn=_log, vlm=None):
    """F1/F5：看菜荐菜与看火。都在线程里做，结果回投事件。"""
    from .vision.ingredients import recognize as recognize_ingredients
    from .vision.vlm import make_vlm
    from .vision.wok import inspect as inspect_wok

    vlm = vlm if vlm is not None else make_vlm(cfg)

    def _dev_ingredients() -> tuple:
        raw = os.environ.get("YQ_DEV_INGREDIENTS", "")
        return tuple(x.strip() for x in raw.split(",") if x.strip())

    def recommend_job() -> None:
        engine = engine_holder.get("engine")
        if engine is None:
            return
        names: tuple = ()
        if camera is not None:
            jpeg = camera.capture_jpeg()
            if jpeg:
                engine.set_preview(jpeg)      # 先把画面贴上去，用户能看见"我看的是这个"
                try:
                    names = recognize_ingredients(vlm, jpeg).confident_names
                except Exception as e:
                    logger_fn("食材识别失败：%s" % e)
        if not names:
            names = _dev_ingredients()
        if not names:
            # B5 看不清：如实回空，交给状态机提示调整机位/光线后重看（不假装看见）
            logger_fn("没看清菜/没识别到食材：提示调整后重看")
            engine.post(RecommendReady(ingredients=(), recommendations=()))
            return
        recs = tuple(library.recommend(names, limit=3))
        if not recs:
            # B4 无匹配：如实说做不了，不拿招牌菜冒充
            logger_fn("看见的食材没有匹配菜：如实告知并给两条出路")
        engine.post(RecommendReady(ingredients=names, recommendations=recs))

    def vision_job(task: str, payload: dict) -> None:
        engine = engine_holder.get("engine")
        if engine is None or camera is None:
            return
        jpeg = camera.capture_jpeg()
        if not jpeg:
            logger_fn("看火失败：没抓到画面")
            engine.post(VisionReady(kind=task, visible=False, advice="", confidence="low"))
            return
        engine.set_preview(jpeg)
        try:
            finding = inspect_wok(vlm, jpeg, symptom=str(payload.get("symptom") or ""))
            # 视觉结果必须落日志：否则只看得到「设备说火开着」，查不出是视觉模型判的还是
            # 实时模型自己瞎猜的（真机 12/29）
            logger_fn("看火结果：visible=%s confidence=%s findings=%s advice=%s%s" % (
                finding.visible, finding.confidence, "｜".join(finding.findings),
                finding.advice, ("（%s）" % finding.note) if finding.note else ""))
            engine.post(VisionReady(**finding.to_vision_kwargs(task)))
        except Exception as e:
            logger_fn("看火失败：%s" % e)
            engine.post(VisionReady(kind=task, visible=False, advice="", confidence="low"))

    def on_camera(open_flag: bool, reason: str) -> None:
        if not open_flag:
            return
        if reason == "recommend":
            threading.Thread(target=recommend_job, name="yq-vision-rec", daemon=True).start()
        elif reason == "user":
            # 真机 12/29：用户说「开摄像头」/开镜头时这里什么都不做，屏幕也不变，
            # 用户以为摄像头没打开。改成立刻抓一帧贴上屏（仍是召唤式单帧，不常开）。
            def snap() -> None:
                engine = engine_holder.get("engine")
                if engine is None or camera is None:
                    logger_fn("摄像头打开失败：未配置摄像头")
                    return
                jpeg = camera.capture_jpeg()
                if jpeg:
                    engine.set_preview(jpeg)
                    logger_fn("摄像头已打开（用户指令，抓了一帧）")
                else:
                    logger_fn("摄像头打开失败：没抓到画面")
            threading.Thread(target=snap, name="yq-camera-user", daemon=True).start()

    def on_vision(task: str, payload: dict) -> None:
        threading.Thread(target=vision_job, args=(task, dict(payload or {})),
                         name="yq-vision-%s" % task, daemon=True).start()

    return on_camera, on_vision


def build_engine(cfg: AppConfig, library: RecipeLibrary, screen, speech, timers,
                 camera=None, battery=None, with_vision: bool = True) -> Engine:
    fsm = CookingFSM(online=not cfg.offline, library=library, disclaimer_acked=False)
    holder: dict = {}
    if with_vision:
        on_camera, on_vision = make_vision_hooks(cfg, library, holder, camera)
    else:
        # 无人值守自检不需要真实视觉线程：避免异步 RecommendReady 自检结果互相覆盖
        on_camera = on_vision = None
    engine = Engine(
        fsm, library=library, screen=screen, speech=speech, timers=timers,
        session_path=cfg.session_path,
        sourcing=make_sourcing_service(cfg, library, holder),
        vision=on_vision, camera=on_camera,
        battery=battery,
        logger=_log)
    holder["engine"] = engine
    return engine


def make_device_speech(speaker, cache_dir=None, tts_queue=None) -> SpeechPlayer:
    """真机播报后端：有 TTS 就本地合成出声，没有就只落日志；WAV 直接播。"""

    def backend(kind: str, path: str, gain: float, text: str, interruptible: bool) -> None:
        if kind == "wav" and path:
            speaker.play_file(path)
        elif text and tts_queue is not None:
            tts_queue.say(text)
        elif text:
            _log("[说] %s" % text)

    return SpeechPlayer(backend=backend, cache_dir=cache_dir, volume=1)


# --------------------------------------------------------------------------
# device：真屏 + 触摸主循环
# --------------------------------------------------------------------------
def run_device(cfg: AppConfig) -> int:
    from .runtime.camera_device import CameraSource
    from .runtime.display_device import DeviceScreen, open_maix_display
    from .runtime.audio_device import StreamSpeaker
    from .runtime.touch_device import TouchReader

    library = load_recipe_library(cfg)

    disp = None
    for attempt in range(3):
        try:
            disp = open_maix_display()
            break
        except RuntimeError as e:
            _log("打开屏幕失败（第 %d 次）：%s" % (attempt + 1, e))
            time.sleep(1.0)
    if disp is None:
        _log("屏幕不可用，放弃启动（请确认 launcher 已停止）")
        return 3

    screen = DeviceScreen(disp)
    font_path = screen.fonts.get("body").path
    if not font_looks_cjk(font_path):
        _log("警告：当前字体不像中文字体（%s），屏幕上可能出现方块；"
             "可用 YQ_FONT_PATH 指定 /maixapp/share/font/SourceHanSansCN-Regular.otf" % font_path)
    else:
        _log("字体：%s" % font_path)
    audio_io = None
    speaker = None
    if cfg.api_key:
        # 真机（12/29）：实时会话的官方 AudioIO 用 aplay 长期独占 plughw:0,1；
        # 本地 TTS 另起 aplay 会 Device or resource busy（stderr 被吞），播报完全没声。
        # 所以共用同一个官方 Speaker（同一条 aplay，还进 AEC 远端参考）。
        try:
            from .dialogue.voice_loop import load_audio_io
            from .runtime.audio_device import AudioIOWavPlayer
            audio_io = load_audio_io()
            speaker = AudioIOWavPlayer(audio_io, logger=_log)
            _log("本地播报复用官方 AudioIO 扬声器")
        except Exception as e:
            _log("官方 AudioIO 不可用（%s），本地播报改用独立 aplay" % e)
            audio_io = None
    if speaker is None:
        speaker = StreamSpeaker(logger=_log)
    tts_queue = None
    if cfg.api_key:
        # 状态机自己的话（步骤/到点/提醒）由本地 VoxCPM2 合成出声，不依赖模型
        from .dialogue.tts import TtsQueue, VoxCPM2TTS
        tts = VoxCPM2TTS(cfg.api_key)
        if tts.voice_tag:
            _log("本地播报使用固定参考音色（指纹 %s）" % tts.voice_tag)
        else:
            _log("警告：未找到参考音色文件，本地播报音色会每句随机变化")
        tts_queue = TtsQueue(tts, speaker,
                             cache_dir=Path(cfg.session_path).parent / "wav" / "tts",
                             logger=_log)
    speech = make_device_speech(speaker, cache_dir=Path(cfg.session_path).parent / "wav",
                                tts_queue=tts_queue)
    timers = TimerService()
    camera = CameraSource(logger=_log)

    def read_battery():
        """读板载电量（MaixCAM2 实测有 cw2015-battery）；读不到返回 None，不编数字。"""
        for path in ("/sys/class/power_supply/cw2015-battery/capacity",):
            try:
                with open(path, "r") as fh:
                    return int(fh.read().strip())
            except Exception:
                continue
        return None

    engine = build_engine(cfg, library, screen, speech, timers, camera=camera,
                          battery=read_battery)

    resumed = engine.start()
    _log("首屏就绪，用时 %.1fs%s" % (time.monotonic() - START_TS,
                                  ("（已续上上次进度）" if resumed else "")))

    from maix import touchscreen

    mapper = TouchMapper()
    reader = TouchReader(touchscreen.TouchScreen(), mapper)

    voice_state = None
    click_wav = None
    if cfg.api_key:
        from .dialogue.voice_loop import start_voice_thread
        voice_state = start_voice_thread(
            engine, cfg, library, logger=_log, audio_io=audio_io,
            tts_gate=getattr(speaker, "busy", None))
        _log("语音线程已启动（全双工）")
    else:
        # 触摸模式没有任何语音反馈，点一下给一声「嗒」，让用户知道点到了
        from .runtime.audio_device import make_click_wav
        click_path = Path(cfg.session_path).parent / "wav" / "click.wav"
        click_wav = str(click_path) if make_click_wav(click_path, gain=0.8,
                                                      ms=300, lead_ms=200) else None
        engine.voice_off = True
        engine.show(engine.page, engine.page_data)      # 让「语音未开」角标立刻出现
        _log("语音未配置（YQ_API_KEY 缺失）：触摸模式，点击有提示音；点开后有镜头画面")

    # 新版 UI（无图版）不再显示镜头预览框：去掉荐菜页每 2 秒一帧的实时抓图，
    # 摄像头只在识别/看火/用户开镜头时按需抓一帧，减少对麦克风采集的抢占。
    voice_obj = None

    try:
        while True:
            mapper.bind(engine.model)
            intent = reader.poll()
            if intent is not None:
                _log("触摸 → %s" % intent.intent.value)
                if click_wav:
                    ok = speaker.play_file(click_wav)
                    if not ok:
                        _log("提示音播放失败（检查 aplay 与音量）")
                engine.intent(intent)
            engine.tick()
            speech.flush(limit=4)
            time.sleep(0.02)
    except KeyboardInterrupt:
        _log("收到退出信号")
    finally:
        if voice_state and voice_state.get("loop") and voice_state.get("stop"):
            stop = voice_state["stop"]
            try:
                voice_state["loop"].call_soon_threadsafe(stop.set)
            except Exception:
                pass
        speaker.close()
        if tts_queue is not None:
            tts_queue.close()
        screen.close()
    return 0


# --------------------------------------------------------------------------
# dev：本机 PNG + 键盘
# --------------------------------------------------------------------------
def run_dev(cfg: AppConfig) -> int:
    library = load_recipe_library(cfg)
    out = Path("run/screens")
    screen = Screen(out, enabled=True)
    timers = TimerService()
    speech = SpeechPlayer()
    engine = build_engine(cfg, library, screen, speech, timers, camera=None)
    engine.start()
    _log("dev 模式：页面渲染到 %s；键盘 z=知道了 a=开始 n=下一步 b=上一步 d=备好 y=确认 1-3=选菜 q=退出"
         % out.resolve())

    keys: "queue.Queue" = queue.Queue()

    def reader() -> None:
        while True:
            try:
                line = input()
            except (EOFError, OSError):   # 无终端 / 管道关闭：直接退出，不空转
                keys.put("q")
                return
            if not line:
                continue
            keys.put(line)

    threading.Thread(target=reader, name="yq-kbd", daemon=True).start()

    while True:
        try:
            k = keys.get_nowait()
        except queue.Empty:
            k = ""
        if k:
            if k[0] in ("q", "Q"):
                break
            if k[0] == "a":
                engine.intent(UserIntent(Intent.START_RECOMMEND, origin="text"))
            elif k[0] == "x":
                engine.intent(UserIntent(Intent.END, origin="text"))
            elif k[0] in KEY_INTENTS:
                it = key_to_intent(k)
                if it is not None:
                    engine.intent(it)
            elif len(k) > 1:
                engine.new_dish_intent(k.strip())
            print("  状态=%s 步骤=%d/%d 页面=%s" % (
                engine.fsm.state.value, engine.fsm.step_index + 1,
                engine.fsm.total_steps(), engine.page))
        engine.tick()
        speech.flush(limit=4)
        time.sleep(0.03)
    return 0


# --------------------------------------------------------------------------
# 无人值守自检：把一道本地菜从头走到完成（上板验证用）
# --------------------------------------------------------------------------
def self_test(cfg: AppConfig) -> int:
    from .runtime.display_device import DeviceScreen, open_maix_display
    from .runtime.audio_device import StreamSpeaker

    library = load_recipe_library(cfg)
    out_dir = Path(cfg.session_path).parent / "screens"
    out_dir.mkdir(parents=True, exist_ok=True)

    screen = None
    speaker = None
    if cfg.profile == "device":
        screen = DeviceScreen(open_maix_display())
        speaker = StreamSpeaker(logger=_log)
        speech = make_device_speech(speaker, cache_dir=out_dir)
    else:
        screen = Screen(out_dir)
        speech = SpeechPlayer()
    timers = TimerService()
    engine = build_engine(cfg, library, screen, speech, timers, camera=None,
                          with_vision=False)
    # 自检必须从干净状态走：不恢复上次会话（残留的 DONE/COOKING 会让自检失败），
    # 也不要把自检过程写进正式 run/session.json 覆盖用户进度
    engine.session_path = None

    recipe = library.all()[0]
    steps: list = []

    def step(name: str, ev=None) -> None:
        steps.append(name)
        if ev is not None:
            engine.send(ev)
        engine.tick()
        _log("自检 %-18s → 状态=%s 步骤=%d/%d 页面=%s" % (
            name, engine.fsm.state.value, engine.fsm.step_index + 1,
            engine.fsm.total_steps(), engine.page))

    engine.start()
    if engine.fsm.disclaimer_pending:      # 首次开机先过免责页（自检自动点「知道了」）
        step("免责确认", UserIntent(Intent.ACK_DISCLAIMER, origin="text"))
    step("开始荐菜", UserIntent(Intent.START_RECOMMEND, origin="text"))
    step("选菜", RecommendReady(ingredients=tuple(i.name for i in recipe.ingredients),
                               recommendations=tuple(library.recommend(
                                   [i.name for i in recipe.ingredients], limit=1))))
    step("选中第1道", UserIntent(Intent.SELECT_DISH, {"index": 1}, origin="text"))
    step("备料完成", UserIntent(Intent.PREP_DONE, origin="text"))
    guard = 0
    while engine.fsm.state.value == "COOKING" and guard < 20:
        step("下一步%d" % (guard + 1), UserIntent(Intent.NEXT, origin="text"))
        guard += 1
    ok = engine.fsm.state.value == "DONE" and guard == len(recipe.steps)
    step("结束", UserIntent(Intent.END, origin="text"))

    if speaker is not None:
        speaker.close()
    print("自检结果：%s（菜：%s，走了 %d/%d 步）" % (
        "通过" if ok else "失败", recipe.name, guard, len(recipe.steps)))
    print("页面快照目录：%s" % out_dir)
    return 0 if ok else 1


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def main(argv: Optional[list] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--profile" in argv:
        i = argv.index("--profile")
        if i + 1 < len(argv):
            os.environ["YQ_PROFILE"] = argv[i + 1]
            del argv[i:i + 2]

    try:
        cfg = load_config(env=os.environ, env_file=find_env_file())
    except ConfigError as e:
        print("[配置错误] %s" % e, file=sys.stderr)
        return 2

    setup_logging(cfg.log_level)
    logger.info(build_startup_summary(cfg))
    if cfg.env_file_used:
        logger.info("已加载 .env：%s（值不打印）", cfg.env_file_used)
    if cfg.offline:
        logger.info("YQ_OFFLINE=1：纯本地链路，云端能力关闭")

    if "--self-test" in argv:
        return self_test(cfg)
    if "--check" in argv:
        logger.info("自检模式：配置与导入正常，不启动硬件")
        return 0
    if cfg.profile == "device":
        return run_device(cfg)
    return run_dev(cfg)


if __name__ == "__main__":
    sys.exit(main())
