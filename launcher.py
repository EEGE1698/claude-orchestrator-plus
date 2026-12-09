"""
Launcher — Claude Orchestrator 啟動器 (v6.12)
=============================================

極簡、幾乎永不改的啟動器。負責:
  1. 在 src/ 找最高版本的 bot_v*.py, 跑它 (subprocess)
  2. 每 5 分鐘掃 updates/ 資料夾, 自動套用更新:
     - 讀檔案開頭的 @UPDATE_TARGET 標記決定目的地;
       沒標記就用副檔名/檔名猜
     - 套用前驗證 (py 看語法, yaml 看能否解析)
     - 成功: 複製到目的地, 原檔移到 updates/_applied/, 結果寫 _status.json
     - 失敗: 不套用, 原檔移到 updates/_applied/failed/, 原因寫 _status.json
     - 若更新到 src/ (程式碼) -> 寫 .restart_pending, bot 閒置時會自己重啟
  3. bot 結束時:
     - exit 42 -> 重新挑最新版 bot 跑 (換新版/重啟)
     - exit 0  -> 正常結束, 停
     - 其他    -> 當掉, 30 秒後重跑

設計原則: launcher 自己幾乎不需要改, 所有會變的邏輯都在 src/ 的 bot 裡。
"""

import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent
SRC_DIR = ROOT / "src"
CONFIG_DIR = ROOT / "config"
UPDATES_DIR = ROOT / "updates"
APPLIED_DIR = UPDATES_DIR / "_applied"
FAILED_DIR = APPLIED_DIR / "failed"
STATUS_FILE = UPDATES_DIR / "_status.json"
RESTART_PENDING = UPDATES_DIR / ".restart_pending"

for d in (SRC_DIR, CONFIG_DIR, UPDATES_DIR, APPLIED_DIR, FAILED_DIR):
    d.mkdir(parents=True, exist_ok=True)

UPDATE_SCAN_INTERVAL = 5 * 60  # 每 5 分鐘掃一次 updates/
BOT_NAME_RE = re.compile(r"^bot_v(\d+)\.(\d+)\.py$")
TARGET_RE = re.compile(r"@UPDATE_TARGET:\s*(.+)")
_launcher_self_update = False  # launcher.py/run.bat 被更新時設 True


def log(msg):
    print(f"[Launcher {datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------- 挑最新版 bot ----------
def find_newest_bot() -> Path | None:
    candidates = []
    for f in SRC_DIR.glob("bot_v*.py"):
        m = BOT_NAME_RE.match(f.name)
        if m:
            candidates.append(((int(m.group(1)), int(m.group(2))), f))
    if not candidates:
        # 後備: 舊的 bot.py
        legacy = SRC_DIR / "bot.py"
        if legacy.exists():
            return legacy
        legacy_root = ROOT / "bot.py"
        if legacy_root.exists():
            return legacy_root
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[-1][1]


# ---------- 更新目的地判斷 ----------
def guess_target(src: Path) -> str | None:
    """回傳相對 ROOT 的目的地路徑字串, 猜不出回 None"""
    # 1. 讀開頭 30 行找 @UPDATE_TARGET
    try:
        with open(src, encoding="utf-8") as f:
            head = "".join([next(f) for _ in range(30)])
        m = TARGET_RE.search(head)
        if m:
            return m.group(1).strip()
    except StopIteration:
        try:
            head = src.read_text(encoding="utf-8")
            m = TARGET_RE.search(head)
            if m:
                return m.group(1).strip()
        except Exception:
            pass
    except Exception:
        pass

    # 2. 用檔名/副檔名猜
    name = src.name
    if BOT_NAME_RE.match(name) or name in ("hermes_organizer.py", "advisor.py", "bot.py"):
        return f"src/{name}"
    if name == "launcher.py":
        return "launcher.py"
    if name == "run.bat":
        return "run.bat"
    if src.suffix in (".yaml", ".yml"):
        return f"config/{name}"
    if src.suffix == ".md":
        return f"config/docs/{name}"
    if src.suffix == ".py":
        return f"src/{name}"
    return None


def validate(src: Path) -> tuple[bool, str]:
    try:
        if src.suffix == ".py":
            import ast
            ast.parse(src.read_text(encoding="utf-8"))
        elif src.suffix in (".yaml", ".yml"):
            import yaml
            yaml.safe_load(src.read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:200]}"
    return True, ""


def apply_updates() -> dict:
    """掃 updates/ 套用. 回傳 {applied, failed, needs_restart}"""
    applied, failed = [], []
    needs_restart = False

    files = [f for f in UPDATES_DIR.iterdir()
             if f.is_file() and not f.name.startswith(("_", "."))]
    for src in files:
        target_rel = guess_target(src)
        if not target_rel:
            failed.append({"file": src.name, "reason": "不知道該放哪 (可加 @UPDATE_TARGET 標記)"})
            _move(src, FAILED_DIR)
            continue

        ok, err = validate(src)
        if not ok:
            failed.append({"file": src.name, "reason": f"驗證失敗 {err}"})
            _move(src, FAILED_DIR)
            continue

        dst = ROOT / target_rel
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            # 備份舊檔
            if dst.exists():
                bak = APPLIED_DIR / f"{dst.name}.{datetime.now():%Y%m%d_%H%M%S}.bak"
                shutil.copy2(dst, bak)
            shutil.copy2(src, dst)
            applied.append(target_rel)
            _move(src, APPLIED_DIR)
            # 程式碼更新 -> 需要 bot 重啟 (bot 閒置時自己 exit 42)
            if target_rel.startswith("src/"):
                needs_restart = True
            # launcher/run.bat 自己更新 -> 也要 bot 閒置退出, 並讓 launcher 自己換版
            if target_rel in ("launcher.py", "run.bat"):
                needs_restart = True
                global _launcher_self_update
                _launcher_self_update = True
        except Exception as e:
            failed.append({"file": src.name, "reason": f"複製失敗 {e}"})

    if applied or failed:
        status = {
            "ts": datetime.now().isoformat(),
            "applied": applied,
            "failed": failed,
            "needs_restart": needs_restart,
        }
        STATUS_FILE.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"更新: 套用 {len(applied)}, 失敗 {len(failed)}, 需重啟={needs_restart}")
        if needs_restart:
            RESTART_PENDING.write_text(datetime.now().isoformat(), encoding="utf-8")

    return {"applied": applied, "failed": failed, "needs_restart": needs_restart}


def _move(src: Path, dest_dir: Path):
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / src.name
        if target.exists():
            target = dest_dir / f"{src.stem}.{datetime.now():%Y%m%d_%H%M%S}{src.suffix}"
        shutil.move(str(src), str(target))
    except Exception as e:
        log(f"移動 {src.name} 失敗: {e}")


# ---------- 主迴圈 ----------
def main():
    log("啟動器開始")
    while True:
        bot_file = find_newest_bot()
        if not bot_file:
            log("找不到任何 bot_v*.py, 等 30 秒")
            time.sleep(30)
            continue

        log(f"啟動 bot: {bot_file.name}")
        # 清掉重啟旗標 (要跑新版了)
        if RESTART_PENDING.exists():
            try:
                RESTART_PENDING.unlink()
            except Exception:
                pass

        proc = subprocess.Popen([sys.executable, str(bot_file)], cwd=str(ROOT))

        # 邊跑邊每 5 分鐘掃更新
        exit_code = None
        last_scan = time.time()
        while True:
            try:
                exit_code = proc.wait(timeout=10)
                break  # bot 結束了
            except subprocess.TimeoutExpired:
                pass
            if time.time() - last_scan >= UPDATE_SCAN_INTERVAL:
                last_scan = time.time()
                try:
                    apply_updates()
                except Exception as e:
                    log(f"掃更新出錯: {e}")
                # launcher/run.bat 自我更新: 不強殺, 已寫 restart_pending,
                # bot 會在閒置時 exit 42, 下面收到 42 時再決定換 launcher

        log(f"bot 結束, exit code = {exit_code}")
        if exit_code == 42:
            # 若是 launcher/run.bat 自我更新觸發的重啟 -> launcher 自己也結束, 讓 run.bat 重跑新 launcher
            if _launcher_self_update:
                log("launcher/run.bat 已更新, launcher 結束 -> run.bat 會重跑新版 launcher")
                sys.exit(0)
            log("重啟訊號, 重新挑最新版")
            try:
                apply_updates()
            except Exception:
                pass
            time.sleep(2)
            continue
        elif exit_code == 0:
            log("正常結束, 停止")
            break
        else:
            log(f"異常結束 (code {exit_code}), 30 秒後重啟")
            time.sleep(30)
            continue


if __name__ == "__main__":
    main()
