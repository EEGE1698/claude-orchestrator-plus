# MAA × claude-orchestrator-plus：明日方舟遠端自動化

繁中服 + MuMu 模擬器 12 + 你現有的 Discord bot。

---

## 一、先更新一下風險評估

上一輪我對遊戲自動化講了 UIPI 權限隔離、全螢幕黑畫面、反作弊硬體封鎖那些。**MuMu + MAA 這條路，那些一個都不適用**，我得說清楚：

| 上次警告的 | 這條路的實際狀況 |
|---|---|
| UIPI 擋掉輸入事件 | 不碰 Win32 輸入，走 ADB。無關 |
| 獨佔全螢幕截圖黑畫面 | 從 ADB 取畫面。無關 |
| DPI 縮放座標對不上 | 用模擬器內部解析度。無關 |
| DirectInput 沒反應 | MaaTouch 直接送 Android 觸控事件。無關 |
| 反作弊 HWID 封鎖 | 明日方舟沒有核心層反作弊。MAA 是四年以上的公開專案、社群普遍使用，沒有大規模封號紀錄 |

不是零風險 —— 自動化在多數遊戲的條款裡都站不住腳，帳號安全永遠不是保證。但這跟 Vanguard / EAC 那種等級差了好幾個數量級。這個判斷交給你，我只是要你知道兩者不是同一回事。

---

## 二、為什麼走 maa-cli 而不是 Python binding

MAA 有兩種對外接法：

| | maa-cli | Python binding (`asst.py`) |
|---|---|---|
| MaaCore 載入 | 自動 | 要自己找 DLL、對版本 |
| 資源更新 | `maa update` 一行 | 自己管 |
| 進度回報 | 讀 stdout | 真正的 callback，更細 |
| 會壞的地方 | 少 | 多 |

你的 bot 已經有一套成熟的 `create_subprocess_exec` + 程序樹砍除機制。走 CLI 等於複用它，新增的機器件最少。stdout 逐行串流拿到的進度，回報到 Discord 已經綽綽有餘。

---

## 三、安裝（你 MAA GUI 已經能跑，所以只差 CLI）

```powershell
winget install MaaAssistantArknights.maa-cli
maa install          # 下載 MaaCore 與資源
maa dir config       # 記下這個路徑，設定檔要放這裡
```

把 `maa_config/` 底下的檔案照結構複製到 `maa dir config` 印出來的目錄：

```
<config>/profiles/default.toml    連線設定
<config>/tasks/daily.toml         一鍵全日常
<config>/tasks/sanity.toml        純刷理智
<config>/tasks/rogue.toml         肉鴿
```

**兩個一定要自己核對的值**（你 GUI 跑得起來，照抄它的設定最保險）：

1. **`global_resource`** — 我填的是 `txwy`。到你的 MAA 安裝目錄看 `<MAA>\resource\global\` 底下實際有哪幾個資料夾，用**完全一致**的名字。這個拼錯 MAA 會完全認不出繁中服畫面。
2. **`address`** — MuMu 實例 0 是 `127.0.0.1:16384`，每多開一個實例 +32（16416、16448…）。模擬器選單 →「問題診斷」可以看到實際埠號。

驗證：

```powershell
maa run daily        # 直接跑一次，確認 CLI 這條路通
```

CLI 通了再接 bot。**不要**兩層一起 debug。

---

## 四、接進你的 bot

`maa_bridge.py` 和 `maa_commands.py` 放進 `src/`，然後在 `bot_v6.29.py` 的 `on_message()` 裡，跟其他 `/指令` 排在一起加兩行：

```python
from maa_commands import handle_maa_cmd, MAA_PREFIXES

# 放在 if raw_text == "/reload" 那一串之間
if any(raw_text.startswith(p) for p in MAA_PREFIXES):
    await handle_maa_cmd(channel, raw_text)
    return
```

指令：

```
/方舟 日常                一鍵全日常
/方舟 理智                只刷理智（上次關卡）
/方舟 打 1-7 10           指定關卡刷 10 次
/方舟 打 1-7 10 藥4       同上，允許吃 4 瓶理智藥
/方舟 肉鴿 [主題]         Phantom / Mizuki / Sami / Sarkaz / JieGarden
/方舟 作業 maa://12345    自動作業（作業碼或本機 JSON）
/方舟 狀態  /方舟 停  /方舟 連線
```

進度會即時更新在同一則 Discord 訊息上（最快 5 秒動一次，避免被限速）。

### 我在實測時抓到並修掉的一個 bug

`abort()` 砍掉 maa 主程序之後，`run()` 會卡死不返回。原因是 MAA 會拉起 MaaCore 和 adb 子程序，**孫程序仍握著 stdout 的寫入端**，`readline()` 永遠等不到 EOF。

這跟你 `bot_v6.29.py` 第 1526 行註解寫的「中止完沒反應 → busy 永不歸零 → 之後所有訊息被並行防護擋住」是同一類問題。修法是把串流獨立成 task，`abort()` 主動 cancel 它，不靠 EOF。我在 `maa_bridge.py` 裡註解標出來了，你 bot 主體那邊值得照同樣的思路檢查一次。

---

## 五、肉鴿戰術：你要的東西 MAA 已經有一半

你說「先去查敵人出怪再派幹員」。這件事拆開來是三層，好消息是**只有第三層需要你動手**：

| 層 | 誰負責 | 狀態 |
|---|---|---|
| 執行引擎（辨識畫面、點擊部署、判斷時機） | MAA | 已經有，很成熟 |
| 觸發機制（什麼時候派誰去哪） | MAA 的 autopilot schema | 已經有 |
| 戰術內容（實際的部署計畫） | 你 | ← 缺的是這個 |

MAA 的 I.S. autopilot schema 長這樣：

```json
{
  "stage_name": "蓄水池",
  "replacement_home": [{ "location": [10, 2], "direction": "left" }],
  "deploy_plan": [
    { "groups": ["地面阻擋"], "location": [10, 2],
      "direction": "left", "condition": [0, 6] }
  ]
}
```

**`condition: [6, 19]` 是累計擊殺數區間** —— 打死 6 隻到 19 隻之間，就部署 `groups` 裡優先序最高的可用幹員。等於用擊殺數當時間軸。

所以不需要即時看畫面算戰鬥 AI。**離線就能把整場的部署順序排好**，前提是你知道這關會出幾隻、什麼時候出、哪些格子能站人。

### 這些資料全都在遊戲檔案裡 —— `rogue_planner.py` 幫你挖出來

```bash
python rogue_planner.py --list ro4                      # 列出薩卡茲的所有關卡
python rogue_planner.py --stage level_rogue4_1-1        # 看這關的地形與出怪
python rogue_planner.py --stage level_rogue4_1-1 \
       --emit autopilot/蓄水池.json --name 蓄水池        # 產骨架
```

實跑的輸出長這樣：

```
【地形】
    x: 012345678901
  y=0 | .-..-..-..-.
  y=1 | .-R-M.RMR.-.
  y=2 | .MMMMMMMRRM.
  y=3 | .-M.RRRMMMM.

  M = 地面可部署    R = 高台可部署

【出怪】全場共 27 隻，分 2 波
  enemy_1071_dftman   ×10  route11  5s 起每 13s 一隻   擊殺數 1→11
  enemy_1012_dcross   ×2   route13  60s 起每 50s 一隻  擊殺數 12→14
  ...

【路線】route11  (1, 4) → (7, 4)   WALK
```

產出的 JSON 已經驗證過：**所有 `location` 都是真的可部署格、所有 `condition` 都在實際擊殺數範圍內**，不是編的。

### 誠實講工具的邊界

自動填好的：可部署座標、出怪時序、擊殺數區間、路線起訖。這些是硬資料。

**要你自己決定的：每個 group 站哪一格。** 這需要看懂地形 —— 哪裡是路口、哪個高台射程蓋得到那個路口。工具把猜測的範圍壓到最小，但沒有替你做戰術判斷。

要做到完全自動選位，需要在地圖上跑路徑分析找瓶頸格、再算射程覆蓋。那是可行的下一步，但先讓現在這套跑起來，你會很快發現真正需要客製的其實只有少數幾關。

### 建議的推進順序

1. **先用 MAA 內建的肉鴿跑**（`tasks/rogue.toml`，`mode = 1` 投資模式最穩）。它自帶社群維護的 autopilot，多數關卡夠用。
2. **記下哪幾關會翻車。** 不要一開始就想寫全部。
3. **只對那幾關**用 `rogue_planner.py` 產骨架、調站位。
4. 想認真打練度就把 `mode` 改成 `0`，`difficulty` 從 0～3 慢慢往上加。

> `mode = 1` 幾乎不打仗，寫再好的戰術腳本也用不上。要吃到 autopilot，得用 `mode` 0 / 2 / 5。

---

## 六、順手補一下你 bot 的 Claude 呼叫

跟方舟無關，但既然看到了。你的 `claude_subprocess()`：

```python
cmd = [CLAUDE_COMMAND, "-p", "--dangerously-skip-permissions"]
```

三個缺口：

1. **沒有 `--output-format json`** → 拿不到 `permission_denials`。任務回報「完成」但檔案沒動的時候，真正的原因就藏在這一欄，你現在看不到。
2. **沒有 session 延續** → 每次都是全新 session，沒有上下文。JSON 裡的 `session_id` 傳給 `--resume` 就能接續。
3. **`--dangerously-skip-permissions`** → 等於把整台機器交出去。改用 `--allowed-tools` 明確列舉，安全得多。

建議改成：

```python
cmd = [CLAUDE_COMMAND, "-p", prompt,
       "--output-format", "json",
       "--allowed-tools", "Read", "Edit", "Write", "Glob", "Grep",
                          "Bash(python:*)", "Bash(git status:*)",
       "--max-budget-usd", "1.00"]
if session_id:
    cmd += ["--resume", session_id]
```

這幾個旗標我上一輪在這邊實測跑過，組合可用。

---

## 七、關於那個 "Event loop is closed"

我測試收尾時看到這個噪音：

```
Exception ignored in: <function BaseSubprocessTransport.__del__>
RuntimeError: Event loop is closed
```

無害 —— 是事件迴圈關閉時還有殘留的 subprocess transport 在被回收。

**但這正是上一輪我警告的那個陷阱的源頭**：很多人看到這行就去 Google，然後複製貼上 `asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())`，結果 Windows 上所有 subprocess 直接壞掉。你現在沒踩到，別在未來為了消這個警告而踩下去。

---

## 檔案

| 檔案 | 用途 |
|---|---|
| `maa_bridge.py` | MAA 非同步橋接層。串流、逾時、中止都實測過 |
| `maa_commands.py` | Discord 指令層，含節流進度回報 |
| `rogue_planner.py` | 關卡資料 → autopilot 骨架 |
| `maa_config/profiles/default.toml` | 繁中服 + MuMu 連線設定 |
| `maa_config/tasks/daily.toml` | 一鍵全日常 |
| `maa_config/tasks/sanity.toml` | 純刷理智 |
| `maa_config/tasks/rogue.toml` | 肉鴿 |
