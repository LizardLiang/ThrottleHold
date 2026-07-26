"""UI string catalogue for the GUI's own label text.

Scope is deliberately narrow: this translates what the *window* shows the
user (labels, group boxes, buttons, status prefixes, mode/prerequisite
copy). It is not related to :mod:`throttlehold.automation`'s OCR token
tuples -- those already carry Traditional-Chinese variants because they
match text painted by the *game*, and they must keep matching regardless
of which language the app's own chrome is set to.

The event log and the physical-input guard's warning label are left
untranslated on purpose: both quote engine stop reasons, guard
diagnostics and backend exception text verbatim, so a translated prefix
wrapped around an English payload reads worse than an English line, and
those strings are what gets pasted into a bug report. Translating them
would also mean plumbing a translator down into the guard and backend
layers, which currently know nothing about the GUI.

Adding a language means adding one entry to :data:`TRANSLATIONS` (and its
display name to :data:`LANGUAGE_LABELS`). Missing keys fall back to
:data:`DEFAULT_LANGUAGE` rather than raising, so a partially-translated
catalogue degrades to English instead of crashing the window mid-build.
"""

from __future__ import annotations

DEFAULT_LANGUAGE = "en"

# Each language's display name is written in that language -- someone who
# cannot read the current UI language still has to be able to find their
# own in the dropdown.
LANGUAGE_LABELS: dict[str, str] = {
    "en": "English",
    "zh-TW": "繁體中文",
}

_EN: dict[str, str] = {
    "window.title": "ThrottleHold",
    "language.label": "Language:",
    "backend.label": "Backend:",
    "backend.ready": "ready",
    "backend.unavailable": "unavailable",
    "backend.item": "{name} — {state}: {reason}",
    "mode.label": "Mode:",
    "mode.manual": "Manual throttle hold",
    "mode.cr": "CR — 150,000",
    "mode.sp": "SP — 9–10 skill points",
    "mode.xp": "XP — 1,044",
    "prerequisite.heading": "{label} setup — complete before pressing START:\n{body}",
    "prerequisite.cr": (
        "1. Use Horizon Solo/offline and keep Forza visible in borderless-windowed mode.\n"
        "2. Set your desired difficulty/assists before starting; the app does not change them.\n"
        "3. From free roam, open the pause menu and leave the World Map tile selected.\n"
        "4. Keep Forza focused: the share code is typed on the keyboard and "
        "is refused if another window has focus.\n"
        "5. Do not enter the blueprint yourself. START searches for share code "
        "321 498 516, holds RT + A for the full 30-second window, then exits "
        "the event -- the payout is only credited on exit -- and re-enters."
    ),
    "prerequisite.sp": "Fully upgraded Subaru Impreza 22B STI; pause menu open on World Map.",
    "prerequisite.xp": "XP-perk car parked at the chosen Time Attack entrance; pause menu open.",
    "throttle.label": "Throttle:",
    "stages.title": "Event start stages",
    "stages.settle": "1. settle (no input):",
    "stages.roll": "2. roll (throttle only):",
    "stages.summary": "throttle at {settle}s, handbrake at {handbrake}s — applied on next START",
    "button.start": "START",
    "button.stop": "STOP",
    "status.title": "Status",
    "status.state": "state: {value}",
    "status.elapsed": "elapsed: {value}s",
    "status.backend": "backend: {value}",
    "status.effective_throttle": "effective throttle: {value}",
    "status.profile_controlled": "profile controlled",
    "status.stop_reason": "last stop reason: {value}",
    "status.automation_stage": "automation stage: {value}",
    "status.cycles": "completed cycles: {value}",
    "status.ocr": "OCR: {confidence} {text}",
    "guards.title": "Guards",
    "guards.panic": "Panic hotkey",
    "guards.window": "Game window watchdog",
    "guards.physical": "Physical input takeover",
    "guards.hotkey_combo": "Panic hotkey combo:",
    "always_on_top": "Always on top",
    "always_on_top.note": (
        "Borderless windowed only — exclusive fullscreen will cover this window. The virtual "
        "gamepad backend and the panic hotkey both keep working without it being visible."
    ),
    "log.label": "Event log:",
    # Engine State / AutomationStage values, rendered into status.state and
    # status.automation_stage. Keys are the enum *values*, so a new stage
    # added upstream simply falls through to its raw value (see Translator).
    "state.idle": "idle",
    "state.armed": "armed",
    "state.holding": "holding",
    "state.releasing": "releasing",
    "state.error": "error",
    "state.navigating": "navigating",
    "state.loading": "loading",
    "state.farming": "farming",
    "state.results": "results",
    "state.banking": "banking",
}

_ZH_TW: dict[str, str] = {
    "language.label": "語言：",
    "backend.label": "後端：",
    "backend.ready": "可用",
    "backend.unavailable": "無法使用",
    "mode.label": "模式：",
    "mode.manual": "手動油門固定",
    "mode.cr": "CR — 150,000 信用點",
    "mode.sp": "SP — 9–10 技能點",
    "mode.xp": "XP — 1,044",
    "prerequisite.heading": "{label} 前置設定 — 按下 START 前請先完成：\n{body}",
    "prerequisite.cr": (
        "1. 使用 Horizon Solo／離線模式，並讓 Forza 保持在無邊框視窗且畫面可見。\n"
        "2. 開始前先設定好難度與輔助；本程式不會更動這些設定。\n"
        "3. 在自由探索中打開暫停選單，並停在「世界地圖」頁籤。\n"
        "4. 讓 Forza 保持焦點：分享代碼是用鍵盤輸入的，"
        "若焦點在其他視窗上會直接拒絕輸入。\n"
        "5. 請勿自行進入藍圖。按下 START 後會搜尋分享代碼 "
        "321 498 516，在整個 30 秒的計時視窗內按住 RT + A，接著退出賽事"
        "（獎勵只有在退出時才會入帳），然後重新進入。"
    ),
    "prerequisite.sp": "已完全改裝的 Subaru Impreza 22B STI；暫停選單停在世界地圖。",
    "prerequisite.xp": "駕駛帶 XP 技能的車輛停在選定的計時賽入口；暫停選單已開啟。",
    "throttle.label": "油門：",
    "stages.title": "賽事起步階段",
    "stages.settle": "1. 靜止（不輸入）：",
    "stages.roll": "2. 滑行（只給油門）：",
    "stages.summary": "{settle} 秒時給油門，{handbrake} 秒時拉手煞車 — 下次按 START 時套用",
    "button.start": "開始",
    "button.stop": "停止",
    "status.title": "狀態",
    "status.state": "狀態：{value}",
    "status.elapsed": "經過時間：{value} 秒",
    "status.backend": "後端：{value}",
    "status.effective_throttle": "實際油門：{value}",
    "status.profile_controlled": "由設定檔控制",
    "status.stop_reason": "上次停止原因：{value}",
    "status.automation_stage": "自動化階段：{value}",
    "status.cycles": "已完成循環：{value}",
    "status.ocr": "OCR：{confidence} {text}",
    "guards.title": "保護機制",
    "guards.panic": "緊急停止快速鍵",
    "guards.window": "遊戲視窗監看",
    "guards.physical": "實體輸入接手",
    "guards.hotkey_combo": "緊急停止組合鍵：",
    "always_on_top": "視窗置頂",
    "always_on_top.note": (
        "僅適用於無邊框視窗 — 獨佔全螢幕會蓋住此視窗。即使看不到視窗，"
        "虛擬手把後端與緊急停止快速鍵仍會照常運作。"
    ),
    "log.label": "事件記錄：",
    "state.idle": "閒置",
    "state.armed": "已就緒",
    "state.holding": "固定中",
    "state.releasing": "釋放中",
    "state.error": "錯誤",
    "state.navigating": "選單導航中",
    "state.loading": "載入中",
    "state.farming": "刷取中",
    "state.results": "結算中",
    "state.banking": "入帳中",
}

TRANSLATIONS: dict[str, dict[str, str]] = {
    "en": _EN,
    "zh-TW": _ZH_TW,
}


def available_languages() -> tuple[tuple[str, str], ...]:
    """``(code, display name)`` pairs, default language first."""

    codes = [DEFAULT_LANGUAGE] + [c for c in TRANSLATIONS if c != DEFAULT_LANGUAGE]
    return tuple((code, LANGUAGE_LABELS.get(code, code)) for code in codes)


class Translator:
    """Language-tagged lookup with an English fallback.

    Held by the window and mutated in place via :meth:`set_language`, so
    switching languages does not require rebuilding widgets that captured
    a translator reference.
    """

    def __init__(self, language: str = DEFAULT_LANGUAGE):
        self._language = DEFAULT_LANGUAGE
        self.set_language(language)

    @property
    def language(self) -> str:
        return self._language

    def set_language(self, language: str) -> None:
        # An unknown code (hand-edited config, or a language removed in a
        # later version) silently degrades to English rather than leaving
        # the window with no strings at all.
        self._language = language if language in TRANSLATIONS else DEFAULT_LANGUAGE

    def __call__(self, key: str, **kwargs: object) -> str:
        template = TRANSLATIONS[self._language].get(key)
        if template is None:
            template = TRANSLATIONS[DEFAULT_LANGUAGE].get(key, key)
        return template.format(**kwargs) if kwargs else template

    def enum_value(self, value: str) -> str:
        """Translate an engine ``State``/``AutomationStage`` value.

        Unknown values (a stage added upstream without a catalogue entry)
        render as their raw value -- the status line stays truthful rather
        than showing a bare ``state.<x>`` key.
        """

        key = f"state.{value}"
        for catalogue in (TRANSLATIONS[self._language], TRANSLATIONS[DEFAULT_LANGUAGE]):
            if key in catalogue:
                return catalogue[key]
        return value
