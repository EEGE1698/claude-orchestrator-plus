"""
Advisor — 建議 / 選項 / 下一步 模組 (v6.12)
===========================================

把「給選項、給建議、下一步可以做什麼」這套互動邏輯獨立出來。
主流程 (執行/規劃) 完成後才呼叫這裡, 產出精簡的後續建議。

不是第二個 Discord bot, 是一個被 bot 呼叫的模組。
用 Gemini 產生建議, 但都走「精簡、給編號選項」的格式。
"""

import logging

log = logging.getLogger("orchestrator")

# 建議用的 prompt (精簡, 給編號選項)
ADVISOR_SYSTEM = """你是助理的「下一步建議員」。根據剛完成的任務與結果, 給使用者精簡的後續建議。

規則:
- 最多 3 個建議, 每個一行, 用編號 1. 2. 3.
- 每個建議開頭是「動詞」, 具體可直接執行 (使用者回編號或說「1」就能做)
- 不要客套、不要解釋、不要重複結果內容
- 如果真的沒有合理的下一步, 只回一行: (無)

繁體中文。只輸出建議, 不要其他。"""


async def suggest_next(gemini_call_fn, raw_task: str, result: str, project_memory: str = "") -> str:
    """產生「接下來可以做什麼」建議.

    gemini_call_fn: bot 傳進來的 async 函式, 簽名 (system_prompt, user_text) -> str
    回傳: 格式化好的建議字串 (給 Discord 直接貼), 沒有建議回空字串
    """
    user_text = (
        f"【剛完成的任務】\n{raw_task[:500]}\n\n"
        f"【結果摘要】\n{result[:800]}\n"
    )
    if project_memory:
        user_text += f"\n【專案脈絡】\n{project_memory[:500]}\n"

    try:
        out = await gemini_call_fn(ADVISOR_SYSTEM, user_text)
        out = (out or "").strip()
    except Exception:
        log.exception("[advisor] 產生建議失敗")
        return ""

    if not out or out.strip() in ("(無)", "（無）", "無"):
        return ""
    return "💡 **接下來可以**\n" + out


def format_options(question: str, options: list[str]) -> str:
    """把問題 + 選項格式化成精簡編號清單 (給反問用).

    回傳像:
      <question>
      1. 選項一
      2. 選項二
      回編號, 或直接說你要什麼
    """
    lines = [question.strip()]
    for i, opt in enumerate(options, 1):
        lines.append(f"{i}. {opt}")
    lines.append("(回編號, 或直接說你要什麼)")
    return "\n".join(lines)


def parse_choice(reply: str, options: list[str]) -> str | None:
    """使用者回編號 -> 回對應選項文字; 回不出來回 None (當自訂處理)"""
    r = reply.strip()
    if r.isdigit():
        idx = int(r) - 1
        if 0 <= idx < len(options):
            return options[idx]
    return None
