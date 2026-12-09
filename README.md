# claude-orchestrator-plus

### 在 Discord 打字，就能指揮 Claude CLI 做事：先規劃、等你同意、再執行、有人監工

![python](https://img.shields.io/badge/Python-3-3776ab) ![discord](https://img.shields.io/badge/interface-Discord%20bot-5865f2) ![bot](https://img.shields.io/badge/bot-v6.29-2ea44f) ![os](https://img.shields.io/badge/used%20on-Windows-0078d4)

**[功能](#功能)** · **[系統需求](#系統需求)** · **[取得與執行](#取得與執行)** · **[已知限制](#已知限制)** · **[文件](#文件)**

---

## 介紹

人不在電腦前，也想用手機指揮電腦上的 Claude CLI 做事，又不希望它沒問過就動手。這個專案是一個 Discord bot：你在頻道裡傳一句話，它先判斷這是知識問題還是任務，任務就先產出一份計畫等你同意，同意後才交給 Claude CLI 執行，最後有一道監工把關。下面依痛點列出做法與實作位置。

- **不想它沒問過就動手** — 任務一律先由 Gemini 寫出 Markdown 計畫，等你同意才交給 Claude CLI 執行並留下紀錄；執行完由監工判斷結果是 OK 還是要 REDO，記憶延續到下一個任務（`src/bot_v6.12.py`）。
- **更新不想停機重來** — 新版檔案放進 `updates/`，啟動器每 5 分鐘檢查一次，讀檔案開頭 30 行裡的 `@UPDATE_TARGET` 標記決定放到哪，先驗證語法才套用，失敗的移到 `_applied/failed/` 並寫出原因（`launcher.py`）。程式碼更新需要重啟時，bot 等閒置才以結束碼 42 結束，啟動器再挑版本最高的 `bot_v*.py` 重跑；其他非 0 結束碼視為當掉，等 30 秒再重跑。

## 功能

- **規劃 → 同意 → 執行 → 監工** — 先由 Gemini 判斷類型並寫出 Markdown 計畫；你同意後交給 Claude CLI 執行並留下紀錄；監工判斷結果是 OK 還是要 REDO；記憶會延續到下一個任務。自動建立專案，輸出盡量精簡。
- **Hermes 訓練資料整理** — 每天凌晨 2 點（也可以用 `/整理`，或啟動時補跑）把任務紀錄整理進 SQLite，內容不減、全部收進去；標成 clean、failed 或 hidden（隱藏不刪除）；產出「成功配對」與「失敗反面教材」兩種訓練集視圖，另有每日摘要、失敗模式分析、指令範本萃取與統計。可匯出成 JSONL。
- **啟動器與熱更新** — `launcher.py` 幾乎不用改：它找 `src/` 裡版本最高的 `bot_v*.py` 來跑，每 5 分鐘看一次 `updates/`，檔案開頭有 `@UPDATE_TARGET` 標記就套用到目的地（先驗證語法，失敗的移到 `_applied/failed/` 並寫出原因）；bot 以結束碼 42 結束就換新版重跑，其他非 0 結束碼等 30 秒再重跑。
- **明日方舟遠端自動化（選用）** — 在 Discord 打 `/方舟 日常`、`/方舟 打 1-7 10`、`/方舟 肉鴿` 等指令，透過 maa-cli 控制模擬器裡的 MAA。細節在 [MAA 整合說明](maa/MAA整合說明.md)。
- **Discord 指令** — `/project`、`/organize`（`/整理`）、`/stats`（`/統計`）、`/summary`（`/摘要`）、`/hide`（`/隱藏 <task_id>`）、`/export`（`/匯出`）、`/reload`、`/restart`、`/update_check`。

## 系統需求

| 項目 | 需求 | 備註 |
|---|---|---|
| Python | 3 | 作者的環境是 3.14；程式裡沒有標最低版本 |
| Python 套件 | discord.py、python-dotenv、PyYAML、google-genai | |
| Claude CLI | 已安裝並登入 | 執行檔名稱由 `CLAUDE_COMMAND` 指定，預設 `claude` |
| Discord | bot token、伺服器 ID、你自己的使用者 ID | 只處理指定伺服器裡的訊息；使用者 ID 用來在完成時 @ 你 |
| Gemini | API key | 規劃階段使用 |
| 作業系統 | 作者在 Windows 上使用 | 完整包附 `run.bat`、`setup.bat`；其他系統沒有照這兩個腳本驗證過 |
| 明日方舟功能（選用） | MuMu 模擬器 12、maa-cli、繁中服 | 設定值 `global_resource`、`address` 要照自己的環境核對 |

環境變數放在 `.env`，範本是 [`.env.example`](.env.example)。

## 取得與執行

這個 repo 裡的 `src/` 是 bot v6.12 的散檔，缺 `hermes_export.py` 等模組，**不能直接跑**。可以執行的完整版本放在 [`releases/`](releases)：

1. 解壓縮 `claude-orchestrator-plus.zip`（或 `-debugged`，附 `updates/bot_v6.29.py` 與一份除錯報告）。
2. 把 `.env.example` 複製成 `.env`，填入自己的值。
3. 執行 `setup.bat` 準備環境（Claude Code 需要重新登入時也用它）。
4. 執行 `run.bat`，啟動器會套用 `updates/` 並啟動版本最高的 bot。

## 已知限制

- **bot 只依伺服器 ID 篩選訊息，沒有檢查是誰發的**：那個伺服器裡任何人的訊息都會被當成指令，而指令會交給 Claude CLI 執行。請只在只有你自己的私人伺服器使用。
- 散檔不完整（見上）；完整版本在 `releases/` 的壓縮包裡。
- `releases/` 的壓縮包已經移除對話紀錄、訓練資料、個人的計畫檔與第三方執行檔，所以解壓後 `personal/`、`logs/`、`training/` 是空的，會在執行時重新產生。
- 遊戲自動化在多數遊戲的條款裡都站不住腳，帳號安全沒有保證，風險自己評估。
- 規劃、監工與整理都依賴外部服務（Discord、Gemini、Claude），它們的行為、額度與收費不在這個專案的控制內。

## 文件

| 想知道 | 看這份 |
|---|---|
| 明日方舟自動化怎麼接進 bot | [maa/MAA整合說明.md](maa/MAA整合說明.md) |
| 設定檔（模型、提示詞、規則） | [`config/`](config) |
| 完整可執行的版本 | [`releases/`](releases) |
