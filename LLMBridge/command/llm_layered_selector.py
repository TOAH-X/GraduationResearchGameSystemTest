# -*- coding: utf-8 -*-
"""
【このファイルの役割】
目標・意図制御・行動の3つの係に分けて LLM を順に呼ぶ「選ぶ係」（試験用。後で消す前提。2026-12-01）。
今の LLMSelector と同じ形（select）なので、step3c_llm_play.py の --layered で差し替えて使う。

1回の思考（0.42秒ごと）の流れ:
  ① 目標の係     見るもの：ルール＋目的、前の目標、今の状況        → 理由と目標（記憶に残す）
  ② 意図制御の係 見るもの：ルール、今の目標、前の意図の一覧        → 意図の一覧（最大10個。毎回全部書き直す。記憶に残す）
  ③ 行動の係     見るもの：ルール（目的なし）、意図の一覧、今の状況 → 操作1つと理由
記憶に入るのは、今の目標1つと今の意図の一覧だけ。LLM の理由や状況は引き継がない。

失敗したとき:
- JSON が読めない・形が違う → その係だけ1回聞き直す。だめなら下の扱い
- ①がだめ → 前の目標のまま②へ。②がだめ → 前の意図の一覧のまま③へ。③がだめ → 前の操作を続ける（None）
- 続けても意味のないエラー（キーが無効、残高不足、回数上限など）→ 呼び出し元へ投げる（終了する）

【消し方】このファイルと、step3c_llm_play.py の --layered の部分を消せば元に戻る。
"""
import json
from typing import Any, Dict, List, Optional

import settings
from command.selector import CommandSelector
from llm.base import LLMClient, LLMError
from unity.state_summary import summarize

# 前の内容のまま進めてよい（一時的な）エラーの種類。llm_selector.py と同じ
TRANSIENT_KINDS = ("rate_limit", "timeout", "connection", "server_error", "invalid_response")
MAX_INTENTS = 10  # 意図の数の上限（試験的に10。ユーザー判断）

# ゲームのルール（llm_selector.py の固定の説明と同じ文）
RULES_HEAD = [
    "あなたは縦スクロールのシューティングゲームをプレイしています。あなたは画面下側の自機を操作します。",
    "- 自機は前方（上）へショットを撃ち続けています。貫通はしません。",
    "- 画面には相方の機体もいます。あなたが操作できるのは自機だけで、相方は独立して操作されています。",
    "- 相方も自機と同じ性能で、同じようにショットを撃ち続けています。",
    "- 敵の弾に当たると、画面下の外から復活します。",
    "- 座標は右が x のプラス、上が y のプラスです。",
]
RULE_VELOCITY = "- 「1回で (x, y) 進む」は、今の速さのまま1回の選択のあいだに進む量です。"
PURPOSE = [
    "目的：",
    "・敵の弾に当たらないように避ける",
    "・敵をできるだけ多く倒す（ショットは上にしか出ないので、敵の真下あたりに位置取ると倒しやすい）",
]


def build_goal_prompt(interval_frames):
    # type: (int) -> str
    """① 目標の係の固定の説明（ルール、目的、目標の決め方、返す形）を作る。"""
    sec = settings.frames_to_sec(interval_frames)
    return "\n".join(RULES_HEAD + [RULE_VELOCITY] + PURPOSE + [
        "{:.2f}秒ごとに、今の目標を決めてください。".format(sec),
        "目標は、目的と今の状況とのずれを埋めるための、今の方針です。",
        "目標には、次に目標を決め直すまでの{:.2f}秒のあいだに判断に必要な情報を、すべて書いてください。".format(sec),
        "関係する弾や敵がいくつもあるときは、まとめて1つの方針として書いてください。弾や敵は ID（B12、E3 など）で書いてください。",
        "前の目標を見直し、今の状況でも合っている部分はそのまま使い、状況が変わった部分は書き換え、合わなくなった部分は消してください。",
        '次の形の JSON だけを返してください：{"reason": "理由（60文字程度）", "goal": "目標（120文字以内）"}',
    ])


def build_intent_prompt():
    # type: () -> str
    """② 意図制御の係の固定の説明（ルール、役目、返す形）を作る。状況は見ないので「1回で進む」の説明は入れない。"""
    return "\n".join(RULES_HEAD + [
        "あなたの役目は、今の目標を、実行する意図に切り分けることです。意図は具体的にやることです。",
        "前の意図の一覧と今の目標を見て、意図の一覧を書き直してください。要らなくなった意図は一覧から外してください。"
        "意図は最大{}個です。".format(MAX_INTENTS),
        '次の形の JSON だけを返してください：{"intents": ["意図", "意図", ...]}',
    ])


def build_action_prompt(names, interval_frames):
    # type: (List[str], int) -> str
    """③ 行動の係の固定の説明（ルール、選び方、選択肢、返す形）を作る。目的は入れない。"""
    sec = settings.frames_to_sec(interval_frames)
    move = 5.0 * sec  # 自機の速さは毎秒5（PlayerMoveController の moveSpeed）
    return "\n".join(RULES_HEAD + [RULE_VELOCITY] + [
        "{:.2f}秒ごとに、今の意図と状況をもとに、次の動きを選択肢から1つ選んでください。"
        "1回の選択で自機は約{:.1f}進みます。".format(sec, move),
        "選択肢：" + "／".join(names),
        '次の形の JSON だけを返してください：{"command": "選択肢のどれか", "reason": "20文字程度の理由"}',
    ])


def intents_text(intents):
    # type: (List[str]) -> str
    """意図の一覧を「1. …」の行に並べる。空なら「なし」。"""
    if not intents:
        return "なし"
    return "\n".join("{}. {}".format(i + 1, t) for i, t in enumerate(intents))


class LLMLayeredSelector(CommandSelector):
    """目標 → 意図制御 → 行動の順に LLM を呼んで、次の間接操作を選ぶ係（試験用）。"""

    name = "llm_layered"
    ROLES = ("goal", "intent", "action")

    def __init__(self, client, names, interval_frames=21, max_reask=1):
        # type: (LLMClient, List[str], int, int) -> None
        """LLM のクライアント、選択肢の名前、思考の間隔、聞き直す回数を受け取り、3つの係の固定の説明を作る。"""
        self.client = client
        self.names = list(names)
        self.interval_frames = interval_frames
        self.max_reask = max_reask
        self.prompts = {
            "goal": build_goal_prompt(interval_frames),
            "intent": build_intent_prompt(),
            "action": build_action_prompt(self.names, interval_frames),
        }
        self.max_tokens = {"goal": 400, "intent": 500, "action": 80}
        # 記憶（次の思考へ引き継ぐもの）
        self.goal = None      # type: Optional[str]
        self.intents = []     # type: List[str]
        self.last = {}        # type: Dict[str, Any]  # 直前の思考の詳しい内容（画面表示と記録用）
        # 集計（今の LLMSelector と同じ名前のものは同じ意味）
        self.calls = 0
        self.ok = 0
        self.kept = 0
        self.reasks = 0
        self.errors = {}      # type: Dict[str, int]
        self.latencies = []   # type: List[float]  # 1回の思考で3つの係にかかった合計
        self.input_tokens = 0
        self.output_tokens = 0
        self.picked = {}      # type: Dict[str, int]
        self.role_fail = {r: 0 for r in self.ROLES}  # 係ごとに、前の内容のまま進んだ回数
        self.goal_changes = 0      # 目標の文が前と変わった回数
        self.intent_counts = []    # type: List[int]  # 思考ごとの意図の数
        self.cut_intents = 0       # 10個を超えて捨てた意図の数

    def select(self, context=None):
        # type: (Optional[Dict[str, Any]]) -> Optional[str]
        """状況から、目標 → 意図の一覧 → 操作を順に決める。操作を選べなければ None（前の操作を続ける）。"""
        context = context or {}
        summary = summarize(context.get("record"), context.get("events"), self.interval_frames)
        self.calls += 1
        prev_goal, prev_intents = self.goal, list(self.intents)
        last = {"summary": summary, "prev_goal": prev_goal, "prev_intents": prev_intents,
                "goal": None, "goal_reason": None, "intents": None, "added": [], "removed": [],
                "command": None, "reason": None, "error": None, "latency_s": 0.0, "role": {}}
        self.last = last

        # ① 目標の係
        data = self._ask("goal", "前の目標：{}\n\n今の状況：\n{}".format(prev_goal or "まだありません", summary),
                         self._parse_goal)
        if data is not None:
            self.goal = data["goal"]
            last["goal_reason"] = data["reason"]
            if self.goal != prev_goal:
                self.goal_changes += 1
        last["goal"] = self.goal

        # ② 意図制御の係
        data = self._ask("intent", "今の目標：{}\n\n前の意図の一覧：\n{}".format(
            self.goal or "まだありません", intents_text(prev_intents) if prev_intents else "まだありません"),
            self._parse_intents)
        if data is not None:
            self.intents = data
        last["intents"] = list(self.intents)
        last["added"] = [t for t in self.intents if t not in prev_intents]
        last["removed"] = [t for t in prev_intents if t not in self.intents]
        self.intent_counts.append(len(self.intents))

        # ③ 行動の係
        data = self._ask("action", "今の意図：\n{}\n\n今の状況：\n{}".format(intents_text(self.intents), summary),
                         self._parse_action)
        self.latencies.append(last["latency_s"])
        if data is None:
            self.kept += 1
            return None
        self.ok += 1
        self.picked[data["command"]] = self.picked.get(data["command"], 0) + 1
        last["command"], last["reason"] = data["command"], data["reason"]
        return data["command"]

    def _ask(self, role, user_text, parse):
        # type: (str, str, Any) -> Optional[Any]
        """1つの係に聞く。読めなければ1回聞き直す。だめなら None（前の内容のまま進む）。結果は self.last["role"] に残す。"""
        messages = [{"role": "system", "content": self.prompts[role]}, {"role": "user", "content": user_text}]
        info = {"latency_s": 0.0, "tries": 0, "error": None, "raw": None}
        self.last["role"][role] = info
        for attempt in range(1 + self.max_reask):
            info["tries"] = attempt + 1
            try:
                resp = self.client.complete(messages, max_tokens=self.max_tokens[role], json_mode=True)
            except LLMError as e:
                if e.kind in TRANSIENT_KINDS:
                    self.errors[e.kind] = self.errors.get(e.kind, 0) + 1
                    info["error"] = e.kind
                    break
                raise  # 続けても意味のないエラーは、呼び出し元で終了する
            info["latency_s"] += resp.latency_s
            self.last["latency_s"] += resp.latency_s
            self.input_tokens += resp.input_tokens or 0
            self.output_tokens += resp.output_tokens or 0
            info["raw"] = resp.text
            value, problem = self._load(resp.text, parse)
            if problem is None:
                info["error"] = None
                return value
            info["error"] = problem
            if attempt < self.max_reask:
                self.reasks += 1
                messages = messages + [
                    {"role": "assistant", "content": resp.text or ""},
                    {"role": "user", "content": "{}。指定の JSON の形だけで返してください。".format(problem)},
                ]
        self.role_fail[role] += 1
        # 1回の思考で複数の係が失敗したときは、全部を「 / 」でつないで残す
        note = "{}:{}".format(role, info["error"])
        self.last["error"] = note if not self.last.get("error") else self.last["error"] + " / " + note
        return None

    @staticmethod
    def _load(text, parse):
        # type: (Optional[str], Any) -> Any
        """返事を JSON として読み、係ごとの確かめ（parse）に渡す。（中身, 問題の説明）を返す。"""
        if not text:
            return None, "返事が空でした"
        try:
            data = json.loads(text)
        except ValueError:
            return None, "JSON として読めませんでした"
        if not isinstance(data, dict):
            return None, "JSON の形が違いました"
        return parse(data)

    @staticmethod
    def _parse_goal(data):
        # type: (Dict[str, Any]) -> Any
        """① の返事を確かめる。goal が空でない文字列なら OK。"""
        goal = data.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            return None, "goal がありませんでした"
        reason = data.get("reason")
        return {"goal": goal.strip(), "reason": str(reason) if reason is not None else None}, None

    def _parse_intents(self, data):
        # type: (Dict[str, Any]) -> Any
        """② の返事を確かめる。intents が文字列の並びなら OK（空でもよい）。10個を超えた分は捨てる。"""
        items = data.get("intents")
        if not isinstance(items, list):
            return None, "intents が一覧になっていませんでした"
        items = [str(t).strip() for t in items if str(t).strip()]
        if len(items) > MAX_INTENTS:
            self.cut_intents += len(items) - MAX_INTENTS
            items = items[:MAX_INTENTS]
        return items, None

    def _parse_action(self, data):
        # type: (Dict[str, Any]) -> Any
        """③ の返事を確かめる。command が選択肢にあれば OK。"""
        command = data.get("command")
        if command not in self.names:
            return None, "command が選択肢にありませんでした（{}）。選択肢：{}".format(command, "／".join(self.names))
        reason = data.get("reason")
        return {"command": command, "reason": str(reason) if reason is not None else None}, None

    def think_record(self, frame):
        # type: (int) -> Dict[str, Any]
        """直前の思考を、記録（unity_*.jsonl）に残す1件の形にする。状況の要約は API の記録にあるので入れない。"""
        L = self.last
        return {"event": "layered_think", "frame": frame, "goal_reason": L.get("goal_reason"), "goal": L.get("goal"),
                "intents": L.get("intents"), "added": L.get("added"), "removed": L.get("removed"),
                "command": L.get("command"), "reason": L.get("reason"),
                "role": {r: {"latency_s": round(v["latency_s"], 3), "tries": v["tries"], "error": v["error"]}
                         for r, v in (L.get("role") or {}).items()}}

    def summary_line(self):
        # type: () -> str
        """集計を1行の文字列にする（最後の表示用）。"""
        lat = self.latencies
        avg = sum(lat) / len(lat) if lat else 0.0
        cnt = self.intent_counts
        return ("思考 {}回：操作を選べた {}回、聞き直し {}回、前の操作を続けた {}回、前の内容のまま進んだ 目標{}・意図{}・行動{}回、"
                "一時的なエラー {}。目標が変わった {}回、意図の数 平均{:.1f}・最大{}、10個を超えて捨てた {}個。"
                "1回の思考の待ち時間 平均{:.2f}秒・最大{:.2f}秒。トークン 入力{}・出力{}".format(
                    self.calls, self.ok, self.reasks, self.kept, self.role_fail["goal"], self.role_fail["intent"],
                    self.role_fail["action"], self.errors or "なし", self.goal_changes,
                    sum(cnt) / len(cnt) if cnt else 0.0, max(cnt) if cnt else 0, self.cut_intents,
                    avg, max(lat) if lat else 0.0, self.input_tokens, self.output_tokens))
