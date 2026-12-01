"""Walk folders, extract text, chunk it, embed it, and store everything in ~/.semsearch/index.db.

Incremental: only files whose size or mtime changed are processed, so reruns take seconds.
Usage: python -m semsearch.indexer [--quick] [--full] [--limit N]
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
from concurrent.futures import ProcessPoolExecutor

from pathlib import Path

import numpy as np

from . import apps as appinfo, conditions, config, embed, extract

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT, parent TEXT, ext TEXT,
  size INTEGER, mtime REAL, is_dir INTEGER, dataless INTEGER, note TEXT,
  seen INTEGER, content_done INTEGER DEFAULT 1, content_tries INTEGER DEFAULT 0,
  ocr_state INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY, file_id INTEGER, kind INTEGER, text TEXT, vec BLOB);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, tokenize='trigram');
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS usage(path TEXT PRIMARY KEY, last_used REAL);
CREATE TABLE IF NOT EXISTS image_vecs(file_id INTEGER PRIMARY KEY, vec BLOB);
CREATE TABLE IF NOT EXISTS gemma_vecs(chunk_id INTEGER PRIMARY KEY, vec BLOB);
"""
KIND_NAME, KIND_CONTENT = 0, 1
# Content chunks are embedded with the file name prepended so they know which document
# they belong to (the database stores the raw chunk).


def connect():
    config.ensure_data_dir()
    db = sqlite3.connect(config.DB_PATH, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(files)")}
    if "content_done" not in cols:
        db.execute("ALTER TABLE files ADD COLUMN content_done INTEGER DEFAULT 1")
    if "content_tries" not in cols:
        db.execute("ALTER TABLE files ADD COLUMN content_tries INTEGER DEFAULT 0")
    if "ocr_state" not in cols:  # 0 not needed, 1 waiting for OCR, 2 done
        db.execute("ALTER TABLE files ADD COLUMN ocr_state INTEGER DEFAULT 0")
    if "src" not in cols:  # where a downloaded or received file came from (conditions.read_source)
        db.execute("ALTER TABLE files ADD COLUMN src TEXT")
    if "missing_since" not in cols:  # when a scan that missed most files first missed this one
        db.execute("ALTER TABLE files ADD COLUMN missing_since REAL")
    return db


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def skip_dir(name: str, siblings=()) -> bool:
    if name in config.EXCLUDE_DIRS or name.startswith("."):
        return True
    for suffix in ("_files", ".files"):
        # asset folder of a "Save Page As" web page: only when the page itself sits next to it
        base = name[:-len(suffix)]
        if name.endswith(suffix) and any(base + x in siblings for x in (".html", ".htm", ".xhtml")):
            return True
    return False


def _excluded(path: str) -> bool:
    return any(s in path for s in _exclude_substrings)


_exclude_substrings = []
# Folders whose files are never folded into a dataset: Desktop and Downloads themselves
# (hot_roots), where 150 screenshots are the user's own files, not training data
_never_collapse = set()


def walk(roots, failed=None):
    """Yield (path, stat, is_dir, note). Dataset folders yield only the folder itself.

    Folders that cannot be read (missing, no permission, cloud provider hiccup) are
    recorded in `failed`, so the cleanup step never mistakes them for deleted files.
    """
    failed = failed if failed is not None else []
    for root in roots:
        if not os.path.isdir(root):
            failed.append(root)
            continue
        stack = [root]
        while stack:
            d = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                failed.append(d)
                continue
            names = {e.name for e in entries}
            if "pyvenv.cfg" in names:
                continue  # Python virtual environment
            files = [e for e in entries if not e.name.startswith(".")]
            by_ext = {}
            for e in files:
                if e.is_file(follow_symlinks=False):
                    by_ext.setdefault(os.path.splitext(e.name)[1].lower(), []).append(e.name)
            counts = {x: len(v) for x, v in by_ext.items()}
            bulk = set() if d in _never_collapse else {
                x for x, v in by_ext.items()
                if len(v) >= config.DATASET_THRESHOLD and x not in config.NEVER_COLLAPSE_EXT
                and sum(map(_serial, v)) >= config.DATASET_SERIAL_RATIO * len(v)}
            note = ""
            if bulk:
                note = ", ".join(f"{counts[x]} {x or 'extensionless'} files" for x in bulk)
            if d != root:
                try:
                    yield d, os.stat(d, follow_symlinks=False), True, note
                except OSError:
                    pass
            for e in files:
                try:
                    if e.is_symlink() or _excluded(e.path):
                        continue
                    if e.is_dir():
                        ext = os.path.splitext(e.name)[1].lower()
                        if ext in config.BUNDLE_EXT:
                            yield e.path, e.stat(follow_symlinks=False), False, ""
                        elif not skip_dir(e.name, names):
                            stack.append(e.path)
                    elif e.is_file():
                        # Only the machine-named files of a dataset are left out: a file the
                        # user named among them is still indexed one by one
                        if bulk and os.path.splitext(e.name)[1].lower() in bulk and _serial(e.name):
                            continue
                        yield e.path, e.stat(follow_symlinks=False), False, ""
                except OSError:
                    failed.append(e.path)
                    continue


def _under(path, dirs):
    return any(path == d or path.startswith(d.rstrip("/") + "/") for d in dirs)


def _under_any(dirs):
    """A fast _under(path, dirs) for many dirs (a watcher run can bring tens of thousands):
    looks the path and its parents up in a set."""
    dirs = {d.rstrip("/") or "/" for d in dirs}
    if "/" in dirs:
        return lambda path: True

    def check(path):
        while path and path != "/":
            if path in dirs:
                return True
            path = os.path.dirname(path)
        return False
    return check


def change_target(path, roots):
    """The folder to rescan when the file watcher reports `path`, or None when the index never
    looks there (outside the roots, hidden, packages, build output, excluded). A change inside
    an app or other bundle counts as the bundle changing."""
    root = next((r for r in roots if _under(path, [r])), None)
    if root is None or path == root or _excluded(path):
        return None
    parts = path[len(root.rstrip("/")) + 1:].split("/")
    for i, name in enumerate(parts[:-1]):
        if skip_dir(name):
            return None
        if os.path.splitext(name)[1].lower() in config.BUNDLE_EXT:
            parts = parts[:i + 1]
            break
    if parts[-1].startswith("."):
        return None
    # The parent: a recursive scan of it also finds what a new or moved-in folder holds
    return os.path.join(root, *parts[:-1]) if len(parts) > 1 else root


def _dedupe_roots(roots):
    """Drop duplicate or nested roots so no file is processed twice. Checks each folder's
    parents against a set, so tens of thousands of changed folders stay fast."""
    kept = set()
    for r in sorted({os.path.normpath(r) for r in roots}, key=len):
        parent, inside = r, False
        while parent not in ("/", ""):
            if parent in kept:
                inside = True
                break
            parent = os.path.dirname(parent)
        if not inside and "/" not in kept:
            kept.add(r)
    return sorted(kept, key=len)


_SERIAL = re.compile(r"\d{3,}|[0-9a-f]{8,}|^(img|dsc|frame|image|sample)", re.I)
# Screenshots are named by date and time ("Screenshot 2026-11-10 at 10.15.32", "截圖 2026-11-10
# 上午10.15.32"), which looks serial, but each one is something the user chose to capture
# (2026-11-10: a Desktop with 160 screenshots was skipped entirely, OCR text and all)
_SCREENSHOT = re.compile(r"^(screen ?shot|螢幕快照|螢幕截圖|截圖|截屏|屏幕快照|屏幕截图|截图|"
                         r"スクリーンショット|스크린샷|captura de pantalla|capture d.écran|bildschirmfoto)", re.I)


def _serial(name: str) -> bool:
    """Machine-generated names like IMG_0001.jpg, frame_000123.png, 3f9a2c1e.json."""
    stem = os.path.splitext(name)[0]
    return not _SCREENSHOT.match(stem) and bool(_SERIAL.search(stem))


def name_text(path: str, is_dir: bool, note: str) -> str:
    p = Path(unicodedata.normalize("NFC", path))  # macOS often stores names decomposed (NFD)
    parents = [x for x in p.parent.parts[-3:] if x not in ("/", "Users")]
    kind = "folder" if is_dir else (p.suffix.lower().lstrip(".") or "file")
    s = f"{embed.readable_name(p.name) if not is_dir else p.name} ({kind})"
    s += " in " + " / ".join(parents)
    if note:
        s += f", contains {note}"
    return s


def app_names(paths):
    """Localized app names from Spotlight metadata, e.g. System Settings.app → 系統設定 on a Chinese system."""
    import subprocess
    out = {}
    for i in range(0, len(paths), 100):
        part = paths[i:i + 100]
        try:
            r = subprocess.run(["mdls", "-raw", "-name", "kMDItemDisplayName", *part],
                               capture_output=True, timeout=60)
            names = r.stdout.decode("utf-8", "ignore").split("\0")
        except Exception:
            continue
        for path, name in zip(part, names):
            name = name.strip()
            if name and name != "(null)":
                out[path] = name.removesuffix(".app")
    return out


def _extract_job(args):
    path, ext, size = args
    try:
        os.nice(10)
    except Exception:
        pass
    try:  # the file may have become cloud-only since it was scanned: never trigger a download
        if os.stat(path, follow_symlinks=False).st_flags & config.SF_DATALESS:
            return path, []
    except OSError:
        return path, []
    text = extract.extract(Path(path), ext, size)
    return path, extract.chunk(text) if text else []


EXTRACT_TIMEOUT = 300  # seconds allowed for extracting one batch of 100 documents


def _kill_pool(pool):
    for p in list(getattr(pool, "_processes", {}).values()):
        try:
            p.kill()
        except Exception:
            pass
    pool.shutdown(wait=False, cancel_futures=True)


def _extract_batch(pool, jobs, workers, on_progress=lambda: None):
    """Extract text in worker processes. If a file crashes or hangs a worker, restart the pool
    and treat that file as having no text."""
    from concurrent.futures import wait
    from concurrent.futures.process import BrokenProcessPool
    futs = {pool.submit(_extract_job, j): j[0] for j in jobs}
    done, not_done = wait(futs, timeout=EXTRACT_TIMEOUT)
    out, broken = {}, bool(not_done)
    for f in done:
        try:
            path, chunks = f.result()
            out[path] = chunks
        except BrokenProcessPool:
            broken = True
        except Exception:
            out[futs[f]] = []
    if broken:
        log("extractor hung or crashed; restarting the pool and retrying the rest one by one")
        _kill_pool(pool)
        pool = ProcessPoolExecutor(max_workers=workers)
        for path, ext, size in jobs:
            if path in out:
                continue
            f = pool.submit(_extract_job, (path, ext, size))
            on_progress()  # slow retries are still progress for the watchdog
            try:
                out[path] = f.result(timeout=60)[1]
            except Exception:
                log("  skipped:", path)
                out[path] = []
                _kill_pool(pool)
                pool = ProcessPoolExecutor(max_workers=workers)
    return out, pool


def _recently_used(days):
    """Paths Spotlight says were opened in the last `days` days, or None if mdfind failed."""
    import subprocess
    try:
        r = subprocess.run(["mdfind", f"kMDItemLastUsedDate >= $time.today(-{days})"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.splitlines() if r.returncode == 0 else None


def refresh_usage(db):
    """macOS remembers when each file was last opened. Four bucketed Spotlight queries
    (opened in the last 365 / 90 / 30 / 7 days) are enough; reading the attribute file by
    file would take minutes on a large index."""
    now = time.time()
    seen, ok = {}, False
    for days in (365, 90, 30, 7):  # oldest bucket first, so newer buckets overwrite
        paths = _recently_used(days)
        if paths is None:
            continue
        ok = True
        for p in paths:
            seen[p] = now - days * 86400 / 2  # middle of the bucket as an estimate
    if not ok:
        return  # keep the previous data rather than wiping it
    db.execute("DELETE FROM usage")
    db.executemany("INSERT OR REPLACE INTO usage VALUES(?, ?)", seen.items())
    log("recently used files:", len(seen))


OCR_BIN = Path(__file__).resolve().parent.parent / "bin" / "semsearch-ocr"
WAKE = config.DATA_DIR / "wake"  # created by the search service when new files show up
OCR_TIMEOUT = 90  # seconds allowed per file


def _ocr_size_ok(path):
    try:
        return os.path.getsize(path) <= config.OCR_MAX_BYTES
    except OSError:
        return False


def run_ocr(db, cfg, ctx, pending, flush, bump, progress, names_only):
    """Phase 3: recognize text in images and scanned PDFs with macOS Vision.

    Files in hot_roots (Downloads, Desktop) and newer files go first. Runs for at most
    `ocr_minutes` per index run and yields as soon as the service reports new files
    (the WAKE file); whatever is left is picked up by the next run.
    """
    import select
    import subprocess
    minutes = cfg.get("ocr_minutes", 15)
    if not OCR_BIN.exists() or not minutes or minutes <= 0:
        return
    if not db.execute("SELECT v FROM meta WHERE k='ocr_init'").fetchone():
        # OCR enabled for the first time: queue images already in the index and
        # PDFs that produced no text
        q = ",".join("?" * len(config.IMAGE_EXT))
        rows = db.execute(f"SELECT id, path FROM files WHERE dataless=0 AND is_dir=0 AND size <= ? "
                          f"AND ext IN ({q})", [config.OCR_MAX_BYTES, *config.IMAGE_EXT]).fetchall()
        rows += db.execute("SELECT id, path FROM files WHERE ext='.pdf' AND dataless=0 AND size <= ? "
                           "AND content_done=1 AND id NOT IN (SELECT file_id FROM chunks WHERE kind=1)",
                           (config.OCR_MAX_BYTES,)).fetchall()
        db.executemany("UPDATE files SET ocr_state=1 WHERE id=?",
                       [(fid,) for fid, path in rows if not _under(path, names_only)])
        db.execute("INSERT OR REPLACE INTO meta VALUES('ocr_init', '1')")
        db.commit()
    rows = db.execute("SELECT id, path, name, mtime FROM files WHERE ocr_state=1 AND dataless=0").fetchall()
    rows = [r for r in rows if not _under(r[1], names_only)]  # added there since it was queued
    if not rows:
        return
    hot = cfg["hot_roots"]
    rows.sort(key=lambda r: (not _under(r[1], hot), -(r[3] or 0)))
    log("files waiting for OCR:", len(rows))
    deadline = time.time() + minutes * 60
    proc = None
    done = found = 0
    t0 = time.time()

    def start():
        # taskpolicy -b: lowest macOS background priority, so OCR never slows the Mac down
        return subprocess.Popen(["taskpolicy", "-b", str(OCR_BIN)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, bufsize=1)
    try:
        for fid, path, name, _ in rows:
            if time.time() > deadline:
                break
            if WAKE.exists():  # new files are waiting: step aside, OCR resumes next run
                log("new files detected; pausing OCR")
                break
            text = ""
            if "\n" in path or "\r" in path:
                pass  # the helper reads one path per line: such a name would shift every answer
            elif _is_cloud_only(path):
                continue  # evicted to the cloud since the scan; stays queued for when it is back
            else:
                if proc is None or proc.poll() is not None:
                    proc = start()
                try:
                    proc.stdin.write(path + "\n")
                    proc.stdin.flush()
                    ready, _, _ = select.select([proc.stdout], [], [], OCR_TIMEOUT)
                    if ready:
                        line = proc.stdout.readline()
                        answer = json.loads(line) if line else {}
                        if answer.get("path") == path:  # never another file's text
                            text = answer.get("text", "")
                        else:
                            proc.kill()
                            proc = None
                    else:  # stuck: start a fresh helper and skip this file
                        proc.kill()
                        proc = None
                except (OSError, ValueError):
                    proc = None
            text = extract._clean(text)
            if len(text) >= 20 and not extract.garbled(text):
                ctx[fid] = embed.readable_name(name)
                old = [r[0] for r in db.execute("SELECT id FROM chunks WHERE file_id=? AND kind=1", (fid,))]
                if old:
                    qm = ",".join("?" * len(old))
                    db.execute(f"DELETE FROM chunks_fts WHERE rowid IN ({qm})", old)
                    db.execute(f"DELETE FROM chunks WHERE id IN ({qm})", old)
                    db.execute(f"DELETE FROM gemma_vecs WHERE chunk_id IN ({qm})", old)
                for c in extract.chunk(text[: config.MAX_CHARS_PER_FILE]):
                    pending.append((fid, KIND_CONTENT, c))
                found += 1
            db.execute("UPDATE files SET ocr_state=2 WHERE id=?", (fid,))
            done += 1
            progress[0] = time.time()
            if len(pending) >= 256 or done % 50 == 0:
                flush()
                bump()
                log(f"  OCR {done}/{len(rows)} ({(time.time() - t0) / done:.2f} s each, {found} with text)")
        flush()
        if done:
            bump()
    finally:
        if proc and proc.poll() is None:
            proc.stdin.close()
            proc.kill()
    log(f"OCR: {done} files, {found} with text, {time.time() - t0:.0f}s, {len(rows) - done} left")


def run_images(db, cfg, bump, progress, names_only):
    """Phase 4: one vector per image from llama-server's image encoder, at most
    `image_minutes` per run; the rest waits for the next run."""
    from . import imagevec
    if not imagevec.available():
        log("image search: llama-server not reachable at", imagevec.url())
        return
    q = ",".join("?" * len(config.IMAGE_EXT))
    rows = db.execute(f"SELECT id, path FROM files WHERE is_dir=0 AND dataless=0 AND size <= ? "
                      f"AND ext IN ({q}) AND id NOT IN (SELECT file_id FROM image_vecs)",
                      [config.OCR_MAX_BYTES, *config.IMAGE_EXT]).fetchall()
    rows = [r for r in rows if not _under(r[1], names_only)]
    log("images to embed:", len(rows))
    t0 = time.time()
    deadline = t0 + 60 * cfg.get("image_minutes", 15)
    done = 0
    for fid, path in rows:
        if time.time() > deadline:
            log("image time is up; the rest waits for the next run")
            break
        if _is_cloud_only(path):  # evicted to the cloud since the scan: reading it downloads it
            continue
        try:
            v = imagevec.image_vector(path).astype(np.float16)
        except urllib.error.HTTPError as e:  # this image refused (or no image support): skip it
            log("image failed:", path, e)
            v = np.zeros(0, np.float16)
        except (ConnectionError, TimeoutError, urllib.error.URLError) as e:
            # llama-server stopped: the remaining images wait for the next run instead of
            # being stored as empty (which is never retried)
            log("image search: llama-server stopped answering; the rest waits for the next run:", e)
            break
        except Exception as e:
            log("image failed:", path, e)
            v = np.zeros(0, np.float16)  # empty: not retried every run
        db.execute("INSERT OR REPLACE INTO image_vecs VALUES(?,?)", (fid, v.tobytes()))
        done += 1
        progress[0] = time.time()
        if done % 50 == 0:
            bump()
            log(f"  images {done}/{len(rows)} ({done / (time.time() - t0):.1f}/s)")
    if done:
        bump()
        log(f"  images {done} in {time.time() - t0:.0f}s")


def _is_cloud_only(path):
    """Whether the file is now only in the cloud (or gone): opening it would download it."""
    try:
        return bool(os.stat(path).st_flags & config.SF_DATALESS)
    except OSError:
        return True


def _purge_out_of_scope(db, cfg, failed):
    """After a full scan: entries outside every root (a folder taken out of "roots", a cloud
    drive that was removed) and document text under names_only_roots (added there later).
    Out-of-scope entries are removed only when a scan at least MASS_REMOVAL_WAIT seconds
    earlier already found them out of scope, so a cloud drive that is briefly missing (its
    folder is a root only while it exists) is not dropped and rebuilt."""
    roots = cfg["roots"]
    now = time.time()
    in_roots, in_failed = _under_any(roots), _under_any(failed)
    rows = db.execute("SELECT id, path, missing_since FROM files").fetchall()
    out = [(fid, since) for fid, path, since in rows if not in_roots(path) and not in_failed(path)]
    if len(out) >= MASS_REMOVAL_MIN and len(out) > MASS_REMOVAL * len(rows):
        # Most of the index outside every root is more likely a mistyped "roots" than a real
        # change: keep it all (an index rebuilt from scratch with --full drops it on purpose).
        # The names_only_roots cleanup below still runs: it only takes text away.
        log(f"{len(out)} of {len(rows)} entries are outside the folders to index; keeping them "
            "(check roots in config.json; run the indexer with --full to start over)")
        out = []
    gone = [fid for fid, since in out if since and now - since >= MASS_REMOVAL_WAIT]
    fresh = [fid for fid, since in out if not since]
    for i in range(0, len(fresh), 900):
        ids = fresh[i:i + 900]
        db.execute(f"UPDATE files SET missing_since=? WHERE id IN ({','.join('?' * len(ids))})", [now] + ids)
    _delete_files(db, gone)
    if out:
        log(f"outside the folders to index: {len(out)} entries, removing {len(gone)} "
            "(the rest an hour from now if still outside)")
    names_only = cfg["names_only_roots"]
    dropped = 0
    if names_only:
        # Text, image vectors and queued OCR of files under names_only_roots (added there later).
        # content_done=2 marks them, so taking the folder out of names_only_roots reads them again
        inside = _under_any(names_only)
        has = {r[0] for r in db.execute("SELECT DISTINCT file_id FROM chunks WHERE kind=1 "
                                        "UNION SELECT file_id FROM image_vecs")}
        rows = db.execute("SELECT id, path, content_done FROM files WHERE is_dir=0").fetchall()
        ids = [fid for fid, path, done in rows if (done != 2 or fid in has) and inside(path)]
        for i in range(0, len(ids), 900):
            part = ids[i:i + 900]
            q = ",".join("?" * len(part))
            cids = [r[0] for r in db.execute(f"SELECT id FROM chunks WHERE kind=1 AND file_id IN ({q})", part)]
            _delete_chunks(db, cids)
            db.execute(f"DELETE FROM image_vecs WHERE file_id IN ({q})", part)
            db.execute(f"UPDATE files SET content_done=2, ocr_state=0 WHERE id IN ({q})", part)
        dropped = len(ids)
        if dropped:
            log(f"names only: dropped the text of {dropped} files under names_only_roots")
    if not db.execute("SELECT v FROM meta WHERE k='names_only_marks'").fetchone():
        q = ",".join("?" * len(config.CONTENT_EXT))
        rows = db.execute(f"SELECT id, path FROM files WHERE content_done=1 AND is_dir=0 AND dataless=0 "
                          f"AND ext IN ({q}) AND id NOT IN (SELECT file_id FROM chunks WHERE kind=1)",
                          list(config.CONTENT_EXT)).fetchall()
        inside = _under_any(names_only) if names_only else (lambda path: False)
        db.executemany("UPDATE files SET content_done=?, content_tries=0 WHERE id=?",
                       [(2 if inside(path) else 0, fid) for fid, path in rows])
        db.execute("INSERT OR REPLACE INTO meta VALUES('names_only_marks', '1')")
    # Files kept to names only that are no longer under names_only_roots: read them again
    rows = db.execute("SELECT id, path, ext, size, dataless FROM files WHERE content_done=2").fetchall()
    inside = _under_any(names_only) if names_only else (lambda path: False)
    back = [r for r in rows if not inside(r[1])]
    for fid, path, ext, size, dataless in back:
        db.execute("UPDATE files SET content_done=?, content_tries=0, ocr_state=? WHERE id=?",
                   (0 if ext in config.CONTENT_EXT and not dataless else 1,
                    1 if ext in config.IMAGE_EXT and size <= config.OCR_MAX_BYTES and not dataless else 0, fid))
    if back:
        log(f"names only: {len(back)} files are no longer under names_only_roots; reading them again")
    return len(gone) + dropped + len(back)


def _delete_chunks(db, cids):
    for j in range(0, len(cids), 900):
        cq = ",".join("?" * len(cids[j:j + 900]))
        db.execute(f"DELETE FROM chunks_fts WHERE rowid IN ({cq})", cids[j:j + 900])
        db.execute(f"DELETE FROM chunks WHERE id IN ({cq})", cids[j:j + 900])
        db.execute(f"DELETE FROM gemma_vecs WHERE chunk_id IN ({cq})", cids[j:j + 900])


def _delete_files(db, ids):
    """Remove these entries with their vectors."""
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        q = ",".join("?" * len(part))
        _delete_chunks(db, [r[0] for r in db.execute(f"SELECT id FROM chunks WHERE file_id IN ({q})", part)])
        db.execute(f"DELETE FROM image_vecs WHERE file_id IN ({q})", part)
        db.execute(f"DELETE FROM files WHERE id IN ({q})", part)


def _backend_switch_is_deliberate() -> bool:
    """True only when the backend comes from config.json itself, not from the environment
    variable or from the default."""
    if os.environ.get("SEMSEARCH_EMBED_BACKEND"):
        return False
    try:
        return "embed_backend" in json.loads(config.USER_CONFIG.read_text())
    except Exception:
        return False


MASS_REMOVAL = 0.5        # a scan missing more than this share of the scanned entries...
MASS_REMOVAL_MIN = 200    # ...(and at least this many) removes only what a scan this many
MASS_REMOVAL_WAIT = 3600  # seconds earlier missed too


def _confirmed_gone(db, gone, n_scanned, full):
    """Of the entries this scan did not find, the ones to remove now.

    A scan that suddenly misses most files is more often a glitch (a drive or cloud folder that
    did not answer, a setting that excluded too much) than a real deletion. Then nothing is
    removed at once: each missing entry is marked with when it was first missed, and removed
    only when a scan at least an hour later still misses it. An entry found again is unmarked
    (see run()). Small removals, and --full, happen at once as before."""
    if full or len(gone) < MASS_REMOVAL_MIN or len(gone) <= MASS_REMOVAL * n_scanned:
        return gone
    now, since = time.time(), {}
    for i in range(0, len(gone), 900):
        ids = gone[i:i + 900]
        since.update(db.execute(f"SELECT id, missing_since FROM files WHERE id IN ({','.join('?' * len(ids))})", ids))
    confirmed = [f for f in gone if since.get(f) and now - since[f] >= MASS_REMOVAL_WAIT]
    fresh = [f for f in gone if not since.get(f)]
    for i in range(0, len(fresh), 900):
        ids = fresh[i:i + 900]
        db.execute(f"UPDATE files SET missing_since=? WHERE id IN ({','.join('?' * len(ids))})", [now] + ids)
    log(f"{len(gone)} of {n_scanned} entries seem to be gone: removing the {len(confirmed)} already "
        "missed an hour ago, keeping the rest until a later scan agrees "
        "(check exclude_substrings and roots in config.json if this is unexpected)")
    return confirmed


def run(full=False, limit=None, workers=4, quick=False, paths=None):
    """paths: rescan only these folders (what the file watcher saw change), like a quick run."""
    cfg = config.load()
    if cfg["config_problems"]:
        # Running with half the settings could index folders the user excluded, or (with a
        # different model) rebuild everything; better to wait until config.json is fixed
        for p in cfg["config_problems"]:
            log("config problem:", p)
        log("not indexing until config.json is fixed")
        return
    WAKE.unlink(missing_ok=True)  # this run picks up the new files
    _exclude_substrings[:] = cfg.get("exclude_substrings", [])
    _never_collapse.clear()
    _never_collapse.update(cfg["hot_roots"])
    from . import memguard
    memguard.start("indexer", cfg.get("max_indexer_mb"), every=15, log=log)
    embed.get_model(cfg["model"])
    db = connect()
    old_model = db.execute("SELECT v FROM meta WHERE k='model'").fetchone()
    # The two backends give slightly different vectors, so one index holds one kind
    # (indexes from before the ONNX backend were all built with PyTorch)
    old_backend = db.execute("SELECT v FROM meta WHERE k='backend'").fetchone()
    backend = config.embed_backend()
    built_with = old_backend[0] if old_backend else "torch"
    if not full and old_model and old_model[0] == cfg["model"] and built_with != backend \
            and not _backend_switch_is_deliberate():
        # Rebuilding takes hours (days with OCR), so only a change written in config.json may
        # trigger it, never a one-off SEMSEARCH_EMBED_BACKEND or a default that differs from what
        # the index was built with (2026-11-09: a test run with the env var wiped a real index)
        log(f"the index was built with the {built_with} backend, this run would use {backend}: "
            f'not rebuilding. To switch, set "embed_backend": "{backend}" in config.json '
            "(that rebuilds the whole index), or run with --full.")
        db.close()
        return
    if full or (old_model and (old_model[0] != cfg["model"] or built_with != backend)):
        log("clearing the old index")
        db.executescript("DELETE FROM files; DELETE FROM chunks; DELETE FROM chunks_fts; DELETE FROM image_vecs; "
                       "DELETE FROM gemma_vecs;")
    db.execute("INSERT OR REPLACE INTO meta VALUES('model', ?)", (cfg["model"],))
    db.execute("INSERT OR REPLACE INTO meta VALUES('backend', ?)", (backend,))
    # Unique and increasing even when two runs start within the same second
    last = db.execute("SELECT max(seen) FROM files").fetchone()[0] or 0
    scan_id = max(int(time.time() * 1000), last + 1)
    known = {r[0]: (r[1], r[2], r[3], r[4])
             for r in db.execute("SELECT path, id, size, mtime, dataless FROM files")}
    log("known entries:", len(known))

    todo = []  # (path, st, is_dir, note, dataless)
    unchanged = []
    n = 0
    last_full = db.execute("SELECT v FROM meta WHERE k='last_full'").fetchone()
    if paths:
        quick = True  # never counts as a full scan
        roots = _dedupe_roots([p for p in paths if os.path.isdir(p) and _under(p, cfg["roots"])])
        log("rescanning changed folders:", ", ".join(roots[:5]) + (f" and {len(roots) - 5} more" if len(roots) > 5 else ""))
    else:
        if quick and (not last_full or time.time() - float(last_full[0]) > config.FULL_EVERY):
            log("last full scan is over 6 hours old; doing a full scan")
            quick = False
        # A quick run: hot_roots, plus names_only_roots (cheap, and not watched as they churn)
        roots = _dedupe_roots([r for r in cfg["roots"] if not quick or r in cfg["hot_roots"]
                               or _under(r, cfg["names_only_roots"])])
    failed = []
    progress = [time.time()]

    # Watchdog: the MPS backend occasionally hangs, and so can reading a folder (cloud
    # provider, permission prompt). With no progress for 15 minutes, exit; finished batches
    # are committed and the next scheduled run resumes from there.
    def watchdog():
        while True:
            time.sleep(60)
            if time.time() - progress[0] > 900:
                log("no progress for 15 minutes; exiting so the next run can resume")
                os._exit(3)
    import threading
    threading.Thread(target=watchdog, daemon=True).start()

    for path, st, is_dir, note in walk(roots, failed):
        n += 1
        dataless = int(bool(getattr(st, "st_flags", 0) & config.SF_DATALESS))
        k = known.get(path)
        size = 0 if is_dir else st.st_size
        if k and k[1] == size and abs(k[2] - st.st_mtime) < 1 and k[3] == dataless and not is_dir:
            unchanged.append(k[0])
        elif k and is_dir and abs(k[2] - st.st_mtime) < 1:
            unchanged.append(k[0])
        else:
            todo.append((path, st, is_dir, note, dataless))
        if limit and len(todo) >= limit:
            break
        if n % 1000 == 0:
            progress[0] = time.time()
        if n % 50000 == 0:
            log("scanning", n)
    log(f"scanned {n} entries: {len(todo)} to update, {len(unchanged)} unchanged")
    for i in range(0, len(unchanged), 5000):
        ids = unchanged[i:i + 5000]
        db.execute(f"UPDATE files SET seen=?, missing_since=NULL WHERE id IN ({','.join('?' * len(ids))})",
                   [scan_id, *ids])
    db.execute("DELETE FROM meta WHERE k='progress'")  # left over from an interrupted run
    db.commit()

    pending = []  # (file_id, kind, text)
    ctx = {}  # file_id -> readable file name

    # Optional second text space (config "gemma_channel"): every chunk also gets an EmbeddingGemma
    # vector from llama-server, in the same space as the image vectors
    gemma = cfg.get("gemma_channel") and not (embed._name and "embeddinggemma" in embed._name.lower())
    if gemma:
        from . import imagevec

    def flush():
        if not pending:
            return
        vecs = embed.encode([embed.content_text(ctx[f], t) if k == KIND_CONTENT else t for f, k, t in pending])
        if gemma:
            g = [f"title: {ctx[f]} | text: {t}" if k == KIND_CONTENT else f"title: none | text: {t}"
                 for f, k, t in pending]
            gvecs = np.concatenate([imagevec.embed_texts(g[i:i + 32]) for i in range(0, len(g), 32)])
        for i, ((fid, kind, text), v) in enumerate(zip(pending, vecs)):
            cur = db.execute("INSERT INTO chunks(file_id, kind, text, vec) VALUES(?,?,?,?)",
                             (fid, kind, text, v.tobytes()))
            db.execute("INSERT INTO chunks_fts(rowid, text) VALUES(?,?)", (cur.lastrowid, text))
            if gemma:
                db.execute("INSERT OR REPLACE INTO gemma_vecs VALUES(?,?)",
                           (cur.lastrowid, gvecs[i].astype(np.float16).tobytes()))
        pending.clear()
        progress[0] = time.time()
        flushes[0] += 1
        if flushes[0] % 20 == 0:  # batches of long chunks pile up cached MPS memory; return it now and then
            embed.release_gpu_cache()

    flushes = [0]

    def drop_chunks(fid, content_only=False):
        sql = "SELECT id FROM chunks WHERE file_id=?" + (" AND kind=1" if content_only else "")
        old = [r[0] for r in db.execute(sql, (fid,))]
        if old:
            q = ",".join("?" * len(old))
            db.execute(f"DELETE FROM chunks_fts WHERE rowid IN ({q})", old)
            db.execute(f"DELETE FROM chunks WHERE id IN ({q})", old)
            db.execute(f"DELETE FROM gemma_vecs WHERE chunk_id IN ({q})", old)
        if not content_only:
            db.execute("DELETE FROM image_vecs WHERE file_id=?", (fid,))

    def bump():
        db.execute("INSERT OR REPLACE INTO meta VALUES('version', ?)", (str(time.time()),))
        db.commit()

    def show_progress(stage, done, total):
        # Read by the "Building the index" bar on the panel; removed when the run is done
        db.execute("INSERT OR REPLACE INTO meta VALUES('progress', ?)", (f"{stage} {done} {total}",))

    names_only = cfg["names_only_roots"]
    apps = app_names([t[0] for t in todo if t[0].endswith(".app")])
    # Phase 1: embed every name first (fast), so the whole index is searchable by name right away
    t0 = time.time()
    batch = 2000
    for b in range(0, len(todo), batch):
        part = todo[b:b + batch]
        for path, st, is_dir, note, dataless in part:
            p = Path(path)
            k = known.get(path)
            if k:
                drop_chunks(k[0])
                db.execute("DELETE FROM files WHERE id=?", (k[0],))
            ext = p.suffix.lower()
            kept_out = not is_dir and _under(path, names_only)  # names only, for now
            wants_content = (not is_dir and not dataless and ext in config.CONTENT_EXT and not kept_out)
            name = p.name
            local = apps.get(path)
            if local and local != p.stem:
                name = f"{local}（{p.name}）"  # localized name first so keyword matching finds it too
            wants_ocr = (not is_dir and not dataless and ext in config.IMAGE_EXT
                         and st.st_size <= config.OCR_MAX_BYTES and not _under(path, names_only))
            cur = db.execute(
                "INSERT INTO files(path,name,parent,ext,size,mtime,is_dir,dataless,note,seen,"
                "content_done,ocr_state,src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, name, str(p.parent), ext, 0 if is_dir else st.st_size,
                 st.st_mtime, int(is_dir), dataless, note, scan_id, 0 if wants_content else 2 if kept_out else 1,
                 1 if wants_ocr else 0, "" if is_dir else conditions.read_source(path)))
            text = name_text(path, is_dir, note)
            if local:
                text = f"{local} (app / 應用程式) " + text
            pending.append((cur.lastrowid, KIND_NAME, text))
            if len(pending) >= 512:
                flush()
        flush()
        done = b + len(part)
        show_progress("names", done, len(todo))
        bump()
        log(f"  names {done}/{len(todo)} ({done / (time.time() - t0):.0f}/s)")

    # Files indexed before sources were recorded
    old = db.execute("SELECT id, path FROM files WHERE src IS NULL AND is_dir=0").fetchall()
    for fid, path in old:
        db.execute("UPDATE files SET src=? WHERE id=?", (conditions.read_source(path), fid))
    if old:
        bump()
        log(f"sources read for {len(old)} files")

    # Apps: index a one-line "what it is for" description as the app's text, so a query like
    # "note-taking app" or "take a screenshot" finds it. Covers apps indexed before this existed.
    rows = db.execute("SELECT id, path, name FROM files WHERE ext='.app' AND id NOT IN "
                      "(SELECT file_id FROM chunks WHERE kind=1)").fetchall()
    described = 0
    for fid, path, name in rows:
        if _under(path, names_only):
            continue
        desc = appinfo.describe(path)
        if desc:
            ctx[fid] = embed.readable_name(name)
            pending.append((fid, KIND_CONTENT, desc))
            described += 1
    flush()
    if described:  # apps with nothing to describe come back every run: no reason to reload
        bump()
        log("app descriptions", described)

    # Phase 2: document contents, including leftovers from an interrupted run.
    # At most 3 attempts per document, so one broken PDF can't block every future run.
    rows = db.execute("SELECT id, path, ext, size, name FROM files "
                      "WHERE content_done=0 AND content_tries < 3 AND dataless=0").fetchall()
    rows = [r for r in rows if not _under(r[1], names_only)]  # added there since it was queued
    log("documents to read:", len(rows))
    t1 = time.time()
    batch = 100
    pool = ProcessPoolExecutor(max_workers=workers)
    try:
        for b in range(0, len(rows), batch):
            part = rows[b:b + batch]
            db.executemany("UPDATE files SET content_tries = content_tries + 1 WHERE id=?",
                           [(r[0],) for r in part])
            db.commit()
            contents, pool = _extract_batch(pool, [(path, ext, size) for _, path, ext, size, _ in part],
                                            workers, on_progress=lambda: progress.__setitem__(0, time.time()))
            for fid, path, ext, size, name in part:
                drop_chunks(fid, content_only=True)
                ctx[fid] = embed.readable_name(name)
                for c in contents.get(path, []):
                    pending.append((fid, KIND_CONTENT, c))
                if len(pending) >= 512:
                    flush()
            flush()
            db.executemany("UPDATE files SET content_done=1 WHERE id=?", [(r[0],) for r in part])
            # A PDF without extractable text is most likely a scan: queue it for OCR
            db.executemany("UPDATE files SET ocr_state=1 WHERE id=?",
                           [(fid,) for fid, path, ext, _, _ in part
                            if ext == ".pdf" and not contents.get(path) and _ocr_size_ok(path)])
            done = b + len(part)
            show_progress("content", done, len(rows))
            bump()
            progress[0] = time.time()  # a batch with no extractable text (scanned PDFs) is still progress
            el = time.time() - t1
            log(f"  contents {done}/{len(rows)} ({done / el:.1f}/s, ~{(len(rows) - done) * el / done / 60:.0f} min left)")
    finally:
        _kill_pool(pool)

    db.execute("DELETE FROM meta WHERE k='progress'")
    refresh_usage(db)
    db.commit()
    # Phase 3: OCR of images and scanned PDFs, at most `ocr_minutes` per run
    if not limit:
        run_ocr(db, cfg, ctx, pending, flush, bump, progress, names_only)
    # Phase 4: what photos show, as vectors in a separate image space (optional)
    if not limit and cfg.get("image_search"):
        run_images(db, cfg, bump, progress, names_only)

    removed = 0
    if not limit:
        # Remove entries that vanished, but only under roots scanned this time and never
        # under folders that could not be read (maybe just a temporary permission/cloud error)
        ok_roots = [r for r in roots if r not in failed]
        if failed:
            log(f"{len(failed)} folders could not be read; keeping their entries:", ", ".join(failed[:5]))
        # Entries found again are no longer counted as missing
        db.execute("UPDATE files SET missing_since=NULL WHERE seen=? AND missing_since IS NOT NULL", (scan_id,))
        db.execute("DELETE FROM meta WHERE k='mass_removal'")  # left by 0.1.6 pre-releases
        in_ok, in_failed, scanned = _under_any(ok_roots), _under_any(failed), set(roots)
        under = [(fid, seen) for fid, path, seen in db.execute("SELECT id, path, seen FROM files")
                 if in_ok(path) and not in_failed(path)
                 and path not in scanned]  # a scanned folder is not listed by its own scan
        gone = _confirmed_gone(db, [fid for fid, seen in under if seen != scan_id], len(under), full)
        _delete_files(db, gone)
        log("removed vanished entries:", len(gone))
        removed += len(gone)
        if not quick and not paths:
            removed += _purge_out_of_scope(db, cfg, failed)
    if removed:
        # Phases that changed something bumped the version already; a run that changed nothing
        # leaves it, so the search service does not reload the whole index for nothing
        db.execute("INSERT OR REPLACE INTO meta VALUES('version', ?)", (str(time.time()),))
    db.execute("INSERT OR REPLACE INTO meta VALUES('last_index', ?)", (time.strftime("%Y-%m-%d %H:%M"),))
    if not quick and not limit:
        db.execute("INSERT OR REPLACE INTO meta VALUES('last_full', ?)", (str(time.time()),))
    db.commit()
    nf = db.execute("SELECT count(*) FROM files").fetchone()[0]
    nc = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
    log(f"done: {nf} files/folders, {nc} vectors, {time.time() - t0:.0f}s")
    db.close()


def main():
    # Debugging: `kill -USR1 <pid>` writes every thread's current stack to indexer.log
    import faulthandler
    import signal
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="rebuild from scratch")
    ap.add_argument("--limit", type=int, help="process only the first N entries (testing)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--quick", action="store_true", help="scan only hot_roots (Downloads, Desktop)")
    ap.add_argument("--paths", nargs="+", help="rescan only these folders (from the file watcher)")
    ap.add_argument("--paths-from", help="a file listing folders to rescan, separated by NUL bytes "
                    "(the service uses it: thousands of folders do not fit on a command line)")
    a = ap.parse_args()
    if a.paths_from:
        try:
            a.paths = [p for p in Path(a.paths_from).read_text().split("\0") if p] or None
        except OSError:
            a.paths = None
        if not a.paths:
            a.quick = True
    lock = config.DATA_DIR / "indexer.lock"
    config.ensure_data_dir()
    import fcntl
    fh = open(lock, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another indexer is running; skipping")
        sys.exit(0)
    run(full=a.full, limit=a.limit, workers=a.workers, quick=a.quick, paths=a.paths)


if __name__ == "__main__":
    main()
