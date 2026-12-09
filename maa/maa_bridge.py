#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
maa_bridge.py ── MAA (MaaAssistantArknights) 的非同步橋接層

給 claude-orchestrator-plus 用的 drop-in 模組。設計上刻意對齊你 bot 既有的模式：
  * asyncio.create_subprocess_exec（跟你 claude_subprocess() 一樣）
  * Windows 上用 taskkill /F /T 砍整棵程序樹（沿用你 /中止 的做法）
  * 逐行串流 stdout，方便即時回報進度到 Discord

為什麼走 maa-cli 而不是 Python binding (asst.py)：
  maa-cli 是官方 CLI，幫你處理 MaaCore 載入、資源自動更新、設定檔管理。
  Python binding 要自己管 DLL 路徑和資源版本，多一層會壞的東西。
  你要的即時進度，maa-cli 的 stdout 已經夠用了。

依賴：只有標準函式庫。
"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

IS_WINDOWS = platform.system() == "Windows"

# MuMu 模擬器 12：多開實例 0 的 ADB 埠固定是 16384，每多一個實例 +32
# （實例 1 = 16416、實例 2 = 16448…；若該埠被佔用則往上 +1）
MUMU12_BASE_PORT = 16384
MUMU_INSTANCE_STRIDE = 32


def mumu_address(instance: int = 0) -> str:
    return f"127.0.0.1:{MUMU12_BASE_PORT + instance * MUMU_INSTANCE_STRIDE}"


# ────────────────────────────────────────────────────────────── 結果物件


@dataclass
class MaaResult:
    ok: bool
    returncode: int = -1
    lines: list[str] = field(default_factory=list)
    elapsed: float = 0.0
    aborted: bool = False
    error: str = ""

    @property
    def tail(self) -> str:
        """取最後一段有意義的輸出，適合貼回 Discord。"""
        meaningful = [l for l in self.lines if l.strip()]
        return "\n".join(meaningful[-40:]) or "(無輸出)"


# ─────────────────────────────────────────────────────── 進度解析（給 Discord 用）

# maa-cli / MaaCore 的輸出裡值得回報的訊號
_PROGRESS_PATTERNS = [
    (re.compile(r"(StartUp|開始喚醒|开始唤醒)", re.I),           "🌅 啟動遊戲"),
    (re.compile(r"(Recruit|公開招募|公开招募)", re.I),           "📋 公開招募"),
    (re.compile(r"(Infrast|基建|换班|換班)", re.I),              "🏠 基建換班"),
    (re.compile(r"(Fight|作戰|作战|开始行动|開始行動)", re.I),   "⚔️ 作戰中"),
    (re.compile(r"(Mall|信用|商店)", re.I),                      "🛒 信用商店"),
    (re.compile(r"(Award|獎勵|奖励|领取|領取)", re.I),           "🎁 領取獎勵"),
    (re.compile(r"(Roguelike|集成戰略|集成战略|肉鴿|肉鸽)", re.I), "🎲 集成戰略"),
    (re.compile(r"(Copilot|自動戰鬥|自动战斗|作業|作业)", re.I), "🤖 自動作業"),
    (re.compile(r"(CloseDown|關閉遊戲|关闭游戏)", re.I),         "🌙 關閉遊戲"),
    (re.compile(r"(理智|Sanity|药|藥)", re.I),                   "💊 理智"),
    (re.compile(r"(連接|连接|Connect|Connected)", re.I),         "🔌 連線"),
]

_ERROR_PATTERNS = [
    re.compile(r"(連接失敗|连接失败|Connection failed|ConnectFailed)", re.I),
    re.compile(r"(識別失敗|识别失败|Recognition failed)", re.I),
    re.compile(r"(ERROR|FATAL|panic)", re.I),
]


def classify(line: str) -> tuple[str, str]:
    """回傳 (等級, 人話標籤)。等級為 info / warn / error。"""
    for pat in _ERROR_PATTERNS:
        if pat.search(line):
            return "error", line.strip()[:200]
    for pat, label in _PROGRESS_PATTERNS:
        if pat.search(line):
            return "info", label
    return "", ""


# ─────────────────────────────────────────────────────────────── 橋接主體


class MaaBridge:
    """一次只跑一個 MAA 任務。要並行請開多個實例 + 多個模擬器。"""

    def __init__(
        self,
        maa_bin: Optional[str] = None,
        adb_path: Optional[str] = None,
        address: str = mumu_address(0),
        config_dir: Optional[str] = None,
        default_timeout: int = 60 * 90,      # 肉鴿一輪可以很久，預設 90 分鐘
    ):
        self.maa_bin = maa_bin or shutil.which("maa")
        self.adb_path = adb_path or self._find_adb()
        self.address = address
        self.config_dir = config_dir
        self.default_timeout = default_timeout

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._stream_task: Optional[asyncio.Task] = None
        self._abort_requested = False
        self._lock = asyncio.Lock()
        self._current: str = ""

    # ---------------------------------------------------------- 環境探測

    @staticmethod
    def _find_adb() -> Optional[str]:
        """MuMu 自帶的 adb 在 shell 子目錄；優先用它，版本才對得上。"""
        candidates = [
            r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
            r"C:\Program Files (x86)\Netease\MuMuPlayer-12.0\shell\adb.exe",
            r"D:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
        ]
        for c in candidates:
            if os.path.isfile(c):
                return c
        return shutil.which("adb")

    def env(self) -> dict:
        e = dict(os.environ)
        e["PYTHONIOENCODING"] = "utf-8"
        e["NO_COLOR"] = "1"
        e.setdefault("MAA_LOG", "Info")
        if self.config_dir:
            e["MAA_CONFIG_DIR"] = self.config_dir
        return e

    def preflight(self) -> list[str]:
        """回傳問題清單。空清單 = 環境沒問題。"""
        problems = []
        if not self.maa_bin:
            problems.append(
                "PATH 裡找不到 maa。安裝：winget install MaaAssistantArknights.maa-cli\n"
                "裝完跑一次 `maa install` 下載 MaaCore 與資源。")
        if not self.adb_path:
            problems.append(
                "找不到 adb.exe。MuMu 自帶的在 <MuMu安裝目錄>\\shell\\adb.exe，"
                "建議直接指定路徑而不是靠 PATH。")
        return problems

    # ---------------------------------------------------------- ADB 連線

    async def ensure_device(self) -> tuple[bool, str]:
        """先 adb connect，再確認 device 真的在線。MAA 連不上多半掛在這一步。"""
        if not self.adb_path:
            return False, "找不到 adb.exe"

        try:
            p = await asyncio.create_subprocess_exec(
                self.adb_path, "connect", self.address,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(p.communicate(), timeout=30)
            connect_msg = out.decode("utf-8", "replace").strip()
        except asyncio.TimeoutError:
            return False, "adb connect 逾時"
        except Exception as e:
            return False, f"adb connect 失敗：{type(e).__name__}: {e}"

        try:
            p = await asyncio.create_subprocess_exec(
                self.adb_path, "devices",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(p.communicate(), timeout=30)
            devices = out.decode("utf-8", "replace")
        except Exception as e:
            return False, f"adb devices 失敗：{e}"

        host = self.address
        online = any(host in ln and "\tdevice" in ln for ln in devices.splitlines())
        if online:
            return True, f"✅ 已連上 {host}"

        hint = (
            f"❌ {host} 沒有上線\n"
            f"adb connect 回應：{connect_msg}\n\n"
            "檢查順序：\n"
            f"1. MuMu 開著嗎？模擬器沒開就沒有這個埠。\n"
            "2. 埠號對嗎？MuMu 多開時實例 0=16384、1=16416、2=16448。\n"
            "   模擬器選單 →「問題診斷」可以看到實際埠號。\n"
            "3. 是不是有另一個 adb server 版本衝突？先跑 adb kill-server 再試。\n"
            "4. MuMu 設定裡的「開啟 ADB 除錯」有打開嗎？"
        )
        return False, hint

    # ---------------------------------------------------------- 執行核心

    async def _stream(self, proc, on_line, lines):
        """逐行讀 stdout，即時丟給 callback。不會 buffer 到結束才吐。"""
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            lines.append(line)
            if on_line:
                try:
                    r = on_line(line)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    pass   # 進度回報壞掉不該影響任務本身

    async def run(
        self,
        args: list[str],
        on_line: Optional[Callable[[str], Awaitable | None]] = None,
        timeout: Optional[int] = None,
        label: str = "",
    ) -> MaaResult:
        if self._lock.locked():
            return MaaResult(False, error=f"MAA 正在跑「{self._current}」，先 /方舟停 或等它跑完。")

        problems = self.preflight()
        if problems:
            return MaaResult(False, error="\n\n".join(problems))

        async with self._lock:
            self._current = label or " ".join(args)
            ok, msg = await self.ensure_device()
            if not ok:
                self._current = ""
                return MaaResult(False, error=msg)

            cmd = [self.maa_bin, *args]
            t0 = time.monotonic()
            lines: list[str] = []

            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    env=self.env(),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
            except Exception as e:
                self._current = ""
                return MaaResult(False, error=f"啟動 maa 失敗：{type(e).__name__}: {e}")

            # 串流獨立成一個 task，這樣 abort() 才能主動取消它。
            # 不能只靠 readline() 讀到 EOF —— MAA 會拉起 MaaCore / adb 子程序，
            # 就算主程序被砍了，孫程序仍握著 stdout 的寫入端，EOF 永遠不會來，
            # readline() 就這樣卡到天荒地老。這正是「中止完沒反應」的成因。
            self._abort_requested = False
            stream_task = asyncio.create_task(self._stream(self._proc, on_line, lines))
            self._stream_task = stream_task

            try:
                await asyncio.wait_for(stream_task, timeout=timeout or self.default_timeout)
                rc = await asyncio.wait_for(self._proc.wait(), timeout=15)
                return MaaResult(rc == 0, rc, lines, time.monotonic() - t0)

            except asyncio.TimeoutError:
                await self._kill()
                return MaaResult(False, -1, lines, time.monotonic() - t0,
                                 error=f"⏱ 超過 {timeout or self.default_timeout}s，已強制終止")

            except asyncio.CancelledError:
                if self._abort_requested:
                    # 是我們自己呼叫 abort() 砍的 → 正常回報，不要把取消往上拋，
                    # 否則呼叫端會連帶被取消，進度訊息也來不及收尾。
                    return MaaResult(False, -1, lines, time.monotonic() - t0,
                                     aborted=True, error="已中止")
                # 外層 /中止 或 bot 關閉 → 砍掉程序樹後照實往上拋
                await self._kill()
                raise

            finally:
                if not stream_task.done():
                    stream_task.cancel()
                self._stream_task = None
                self._proc = None
                self._current = ""
                self._abort_requested = False

    async def _kill(self):
        """Windows 上一定要砍整棵樹 —— maa 會拉起 MaaCore 和 adb 子程序。"""
        p = self._proc
        if not p or p.returncode is not None:
            return
        try:
            if IS_WINDOWS:
                await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                        capture_output=True,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
            else:
                p.kill()
        except Exception:
            pass

        # 砍完程序還要主動取消串流，不能等 EOF（見 run() 裡的說明）
        st = self._stream_task
        if st and not st.done():
            st.cancel()

        try:
            await asyncio.wait_for(p.wait(), timeout=10)
        except Exception:
            pass

    async def abort(self) -> str:
        if not self._proc:
            return "目前沒有在跑的 MAA 任務。"
        name = self._current
        self._abort_requested = True
        await self._kill()
        return f"🛑 已中止「{name}」"

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def current(self) -> str:
        return self._current

    # ---------------------------------------------------------- 任務捷徑

    async def daily(self, task: str = "daily", **kw) -> MaaResult:
        """跑自訂任務檔（$MAA_CONFIG_DIR/tasks/<task>.toml）。"""
        return await self.run(["run", task, "--no-summary"], label=f"日常:{task}", **kw)

    async def fight(self, stage: str = "", times: int = 0,
                    medicine: int = 0, **kw) -> MaaResult:
        args = ["fight"]
        if stage:
            args.append(stage)
        if medicine:
            args += ["-m", str(medicine)]
        if times:
            args += ["--times", str(times)]
        return await self.run(args, label=f"作戰:{stage or '上次關卡'}", **kw)

    async def roguelike(self, theme: str = "JieGarden", **kw) -> MaaResult:
        return await self.run(["roguelike", theme], label=f"肉鴿:{theme}", **kw)

    async def copilot(self, uri: str, **kw) -> MaaResult:
        """uri 可以是 maa://12345 這種作業碼，或本機 JSON 檔路徑。"""
        return await self.run(["copilot", uri], label=f"作業:{uri}", **kw)

    async def startup(self, client: str = "", **kw) -> MaaResult:
        return await self.run(["startup"] + ([client] if client else []), label="啟動遊戲", **kw)

    async def closedown(self, client: str = "", **kw) -> MaaResult:
        return await self.run(["closedown"] + ([client] if client else []), label="關閉遊戲", **kw)
