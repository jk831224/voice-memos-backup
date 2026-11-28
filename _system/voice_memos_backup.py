#!/usr/bin/env python3
"""語音備忘錄增量備份（有狀態、可排程）。

安全原則：
- 來源資料夾只讀不寫；不開啟 live DB，每次把 db+shm+wal 複製到暫存資料夾，唯讀開啟副本。
- 本程式沒有任何刪除備份 .m4a 的程式路徑；改名只用 os.rename（同一年份資料夾內、不覆蓋）。
"""
import argparse
import csv
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

DEFAULT_SOURCE = Path.home() / "Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"
DEFAULT_ROOT = Path.home() / "VOICE_MEMOS-Backup"
CORE_DATA_EPOCH = 978307200
MAX_BYTES = 240
STALE_SECONDS = 2 * 3600
NOTIFY_TITLE = "語音備忘錄備份"
CSV_COLS = ["unique_id", "recorded_at", "duration", "title", "app_folder", "status",
            "backup_path", "original_filename", "size_bytes", "first_backed_up_at",
            "last_seen_in_app_at", "deleted_detected_at"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    unique_id TEXT PRIMARY KEY,
    recorded_at TEXT,
    duration_sec REAL,
    title TEXT,
    app_folder TEXT,
    original_filename TEXT,
    backup_path TEXT,
    size_bytes INTEGER,
    first_backed_up_at TEXT,
    last_seen_in_app_at TEXT,
    status TEXT CHECK (status IN ('in_app','deleted_in_app')),
    deleted_detected_at TEXT,
    source_eviction_date TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY,
    started_at TEXT,
    finished_at TEXT,
    trigger TEXT CHECK (trigger IN ('manual','scheduled','seed')),
    considered INTEGER DEFAULT 0,
    copied INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0,
    renamed INTEGER DEFAULT 0,
    newly_deleted INTEGER DEFAULT 0,
    conflicts INTEGER DEFAULT 0,
    errors INTEGER DEFAULT 0,
    ok INTEGER DEFAULT 0,
    error_message TEXT
);
CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES runs(run_id),
    unique_id TEXT,
    at TEXT,
    action TEXT CHECK (action IN ('copied','renamed','title_changed','folder_changed',
                                  'deleted_in_app','reappeared','conflict','error','seeded')),
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_uid ON events(unique_id);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
"""


# ---------------------------------------------------------------- paths
def get_source_dir():
    return Path(os.environ.get("VMB_SOURCE_DIR") or DEFAULT_SOURCE)


def get_root():
    return Path(os.environ.get("VMB_BACKUP_ROOT") or DEFAULT_ROOT)


def now_ts():
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- naming
def sanitize(title):
    title = (title or "").replace("/", "-").replace(":", "-")
    title = "".join(" " if unicodedata.category(c) == "Cc" else c for c in title)
    title = re.sub(r" {2,}", " ", title)
    return title.strip(" .")


def build_name(date_str, title, n, fallback):
    """Return '<date> <title>[ (n)].m4a' <= MAX_BYTES bytes (UTF-8)."""
    suffix = f" ({n})" if n > 1 else ""
    ext = ".m4a"
    t = title if title else fallback
    prefix = f"{date_str} "
    budget = MAX_BYTES - len((prefix + suffix + ext).encode("utf-8"))
    while len(t.encode("utf-8")) > budget:
        t = t[:-1]
    t = t.strip(" .") or fallback[:20]
    return f"{prefix}{t}{suffix}{ext}"


def fmt_duration(sec):
    sec = int(round(sec or 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def parse_duration(text):
    try:
        parts = [float(p) for p in str(text).split(":")]
    except ValueError:
        return None
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def ago_text(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} 秒前"
    if seconds < 3600:
        return f"{seconds // 60} 分鐘前"
    if seconds < 86400:
        return f"{seconds // 3600} 小時 {seconds % 3600 // 60} 分鐘前"
    return f"{seconds // 86400} 天 {seconds % 86400 // 3600} 小時前"


# ---------------------------------------------------------------- source
def load_source(src_dir):
    """Copy db+shm+wal to a temp dir, open the copy read-only, return valid rows."""
    with tempfile.TemporaryDirectory(prefix="vmb-src-") as tmp:
        tmp = Path(tmp)
        for suffix in ("", "-shm", "-wal"):
            f = src_dir / f"CloudRecordings.db{suffix}"
            if f.exists():
                shutil.copy2(f, tmp / f.name)
        con = sqlite3.connect(f"file:{tmp / 'CloudRecordings.db'}?mode=ro", uri=True)
        try:
            cur = con.execute(
                """SELECT r.Z_PK, r.ZDATE, r.ZDURATION,
                          COALESCE(NULLIF(TRIM(r.ZENCRYPTEDTITLE), ''),
                                   NULLIF(TRIM(r.ZCUSTOMLABEL), '')),
                          r.ZPATH, r.ZUNIQUEID, f.ZENCRYPTEDNAME, r.ZEVICTIONDATE
                   FROM ZCLOUDRECORDING r LEFT JOIN ZFOLDER f ON r.ZFOLDER = f.Z_PK""")
            raw = cur.fetchall()
        finally:
            con.close()
    rows, skipped_invalid = [], 0
    for pk, zdate, dur, title, zpath, uid, folder, evict in raw:
        if zdate is None or not zpath or not uid:
            skipped_invalid += 1
            continue
        if evict is not None:
            try:
                evict = datetime.fromtimestamp(evict + CORE_DATA_EPOCH).isoformat(timespec="seconds")
            except (ValueError, OverflowError, OSError):
                evict = f"raw:{evict}"
        rows.append(dict(pk=pk, zdate=zdate, duration=dur, title=title or "", zpath=zpath,
                         uid=uid, folder=(folder or "").strip(), evict=evict))
    rows.sort(key=lambda r: (r["zdate"], r["pk"]))
    return rows, skipped_invalid


# ---------------------------------------------------------------- file ops
def safe_copy(src, dst, uid):
    """Copy src -> dst via a partial file, never overwriting an existing dst."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.parent / f".partial-{uid}.tmp"
    with open(src, "rb") as s, open(part, "wb") as d:
        shutil.copyfileobj(s, d)
    want, got = src.stat().st_size, part.stat().st_size
    if want != got:
        raise OSError(f"size mismatch after copy: source {want} vs copy {got}")
    if dst.exists():
        raise FileExistsError(str(dst))
    os.rename(part, dst)
    shutil.copystat(src, dst)
    return got


def safe_rename(root, old_rel, new_rel):
    """os.rename within the same folder; refuses to overwrite a different file."""
    old, new = root / old_rel, root / new_rel
    if old.parent != new.parent:
        raise ValueError("rename must stay in the same year folder")
    if new.exists() and not (old.exists() and os.path.samefile(old, new)):
        raise FileExistsError(str(new))
    os.rename(old, new)


def free_rel(root, year_dir, date_str, clean, fallback, used, own_rel=None):
    """First collision-free relative path for the name."""
    n = 1
    own = own_rel.casefold() if own_rel else None
    while True:
        rel = f"{year_dir}/{build_name(date_str, clean, n, fallback)}"
        key = rel.casefold()
        p = root / rel
        taken = key in used and key != own
        if not taken and p.exists():
            taken = not (own_rel and (root / own_rel).exists()
                         and os.path.samefile(p, root / own_rel))
        if not taken:
            return rel
        n += 1


# ---------------------------------------------------------------- db helpers
def log_event(con, run_id, uid, action, detail=None):
    con.execute("INSERT INTO events (run_id, unique_id, at, action, detail) VALUES (?,?,?,?,?)",
                (run_id, uid, now_ts(), action,
                 json.dumps(detail, ensure_ascii=False) if detail is not None else None))


def new_run(con, trigger):
    cur = con.execute("INSERT INTO runs (started_at, trigger, ok) VALUES (?,?,0)",
                      (now_ts(), trigger))
    con.commit()
    return cur.lastrowid


def finish_run(con, run_id, c, ok, msg=None):
    con.execute("""UPDATE runs SET finished_at=?, considered=?, copied=?, skipped=?, renamed=?,
                   newly_deleted=?, conflicts=?, errors=?, ok=?, error_message=? WHERE run_id=?""",
                (now_ts(), c["considered"], c["copied"], c["skipped"], c["renamed"],
                 c["newly_deleted"], c["conflicts"], c["errors"], int(ok), msg, run_id))
    con.commit()


def new_counts():
    return dict(considered=0, copied=0, skipped=0, renamed=0, newly_deleted=0,
                conflicts=0, errors=0, pending_deletions=0)


def open_db(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    if con.execute("PRAGMA user_version").fetchone()[0] == 0:
        con.execute("PRAGMA user_version = 1")
    con.commit()
    return con


# ---------------------------------------------------------------- seed
def seed_if_needed(con, root):
    n = con.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
    csv_path = root / "index.csv"
    if n != 0 or not csv_path.exists():
        return 0
    run_id = new_run(con, "seed")
    ts = now_ts()
    inserted = 0
    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            uid = row.get("unique_id")
            if not uid:
                continue
            status = row.get("status") if row.get("status") in ("in_app", "deleted_in_app") else "in_app"
            cur = con.execute(
                """INSERT OR IGNORE INTO recordings (unique_id, recorded_at, duration_sec, title,
                   app_folder, original_filename, backup_path, size_bytes, first_backed_up_at,
                   last_seen_in_app_at, status, deleted_detected_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (uid, row.get("recorded_at"), parse_duration(row.get("duration")),
                 row.get("title") or "", row.get("app_folder") or "",
                 row.get("original_filename"), row.get("backup_path"),
                 int(row["size_bytes"]) if row.get("size_bytes") else None,
                 row.get("first_backed_up_at") or ts, row.get("last_seen_in_app_at") or ts,
                 status, row.get("deleted_detected_at") or None))
            if cur.rowcount:
                inserted += 1
                log_event(con, run_id, uid, "seeded", {"backup_path": row.get("backup_path")})
    counts = new_counts()
    counts.update(considered=inserted, skipped=inserted)
    finish_run(con, run_id, counts, True)
    return inserted


# ---------------------------------------------------------------- sync
def sync(con, run_id, src_dir, root, rows, dry, c, notes, mark_deletions=True):
    now = now_ts()
    db = {r["unique_id"]: r for r in con.execute("SELECT * FROM recordings")}
    used = {r["backup_path"].casefold() for r in db.values() if r["backup_path"]}
    src_uids = set()

    for r in rows:
        uid = r["uid"]
        src_uids.add(uid)
        c["considered"] += 1
        local = datetime.fromtimestamp(r["zdate"] + CORE_DATA_EPOCH)
        recorded_at = local.strftime("%Y-%m-%d %H:%M:%S")
        src = src_dir / r["zpath"]
        row = db.get(uid)
        fallback = Path(r["zpath"]).stem

        if row is None:  # ---- new recording
            if not src.exists():
                c["errors"] += 1
                log_event(con, run_id, uid, "error", {"reason": "source_file_missing", "file": r["zpath"]})
                continue
            size = src.stat().st_size
            rel = free_rel(root, f"{local:%Y}", f"{local:%Y-%m-%d}", sanitize(r["title"]),
                           fallback, used)
            try:
                if not dry:
                    safe_copy(src, root / rel, uid)
            except Exception as e:  # noqa: BLE001
                c["errors"] += 1
                log_event(con, run_id, uid, "error", {"reason": "copy_failed", "path": rel, "msg": str(e)})
                con.commit()
                continue
            used.add(rel.casefold())
            con.execute(
                """INSERT INTO recordings (unique_id, recorded_at, duration_sec, title, app_folder,
                   original_filename, backup_path, size_bytes, first_backed_up_at,
                   last_seen_in_app_at, status, source_eviction_date)
                   VALUES (?,?,?,?,?,?,?,?,?,?,'in_app',?)""",
                (uid, recorded_at, r["duration"], r["title"], r["folder"], r["zpath"], rel,
                 size, now, now, r["evict"]))
            log_event(con, run_id, uid, "copied", {"path": rel, "size": size, "title": r["title"]})
            c["copied"] += 1
            notes.append(f"新增：{rel}")
            con.commit()
            continue

        # ---- known recording
        con.execute("""UPDATE recordings SET last_seen_in_app_at=?, duration_sec=?,
                       source_eviction_date=? WHERE unique_id=?""",
                    (now, r["duration"], r["evict"], uid))
        if row["status"] == "deleted_in_app":
            con.execute("UPDATE recordings SET status='in_app', deleted_detected_at=NULL WHERE unique_id=?",
                        (uid,))
            log_event(con, run_id, uid, "reappeared", {"title": r["title"]})

        cur_rel = row["backup_path"]
        path = root / cur_rel
        if not path.exists():
            c["errors"] += 1
            log_event(con, run_id, uid, "error", {"reason": "backup_file_missing", "path": cur_rel})
            if src.exists():
                try:
                    if not dry:
                        safe_copy(src, path, uid)
                    size = src.stat().st_size
                    con.execute("UPDATE recordings SET size_bytes=? WHERE unique_id=?", (size, uid))
                    log_event(con, run_id, uid, "copied", {"path": cur_rel, "size": size, "recovered": True})
                    c["copied"] += 1
                    notes.append(f"補回遺失備份：{cur_rel}")
                except Exception as e:  # noqa: BLE001
                    c["errors"] += 1
                    log_event(con, run_id, uid, "error", {"reason": "recopy_failed", "path": cur_rel, "msg": str(e)})
            else:
                c["errors"] += 1
                log_event(con, run_id, uid, "error", {"reason": "backup_and_source_missing", "path": cur_rel})
        elif src.exists() and path.stat().st_size != src.stat().st_size:
            detail = {"path": cur_rel, "backup_size": path.stat().st_size, "source_size": src.stat().st_size}
            last = con.execute("SELECT detail FROM events WHERE unique_id=? AND action='conflict' "
                               "ORDER BY event_id DESC LIMIT 1", (uid,)).fetchone()
            if last and last["detail"] and json.loads(last["detail"]) == detail:
                c["skipped"] += 1  # same known conflict, already reported
            else:
                c["conflicts"] += 1
                log_event(con, run_id, uid, "conflict", detail)
                notes.append(f"衝突（大小不同，未覆蓋）：{cur_rel}")
        else:
            c["skipped"] += 1

        if (row["app_folder"] or "") != r["folder"]:
            log_event(con, run_id, uid, "folder_changed", {"old": row["app_folder"], "new": r["folder"]})
            con.execute("UPDATE recordings SET app_folder=? WHERE unique_id=?", (r["folder"], uid))

        if (row["title"] or "") != r["title"]:
            log_event(con, run_id, uid, "title_changed", {"old": row["title"], "new": r["title"]})
            con.execute("UPDATE recordings SET title=? WHERE unique_id=?", (r["title"], uid))
            date_str = (row["recorded_at"] or recorded_at)[:10]
            clean = sanitize(r["title"])
            cur_name = Path(cur_rel).name
            same = any(build_name(date_str, clean, n, fallback) == cur_name for n in range(1, 100))
            if not same and (root / cur_rel).exists():
                new_rel = free_rel(root, Path(cur_rel).parent.as_posix(), date_str, clean,
                                   fallback, used, own_rel=cur_rel)
                try:
                    if not dry:
                        safe_rename(root, cur_rel, new_rel)
                    used.discard(cur_rel.casefold())
                    used.add(new_rel.casefold())
                    con.execute("UPDATE recordings SET backup_path=? WHERE unique_id=?", (new_rel, uid))
                    log_event(con, run_id, uid, "renamed", {"old": cur_rel, "new": new_rel})
                    c["renamed"] += 1
                    notes.append(f"改名：{cur_rel} -> {new_rel}")
                except Exception as e:  # noqa: BLE001
                    c["errors"] += 1
                    log_event(con, run_id, uid, "error", {"reason": "rename_failed", "old": cur_rel,
                                                          "new": new_rel, "msg": str(e)})
        con.commit()

    # ---- deletions in app (file is never touched)
    for uid, row in db.items():
        if row["status"] == "in_app" and uid not in src_uids:
            if not mark_deletions:  # guard tripped: count only, mark nothing
                c["pending_deletions"] += 1
                continue
            con.execute("UPDATE recordings SET status='deleted_in_app', deleted_detected_at=? WHERE unique_id=?",
                        (now, uid))
            log_event(con, run_id, uid, "deleted_in_app", {"title": row["title"], "path": row["backup_path"]})
            c["newly_deleted"] += 1
    con.commit()


# ---------------------------------------------------------------- outputs
def export_csv(con, root):
    out = root / "index.csv"
    tmp = root / "index.csv.tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_COLS)
        for r in con.execute("SELECT * FROM recordings ORDER BY recorded_at, unique_id"):
            w.writerow([r["unique_id"], r["recorded_at"], fmt_duration(r["duration_sec"]), r["title"],
                        r["app_folder"], r["status"], r["backup_path"], r["original_filename"],
                        r["size_bytes"], r["first_backed_up_at"], r["last_seen_in_app_at"],
                        r["deleted_detected_at"]])
    os.replace(tmp, out)


def write_log(root, line):
    d = root / "_system" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "backup.log", "a", encoding="utf-8") as fh:
        fh.write(f"{now_ts()} {line}\n")


def notify(msg):
    esc = msg.replace("\\", "\\\\").replace('"', '\\"')
    try:
        p = subprocess.run(["osascript", "-e",
                            f'display notification "{esc}" with title "{NOTIFY_TITLE}"'],
                           capture_output=True, text=True, timeout=30)
        return p.returncode == 0, (p.stderr or "").strip()
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def build_notice(c, fatal):
    if fatal:
        return fatal
    parts = []
    if c["copied"]:
        parts.append(f"新增 {c['copied']} 則")
    if c["renamed"]:
        parts.append(f"改名 {c['renamed']} 則")
    if c["conflicts"]:
        parts.append(f"衝突 {c['conflicts']} 則")
    if c["errors"]:
        parts.append(f"錯誤 {c['errors']} 項")
    return "、".join(parts)


# ---------------------------------------------------------------- run
def perform_run(src_dir, root, trigger="manual", dry_run=False, do_notify=True, out=print,
                confirm_deletions=False):
    """Returns (exit_code, counts). Safe to call against fake dirs for testing."""
    sysdir = root / "_system"
    sysdir.mkdir(parents=True, exist_ok=True)
    lock_fh = open(sysdir / ".lock", "a+")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        write_log(root, f"[{trigger}] 另一個備份正在執行，略過本次")
        out("另一個備份正在執行，略過本次")
        return 0, None

    tmpdir = None
    try:
        db_path = sysdir / "backup.db"
        if dry_run:
            tmpdir = tempfile.TemporaryDirectory(prefix="vmb-dry-")
            work = Path(tmpdir.name) / "backup.db"
            if db_path.exists():
                shutil.copy2(db_path, work)
            db_path = work
        con = open_db(db_path)

        seeded = seed_if_needed(con, root)
        if seeded:
            out(f"已從 index.csv 匯入 {seeded} 筆（seed）")

        run_id = new_run(con, trigger)
        c = new_counts()
        notes = []
        fatal = None
        guard_msg = None
        try:
            try:
                rows, invalid = load_source(src_dir)
            except (PermissionError, sqlite3.Error, OSError) as e:
                fatal = f"無法讀取語音備忘錄資料庫：{e}"
                raise
            in_app_n = con.execute("SELECT COUNT(*) FROM recordings WHERE status='in_app'").fetchone()[0]
            if invalid:
                c["errors"] += invalid
                log_event(con, run_id, None, "error", {"reason": "invalid_source_rows", "count": invalid})
            if len(rows) == 0:  # nothing readable at all: treat as a read failure
                fatal = (f"安全防護啟動：來源回傳 0 筆，備份庫 in_app 有 {in_app_n} 筆，"
                         "疑似讀取失敗，未做任何變更")
                c["errors"] += 1
                log_event(con, run_id, None, "error", {"reason": "guard_empty", "in_app": in_app_n})
                raise RuntimeError(fatal)
            guard = (in_app_n > 0 and len(rows) < 0.5 * in_app_n and not confirm_deletions)
            # Guard only holds back deletion marking; new copies and renames still happen.
            sync(con, run_id, src_dir, root, rows, dry_run, c, notes, mark_deletions=not guard)
            if guard and c["pending_deletions"]:
                guard_msg = (f"偵測到 {c['pending_deletions']} 則從 App 消失（超過一半），尚未標記刪除。"
                             "若是你自己刪的，請執行：python3 _system/voice_memos_backup.py run "
                             "--confirm-deletions")
                detail = {"reason": "guard", "source_rows": len(rows), "in_app": in_app_n,
                          "pending": c["pending_deletions"]}
                prev = con.execute("SELECT detail FROM events WHERE action='error' AND detail LIKE "
                                   "'%\"reason\": \"guard\"%' ORDER BY event_id DESC LIMIT 1").fetchone()
                repeat = bool(prev and prev["detail"] and json.loads(prev["detail"]) == detail)
                log_event(con, run_id, None, "error", detail)
                notes.append(guard_msg)
                if repeat:  # same situation already reported: don't notify every hour
                    guard_msg = None
            finish_run(con, run_id, c, True,
                       f"待確認刪除 {c['pending_deletions']} 則" if guard and c["pending_deletions"] else None)
            code = 0
            msg = ""
        except Exception as e:  # noqa: BLE001
            if fatal is None:
                fatal = f"執行失敗：{e}"
            if c["errors"] == 0:
                c["errors"] = 1
            if not con.execute("SELECT 1 FROM events WHERE run_id=? AND action='error'", (run_id,)).fetchone():
                log_event(con, run_id, None, "error", {"reason": "fatal", "msg": str(e)})
            finish_run(con, run_id, c, False, fatal)
            code = 2 if "安全防護" in fatal else 1
            msg = fatal

        summary = (f"considered={c['considered']} copied={c['copied']} skipped={c['skipped']} "
                   f"renamed={c['renamed']} deleted={c['newly_deleted']} conflicts={c['conflicts']} "
                   f"errors={c['errors']}"
                   + (f" pending_deletions={c['pending_deletions']}" if c["pending_deletions"] else ""))
        out(("【試跑，不寫入任何檔案】" if dry_run else "") + summary + (f"\n{msg}" if msg else ""))
        for n in notes:
            out("  " + n)
        if dry_run:
            for e in con.execute("SELECT unique_id, action, detail FROM events WHERE run_id=? "
                                 "AND action!='copied'", (run_id,)):
                out(f"  [{e['action']}] {e['unique_id']} {e['detail']}")
        else:
            export_csv(con, root)
            write_log(root, f"[{trigger}] ok={int(code == 0)} {summary}" + (f" | {msg}" if msg else ""))
            text = build_notice(c, msg if code else None)
            if guard_msg:
                short = f"{c['pending_deletions']} 則從 App 消失，尚未標記刪除，請確認是否為你刪除"
                text = f"{text}；{short}" if text else short
            if do_notify and text:
                ok, err = notify(text)
                if not ok:
                    write_log(root, f"通知失敗：{err}")
        con.close()
        return code, c
    finally:
        if tmpdir:
            tmpdir.cleanup()
        fcntl.flock(lock_fh, fcntl.LOCK_UN)
        lock_fh.close()


# ---------------------------------------------------------------- status / history
def cmd_status(src_dir, root):
    db_path = root / "_system" / "backup.db"
    if not db_path.exists():
        print("尚無 backup.db，請先執行：python3 _system/voice_memos_backup.py run")
        return 1
    con = open_db(db_path)
    now = datetime.now()
    last_ok = con.execute("SELECT * FROM runs WHERE ok=1 AND trigger IN ('manual','scheduled') "
                          "ORDER BY run_id DESC LIMIT 1").fetchone()
    last = con.execute("SELECT * FROM runs WHERE trigger IN ('manual','scheduled') "
                       "ORDER BY run_id DESC LIMIT 1").fetchone()
    stale = True
    print("== 語音備忘錄備份狀態 ==")
    if last_ok:
        t = datetime.fromisoformat(last_ok["finished_at"] or last_ok["started_at"])
        secs = (now - t).total_seconds()
        stale = secs > STALE_SECONDS
        print(f"最近一次成功備份：{t:%Y-%m-%d %H:%M:%S}（{ago_text(secs)}）")
    else:
        print("最近一次成功備份：無")
    if last:
        if last["ok"]:
            res = (f"成功（新增 {last['copied']}、改名 {last['renamed']}、標記刪除 {last['newly_deleted']}、"
                   f"衝突 {last['conflicts']}、錯誤 {last['errors']}）")
        else:
            res = f"失敗：{last['error_message'] or '未完成'}"
        print(f"最近一次執行結果：{last['started_at']} [{last['trigger']}] {res}")
    else:
        print("最近一次執行結果：無")
    total = con.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
    in_app = con.execute("SELECT COUNT(*) FROM recordings WHERE status='in_app'").fetchone()[0]
    deleted = con.execute("SELECT COUNT(*) FROM recordings WHERE status='deleted_in_app'").fetchone()[0]
    print(f"備份總數：{total}（App 內仍有 {in_app}、App 內已刪除 {deleted}）")

    backed = {r["unique_id"]: r["backup_path"] for r in con.execute("SELECT unique_id, backup_path FROM recordings")}
    pending = None
    try:
        rows, _ = load_source(src_dir)
        missing_db = [r for r in rows if r["uid"] not in backed]
        missing_file = [r for r in rows if r["uid"] in backed and not (root / backed[r["uid"]]).exists()]
        pending = len(missing_db) + len(missing_file)
        extra = f"（未入庫 {len(missing_db)}、備份檔遺失 {len(missing_file)}）" if pending else ""
        print(f"App 內尚未備份：{pending} 則{extra}")
        src_uids = {r["uid"] for r in rows}
        gone = sum(1 for (u,) in con.execute("SELECT unique_id FROM recordings WHERE status='in_app'")
                   if u not in src_uids)
        if gone:
            print(f"待標記刪除：{gone} 則已從 App 消失但尚未標記（若數量超過一半，需執行 run --confirm-deletions）")
    except (PermissionError, sqlite3.Error, OSError) as e:
        print(f"App 內尚未備份：無法判斷（讀取來源失敗：{e}）")
    if pending is None:
        print("⚠️ 無法讀取 App 資料庫，不能確認是否可刪除（可能需要完整磁碟取用權限）")
    elif pending == 0:
        print("✅ 可以安全在 iPhone 刪除")
    else:
        print(f"⚠️ 還有 {pending} 則沒備份，先執行備份")
    if stale:
        print("⚠️ 警告：最近一次成功備份已超過 2 小時（或從未成功），排程可能沒在跑")
    con.close()
    return 0


def cmd_history(root, limit):
    db_path = root / "_system" / "backup.db"
    if not db_path.exists():
        print("尚無 backup.db")
        return 1
    con = open_db(db_path)
    print(f"== 最近 {limit} 次執行 ==")
    for r in con.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (limit,)):
        state = "成功" if r["ok"] else "失敗"
        print(f"#{r['run_id']} {r['started_at']} [{r['trigger']}] {state} 檢視{r['considered']} "
              f"新增{r['copied']} 略過{r['skipped']} 改名{r['renamed']} 刪除{r['newly_deleted']} "
              f"衝突{r['conflicts']} 錯誤{r['errors']}" + (f" | {r['error_message']}" if r["error_message"] else ""))
    print(f"\n== 最近 {limit} 筆事件（不含 seed）==")
    for e in con.execute("""SELECT e.*, r.title FROM events e LEFT JOIN recordings r USING(unique_id)
                            WHERE e.action!='seeded' ORDER BY e.event_id DESC LIMIT ?""", (limit,)):
        print(f"{e['at']} run#{e['run_id']} [{e['action']}] {e['title'] or ''} {e['detail'] or ''}")
    con.close()
    return 0


# ---------------------------------------------------------------- cli
def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("run", "status", "history", "-h", "--help"):
        argv.insert(0, "run")
    ap = argparse.ArgumentParser(description="語音備忘錄增量備份")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("run", help="執行備份（預設）")
    p.add_argument("--trigger", choices=["manual", "scheduled"], default="manual")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-notify", action="store_true")
    p.add_argument("--confirm-deletions", action="store_true",
                   help="確認大量刪除是你本人所為：略過安全防護，標記 App 內已刪除（備份檔不動）")
    p.add_argument("--test-notify", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("status", help="顯示備份狀態")
    h = sub.add_parser("history", help="最近執行與事件")
    h.add_argument("--limit", type=int, default=10)
    a = ap.parse_args(argv)

    src_dir, root = get_source_dir(), get_root()
    if a.cmd == "status":
        return cmd_status(src_dir, root)
    if a.cmd == "history":
        return cmd_history(root, a.limit)
    if a.test_notify:
        ok, err = notify("這是一則測試通知")
        print(f"osascript {'成功' if ok else '失敗'} {err}")
        return 0 if ok else 1
    code, _ = perform_run(src_dir, root, a.trigger, a.dry_run, not a.no_notify,
                          confirm_deletions=a.confirm_deletions)
    return code


if __name__ == "__main__":
    sys.exit(main())
