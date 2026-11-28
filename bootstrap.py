#!/usr/bin/env python3
"""語音備忘錄備份：第一次使用的偵測與安裝工具。

給人用，也給任何 AI 工具（Claude Code、Codex、Antigravity、Grok…）用。只用 Python 標準函式庫。

    python3 bootstrap.py check [--json]        只偵測目前狀態，不改任何東西
    python3 bootstrap.py install [--dry-run]   建立排程用的 App 和 LaunchAgent
    python3 bootstrap.py uninstall [--dry-run] 停用排程（備份檔一個都不動）

安裝完成後這支程式就用不到了，可以封存（移到 _system/archive/），也可以放著不管。
"""
import argparse
import getpass
import json
import os
import plistlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HOME = Path.home()
EXPECTED_ROOT = HOME / "VOICE_MEMOS-Backup"
SOURCE = HOME / "Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"
USER_SLUG = re.sub(r"[^a-z0-9-]+", "-", getpass.getuser().lower()).strip("-") or "user"
LABEL = f"com.{USER_SLUG}.voicememos-backup"
PLIST = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
INTERVAL = 3600
STALE_SECONDS = 2 * 3600
MIN_PY = (3, 9)
PY_CANDIDATES = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
SAFETY_MARGIN = 5 * 1024 ** 3  # 備份完後至少留 5 GB

WHY_HOME_ROOT = (
    "備份資料夾必須放在家目錄最上層 ~/VOICE_MEMOS-Backup：\n"
    "  1. 備份的目的是「在 iPhone 刪掉錄音後還留著」。iCloud 會把刪除同步到所有裝置，\n"
    "     所以備份不能放在 iCloud 管得到的地方：~/Documents、~/Desktop（開啟「桌面與文件」\n"
    "     同步時）、iCloud Drive 都不行。家目錄最上層不會被 iCloud 同步。\n"
    "  2. _system/backup.db 是使用中的 SQLite 資料庫，放在任何雲端同步資料夾\n"
    "     （iCloud、Google Drive、Dropbox）都可能被同步到一半而損毀。\n"
    "  3. 主程式和排程預設都以 ~/VOICE_MEMOS-Backup 為備份位置。"
)


def find_project():
    here = Path(__file__).resolve()
    for p in here.parents:
        if (p / "_system" / "voice_memos_backup.py").is_file():
            return p
    sys.exit("找不到 _system/voice_memos_backup.py，請確認 bootstrap.py 在專案資料夾（或其 _system/archive/）裡。")


PROJECT = find_project()
SYSDIR = PROJECT / "_system"
MAIN_SCRIPT = SYSDIR / "voice_memos_backup.py"
APP = SYSDIR / "VoiceMemosBackup.app"
LOGS = SYSDIR / "logs"
DB = SYSDIR / "backup.db"


# ---------------------------------------------------------------- helpers
def run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def is_under(p, parent):
    try:
        p.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def find_python():
    """排程環境的 PATH 很陽春，必須用絕對路徑指定 python3。"""
    cands = list(PY_CANDIDATES)
    if sys.executable and sys.executable not in cands:
        cands.append(sys.executable)
    for c in cands:
        if not os.access(c, os.X_OK):
            continue
        if c == "/usr/bin/python3" and run(["xcode-select", "-p"])[0] != 0:
            continue  # 沒裝 Command Line Tools 時執行它會跳安裝視窗
        code, out, _ = run([c, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"])
        if code == 0:
            ver = tuple(int(x) for x in out.strip().split("."))
            if ver >= MIN_PY:
                return c, out.strip()
    return None, None


def cloud_risk(p):
    """回傳這個位置會被雲端同步的原因；沒有風險則回傳 None。"""
    if is_under(p, HOME / "Library/Mobile Documents"):
        return "位於 iCloud Drive 內"
    if is_under(p, HOME / "Library/CloudStorage"):
        return "位於雲端硬碟同步資料夾內（Google Drive／Dropbox／OneDrive 等）"
    for name in ("Documents", "Desktop"):
        d = HOME / name
        if is_under(p, d):
            _, out, _ = run(["xattr", str(d)])
            if "com.apple.file-provider" in out:
                return f"位於 ~/{name}，而這台 Mac 的 ~/{name} 看起來已開啟 iCloud 同步"
            return f"位於 ~/{name}，若開啟 iCloud「桌面與文件」同步就會被同步"
    return None


def source_state():
    st = {"path": str(SOURCE), "exists": False, "readable": False,
          "recordings": 0, "size_bytes": 0, "has_db": False}
    try:
        os.stat(SOURCE)
        st["exists"] = True
    except FileNotFoundError:
        return st
    except PermissionError:
        st["exists"] = True
        return st
    try:
        for e in os.scandir(SOURCE):
            if e.name == "CloudRecordings.db":
                st["has_db"] = True
            elif e.name.endswith(".m4a"):
                st["recordings"] += 1
                st["size_bytes"] += e.stat().st_size
        st["readable"] = True
    except PermissionError:
        pass
    return st


def expected_shell_line(python):
    return f"do shell script {applescript_str(f'{python} {sh_single_quote(str(MAIN_SCRIPT))} run --trigger scheduled')}"


def sh_single_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def applescript_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def app_shell_line():
    scpt = APP / "Contents/Resources/Scripts/main.scpt"
    if not scpt.exists():
        return None
    code, out, _ = run(["osadecompile", str(scpt)])
    if code != 0:
        return None
    for line in out.splitlines():
        if "do shell script" in line:
            return line.strip()
    return None


def expected_plist():
    return {
        "Label": LABEL,
        "ProgramArguments": ["/usr/bin/open", "-W", "-g", "-j", str(APP)],
        "RunAtLoad": True,
        "StartInterval": INTERVAL,
        "StandardOutPath": str(LOGS / "launchd.out.log"),
        "StandardErrorPath": str(LOGS / "launchd.err.log"),
    }


def read_plist():
    try:
        with open(PLIST, "rb") as f:
            return plistlib.load(f)
    except (OSError, plistlib.InvalidFileException):
        return None


def is_loaded():
    return run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"])[0] == 0


def backup_state():
    st = {"db": DB.exists(), "recordings": 0, "in_app": 0, "last_run": None,
          "last_scheduled": None, "last_scheduled_ok_at": None}
    if not st["db"]:
        return st
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        st["recordings"] = con.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
        st["in_app"] = con.execute("SELECT COUNT(*) FROM recordings WHERE status='in_app'").fetchone()[0]
        q = "SELECT started_at, trigger, ok, error_message FROM runs {} ORDER BY run_id DESC LIMIT 1"
        r = con.execute(q.format("")).fetchone()
        st["last_run"] = dict(r) if r else None
        r = con.execute(q.format("WHERE trigger='scheduled'")).fetchone()
        st["last_scheduled"] = dict(r) if r else None
        r = con.execute("SELECT MAX(started_at) FROM runs WHERE trigger='scheduled' AND ok=1").fetchone()
        st["last_scheduled_ok_at"] = r[0]
        con.close()
    except sqlite3.Error as e:
        st["error"] = str(e)
    return st


def looks_like_permission_error(msg):
    msg = msg or ""
    return any(k in msg for k in ("Operation not permitted", "Errno 1]", "Permission denied"))


def fda_steps():
    return [
        "打開「系統設定 → 隱私權與安全性 → 完整磁碟取用權限」",
        "清單裡會有一個名為「applet」的項目（排程 App 內部的執行檔，macOS 認的是它，"
        "不是 VoiceMemosBackup.app，也不是 Python）",
        "如果有好幾個「applet」，先全部移除（按 −），再執行："
        f"launchctl kickstart gui/$(id -u)/{LABEL}，讓新的那個重新出現",
        "只把那個「applet」打開。這一步只能由使用者本人操作，AI 不能代勞",
        f"再執行一次 launchctl kickstart gui/$(id -u)/{LABEL}，等約 10 秒後重新跑 "
        "python3 bootstrap.py check 確認",
    ]


# ---------------------------------------------------------------- check
def gather():
    checks, steps = [], []
    facts = {"project": str(PROJECT), "expected_root": str(EXPECTED_ROOT), "label": LABEL,
             "plist": str(PLIST), "app": str(APP), "source": str(SOURCE)}

    def add(cid, status, msg):
        checks.append({"id": cid, "status": status, "message": msg})

    stage = None

    # 1. macOS
    if sys.platform != "darwin":
        add("macos", "fail", "這套工具只能在 macOS 上使用")
        return {"stage": "unsupported", "ok": False, "checks": checks,
                "next_steps": ["換到有開啟 iCloud 語音備忘錄同步的 Mac 上使用"], "facts": facts}
    mac_ver = run(["sw_vers", "-productVersion"])[1].strip()
    facts["macos"] = mac_ver
    add("macos", "ok", f"macOS {mac_ver}")

    # 2. 位置
    at_root = PROJECT.resolve() == EXPECTED_ROOT.resolve() if EXPECTED_ROOT.exists() else False
    risk = cloud_risk(PROJECT)
    if at_root:
        add("location", "ok", f"專案位於 {EXPECTED_ROOT}")
    else:
        why = f"（{risk}）" if risk else ""
        add("location", "fail", f"專案目前在 {PROJECT}{why}，應該放在 {EXPECTED_ROOT}")
        stage = stage or "move_folder"
        if EXPECTED_ROOT.exists():
            steps.append(f"{EXPECTED_ROOT} 已經存在，請先確認裡面是什麼，再決定怎麼合併或改名，不要直接覆蓋")
        else:
            steps.append(f"把整個資料夾搬到家目錄最上層：mv {shlex.quote(str(PROJECT))} ~/VOICE_MEMOS-Backup")
        steps.append(WHY_HOME_ROOT)

    # 3. Python
    py, pyver = find_python()
    facts["python"] = py
    if py:
        add("python", "ok", f"Python {pyver}（{py}）")
    else:
        add("python", "fail", f"找不到 Python {MIN_PY[0]}.{MIN_PY[1]} 以上")
        stage = stage or "need_python"
        steps.append("安裝 Python 3：執行 xcode-select --install（Apple 官方工具），或用 Homebrew 安裝 python")

    # 4. 來源
    src = source_state()
    facts["source_state"] = src
    if not src["exists"]:
        add("source", "fail", "這台 Mac 上找不到語音備忘錄的資料")
        stage = stage or "no_source"
        steps.append("在 Mac 上打開「語音備忘錄」App，確認看得到 iPhone 的錄音"
                     "（iPhone：設定 → [你的名字] → iCloud → 開啟「語音備忘錄」），再重新檢查")
    elif src["readable"]:
        add("source", "ok", f"讀得到語音備忘錄：{src['recordings']} 則、{human(src['size_bytes'])}")
    else:
        add("source", "info", "語音備忘錄資料存在，但目前執行這支程式的終端機／AI 工具沒有完整磁碟取用權限，"
                              "看不到內容。這不影響安裝：排程有自己的權限（見下方步驟）")

    # 5. 空間
    free = shutil.disk_usage(PROJECT).free
    facts["free_bytes"] = free
    if src["readable"]:
        need = src["size_bytes"] + SAFETY_MARGIN
        if free < need:
            add("disk", "warn", f"可用空間 {human(free)}，第一次完整備份約需 {human(src['size_bytes'])}，"
                                f"建議至少保留 {human(need)}")
        else:
            add("disk", "ok", f"可用空間 {human(free)}，足夠備份 {human(src['size_bytes'])}")
    else:
        add("disk", "info", f"可用空間 {human(free)}（看不到錄音總量，無法比較；"
                            "可在 iPhone「設定 → 一般 → iPhone 儲存空間 → 語音備忘錄」查看大小）")

    # 6. 安裝狀態
    line = app_shell_line()
    want_line = expected_shell_line(py) if py else None
    app_ok = APP.exists() and line is not None and (want_line is None or line == want_line)
    if not APP.exists():
        add("app", "fail", "尚未建立排程用的 App")
    elif app_ok:
        add("app", "ok", "排程用的 App 已建立")
    else:
        add("app", "warn", "排程用的 App 存在，但內容和目前環境不符（Python 路徑或專案位置變了），"
                           "需要 install --rebuild-app；重建後要重新授權完整磁碟取用權限")
    pl = read_plist()
    plist_ok = pl == expected_plist()
    loaded = is_loaded()
    if pl is None:
        add("launchagent", "fail", f"尚未安裝排程（{PLIST.name}）")
    elif not plist_ok:
        add("launchagent", "warn", "排程設定檔存在，但內容和預期不同，install 會更新它")
    elif not loaded:
        add("launchagent", "warn", "排程設定檔存在，但目前沒有載入")
    else:
        add("launchagent", "ok", f"排程已載入，每 {INTERVAL // 60} 分鐘執行一次")
    installed = app_ok and plist_ok and loaded
    if not installed and stage is None:
        stage = "install"
        if APP.exists() and not app_ok:
            steps.append("執行 python3 bootstrap.py install --rebuild-app（之後需要重新授權完整磁碟取用權限）")
        else:
            steps.append("先執行 python3 bootstrap.py install --dry-run 看會做什麼，確認後執行 python3 bootstrap.py install")
        steps.append("安裝完排程會立刻試跑一次，第一次一定會因為沒有權限而失敗並跳通知，這是正常的："
                     "失敗會讓「applet」出現在完整磁碟取用權限清單裡，接著照 check 的指示授權即可")

    # 7. 備份狀態
    bk = backup_state()
    facts["backup_state"] = bk
    if bk["db"]:
        add("backup", "info", f"已備份 {bk['recordings']} 則（App 內仍有 {bk['in_app']} 則）")
    if installed and stage is None:
        ls = bk["last_scheduled"]
        ok_at = bk["last_scheduled_ok_at"]
        if ls and not ls["ok"] and looks_like_permission_error(ls["error_message"]):
            add("fda", "fail", f"最近一次排程（{ls['started_at']}）因為沒有完整磁碟取用權限而失敗")
            stage = "need_fda"
            steps.extend(fda_steps())
        elif not ok_at:
            add("fda", "warn", "排程還沒有成功跑過")
            stage = "first_run"
            steps.append(f"執行 launchctl kickstart gui/$(id -u)/{LABEL}，等約 10 秒後重新檢查；"
                         "若顯示權限失敗，照指示授權完整磁碟取用權限")
        else:
            age = (datetime.now() - datetime.fromisoformat(ok_at)).total_seconds()
            if ls and not ls["ok"]:
                add("fda", "warn", f"最近一次排程失敗：{ls['error_message']}")
                stage = "check_errors"
                steps.append("執行 python3 _system/voice_memos_backup.py history 查看錯誤細節")
            elif age > STALE_SECONDS:
                add("fda", "warn", f"最近一次成功排程是 {ok_at}，已超過 2 小時（Mac 睡眠時排程不會執行）")
                stage = "stale"
                steps.append(f"Mac 醒著時執行 launchctl kickstart gui/$(id -u)/{LABEL}，再重新檢查")
            else:
                add("fda", "ok", f"排程運作正常，最近一次成功：{ok_at}")
                stage = "done"

    if stage == "done":
        steps += [
            "全部完成。之後每小時自動備份，想刪 iPhone 錄音前執行 python3 _system/voice_memos_backup.py status",
            "bootstrap.py 已經用不到，二選一：",
            "  放著不管：不影響任何東西，之後權限出問題時可以再跑 check 診斷",
            "  封存：mkdir -p _system/archive && mv bootstrap.py _system/archive/"
            "（需要時用 python3 _system/archive/bootstrap.py check）",
        ]
    return {"stage": stage, "ok": stage == "done", "checks": checks, "next_steps": steps, "facts": facts}


ICON = {"ok": "✅", "warn": "⚠️ ", "fail": "❌", "info": "ℹ️ "}


def cmd_check(a):
    rep = gather()
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print("語音備忘錄備份：環境檢查\n")
        for c in rep["checks"]:
            print(f"{ICON[c['status']]} {c['message']}")
        print(f"\n階段：{rep['stage']}")
        if rep["next_steps"]:
            print("\n下一步：")
            for i, s in enumerate(rep["next_steps"], 1):
                print(f"  {s}" if s.startswith(("  ", "備份資料夾")) else f"{i}. {s}")
    return 0 if rep["ok"] else 1


# ---------------------------------------------------------------- install
def build_app(python, dest):
    src = (
        "try\n"
        f"\t{expected_shell_line(python)}\n"
        "on error errMsg\n"
        "\t-- 失敗已由主程式記錄在 backup.db / backup.log，並跳出通知\n"
        "end try\n"
    )
    with tempfile.TemporaryDirectory(prefix="vmb-app-") as tmp:
        script = Path(tmp) / "main.applescript"
        script.write_text(src, encoding="utf-8")
        built = Path(tmp) / "VoiceMemosBackup.app"
        for cmd in (["osacompile", "-o", str(built), str(script)],
                    ["plutil", "-replace", "LSUIElement", "-bool", "true", str(built / "Contents/Info.plist")],
                    ["codesign", "--force", "--sign", "-", str(built)]):
            code, _, err = run(cmd, timeout=60)
            if code != 0:
                raise RuntimeError(f"{cmd[0]} 失敗：{err.strip()}")
        shutil.move(str(built), str(dest))


def to_trash(p):
    trash = HOME / ".Trash"
    target = trash / f"{p.stem}-{datetime.now():%Y%m%d-%H%M%S}{p.suffix}"
    shutil.move(str(p), str(target))
    return target


def cmd_install(a):
    rep = gather()
    by_id = {c["id"]: c for c in rep["checks"]}
    blockers = [by_id[k]["message"] for k in ("macos", "location", "python", "source")
                if k in by_id and by_id[k]["status"] == "fail"]
    if blockers:
        print("無法安裝：")
        for b in blockers:
            print(f"  ❌ {b}")
        print("\n請先執行 python3 bootstrap.py check，照「下一步」處理。")
        return 1
    if by_id.get("disk", {}).get("status") == "warn":
        print(f"⚠️  {by_id['disk']['message']}\n")
    py = rep["facts"]["python"]
    dry = a.dry_run
    act = (lambda m: print(f"[dry-run] {m}")) if dry else (lambda m: print(f"→ {m}"))

    # logs
    if not LOGS.exists():
        act(f"建立 {LOGS}")
        if not dry:
            LOGS.mkdir(parents=True)

    # App
    line = app_shell_line()
    if APP.exists() and line == expected_shell_line(py) and not a.rebuild_app:
        print("✓ 排程用的 App 已存在且內容正確，保留不動（重建會讓已授權的完整磁碟取用權限失效）")
    elif APP.exists() and not a.rebuild_app:
        print("❌ 排程用的 App 存在，但內容和目前環境不符。")
        print("   請改用 python3 bootstrap.py install --rebuild-app。重建後，完整磁碟取用權限要重新授權。")
        return 1
    else:
        if APP.exists():
            act("把舊的 App 移到垃圾桶")
            if not dry:
                to_trash(APP)
        act(f"建立排程用的 App：{APP}（呼叫 {py}）")
        if not dry:
            build_app(py, APP)

    # LaunchAgent
    want = expected_plist()
    loaded = is_loaded()
    if read_plist() == want:
        print(f"✓ 排程設定檔已是最新：{PLIST}")
    else:
        if loaded:
            act("先停用舊的排程")
            if not dry:
                run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
            loaded = False
        if PLIST.exists():
            act("把舊的排程設定檔移到垃圾桶")
            if not dry:
                to_trash(PLIST)
        act(f"寫入排程設定檔：{PLIST}（每 {INTERVAL // 60} 分鐘、登入時執行）")
        if not dry:
            PLIST.parent.mkdir(parents=True, exist_ok=True)
            with open(PLIST, "wb") as f:
                plistlib.dump(want, f)
    if loaded:
        print("✓ 排程已載入")
    else:
        act("載入排程（會立刻試跑一次）")
        if not dry:
            code, _, err = run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)])
            if code != 0:
                print(f"❌ launchctl bootstrap 失敗：{err.strip()}")
                return 1

    if dry:
        print("\n以上是預定動作，沒有做任何改變。確認後執行 python3 bootstrap.py install")
        return 0
    print("\n安裝完成。接下來要授權「完整磁碟取用權限」，這一步只能由你本人操作：")
    for i, s in enumerate(fda_steps(), 1):
        print(f"  {i}. {s}")
    print("\n剛剛的試跑如果跳出失敗通知，是正常的（還沒授權）。")
    return 0


def cmd_uninstall(a):
    dry = a.dry_run
    act = (lambda m: print(f"[dry-run] {m}")) if dry else (lambda m: print(f"→ {m}"))
    if is_loaded():
        act("停用排程")
        if not dry:
            run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
    if PLIST.exists():
        act(f"把排程設定檔移到垃圾桶：{PLIST}")
        if not dry:
            to_trash(PLIST)
    print("\n備份的錄音、index.csv、backup.db 都沒有動。")
    print(f"排程用的 App 保留在 {APP}；不需要的話可以自己移到垃圾桶，")
    print("並到「完整磁碟取用權限」清單移除對應的「applet」項目。")
    print("要重新啟用：python3 bootstrap.py install")
    return 0


def main():
    p = argparse.ArgumentParser(description="語音備忘錄備份：偵測與安裝")
    sub = p.add_subparsers(dest="cmd")
    c = sub.add_parser("check", help="只偵測目前狀態（預設）")
    c.add_argument("--json", action="store_true", help="輸出 JSON，方便 AI 工具解析")
    i = sub.add_parser("install", help="建立排程用的 App 和 LaunchAgent")
    i.add_argument("--dry-run", action="store_true", help="只列出會做什麼")
    i.add_argument("--rebuild-app", action="store_true", help="強制重建 App（之後要重新授權完整磁碟取用權限）")
    u = sub.add_parser("uninstall", help="停用排程，備份檔不動")
    u.add_argument("--dry-run", action="store_true", help="只列出會做什麼")
    a = p.parse_args()
    if a.cmd is None:
        a = p.parse_args(["check"])
    return {"check": cmd_check, "install": cmd_install, "uninstall": cmd_uninstall}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
