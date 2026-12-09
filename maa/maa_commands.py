#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
maa_commands.py ── 方舟指令的 Discord 處理層

放到 claude-orchestrator-plus/src/ 底下，然後在 bot 的 on_message() 裡加兩行：

    from maa_commands import handle_maa_cmd, MAA_PREFIXES

    # ── 放在其他 if raw_text == "/xxx" 之間就行 ──
    if any(raw_text.startswith(p) for p in MAA_PREFIXES):
        await handle_maa_cmd(channel, raw_text)
        return

指令：
    /方舟 日常                     一鍵全日常
    /方舟 理智                     只刷理智（上次關卡）
    /方舟 打 1-7 10                指定關卡刷 10 次
    /方舟 打 1-7 10 藥4            同上，允許吃 4 瓶理智藥
    /方舟 肉鴿                     用 tasks/rogue.toml 的設定跑
    /方舟 肉鴿 Sarkaz              指定主題
    /方舟 作業 maa://12345         跑自動作業（作業碼或本機 JSON）
    /方舟 狀態                     現在在跑什麼
    /方舟 停                       中止
    /方舟 連線                     只測 ADB 連線，不跑任務
"""

from __future__ import annotations

import asyncio
import time

from maa_bridge import MaaBridge, classify, mumu_address

MAA_PREFIXES = ("/方舟", "/maa", "/ark")

# 單一實例。要多開模擬器就改成 dict[str, MaaBridge]。
bridge = MaaBridge(
    address=mumu_address(0),           # MuMu 實例 0 → 127.0.0.1:16384
    # config_dir=r"C:\Users\你\AppData\Roaming\maa\config",   # 需要時再指定
)

HELP = """**方舟指令**
`/方舟 日常` — 一鍵全日常（開遊戲→領獎→公招→基建→刷理智→商店→關遊戲）
`/方舟 理智` — 只刷理智，用上次的關卡
`/方舟 打 1-7 10` — 打 1-7 十次
`/方舟 打 1-7 10 藥4` — 同上，允許吃 4 瓶理智藥
`/方舟 肉鴿 [主題]` — 主題：Phantom / Mizuki / Sami / Sarkaz / JieGarden
`/方舟 作業 <作業碼或路徑>` — 跑自動作業
`/方舟 狀態` / `/方舟 停` / `/方舟 連線`"""


# ──────────────────────────────────────────── 進度回報（節流，避免被 Discord 限速）


class Progress:
    """把 MAA 的 stdout 濃縮成一則會自我更新的 Discord 訊息。

    重點是節流：MAA 一秒可以吐好幾十行，每行都去 edit 會被 Discord rate limit
    擋到訊息延遲好幾分鐘。這裡最快 5 秒才動一次。
    """

    MIN_INTERVAL = 5.0

    def __init__(self, channel, title: str):
        self.channel = channel
        self.title = title
        self.msg = None
        self.stage = "準備中…"
        self.errors: list[str] = []
        self.t0 = time.monotonic()
        self._last_edit = 0.0
        self._dirty = False

    async def start(self):
        self.msg = await self.channel.send(self._render())

    def feed(self, line: str):
        level, label = classify(line)
        if level == "error":
            if label not in self.errors:
                self.errors.append(label)
                self._dirty = True
        elif level == "info" and label != self.stage:
            self.stage = label
            self._dirty = True

    def _render(self) -> str:
        mins = (time.monotonic() - self.t0) / 60
        body = f"**{self.title}**\n{self.stage}　`{mins:.1f} 分`"
        if self.errors:
            body += "\n⚠️ " + "\n⚠️ ".join(self.errors[-3:])
        return body

    async def tick(self):
        now = time.monotonic()
        if not self._dirty or now - self._last_edit < self.MIN_INTERVAL:
            return
        self._dirty = False
        self._last_edit = now
        try:
            if self.msg:
                await self.msg.edit(content=self._render())
        except Exception:
            pass

    async def finish(self, result):
        mins = result.elapsed / 60
        if result.aborted:
            head = f"🛑 **{self.title}** 已中止"
        elif result.ok:
            head = f"✅ **{self.title}** 完成　`{mins:.1f} 分`"
        else:
            head = f"❌ **{self.title}** 失敗　`{mins:.1f} 分`"

        detail = result.error or ""
        if not result.ok and not detail:
            detail = result.tail[-1200:]

        text = head + (f"\n```\n{detail[:1500]}\n```" if detail else "")
        try:
            if self.msg:
                await self.msg.edit(content=text)
            else:
                await self.channel.send(text)
        except Exception:
            await self.channel.send(text[:1900])


async def _run_with_progress(channel, title: str, coro_factory):
    """跑任務並持續更新進度訊息。coro_factory(on_line) -> coroutine"""
    prog = Progress(channel, title)
    await prog.start()

    stop = asyncio.Event()

    async def ticker():
        while not stop.is_set():
            await prog.tick()
            try:
                await asyncio.wait_for(stop.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass

    t = asyncio.create_task(ticker())
    try:
        result = await coro_factory(prog.feed)
    except asyncio.CancelledError:
        stop.set()
        await t
        from maa_bridge import MaaResult
        await prog.finish(MaaResult(False, aborted=True, error="收到中止指令"))
        raise
    finally:
        stop.set()
        await asyncio.gather(t, return_exceptions=True)

    await prog.finish(result)
    return result


# ────────────────────────────────────────────────────────── 指令解析與分派


def _parse_fight(args: list[str]) -> tuple[str, int, int]:
    """解析「打 1-7 10 藥4」→ (關卡, 次數, 理智藥數)"""
    stage, times, medicine = "", 0, 0
    for a in args:
        if a.startswith("藥") or a.lower().startswith("med"):
            digits = "".join(c for c in a if c.isdigit())
            medicine = int(digits) if digits else 999
        elif a.isdigit():
            times = int(a)
        elif not stage:
            stage = a
    return stage, times, medicine


async def handle_maa_cmd(channel, raw_text: str):
    parts = raw_text.split()
    args = parts[1:]

    if not args or args[0] in ("help", "說明", "?"):
        await channel.send(HELP)
        return

    sub, rest = args[0], args[1:]

    # ── 狀態 / 停 / 連線：不進佇列，隨時可用 ──
    if sub in ("狀態", "status"):
        if bridge.busy:
            await channel.send(f"🔄 正在跑：**{bridge.current}**")
        else:
            await channel.send("💤 目前閒置。")
        return

    if sub in ("停", "stop", "中止", "abort"):
        await channel.send(await bridge.abort())
        return

    if sub in ("連線", "connect", "conn"):
        ok, msg = await bridge.ensure_device()
        await channel.send(msg if ok else f"```\n{msg}\n```")
        return

    if bridge.busy:
        await channel.send(f"⚠️ 正在跑「{bridge.current}」。先 `/方舟 停`，或等它結束。")
        return

    # ── 會實際跑 MAA 的指令 ──
    if sub in ("日常", "daily"):
        await _run_with_progress(
            channel, "方舟日常",
            lambda cb: bridge.daily("daily", on_line=cb, timeout=60 * 60))

    elif sub in ("理智", "sanity"):
        await _run_with_progress(
            channel, "刷理智",
            lambda cb: bridge.daily("sanity", on_line=cb, timeout=60 * 60))

    elif sub in ("打", "fight", "刷"):
        stage, times, medicine = _parse_fight(rest)
        title = f"作戰 {stage or '上次關卡'}" + (f" ×{times}" if times else "")
        await _run_with_progress(
            channel, title,
            lambda cb: bridge.fight(stage, times, medicine, on_line=cb, timeout=60 * 90))

    elif sub in ("肉鴿", "rogue", "roguelike", "集成戰略"):
        theme = rest[0] if rest else "JieGarden"
        await _run_with_progress(
            channel, f"肉鴿 {theme}",
            lambda cb: bridge.roguelike(theme, on_line=cb, timeout=60 * 180))

    elif sub in ("作業", "copilot"):
        if not rest:
            await channel.send("要給作業碼或 JSON 路徑，例如 `/方舟 作業 maa://12345`")
            return
        await _run_with_progress(
            channel, f"自動作業 {rest[0]}",
            lambda cb: bridge.copilot(rest[0], on_line=cb, timeout=60 * 30))

    else:
        await channel.send(f"不認得 `{sub}`。\n\n{HELP}")
