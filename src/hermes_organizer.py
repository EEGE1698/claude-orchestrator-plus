"""
Hermes 訓練資料整理器 (v6.11)
==============================

獨立模組, 被 bot.py 在凌晨 2 點 (或 /整理 指令, 或啟動補跑) 呼叫。

做的事:
  1. 掃 logs/conversations/*.json (結構化任務紀錄, 最可靠的資料源)
  2. 彙整進 SQLite: hermes/training/hermes.db (內容不減, 全收)
  3. 標記 flag: clean / failed / hidden (隱藏不刪除)
  4. 產訓練集視圖: hermes/training/_dataset/ (成功配對 + 失敗反面教材)
  5. 附加功能: 每日摘要 / 失敗模式分析 / 指令範本萃取 / 統計 / 記憶體檢

設計原則:
  - 內容不減: 所有任務 (含失敗) 都進 DB
  - 隱藏而非刪除: flag='hidden' 的留在 DB 但不進訓練集
  - 冪等: 同一個 task_id 重跑只會 update, 不會重複
"""

import json
import logging
import sqlite3
from datetime import datetime, date
from pathlib import Path

log = logging.getLogger("orchestrator")


# ========== SQLite ==========
def _db_path(hermes_dir: Path) -> Path:
    return hermes_dir / "hermes.db"


def _connect(hermes_dir: Path) -> sqlite3.Connection:
    hermes_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_db_path(hermes_dir))
    conn.row_factory = sqlite3.Row
    return conn


def _init_db(conn: sqlite3.Connection):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS tasks (
        task_id        TEXT PRIMARY KEY,
        started_at     TEXT,
        ended_at       TEXT,
        duration_sec   INTEGER,
        project        TEXT,
        raw_message    TEXT,
        plan_md        TEXT,
        final_output   TEXT,
        verdict        TEXT,
        gemini_calls   INTEGER,
        claude_calls   INTEGER,
        user_questions INTEGER,
        degraded       INTEGER,
        fail_reason    TEXT,
        flag           TEXT DEFAULT 'clean',   -- clean / failed / hidden
        source_json    TEXT,
        organized_at   TEXT
    );
    CREATE TABLE IF NOT EXISTS organize_runs (
        run_date    TEXT PRIMARY KEY,   -- YYYY-MM-DD, 一天一筆 (冪等)
        ran_at      TEXT,
        scanned     INTEGER,
        added       INTEGER,
        updated     INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project);
    CREATE INDEX IF NOT EXISTS idx_tasks_flag ON tasks(flag);
    CREATE INDEX IF NOT EXISTS idx_tasks_started ON tasks(started_at);
    """)
    conn.commit()


def _verdict_to_flag(verdict: str, degraded: bool) -> str:
    """成敗 -> flag. 失敗的標 failed (當反面教材, 不刪)"""
    v = (verdict or "").upper()
    if v in ("FAIL", "ERROR", "ABORT"):
        return "failed"
    return "clean"


def _extract_from_json(data: dict) -> dict:
    """從一份 conversation JSON 抽出要進 DB 的欄位"""
    stats = data.get("stats", {}) or {}
    supervision = data.get("supervision", {}) or {}
    final_resp = data.get("final_response", {}) or {}
    verdict = supervision.get("verdict") or final_resp.get("verdict") or "UNKNOWN"

    # 失敗原因: 從 final_response / rounds 推
    fail_reason = ""
    if final_resp.get("type") in ("error", "gemini_unavailable"):
        fail_reason = final_resp.get("error", final_resp.get("type", ""))
    else:
        for r in (data.get("rounds") or []):
            if not r.get("ok", True):
                fail_reason = str(r.get("output", ""))[:300]
                break

    return {
        "task_id": data.get("task_id", ""),
        "started_at": data.get("started_at", ""),
        "ended_at": data.get("ended_at", ""),
        "duration_sec": data.get("duration_seconds", 0),
        "project": data.get("project") or "(無)",
        "raw_message": data.get("raw_message", ""),
        "plan_md": (data.get("interpretation", {}) or {}).get("output", ""),
        "final_output": (final_resp.get("content", "") or "")[:5000],
        "verdict": verdict,
        "gemini_calls": stats.get("gemini_calls", 0),
        "claude_calls": stats.get("claude_calls", 0),
        "user_questions": len(data.get("user_questions") or []),
        "degraded": 1 if data.get("degraded_mode") else 0,
        "fail_reason": fail_reason,
    }


def _upsert_task(conn: sqlite3.Connection, row: dict, source_json: str) -> str:
    """寫入或更新一筆. 回 'added' / 'updated' / 'skipped(hidden)'"""
    tid = row["task_id"]
    if not tid:
        return "skipped"
    cur = conn.execute("SELECT flag FROM tasks WHERE task_id = ?", (tid,))
    existing = cur.fetchone()

    # 已被使用者標 hidden 的, 保留 flag 不覆蓋 (尊重隱藏)
    if existing and existing["flag"] == "hidden":
        flag = "hidden"
        action = "updated"
    else:
        flag = _verdict_to_flag(row["verdict"], bool(row["degraded"]))
        action = "updated" if existing else "added"

    conn.execute("""
        INSERT INTO tasks (task_id, started_at, ended_at, duration_sec, project,
            raw_message, plan_md, final_output, verdict, gemini_calls, claude_calls,
            user_questions, degraded, fail_reason, flag, source_json, organized_at)
        VALUES (:task_id,:started_at,:ended_at,:duration_sec,:project,
            :raw_message,:plan_md,:final_output,:verdict,:gemini_calls,:claude_calls,
            :user_questions,:degraded,:fail_reason,:flag,:source_json,:organized_at)
        ON CONFLICT(task_id) DO UPDATE SET
            ended_at=excluded.ended_at, duration_sec=excluded.duration_sec,
            project=excluded.project, raw_message=excluded.raw_message,
            plan_md=excluded.plan_md, final_output=excluded.final_output,
            verdict=excluded.verdict, gemini_calls=excluded.gemini_calls,
            claude_calls=excluded.claude_calls, user_questions=excluded.user_questions,
            degraded=excluded.degraded, fail_reason=excluded.fail_reason,
            flag=excluded.flag, source_json=excluded.source_json,
            organized_at=excluded.organized_at
    """, {**row, "flag": flag, "source_json": source_json,
          "organized_at": datetime.now().isoformat()})
    return action


# ========== 主整理流程 ==========
def organize(conv_log_dir: Path, hermes_dir: Path) -> dict:
    """掃 JSON log -> SQLite -> 產訓練集. 回傳統計 dict."""
    conn = _connect(hermes_dir)
    _init_db(conn)

    scanned = added = updated = 0
    json_files = sorted(conv_log_dir.glob("*.json")) if conv_log_dir.exists() else []

    for jf in json_files:
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            log.warning(f"[整理] 跳過壞檔 {jf.name}")
            continue
        scanned += 1
        row = _extract_from_json(data)
        action = _upsert_task(conn, row, str(jf))
        if action == "added":
            added += 1
        elif action == "updated":
            updated += 1

    conn.commit()

    # 記錄今天跑過 (冪等: 一天一筆)
    today = date.today().isoformat()
    conn.execute("""
        INSERT INTO organize_runs (run_date, ran_at, scanned, added, updated)
        VALUES (?,?,?,?,?)
        ON CONFLICT(run_date) DO UPDATE SET
            ran_at=excluded.ran_at, scanned=excluded.scanned,
            added=excluded.added, updated=excluded.updated
    """, (today, datetime.now().isoformat(), scanned, added, updated))
    conn.commit()

    # 產訓練集視圖
    dataset_stats = _build_dataset(conn, hermes_dir)

    result = {"scanned": scanned, "added": added, "updated": updated, **dataset_stats}
    conn.close()
    log.info(f"[整理] 完成: {result}")
    return result


def _build_dataset(conn: sqlite3.Connection, hermes_dir: Path) -> dict:
    """產訓練集 md 配對. clean 進正面, failed 進反面, hidden 不收."""
    dataset_dir = hermes_dir / "_dataset"
    dataset_dir.mkdir(parents=True, exist_ok=True)

    # 成功案例 (按專案分組)
    clean_rows = conn.execute(
        "SELECT * FROM tasks WHERE flag='clean' ORDER BY project, started_at"
    ).fetchall()
    failed_rows = conn.execute(
        "SELECT * FROM tasks WHERE flag='failed' ORDER BY started_at"
    ).fetchall()

    # 正面教材
    clean_lines = ["# 訓練集 — 成功案例 (正面教材)", "",
                   f"產生時間: {datetime.now().isoformat()}", f"共 {len(clean_rows)} 筆", ""]
    cur_proj = None
    for r in clean_rows:
        if r["project"] != cur_proj:
            cur_proj = r["project"]
            clean_lines.append(f"\n## 專案: {cur_proj}\n")
        clean_lines.extend([
            f"### [{r['started_at'][:16]}] task {r['task_id'][:8]}",
            "**使用者指令:**", "```", (r["raw_message"] or "").strip(), "```",
            "**執行計畫:**", "```", (r["plan_md"] or "(無)").strip()[:1500], "```",
            "**結果:**", "```", (r["final_output"] or "").strip()[:2000], "```", "",
        ])
    (dataset_dir / "clean_成功案例.md").write_text("\n".join(clean_lines), encoding="utf-8")

    # 反面教材
    fail_lines = ["# 訓練集 — 失敗案例 (反面教材)", "",
                  f"產生時間: {datetime.now().isoformat()}", f"共 {len(failed_rows)} 筆",
                  "", "> 這些是失敗或錯誤的任務, 標記起來讓模型學「不該怎麼做」。", ""]
    for r in failed_rows:
        fail_lines.extend([
            f"### [{r['started_at'][:16]}] task {r['task_id'][:8]} — {r['verdict']}",
            "**使用者指令:**", "```", (r["raw_message"] or "").strip(), "```",
            "**失敗原因:**", "```", (r["fail_reason"] or "(未記錄)").strip()[:800], "```", "",
        ])
    (dataset_dir / "failed_反面教材.md").write_text("\n".join(fail_lines), encoding="utf-8")

    return {"dataset_clean": len(clean_rows), "dataset_failed": len(failed_rows)}


# ========== 附加功能 1: 每日摘要 ==========
def daily_summary(hermes_dir: Path) -> str:
    """昨天/今天的任務摘要 (給 Discord 推播)"""
    conn = _connect(hermes_dir)
    _init_db(conn)
    today = date.today().isoformat()
    rows = conn.execute(
        "SELECT verdict, project, flag FROM tasks WHERE started_at LIKE ?",
        (f"{today}%",)
    ).fetchall()
    conn.close()

    if not rows:
        return f"📊 **{today} 摘要**\n今天還沒有任務紀錄。"

    total = len(rows)
    ok = sum(1 for r in rows if (r["verdict"] or "").upper() == "OK")
    failed = sum(1 for r in rows if r["flag"] == "failed")
    projects = {}
    for r in rows:
        projects[r["project"]] = projects.get(r["project"], 0) + 1
    proj_str = ", ".join(f"{p}({c})" for p, c in sorted(projects.items(), key=lambda x: -x[1]))

    return (f"📊 **{today} 摘要**\n"
            f"任務 {total} 個 | ✅ 成功 {ok} | ❌ 失敗 {failed}\n"
            f"主題分布: {proj_str}")


# ========== 附加功能 2: 失敗模式分析 ==========
def failure_analysis(hermes_dir: Path) -> str:
    """統計最常失敗的指令類型 (簡單關鍵字分群)"""
    conn = _connect(hermes_dir)
    _init_db(conn)
    rows = conn.execute(
        "SELECT raw_message, fail_reason FROM tasks WHERE flag='failed'"
    ).fetchall()
    conn.close()

    if not rows:
        return "🔍 **失敗模式分析**\n目前沒有失敗紀錄, 很好。"

    # 簡單關鍵字分群
    buckets = {"安裝/設定": 0, "檔案操作": 0, "網路/連線": 0, "系統設定": 0,
               "程式/腳本": 0, "其他": 0}
    kw = {
        "安裝/設定": ["裝", "安裝", "install", "設定", "config"],
        "檔案操作": ["檔", "資料夾", "刪", "移", "複製", "file"],
        "網路/連線": ["連線", "網路", "遠端", "ip", "ping", "port"],
        "系統設定": ["電源", "休眠", "登錄", "registry", "服務", "排程"],
        "程式/腳本": ["script", "python", "程式", "code", "腳本"],
    }
    for r in rows:
        msg = (r["raw_message"] or "").lower()
        matched = False
        for bucket, words in kw.items():
            if any(w in msg for w in words):
                buckets[bucket] += 1
                matched = True
                break
        if not matched:
            buckets["其他"] += 1

    lines = [f"🔍 **失敗模式分析** (共 {len(rows)} 筆失敗)"]
    for bucket, count in sorted(buckets.items(), key=lambda x: -x[1]):
        if count > 0:
            lines.append(f"- {bucket}: {count} 次")
    return "\n".join(lines)


# ========== 附加功能 3: 指令範本萃取 ==========
def extract_templates(hermes_dir: Path, top_n: int = 5) -> str:
    """從成功案例萃取常用指令模式 (用前幾個詞分群)"""
    conn = _connect(hermes_dir)
    _init_db(conn)
    rows = conn.execute(
        "SELECT raw_message FROM tasks WHERE flag='clean'"
    ).fetchall()
    conn.close()

    if not rows:
        return "📋 **常用指令範本**\n還沒有足夠的成功案例。"

    # 用前 4 個字當指紋分群
    groups = {}
    for r in rows:
        msg = (r["raw_message"] or "").strip()
        if not msg:
            continue
        key = msg[:6]
        groups.setdefault(key, []).append(msg)

    top = sorted(groups.items(), key=lambda x: -len(x[1]))[:top_n]
    lines = ["📋 **常用指令範本** (你最常下的)"]
    for i, (key, msgs) in enumerate(top, 1):
        example = msgs[0][:50]
        lines.append(f"{i}. ({len(msgs)} 次) 例: {example}")
    return "\n".join(lines)


# ========== 附加功能 4: 統計查詢 ==========
def stats_report(hermes_dir: Path, days: int = 7) -> str:
    """近 N 天用量統計"""
    conn = _connect(hermes_dir)
    _init_db(conn)
    rows = conn.execute("SELECT * FROM tasks").fetchall()
    conn.close()

    if not rows:
        return "📈 **統計**\n還沒有資料。"

    total = len(rows)
    total_gemini = sum(r["gemini_calls"] or 0 for r in rows)
    total_claude = sum(r["claude_calls"] or 0 for r in rows)
    durations = [r["duration_sec"] or 0 for r in rows if r["duration_sec"]]
    avg_dur = int(sum(durations) / len(durations)) if durations else 0
    hidden = sum(1 for r in rows if r["flag"] == "hidden")
    failed = sum(1 for r in rows if r["flag"] == "failed")

    return (f"📈 **總統計** (全部 {total} 個任務)\n"
            f"Gemini 呼叫總數: {total_gemini}\n"
            f"Claude 呼叫總數: {total_claude}\n"
            f"平均每任務耗時: {avg_dur} 秒\n"
            f"失敗: {failed} | 已隱藏: {hidden}")


# ========== 附加功能 5: 記憶體檢 ==========
def memory_health_check(project_dir: Path, threshold: int = 8000) -> str:
    """檢查所有專案記憶 md 大小, 標出過大的"""
    if not project_dir.exists():
        return "🧠 **記憶體檢**\n找不到專案目錄。"
    mds = [f for f in project_dir.glob("*.md")]
    if not mds:
        return "🧠 **記憶體檢**\n還沒有專案記憶。"

    lines = [f"🧠 **記憶體檢** (共 {len(mds)} 個專案)"]
    big = []
    for f in mds:
        size = f.stat().st_size
        if size > threshold:
            big.append((f.stem, size))
    if big:
        lines.append("⚠️ 以下專案記憶偏大, 建議濃縮:")
        for name, size in sorted(big, key=lambda x: -x[1]):
            lines.append(f"- {name}: {size:,} bytes")
    else:
        lines.append("✅ 所有記憶大小正常。")
    return "\n".join(lines)


# ========== flag 操作: 隱藏 / 取消隱藏 ==========
# ========== flag 操作: 隱藏 / 取消隱藏 ==========
def has_run_on(hermes_dir: Path, run_date: str) -> bool:
    """檢查某天 (YYYY-MM-DD) 是否已整理過 (給排程補跑判斷)"""
    try:
        conn = _connect(hermes_dir)
        _init_db(conn)
        row = conn.execute(
            "SELECT 1 FROM organize_runs WHERE run_date=?", (run_date,)
        ).fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


def set_flag(hermes_dir: Path, task_id_prefix: str, flag: str) -> str:
    """把某任務標記 flag (hidden/clean/failed). task_id 可只給前幾碼."""
    conn = _connect(hermes_dir)
    _init_db(conn)
    rows = conn.execute(
        "SELECT task_id FROM tasks WHERE task_id LIKE ?", (f"{task_id_prefix}%",)
    ).fetchall()
    if not rows:
        conn.close()
        return f"找不到 task_id 開頭為 `{task_id_prefix}` 的任務。"
    if len(rows) > 1:
        conn.close()
        ids = ", ".join(r["task_id"][:8] for r in rows[:5])
        return f"符合的太多 ({len(rows)} 個): {ids}... 請給更完整的 task_id。"
    tid = rows[0]["task_id"]
    conn.execute("UPDATE tasks SET flag=? WHERE task_id=?", (flag, tid))
    conn.commit()
    conn.close()
    return f"✅ task `{tid[:8]}` 已標記為 **{flag}**" + (
        " (不會進訓練集, 但內容保留)" if flag == "hidden" else "")


# ========== 完整每日報告 (整理 + 5 功能彙整) ==========
def full_daily_report(conv_log_dir: Path, hermes_dir: Path, project_dir: Path) -> str:
    """凌晨整理後產生的完整報告 (給 Discord 推)"""
    org = organize(conv_log_dir, hermes_dir)
    parts = [
        f"🌙 **凌晨整理完成** ({date.today().isoformat()})",
        f"掃描 {org['scanned']} 筆 | 新增 {org['added']} | 更新 {org['updated']}",
        f"訓練集: 成功 {org['dataset_clean']} 筆 / 反面教材 {org['dataset_failed']} 筆",
        "",
        daily_summary(hermes_dir),
        "",
        failure_analysis(hermes_dir),
        "",
        extract_templates(hermes_dir),
        "",
        stats_report(hermes_dir),
        "",
        memory_health_check(project_dir),
    ]
    return "\n".join(parts)
