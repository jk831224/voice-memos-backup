# 語音備忘錄備份（VOICE_MEMOS-Backup）

把 Mac 上的語音備忘錄（Voice Memos），包含 iPhone 經 iCloud 同步過來的錄音，**每小時自動增量備份**到這個資料夾。備份完就可以放心在 iPhone 刪錄音、釋放空間。

- 新錄音會自動複製過來
- 在 App 裡改標題，備份檔名會跟著改
- 在 App 裡刪掉的錄音，**備份檔會保留**，只在紀錄裡標記「App 內已刪除」
- 全程在本機執行，不用網路，不呼叫任何 AI 模型

---

## 為什麼需要這個

iCloud 同步會把刪除也同步過去：在 iPhone 刪掉錄音，Mac 上的語音備忘錄也會跟著消失。所以「已經同步到 Mac」不等於「已經備份」。這個工具把錄音複製到 iCloud 管不到的資料夾，另外記錄每一則的狀態。

適合：有 iPhone + Mac、開著 iCloud 語音備忘錄同步、錄音量大的人。開發的來龍去脈見 [DEVLOG.md](DEVLOG.md)。

---

## 第一次使用

需求：macOS、Python 3.9 以上（沒有的話執行 `xcode-select --install`），以及 Mac 上的語音備忘錄看得到 iPhone 的錄音。

1. **把資料夾放在家目錄最上層，命名為 `~/VOICE_MEMOS-Backup`。**
   不要放在 `~/Documents`、`~/Desktop`、iCloud Drive 或任何雲端同步資料夾。iCloud 會同步刪除，雲端同步也可能弄壞使用中的資料庫。
2. **檢查狀態**（只讀取，不改任何東西）：

   ```bash
   cd ~/VOICE_MEMOS-Backup && python3 bootstrap.py check
   ```

3. **安裝排程**（先看會做什麼，確認後再正式執行）：

   ```bash
   python3 bootstrap.py install --dry-run
   ```

   ```bash
   python3 bootstrap.py install
   ```

4. **授權完整磁碟取用權限。** 安裝後排程會立刻試跑一次，第一次會因為沒權限而失敗並跳通知，這是正常的。到「系統設定 → 隱私權與安全性 → 完整磁碟取用權限」，打開名為 **「applet」** 的項目，詳見下方「疑難排解」。
5. **再跑一次 `python3 bootstrap.py check`。** 顯示「階段：done」就完成了，第一次完整備份會在背景進行。

完成後 `bootstrap.py` 就用不到了。可以放著不管，也可以封存：

```bash
mkdir -p _system/archive && mv bootstrap.py _system/archive/
```

### 用 AI 工具安裝

在這個資料夾打開你的 AI 工具（Claude Code、Codex、Antigravity、Grok 等），說「幫我安裝這個專案」。給 AI 看的完整說明在 [AGENTS.md](AGENTS.md)；工具如果不會自動讀，就叫它「先讀 AGENTS.md」。權限那一步 AI 無法代勞，需要你自己點。

---

## 資料夾內容

| 路徑 | 說明 |
|---|---|
| `2019/` … `2026/` | 備份的錄音，檔名 `YYYY-MM-DD <標題>.m4a`，同名會加 ` (2)`、` (3)` |
| `index.csv` | 所有錄音的總表，可用 Numbers／Excel 打開（每次執行自動重新產生，不要手改） |
| `bootstrap.py` | 第一次使用的偵測與安裝工具（安裝後可封存到 `_system/archive/`） |
| `AGENTS.md` | 給 AI 工具看的專案規則（`CLAUDE.md` 只是指向它） |
| `DEVLOG.md` | 發想與開發日誌 |
| `_system/voice_memos_backup.py` | 備份程式（只用 Python 標準函式庫） |
| `_system/backup.db` | SQLite 狀態資料庫：每則錄音的狀態、改名與刪除歷史、每次執行紀錄 |
| `_system/logs/` | `backup.log`（每次執行一行）、launchd 的輸出與錯誤 log |
| `_system/VoiceMemosBackup.app` | 排程用的小 App（由 `bootstrap.py install` 在本機產生，只負責啟動程式、取得磁碟權限） |

`index.csv` 欄位：`unique_id`、`recorded_at`、`duration`、`title`、`app_folder`、`status`（`in_app`／`deleted_in_app`）、`backup_path`、`original_filename`、`size_bytes`、`first_backed_up_at`、`last_seen_in_app_at`、`deleted_detected_at`。

---

## 日常使用

### 我可以刪 iPhone 上的錄音了嗎？

```bash
python3 ~/VOICE_MEMOS-Backup/_system/voice_memos_backup.py status
```

看結論：

- **App 內尚未備份：0 則**，表示可以刪。
- 最近一次成功備份超過 2 小時會出現警告。先手動跑一次備份（見下方），再確認。

刪完之後記得到語音備忘錄的「最近刪除」清空，iPhone 空間才會真的釋放。

### 手動備份一次

```bash
launchctl kickstart gui/$(id -u)/com.$(whoami).voicememos-backup
```

排程名稱是 `com.<你的使用者名稱>.voicememos-backup`。使用者名稱含大寫或特殊字元時會被轉成小寫和 `-`，實際名稱以 `python3 bootstrap.py check --json` 輸出的 `facts.label` 為準。

這是用排程的同一條路跑，有磁碟權限。直接在終端機跑 `run` 的話，要終端機本身有完整磁碟取用權限才讀得到來源。

### 查看最近的執行紀錄

```bash
python3 ~/VOICE_MEMOS-Backup/_system/voice_memos_backup.py history --limit 20
```

### 通知

只有在**有新增或改名**，或者**發生錯誤、衝突、觸發安全防護**時才會跳 macOS 通知，其餘時候不打擾。

---

## 指令總覽

```
voice_memos_backup.py run     [--trigger manual|scheduled] [--dry-run] [--no-notify] [--confirm-deletions]
voice_memos_backup.py status
voice_memos_backup.py history [--limit N]
```

| 參數 | 作用 |
|---|---|
| `--dry-run` | 只顯示會做什麼，不改任何東西 |
| `--no-notify` | 不跳通知 |
| `--confirm-deletions` | 確認大量刪除是你本人做的，見下方「安全防護」 |

---

## 安全設計

1. **只讀不寫來源。** 每次執行都把語音備忘錄的資料庫複製到暫存目錄，以唯讀方式開啟副本，不碰原始檔。
2. **不刪備份檔。** 程式裡沒有刪除備份的功能。App 內刪掉的錄音只會被標記，檔案留著。
3. **改名不覆蓋。** 目標檔名已存在時會自動加編號。
4. **複製先寫暫存檔再改名**，中途斷掉不會留下壞掉的檔案。
5. **同一時間只跑一個**（檔案鎖），重疊的排程會安靜跳過。

### 安全防護

- **來源讀到 0 筆**：視為讀取失敗，整次不做任何變更，記錄失敗並通知。
- **來源筆數少於上次 App 內筆數的一半**：新錄音和改名照常備份，但**暫不標記刪除**，記為「待確認刪除 N 則」並通知一次。確認是你自己大量刪除後，執行：

  ```bash
  python3 ~/VOICE_MEMOS-Backup/_system/voice_memos_backup.py run --confirm-deletions
  ```

  這只會更新標記，備份檔不動。

---

## 排程

- 用 macOS 內建的 launchd，每 3600 秒（1 小時）執行一次，開機登入時也會跑一次。
- Mac 睡眠時不會執行，醒來後再補跑。
- 實際設定檔：`~/Library/LaunchAgents/com.<你的使用者名稱>.voicememos-backup.plist`
- 執行路徑：launchd → `open -W -g -j VoiceMemosBackup.app` → `<python3 絕對路徑> voice_memos_backup.py run --trigger scheduled`（Python 路徑由 `bootstrap.py install` 偵測後寫入）

### 暫停／恢復排程

暫停（備份檔不動，App 保留，之後恢復不用重新授權）：

```bash
python3 bootstrap.py uninstall
```

恢復：

```bash
python3 bootstrap.py install
```

---

## 疑難排解

### 通知說讀取失敗／Operation not permitted

先跑 `python3 bootstrap.py check`，它會判斷問題出在哪裡、下一步該做什麼。

最常見的原因是**完整磁碟取用權限**失效了，常見於 macOS 大改版，或 `VoiceMemosBackup.app` 被重新建立、重新簽署之後。

macOS 實際認的是清單裡一個叫 **「applet」** 的項目（App 內部的執行檔），不是 `VoiceMemosBackup.app`，也不是 Python。重新授權步驟：

1. 系統設定 → 隱私權與安全性 → 完整磁碟取用權限
2. 移除所有舊的「applet」項目
3. 手動觸發一次排程（`launchctl kickstart …`，會失敗，但會讓新的 applet 出現在清單裡）
4. 只打開新出現的那個「applet」
5. 再觸發一次，確認成功

### 想看詳細錯誤

```bash
tail -n 20 ~/VOICE_MEMOS-Backup/_system/logs/backup.log
```

```bash
tail -n 20 ~/VOICE_MEMOS-Backup/_system/logs/launchd.err.log
```

---

## 注意事項

- **改標題請在語音備忘錄 App 裡改**，不要直接改備份檔名，否則資料庫和檔案會對不起來。
- **不要手動編輯** `backup.db` 或 `index.csv`。
- 這個資料夾放在家目錄最上層，刻意避開 `~/Documents`、`~/Desktop`，因為這兩處可能被 iCloud 同步。
- 程式依賴語音備忘錄未公開的資料庫結構（`CloudRecordings.db`）。Apple 改版後如果結構變了，程式可能讀不到，會以「讀取失敗」通知，不會誤刪或誤標任何東西。

## 未來規劃

- 用 Google Drive for Desktop 自動同步這個資料夾到雲端，要排除仍在使用中的 `_system/backup.db`。在那之前不要手動上傳，因為改名會在雲端產生重複檔。

---

## 作者

**希爾（Seir）**，個人 IP「貳滴」。

一個曾經當過 QA、PM 的平凡人，現在正用 AI 一個一個實踐自己的想法。

職涯從政府標案新創起步，做過 QA 測試工程師、CRM 專案，近期是 AdTech 領域的產品經理。一路上學會的事情不算典型：
- 搞懂標書的眉角
- 建立系統邊界的概念
- 梳理企業流程
- 規劃平台和數據儀表板
- 訂定跨部門協作的 SOP

這些經驗讓我習慣先把問題拆清楚，再想怎麼解。現在我把這個習慣帶到 AI 上。

目前正在籌備「巡曦創意工作室」，官網開發中，行號還在規劃。

### 為什麼做這個工具

這個工具完全是照我自己的需求做的。以前當 PM 有大量會議要錄音，平常也習慣用錄音記錄生活、練唱歌，幾年下來累積了 20 多 GB。直到要去開票所監票錄影、iPhone 空間不夠，才認真面對這件事。

一開始我以為要解決的是錄影設定。把問題拆開之後才發現，真正的問題是那 20 GB 的錄音，以及「同步不等於備份」。

AI 很方便，也很強大：寫程式、查資料、排除錯誤，它都幫得上忙。但它沒辦法替我知道我真正需要什麼。**真實生活的體驗能不能變好，關鍵在於能不能看清楚自己需求的樣子。** 這個專案對我來說就是一次練習：先看清需求，再讓 AI 幫忙實現。

### 方法論啟發

YouTube 頻道[「商談，不廢話」](https://www.youtube.com/@RealBizChat)讓我意識到：好的研究不是「查到越多越好」，而是「問對問題、用對框架」。這件事放到生活裡也成立：動手解決之前，先問對「我到底需要什麼」。

### 關於分享這件事

[Vincent Cheng-Wen Yu](https://www.threads.com/@vincentyucw) 在一篇 Threads 貼文〈[師父多半只能給你 Beta：真正的 Alpha 為何無法靠「上課」獲取？](https://www.threads.com/@vincentyucw/post/DUmRNUbE3_5)〉中提到：能被系統化教學的，多半是 Beta（已知框架）；真正的 Alpha（超額洞見）來自實戰中的個人判斷。

這個專案分享的是 Beta：一套可以複製的備份做法，加上我踩過的坑。但 Beta 也有價值，它能幫你省下從零摸索的時間，讓你更快到達累積自己 Alpha 的起點。而你的 Alpha，也許就從看清楚自己需求的那一刻開始。

如果你有更好的做法、踩過類似的坑，或只是想聊聊怎麼用 AI 解決生活中的問題，歡迎開 [Issue](https://github.com/circuitus-lucis/voice-memos-backup/issues)，或直接聯繫我。

- Instagram（貳滴）：[@2d._1224](https://www.instagram.com/2d._1224/)
- GitHub：[@jk831224](https://github.com/jk831224)
- [LinkedIn](https://www.linkedin.com/in/shihchiehyen)

---

## 授權

[MIT License](LICENSE)：可以自由使用、修改、散布，只要保留原作者的版權聲明。本工具依「現況」提供，不附任何保證；請自行確認備份結果。
