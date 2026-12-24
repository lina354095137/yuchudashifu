#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 烹饪状态机（B2，全项目确定性核心）。

刚性规则（代码里由断言 + 单测保证，架构 §5.2 / PRD §5.2）：
1. step_i **只能**被 NEXT / BACK / SKIP 三个意图改变；视觉结果只产生播报；
2. SOURCING / CONFIRM 期间 NEXT 一律无效（未确认不得开始指导，C7）；
3. 旁路态（WATCH_FIRE / RESCUE / PAUSED）同一时刻最多一个，进出都保留原 step_i；
4. 每次状态变更写一次 persist（上层落 session.json，原子替换）；
5. 断网是**能力开关**不是独占状态（D5），不丢上下文；
6. PAUSED 恢复只回到原步，**不推进**。

本文件零 I/O、零硬件、零网络依赖，x86 可全量单测。
"""
from __future__ import annotations

from typing import Any, Optional

from ..events import (
    IdleTick,
    Intent,
    NetChanged,
    RecommendReady,
    DishSelected,
    Effect,
    State,
    TimerFired,
    UserIntent,
    VisionReady,
    WebDraftFailed,
    WebDraftReady,
    close_camera,
    inject_model,
    open_camera,
    persist,
    play_wav,
    run_vision,
    show,
    speak,
    start_sourcing,
    start_timer,
    stop_timer,
)
from .scripts import Scripts, fmt_duration, format_recommendation, format_step_line, trim_period

MAX_INGREDIENT_VOICE = 3  # 荐菜播报最多念几道


class CookingFSM:
    """烹饪状态机。handle(ev) -> list[Effect]，副作用由上层统一执行。"""

    def __init__(self, online: bool = True):
        self._state: State = State.IDLE
        self._recipe: Any = None
        self._step_i: int = 0          # 0-based
        self._paused_from: Optional[State] = None
        self._bypass_from: Optional[State] = None   # 旁路前状态
        self._online: bool = online
        self._camera_on: bool = False
        self._volume: int = 1          # 0/1/2 三档
        self._recommendations: tuple = ()
        self._last_ingredients: tuple = ()
        self._draft: Any = None
        self._wake_done: bool = False
        self._camera_off_by_user: bool = False

    # ------------------------------------------------------------------
    # 只读
    # ------------------------------------------------------------------
    @property
    def state(self) -> State:
        return self._state

    @property
    def step_index(self) -> int:
        return self._step_i

    @property
    def recipe(self):
        return self._recipe

    @property
    def online(self) -> bool:
        return self._online

    @property
    def camera_on(self) -> bool:
        return self._camera_on

    def total_steps(self) -> int:
        return len(self._recipe.steps) if self._recipe else 0

    def current_step(self):
        if not self._recipe or not self._recipe.steps:
            return None
        if 0 <= self._step_i < len(self._recipe.steps):
            return self._recipe.steps[self._step_i]
        return None

    # ------------------------------------------------------------------
    # 快照 / 恢复（断点续做，PRD §7 可靠性）
    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        return {
            "state": self._state.value,
            "recipe_id": self._recipe.recipe_id if self._recipe else None,
            "step_i": self._step_i,
            "paused_from": self._paused_from.value if self._paused_from else None,
            "bypass_from": self._bypass_from.value if self._bypass_from else None,
            "online": self._online,
            "volume": self._volume,
            "camera_off_by_user": self._camera_off_by_user,
        }

    def restore(self, snap: Optional[dict], library=None) -> bool:
        """恢复会话。菜谱已不在库中或快照非法 → 回 IDLE 并返回 False（如实告知重来）。"""
        if not snap or not isinstance(snap, dict):
            return False
        try:
            state = State(snap.get("state", "IDLE"))
        except ValueError:
            return False
        rid = snap.get("recipe_id")
        recipe = None
        if rid and library is not None:
            recipe = next((r for r in library.all() if r.recipe_id == rid), None)
            if recipe is None:
                return False   # 菜谱丢失：明确重来，不臆测
        step_i = int(snap.get("step_i", 0) or 0)
        if recipe is not None and not (0 <= step_i < len(recipe.steps)):
            return False
        self._recipe = recipe
        self._step_i = step_i if recipe is not None else 0
        self._state = state if recipe is not None or state in (State.IDLE, State.RECOMMEND) else State.IDLE
        self._online = bool(snap.get("online", True))
        self._volume = int(snap.get("volume", 1) or 1)
        self._camera_off_by_user = bool(snap.get("camera_off_by_user", False))
        try:
            self._paused_from = State(snap["paused_from"]) if snap.get("paused_from") else None
            self._bypass_from = State(snap["bypass_from"]) if snap.get("bypass_from") else None
        except ValueError:
            self._paused_from = self._bypass_from = None
        return True

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------
    def handle(self, ev) -> list:
        if isinstance(ev, UserIntent):
            return self._on_intent(ev)
        if isinstance(ev, RecommendReady):
            return self._on_recommend_ready(ev)
        if isinstance(ev, DishSelected):
            return self._on_dish_selected(ev)
        if isinstance(ev, WebDraftReady):
            return self._on_draft_ready(ev)
        if isinstance(ev, WebDraftFailed):
            return self._on_draft_failed(ev)
        if isinstance(ev, TimerFired):
            return self._on_timer_fired(ev)
        if isinstance(ev, VisionReady):
            return self._on_vision(ev)
        if isinstance(ev, NetChanged):
            return self._on_net(ev)
        if isinstance(ev, IdleTick):
            return self._on_idle_tick(ev)
        return []

    # ------------------------------------------------------------------
    # 意图分派（"好了"歧义按状态消解，PRD §3.10.2）
    # ------------------------------------------------------------------
    def _on_intent(self, ev: UserIntent) -> list:
        it = ev.intent
        st = self._state

        # ---- 全局意图：任何状态都可用 ----
        if it == Intent.REPEAT:
            return self._speak_current()
        if it == Intent.CAMERA_OFF:
            self._camera_on = False
            self._camera_off_by_user = True
            return [close_camera(), show("camera_off"), speak("摄像头关了。"), persist()]
        if it == Intent.CAMERA_ON:
            self._camera_on = True
            self._camera_off_by_user = False
            return [open_camera("user"), speak("摄像头开了。"), persist()]
        if it in (Intent.VOLUME_UP, Intent.VOLUME_DOWN):
            self._volume = max(0, min(2, self._volume + (1 if it == Intent.VOLUME_UP else -1)))
            return [speak("音量%d档。" % (self._volume + 1)), persist()]
        if it == Intent.END:
            return self._end_session()
        if it == Intent.PAUSE:
            # PRD §5.2：任意态 ⇄ PAUSED（PREP/COOKING/看火等都能先停一下）
            return self._pause()
        if it == Intent.NEW_DISH:
            return self._new_dish(ev.args.get("name", ""))

        # ---- NEXT 是最容易被误用的意图：按状态严格分流 ----
        if it == Intent.NEXT:
            return self._next_by_state()

        # ---- 状态相关 ----
        if st == State.IDLE:
            return self._idle_intent(it)
        if st == State.RECOMMEND:
            return self._recommend_intent(it, ev)
        if st in (State.SOURCING, State.CONFIRM):
            return self._sourcing_intent(it)
        if st == State.PREP:
            return self._prep_intent(it)
        if st == State.COOKING:
            return self._cooking_intent(it)
        if st == State.PAUSED:
            return self._paused_intent(it)
        if st == State.WATCH_FIRE:
            return self._watch_intent(it)
        if st == State.RESCUE:
            return self._rescue_intent(it)
        if st == State.DONE:
            return self._done_intent(it)
        return []

    # ---------------- NEXT：状态决定语义 ----------------
    def _next_by_state(self) -> list:
        st = self._state
        if st == State.PREP:
            return self._enter_cooking()
        if st == State.COOKING:
            return self._advance()
        if st == State.PAUSED:
            return self._resume()
        if st == State.WATCH_FIRE:
            return self._exit_bypass(Scripts.fill(Scripts.FIRE_EXIT, idx=self._step_i + 1))
        if st == State.RESCUE:
            return self._exit_bypass("好，回到第%d步。" % (self._step_i + 1))
        if st == State.IDLE:
            return [speak(Scripts.IDLE_PROMPT)]
        # SOURCING / CONFIRM / RECOMMEND / DONE：NEXT 无效
        # 刚性规则 2：未确认不得开始指导——CONFIRM 只能由 CONFIRM_YES 放行
        return []

    # ---------------- IDLE ----------------
    def _idle_intent(self, it: Intent) -> list:
        if it == Intent.WAKE:
            self._wake_done = True
            return [speak(Scripts.WAKE_ACK), show("idle"), persist(),
                    inject_model("用户已唤醒，请用大师傅口吻开场。")]
        if it == Intent.START_RECOMMEND:
            self._state = State.RECOMMEND
            return [speak("把菜摆到镜头前，我看一眼。"), open_camera("recommend"),
                    show("recommend", ingredients=[]), persist()]
        return []

    # ---------------- RECOMMEND ----------------
    def _on_recommend_ready(self, ev: RecommendReady) -> list:
        self._last_ingredients = tuple(ev.ingredients or ())
        self._recommendations = tuple(ev.recommendations or ())
        self._state = State.RECOMMEND
        effs: list = [close_camera()]
        if not self._recommendations:
            effs.append(speak(Scripts.RECOMMEND_NONE))
            effs.append(show("recommend", items=[]))
            return effs + [persist()]
        lines = [format_recommendation(r) for r in self._recommendations[:MAX_INGREDIENT_VOICE]]
        if len(lines) == 1:
            effs.append(speak(lines[0]))
        else:
            items = "；".join("%s、%s" % ("一二三四五"[i], l) for i, l in enumerate(lines))
            effs.append(speak(Scripts.fill(
                Scripts.RECOMMEND_MANY, count=len(lines), items=items)))
        effs.append(show("recommend", items=[
            {"idx": i + 1, "name": r.recipe.name, "reason": r.reason, "kind": r.kind}
            for i, r in enumerate(self._recommendations[:MAX_INGREDIENT_VOICE])]))
        return effs + [persist()]

    def _recommend_intent(self, it: Intent, ev: UserIntent) -> list:
        if it == Intent.SELECT_DISH:
            n = ev.args.get("index")
            if n is None:
                return [speak("说第几个，屏幕上点一下也行。")]
            try:
                n = int(n)
            except (TypeError, ValueError):
                return [speak("说第几个，屏幕上点一下也行。")]
            if not self._recommendations:
                return [speak("现在还没推荐出菜，先说说家里有什么。")]
            if not 1 <= n <= min(len(self._recommendations), MAX_INGREDIENT_VOICE):
                return [speak("没这个选项，说一到%d。" % min(len(self._recommendations), MAX_INGREDIENT_VOICE))]
            rec = self._recommendations[n - 1]
            return self._load_recipe(rec.recipe, note="")
        if it == Intent.START_RECOMMEND:
            return [speak("再把菜摆到镜头前一点。"), open_camera("recommend")]
        if it == Intent.CONFIRM_NO:
            self._recommendations = ()
            return [speak("行，那你说个菜名，我上网找找。")]
        return []

    def _on_dish_selected(self, ev: DishSelected) -> list:
        return self._load_recipe(ev.recipe, note=ev.note)

    def _load_recipe(self, recipe, note: str = "") -> list:
        if recipe is None:
            return [speak(Scripts.RECOMMEND_NONE)]
        self._recipe = recipe
        self._step_i = 0
        self._state = State.PREP
        effs: list = []
        if note:
            effs.append(speak(note))
        items = []
        for ing in recipe.ingredients:
            amt = (" %s" % ing.amount) if ing.amount else ""
            items.append("%s%s" % (ing.name, amt))
        effs.append(speak(Scripts.fill(Scripts.PREP_START, ingredients="，".join(items))))
        effs.append(show("prep", name=recipe.name,
                         ingredients=items,
                         prep_steps=list(recipe.prep_steps),
                         source=recipe.source))
        return effs + [persist()]

    # ---------------- PREP ----------------
    def _prep_intent(self, it: Intent) -> list:
        if it == Intent.PREP_DONE:
            return self._enter_cooking()
        return []

    def _enter_cooking(self) -> list:
        if not self._recipe or not self._recipe.steps:
            return [speak(Scripts.RECOMMEND_NONE)]
        self._state = State.COOKING
        self._step_i = 0
        return self._speak_step(prefix="好，开始做。")

    # ---------------- COOKING ----------------
    def _cooking_intent(self, it: Intent) -> list:
        if it == Intent.BACK:
            if self._step_i == 0:
                return [speak("已经是第一步了。")]
            self._step_i -= 1
            step = self.current_step()
            return [stop_timer(),
                    speak(Scripts.fill(Scripts.STEP_BACK, idx=step.idx, instruction=trim_period(step.instruction))),
                    show("cooking", step=step.idx, total=self.total_steps(),
                         text=step.instruction, governor=step.fire_hint or ""),
                    persist()]
        if it == Intent.SKIP:
            # Q9 二次确认未拍板，MVP 直接跳（不影响演示路径）
            if self._step_i + 1 >= self.total_steps():
                return self._finish()
            self._step_i += 1
            step = self.current_step()
            return [stop_timer(),
                    speak(Scripts.fill(Scripts.STEP_SKIP, idx=step.idx)),
                    show("cooking", step=step.idx, total=self.total_steps(),
                         text=step.instruction, governor=step.fire_hint or ""),
                    persist()]
        if it == Intent.PAUSE:
            return self._pause()
        if it == Intent.ASK_DURATION:
            step = self.current_step()
            if step is None:
                return [speak(Scripts.NOT_IN_COOKING)]
            if not step.duration_sec:
                return [speak(Scripts.NO_DURATION)]
            return [speak("这步大概%s。" % fmt_duration(step.duration_sec))]
        if it == Intent.WATCH_FIRE:
            return self._enter_watch()
        if it == Intent.RESCUE:
            return self._enter_rescue()
        return []

    def _advance(self) -> list:
        """当前步完成 → 下一步 / 完成。"""
        if self._step_i + 1 >= self.total_steps():
            return self._finish()
        self._step_i += 1
        return self._speak_step()

    def _speak_step(self, prefix: str = "") -> list:
        step = self.current_step()
        if step is None:
            return self._finish()
        effs: list = [stop_timer()]
        if prefix:
            effs.append(speak(prefix))
        effs.append(speak(format_step_line(step, self.total_steps())))
        effs.append(show("cooking", step=step.idx, total=self.total_steps(),
                         text=step.instruction, governor=step.fire_hint or "",
                         duration=step.duration_sec or 0,
                         done_cue=step.done_cue or ""))
        if step.duration_sec:
            effs.append(start_timer(step.duration_sec, step_idx=step.idx))
        return effs + [persist()]

    def _speak_current(self) -> list:
        """REPEAT：重播当前内容（全状态可用）。"""
        st = self._state
        if st == State.COOKING:
            step = self.current_step()
            if step:
                return [speak(Scripts.fill(
                    Scripts.STEP_REPEAT, idx=step.idx, instruction=trim_period(step.instruction)))]
        if st == State.PREP and self._recipe:
            items = ["%s %s" % (i.name, i.amount) for i in self._recipe.ingredients]
            return [speak(Scripts.fill(Scripts.PREP_START, ingredients="，".join(items)))]
        if st == State.RECOMMEND and self._recommendations:
            return [speak(format_recommendation(self._recommendations[0]))]
        if st == State.DONE:
            return [speak(Scripts.DONE)]
        return [speak(Scripts.NOT_UNDERSTOOD_1)]

    # ---------------- 暂停（旁路） ----------------
    def _pause(self) -> list:
        if self._state == State.PAUSED:
            return []
        self._paused_from = self._state
        self._state = State.PAUSED
        return [stop_timer(), speak(Scripts.PAUSED), show("paused"), persist()]

    def _paused_intent(self, it: Intent) -> list:
        if it == Intent.RESUME:
            return self._resume()
        return []

    def _resume(self) -> list:
        """恢复：**回到原步，不推进**（PRD §3.10.2）。"""
        back = self._paused_from or State.COOKING
        self._paused_from = None
        self._state = back
        if back == State.COOKING:
            step = self.current_step()
            effs = [speak(Scripts.fill(
                Scripts.RESUMED, idx=step.idx, instruction=trim_period(step.instruction))),
                show("cooking", step=step.idx, total=self.total_steps(),
                     text=step.instruction, governor=step.fire_hint or "")]
            if step.duration_sec:
                effs.append(start_timer(step.duration_sec, step_idx=step.idx))
            return effs + [persist()]
        return [speak("接着来。"), persist()]

    # ---------------- 看火（旁路） ----------------
    def _enter_watch(self) -> list:
        if not self._online:
            return [speak(Scripts.OFFLINE)]
        if self._camera_off_by_user:
            return [speak("摄像头关着呢，说「开摄像头」我才看得到。")]
        self._bypass_from = self._state
        self._state = State.WATCH_FIRE
        self._camera_on = True
        return [open_camera("watch_fire"), show("watch_fire"),
                speak("看一眼。"), run_vision("wok"), persist()]

    def _watch_intent(self, it: Intent) -> list:
        if it == Intent.STOP_WATCH:
            return self._exit_bypass(Scripts.fill(Scripts.FIRE_EXIT, idx=self._step_i + 1))
        if it == Intent.WATCH_FIRE:   # 连续观察
            return [run_vision("wok")]
        return []

    # ---------------- 救场（旁路） ----------------
    def _enter_rescue(self) -> list:
        symptom = ""
        if self._state == State.COOKING:
            self._bypass_from = self._state
        self._state = State.RESCUE
        effs = [speak(Scripts.RESCUE_ASK_LOOK)]
        if self._online and not self._camera_off_by_user:
            self._camera_on = True
            effs += [open_camera("rescue"), run_vision("rescue", symptom=symptom)]
        effs.append(show("rescue", symptom=symptom))
        return effs + [persist()]

    def _rescue_intent(self, it: Intent) -> list:
        if it == Intent.CONFIRM_NO:   # 拒绝看镜头 → 纯话术
            return self._exit_bypass("行，那我说办法。")
        return []

    def _exit_bypass(self, line: str) -> list:
        """退出旁路：关摄像头，回到原 step_i（丢上下文才算 bug）。"""
        back = self._bypass_from or State.COOKING
        self._bypass_from = None
        self._state = back
        self._camera_on = False
        effs: list = [close_camera(), speak(line)]
        if back == State.COOKING:
            step = self.current_step()
            if step:
                effs.append(show("cooking", step=step.idx, total=self.total_steps(),
                                 text=step.instruction, governor=step.fire_hint or ""))
                if step.duration_sec:
                    effs.append(start_timer(step.duration_sec, step_idx=step.idx))
        return effs + [persist()]

    # ---------------- F7 联网找做法 ----------------
    def _new_dish(self, name: str) -> list:
        name = (name or "").strip()
        if not name:
            return [speak("想做哪道菜？")]
        if not self._online:
            return [speak(Scripts.WEB_OFFLINE)]
        self._state = State.SOURCING
        # 分工：模型负责说「我没做过，上网给你找」，这句只管"要等多久"
        # （两个声音说同一句会互相打架，真机踩过）
        return [speak("找做法得三五分钟，你稍等，找好了我念给你。"),
                start_sourcing(name), show("sourcing", name=name), persist()]

    def _on_draft_ready(self, ev: WebDraftReady) -> list:
        if self._state != State.SOURCING:
            return []   # 竞态：已离开 SOURCING，丢弃草稿
        self._draft = ev.draft
        self._state = State.CONFIRM
        points = "、".join(ev.key_points or ())
        effs = [speak(Scripts.fill(
            Scripts.WEB_SOURCE_NOTE + " " + Scripts.WEB_FOUND,
            points=points or "步骤我念一遍",
            count=len(getattr(ev.draft, "recipe", None).steps) if getattr(ev.draft, "recipe", None) else 0))]
        effs.append(show("confirm", points=list(ev.key_points or ()),
                         source=ev.source_note, name=getattr(
                             getattr(ev.draft, "recipe", None), "name", "")))
        return effs + [persist()]

    def _on_draft_failed(self, ev: WebDraftFailed) -> list:
        self._draft = None
        self._state = State.RECOMMEND
        self._recommendations = tuple(ev.fallbacks or ())
        effs = [speak(Scripts.WEB_FAILED)]
        if self._recommendations:
            effs.append(show("recommend", items=[
                {"idx": i + 1, "name": r.recipe.name, "reason": r.reason, "kind": r.kind}
                for i, r in enumerate(self._recommendations[:MAX_INGREDIENT_VOICE])]))
        return effs + [persist()]

    def _sourcing_intent(self, it: Intent) -> list:
        """SOURCING / CONFIRM：NEXT 无效（未确认不得开始指导）。"""
        if self._state == State.CONFIRM and it == Intent.CONFIRM_YES:
            return self._confirm_yes()
        if self._state == State.CONFIRM and it == Intent.CONFIRM_NO:
            self._draft = None
            self._state = State.RECOMMEND
            return [speak("行，那换个菜。"), show("recommend", items=[]), persist()]
        if it == Intent.PAUSE:
            return self._pause()
        return []

    def _confirm_yes(self) -> list:
        draft = self._draft
        self._draft = None
        if draft is None or getattr(draft, "recipe", None) is None:
            self._state = State.RECOMMEND
            return [speak(Scripts.WEB_FAILED), persist()]
        return self._load_recipe(draft.recipe, note=Scripts.WEB_SOURCE_NOTE)

    # ---------------- 完成 ----------------
    def _finish(self) -> list:
        self._state = State.DONE
        self._camera_on = False
        effs = [stop_timer(), close_camera(), speak(Scripts.DONE), show("done")]
        if self._recipe is not None and getattr(self._recipe, "source", "local") == "web":
            effs.append(speak(Scripts.WEB_SOURCE_NOTE))
        return effs + [persist()]

    def _done_intent(self, it: Intent) -> list:
        if it == Intent.START_RECOMMEND:
            self._state = State.RECOMMEND
            self._recipe = None
            self._step_i = 0
            return [speak("再来一道？把菜摆到镜头前。"), open_camera("recommend"),
                    show("recommend", items=[]), persist()]
        return []

    def _end_session(self) -> list:
        self._state = State.IDLE
        self._recipe = None
        self._step_i = 0
        self._camera_on = False
        self._draft = None
        self._recommendations = ()
        self._paused_from = self._bypass_from = None
        return [stop_timer(), close_camera(), speak(Scripts.SESSION_END),
                show("idle"), persist()]

    # ------------------------------------------------------------------
    # 非意图事件
    # ------------------------------------------------------------------
    def _on_timer_fired(self, ev: TimerFired) -> list:
        """到点只提醒，**不推进**（PRD F3）。"""
        step = self.current_step()
        if self._state != State.COOKING or step is None:
            return []
        cue = step.done_cue or "看看好了没。"
        return [speak(Scripts.fill(
            Scripts.TIMER_FIRED,
            duration=fmt_duration(step.duration_sec) or "时间",
            cue=cue)),
            show("cooking", step=step.idx, total=self.total_steps(),
                 text=step.instruction, governor=step.fire_hint or "",
                 timer_alert=True)]

    def _on_vision(self, ev: VisionReady) -> list:
        """视觉结果只播报，**绝不写 step_i**（PRD §5.2 刚性规则 1）。"""
        if self._state in (State.WATCH_FIRE,):
            if not ev.visible:
                return [speak(Scripts.FIRE_STILL_CANT_SEE if not ev.advice
                              else Scripts.FIRE_CANT_SEE)]
            if ev.confidence == "low":
                return [speak(Scripts.FIRE_UNSURE)]
            return [speak(ev.advice or Scripts.FIRE_UNSURE)]
        if self._state == State.RESCUE:
            if ev.confidence == "low":
                return [speak(Scripts.RESCUE_GENERIC.format(advice=ev.advice or "先关小火"))]
            return [speak(ev.advice or Scripts.RESCUE_GENERIC.format(advice="先关小火"))]
        # 其他状态：视觉结果不产生任何状态影响
        return []

    def _on_net(self, ev: NetChanged) -> list:
        """断网 = 能力开关（D5），不独占状态、不丢 step_i。"""
        if ev.online == self._online:
            return []
        self._online = ev.online
        if not ev.online:
            effs = [speak(Scripts.OFFLINE), show("offline")]
            if self._state == State.WATCH_FIRE:
                effs += self._exit_bypass("先不看了。")
            elif self._state in (State.SOURCING, State.CONFIRM):
                self._state = State.RECOMMEND
                self._draft = None
            return effs + [persist()]
        return [speak(Scripts.ONLINE_BACK), persist()]

    def _on_idle_tick(self, ev: IdleTick) -> list:
        if ev.silent_sec >= 180 and self._state != State.IDLE:
            return self._end_session()
        return []
