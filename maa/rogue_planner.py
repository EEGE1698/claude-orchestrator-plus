#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rogue_planner.py ── 從關卡原始資料算出戰術，產生 MAA autopilot 骨架

你要的「先查敵人出怪再派幹員」，拆開來其實是三件事：
  1. 知道這關會出什麼、什麼時候出、從哪條路出  ← 遊戲資料裡全都有
  2. 知道哪些格子可以站人、是高台還是地面        ← 遊戲資料裡也有
  3. 把 1+2 變成 MAA 看得懂的部署計畫             ← 這支負責產骨架

MAA 的 autopilot schema 已經內建了觸發機制：
    "deploy_plan": [
      { "groups": ["地面阻擋"], "location": [6,4], "direction": "left",
        "condition": [0, 3] }        ← 累計擊殺數在 0~3 之間時部署
    ]
所以不需要即時看畫面算 —— 把擊殺數當時間軸，離線就能排好整場的部署順序。

用法：
    # 看這關長怎樣、出什麼怪
    python rogue_planner.py --stage level_rogue4_1-1

    # 產出 MAA autopilot 骨架
    python rogue_planner.py --stage level_rogue4_1-1 --emit out/蓄水池.json --name 蓄水池

    # 列出某個肉鴿主題的所有關卡
    python rogue_planner.py --list ro4

肉鴿主題代號： ro1=傀影  ro2=水月  ro3=薩米  ro4=薩卡茲  ro5=界園

⚠️ 這支產的是「骨架」不是「成品」。座標是真的、時序是真的、地形是真的，
   但「該把奶媽放哪一格」需要你看著地形圖決定。工具幫你把猜的部分縮到最小。

資料來源：Kengxxiao/ArknightsGameData（社群維護的遊戲資料鏡像）
繁中服的關卡結構與簡中服相同，只是內容延後，所以直接用 zh_CN 的資料。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.request

BASE = ("https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/"
        "master/zh_CN/gamedata/levels/obt/roguelike")
CACHE = pathlib.Path(os.environ.get("ROGUE_CACHE", "./_level_cache"))

THEMES = {"ro1": "傀影 Phantom", "ro2": "水月 Mizuki", "ro3": "薩米 Sami",
          "ro4": "薩卡茲 Sarkaz", "ro5": "界園 JieGarden"}


# ───────────────────────────────────────────────────────────── 取得關卡資料


def fetch_level(stage: str) -> dict:
    """stage 例如 level_rogue4_1-1。抓過的會快取到本機。"""
    theme = stage.split("_")[1].replace("rogue", "ro") if "_" in stage else "ro4"
    CACHE.mkdir(parents=True, exist_ok=True)
    local = CACHE / f"{stage}.json"

    if local.exists():
        return json.loads(local.read_text(encoding="utf-8"))

    url = f"{BASE}/{theme}/{stage}.json"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            raw = r.read().decode("utf-8")
    except Exception as e:
        raise SystemExit(
            f"抓不到 {stage}\n  {url}\n  {type(e).__name__}: {e}\n\n"
            f"檢查關卡代號拼法，或先用 --list {theme} 看有哪些關卡。")

    local.write_text(raw, encoding="utf-8")
    return json.loads(raw)


# ───────────────────────────────────────────────────────────────── 地形解析

# buildableType -> (顯示字元, 說明)
TILE_MARK = {
    "MELEE":  ("M", "地面可部署"),
    "RANGED": ("R", "高台可部署"),
    "NONE":   (None, ""),
}


def parse_terrain(level: dict):
    """回傳 (ascii_rows, melee_tiles, ranged_tiles)。座標一律用 MAA 的 [x, y]。

    Arknights 原始資料是 map[row][col]；MAA 的 location 是 [x, y] = [col, row]，
    原點在左上角。這裡直接轉成 MAA 的慣例，省得後面搞混。
    """
    md = level["mapData"]
    grid, tiles = md["map"], md["tiles"]

    rows, melee, ranged = [], [], []
    for y, row in enumerate(grid):
        line = ""
        for x, ti in enumerate(row):
            t = tiles[ti]
            b = t.get("buildableType")
            if b == "MELEE":
                line += "M"; melee.append((x, y))
            elif b == "RANGED":
                line += "R"; ranged.append((x, y))
            elif t.get("passableMask") == "FLY_ONLY":
                line += "."
            elif t.get("heightType") == "HIGHLAND":
                line += "#"
            else:
                line += "-"
        rows.append(line)
    return rows, melee, ranged


def render_terrain(rows: list[str]) -> str:
    w = len(rows[0]) if rows else 0
    out = ["    x: " + "".join(str(i % 10) for i in range(w)),
           "       " + "-" * w]
    for y, line in enumerate(rows):
        out.append(f"  y={y} | {line}")
    out += ["",
            "  M = 地面可部署    R = 高台可部署",
            "  - = 敵人走得過但不能站人    # = 高台不可部署    . = 只有飛行單位過得去"]
    return "\n".join(out)


# ───────────────────────────────────────────────────────────────── 出怪解析


def parse_waves(level: dict):
    """回傳 [(wave_index, [spawn, ...], wave_total)]，spawn 含累計擊殺數區間。"""
    result = []
    cumulative = 0
    for wi, w in enumerate(level.get("waves", [])):
        spawns, total = [], 0
        for fi, frag in enumerate(w.get("fragments", [])):
            for a in frag.get("actions", []):
                if a.get("actionType") != "SPAWN" or not a.get("key"):
                    continue
                cnt = a.get("count", 0)
                spawns.append({
                    "enemy": a["key"],
                    "count": cnt,
                    "route": a.get("routeIndex", -1),
                    "delay": a.get("preDelay", 0.0),
                    "interval": a.get("interval", 0.0),
                    "frag": fi,
                    "kill_from": cumulative,
                    "kill_to": cumulative + cnt,
                })
                cumulative += cnt
                total += cnt
        result.append((wi, spawns, total))
    return result


def parse_routes(level: dict) -> dict:
    """只回傳真正被引用到的 route，轉成 MAA 的 [x, y]。"""
    out = {}
    for i, r in enumerate(level.get("routes") or []):
        if not r:
            continue
        st, en = r.get("startPosition"), r.get("endPosition")
        if not st or not en:
            continue
        if st == en and st.get("row") == 0 and st.get("col") == 0:
            continue                      # 佔位用的空 route
        cps = [(c["position"]["col"], c["position"]["row"])
               for c in (r.get("checkpoints") or []) if c.get("position")]
        out[i] = {
            "start": (st["col"], st["row"]),
            "end": (en["col"], en["row"]),
            "motion": r.get("motionMode"),
            "checkpoints": cps,
        }
    return out


# ─────────────────────────────────────────────────────── 產出 MAA autopilot


def emit_autopilot(level: dict, stage_name: str) -> dict:
    """產 MAA I.S. autopilot 骨架。

    自動填好的：
      * 合法的可部署座標（從地形推出來的，不會是隨便編的）
      * condition 的擊殺數區間（從出怪累計數算的）
    要你自己調的：
      * 每個 group 到底該站哪一格 —— 看地形圖決定
      * groups 名稱要對得上你 recruitment.json 裡的分組名
    """
    rows, melee, ranged = parse_terrain(level)
    waves = parse_waves(level)
    total = sum(t for _, _, t in waves)

    # 起手位置：挑一個靠右（通常靠近藍門/防守側）的地面格
    home = max(melee, key=lambda p: (p[0], -p[1])) if melee else (0, 0)
    # 高台優先選中間偏後，射程覆蓋比較廣
    high = sorted(ranged, key=lambda p: (-p[0], p[1]))[:3]

    plan = [{
        "groups": ["地面阻擋", "其他地面"],
        "location": list(home),
        "direction": "left",
        "condition": [0, max(1, total // 4)],
        "_comment": "開場先立阻擋。位置請照地形圖挑真正的路口。",
    }]
    for i, p in enumerate(high):
        lo = (total // 4) * (i + 1)
        plan.append({
            "groups": ["高台輸出"] if i < 2 else ["單奶", "群奶"],
            "location": list(p),
            "direction": "left",
            "condition": [lo, min(total, lo + total // 2)],
            "_comment": f"第 {i+2} 手。condition 是累計擊殺數區間，全場共 {total} 隻。",
        })

    return {
        "stage_name": stage_name,
        "replacement_home": [{"location": list(home), "direction": "left"}],
        "blacklist_location": [],
        "deploy_plan": plan,
        "retreat_plan": [],
        "_generated": {
            "note": "rogue_planner.py 產生的骨架，座標與擊殺數為實際資料，站位需人工確認",
            "level_id": level.get("levelId"),
            "total_enemies": total,
            "waves": [{"wave": wi, "count": t} for wi, _, t in waves],
            "deployable_melee": [list(p) for p in melee],
            "deployable_ranged": [list(p) for p in ranged],
        },
    }


# ────────────────────────────────────────────────────────────────── 報告


def report(level: dict, stage: str):
    rows, melee, ranged = parse_terrain(level)
    waves = parse_waves(level)
    routes = parse_routes(level)
    total = sum(t for _, _, t in waves)

    print(f"\n{'='*70}\n  {stage}    levelId={level.get('levelId')}\n{'='*70}")

    print("\n【地形】")
    print(render_terrain(rows))
    print(f"\n  可部署：地面 {len(melee)} 格、高台 {len(ranged)} 格")
    print(f"  地面 {melee}")
    print(f"  高台 {ranged}")

    print(f"\n【出怪】全場共 {total} 隻，分 {len(waves)} 波")
    for wi, spawns, wtotal in waves:
        print(f"\n  ── wave {wi}　{wtotal} 隻 ──")
        for s in sorted(spawns, key=lambda s: s["delay"]):
            span = f"{s['delay']:.0f}s" + (
                f" 起每 {s['interval']:.0f}s 一隻" if s["count"] > 1 else "")
            print(f"    {s['enemy']:30} ×{s['count']:<3} route{s['route']:<3} "
                  f"{span:24} 擊殺數 {s['kill_from']}→{s['kill_to']}")

    if routes:
        print(f"\n【路線】實際使用 {len(routes)} 條（座標為 MAA 的 [x, y]）")
        for i, r in list(routes.items())[:12]:
            print(f"    route{i:<3} {r['start']} → {r['end']}　{r['motion'] or ''}")
        if len(routes) > 12:
            print(f"    …還有 {len(routes)-12} 條")

    print(f"\n【怎麼用這份資料】")
    print("  1. 看地形圖找路口 —— 敵人的 route 起點通常在左側，終點是你要守的藍門")
    print("  2. 阻擋放在敵人必經的 M 格，輸出放能覆蓋那格的 R 高台")
    print(f"  3. condition 用累計擊殺數當時間軸。這關總數 {total}，"
          f"例如 [0,{max(1,total//4)}] 代表開場那段")
    print("  4. --emit 產骨架，改完丟到 MAA 的 autopilot 資料夾\n")


def list_stages(theme: str):
    url = (f"https://api.github.com/repos/Kengxxiao/ArknightsGameData/contents/"
           f"zh_CN/gamedata/levels/obt/roguelike/{theme}")
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            items = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        raise SystemExit(f"列不出來：{type(e).__name__}: {e}\n（GitHub API 有速率限制，過幾分鐘再試）")
    names = sorted(i["name"][:-5] for i in items if i["name"].endswith(".json"))
    print(f"\n{theme}（{THEMES.get(theme, '?')}）共 {len(names)} 關：\n")
    for i in range(0, len(names), 3):
        print("  " + "".join(f"{n:34}" for n in names[i:i+3]))
    print()


def main():
    ap = argparse.ArgumentParser(description="從關卡資料產生 MAA autopilot 骨架")
    ap.add_argument("--stage", help="關卡代號，例如 level_rogue4_1-1")
    ap.add_argument("--list", metavar="THEME", help="列出主題下的關卡：ro1~ro5")
    ap.add_argument("--emit", metavar="PATH", help="輸出 autopilot JSON 的路徑")
    ap.add_argument("--name", help="stage_name，要跟遊戲內關卡名一致")
    args = ap.parse_args()

    if args.list:
        list_stages(args.list)
        return
    if not args.stage:
        ap.print_help()
        print("\n主題代號：" + "　".join(f"{k}={v}" for k, v in THEMES.items()))
        return

    level = fetch_level(args.stage)
    report(level, args.stage)

    if args.emit:
        data = emit_autopilot(level, args.name or args.stage)
        p = pathlib.Path(args.emit)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✅ 骨架已寫到 {p}")
        print("   下一步：對照上面的地形圖調整 deploy_plan 的 location，")
        print("   確認 groups 名稱跟你的 recruitment.json 對得上，再丟給 MAA。\n")


if __name__ == "__main__":
    main()
