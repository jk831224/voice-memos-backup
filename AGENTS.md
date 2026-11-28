# AGENTS.md：給 AI 工具的專案說明

> 本檔寫給任何在這個資料夾工作的 AI 工具（Claude Code、Codex、Antigravity、Grok 等）。
> 你的工具如果不會自動讀這份檔案，請使用者對它說：「先讀 AGENTS.md」。

## 這個專案在做什麼

把 macOS「語音備忘錄」（Voice Memos）的錄音，包括 iPhone 經 iCloud 同步到 Mac 的部分，每小時增量備份到這個資料夾，並用 `_system/backup.db` 記錄每則錄音的狀態、改名和「App 內已刪除」的歷史。

目的：讓使用者能放心在 iPhone 上刪錄音、釋放空間。

## 第一步：先偵測狀態

不管使用者說什麼，第一次在這個資料夾工作時，先執行：

```bash
python3 bootstrap.py check --json
```

（如果 `bootstrap.py` 已被封存，路徑是 `_system/archive/bootstrap.py`。）

`check` 只讀取、不改任何東西。照輸出的 `stage` 和 `next_steps` 向使用者說明：

| stage | 意思 | 你該做的事 |
|---|---|---|
| `unsupported` | 不是 macOS | 告訴使用者這套只能在 Mac 上用 |
| `move_folder` | 專案不在 `~/VOICE_MEMOS-Backup` | 解釋原因（見下一節），**徵得同意後**才搬 |
| `need_python` | 找不到 Python 3.9 以上 | 引導安裝 |
| `no_source` | Mac 上找不到語音備忘錄資料 | 引導使用者確認 iCloud 語音備忘錄同步 |
| `install` | 尚未安裝排程 | 先跑 `install --dry-run` 給使用者看，**同意後**才跑 `install` |
| `first_run` | 已安裝但還沒成功跑過 | 觸發一次排程後重新檢查 |
| `need_fda` | 排程缺少完整磁碟取用權限 | 一步步帶使用者授權（見「權限」一節），**這一步只能由使用者本人操作** |
| `check_errors` | 最近一次排程失敗 | 執行 `history` 查原因 |
| `stale` | 超過 2 小時沒成功備份 | 多半是 Mac 睡眠，觸發一次再看 |
| `done` | 一切正常 | 告訴使用者完成了，並轉達封存 bootstrap 的建議 |

## 為什麼一定要放在 `~/VOICE_MEMOS-Backup`

使用者可能會問，或者想放在別的地方。請這樣解釋：

1. **iCloud 會同步刪除。** 在 iPhone 刪掉錄音，Mac 上的語音備忘錄也會跟著消失。備份的意義是「刪掉之後還留著」，所以備份**不能放在 iCloud 管得到的地方**：`~/Documents`、`~/Desktop`（開啟「桌面與文件」同步時）、iCloud Drive 都不行。家目錄最上層不會被 iCloud 同步。
2. **`_system/backup.db` 是使用中的 SQLite 資料庫。** 放在任何雲端同步資料夾（iCloud、Google Drive、Dropbox）都可能被同步到一半而損毀。
3. 主程式和排程預設都以 `~/VOICE_MEMOS-Backup` 為備份位置。

`bootstrap.py install` 在其他位置會拒絕安裝。

## 權限（最容易卡關的地方）

語音備忘錄的資料受 macOS 保護，排程需要「完整磁碟取用權限」。

- macOS 認的是排程 App **內部的執行檔**，它在權限清單裡顯示為 **「applet」**，不是 `VoiceMemosBackup.app`，也不是 Python。
- `install` 完成後，排程會立刻試跑一次。**第一次一定會因為沒有權限而失敗**，這是正常的：失敗後「applet」才會出現在清單裡。
- 授權步驟：系統設定 → 隱私權與安全性 → 完整磁碟取用權限 → 打開「applet」。如果有好幾個 applet，先全部移除，觸發一次排程讓新的出現，只打開新的那一個。
- **重建或重新簽署 App（`install --rebuild-app`）會讓權限失效**，需要重新授權。所以沒必要時不要重建。
- **AI 不能替使用者打開這個權限**，也不要用滑鼠或鍵盤自動化去點。請使用者自己操作。
- 你（AI 工具）所在的終端機有沒有完整磁碟取用權限，跟排程無關。`check` 顯示「目前看不到內容」不代表排程有問題。

觸發一次排程：

```bash
launchctl kickstart gui/$(id -u)/com.<使用者名稱>.voicememos-backup
```

實際的 label 看 `check --json` 輸出的 `facts.label`。

## 硬規則

1. **絕不寫入來源資料夾**（`~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings`）。程式每次把 db+shm+wal 複製到暫存目錄，以唯讀方式開啟副本。
2. **絕不刪除備份檔。** 程式內沒有刪除備份的功能；App 內刪除只會標記 `deleted_in_app`，檔案保留。
3. **改名只能透過主程式**（同年份資料夾內 `os.rename`，不覆蓋）。使用者想改名，請他在語音備忘錄 App 裡改，排程會自動跟上。
4. **不使用 `rm`。** 要丟棄東西就移到 `~/.Trash/`。
5. **不手動修改** `backup.db` 和 `index.csv`，一律透過程式。
6. **`run --confirm-deletions` 只能在使用者明確確認「是我本人大量刪除」之後才加。**
7. `install`、`uninstall`、`--rebuild-app`、搬移資料夾都要先徵得使用者同意。

## 資料夾結構

- `2019/ … 2026/`：備份的 `.m4a`，檔名 `YYYY-MM-DD <標題>.m4a`，同名加 ` (2)`、` (3)`
- `index.csv`：每次執行由 `backup.db` 重新產生（utf-8-sig）
- `bootstrap.py`：第一次使用的偵測與安裝工具（安裝後可封存到 `_system/archive/`）
- `_system/voice_memos_backup.py`：唯一的備份程式（只用標準函式庫，Python 3.9 以上）
- `_system/backup.db`：SQLite 狀態資料庫
- `_system/logs/`：`backup.log`（每次執行一行）、`launchd.out.log`、`launchd.err.log`
- `_system/VoiceMemosBackup.app`：排程用的 AppleScript App（由 `install` 在本機產生，LSUIElement，ad-hoc 簽章）
- `~/Library/LaunchAgents/com.<使用者名稱>.voicememos-backup.plist`：排程設定（StartInterval 3600 秒、RunAtLoad）

執行路徑：launchd → `/usr/bin/open -W -g -j _system/VoiceMemosBackup.app` → `<python3 絕對路徑> _system/voice_memos_backup.py run --trigger scheduled`

## 常見問題怎麼回答

**「可以刪了嗎？」** 執行 `python3 _system/voice_memos_backup.py status`，照輸出的結論回答。「App 內尚未備份」是 0 才可以刪；最近一次成功備份超過 2 小時會出現警告。如果你所在的終端機沒有完整磁碟取用權限，`status` 會讀不到來源：請使用者在有權限的終端機自己執行，或者先觸發一次排程再看結果。

**其他指令：**

```
python3 _system/voice_memos_backup.py run [--trigger manual|scheduled] [--dry-run] [--no-notify] [--confirm-deletions]
python3 _system/voice_memos_backup.py status
python3 _system/voice_memos_backup.py history [--limit N]
python3 bootstrap.py check [--json] | install [--dry-run] [--rebuild-app] | uninstall [--dry-run]
```

測試用環境變數：`VMB_SOURCE_DIR`、`VMB_BACKUP_ROOT`（測試時請指到暫存資料夾，不要指向真實資料）。

**通知：** 只在有新增或改名、或發生錯誤、衝突、安全防護時才跳出（osascript），其餘不打擾。

**安全防護：**
- 來源 0 筆：視為讀取失敗，整次不做任何變更，記錄失敗並通知。
- 來源少於 `backup.db` 中 in_app 筆數的 50%：**照常備份新錄音和改名**，只暫不標記刪除，記為「待確認刪除 N 則」，同樣情況不重複通知。使用者確認是本人刪除後，才執行 `run --confirm-deletions`。

## backup.db schema（PRAGMA user_version = 1）

```sql
CREATE TABLE recordings (
    unique_id TEXT PRIMARY KEY,
    recorded_at TEXT,            -- 本地時間 'YYYY-MM-DD HH:MM:SS'
    duration_sec REAL,
    title TEXT,
    app_folder TEXT,
    original_filename TEXT,
    backup_path TEXT,            -- 相對備份根目錄
    size_bytes INTEGER,
    first_backed_up_at TEXT,
    last_seen_in_app_at TEXT,
    status TEXT CHECK (status IN ('in_app','deleted_in_app')),
    deleted_detected_at TEXT,
    source_eviction_date TEXT
);
CREATE TABLE runs (
    run_id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT,
    trigger TEXT CHECK (trigger IN ('manual','scheduled','seed')),
    considered INTEGER DEFAULT 0, copied INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0,
    renamed INTEGER DEFAULT 0, newly_deleted INTEGER DEFAULT 0, conflicts INTEGER DEFAULT 0,
    errors INTEGER DEFAULT 0, ok INTEGER DEFAULT 0, error_message TEXT
);
CREATE TABLE events (
    event_id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES runs(run_id),
    unique_id TEXT, at TEXT,
    action TEXT CHECK (action IN ('copied','renamed','title_changed','folder_changed',
                                  'deleted_in_app','reappeared','conflict','error','seeded')),
    detail TEXT                  -- JSON，例如 {"old":..,"new":..}
);
```

## 來源資料庫欄位（CloudRecordings.db，表 ZCLOUDRECORDING / ZFOLDER）

這是 Apple 未公開的格式，以下是實際觀察到的結果：

- `ZENCRYPTEDTITLE`：App 內顯示的標題（優先使用）
- `ZCUSTOMLABEL`：UTC 時間戳字串，只在標題為空時當備援
- `ZDATE`：Core Data 秒數（自 2001-01-01 UTC 起算），unix = ZDATE + 978307200
- `ZPATH`：Recordings 內的檔名；`ZFOLDER` 對應 `ZFOLDER.Z_PK`，`ZENCRYPTEDNAME` 可能有尾端空白（程式會 strip）

尚未確認：`ZEVICTIONDATE` 的意義（程式只原樣轉成日期存入 `source_eviction_date`）、`ZFLAGS` 的意義。macOS 改版後欄位可能改變，屆時程式會以「讀取失敗」通知，不會誤標刪除。

## 未來 TODO

- 用 Google Drive for Desktop 自動同步本資料夾。`backup.db` 是使用中的 SQLite 檔，應排除同步或只在閒置時同步。
- 在那之前不要手動上傳本資料夾到雲端（改名會造成重複檔）。
