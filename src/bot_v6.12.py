"""
Claude Orchestrator v6.11
=========================

v6.10 -> v6.11 新增 (Hermes 訓練資料整理):
  1. 凌晨 2 點自動整理 (nightly_organizer_loop)
     - 啟動補跑: 若今天該跑沒跑, bot 一上線就補做
  2. SQLite 資料庫 hermes/training/hermes.db (內容不減, 全收)
  3. 訓練集視圖 hermes/training/_dataset/ (成功配對 + 失敗反面教材)
  4. flag 機制: clean/failed/hidden (隱藏不刪除)
  5. 附加: 每日摘要/失敗分析/範本萃取/統計/記憶體檢
  6. 新指令: /整理 /統計 /摘要 /隱藏 <task_id>
  整理邏輯都在獨立模組 hermes_organizer.py

v6.10 流程 (沿用):
  規劃(Gemini 3.5 Flash 判斷知識/任務+產 MD 計畫) -> 等同意
  -> 執行(Claude+log) -> 監工(OK/REDO) -> 記憶延續
  自動專案, 全程精簡輸出

說明: 此版仍是 v6.x 主程式線; LangGraph 重構在獨立的 v7 專案。
需配合 run.bat 啟動才能享受自動重啟 (exit 42 -> 重新跑)
"""

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, date
from pathlib import Path
from typing import Optional

import hermes_organizer  # v6.11: Hermes 訓練資料整理器
import hermes_export     # v6.12: 訓練資料匯出 JSONL
import advisor           # v6.12: 建議/選項/下一步模組

import discord
import yaml
from dotenv import load_dotenv
from google import genai
from google.genai import types as genai_types
from google.genai import errors as genai_errors


# ===== 路徑與目錄 (v6.12 新結構) =====
# bot 本體在 src/ 底下, 專案根目錄是上一層
ROOT_DIR = Path(__file__).parent.parent
SRC_DIR = ROOT_DIR / "src"
CONFIG_DIR = ROOT_DIR / "config"
# 個人化內容
PERSONAL_DIR = ROOT_DIR / "personal"
PROJECT_DIR = PERSONAL_DIR / "projects"
ARCHIVE_DIR = PROJECT_DIR / "_archived"
ACTIVE_FILE = PROJECT_DIR / "_active.txt"
PLAN_DIR = PERSONAL_DIR / "plans"
# LOG
LOG_DIR = ROOT_DIR / "logs"
SYSTEM_LOG_DIR = LOG_DIR / "system"
CONV_LOG_DIR = LOG_DIR / "conversations"
# 訓練資料
TRAINING_DIR = ROOT_DIR / "training"
# 更新投放區
UPDATES_DIR = ROOT_DIR / "updates"
UPDATES_BACKUP_DIR = UPDATES_DIR / "_applied"
UPDATE_STATUS_FILE = UPDATES_DIR / "_status.json"   # launcher 套用結果寫這, bot 讀來通知
RESTART_PENDING_FILE = UPDATES_DIR / ".restart_pending"  # launcher 標記需重啟
BASE_DIR = ROOT_DIR  # 相容舊碼參照

for d in (SRC_DIR, CONFIG_DIR, PERSONAL_DIR, PROJECT_DIR, ARCHIVE_DIR, PLAN_DIR,
          SYSTEM_LOG_DIR, CONV_LOG_DIR, TRAINING_DIR, UPDATES_DIR, UPDATES_BACKUP_DIR):
    d.mkdir(parents=True, exist_ok=True)


# ===== 環境變數 =====
load_dotenv()

DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
DISCORD_GUILD_ID = int(os.getenv("DISCORD_GUILD_ID", "0"))
DISCORD_USER_ID = int(os.getenv("DISCORD_USER_ID", "0"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
CLAUDE_COMMAND = os.getenv("CLAUDE_COMMAND", "claude").strip()
CLAUDE_WORKING_DIR = os.getenv("CLAUDE_WORKING_DIR", "").strip() or None
HERMES_TRAINING_DIR_ENV = os.getenv("HERMES_TRAINING_DIR", "").strip()


# ===== 載入 config (用 module 級可重新指定的變數, 方便熱重載) =====
def load_yaml(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"找不到設定檔: {path}")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# 用 dict 包起來, 熱重載時整批換掉, 確保跑到一半的程式都看得到最新值
class ConfigState:
    PROMPTS: dict = {}
    RULES: dict = {}
    MODELS: dict = {}

    GEMINI_MODEL = "gemini-2.5-flash"
    CLAUDE_ROUND_TIMEOUT = 1200
    TASK_HARD_LIMIT_SECONDS = 6 * 60 * 60
    MAX_USER_QUESTIONS_PER_TASK = 9
    MEMORY_COMPACTION_THRESHOLD = 8000
    GEMINI_RETRY_DELAYS = [5, 10, 20]
    DEGRADE_TO_CLAUDE = True
    CLAUDE_DEGRADED_TIMEOUT = 1800
    CLAUDE_HEDGE_DELAY = 10
    MAX_REEXECUTE = 3
    HERMES_TRAINING_DIR = Path(r"C:\Users\User\hermes\training")

    DANGEROUS_RE = None
    ADMIN_RE = None


CFG = ConfigState()


def reload_all_config():
    """從 disk 重新讀取全部 yaml, 套到 CFG"""
    CFG.PROMPTS = load_yaml(CONFIG_DIR / "prompts.yaml")
    CFG.RULES = load_yaml(CONFIG_DIR / "rules.yaml")
    CFG.MODELS = load_yaml(CONFIG_DIR / "models.yaml")

    CFG.GEMINI_MODEL = CFG.MODELS.get("gemini_model", "gemini-2.5-flash")
    CFG.CLAUDE_ROUND_TIMEOUT = CFG.MODELS.get("claude_round_timeout_seconds", 1200)
    CFG.TASK_HARD_LIMIT_SECONDS = CFG.MODELS.get("task_hard_limit_seconds", 6 * 60 * 60)
    CFG.MAX_USER_QUESTIONS_PER_TASK = CFG.MODELS.get("max_user_questions_per_task", 9)
    CFG.MEMORY_COMPACTION_THRESHOLD = CFG.MODELS.get("memory_compaction_threshold", 8000)
    CFG.GEMINI_RETRY_DELAYS = CFG.MODELS.get("gemini_retry_delays_seconds", [5, 10, 20])
    CFG.DEGRADE_TO_CLAUDE = CFG.MODELS.get("degrade_to_claude_on_gemini_failure", True)
    CFG.CLAUDE_DEGRADED_TIMEOUT = CFG.MODELS.get("claude_degraded_timeout_seconds", 1800)
    CFG.CLAUDE_HEDGE_DELAY = CFG.MODELS.get("claude_hedge_delay_seconds", 10)
    CFG.MAX_REEXECUTE = CFG.MODELS.get("max_reexecute_rounds", 3)

    CFG.HERMES_TRAINING_DIR = Path(
        HERMES_TRAINING_DIR_ENV or CFG.MODELS.get("hermes_training_dir", "")
        or str(TRAINING_DIR)
    )
    try:
        CFG.HERMES_TRAINING_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    dangerous = CFG.RULES.get("dangerous_patterns", [])
    CFG.DANGEROUS_RE = re.compile("|".join(dangerous), re.IGNORECASE) if dangerous else None
    admin = CFG.RULES.get("admin_required_patterns", [])
    CFG.ADMIN_RE = re.compile("|".join(admin), re.IGNORECASE) if admin else None


RETRIABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _check_config():
    missing = []
    if not DISCORD_BOT_TOKEN or DISCORD_BOT_TOKEN.startswith("請貼"):
        missing.append("DISCORD_BOT_TOKEN")
    if not GEMINI_API_KEY or GEMINI_API_KEY.startswith("請貼"):
        missing.append("GEMINI_API_KEY")
    if DISCORD_GUILD_ID == 0:
        missing.append("DISCORD_GUILD_ID")
    if DISCORD_USER_ID == 0:
        missing.append("DISCORD_USER_ID")
    if missing:
        print("[啟動失敗] 缺少環境變數: " + ", ".join(missing))
        sys.exit(1)
    for required in ("classifier", "interpreter", "supervisor",
                     "next_round_planner", "memory_compactor",
                     "claude_degraded", "proposer", "knowledge_answerer"):
        if required not in CFG.PROMPTS:
            print(f"[啟動失敗] config/prompts.yaml 缺 '{required}'")
            sys.exit(1)


# ===== Logging =====
log_file = SYSTEM_LOG_DIR / f"{datetime.now().strftime('%Y-%m-%d')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(log_file, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("orchestrator")


class GeminiUnavailableError(Exception):
    def __init__(self, status_code, last_error):
        self.status_code = status_code
        self.last_error = last_error
        super().__init__(f"Gemini unavailable (status {status_code})")


def _hard_exit(code: int):
    """真正結束 process.

    重要: sys.exit() 在 asyncio task 裡只會殺掉那個 task, process 不會結束.
    要讓 run.bat supervisor 看到 exit code, 必須用 os._exit().
    os._exit() 會跳過 cleanup, 所以先 flush log.
    """
    log.info(f"[結束] process 即將以 exit code {code} 結束")
    logging.shutdown()  # flush 所有 log handler
    os._exit(code)


# ===== Gemini Client =====
gemini_client: Optional[genai.Client] = None
# channel: 當前任務頻道 (任務結束會清成 None)
# last_channel: 最後用過的頻道 (永不清空, 給背景更新通知用)
_current_channel: dict = {"channel": None, "last_channel": None, "last_seen_channel_id": None}


def _init_gemini():
    global gemini_client
    gemini_client = genai.Client(api_key=GEMINI_API_KEY)


def _gemini_sync_call(system_instruction: str, user_text: str) -> str:
    # v6.10: gemini-3.5-flash 不建議設 temperature/top_p/top_k, 全部拿掉
    response = gemini_client.models.generate_content(
        model=CFG.GEMINI_MODEL,
        contents=user_text,
        config=genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
        ),
    )
    return (response.text or "").strip()


def _format_delay(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分鐘"
    hours = seconds // 3600
    rem_min = (seconds % 3600) // 60
    return f"{hours} 小時" + (f" {rem_min} 分鐘" if rem_min else "")


async def _gemini_with_retry(system_instruction: str, user_text: str) -> str:
    if not CFG.GEMINI_RETRY_DELAYS:
        return await asyncio.to_thread(_gemini_sync_call, system_instruction, user_text)

    last_error = None
    last_status = None
    max_attempts = len(CFG.GEMINI_RETRY_DELAYS) + 1

    for attempt in range(1, max_attempts + 1):
        try:
            return await asyncio.to_thread(_gemini_sync_call, system_instruction, user_text)
        except genai_errors.APIError as e:
            status = getattr(e, "code", None) or getattr(e, "status_code", None)
            last_error = e
            last_status = status

            if status not in RETRIABLE_STATUS_CODES:
                raise

            if attempt > len(CFG.GEMINI_RETRY_DELAYS):
                raise GeminiUnavailableError(status, e)

            delay_sec = CFG.GEMINI_RETRY_DELAYS[attempt - 1]
            human_delay = _format_delay(delay_sec)
            log.warning(f"[Gemini 重試] 第 {attempt} 次失敗 (status={status}), {human_delay} 後重試")

            ch = _current_channel.get("channel")
            if ch is not None:
                try:
                    if delay_sec >= 60:
                        await ch.send(
                            f"⏳ Gemini 暫時不可用 (第 {attempt}/{max_attempts}, status {status})\n"
                            f"將在 **{human_delay}** 後自動重試。"
                        )
                    else:
                        await ch.send(f"⏳ Gemini 暫時不可用, {human_delay} 後重試 (第 {attempt}/{max_attempts})")
                except Exception:
                    pass

            await asyncio.sleep(delay_sec)

    if last_status:
        raise GeminiUnavailableError(last_status, last_error)
    raise RuntimeError("Gemini 重試用完")


async def gemini_call(role_key: str, user_text: str, extra_context: str = "") -> tuple[str, int]:
    sys_prompt = CFG.PROMPTS[role_key]["system"]
    if extra_context:
        sys_prompt += "\n\n" + extra_context
    started = datetime.now()
    out = await _gemini_with_retry(sys_prompt, user_text)
    duration_ms = int((datetime.now() - started).total_seconds() * 1000)
    return out, duration_ms


async def _gemini_raw_call(system_prompt: str, user_text: str) -> str:
    """v6.12: 給 advisor 用的簡易 Gemini 呼叫 (直接給 system_prompt, 不查 PROMPTS)"""
    return await _gemini_with_retry(system_prompt, user_text)


# ===== 專案記憶 (跟 v6.4 一樣, 沒改) =====
SAFE_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff\-_ ]")


def _safe_name(name: str) -> str:
    name = SAFE_NAME_RE.sub("", name).strip()
    return name[:50] if name else "未命名"


def get_active_project() -> Optional[str]:
    if not ACTIVE_FILE.exists():
        return None
    return ACTIVE_FILE.read_text(encoding="utf-8").strip() or None


def set_active_project(name: Optional[str]):
    if name is None:
        if ACTIVE_FILE.exists():
            ACTIVE_FILE.unlink()
    else:
        ACTIVE_FILE.write_text(name, encoding="utf-8")


def project_path(name: str) -> Path:
    return PROJECT_DIR / f"{_safe_name(name)}.md"


def archived_path(name: str) -> Path:
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    return ARCHIVE_DIR / f"{timestamp}_{_safe_name(name)}.md"


EMPTY_MEMORY = """# 專案: {name}
建立時間: {created}
最後更新: {updated}

## 🎯 核心目標
(尚未由 Gemini 萃取)

## 🔑 關鍵字
- (待補)

## ⭐ 優先處理(P0/P1/P2)
- (待補)

## ✅ 已完成
(尚無)

## 🔄 進行中
(尚無)

## 📦 上下文摘要
(尚無)
"""


def create_project(name: str) -> Path:
    p = project_path(name)
    if p.exists():
        return p
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    p.write_text(EMPTY_MEMORY.format(name=name, created=now, updated=now), encoding="utf-8")
    log.info(f"[專案] 建立 {name}")
    return p


def load_project_memory(name: str) -> str:
    p = project_path(name)
    return p.read_text(encoding="utf-8") if p.exists() else ""


def save_project_memory(name: str, content: str):
    p = project_path(name)
    if p.exists():
        backup = p.with_suffix(".md.bak")
        backup.write_bytes(p.read_bytes())
    if "最後更新:" in content:
        content = re.sub(r"最後更新:.*",
                         f"最後更新: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
                         content, count=1)
    p.write_text(content, encoding="utf-8")


def archive_project(name: str) -> Path:
    src = project_path(name)
    if not src.exists():
        raise FileNotFoundError(f"專案不存在: {name}")
    dst = archived_path(name)
    dst.write_bytes(src.read_bytes())
    src.unlink()
    log.info(f"[專案] 歸檔 {name}")
    return dst


def resume_project(name: str) -> Optional[Path]:
    safe = _safe_name(name)
    candidates = sorted(ARCHIVE_DIR.glob(f"*_{safe}.md"), reverse=True)
    if not candidates:
        return None
    src = candidates[0]
    dst = project_path(name)
    dst.write_bytes(src.read_bytes())
    log.info(f"[專案] 重新激活 {name}")
    return dst


def list_projects() -> tuple[list[str], list[str]]:
    active = [f.stem for f in PROJECT_DIR.glob("*.md")]
    archived = []
    for f in ARCHIVE_DIR.glob("*.md"):
        stem = f.stem
        parts = stem.split("_", 2)
        archived.append(parts[2] if len(parts) >= 3 else stem)
    return active, archived


def extract_important_sections(memory: str) -> str:
    sections = ["🎯 核心目標", "⭐ 優先處理", "🔄 進行中"]
    out = []
    for s in sections:
        m = re.search(rf"## {re.escape(s)}.*?(?=\n## |\Z)", memory, re.DOTALL)
        if m:
            out.append(m.group(0).strip())
    return "\n\n".join(out)


def parse_memory_update(text: str) -> dict:
    m = re.search(r"=== 記憶更新 ===(.*?)$", text, re.DOTALL)
    if not m:
        return {}
    fields = {}
    for line in m.group(1).strip().split("\n"):
        if ":" in line:
            k, _, v = line.partition(":")
            fields[k.strip()] = v.strip()
    return fields


def merge_memory(memory: str, updates: dict, raw_user_msg: str) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    null_values = ("無", "none", "None", "")

    def add(field_name: str, line: str, section: str):
        nonlocal memory
        v = updates.get(field_name, "").strip()
        if v and v not in null_values:
            memory = _append_to_section(memory, section, line.format(v=v, now=now))

    def replace(field_name: str, section: str):
        nonlocal memory
        v = updates.get(field_name, "").strip()
        if v and v not in null_values:
            memory = _replace_section(memory, section, v)

    add("ADD_DONE", "- [{now}] {v}", "✅ 已完成")
    add("ADD_TODO", "- [ ] {v}", "🔄 進行中")
    replace("UPDATE_GOAL", "🎯 核心目標")

    keywords = updates.get("UPDATE_KEYWORDS", "").strip()
    if keywords and keywords not in null_values:
        for kw in keywords.split(","):
            kw = kw.strip()
            if kw and f"- {kw}" not in memory:
                memory = _append_to_section(memory, "🔑 關鍵字", f"- {kw}")

    add("UPDATE_PRIORITY", "- {v}", "⭐ 優先處理(P0/P1/P2)")

    note = updates.get("NOTE", "").strip()
    if note and note not in null_values:
        memory = _append_to_section(memory, "📦 上下文摘要", f"- [{now}] 「{raw_user_msg[:30]}」: {note}")

    return memory


def _append_to_section(memory: str, title: str, line: str) -> str:
    pattern = rf"(## {re.escape(title)}\n)(.*?)(?=\n## |\Z)"
    m = re.search(pattern, memory, re.DOTALL)
    if not m:
        return memory + f"\n## {title}\n{line}\n"
    head, body = m.group(1), m.group(2).rstrip()
    new_body = (line + "\n") if body.strip() in ("(尚無)", "(待補)") else (body + "\n" + line + "\n")
    return memory[: m.start()] + head + new_body + memory[m.end():]


def _replace_section(memory: str, title: str, content: str) -> str:
    pattern = rf"(## {re.escape(title)}\n)(.*?)(?=\n## |\Z)"
    return re.sub(pattern, rf"\1{content}\n", memory, count=1, flags=re.DOTALL)


async def compact_memory_if_needed(memory: str) -> str:
    if len(memory) < CFG.MEMORY_COMPACTION_THRESHOLD:
        return memory
    m = re.search(r"## 📦 上下文摘要\n(.*?)(?=\n## |\Z)", memory, re.DOTALL)
    if not m or len(m.group(1)) < 2000:
        return memory
    body = m.group(1)
    try:
        compressed, _ = await gemini_call("memory_compactor", body)
        return memory.replace(body, "\n" + compressed + "\n")
    except GeminiUnavailableError:
        return memory


def detect_dangerous(text: str) -> Optional[str]:
    if CFG.DANGEROUS_RE is None:
        return None
    m = CFG.DANGEROUS_RE.search(text)
    return m.group(0) if m else None


def detect_admin_required(text: str) -> Optional[str]:
    if CFG.ADMIN_RE is None:
        return None
    m = CFG.ADMIN_RE.search(text)
    return m.group(0) if m else None


# ===== Hermes 訓練資料 (跟 v6.4 一樣, 沒改) =====
def save_hermes_training(state: 'TaskState', verdict: str = "UNKNOWN"):
    try:
        if not CFG.HERMES_TRAINING_DIR.exists():
            return
        ts = state.started_at.strftime("%Y-%m-%d_%H%M%S") if state.started_at else datetime.now().strftime("%Y-%m-%d_%H%M%S")
        task_id_short = state.log.task_id[:8] if state.log else uuid.uuid4().hex[:8]
        path = CFG.HERMES_TRAINING_DIR / f"{ts}_{task_id_short}.md"

        lines = [f"# 任務紀錄 {ts}", "",
                 f"- task_id: `{state.log.task_id if state.log else ''}`",
                 f"- 專案: {state.project_name or '(無)'}",
                 f"- 開始: {state.started_at.isoformat() if state.started_at else ''}",
                 f"- 結束: {datetime.now().isoformat()}"]
        if state.log:
            lines.extend([
                f"- 用時: {state.log.duration_seconds} 秒",
                f"- Gemini 呼叫: {state.log.stats.get('gemini_calls', 0)}",
                f"- Claude 呼叫: {state.log.stats.get('claude_calls', 0)}",
                f"- 降級模式: {state.log.degraded_mode}",
                f"- 反問次數: {state.user_question_count}",
            ])
        lines.append(f"- 最終結論: {verdict}")
        lines.extend(["", "## 使用者原始訊息", "```", state.raw_text, "```", ""])

        if state.log and state.log.classification:
            lines.extend(["## Gemini 分類", "```", state.log.classification, "```", ""])
        if state.interpreted_task:
            lines.extend(["## Gemini 解讀", "```", state.interpreted_task, "```", ""])
        # v6.6: 並行追蹤面板
        if state.log and state.log.parallel_status:
            ps = state.log.parallel_status
            lines.append("## 並行追蹤面板 (v6.6)")
            lines.append(f"- 勝出: **{ps.get('winner', '?')}**")
            lines.append(f"- 判斷: {ps.get('decision', '?')}")
            lines.append("")
            lines.append("### Gemini 端")
            for k, v in ps.get("gemini", {}).items():
                lines.append(f"- {k}: {v}")
            lines.append("")
            lines.append("### Claude 端")
            for k, v in ps.get("claude", {}).items():
                lines.append(f"- {k}: {v}")
            lines.append("")
        if state.log and state.log.user_questions:
            lines.append("## 反問紀錄")
            for q in state.log.user_questions:
                lines.append(f"- 第 {q['round']} 次 ({q['asked_at']}): {q['reason']}")
                for question in q.get('questions', []):
                    lines.append(f"  - 問: {question}")
            lines.append("")
        if state.log and state.log.rounds:
            lines.append("## Claude 執行輪次")
            for r in state.log.rounds:
                lines.append(f"### 第 {r['round']} 輪 ({'✅' if r.get('ok') else '❌'})")
                lines.extend(["```", str(r.get('task_assigned', ''))[:1500], "```",
                              f"耗時 {r.get('duration_ms', 0)}ms", "```",
                              str(r.get('output', ''))[:3000], "```", ""])
        if state.final_output:
            lines.extend(["## 最終結果", "```", state.final_output[:3000], "```", ""])
        if state.review:
            lines.extend(["## 監工", "```", state.review, "```", ""])

        path.write_text("\n".join(lines), encoding="utf-8")
        log.info(f"[Hermes] {path.name}")
    except Exception:
        log.exception("[Hermes] 寫入失敗")


# ===== Conversation Log + TaskState (跟 v6.4 一樣) =====
@dataclass
class ConversationLog:
    task_id: str
    started_at: str
    user_id: str
    raw_message: str
    project: Optional[str]
    classification: str = ""
    interpretation: dict = field(default_factory=dict)
    rounds: list = field(default_factory=list)
    user_questions: list = field(default_factory=list)
    supervision: dict = field(default_factory=dict)
    final_response: dict = field(default_factory=dict)
    ended_at: str = ""
    duration_seconds: int = 0
    stats: dict = field(default_factory=dict)
    degraded_mode: bool = False
    proposal_shown: bool = False
    # v6.6: 並行追蹤面板 - 記錄兩邊各自真實狀態
    parallel_status: dict = field(default_factory=lambda: {
        "gemini": {
            "status": "not_started",  # not_started/running/success/error/cancelled/timeout
            "started_at": None,
            "ended_at": None,
            "duration_ms": 0,
            "error": None,
            "result_preview": "",
        },
        "claude": {
            "status": "not_started",
            "started_at": None,
            "ended_at": None,
            "duration_ms": 0,
            "error": None,
            "result_preview": "",
        },
        "winner": None,        # "gemini" / "claude" / "both_failed"
        "decision": None,      # 解釋為什麼選那個結果
    })

    def save(self):
        path = CONV_LOG_DIR / f"{self.started_at[:10]}_{self.task_id[:8]}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.__dict__, f, ensure_ascii=False, indent=2)


@dataclass
class TaskState:
    raw_text: str
    project_name: Optional[str]
    project_memory: str
    interpreted_task: str = ""
    rounds: list = field(default_factory=list)
    final_output: str = ""
    review: str = ""
    started_at: datetime = None
    user_question_count: int = 0
    log: Optional[ConversationLog] = None
    parallel_classifier_result: Optional[tuple] = None
    parallel_claude_result: Optional[tuple] = None
    # v6.8: 提案流程 (保留, 但 v6.10 流程改用 plan)
    awaiting_proposal_choice: bool = False
    proposal_text: str = ""
    chosen_plan: str = ""
    # v6.10: 計畫審批流程
    awaiting_plan_approval: bool = False  # True = 等使用者同意計畫
    plan_md: str = ""                     # Gemini 產的 MD 計畫
    plan_md_path: str = ""                # 計畫存檔路徑
    reexec_count: int = 0                 # 監工判定重做的次數


# ===== Discord Bot =====
intents = discord.Intents.default()
intents.message_content = True
bot = discord.Client(intents=intents)


def split_for_discord(text: str, limit: int = 1900) -> list[str]:
    if len(text) <= limit:
        return [text]
    return [text[i:i + limit] for i in range(0, len(text), limit)]


async def send_long(channel, content: str, prefix: str = ""):
    for c in split_for_discord(prefix + content):
        await channel.send(c)


pending_tasks: dict[int, TaskState] = {}

# v6.5: 進行中任務計數
active_tasks: int = 0

# v6.5: 更新狀態
update_state = {
    "applying": False,
    "last_check": None,
    "pending_restart": False,
}


# ====================================================================
# v6.5: 自動更新機制
# ====================================================================

UPDATE_CHECK_INTERVAL = 90 * 60  # 90 分鐘
MAX_WAIT_FOR_IDLE = 60 * 60  # 套用時最多等 60 分鐘 (避免永遠等不到 idle)


def _validate_update_file(src: Path) -> tuple[bool, str]:
    """套用前 syntax 驗證"""
    try:
        if src.suffix in (".yaml", ".yml"):
            with open(src, encoding="utf-8") as f:
                yaml.safe_load(f)
            return True, ""
        elif src.suffix == ".py":
            content = src.read_text(encoding="utf-8")
            compile(content, str(src), "exec")
            return True, ""
        else:
            # 其他類型 (md, txt 等) 不驗證
            return True, ""
    except yaml.YAMLError as e:
        return False, f"YAML 語法錯誤: {e}"
    except SyntaxError as e:
        return False, f"Python 語法錯誤: 第 {e.lineno} 行: {e.msg}"
    except Exception as e:
        return False, f"檢查失敗: {e}"


def _scan_updates() -> list[Path]:
    """掃 updates/ 找待套用檔案 (不含 _applied/)"""
    if not UPDATES_DIR.exists():
        return []
    result = []
    for f in UPDATES_DIR.rglob("*"):
        if not f.is_file():
            continue
        # 跳過備份資料夾
        try:
            f.relative_to(UPDATES_BACKUP_DIR)
            continue  # 在備份夾裡, 跳過
        except ValueError:
            pass
        result.append(f)
    return result


def _resolve_update_target(src: Path) -> Path:
    """updates/foo/bar.py -> BASE_DIR/foo/bar.py"""
    rel = src.relative_to(UPDATES_DIR)
    return BASE_DIR / rel


async def apply_updates(channel=None, reason: str = "manual") -> dict:
    """
    套用 updates/ 內所有檔案.
    回傳: {"applied": [...], "rejected": [...], "needs_restart": bool}
    """
    if update_state["applying"]:
        return {"applied": [], "rejected": [], "error": "已有更新作業進行中", "needs_restart": False}

    update_state["applying"] = True
    try:
        pending = _scan_updates()
        if not pending:
            log.info(f"[更新檢查] 沒有待套用檔案 ({reason})")
            return {"applied": [], "rejected": [], "needs_restart": False}

        log.info(f"[更新檢查] 發現 {len(pending)} 個檔案 ({reason})")

        # 等到沒有進行中任務
        waited = 0
        while active_tasks > 0 and waited < MAX_WAIT_FOR_IDLE:
            log.info(f"[更新] 等待 {active_tasks} 個任務完成 ({waited}s)...")
            if channel:
                try:
                    await channel.send(f"⏸️ 偵測到 {len(pending)} 個更新, 等待 {active_tasks} 個任務完成後套用...")
                except Exception:
                    pass
                channel = None  # 只通知一次
            await asyncio.sleep(15)
            waited += 15

        if active_tasks > 0:
            log.warning(f"[更新] 等了 {waited}s 仍有任務, 暫不套用")
            return {"applied": [], "rejected": [], "error": "等不到 idle", "needs_restart": False}

        # 驗證 + 套用
        applied = []
        rejected = []
        needs_restart = False

        for src in pending:
            # 驗證
            ok, err = _validate_update_file(src)
            if not ok:
                log.warning(f"[更新] {src.name} 驗證失敗: {err}")
                rejected.append({"file": str(src.relative_to(UPDATES_DIR)), "reason": err})
                continue

            # 套用
            dst = _resolve_update_target(src)
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                # 備份原檔
                if dst.exists():
                    backup = dst.with_suffix(dst.suffix + ".bak")
                    backup.write_bytes(dst.read_bytes())
                # 覆蓋
                dst.write_bytes(src.read_bytes())
                # 把 update 檔搬到 _applied
                backup_dst = UPDATES_BACKUP_DIR / src.relative_to(UPDATES_DIR)
                backup_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(backup_dst))
                applied.append(str(dst.relative_to(BASE_DIR)))
                if dst.name == "bot.py":
                    needs_restart = True
                log.info(f"[更新] ✓ {dst.relative_to(BASE_DIR)}")
            except Exception as e:
                log.exception(f"[更新] 套用 {src.name} 失敗")
                rejected.append({"file": str(src.relative_to(UPDATES_DIR)), "reason": str(e)})

        # 熱重載 config (不需要 bot.py 重啟也能套)
        if any(a.startswith("config") for a in applied):
            try:
                reload_all_config()
                log.info("[更新] config 熱重載完成")
            except Exception as e:
                log.exception("[更新] config 重載失敗")
                rejected.append({"file": "config reload", "reason": str(e)})

        update_state["last_check"] = datetime.now().isoformat()
        return {"applied": applied, "rejected": rejected, "needs_restart": needs_restart}

    finally:
        update_state["applying"] = False


async def update_checker_loop():
    """v6.12: 背景常駐. 更新改由 launcher 套用; 這裡只負責:
       1. 讀 launcher 寫的 _status.json -> 把新結果通知 Discord
       2. 偵測 .restart_pending -> 閒置時 exit 42 讓 launcher 換新版
    """
    log.info("[更新監看] 啟動 (更新由 launcher 套用, bot 負責通知+閒置重啟)")
    seen_status_ts = None
    while True:
        try:
            await asyncio.sleep(60)  # 每分鐘看一次

            # 1. 通知更新結果
            if UPDATE_STATUS_FILE.exists():
                try:
                    data = json.loads(UPDATE_STATUS_FILE.read_text(encoding="utf-8"))
                    ts = data.get("ts")
                    if ts and ts != seen_status_ts:
                        seen_status_ts = ts
                        ch = _current_channel.get("channel") or _current_channel.get("last_channel")
                        if ch:
                            applied = data.get("applied", [])
                            failed = data.get("failed", [])
                            if applied or failed:
                                msg = "🔄 **自動更新**\n"
                                if applied:
                                    msg += "✅ 已套用: " + ", ".join(applied) + "\n"
                                if failed:
                                    msg += "❌ 失敗(已退回):\n" + "\n".join(
                                        f"   • {f['file']}: {f['reason']}" for f in failed) + "\n"
                                if data.get("needs_restart"):
                                    msg += "⚠️ 程式碼有更新, 任務結束後會自動重啟換新版"
                                await ch.send(msg)
                except Exception:
                    log.exception("[更新監看] 讀 status 失敗")

            # 2. 閒置重啟 (launcher 標記需重啟, 且沒任務在跑也沒人在等回覆)
            if RESTART_PENDING_FILE.exists() and active_tasks == 0 and not pending_tasks:
                ch = _current_channel.get("last_channel")
                if ch:
                    try:
                        await ch.send("🔄 套用新版程式碼, 重啟中... (5-10 秒)")
                    except Exception:
                        pass
                await asyncio.sleep(2)
                log.info("[更新監看] 偵測 restart_pending, 閒置重啟")
                _hard_exit(42)
        except Exception:
            log.exception("[更新監看] 迴圈錯誤")


# ===== v6.11: 凌晨整理排程 =====
NIGHTLY_HOUR = 2  # 凌晨 2 點


async def run_organize_and_report(channel=None, manual=False):
    """跑整理 + 推每日報告. channel=None 時用 last_channel."""
    try:
        report = await asyncio.to_thread(
            hermes_organizer.full_daily_report,
            CONV_LOG_DIR, CFG.HERMES_TRAINING_DIR, PROJECT_DIR
        )
    except Exception as e:
        log.exception("[整理] 失敗")
        report = f"❌ 整理失敗: {e}"

    ch = channel or _current_channel.get("last_channel")
    if ch:
        try:
            await send_long(ch, report, prefix="" if manual else "")
        except Exception:
            pass
    return report


async def nightly_organizer_loop():
    """背景常駐: 每天凌晨 2 點整理. 啟動時若今天該跑沒跑會補跑."""
    log.info(f"[凌晨整理] 啟動, 每天 {NIGHTLY_HOUR}:00 執行")
    # 啟動補跑: 如果現在已過今天 2 點, 而今天還沒跑過 -> 補跑
    try:
        now = datetime.now()
        today = date.today().isoformat()
        already = await asyncio.to_thread(
            hermes_organizer.has_run_on, CFG.HERMES_TRAINING_DIR, today
        )
        if now.hour >= NIGHTLY_HOUR and not already:
            log.info("[凌晨整理] 啟動補跑 (今天該跑未跑)")
            await run_organize_and_report(manual=False)
    except Exception:
        log.exception("[凌晨整理] 啟動補跑錯誤")

    while True:
        try:
            # 每 10 分鐘檢查一次
            await asyncio.sleep(600)
            now = datetime.now()
            today = now.date().isoformat()
            if now.hour == NIGHTLY_HOUR:
                already = await asyncio.to_thread(
                    hermes_organizer.has_run_on, CFG.HERMES_TRAINING_DIR, today
                )
                if not already:
                    log.info("[凌晨整理] 觸發")
                    await run_organize_and_report(manual=False)
        except Exception:
            log.exception("[凌晨整理] 迴圈錯誤")


# ====================================================================
# 指令 handlers
# ====================================================================
async def cmd_reload(channel):
    """/reload — 立即重讀 config (yaml)"""
    try:
        reload_all_config()
        await channel.send(
            f"✅ Config 重讀完成\n"
            f"- Gemini 模型: `{CFG.GEMINI_MODEL}`\n"
            f"- Hedge 寬限: {CFG.CLAUDE_HEDGE_DELAY}s\n"
            f"- 反問上限: {CFG.MAX_USER_QUESTIONS_PER_TASK}\n"
            f"- 危險 patterns: {len(CFG.RULES.get('dangerous_patterns', []))} 條\n"
            f"- Admin patterns: {len(CFG.RULES.get('admin_required_patterns', []))} 條"
        )
    except Exception as e:
        log.exception("[/reload]")
        await channel.send(f"❌ 重讀失敗: {e}")


async def cmd_restart(channel):
    """/restart — 立即重啟 (退出 code 42, 由 run.bat 重新啟動)"""
    if active_tasks > 0:
        await channel.send(f"⚠️ 還有 {active_tasks} 個任務進行中, 等完成後會自動重啟")
        # 設個 flag, 任務結束時觸發
        update_state["pending_restart"] = True
        return
    await channel.send("🔄 重啟中... 5-10 秒後回來")
    await asyncio.sleep(2)
    log.info("[/restart] 觸發重啟")
    _hard_exit(42)


async def cmd_update_check(channel):
    """/update_check — 顯示 launcher 最近一次更新結果 (更新由 launcher 自動套用, 每 5 分鐘)"""
    if not UPDATE_STATUS_FILE.exists():
        await channel.send("ℹ️ 更新由 launcher 自動處理 (每 5 分鐘掃 updates/)。\n"
                           "目前還沒有更新紀錄。把檔案丟進 updates/ 等它自動套用即可。")
        return
    try:
        data = json.loads(UPDATE_STATUS_FILE.read_text(encoding="utf-8"))
        parts = [f"🔄 **最近更新** ({data.get('ts','')[:19]})"]
        if data.get("applied"):
            parts.append("✅ 已套用:\n" + "\n".join(f"  • {a}" for a in data["applied"]))
        if data.get("failed"):
            parts.append("❌ 失敗(已退回):\n" +
                         "\n".join(f"  • {f['file']}: {f['reason']}" for f in data["failed"]))
        if data.get("needs_restart"):
            parts.append("⚠️ 有程式碼更新, 任務結束後會自動重啟")
        # 還有沒套用的檔案?
        pending = [f.name for f in UPDATES_DIR.iterdir()
                   if f.is_file() and not f.name.startswith(("_", "."))]
        if pending:
            parts.append(f"⏳ 待套用 ({len(pending)} 個, launcher 5 分鐘內會處理): " +
                         ", ".join(pending))
        await channel.send("\n\n".join(parts))
    except Exception as e:
        await channel.send(f"讀取更新狀態失敗: {e}")

    if result.get("needs_restart"):
        await channel.send("⚠️ bot.py 有變動, 即將重啟 (5-10 秒)")
        await asyncio.sleep(3)
        _hard_exit(42)


# ===== /project 指令 =====
async def handle_project_cmd(message: discord.Message, args: list[str]):
    channel = message.channel
    if not args:
        active = get_active_project()
        await channel.send(f"📁 當前專案: **{active or '(無)'}**\n指令: new/end/list/resume/status")
        return

    sub = args[0].lower()
    rest = " ".join(args[1:])

    if sub == "new":
        if not rest:
            await channel.send("用法: `/project new <名字>`")
            return
        old = get_active_project()
        if old:
            try:
                archive_project(old)
                await channel.send(f"📦 已歸檔: **{old}**")
            except FileNotFoundError:
                pass
        create_project(rest)
        set_active_project(rest)
        await channel.send(f"🆕 已建立: **{rest}**")
    elif sub == "end":
        active = get_active_project()
        if not active:
            await channel.send("⚠️ 沒有進行中專案")
            return
        archive_project(active)
        set_active_project(None)
        await channel.send(f"📦 已歸檔: **{active}**")
    elif sub == "list":
        active_list, archived_list = list_projects()
        msg = "**🔄 進行中**\n" + ("\n".join(f"- {n}" for n in active_list) or "(無)")
        msg += "\n\n**📦 已歸檔(前 20)**\n" + ("\n".join(f"- {n}" for n in archived_list[:20]) or "(無)")
        if len(archived_list) > 20:
            msg += f"\n... 共 {len(archived_list)}"
        await channel.send(msg)
    elif sub == "resume":
        if not rest:
            await channel.send("用法: `/project resume <名字>`")
            return
        old = get_active_project()
        if old and old != rest:
            archive_project(old)
        if resume_project(rest):
            set_active_project(rest)
            await channel.send(f"🔄 已啟用: **{rest}**")
        else:
            await channel.send(f"❌ 找不到: {rest}")
    elif sub == "status":
        active = get_active_project()
        if not active:
            await channel.send("⚠️ 沒有進行中專案")
            return
        memory = load_project_memory(active)
        await send_long(channel, memory, prefix=f"📋 **{active}**\n```markdown\n")
        await channel.send("```")
    else:
        await channel.send(f"未知子指令: {sub}")


# ===== Claude 子程序 =====
async def _claude_with_heartbeat(channel, briefing: str, timeout: int, round_num: int,
                                 heartbeat_sec: int = 180) -> tuple[bool, str, int]:
    """v6.12: 跑 claude_subprocess, 但若超過 heartbeat_sec 還沒完成,
    定時發「還在處理中」避免使用者以為卡死。"""
    task = asyncio.create_task(claude_subprocess(briefing, timeout))
    elapsed = 0
    while True:
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=heartbeat_sec)
        except asyncio.TimeoutError:
            elapsed += heartbeat_sec
            try:
                await channel.send(f"⏳ 第 {round_num} 步還在處理中... (已 {elapsed // 60} 分鐘)")
            except Exception:
                pass
            # 繼續等


async def claude_subprocess(briefing: str, timeout: int) -> tuple[bool, str, int]:
    cmd = [CLAUDE_COMMAND, "-p", "--dangerously-skip-permissions"]
    started = datetime.now()
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=CLAUDE_WORKING_DIR,
        )
        stdout, stderr = await asyncio.wait_for(
            process.communicate(input=briefing.encode("utf-8")),
            timeout=timeout,
        )
        out = stdout.decode("utf-8", errors="replace").strip()
        err = stderr.decode("utf-8", errors="replace").strip()
        dur = int((datetime.now() - started).total_seconds() * 1000)
        if process.returncode != 0:
            return False, f"Claude 錯誤 (code {process.returncode}): {err or out}", dur
        return True, out, dur
    except asyncio.CancelledError:
        if process:
            try:
                process.kill()
            except Exception:
                pass
        raise
    except asyncio.TimeoutError:
        if process:
            try:
                process.kill()
            except Exception:
                pass
        dur = int((datetime.now() - started).total_seconds() * 1000)
        return False, f"Claude 逾時 ({timeout}s)", dur
    except FileNotFoundError:
        return False, f"找不到 Claude 執行檔 '{CLAUDE_COMMAND}'", 0


def parse_claude_status(output: str) -> tuple[str, str]:
    last = "\n".join(output.strip().split("\n")[-5:])
    for tag in ["[DONE]", "[CONTINUE]", "[NEED_PM]", "[NEED_USER]"]:
        if tag in last:
            return tag.strip("[]"), output.replace(tag, "").strip()
    return "UNCLEAR", output.strip()


def build_claude_briefing(task: str, project_memory: str, prior: str) -> str:
    template = CFG.PROMPTS["claude_briefing"]["template"]
    ctx_parts = []
    if project_memory:
        important = extract_important_sections(project_memory)
        if important:
            ctx_parts.append(f"【專案脈絡】\n{important}")
    if prior:
        ctx_parts.append(f"【之前輪次】\n{prior}")
    context_block = "\n\n".join(ctx_parts) if ctx_parts else "(無額外脈絡)"
    return template.format(context_block=context_block, task=task)


def build_degraded_briefing(user_message: str, project_memory: str) -> str:
    template = CFG.PROMPTS["claude_degraded"]["template"]
    if project_memory:
        important = extract_important_sections(project_memory)
        context_block = f"【專案脈絡】\n{important}" if important else "(無專案脈絡)"
    else:
        context_block = "(無專案脈絡)"
    return template.format(context_block=context_block, user_message=user_message)


# ===== Gemini 各 stage =====
async def classify_message(state: TaskState) -> tuple[str, str, list[str]]:
    output, dur = await gemini_call("classifier", state.raw_text)
    state.log.classification = output
    state.log.stats["gemini_calls"] = state.log.stats.get("gemini_calls", 0) + 1

    lines = output.strip().split("\n")
    first = lines[0].strip().upper()
    cls = "COMPUTER_TASK"
    for c in ("KNOWLEDGE", "ASK_USER", "COMPLEX_TASK", "COMPUTER_TASK"):
        if c in first:
            cls = c
            break

    questions = []
    if cls == "ASK_USER":
        m = re.search(r"QUESTIONS:\s*\n(.*?)$", output, re.DOTALL)
        if m:
            for line in m.group(1).strip().split("\n"):
                line = line.strip()
                if line and (line.startswith("-") or line.startswith("•") or line[0].isdigit()):
                    questions.append(line.lstrip("-•0123456789. "))

    return cls, output, questions


async def gemini_interpret(state: TaskState) -> str:
    extra = ""
    if state.project_memory:
        extra = "【當前專案記憶】\n" + state.project_memory
    out, dur = await gemini_call("interpreter", state.raw_text, extra)
    state.log.interpretation = {"speaker": "gemini", "model": CFG.GEMINI_MODEL, "duration_ms": dur, "output": out}
    state.log.stats["gemini_calls"] = state.log.stats.get("gemini_calls", 0) + 1
    return out


async def gemini_propose(state: TaskState) -> str:
    extra = ""
    if state.project_memory:
        extra = "【專案記憶】\n" + extract_important_sections(state.project_memory)
    out, dur = await gemini_call("proposer", state.raw_text, extra)
    state.log.stats["gemini_calls"] = state.log.stats.get("gemini_calls", 0) + 1
    return out


async def gemini_plan(state: TaskState) -> str:
    """v6.10: planner — 判斷知識/任務 + 規劃, 回傳原始輸出 ([ANSWER]... 或 [PLAN]...)"""
    extra = ""
    if state.project_memory:
        important = extract_important_sections(state.project_memory)
        if important:
            extra = "【專案記憶 (延續脈絡)】\n" + important
    out, dur = await gemini_call("planner", state.raw_text, extra)
    state.log.stats["gemini_calls"] = state.log.stats.get("gemini_calls", 0) + 1
    return out


async def gemini_supervise(state: TaskState) -> str:
    user_input = (
        f"=== 任務目標 ===\n{state.interpreted_task or state.raw_text}\n\n"
        f"=== 最終結果 ===\n{state.final_output[-6000:]}"
    )
    out, dur = await gemini_call("supervisor", user_input)
    state.log.supervision = {"speaker": "gemini", "duration_ms": dur, "raw": out}
    state.log.stats["gemini_calls"] = state.log.stats.get("gemini_calls", 0) + 1
    return out


async def ask_user_and_wait(channel, state: TaskState, questions: list[str], reason: str):
    state.user_question_count += 1
    state.log.user_questions.append({
        "round": state.user_question_count,
        "asked_at": datetime.now().isoformat(),
        "reason": reason,
        "questions": questions,
    })
    pending_tasks[channel.id] = state

    mention = f"<@{DISCORD_USER_ID}>"
    msg = f"{mention} 🤔 需要你的決定 (第 {state.user_question_count}/{CFG.MAX_USER_QUESTIONS_PER_TASK} 次):\n"
    if reason:
        msg += f"\n**理由**: {reason}\n"
    msg += "\n**問題**:\n" + "\n".join(f"• {q}" for q in questions) + "\n\n回覆訊息給我即可繼續。"
    await channel.send(msg)


# ===== v6.8: 提案選擇處理 =====
def _extract_plan(proposal_text: str, choice: str) -> Optional[str]:
    """從提案全文抽出指定方案 (A/B/C) 的內容.

    提案格式: === 方案 A: 基礎版 === ... === 方案 B: ... === 方案 C: ...
    choice: "A" / "B" / "C"
    回傳該方案的完整文字, 找不到回 None.
    """
    # 比對 === 方案 X 開頭, 抓到下一個 === 方案 或結尾
    pattern = rf"===\s*方案\s*{choice}\b.*?(?====\s*方案\s|\Z)"
    m = re.search(pattern, proposal_text, re.DOTALL | re.IGNORECASE)
    return m.group(0).strip() if m else None


async def handle_proposal_choice(channel, state: TaskState, reply: str):
    """v6.8: 使用者對複雜任務提案做出選擇後的處理.

    - 回 A/B/C: 抽出該方案, 直接送執行 (preset_cls=COMPUTER_TASK, 不重新分類)
    - 回其他文字: 當成自訂方案, 直接送執行
    這樣不會再繞回 COMPLEX_TASK 無限提案.
    """
    reply_clean = reply.strip()
    choice = reply_clean.upper()

    chosen_plan_text = None
    if choice in ("A", "B", "C"):
        chosen_plan_text = _extract_plan(state.proposal_text, choice)
        if chosen_plan_text:
            await channel.send(f"✅ 已選擇 **方案 {choice}**, 開始執行 (不再提案)")
        else:
            # 抽不出來 (提案格式跟預期不同) — 還是繼續, 用整份提案
            chosen_plan_text = state.proposal_text
            await channel.send(f"✅ 已選擇 **方案 {choice}** (解析方案內容失敗, 用完整提案), 開始執行")
    else:
        # 自訂方案
        chosen_plan_text = f"使用者自訂方案: {reply_clean}"
        await channel.send("✅ 收到自訂方案, 開始執行 (不再提案)")

    # 清掉提案標記, 避免再次進提案分支
    state.awaiting_proposal_choice = False
    state.chosen_plan = chosen_plan_text

    # 把選定方案組成明確的 interpreted_task, 直接餵執行流程
    state.interpreted_task = (
        f"=== 任務目標 ===\n{state.raw_text}\n\n"
        f"=== 已選定的執行方案 (使用者選擇: {choice}) ===\n{chosen_plan_text}\n\n"
        f"=== 完成判定 ===\n按照選定方案的步驟逐項完成。"
    )

    # 重置執行相關欄位
    state.rounds = []
    state.final_output = ""
    state.review = ""
    state.parallel_classifier_result = None
    state.parallel_claude_result = None

    # v6.10: 直接進執行階段 (interpreted_task 已填)
    await run_execute_phase(channel, state)


# ===== Hedge 流程 =====
async def run_hedged_classification(channel, state: TaskState) -> str:
    """
    v6.6: 並行 hedge, 完整追蹤兩邊狀態.

    任何時候都更新 state.log.parallel_status["gemini" / "claude"]:
      status: not_started / running / success / error / cancelled / timeout
      started_at, ended_at, duration_ms, error, result_preview
    """
    ps = state.log.parallel_status

    # === 包 Gemini, 一路追蹤 ===
    async def gemini_tracked():
        ps["gemini"]["status"] = "running"
        ps["gemini"]["started_at"] = datetime.now().isoformat()
        t0 = datetime.now()
        try:
            result = await classify_message(state)
            ps["gemini"]["status"] = "success"
            ps["gemini"]["ended_at"] = datetime.now().isoformat()
            ps["gemini"]["duration_ms"] = int((datetime.now() - t0).total_seconds() * 1000)
            ps["gemini"]["result_preview"] = f"cls={result[0]}"
            return result
        except asyncio.CancelledError:
            ps["gemini"]["status"] = "cancelled"
            ps["gemini"]["ended_at"] = datetime.now().isoformat()
            ps["gemini"]["duration_ms"] = int((datetime.now() - t0).total_seconds() * 1000)
            raise
        except GeminiUnavailableError as e:
            ps["gemini"]["status"] = "error"
            ps["gemini"]["ended_at"] = datetime.now().isoformat()
            ps["gemini"]["duration_ms"] = int((datetime.now() - t0).total_seconds() * 1000)
            ps["gemini"]["error"] = f"GeminiUnavailable (status {e.status_code})"
            raise
        except Exception as e:
            ps["gemini"]["status"] = "error"
            ps["gemini"]["ended_at"] = datetime.now().isoformat()
            ps["gemini"]["duration_ms"] = int((datetime.now() - t0).total_seconds() * 1000)
            ps["gemini"]["error"] = f"{type(e).__name__}: {e}"
            raise

    # === 包 Claude (含延遲), 一路追蹤 ===
    async def claude_tracked():
        ps["claude"]["status"] = "waiting"  # 寬限期內等待
        try:
            await asyncio.sleep(CFG.CLAUDE_HEDGE_DELAY)
        except asyncio.CancelledError:
            ps["claude"]["status"] = "cancelled"
            ps["claude"]["ended_at"] = datetime.now().isoformat()
            raise

        # 寬限到了, 真的啟動
        ps["claude"]["status"] = "running"
        ps["claude"]["started_at"] = datetime.now().isoformat()
        t0 = datetime.now()
        state.log.degraded_mode = True
        log.info(f"[Hedge] Claude 寬限到, 啟動降級執行")

        try:
            briefing = build_degraded_briefing(state.raw_text, state.project_memory)
            ok, output, dur = await claude_subprocess(briefing, CFG.CLAUDE_DEGRADED_TIMEOUT)
            ps["claude"]["ended_at"] = datetime.now().isoformat()
            ps["claude"]["duration_ms"] = dur
            ps["claude"]["result_preview"] = output[:200] if ok else f"FAILED: {output[:200]}"
            if ok:
                ps["claude"]["status"] = "success"
            elif "逾時" in output:
                ps["claude"]["status"] = "timeout"
                ps["claude"]["error"] = output
            else:
                ps["claude"]["status"] = "error"
                ps["claude"]["error"] = output[:500]
            return (ok, output, dur)
        except asyncio.CancelledError:
            ps["claude"]["status"] = "cancelled"
            ps["claude"]["ended_at"] = datetime.now().isoformat()
            ps["claude"]["duration_ms"] = int((datetime.now() - t0).total_seconds() * 1000)
            raise
        except Exception as e:
            ps["claude"]["status"] = "error"
            ps["claude"]["ended_at"] = datetime.now().isoformat()
            ps["claude"]["duration_ms"] = int((datetime.now() - t0).total_seconds() * 1000)
            ps["claude"]["error"] = f"{type(e).__name__}: {e}"
            raise

    gemini_task = asyncio.create_task(gemini_tracked())
    claude_task = asyncio.create_task(claude_tracked())

    done, _ = await asyncio.wait(
        [gemini_task, claude_task],
        return_when=asyncio.FIRST_COMPLETED
    )

    # === 分支處理 (邊處理邊更新 parallel_status) ===
    if gemini_task in done:
        try:
            result = gemini_task.result()
            state.parallel_classifier_result = result
            cls = result[0]

            if cls in ("KNOWLEDGE", "ASK_USER", "COMPLEX_TASK"):
                # 不需要 Claude, 取消
                claude_task.cancel()
                try:
                    await claude_task
                except (asyncio.CancelledError, Exception):
                    pass
                ps["winner"] = "gemini"
                ps["decision"] = f"Gemini 先回 cls={cls}, Claude 不需要"
                return "use_gemini_class"

            # COMPUTER_TASK
            if claude_task.done():
                # Claude 也意外完成了 (理論上稀少, Gemini 應該都比較快)
                try:
                    state.parallel_claude_result = claude_task.result()
                except Exception:
                    pass
                ps["winner"] = "gemini"
                ps["decision"] = "Gemini cls=COMPUTER_TASK, Claude 已完成但不採用(走正常多輪)"
            else:
                claude_task.cancel()
                try:
                    await claude_task
                except (asyncio.CancelledError, Exception):
                    pass
                ps["winner"] = "gemini"
                ps["decision"] = "Gemini cls=COMPUTER_TASK, Claude 取消(走正常多輪)"
            return "use_gemini_class"

        except GeminiUnavailableError:
            # Gemini 失敗, 等 Claude
            if not claude_task.done():
                try:
                    state.parallel_claude_result = await claude_task
                except (asyncio.CancelledError, Exception):
                    state.parallel_claude_result = (False, "Claude 也失敗", 0)
            else:
                try:
                    state.parallel_claude_result = claude_task.result()
                except Exception:
                    state.parallel_claude_result = (False, "Claude 也失敗", 0)

            # 看 Claude 結果
            claude_ok = state.parallel_claude_result and state.parallel_claude_result[0]
            if claude_ok:
                ps["winner"] = "claude"
                ps["decision"] = "Gemini 失效, Claude 接手成功"
            else:
                ps["winner"] = "both_failed"
                ps["decision"] = "Gemini 失效且 Claude 也沒成功"
            return "gemini_failed"

    else:
        # Claude 先回 (Gemini 真的卡住)
        try:
            state.parallel_claude_result = claude_task.result()
        except Exception as e:
            state.parallel_claude_result = (False, str(e), 0)

        # 給 Gemini 多 5 秒看會不會回來
        try:
            result = await asyncio.wait_for(asyncio.shield(gemini_task), timeout=5.0)
            state.parallel_classifier_result = result
            ps["winner"] = "claude"
            ps["decision"] = f"Claude 先回, Gemini 慢但有跟上 cls={result[0]}"
        except (asyncio.TimeoutError, GeminiUnavailableError):
            gemini_task.cancel()
            try:
                await gemini_task
            except (asyncio.CancelledError, Exception):
                pass
            claude_ok = state.parallel_claude_result and state.parallel_claude_result[0]
            ps["winner"] = "claude" if claude_ok else "both_failed"
            ps["decision"] = "Claude 先回, Gemini 仍未回來" if claude_ok else "兩邊都失敗"
            return "gemini_failed"

        return "use_claude_result"


# ===== 主工作流 =====
async def _maybe_pending_restart(channel):
    """v6.10: 任務結束後, 若有 pending restart 且沒有其他任務在跑, 觸發重啟"""
    if update_state.get("pending_restart") and active_tasks == 0:
        update_state["pending_restart"] = False
        try:
            await channel.send("✅ 所有任務完成, 重啟中...")
        except Exception:
            pass
        await asyncio.sleep(2)
        log.info("[pending restart] 觸發重啟")
        _hard_exit(42)


async def _save_memory_from_review(state: TaskState):
    """從監工 review 解析記憶更新並寫入專案"""
    if not state.project_name or not state.review:
        return
    updates = parse_memory_update(state.review)
    state.log.supervision["memory_updates"] = updates
    if updates:
        try:
            new_mem = merge_memory(state.project_memory, updates, state.raw_text)
            new_mem = await compact_memory_if_needed(new_mem)
            save_project_memory(state.project_name, new_mem)
        except Exception:
            log.exception("[記憶] 寫入失敗")


async def _save_memory_simple(state: TaskState, done: str = "", note: str = ""):
    """知識題等簡單情況, 直接寫一條記憶 (不經監工)"""
    if not state.project_name:
        return
    updates = {"ADD_DONE": done or "無", "NOTE": note or "無"}
    try:
        new_mem = merge_memory(state.project_memory, updates, state.raw_text)
        new_mem = await compact_memory_if_needed(new_mem)
        save_project_memory(state.project_name, new_mem)
    except Exception:
        log.exception("[記憶] 簡單寫入失敗")


# ========================================================
# v6.10 階段一: 規劃 (Gemini 判斷知識/任務 + 產 MD 計畫)
# ========================================================
async def run_plan_phase(channel, state: TaskState):
    global active_tasks
    active_tasks += 1
    state.started_at = datetime.now()
    _current_channel["channel"] = channel
    _current_channel["last_channel"] = channel
    _current_channel["last_seen_channel_id"] = channel.id

    try:
        await channel.send("🔄 規劃中...")
        try:
            raw = await gemini_plan(state)
        except GeminiUnavailableError:
            await channel.send("⚠️ Gemini 不可用, 改用 Claude 直接執行")
            await run_degraded_fallback(channel, state)  # 內含 _finalize
            return

        head = raw.strip()
        first_line = head.split("\n", 1)[0].upper()

        # --- 知識題: 直接答 ---
        if "[ANSWER]" in first_line:
            answer = re.sub(r"^.*?\[ANSWER\]\s*\**\s*", "", head, count=1,
                            flags=re.IGNORECASE | re.DOTALL)
            answer = answer.strip() or head
            state.final_output = answer
            state.log.final_response = {"speaker": "gemini", "type": "knowledge_answer",
                                        "content": answer}
            await send_long(channel, answer, prefix="💡 ")
            await _save_memory_simple(state, done=f"回答: {state.raw_text[:40]}", note=answer[:80])
            await _finalize(state, "OK")
            return

        # --- 任務: 產 MD 計畫, 等審批 ---
        # 清掉 tag 與可能殘留的 markdown 符號 (例如 Gemini 回 **[PLAN]**)
        plan_md = re.sub(r"^.*?\[PLAN\]\s*\**\s*", "", head, count=1,
                         flags=re.IGNORECASE | re.DOTALL)
        plan_md = plan_md.strip()
        if not plan_md:
            plan_md = head  # 萬一沒加 tag, 整段當計畫
        state.plan_md = plan_md

        # 存 MD 檔
        ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        plan_path = PLAN_DIR / f"{ts}_計畫.md"
        try:
            plan_path.write_text(f"# 任務: {state.raw_text}\n\n{plan_md}\n", encoding="utf-8")
            state.plan_md_path = str(plan_path)
        except Exception:
            log.exception("[計畫] 存檔失敗")

        mention = f"<@{DISCORD_USER_ID}>"
        await send_long(channel, plan_md, prefix=f"{mention} 📋 **執行計畫** (回「好」開始, 或說要改什麼)\n\n")

        state.awaiting_plan_approval = True
        pending_tasks[channel.id] = state
        # 等使用者回覆, 不 finalize
        return

    except Exception as e:
        log.exception("規劃階段錯誤")
        try:
            await channel.send(f"❌ 規劃出錯: {e}")
        except Exception:
            pass
        if state.log:
            await _finalize(state, "ERROR")
    finally:
        _current_channel["channel"] = None
        active_tasks -= 1
        await _maybe_pending_restart(channel)


# ========================================================
# v6.10 階段二: 執行 (Claude 做 + 監工 + 必要時重做)
# ========================================================
async def run_execute_phase(channel, state: TaskState):
    global active_tasks
    active_tasks += 1
    if not state.started_at:
        state.started_at = datetime.now()
    _current_channel["channel"] = channel
    _current_channel["last_channel"] = channel
    _current_channel["last_seen_channel_id"] = channel.id

    try:
        # 已批准的計畫當作 interpreted_task
        if not state.interpreted_task:
            state.interpreted_task = (
                f"=== 目標 ===\n{state.raw_text}\n\n=== 已批准計畫 ===\n{state.plan_md}"
            )

        round_num = 0
        prior_summary = ""
        verdict = "UNKNOWN"

        # 外層: 監工重做迴圈
        while True:
            # --- 內層: Claude 執行 (CONTINUE 可多輪) ---
            inner_done = False
            claude_failed = False
            while not inner_done:
                elapsed = (datetime.now() - state.started_at).total_seconds()
                if elapsed > CFG.TASK_HARD_LIMIT_SECONDS:
                    state.final_output = f"⏰ 超過 {CFG.TASK_HARD_LIMIT_SECONDS // 3600} 小時硬上限"
                    claude_failed = True
                    break

                round_num += 1
                if round_num == 1:
                    task = state.interpreted_task
                else:
                    try:
                        user_input = (
                            f"=== 整體目標 ===\n{state.interpreted_task}\n\n"
                            f"=== Claude 上一輪 ===\n{state.rounds[-1]['output'][-3000:]}\n\n"
                            "請給 Claude 下一輪要做什麼 (一段話, 簡短具體)。"
                        )
                        task, _ = await gemini_call("next_round_planner", user_input)
                        state.log.stats["gemini_calls"] = state.log.stats.get("gemini_calls", 0) + 1
                    except GeminiUnavailableError:
                        state.final_output = state.rounds[-1]["output"]
                        inner_done = True
                        break

                briefing = build_claude_briefing(task, state.project_memory, prior_summary)

                # 危險 / admin 偵測 (計畫已批准, 但仍攔危險動作再確認一次)
                danger = detect_dangerous(briefing)
                admin = detect_admin_required(briefing)
                if (danger or admin) and "[使用者已確認]" not in state.raw_text:
                    trigger = danger or admin
                    kind = "不可逆動作" if danger else "管理員權限"
                    await ask_user_and_wait(
                        channel, state,
                        [f"偵測到 {kind}: `{trigger}`", "確認執行? 回 `y` / `n`"],
                        f"任務: {task[:150]}"
                    )
                    return

                # v6.12: 開始這一步先通知, 並用心跳避免「埋頭沒下文」
                await channel.send(f"⚙️ 第 {round_num} 步執行中...")
                ok, output, dur = await _claude_with_heartbeat(
                    channel, briefing, CFG.CLAUDE_ROUND_TIMEOUT, round_num
                )
                state.log.stats["claude_calls"] = state.log.stats.get("claude_calls", 0) + 1
                state.rounds.append({"task": task, "output": output, "ok": ok, "duration_ms": dur})
                state.log.rounds.append({
                    "round": round_num, "speaker_in": "gemini", "addressed_to": "claude",
                    "task_assigned": task, "speaker_out": "claude",
                    "output": output[-2000:], "duration_ms": dur, "ok": ok,
                })

                if not ok:
                    # v6.12: 失敗立即通知
                    state.final_output = output
                    await channel.send(f"❌ 第 {round_num} 步失敗: {output[:300]}")
                    claude_failed = True
                    inner_done = True
                    break

                danger_out = detect_dangerous(output)
                admin_out = detect_admin_required(output)
                if (danger_out or admin_out) and "[使用者已確認]" not in state.raw_text:
                    trigger = danger_out or admin_out
                    kind = "不可逆動作" if danger_out else "管理員權限"
                    state.final_output = output
                    mention = f"<@{DISCORD_USER_ID}>"
                    await channel.send(f"{mention} 🚨 Claude 輸出含 {kind} `{trigger}`, 暫停")
                    claude_failed = True
                    inner_done = True
                    break

                status, body = parse_claude_status(output)
                # v6.12: 每段落完成回報 (精簡摘要)
                _preview = (body or "").strip().replace("\n", " ")[:120]
                await channel.send(f"✓ 第 {round_num} 步: {_preview}")
                if status == "DONE":
                    state.final_output = body
                    inner_done = True
                elif status in ("CONTINUE", "NEED_PM"):
                    prior_summary += f"\n[第 {round_num} 輪 {status}] {body[-500:]}"
                    continue
                elif status == "NEED_USER":
                    state.final_output = body
                    await ask_user_and_wait(channel, state, [body[-1000:]], "Claude 需要你決定")
                    return
                else:
                    state.final_output = body
                    inner_done = True

            # --- 監工 ---
            if claude_failed:
                verdict = "FAIL"
                state.review = "[FAIL] 執行失敗"
                break

            try:
                state.review = await gemini_supervise(state)
            except GeminiUnavailableError:
                state.review = "[OK] 監工不可用"

            vline = state.review.split("\n", 1)[0].strip().upper()

            # 監工要求重做
            if vline.startswith("[REDO]") and state.reexec_count < CFG.MAX_REEXECUTE:
                state.reexec_count += 1
                lines = state.review.split("\n")
                reason = lines[1].strip() if len(lines) > 1 else "需要重做"
                await channel.send(f"🔁 重做 ({state.reexec_count}/{CFG.MAX_REEXECUTE}): {reason}")
                prior_summary += f"\n[監工要求重做] {reason}"
                continue  # 回外層, 再執行一輪

            # OK / ASK / REDO但超上限 -> 收尾
            if vline.startswith("[OK]"):
                verdict = "OK"
            elif vline.startswith("[ASK]"):
                verdict = "ASK"
            elif vline.startswith("[REDO]"):
                verdict = "OK"  # 重做超上限, 當作盡力了
            else:
                verdict = "UNKNOWN"
            break

        state.log.supervision["verdict"] = verdict

        # 寫記憶
        await _save_memory_from_review(state)

        # 回報 (精簡)
        emoji = {"OK": "✅", "ASK": "🤔", "FAIL": "❌"}.get(verdict, "ℹ️")
        await send_long(channel, state.final_output, prefix=f"{emoji} ")

        if verdict == "ASK":
            mention = f"<@{DISCORD_USER_ID}>"
            reason_lines = re.split(r"=== 記憶更新 ===", state.review)[0].strip()
            await channel.send(f"{mention} 🤔 {reason_lines[:300]}")

        # v6.12: 完成後給「下一步建議」(成功才給, 失敗不給免得添亂)
        if verdict == "OK":
            try:
                tip = await advisor.suggest_next(
                    _gemini_raw_call, state.raw_text, state.final_output, state.project_memory
                )
                if tip:
                    await channel.send(tip)
            except Exception:
                log.exception("[advisor] 建議失敗 (略過)")

        state.log.final_response = {"speaker": "system", "type": "task_complete",
                                    "verdict": verdict, "content": state.final_output[:2000]}
        await _finalize(state, verdict)

    except GeminiUnavailableError as e:
        try:
            await channel.send(f"❌ Gemini 不可用 (status {e.status_code})")
        except Exception:
            pass
        if state.log:
            await _finalize(state, "FAIL")
    except Exception as e:
        log.exception("執行階段錯誤")
        try:
            await channel.send(f"❌ 內部錯誤: {e}")
        except Exception:
            pass
        if state.log:
            await _finalize(state, "ERROR")
    finally:
        _current_channel["channel"] = None
        active_tasks -= 1
        await _maybe_pending_restart(channel)


async def _report_both_failed(channel, state: TaskState):
    """v6.6: 兩邊都失敗時, 把 parallel_status 細節攤給使用者看"""
    ps = state.log.parallel_status
    g = ps["gemini"]
    c = ps["claude"]

    msg = "❌ **並行任務雙邊失敗**\n\n"
    msg += f"**Gemini**: `{g['status']}`"
    if g.get("duration_ms"):
        msg += f" (耗時 {g['duration_ms']}ms)"
    if g.get("error"):
        msg += f"\n  └ 錯誤: {g['error'][:200]}"
    msg += "\n\n"

    msg += f"**Claude**: `{c['status']}`"
    if c.get("duration_ms"):
        msg += f" (耗時 {c['duration_ms']}ms)"
    if c.get("error"):
        msg += f"\n  └ 錯誤: {c['error'][:200]}"
    msg += "\n\n"

    if ps.get("decision"):
        msg += f"判斷: {ps['decision']}\n"

    msg += "\n請稍後再試。詳細紀錄已存到 Hermes 訓練資料。"
    state.log.final_response = {
        "speaker": "system",
        "type": "both_failed",
        "parallel_status": ps,
    }
    await send_long(channel, msg)


async def report_degraded_result(channel, state, ok, output):
    mention = f"<@{DISCORD_USER_ID}>"
    if not ok:
        await send_long(channel, output, prefix="❌ **降級模式執行失敗**\n")
        state.log.final_response = {"speaker": "system", "type": "degraded_fail", "content": output[:1000]}
        return

    status, body = parse_claude_status(output)
    parts = re.split(r"\n---\s*\n", body, maxsplit=2)
    visible = parts[0].strip()
    self_report = ""
    memory_part = ""

    if len(parts) >= 2:
        if "我剛剛做了什麼" in parts[1] or "=== 我剛剛做了什麼" in parts[1]:
            self_report = parts[1].strip()
            memory_part = parts[2] if len(parts) >= 3 else ""
        else:
            memory_part = parts[1]

    state.final_output = visible
    elapsed = int((datetime.now() - state.started_at).total_seconds())
    header = f"⏱️ {elapsed} 秒 | ⚠️ **降級模式**"
    if state.project_name:
        header = f"📁 **{state.project_name}** | " + header

    await send_long(channel, visible, prefix=header + "\n📦 **執行結果**\n")
    if self_report:
        await send_long(channel, self_report, prefix=f"{mention} 📝 **Claude 自我交代**\n")
    if status == "NEED_USER":
        await channel.send(f"{mention} 🤔 Claude 需要你決定")

    if state.project_name and memory_part:
        updates = parse_memory_update(memory_part)
        state.log.supervision = {"raw": memory_part, "memory_updates": updates, "speaker": "claude (degraded)"}
        if updates:
            try:
                new_mem = merge_memory(state.project_memory, updates, state.raw_text)
                save_project_memory(state.project_name, new_mem)
            except Exception:
                log.exception("[降級] 寫記憶失敗")

    state.log.final_response = {"speaker": "claude", "type": "degraded_complete", "content": visible[:2000]}


async def run_degraded_fallback(channel, state: TaskState):
    state.log.degraded_mode = True
    mention = f"<@{DISCORD_USER_ID}>"
    await channel.send(f"{mention} ⚠️ **降級模式** (Gemini 不可用, Claude 接手, 可能較慢請稍候)")
    briefing = build_degraded_briefing(state.raw_text, state.project_memory)
    # v6.12 修: 降級流程也要心跳, 否則 Claude 跑久了完全沒下文 (埋頭沒回報)
    ok, output, dur = await _claude_with_heartbeat(
        channel, briefing, CFG.CLAUDE_DEGRADED_TIMEOUT, round_num=1
    )
    state.log.stats["claude_calls"] = state.log.stats.get("claude_calls", 0) + 1
    state.log.rounds.append({
        "round": 1, "speaker_in": "system", "addressed_to": "claude",
        "task_assigned": "[fallback degraded] " + state.raw_text[:200],
        "speaker_out": "claude", "output": output[-2000:],
        "duration_ms": dur, "ok": ok,
    })
    await report_degraded_result(channel, state, ok, output)
    await _finalize(state, "DEGRADED")


async def _finalize(state: TaskState, verdict: str = "UNKNOWN"):
    if state.log and state.started_at:
        state.log.ended_at = datetime.now().isoformat()
        state.log.duration_seconds = int((datetime.now() - state.started_at).total_seconds())
        state.log.save()
    save_hermes_training(state, verdict)


# ===== on_ready / on_message =====
@bot.event
async def on_ready():
    log.info(f"[Bot 已上線] {bot.user} (id={bot.user.id})")
    log.info(f"[監看伺服器] {DISCORD_GUILD_ID}")
    log.info(f"[Gemini] {CFG.GEMINI_MODEL}")
    log.info(f"[Hedge 寬限] {CFG.CLAUDE_HEDGE_DELAY}s")
    log.info(f"[Hermes 訓練] {CFG.HERMES_TRAINING_DIR}")
    log.info(f"[Updates 目錄] {UPDATES_DIR}")
    active = get_active_project()
    log.info(f"[當前專案] {active or '(無)'}")
    # 啟動更新檢查背景任務
    asyncio.create_task(update_checker_loop())
    # v6.11: 啟動凌晨整理背景任務
    asyncio.create_task(nightly_organizer_loop())


@bot.event
async def on_message(message: discord.Message):
    if message.author.id == bot.user.id:
        return
    if message.guild is None or message.guild.id != DISCORD_GUILD_ID:
        return

    raw_text = message.content.strip()
    if not raw_text:
        return

    log.info(f"[收到] {message.author} | {raw_text[:80]}")
    channel = message.channel
    _current_channel["last_channel"] = channel
    _current_channel["last_seen_channel_id"] = channel.id

    # 系統指令 (v6.5 新)
    if raw_text == "/reload":
        await cmd_reload(channel)
        return
    if raw_text == "/restart":
        await cmd_restart(channel)
        return
    if raw_text == "/update_check":
        await cmd_update_check(channel)
        return
    # v6.11: Hermes 整理相關指令
    if raw_text == "/整理" or raw_text == "/organize":
        await channel.send("🌙 開始整理 Hermes 訓練資料...")
        await run_organize_and_report(channel=channel, manual=True)
        return
    if raw_text == "/匯出" or raw_text == "/export":
        await channel.send("📤 匯出訓練資料成 JSONL...")
        try:
            db_path = CFG.HERMES_TRAINING_DIR / "hermes.db"
            out_dir = CFG.HERMES_TRAINING_DIR / "_export"
            result = await asyncio.to_thread(hermes_export.export, db_path, out_dir, "both")
            await channel.send(
                f"✅ 匯出完成 (在 training/_export/)\n"
                f"可訓練筆數: {result['usable']} / clean {result['clean_total']}\n"
                f"失敗對照: {result['failed']}\n"
                f"檔案: {', '.join(result['files'])}\n"
                f"⚠️ 訓練本身需 GPU, 資料太少效果有限, 建議多累積再訓練"
            )
        except FileNotFoundError:
            await channel.send("還沒有 hermes.db, 先打 `/整理` 產生訓練資料")
        except Exception as e:
            await channel.send(f"❌ 匯出失敗: {e}")
        return
    if raw_text == "/統計" or raw_text == "/stats":
        msg = await asyncio.to_thread(hermes_organizer.stats_report, CFG.HERMES_TRAINING_DIR)
        await channel.send(msg)
        return
    if raw_text == "/摘要" or raw_text == "/summary":
        msg = await asyncio.to_thread(hermes_organizer.daily_summary, CFG.HERMES_TRAINING_DIR)
        await channel.send(msg)
        return
    if raw_text.startswith("/隱藏") or raw_text.startswith("/hide"):
        parts = raw_text.split()
        if len(parts) < 2:
            await channel.send("用法: `/隱藏 <task_id前幾碼>` (從 /整理 報告或 log 找 task_id)")
            return
        msg = await asyncio.to_thread(
            hermes_organizer.set_flag, CFG.HERMES_TRAINING_DIR, parts[1], "hidden"
        )
        await channel.send(msg)
        return

    # 反問回覆 / 計畫審批 / 提案選擇
    if channel.id in pending_tasks:
        prev_state = pending_tasks.pop(channel.id)

        # v6.10: 等計畫審批
        if prev_state.awaiting_plan_approval:
            prev_state.awaiting_plan_approval = False
            low = raw_text.strip().lower()
            if low in ("y", "yes", "好", "確認", "ok", "可以", "執行", "開始", "go", "做"):
                # 同意 -> 進執行階段
                await channel.send("▶️ 開始執行...")
                await run_execute_phase(channel, prev_state)
            else:
                # 不是同意 -> 當成修改計畫的要求, 重新規劃
                prev_state.raw_text = prev_state.raw_text + f"\n\n[計畫調整要求] {raw_text}"
                prev_state.plan_md = ""
                await channel.send("🔄 依你的要求重新規劃...")
                await run_plan_phase(channel, prev_state)
            return

        # v6.8: 提案選擇 (舊流程, 保留相容)
        if prev_state.awaiting_proposal_choice:
            await handle_proposal_choice(channel, prev_state, raw_text)
            return

        # 一般反問回覆 (危險動作確認 / Claude NEED_USER)
        prev_state.raw_text = (
            prev_state.raw_text + f"\n\n[使用者回覆 #{prev_state.user_question_count}] " + raw_text
        )
        if raw_text.strip().lower() in ("y", "yes", "好", "確認", "ok", "可以", "繼續"):
            prev_state.raw_text += "\n[使用者已確認]"
        await channel.send("✅ 收到, 繼續...")
        # 反問通常發生在執行階段, 回執行
        await run_execute_phase(channel, prev_state)
        return

    # /project 指令
    if raw_text.startswith("/project"):
        args = raw_text[len("/project"):].strip().split()
        await handle_project_cmd(message, args)
        return

    # v6.10: 自動專案 — 沒有當前專案就自動建一個「預設」, 記憶自動延續
    project_name = get_active_project()
    if not project_name:
        project_name = "預設"
        create_project(project_name)
        set_active_project(project_name)
        log.info("[專案] 自動建立並啟用「預設」")
    project_memory = load_project_memory(project_name) if project_name else ""

    state = TaskState(
        raw_text=raw_text, project_name=project_name, project_memory=project_memory,
    )
    state.log = ConversationLog(
        task_id=str(uuid.uuid4()),
        started_at=datetime.now().isoformat(),
        user_id=str(message.author.id),
        raw_message=raw_text,
        project=project_name,
    )

    # v6.10: 進規劃階段
    await run_plan_phase(channel, state)


def main():
    # 開機先讀一次 config
    reload_all_config()
    _check_config()
    _init_gemini()
    log.info("=" * 50)
    log.info("Claude Orchestrator v6.12 啟動")
    log.info(f"Gemini: {CFG.GEMINI_MODEL}")
    log.info(f"Claude: {CLAUDE_COMMAND}")
    log.info(f"Updates 檢查間隔: {UPDATE_CHECK_INTERVAL // 60} 分鐘")
    log.info(f"Hedge 寬限: {CFG.CLAUDE_HEDGE_DELAY}s")
    log.info("=" * 50)
    bot.run(DISCORD_BOT_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
