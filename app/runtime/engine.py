#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 运行时编排（B7）。

职责只有一个：**把状态机吐出的副作用真正执行掉**，并把外部世界的事件喂回状态机。
它不含任何硬件代码（屏幕/喇叭/网络都以可注入对象传入），因此本机可全测：

    FSM --effects--> Engine --show--> Screen / DeviceScreen
                           --speak--> SpeechQueue
                           --start_timer--> TimerService
                           --persist--> session.json
                           --start_sourcing--> 检索线程（完成时 engine.post 事件）

刚性约束（与 B2 一致，engine 不越权）：
- engine 从不修改 step_i，只执行状态机的指令；
- 视觉/检索结果只作为**事件**回灌，是否改状态由状态机决定；
- 任何硬件异常都不得中断主循环（屏幕失败只记日志，网络失败走 WebDraftFailed）。
"""
from __future__ import annotations

import queue
from typing import Callable, Optional

from ..domain.fsm import CookingFSM
from ..domain.scripts import Scripts, trim_period
from ..events import Intent, State, UserIntent
from .screen import PageModel
from .session import restore_into, save_from


class Engine:
    """状态机 + 外设的最小闭环。线程安全边界：`post()` 可在任意线程调用。"""

    def __init__(self, fsm: CookingFSM, *, library=None, screen=None, speech=None,
                 timers=None, session_path=None, sourcing: Optional[Callable] = None,
                 vision: Optional[Callable] = None, camera: Optional[Callable] = None,
                 inject: Optional[Callable] = None,
                 close_session: Optional[Callable] = None,
                 battery: Optional[Callable] = None,
                 logger: Optional[Callable] = None) -> None:
        self.fsm = fsm
        self.library = library
        self.screen = screen
        self.speech = speech
        self.timers = timers
        self.session_path = session_path
        self._sourcing = sourcing
        self._vision = vision
        self._camera = camera
        self._inject = inject
        self._close_session = close_session
        self._battery = battery          # 可选：电量百分比读取器（板端读 sysfs）
        self._log = logger or (lambda msg: None)

        self.page: str = "idle"
        self.page_data: dict = {}
        self.camera_off: bool = False
        self.preview: Optional[bytes] = None     # 最近一帧镜头画面（JPEG）
        self._preview_dirty: bool = False
        self.voice_off: bool = False             # 无 Key 时顶栏如实标「语音未开」
        self._events: "queue.Queue" = queue.Queue()
        self._last_timer_sec: Optional[int] = None
        self.model: Optional[PageModel] = None
        self.effects_seen: list = []

    # ------------------------------------------------------------------
    # 启动 / 恢复
    # ------------------------------------------------------------------
    def start(self) -> bool:
        """恢复上次会话并画出第一屏。返回是否真的续上了上次的做菜进度。"""
        restored = False
        if self.session_path:
            try:
                restored = restore_into(self.fsm, self.session_path, self.library)
            except Exception as e:      # 会话损坏不阻塞开机
                self._log("会话恢复失败（按新会话开始）：%s" % e)
                restored = False
        self.camera_off = bool(self.fsm.snapshot().get("camera_off_by_user"))
        if getattr(self.fsm, "disclaimer_pending", False):
            # A2 首次开机免责：确认前停在这一页，不进做菜流程
            self.show("disclaimer")
            return restored
        self.show(self._home_page(), self._home_data())
        if restored and self.fsm.recipe is not None:
            step = self.fsm.current_step()
            if step is not None:
                self.say(Scripts.fill(Scripts.RESUMED, idx=step.idx,
                                      instruction=trim_period(step.instruction)))
                self.show("cooking", self._cooking_data(step))
        return restored

    def _home_page(self) -> str:
        st = self.fsm.state
        if st in (State.PREP,):
            return "prep"
        if st in (State.COOKING, State.PAUSED, State.WATCH_FIRE, State.RESCUE):
            return "cooking" if st == State.COOKING else "paused"
        if st == State.DONE:
            return "done"
        return "idle"

    def _home_data(self) -> dict:
        st = self.fsm.state
        recipe = self.fsm.recipe
        if recipe is None:
            return {}
        if st == State.PREP:
            return {"name": recipe.name,
                    "ingredients": ["%s %s" % (i.name, i.amount) for i in recipe.ingredients],
                    "prep_steps": list(recipe.prep_steps)}
        step = self.fsm.current_step()
        if step is not None:
            return self._cooking_data(step)
        return {}

    def _cooking_data(self, step) -> dict:
        return {"step": step.idx, "total": self.fsm.total_steps(),
                "text": step.instruction, "governor": step.fire_hint or "",
                "duration": step.duration_sec or 0, "done_cue": step.done_cue or ""}

    # ------------------------------------------------------------------
    # 事件入口
    # ------------------------------------------------------------------
    def post(self, event) -> None:
        """线程安全：检索/视觉线程完成后把事件投进来，由主循环 drain。"""
        self._events.put(event)

    def drain_async(self, limit: int = 8) -> int:
        n = 0
        while n < limit:
            try:
                ev = self._events.get_nowait()
            except queue.Empty:
                break
            # 线程回投的事件必须留痕：页面莫名跳转时，靠这行才能知道是谁改的
            self._log("异步事件 %s%s" % (type(ev).__name__, self._describe(ev)))
            self.send(ev)
            n += 1
        return n

    @staticmethod
    def _describe(ev) -> str:
        reason = getattr(ev, "reason", None)
        if reason is not None:
            return "（%s）" % reason
        intent = getattr(ev, "intent", None)
        if intent is not None:
            return "（%s%s）" % (getattr(intent, "value", intent),
                                ("：" + str(ev.args.get("name"))) if getattr(ev, "args", None) else "")
        return ""

    def send(self, event) -> list:
        """把事件交给状态机，并执行它产生的副作用。"""
        return self._run(self.fsm.handle(event))

    def intent(self, it: UserIntent) -> list:
        kind = getattr(it, "intent", None)
        if kind == Intent.CAMERA_OFF:
            self.camera_off = True       # 只有用户亲口/亲手关，才置这个状态
            self.preview = None          # 并立刻清掉画面（隐私）
            return self.send(it)
        if kind == Intent.CAMERA_ON:
            self.camera_off = False
            effects = self.send(it)
            if self.page == "camera_off":
                # 之前停在「摄像头已关」页：开摄像头后必须回到当前状态对应的页面，
                # 否则屏幕一直显示“摄像头已关”，用户以为没打开（真机 12/29）
                self.show(self._home_page(), self._home_data())
            return effects
        return self.send(it)

    def _run(self, effects) -> list:
        effects = list(effects or ())
        for e in effects:
            self.effects_seen.append(e)
            try:
                self._apply(e)
            except Exception as err:     # 单个副作用失败不能拖垮主循环
                self._log("副作用 %s 执行失败：%s" % (getattr(e, "kind", "?"), err))
        # A2 首次开机免责确认后（语音/触摸都走这里）：离开免责页回到当前状态对应页面
        if self.page == "disclaimer" and not getattr(self.fsm, "disclaimer_pending", False):
            self.show(self._home_page(), self._home_data())
        return effects

    # ------------------------------------------------------------------
    # 副作用执行
    # ------------------------------------------------------------------
    def _apply(self, e) -> None:
        kind = e.kind
        if kind == "show":
            self.show(e.page, e.data)
        elif kind == "speak":
            self.say(e.text, priority=e.priority, interruptible=e.interruptible)
        elif kind == "play_wav":
            if self.speech is not None:
                self.speech.play_wav(e.text, priority=e.priority)
        elif kind == "start_timer":
            if self.timers is not None:
                self.timers.start(e.seconds, step_idx=int(e.data.get("step_idx", 0) or 0))
                self._last_timer_sec = self.timers.remaining
                self._render()
        elif kind == "stop_timer":
            if self.timers is not None:
                self.timers.stop()
                self._last_timer_sec = None
        elif kind == "persist":
            self.persist()
        elif kind == "open_camera":
            self.camera_off = False
            if self._camera is not None:
                self._camera(True, e.text)
        elif kind == "close_camera":
            # 抓完就关摄像头是正常流程，**不代表用户关了摄像头**：
            # 这里不改 camera_off，否则顶栏会一直显示"摄像头 关"（真机踩过）。
            if self._camera is not None:
                self._camera(False, e.text)
        elif kind == "start_sourcing":
            if self._sourcing is not None:
                self._sourcing(e.text)
            else:
                self._log("未配置检索服务，联网找做法不可用：%s" % e.text)
        elif kind == "run_vision":
            if self._vision is not None:
                self._vision(e.text, e.data)
        elif kind == "inject_model":
            if self._inject is not None:
                self._inject(e.text)
        elif kind == "close_session":
            if self._close_session is not None:
                self._close_session()

    # ------------------------------------------------------------------
    # 输出
    # ------------------------------------------------------------------
    def say(self, text: str, priority: int = 0, interruptible: bool = True) -> None:
        if not text:
            return
        if self.speech is not None:
            self.speech.say(text, priority=priority, interruptible=interruptible)
        else:
            self._log("[说] %s" % text)

    def show(self, page: str, data: Optional[dict] = None) -> Optional[PageModel]:
        self.page = page
        self.page_data = dict(data or {})
        # 远端排障用：屏幕看不看得见是一回事，日志必须能证明页面确实变了
        self._log("页面 → %s%s" % (page, (" · " + str(self.page_data.get("name", "")))
                                  if self.page_data.get("name") else ""))
        return self._render()

    def set_preview(self, jpeg: Optional[bytes]) -> None:
        """记下「刚抓到的那一帧」，由主循环下一拍贴到屏幕上。

        线程安全：视觉线程只写字段+置脏标记，**不直接碰屏幕**；
        真正 show 永远在主循环（避免多线程抢 VO）。
        """
        self.preview = jpeg or None
        self._preview_dirty = True
        if self.preview:
            self._log("镜头画面已就绪（%d 字节）" % len(self.preview))
        else:
            self._log("镜头画面已撤下")

    def _render(self) -> Optional[PageModel]:
        if self.screen is None:
            return None
        flags = {"camera_off": self.camera_off, "offline": not self.fsm.online,
                 "preview": self.preview, "voice_off": self.voice_off}
        if self.timers is not None and self.fsm.state == State.COOKING:
            flags["timer_sec"] = self.timers.remaining
        if self._battery is not None:
            try:
                flags["battery_pct"] = self._battery()
            except Exception:
                flags["battery_pct"] = None
        # 做菜/完成页需要菜名（纯展示字段，不改状态机任何数据）
        data = dict(self.page_data)
        if self.fsm.recipe is not None and self.page in ("cooking", "done", "paused"):
            data.setdefault("name", self.fsm.recipe.name)
        self._preview_dirty = False
        self.model = self.screen.render(self.page, data, **flags)
        return self.model

    def persist(self) -> bool:
        if not self.session_path:
            return False
        try:
            return save_from(self.fsm, self.session_path)
        except Exception as e:
            self._log("会话保存失败：%s" % e)
            return False

    # ------------------------------------------------------------------
    # 心跳
    # ------------------------------------------------------------------
    def tick(self) -> bool:
        """主循环每轮调用：收异步事件、驱动计时、按秒刷新倒计时。返回是否有变化。"""
        changed = self.drain_async() > 0
        if self._preview_dirty:
            self._render()
            changed = True
        if self.timers is not None:
            fired = self.timers.tick()
            if fired is not None:
                self._run(self.fsm.handle(fired))
                changed = True
            remaining = self.timers.remaining
            if remaining != self._last_timer_sec:
                self._last_timer_sec = remaining
                if self.fsm.state == State.COOKING:
                    self._render()
                    changed = True
        return changed

    def new_dish_intent(self, name: str) -> list:
        return self.intent(UserIntent(Intent.NEW_DISH, {"name": name}, origin="text"))
