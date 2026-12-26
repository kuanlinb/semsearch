import os
import json
import signal
import sqlite3
import sys
import urllib.error
from types import SimpleNamespace
from unicodedata import normalize

import numpy as np
import pytest
from test_explain import _write_pdf

from semsearch import config, embed, indexer
from semsearch.search import Searcher, _scores


def names():
    db = sqlite3.connect(config.DB_PATH)
    out = {r[0] for r in db.execute("SELECT name FROM files")}
    db.close()
    return out


def test_index_and_search(index_env):
    indexer.run(workers=1)
    assert {"kitchen_renovation_plan.md", "bank_statement_2026.txt", "home"} <= names()
    s = Searcher()
    top = s.search("kitchen renovation plan", n=3)["results"]
    assert top[0]["name"] == "kitchen_renovation_plan.md"
    top = s.search("bank statement", n=3)["results"]
    assert top[0]["name"] == "bank_statement_2026.txt"


def test_search_without_pytorch(index_env, monkeypatch):
    """embed_backend "onnx" keeps the vectors in NumPy; results match the PyTorch path."""
    indexer.run(workers=1)
    monkeypatch.setenv("SEMSEARCH_EMBED_BACKEND", "onnx")
    s = Searcher()
    assert isinstance(s.mat, np.ndarray)
    top = s.search("kitchen renovation plan", n=3)["results"]
    assert top[0]["name"] == "kitchen_renovation_plan.md"


def test_blocked_scores_match_matmul():
    mat = np.random.default_rng(0).standard_normal((20000, 16)).astype(np.float16)
    q = mat[123]
    assert np.allclose(_scores(mat, q, block=4096), mat.astype(np.float32) @ q.astype(np.float32), atol=1e-3)


def test_incremental_update_and_deletion(index_env):
    indexer.run(workers=1)
    (index_env / "finance" / "bank_statement_2026.txt").unlink()
    (index_env / "home" / "new_notes.md").write_text("Notes about tiles and paint colors. " * 3)
    indexer.run(workers=1)
    n = names()
    assert "bank_statement_2026.txt" not in n
    assert "new_notes.md" in n


def test_unreadable_folder_keeps_its_entries(index_env):
    indexer.run(workers=1)
    locked = index_env / "home"
    os.chmod(locked, 0)
    try:
        indexer.run(workers=1)
    finally:
        os.chmod(locked, 0o755)
    assert "kitchen_renovation_plan.md" in names()


def test_missing_root_keeps_its_entries(index_env, tmp_path):
    indexer.run(workers=1)
    index_env.rename(tmp_path / "moved")       # e.g. an unmounted drive
    try:
        indexer.run(workers=1)
        assert "bank_statement_2026.txt" in names()
    finally:
        (tmp_path / "moved").rename(index_env)


def test_nested_roots_are_deduplicated():
    assert sorted(indexer._dedupe_roots(["/a/b", "/a", "/a/", "/c"])) == ["/a", "/c"]
    # A scan of ~ leaves ~/Library out, so a cloud drive in there stays a root of its own
    roots = ["/me", "/me/Documents", "/me/Library/CloudStorage/Drive"]
    assert sorted(indexer._dedupe_roots(roots)) == [roots[0], roots[2]]
    assert indexer.change_target(roots[2] + "/new/a.txt", roots) == roots[2] + "/new"


def test_a_scan_of_the_home_folder_keeps_the_cloud_drives_in_it(index_env):
    drive = index_env / "Library" / "CloudStorage" / "Drive"
    drive.mkdir(parents=True)
    (drive / "lease.txt").write_text("Lease for the flat")
    _write_config(extra_roots=[str(drive)])
    indexer.run(workers=1)
    (index_env / "finance" / "bank_statement_2026.txt").unlink()
    indexer.run(workers=1, paths=[str(index_env)])  # a file directly in it changed
    assert "lease.txt" in names() and "bank_statement_2026.txt" not in names()
    # The drive is gone for a while, so it is not in the list of folders to index either
    _write_config()
    drive.rename(index_env.parent / "unmounted")
    indexer.run(workers=1, paths=[str(index_env)])
    indexer.run(workers=1)
    assert "lease.txt" in names()


def test_exclude_substrings_match_full_paths(index_env):
    cfg = config.DATA_DIR / "config.json"
    cfg.write_text(cfg.read_text()[:-1] + ', "exclude_substrings": ["finance/bank"]}')
    indexer.run(workers=1)
    n = names()
    assert "bank_statement_2026.txt" not in n and "kitchen_renovation_plan.md" in n


def test_extra_roots_are_added(tmp_path, monkeypatch):
    (config.DATA_DIR / "config.json").write_text('{"roots": ["/a"], "extra_roots": ["/b/"]}')
    assert config.load()["roots"] == ["/a", "/b"]


def test_only_web_page_asset_folders_are_skipped():
    from semsearch.indexer import skip_dir
    assert skip_dir("Article_files", {"Article.html", "Article_files"})
    assert skip_dir("page.files", {"page.htm", "page.files"})
    assert not skip_dir("tax_files", {"tax_files", "notes.txt"})
    assert not skip_dir("client_files")
    assert skip_dir("node_modules") and skip_dir(".git")


def _mark_stale():
    db = sqlite3.connect(config.DB_PATH)
    assert db.execute("SELECT v FROM meta WHERE k='backend'").fetchone() == ("onnx",)
    db.execute("UPDATE files SET name='stale' WHERE name='kitchen_renovation_plan.md'")
    db.commit()
    db.close()


def test_switching_backend_in_config_rebuilds_the_index(index_env, tmp_path):
    indexer.run(workers=1)
    _mark_stale()
    cfg = json.loads((config.DATA_DIR / "config.json").read_text())
    cfg.update(embed_backend="torch", hot_roots=cfg["roots"], roots=cfg["roots"] + [str(tmp_path / "more")])
    (tmp_path / "more").mkdir()
    (tmp_path / "more" / "lease.txt").write_text("Lease for the flat")
    (config.DATA_DIR / "config.json").write_text(json.dumps(cfg))
    indexer.run(workers=1, quick=True)  # the service's first run; it rebuilds every folder, not only the hot ones
    assert "stale" not in names() and {"kitchen_renovation_plan.md", "lease.txt"} <= names()


def test_search_works_before_the_rebuild_for_another_model(index_env, monkeypatch):
    """The model the index was built with does not run on the new backend: the service never started."""
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)
    db.execute("UPDATE meta SET v='e5' WHERE k='model'")
    db.commit()
    db.close()

    def get_model(name):
        if name == "e5":
            raise ValueError("no ONNX export known for e5")
        embed._name = name
    monkeypatch.setattr(embed, "get_model", get_model)
    assert Searcher().search("bank statement")["results"][0]["name"] == "bank_statement_2026.txt"


def test_different_files_with_the_same_name_and_size_are_both_listed(index_env):
    for client, amount in ("a", 100), ("b", 900), ("copy of b", 900):
        (index_env / client).mkdir()
        (index_env / client / "report.txt").write_text(f"The budget for the year is {amount} dollars")
    indexer.run(workers=1)
    found = [r["copies"] for r in Searcher().search("report", group=False)["results"] if r["name"] == "report.txt"]
    assert sorted(found) == [0, 1]


def test_a_one_off_backend_never_wipes_the_index(index_env, monkeypatch):
    """2026-11-09: a test run with SEMSEARCH_EMBED_BACKEND wiped a real index (days of OCR)."""
    indexer.run(workers=1)
    _mark_stale()
    monkeypatch.setenv("SEMSEARCH_EMBED_BACKEND", "torch")
    indexer.run(workers=1)
    assert "stale" in names(), "the index must be left alone"
    db = sqlite3.connect(config.DB_PATH)
    assert db.execute("SELECT v FROM meta WHERE k='backend'").fetchone() == ("onnx",)


def test_model_download_is_checked(tmp_path, monkeypatch):
    import hashlib

    from semsearch import embed
    src = tmp_path / "src"
    src.mkdir()
    (src / "model.onnx").write_bytes(b"weights")
    monkeypatch.setattr(config, "MODELS_DIR", tmp_path / "models")
    good = hashlib.sha256(b"weights").hexdigest()
    folder = embed._fetch("m", src.as_uri() + "/", {"model.onnx": good})
    assert (folder / "model.onnx").read_bytes() == b"weights"
    with pytest.raises(RuntimeError):
        embed._fetch("bad", src.as_uri() + "/", {"model.onnx": "0" * 64})
    assert not list((tmp_path / "models" / "bad").iterdir())


def test_watched_changes_map_to_folders_to_rescan(tmp_path):
    root = str(tmp_path)
    t = indexer.change_target
    assert t(f"{root}/Notes/a.txt", [root]) == f"{root}/Notes"
    assert t(f"{root}/a.txt", [root]) == root
    assert t(f"{root}/New folder", [root]) == root          # a new folder: its parent finds what it holds
    assert t(f"{root}/Apps/Foo.app/Contents/Info.plist", [root]) == f"{root}/Apps"
    assert t(f"{root}/proj/node_modules/x/index.js", [root]) is None
    assert t(f"{root}/proj/.git/index", [root]) is None
    assert t(f"{root}/Notes/.DS_Store", [root]) is None
    assert t("/elsewhere/a.txt", [root]) is None


def test_rescanning_changed_folders_adds_and_removes_files(index_env):
    indexer.run(workers=1)
    home = index_env / "home"
    (home / "garden_plan.md").write_text("Plant tomatoes and basil along the south fence. " * 3)
    (home / "kitchen_renovation_plan.md").unlink()
    indexer.run(workers=1, paths=[str(home)])
    n = names()
    assert "garden_plan.md" in n and "kitchen_renovation_plan.md" not in n
    assert "home" in n and "bank_statement_2026.txt" in n  # the folder itself and other folders stay


def _write_config(**extra):
    cfg = json.loads((config.DATA_DIR / "config.json").read_text())
    cfg.update(extra)
    (config.DATA_DIR / "config.json").write_text(json.dumps(cfg))


def test_a_string_where_a_list_belongs_is_one_item(index_env):
    """2026-11-10: "exclude_substrings": "secret" excluded every path with an "s" or a "/",
    and the next run deleted the whole index."""
    indexer.run(workers=1)
    _write_config(exclude_substrings="finance/bank")
    indexer.run(workers=1)
    n = names()
    assert "kitchen_renovation_plan.md" in n and "bank_statement_2026.txt" not in n
    _write_config(exclude_substrings=[""], extra_roots=None)  # "" would match every path
    assert config.load()["exclude_substrings"] == []


def test_a_broken_config_never_touches_the_index(index_env):
    indexer.run(workers=1)
    before = names()
    path = config.DATA_DIR / "config.json"
    path.write_text(path.read_text()[:-1] + ', "exclude_substrings": ["home"],}')  # trailing comma
    assert config.load()["config_problems"]
    indexer.run(workers=1)
    assert names() == before
    broken = '{"roots": 5, "model": "fake"}'
    path.write_text(broken)
    assert any('"roots"' in p for p in config.load()["config_problems"])
    indexer.run(workers=1)
    assert names() == before


def test_wrong_types_are_ignored_not_used(tmp_path):
    (config.DATA_DIR / "config.json").write_text(
        '{"roots": "~/Notes", "port": "8800", "conditions": "yes", "max_server_mb": 3000, "reranker": false}')
    cfg = config.load()
    assert cfg["roots"] == [os.path.expanduser("~/Notes")]
    assert cfg["port"] == config.default_port() and cfg["conditions"] is True and cfg["max_server_mb"] == 3000
    assert cfg["reranker"] == "" and len(cfg["config_problems"]) == 2
    # null or an unknown backend must not switch backends (that rebuilds the whole index)
    for bad in ['{"embed_backend": null}', '{"embed_backend": "Torch"}', '{"embed_backend": false}',
                '{"model": null}', '{"roots": null}', '{"port": 8799.5}', '{"conditions": null}']:
        (config.DATA_DIR / "config.json").write_text(bad)
        assert config.load()["config_problems"], bad
    (config.DATA_DIR / "config.json").write_text('{"port": 8800.0, "extra_roots": null, "conditions": 0}')
    cfg = config.load()
    assert not cfg["config_problems"] and cfg["port"] == 8800 and cfg["conditions"] is False


def test_a_scan_that_finds_most_files_gone_waits_for_a_second_one(index_env, monkeypatch):
    many = index_env / "many"
    many.mkdir()
    for i in range(30):
        (many / f"note_{i}.txt").write_text("x")
    monkeypatch.setattr(indexer, "MASS_REMOVAL_MIN", 10)
    indexer.run(workers=1)
    assert "note_7.txt" in names()
    for f in many.iterdir():
        f.unlink()
    indexer.run(workers=1)
    assert "note_7.txt" in names(), "a sudden mass removal is postponed"
    # A quick run of other folders in between neither confirms nor cancels it
    _write_config(hot_roots=[str(index_env / "home")])
    indexer.run(workers=1, quick=True)
    assert "note_7.txt" in names()
    db = sqlite3.connect(config.DB_PATH)
    db.execute("UPDATE files SET missing_since = missing_since - 4000 WHERE missing_since IS NOT NULL")
    db.commit()
    db.close()
    indexer.run(workers=1)
    assert "note_7.txt" not in names(), "an hour later the files are still gone: remove them"


def test_a_glitch_never_removes_what_comes_back(index_env, monkeypatch):
    """Only entries missed by two scans an hour apart go; ones found again are unmarked, and
    an old mark elsewhere does not let a new glitch through (second review, 2026-11-10)."""
    import time as _t
    monkeypatch.setattr(indexer, "MASS_REMOVAL_MIN", 10)
    a, b = index_env / "a", index_env / "b"
    for d, n in ((a, 30), (b, 10)):        # a alone is most of the index
        d.mkdir()
        for i in range(n):
            (d / f"{d.name}_{i}.txt").write_text("x")
    indexer.run(workers=1)
    hidden = index_env.parent / "hidden"
    a.rename(hidden)                       # folder a "disappears" (a glitch)
    indexer.run(workers=1)
    assert "a_3.txt" in names()
    hidden.rename(a)                       # back again
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)
    assert db.execute("SELECT count(*) FROM files WHERE missing_since IS NOT NULL").fetchone()[0] == 0
    db.close()
    a.rename(hidden)
    b.rename(index_env.parent / "hidden_b")
    indexer.run(workers=1)                 # both missing: marked now, nothing removed
    db = sqlite3.connect(config.DB_PATH)
    db.execute("UPDATE files SET missing_since=? WHERE name LIKE 'a_%'", (_t.time() - 4000,))
    db.commit()
    db.close()
    indexer.run(workers=1)
    n = names()
    assert "a_3.txt" not in n, "missed an hour ago and still missing: removed"
    assert "b_3.txt" in n, "missed for the first time just now: kept"


def test_the_data_folder_is_private(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(mode=0o755)
    monkeypatch.setattr(config, "DATA_DIR", data)
    old = os.umask(0o022)
    try:
        config.ensure_data_dir()
        assert data.stat().st_mode & 0o777 == 0o700
        (data / "f").write_text("x")
        assert (data / "f").stat().st_mode & 0o077 == 0
    finally:
        os.umask(old)


def test_datasets_are_folded_but_screenshots_and_named_files_are_not(index_env, monkeypatch):
    """2026-11-10: a Desktop folder with 160 screenshots (and one hand-named image) was skipped
    entirely as a "dataset"."""
    monkeypatch.setattr(config, "DATASET_THRESHOLD", 10)
    frames = index_env / "train" / "frames"
    shots = index_env / "Shots"
    frames.mkdir(parents=True)
    shots.mkdir()
    for i in range(20):
        (frames / f"frame_{i:05d}.png").write_bytes(b"x")
        (shots / f"Screenshot 2026-11-{i % 28 + 1:02d} at 10.{i:02d}.32.png").write_bytes(b"x")
        (shots / f"截圖 2026-11-10 上午10.{i:02d}.32.png").write_bytes(b"x")
    (frames / "cover photo.png").write_bytes(b"x")
    (shots / "boarding pass.png").write_bytes(b"x")
    indexer.run(workers=1)
    n = names()
    assert "frame_00007.png" not in n, "machine-named dataset files are folded into the folder"
    assert "cover photo.png" in n, "a file the user named is indexed even inside a dataset"
    assert "Screenshot 2026-11-08 at 10.07.32.png" in n and "截圖 2026-11-10 上午10.07.32.png" in n
    assert "boarding pass.png" in n


def test_desktop_itself_is_never_folded(index_env, monkeypatch):
    monkeypatch.setattr(config, "DATASET_THRESHOLD", 10)
    for i in range(20):
        (index_env / f"IMG_{i:04d}.jpg").write_bytes(b"x")
    _write_config(hot_roots=[str(index_env)])
    indexer.run(workers=1)
    assert "IMG_0007.jpg" in names()


def test_a_query_of_only_a_type_word_lists_that_type(index_env):
    """2026-11-10: "screenshot", "截圖", "pdf", "folder" alone returned no results."""
    (index_env / "Screenshot 2026-11-10 at 10.15.32.png").write_bytes(b"x")
    (index_env / "holiday.jpg").write_bytes(b"x")
    (index_env / "report.pdf").write_bytes(b"%PDF-1.4")
    indexer.run(workers=1)
    s = Searcher()
    for q, want in [("screenshot", {".png", ".jpg"}), ("截圖", {".png", ".jpg"}), ("pdf", {".pdf"})]:
        got = s.search(q, n=5, group=False)["results"]
        assert got and all(os.path.splitext(r["path"])[1] in want for r in got), q
    assert s.search("screenshot", n=5, group=False)["results"][0]["name"].startswith("Screenshot")
    folders = s.search("folder", n=5, group=False)["results"]
    assert folders and all(r["is_dir"] for r in folders if r.get("path", "").startswith(str(index_env)))


def test_an_interrupted_model_download_resumes(tmp_path, monkeypatch):
    """A dropped connection continues where it stopped instead of starting the 590 MB over."""
    import hashlib
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from semsearch import embed
    body = bytes(range(256)) * 400
    ranges = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            start = int(self.headers.get("Range", "bytes=0-")[6:].rstrip("-") or 0)
            ranges.append(start)
            part = body[start:]
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(part)))
            self.end_headers()
            # the first answer breaks off halfway
            self.wfile.write(part[: len(part) // 2] if len(ranges) == 1 else part)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(config, "MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr("time.sleep", lambda s: None)
    try:
        folder = embed._fetch("m", f"http://127.0.0.1:{srv.server_port}/",
                              {"model.onnx": hashlib.sha256(body).hexdigest()})
    finally:
        srv.shutdown()
    assert (folder / "model.onnx").read_bytes() == body
    assert ranges == [0, len(body) // 2], "the second request asks only for the rest"
    assert not (config.DATA_DIR / embed.DOWNLOAD_STATUS).exists()


def test_latest_ranks_the_newest_version_first_however_old(index_env):
    import time as _t
    for name, age in [("resume_v1.txt", 400), ("resume_v2.txt", 90)]:
        p = index_env / name
        p.write_text("Resume: data science, Python, statistics. " * 3)
        os.utime(p, (_t.time() - age * 86400,) * 2)
    indexer.run(workers=1)
    s = Searcher()
    for q in ["latest resume", "最新的 resume"]:
        got = [r["name"] for r in s.search(q, n=5, group=False)["results"]]
        assert got[0] == "resume_v2.txt", (q, got)  # 90 days old: a 30-day filter would drop it


def test_files_found_by_an_interrupted_run_are_unmarked(index_env, monkeypatch):
    """Third review, 2026-11-10: a run that found the files again but stopped before its cleanup
    (memory limit, crash) left the old mark, so the next glitch removed files that exist."""
    monkeypatch.setattr(indexer, "MASS_REMOVAL_MIN", 10)
    a = index_env / "a"
    a.mkdir()
    for i in range(30):
        (a / f"a_{i}.txt").write_text("x")
    indexer.run(workers=1)
    hidden = index_env.parent / "hidden"
    a.rename(hidden)                       # glitch 1: marked
    indexer.run(workers=1)
    hidden.rename(a)                       # back, but this run dies before its cleanup
    orig = indexer.run_ocr

    def crash(*args, **kw):
        raise MemoryError("stopped in the OCR phase")
    monkeypatch.setattr(indexer, "run_ocr", crash)
    with pytest.raises(MemoryError):
        indexer.run(workers=1)
    monkeypatch.setattr(indexer, "run_ocr", orig)
    db = sqlite3.connect(config.DB_PATH)
    db.execute("UPDATE files SET missing_since = missing_since - 4000 WHERE missing_since IS NOT NULL")
    db.commit()
    db.close()
    a.rename(hidden)                       # glitch 2, an hour after glitch 1
    indexer.run(workers=1)
    assert "a_3.txt" in names(), "found again in between: this is a first miss, keep it"


def _meta(key):
    db = sqlite3.connect(config.DB_PATH)
    row = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    db.close()
    return row[0] if row else None


def test_a_run_that_changes_nothing_does_not_make_the_service_reload(index_env):
    indexer.run(workers=1)
    before = _meta("version")
    indexer.run(workers=1)
    assert _meta("version") == before, "the service reloads the whole index when this changes"
    (index_env / "home" / "new.md").write_text("Something new about the garden. " * 3)
    indexer.run(workers=1)
    assert _meta("version") != before


def test_a_folder_taken_out_of_roots_leaves_the_index_an_hour_later(index_env, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "old_project_notes.md").write_text("Notes about the old project. " * 3)
    _write_config(roots=[str(index_env), str(other)])
    indexer.run(workers=1)
    assert "old_project_notes.md" in names()
    _write_config(roots=[str(index_env)])
    indexer.run(workers=1)
    assert "old_project_notes.md" in names(), "kept for now: the folder may be back soon"
    db = sqlite3.connect(config.DB_PATH)
    db.execute("UPDATE files SET missing_since = missing_since - 4000 WHERE missing_since IS NOT NULL")
    db.commit()
    db.close()
    indexer.run(workers=1)
    n = names()
    assert "old_project_notes.md" not in n and "kitchen_renovation_plan.md" in n


def test_names_only_added_later_drops_the_text(index_env):
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)
    q = "SELECT count(*) FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.kind=1 AND f.name=?"
    assert db.execute(q, ("kitchen_renovation_plan.md",)).fetchone()[0] > 0
    db.close()
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)
    assert db.execute(q, ("kitchen_renovation_plan.md",)).fetchone()[0] == 0
    assert db.execute(q, ("bank_statement_2026.txt",)).fetchone()[0] > 0
    db.close()
    assert "kitchen_renovation_plan.md" in names(), "still found by name"


@pytest.mark.skipif(sys.platform != "darwin", reason="the OCR helper runs under macOS taskpolicy")
def test_ocr_text_only_ever_goes_to_its_own_file(index_env, monkeypatch, tmp_path):
    """A helper answer for another path (a file name with a line break once shifted every
    answer by one) is thrown away instead of being stored as this file's text."""
    helper = tmp_path / "fake-ocr"
    helper.write_text(f"#!{sys.executable}\n"
                      "import json, sys\n"
                      "for line in sys.stdin:\n"
                      "    print(json.dumps({'path': 'some/other/file.png', 'text': 'WRONG FILE TEXT ' * 5}), flush=True)\n")
    helper.chmod(0o755)
    monkeypatch.setattr(indexer, "OCR_BIN", helper)
    (index_env / "scan.png").write_bytes(b"x")
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)
    assert not db.execute("SELECT count(*) FROM chunks WHERE text LIKE '%WRONG FILE%'").fetchone()[0]
    db.close()


def test_decomposed_file_names_match_typed_queries(index_env):
    """macOS often stores names decomposed (NFD); what people type is composed (NFC)."""
    import unicodedata
    for name in ["résumé final.txt", "データ分析.txt", "한글 보고서.txt"]:
        (index_env / unicodedata.normalize("NFD", name)).write_text("x " * 30)
    indexer.run(workers=1)
    s = Searcher()
    for q in ["résumé", "データ", "한글"]:
        got = [unicodedata.normalize("NFC", r["name"]) for r in s.search(q, n=3, group=False)["results"]]
        assert got and q in got[0], (q, got)


def test_changed_folders_come_through_a_file(index_env, monkeypatch, tmp_path):
    """Tens of thousands of changed folders do not fit on a command line."""
    seen = {}
    monkeypatch.setattr(indexer, "run", lambda **kw: seen.update(kw))
    listing = tmp_path / "changed"
    many = [str(index_env / f"dir {i}\nwith newline") for i in range(30000)]
    listing.write_text("\0".join(many))
    monkeypatch.setattr(sys, "argv", ["indexer", "--paths-from", str(listing)])
    indexer.main()
    assert seen["paths"] == many
    listing.write_text("")
    indexer.main()
    assert seen["quick"] is True and not seen["paths"]


def test_an_odd_app_info_plist_does_not_stop_indexing(tmp_path):
    import plistlib
    from semsearch import apps
    for i, info in enumerate([["not", "a", "dict"], {"CFBundleDocumentTypes": [{"CFBundleTypeName": 5}]}]):
        app = tmp_path / f"Odd{i}.app" / "Contents"
        app.mkdir(parents=True)
        (app / "Info.plist").write_bytes(plistlib.dumps(info))
        assert apps.describe(str(app.parent)) == ""


def test_a_query_that_is_a_file_name_puts_that_file_first(index_env):
    """2026-11-10: "履歷" ranked 履歷.txt (too short to have text of its own) below long
    documents that only mention it."""
    (index_env / "履歷.txt").write_text("x")
    (index_env / "求職筆記.md").write_text("履歷 履歷 履歷：投履歷的筆記，履歷要更新。 " * 20)
    (index_env / "budget.txt").write_text("x")
    (index_env / "planning.md").write_text("The budget, the budget review and budget plans. " * 20)
    indexer.run(workers=1)
    s = Searcher()
    for q, want in [("履歷", "履歷.txt"), ("budget", "budget.txt"), ("Budget ", "budget.txt")]:
        got = [r["name"] for r in s.search(q, n=3, group=False)["results"]]
        assert got[0] == want, (q, got)


def test_one_letter_queries_stay_cheap():
    from semsearch.search import _NameIndex
    idx = _NameIndex.__new__(_NameIndex)
    blob = "\n".join(f"a file {i}" for i in range(100000))
    starts = np.cumsum([0] + [len(f"a file {i}") + 1 for i in range(99999)])
    assert len(_NameIndex._find(blob, starts, "a", limit=500)) == 500


def test_a_mistyped_roots_never_empties_the_index(index_env, monkeypatch, tmp_path):
    monkeypatch.setattr(indexer, "MASS_REMOVAL_MIN", 2)
    indexer.run(workers=1)
    before = names()
    _write_config(roots=[])
    assert config.load()["config_problems"]
    _write_config(roots=[str(tmp_path / "Documnets")])        # a typo: most of the index is now "outside"
    for _ in range(2):
        indexer.run(workers=1)
        db = sqlite3.connect(config.DB_PATH)
        db.execute("UPDATE files SET missing_since = missing_since - 4000 WHERE missing_since IS NOT NULL")
        db.commit()
        db.close()
    assert names() == before


def test_under_any_matches_under():
    dirs = ["/a/b", "/c", "/d/e/"]
    for p in ["/a/b", "/a/b/x", "/a/bc", "/c/1/2", "/cc", "/d/e/f", "/d", "/"]:
        assert indexer._under_any(dirs)(p) == indexer._under(p, dirs), p
    assert indexer._under_any(["/"])("/anything")


def test_one_refused_image_does_not_stop_image_search(index_env, monkeypatch):
    import urllib.error
    from semsearch import imagevec
    for name in ["a.png", "b.png", "c.png"]:
        (index_env / name).write_bytes(b"x")
    _write_config(image_search=True)
    monkeypatch.setattr(imagevec, "available", lambda: True)

    def vector(path):
        if path.endswith("a.png"):
            raise urllib.error.HTTPError("u", 500, "cannot decode", {}, None)
        return np.ones(4, np.float32)
    monkeypatch.setattr(imagevec, "image_vector", vector)
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)
    stored = dict(db.execute("SELECT f.name, length(v.vec) FROM image_vecs v JOIN files f ON f.id=v.file_id"))
    db.close()
    assert stored.get("a.png") == 0 and stored.get("b.png") and stored.get("c.png")


def _text_chunks(name):
    db = sqlite3.connect(config.DB_PATH)
    n = db.execute("SELECT count(*) FROM chunks c JOIN files f ON f.id=c.file_id "
                   "WHERE c.kind=1 AND f.name=?", (name,)).fetchone()[0]
    db.close()
    return n


def test_names_only_taken_away_again_reads_the_text_again(index_env):
    indexer.run(workers=1)
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") == 0
    _write_config(names_only_roots=[])
    for _ in range(2):  # the cleanup after one full scan queues it, the next run reads it
        indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") > 0


def test_files_first_seen_under_names_only_are_read_once_it_is_lifted(index_env):
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") == 0
    _write_config(names_only_roots=[])
    for _ in range(2):
        indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") > 0


def test_names_only_also_drops_image_vectors(index_env, monkeypatch):
    from semsearch import imagevec
    (index_env / "home" / "living_room.png").write_bytes(b"x")
    _write_config(image_search=True)
    monkeypatch.setattr(imagevec, "available", lambda: True)
    monkeypatch.setattr(imagevec, "image_vector", lambda path: np.ones(4, np.float32))
    indexer.run(workers=1)
    q = "SELECT count(*) FROM image_vecs v JOIN files f ON f.id=v.file_id WHERE f.name='living_room.png'"
    db = sqlite3.connect(config.DB_PATH)
    assert db.execute(q).fetchone()[0] == 1
    db.close()
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)
    assert db.execute(q).fetchone()[0] == 0, "found by what the photo shows, in a names-only folder"
    db.close()


def test_names_only_cleanup_runs_even_when_removals_are_held_back(index_env, monkeypatch, tmp_path):
    monkeypatch.setattr(indexer, "MASS_REMOVAL_MIN", 1)
    for i in range(6):  # most of the index is outside the new roots
        (index_env / "finance" / f"receipt_{i}.txt").write_text("Receipt for a purchase. " * 3)
    indexer.run(workers=1)
    # A typo in roots holds back removals; the new names-only folder must lose its text anyway
    _write_config(roots=[str(index_env / "home"), str(tmp_path / "Documnets")],
                  names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    assert "bank_statement_2026.txt" in names(), "removals held back"
    assert _text_chunks("kitchen_renovation_plan.md") == 0


def test_latest_alone_lists_the_newest_files(index_env):
    import time as _t
    os.utime(index_env / "finance" / "bank_statement_2026.txt", (_t.time() - 86400,) * 2)
    os.utime(index_env / "home" / "kitchen_renovation_plan.md", (_t.time() - 10 * 86400,) * 2)
    indexer.run(workers=1)
    s = Searcher()
    for q in ["latest files", "最新的檔案", "newest documents"]:
        got = [r["name"] for r in s.search(q, n=5, group=False)["results"]]
        assert got[:2] == ["bank_statement_2026.txt", "kitchen_renovation_plan.md"], (q, got)


def test_names_only_files_from_before_0_1_8_are_read_once_it_is_lifted(index_env):
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)  # how 0.1.7 left them: done, no text, no mark
    db.execute("UPDATE files SET content_done=1 WHERE content_done=2")
    db.commit()
    db.close()
    _write_config(names_only_roots=[])
    indexer.run(workers=1)
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)  # marks them
    _write_config(names_only_roots=[])
    for _ in range(2):
        indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") > 0


def test_apps_under_names_only_get_no_description(index_env, monkeypatch):
    from semsearch import apps as appinfo
    (index_env / "home" / "Notes Helper.app").mkdir()
    monkeypatch.setattr(appinfo, "describe", lambda path: "take notes and keep lists")
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    assert _text_chunks("Notes Helper.app") == 0


def test_latest_files_stay_in_date_order_and_respect_the_type(index_env, monkeypatch):
    import time as _t
    for i, name in enumerate(["new.png", "older.pdf", "oldest.pdf"]):
        p = index_env / name
        p.write_bytes(b"x")
        os.utime(p, (_t.time() - (i + 1) * 3600,) * 2)
    indexer.run(workers=1)
    s = Searcher()
    # a file opened often must not jump the date order of a date list
    monkeypatch.setattr(s, "_usage_boost", lambda fused, q: fused.update(
        {f: v + 100 for f, v in fused.items() if s.names.mtime_of(f) < _t.time() - 2.5 * 3600}))
    got = [r["name"] for r in s.search("latest files", n=10, group=False)["results"]]
    assert got.index("new.png") < got.index("older.pdf") < got.index("oldest.pdf"), got
    got = [r["name"] for r in s.search("latest files", n=10, group=False, kind="pdf")["results"]]
    assert got == ["older.pdf", "oldest.pdf"], got


def test_a_folder_taken_out_of_names_only_under_0_1_7_gets_its_text_back(index_env):
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)  # 0.1.7: no mark, and no one-time recovery yet
    db.execute("UPDATE files SET content_done=1 WHERE content_done=2")
    db.execute("DELETE FROM meta WHERE k='reread_once'")
    db.commit()
    db.close()
    _write_config(names_only_roots=[])
    for _ in range(2):
        indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") > 0


def test_queued_documents_are_not_read_once_their_folder_is_names_only(index_env):
    indexer.run(workers=1)
    db = sqlite3.connect(config.DB_PATH)  # queued, then the folder became names-only
    indexer._delete_chunks(db, [r[0] for r in db.execute("SELECT id FROM chunks WHERE kind=1")])
    db.execute("UPDATE files SET content_done=0 WHERE is_dir=0")
    db.commit()
    db.close()
    _write_config(names_only_roots=[str(index_env / "home")])
    indexer.run(workers=1, quick=True)
    assert _text_chunks("kitchen_renovation_plan.md") == 0


@pytest.mark.parametrize("disk, typed", [("NFD", "NFC"), ("NFC", "NFD")])
def test_folder_settings_match_decomposed_names(index_env, disk, typed):
    """macOS often stores names decomposed (NFD), what people type in config.json is composed (NFC)."""
    folder = index_env / normalize(disk, "privé")
    folder.mkdir()
    (folder / "secret_diary.txt").write_text("Dear diary, nobody may read this. " * 3)
    typed = normalize(typed, str(folder))
    indexer.run(workers=1)
    assert _text_chunks("secret_diary.txt") == 1
    _write_config(names_only_roots=[typed])
    for _ in range(2):
        indexer.run(workers=1)
    assert "secret_diary.txt" in names() and _text_chunks("secret_diary.txt") == 0
    _write_config(names_only_roots=[], exclude_substrings=[typed])
    indexer.run(workers=1)
    assert "secret_diary.txt" not in names() and "kitchen_renovation_plan.md" in names()


def test_watched_changes_under_a_decomposed_root(tmp_path):
    root = normalize("NFC", f"{tmp_path}/Présentations")
    seen = normalize("NFD", root)  # what the watcher reports
    assert indexer.change_target(f"{seen}/2026/a.txt", [root]) == f"{root}/2026"
    assert indexer.change_target(f"{seen}/a.txt", [root]) == root
    assert indexer.change_target(seen, [root]) is None


# ---- documents that cannot be read, and runs that are stopped ----

class _Killed(BaseException):
    """Stands in for the process dying on the spot (out of memory, a crash in native code)."""


def _tries():
    """{name: tries} of the documents that still wait to be read."""
    db = sqlite3.connect(config.DB_PATH)
    out = dict(db.execute("SELECT name, content_tries FROM files WHERE content_done=0 AND is_dir=0"))
    db.close()
    return out


def _sql(*statements):
    db = sqlite3.connect(config.DB_PATH)
    for s in statements:
        db.execute(s)
    db.commit()
    db.close()


def _queue_again():
    """Every document waits to be read, as after an interrupted run; the names are in the index."""
    _sql("DELETE FROM chunks WHERE kind=1", "DELETE FROM chunks_fts WHERE rowid NOT IN (SELECT id FROM chunks)",
         "UPDATE files SET content_done=0, content_tries=0 WHERE is_dir=0")


def _a_day_later():
    _sql("UPDATE meta SET v = v - 90000 WHERE k='given_up_retry'")


def _garden_notes(index_env, n):
    for i in range(n):
        (index_env / "home" / f"note_{i}.md").write_text(f"Note number {i} about the garden. " * 3)


def _run_main(monkeypatch):
    """The exit code of a run started as the app does."""
    monkeypatch.setattr(sys, "argv", ["indexer", "--workers", "1"])
    monkeypatch.setattr(indexer, "_exit_code", [143])
    old = signal.getsignal(signal.SIGTERM)
    try:
        indexer.main()
    except SystemExit as e:
        return e.code
    finally:
        signal.signal(signal.SIGTERM, old)


def _on_commit(monkeypatch, call):
    """call(db) after every commit of the indexer: what is stored when a run is stopped right there."""
    class Connection(sqlite3.Connection):
        def commit(self):
            super().commit()
            if self.execute("SELECT 1 FROM sqlite_master WHERE name='files'").fetchone():
                call(self)
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: real(*a, **{"factory": Connection, **kw}))


def test_quitting_does_not_count_as_a_failed_try(index_env, monkeypatch):
    def quit_app(db):  # right after the try was stored
        if db.execute("SELECT 1 FROM files WHERE content_tries > 0").fetchone():
            os.kill(os.getpid(), signal.SIGTERM)
    with monkeypatch.context() as m:
        _on_commit(m, quit_app)
        for _ in range(3):  # after the first one, documents are read one by one
            assert _run_main(m) == 143
    assert len(_tries()) == 2 and max(_tries().values()) <= 0


class _Crash:
    """Ends the worker process that receives it, and calls `then` in the one that gets it next."""
    def __init__(self, then):
        self.calls = [(os._exit, (1,)), then]

    def __reduce__(self):
        return self.calls.pop(0)


def _crash_the_worker(monkeypatch, then=(os._exit, (1,))):
    """In every batch, so that its documents are read again one by one."""
    real = indexer._extract_batch
    monkeypatch.setattr(indexer, "_extract_batch", lambda pool, jobs, *args, **kw: real(
        pool, [(_Crash(then), *jobs[0][1:]), *jobs], *args, **kw))


def test_quitting_during_a_retry_leaves_no_worker_behind(index_env, monkeypatch):
    """The indexer waited for one that hung, and no other indexer could start."""
    import time
    from concurrent.futures import Future
    from multiprocessing import active_children
    real = Future.result
    _crash_the_worker(monkeypatch, then=(time.sleep, (60,)))
    monkeypatch.setattr(Future, "result", lambda self, timeout=None: sys.exit(143) if timeout else real(self))
    with pytest.raises(SystemExit):
        indexer.run(workers=1)
    for p in active_children():
        p.join(5)
    assert not active_children()


def test_the_memory_limit_ends_a_run_as_quitting_does(index_env, monkeypatch):
    from semsearch import memguard
    limit = {}
    monkeypatch.setattr(memguard, "start", lambda *a, exit=None, **kw: limit.update(exit=exit))
    monkeypatch.setattr(indexer, "_extract_batch", lambda *a, **kw: limit["exit"](4))
    assert _run_main(monkeypatch) == 4
    assert len(_tries()) == 2 and max(_tries().values()) <= 0


def test_the_memory_limit_ends_a_run_that_does_not_react(monkeypatch):
    codes = []
    monkeypatch.setattr(os, "_exit", codes.append)
    monkeypatch.setattr(indexer, "_exit_code", [143])
    old = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        indexer._stop_run(4, grace=0.01)
    finally:
        signal.signal(signal.SIGTERM, old)
    assert codes == [4]


def test_runs_that_stop_at_the_memory_limit_still_get_on(index_env, monkeypatch):
    """After a batch that was too much, documents are read one by one."""
    _garden_notes(index_env, 60)
    (index_env / "home" / "a_big_one.md").write_text("Reading this alone is too much already. " * 3)
    real = indexer._extract_batch

    def extract_batch(pool, jobs, *args, **kw):
        if len(jobs) > 50 or any("a_big_one" in j[0] for j in jobs):
            raise SystemExit(4)
        return real(pool, jobs, *args, **kw)
    monkeypatch.setattr(indexer, "_extract_batch", extract_batch)
    for _ in range(4):
        with pytest.raises(SystemExit):
            indexer.run(workers=1)
    indexer.run(workers=1)
    assert _tries() == {"a_big_one.md": 3} and _text_chunks("note_59.md") == 1


def test_a_document_that_kills_the_indexer_is_left_out_alone(index_env, monkeypatch):
    (index_env / "home" / "a_bomb.md").write_text("Reading this ends the process. " * 3)
    real = indexer._extract_batch

    def extract_batch(pool, jobs, *args, **kw):
        if any("a_bomb" in j[0] for j in jobs):
            raise _Killed
        return real(pool, jobs, *args, **kw)
    monkeypatch.setattr(indexer, "_extract_batch", extract_batch)
    for _ in range(3):
        with pytest.raises(_Killed):
            indexer.run(workers=1)
    indexer.run(workers=1)
    assert _tries() == {"a_bomb.md": 3}
    assert _text_chunks("kitchen_renovation_plan.md") and _text_chunks("bank_statement_2026.txt")


def test_new_text_and_a_new_version_are_stored_together(index_env, monkeypatch):
    """A run stopped between the two left the search service with the old text."""
    seen = []
    _on_commit(monkeypatch, lambda db: seen.append((
        db.execute("SELECT count(*), max(id) FROM chunks").fetchone(),
        db.execute("SELECT v FROM meta WHERE k='version'").fetchone())))
    indexer.run(workers=1)
    assert len({chunks for chunks, _ in seen}) == 3  # none, names, text
    for (before, old), (after, new) in zip(seen, seen[1:]):
        assert before == after or old != new


def _http_error(code):
    return urllib.error.HTTPError("http://127.0.0.1:9940/v1/embeddings", code, "no", {}, None)


def _failing_model(monkeypatch, fails, error, stays_down=False):
    """A model that raises error for texts that fail; with stays_down for all others after that too,
    until the returned list is cleared. The list has the texts of the calls that failed."""
    from semsearch import embed
    real, failed = embed.encode, []

    def encode(texts, *args, **kw):
        if stays_down and failed or fails(texts):
            failed.append(texts)
            raise error
        return real(texts, *args, **kw)
    monkeypatch.setattr(embed, "encode", encode)
    return failed


def _poison(texts):
    return any("POISON" in t for t in texts)


def test_a_broken_model_is_not_blamed_on_the_documents(index_env, monkeypatch):
    indexer.run(workers=1)
    _queue_again()
    with monkeypatch.context() as m:
        _failing_model(m, lambda texts: True, ConnectionError("llama-server stopped"))
        for _ in range(4):
            with pytest.raises(ConnectionError):
                indexer.run(workers=1)
    assert set(_tries().values()) == {0}
    indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") == 1 and not _tries()


@pytest.mark.parametrize("error", [_http_error(400), _http_error(500), ValueError("bad input")])
def test_refused_documents_do_not_keep_the_others_waiting(index_env, monkeypatch, error):
    """Five in a row ended every run."""
    for i in range(6):
        (index_env / "home" / f"odd_{i}.md").write_text(f"POISON number {i} for the model. " * 3)
    _failing_model(monkeypatch, _poison, error)
    indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") and _text_chunks("bank_statement_2026.txt")
    assert _tries() == {f"odd_{i}.md": 1 for i in range(6)} and _meta("last_full")


def test_a_document_that_breaks_the_model_server_does_not_block_the_others(index_env, monkeypatch):
    (index_env / "home" / "a_bomb.md").write_text("POISON for the model. " * 3)
    down = _failing_model(monkeypatch, _poison, ConnectionResetError("llama-server crashed"), stays_down=True)
    for _ in range(3):
        with pytest.raises(ConnectionResetError):
            indexer.run(workers=1)
        down.clear()  # started again
    indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") and _text_chunks("bank_statement_2026.txt")
    assert _tries() == {"a_bomb.md": 3}


def test_a_batch_that_is_too_much_for_the_model_is_read_one_by_one(index_env, monkeypatch):
    """Every run began with the same documents again and got nowhere."""
    _garden_notes(index_env, 40)
    indexer.run(workers=1)
    _queue_again()
    down = _failing_model(monkeypatch, lambda texts: len(texts) > 32, _http_error(503), stays_down=True)
    with pytest.raises(urllib.error.HTTPError):
        indexer.run(workers=1)
    assert len(_tries()) == 42 and max(_tries().values()) <= 0
    down.clear()
    indexer.run(workers=1)
    assert not _tries() and _text_chunks("note_39.md") == 1


@pytest.mark.parametrize("error, stays_down", [(_http_error(503), False), (RuntimeError("Failed to allocate memory"), True)])
def test_a_document_the_model_is_never_ready_for(index_env, monkeypatch, error, stays_down):
    """Hardly its fault, so it gets more tries than others, but not one in every run for good."""
    (index_env / "home" / "big.md").write_text("POISON for the model. " * 3)
    indexer.run(workers=1)
    _garden_notes(index_env, 3)  # after big.md in the index
    indexer.run(workers=1)
    _queue_again()
    failed = _failing_model(monkeypatch, _poison, error, stays_down)

    def run():
        failed.clear()
        try:
            indexer.run(workers=1)
        except type(error):
            assert stays_down
    for _ in range(3):
        run()
    assert _tries().keys() == {"big.md"} and _tries()["big.md"] <= 1, "one bad hour does not leave it out"
    for _ in range(13):
        run()
    assert not failed and _tries() == {"big.md": 3}


def _read_in_this_process(monkeypatch):
    """So that a test can make reading fail."""
    monkeypatch.setattr(os, "nice", lambda n: None)
    monkeypatch.setattr(indexer, "_extract_batch",
                        lambda pool, jobs, *args, **kw: (dict(map(indexer._extract_job, jobs)), pool))


def test_a_file_that_cannot_be_read_is_tried_three_times_and_then_once_a_day(index_env, monkeypatch):
    from semsearch import extract
    real, locked = extract._read_text, True

    def read_text(path, **kw):
        if locked and path.name == "bank_statement_2026.txt":
            raise PermissionError(1, "Operation not permitted")
        return real(path, **kw)
    _read_in_this_process(monkeypatch)
    monkeypatch.setattr(extract, "_read_text", read_text)
    for _ in range(4):
        indexer.run(workers=1)
    assert _tries() == {"bank_statement_2026.txt": 3} and _text_chunks("kitchen_renovation_plan.md") == 1
    _a_day_later()
    indexer.run(workers=1)
    locked = False
    indexer.run(workers=1)
    assert _tries() == {"bank_statement_2026.txt": 3}
    _a_day_later()
    indexer.run(workers=1)
    assert _text_chunks("bank_statement_2026.txt") == 1 and not _tries()


def test_missing_vectors_never_cost_a_passage(index_env, monkeypatch):
    from semsearch import embed
    (index_env / "home" / "long.md").write_text(
        "\n".join(f"Paragraph {i} about the garden and the old shed." for i in range(16)))
    indexer.run(workers=1)
    _sql("UPDATE files SET content_done=0 WHERE name='long.md'", "UPDATE chunks SET text='before: ' || text WHERE kind=1")
    real = embed.encode
    with monkeypatch.context() as m:
        m.setattr(embed, "encode", lambda texts, *a, **kw: real(texts, *a, **kw)[:1])
        indexer.run(workers=1)
    assert _tries() == {"long.md": 1} and _text("long.md").count("before: ") == 2, "what it had stays"
    indexer.run(workers=1)
    assert _text_chunks("long.md") == 2


def test_an_incomplete_answer_from_llama_server_is_an_error(monkeypatch):
    from semsearch import imagevec
    answer = [{"index": 0, "embedding": [1, 0]}, {"index": 1, "embedding": [0, 1]}]
    monkeypatch.setattr(imagevec, "_post", lambda *a, **kw: {"data": answer})
    assert imagevec.embed_texts(["a", "b"]).shape == (2, 2)
    with pytest.raises(ValueError):
        imagevec.embed_texts(["a", "b", "c"])


# ---- the first run after an upgrade ----

def _as_before_the_upgrade(*statements):
    _sql(*statements, "DELETE FROM chunks_fts WHERE rowid NOT IN (SELECT id FROM chunks)",
         "DELETE FROM meta WHERE k IN ('reread_once', 'names_only_marks')")


def _stored(name, text):
    """SQL that makes this the text of a file without any."""
    return f"INSERT INTO chunks(file_id, kind, text, vec) SELECT id, 1, '{text}', x'00' FROM files WHERE name='{name}'"


def _text(name):
    db = sqlite3.connect(config.DB_PATH)
    rows = db.execute("SELECT c.text FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.kind=1 AND f.name=? "
                      "ORDER BY c.id", (name,)).fetchall()
    db.close()
    return "\n".join(r[0] for r in rows)


def _record_reads(monkeypatch):
    """The names of the documents that are read from now on."""
    read, real = [], indexer._extract_batch
    monkeypatch.setattr(indexer, "_extract_batch", lambda pool, jobs, *a, **kw: read.extend(
        os.path.basename(j[0]) for j in jobs) or real(pool, jobs, *a, **kw))
    return read


def test_files_read_wrongly_before_an_upgrade_are_read_again_once(index_env, monkeypatch):
    """Only the ones whose text changes are embedded again."""
    import docx

    from semsearch import embed
    home = index_env / "home"
    (home / "short.txt").write_text("B2")
    (home / "empty.txt").write_text("")
    (home / "given_up.txt").write_text("Read by no run so far, as three were interrupted.")
    _write_pdf(home / "seat.pdf", ["AB1234"])
    d = docx.Document()
    d.add_paragraph("The whole text of the form")
    d.save(str(home / "form.docx"))
    indexer.run(workers=1)
    _as_before_the_upgrade(
        "UPDATE chunks SET text='garbled' WHERE kind=1 AND file_id IN "
        "(SELECT id FROM files WHERE name IN ('bank_statement_2026.txt', 'form.docx'))",
        "DELETE FROM chunks WHERE kind=1 AND file_id IN "
        "(SELECT id FROM files WHERE name IN ('short.txt', 'given_up.txt', 'seat.pdf'))",
        "UPDATE files SET content_done=0, content_tries=3 WHERE name='given_up.txt'")
    read, embedded, real = _record_reads(monkeypatch), [], embed.encode
    monkeypatch.setattr(embed, "encode", lambda texts, *a, **kw: embedded.extend(texts) or real(texts, *a, **kw))
    for _ in range(2):
        indexer.run(workers=1)
    assert sorted(read) == ["bank_statement_2026.txt", "empty.txt", "form.docx", "given_up.txt",
                            "kitchen_renovation_plan.md", "seat.pdf", "short.txt"]
    assert len([t for t in embedded if t != "hello"]) == 5, embedded  # "hello": is the model working?
    assert _text("short.txt") == "B2" and _text("seat.pdf") == "AB1234" and not _tries()
    assert "Monthly bank" in _text("bank_statement_2026.txt") and "whole text" in _text("form.docx")


def test_reading_a_file_again_never_loses_its_text(index_env, monkeypatch):
    indexer.run(workers=1)
    _as_before_the_upgrade()
    monkeypatch.setattr(indexer, "_extract_batch", lambda pool, jobs, *a, **kw: ({}, pool))
    indexer.run(workers=1)
    assert _text_chunks("kitchen_renovation_plan.md") == 1
    assert _tries() == {"kitchen_renovation_plan.md": 1, "bank_statement_2026.txt": 1}, "tried again later"


def test_the_upgrade_drops_slide_labels_but_no_text(index_env):
    """Both decks are read as empty now."""
    from pptx import Presentation
    prs = Presentation()
    for _ in range(2):
        prs.slides.add_slide(prs.slide_layouts[6])
    for name in ("pictures.pptx", "lesson.pptx"):
        prs.save(str(index_env / "home" / name))
    indexer.run(workers=1)
    _as_before_the_upgrade(_stored("pictures.pptx", "[slide 1] \n[slide 2]"), _stored("lesson.pptx", "[slide 1] French accents"))
    indexer.run(workers=1)
    assert _text("pictures.pptx") == "" and _text("lesson.pptx") == "[slide 1] French accents"


# ---- scanned PDFs: the text layer and OCR ----

CONTRACT = "Insurance contract between the owner of the house and the company\nEverything is covered"
MANIFEST = "Warehouse shipment manifest\n" + "\n".join(f"Parcel {n}" for n in range(18041321, 18041381))
INVOICES = [f"Invoice {n} paid" for n in range(31187, 31247)]  # ten on each of six pages


def _ocr_helper(monkeypatch, folder, text):
    """An OCR helper that reads this text in every file, also where there is no macOS taskpolicy."""
    helper = folder / "fake-ocr"
    helper.write_text(f"#!{sys.executable}\nimport json, sys\nfor line in sys.stdin:\n"
                      f"    print(json.dumps({{'path': line.rstrip('\\n'), 'text': {text!r}}}), flush=True)\n")
    (folder / "taskpolicy").write_text('#!/bin/sh\nshift\nexec "$@"\n')
    for f in (helper, folder / "taskpolicy"):
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")
    monkeypatch.setattr(indexer, "OCR_BIN", helper)


def _scan_before_the_upgrade(index_env, monkeypatch, *statements, text_layer):
    """scan.pdf had no text, so it waits for OCR; read again, its text layer says this."""
    from semsearch import extract
    (index_env / "home" / "scan.pdf").write_bytes(b"%PDF-1.4 a scan")
    _read_in_this_process(monkeypatch)
    monkeypatch.setitem(extract.HANDLERS, ".pdf", lambda path: "")
    indexer.run(workers=1)
    _as_before_the_upgrade(*statements)
    monkeypatch.setitem(extract.HANDLERS, ".pdf", lambda path: text_layer)


def test_a_broken_pdf_goes_to_ocr_after_the_last_try(index_env):
    (index_env / "home" / "broken.pdf").write_bytes(b"%PDF-1.4 not really a pdf")
    for state in (0, 0, 1):
        indexer.run(workers=1)
        db = sqlite3.connect(config.DB_PATH)
        assert db.execute("SELECT ocr_state FROM files WHERE name='broken.pdf'").fetchone()[0] == state
        db.close()


@pytest.mark.parametrize("ocr_first", [False, True])
@pytest.mark.parametrize("own, ocr, kept", [
    ("Warehouse shipment manifest", MANIFEST, "Parcel 18041373"),
    ("\n".join(INVOICES), "\n".join(INVOICES[:50]), "Invoice 31246"),
    ("\n".join(["AB1234"] * 4), CONTRACT, "Everything is covered"),
    ("Rental agreement, signed copy", "Rental agreement, signed c0py\n" + CONTRACT, "signed copy")],
    ids=["list of numbers", "sixth page", "stamps", "typed cover"])
def test_neither_ocr_nor_the_text_of_a_pdf_replaces_the_other(index_env, monkeypatch, tmp_path, own, ocr, kept, ocr_first):
    """A PDF that could not be read for a while: its own text and OCR come in either order."""
    done = ["UPDATE files SET ocr_state=2, content_done=0 WHERE name='scan.pdf'", _stored("scan.pdf", ocr)]
    _scan_before_the_upgrade(index_env, monkeypatch, *(done if ocr_first else []), text_layer=own)
    _ocr_helper(monkeypatch, tmp_path, ocr)
    for _ in range(2):
        indexer.run(workers=1)
        assert kept in _text("scan.pdf") and _text("scan.pdf").count("Everything is covered") <= 1


# ---- excluded files that are still in the index, and files that moved ----

def test_the_indexer_never_reads_excluded_files_still_in_the_index(index_env, monkeypatch):
    from semsearch import conditions, imagevec
    folder = index_env / "locked"
    folder.mkdir()
    for i in range(12):
        (folder / f"secret_{i}.txt").write_text("B2")
    (folder / "photo.png").write_bytes(b"x")
    indexer.run(workers=1)
    _as_before_the_upgrade("DELETE FROM chunks WHERE kind=1", "UPDATE files SET src=NULL")
    monkeypatch.setattr(indexer, "MASS_REMOVAL_MIN", 5)  # so many that they are not removed at once
    _write_config(exclude_substrings=["/locked"], image_search=True)
    read, opened = _record_reads(monkeypatch), []
    monkeypatch.setattr(conditions, "read_source", lambda path: opened.append(path) or "")
    monkeypatch.setattr(imagevec, "available", lambda: True)
    monkeypatch.setattr(imagevec, "image_vector", lambda path: opened.append(path) or np.ones(4, np.float32))
    indexer.run(workers=1)
    assert "secret_3.txt" in names(), "kept until a later scan agrees"
    assert sorted(read) == ["bank_statement_2026.txt", "kitchen_renovation_plan.md"]
    assert opened and not [p for p in opened if "locked" in p]
    _write_config(roots=[str(index_env / "home")])
    _as_before_the_upgrade()
    read.clear()
    indexer.run(workers=1)
    assert read == ["kitchen_renovation_plan.md"], "nor those of a folder taken out of roots"


def test_a_search_does_not_open_excluded_files(index_env, monkeypatch):
    from semsearch import search
    (index_env / "locked").mkdir()
    _write_pdf(index_env / "locked" / "divorce.pdf", ["Divorce settlement draft zebra"])
    _write_pdf(index_env / "home" / "zoo.pdf", ["The zebra at the zoo sleeps all day"])
    indexer.run(workers=1)
    opened = []
    monkeypatch.setattr(search, "_pdf_page", lambda path, *a: opened.append(os.path.basename(path)))
    s = Searcher()

    def found():
        opened.clear()
        return {r["name"] for r in s.search("zebra", group=False)["results"]} & {"zoo.pdf", "divorce.pdf"}
    assert found() == {"zoo.pdf", "divorce.pdf"} == set(opened)
    _write_config(exclude_substrings=["/locked"])
    assert found() == {"zoo.pdf"} == set(opened)
    _write_config(names_only_roots=[str(index_env / "home")])
    assert "zoo.pdf" in found() and "zoo.pdf" not in opened
    _write_config(exclude_substrings=[], names_only_roots=[])
    assert found() == {"zoo.pdf", "divorce.pdf"}, "allowed again"


def test_excluded_files_do_not_crowd_the_others_out(index_env, monkeypatch):
    """They are newer, or match better, than the only one that is allowed."""
    import time

    from semsearch import imagevec
    folder, now = index_env / "locked", time.time()
    folder.mkdir()
    for i in range(501):
        (folder / f"letter_{i}.pdf").write_bytes(b"x")
    for i in range(210):
        (folder / f"zoo_{i}.txt").write_text("zebra zebra zebra zebra")
    (index_env / "home" / "allowed.pdf").write_bytes(b"x")
    (index_env / "home" / "trip.md").write_text("We saw a lion, an elephant and in the end one zebra. " + "It rained. " * 30)
    for name, days in (("home/allowed.pdf", 3), ("home/trip.md", 60), ("home/kitchen_renovation_plan.md", 60),
                       ("finance/bank_statement_2026.txt", 60), ("home", 60), ("finance", 60)):
        os.utime(index_env / name, (now - days * 86400,) * 2)
    indexer.run(workers=1)
    s = Searcher()
    _write_config(exclude_substrings=["/locked"])

    def search(query):
        out = s.search(query, n=100, group=False)
        return [r["name"] for r in out["results"]], out.get("conditions")
    assert search("pdf")[0] == ["allowed.pdf"]
    found, cond = search("the past 7 days")
    assert found == ["allowed.pdf"] and cond["matched"] == 1
    db = s._db()
    fid = {name: f for f, name in db.execute("SELECT id, name FROM files")}
    fetched = []
    db.row_factory = lambda cursor, row: fetched.append(row) or row
    assert s._keyword(db, "zebra")[fid["trip.md"]][1]
    assert len(fetched) == 1, "the excluded ones are not even loaded"
    db.close()
    # the two optional lists: the excluded ones are closer to every query
    s.img_ids = s.g_fids = np.array([fid["allowed.pdf"], *(f for name, f in fid.items() if name.startswith("letter"))])
    s.img_mat = s.g_mat = np.array([[.5, 0]] + [[1, 0]] * 501, np.float32)
    monkeypatch.setattr(imagevec, "query_vector", lambda q: np.array([1, 0], np.float32))
    assert [f for f, _ in s._image_scores("a letter")] == [fid["allowed.pdf"]] == s._gemma_list("a letter", [])


def test_an_app_comes_back_when_its_folder_is_no_longer_excluded(index_env):
    for app in ("tools/Beacon.app", "Paper.app"):
        (index_env / app).mkdir(parents=True)
    indexer.run(workers=1)
    _write_config(exclude_substrings=["/tools"])
    s = Searcher()

    def apps():
        return {r["name"] for r in s.search("Beacon app", group=False)["results"] if r["ext"] == ".app"}
    assert apps() == {"Paper.app"}
    _write_config(exclude_substrings=[])
    assert apps() == {"Beacon.app", "Paper.app"}


def test_a_file_moved_back_to_the_cloud_keeps_its_text(index_env, monkeypatch):
    indexer.run(workers=1)
    text = "SELECT count(*) FROM chunks WHERE kind=1"
    db = indexer.connect()
    before = db.execute(text).fetchone()[0]

    def evicted(*a, walk=indexer.walk):
        for path, st, is_dir, note in walk(*a):
            yield path, SimpleNamespace(st_size=st.st_size, st_mtime=st.st_mtime, st_flags=config.SF_DATALESS), is_dir, note
    monkeypatch.setattr(indexer, "walk", evicted)
    indexer.run(workers=1)
    assert db.execute(text).fetchone()[0] == before > 0
    assert not db.execute("SELECT 1 FROM files WHERE is_dir=0 AND dataless=0").fetchone()
    db.close()


def test_typing_does_not_open_pdfs(index_env, monkeypatch):
    from semsearch import search
    for name in ("a", "b", "c", "d", "e"):
        _write_pdf(index_env / "home" / f"zoo_{name}.pdf", ["The zebra at the zoo sleeps all day"])
    indexer.run(workers=1)
    opened = []
    monkeypatch.setattr(search, "_pdf_page", lambda path, *a: opened.append(path))
    s = Searcher()
    s.search("zebra", rerank=False)
    assert not opened
    rows = s.search("zebra")["results"]
    assert opened and set(opened) <= {r["path"] for r in rows}, "nor those folded under another file"


def test_an_ordinary_app_word_does_not_hide_the_documents(index_env):
    (index_env / "Paper.app").mkdir()
    (index_env / "home" / "banking_app_login.md").write_text("Login screen of the banking app")
    indexer.run(workers=1)
    found = [r["name"] for r in Searcher().search("mobile banking app login", group=False)["results"]]
    assert found[0] == "banking_app_login.md" and "Paper.app" in found


@pytest.mark.parametrize("query", ["58210377", "58210377?", "確認號碼 58210377", "booking 18600", "NT$18,600", "雅玲",
                                   "「雅玲」", "（雅玲）", "雅玲 58210377", "T恤"])
def test_words_and_codes_are_found_in_the_text(index_env, query):
    (index_env / "home" / "hotel.md").write_text("Booking no. 58210377, NT$18,600, for 雅玲 and family, T恤 included.")
    indexer.run(workers=1)
    s = Searcher()
    db = s._db()
    found = [db.execute("SELECT name FROM files WHERE id=?", (f,)).fetchone()[0] for f in s._keyword(db, query)]
    db.close()
    assert found == ["hotel.md"]


def test_other_words_do_not_hide_or_add_files(index_env):
    for i in range(6):
        (index_env / "home" / f"plan_{i}.md").write_text(f"Plan {i} for the garden in 2026")
    (index_env / "home" / "a.md").write_text("今年的預算表是公司的機密文件")
    (index_env / "home" / "b.md").write_text("這份預算表請寄回給我的公司")  # nothing after the word: not in the index
    indexer.run(workers=1)
    s = Searcher()
    db = s._db()
    assert len(s._keyword(db, "公司 預算表")) == 2
    assert len(s._keyword(db, "2026 travel insurance")) == 1, "a year is no code; the one has it in its name"
    assert not s._keyword(db, "9" * 5000)
    db.close()


def test_a_whole_file_name_or_folder_name_is_found_but_not_the_home_path(index_env, monkeypatch):
    monkeypatch.setattr(config, "HOME", index_env)
    (index_env / "home" / "report").write_text("x")
    (index_env / "home" / "report.txt").write_text("x")
    indexer.run(workers=1)
    s = Searcher()
    assert len(s.names.exact_names("report.txt")) == 1 and len(s.names.exact_names("report")) == 2
    assert s.names.match(["finance"]) and not s.names.match([index_env.name.lower()])


def test_the_reranker_reads_only_the_files_own_text(index_env, monkeypatch):
    """The number of a passage that is gone goes to the next new one, maybe of an excluded file."""
    indexer.run(workers=1)
    s = Searcher()
    _sql("DELETE FROM chunks WHERE kind=1 AND file_id=(SELECT id FROM files WHERE name='bank_statement_2026.txt')",
         "UPDATE chunks SET file_id=(SELECT id FROM files WHERE name='bank_statement_2026.txt'), "
         "text='The secret of another file' WHERE kind=1")
    _write_config(exclude_substrings=["/finance"])
    read = []
    s.remote = "http://127.0.0.1:1"
    monkeypatch.setattr(s, "_remote_scores", lambda q, texts: read.extend(texts) or [0.0] * len(texts))
    s.search("kitchen renovation plan")
    assert read and not [t for t in read if "secret" in t]


def _move_away(root, name):
    """root/old moves under an excluded folder, with a link left in its place, and changes there."""
    (root / "locked").mkdir()
    (root / "old").rename(root / "locked" / "old")
    (root / "old").symlink_to(root / "locked" / "old")
    (root / "locked" / "old" / name).write_text("The secret written after the move. " * 3)


def test_nothing_is_read_through_a_symlink(index_env, monkeypatch, tmp_path):
    from semsearch import conditions
    (index_env / "old").mkdir()
    (index_env / "old" / "notes.txt").write_text("Plain notes from before the move. " * 3)
    indexer.run(workers=1)
    _move_away(index_env, "notes.txt")
    _write_config(exclude_substrings=["/locked"])
    _as_before_the_upgrade("UPDATE files SET src=NULL")
    read, sources = _record_reads(monkeypatch), []
    monkeypatch.setattr(conditions, "read_source", lambda path: sources.append(path) or "")
    indexer.run(workers=1, quick=True)  # there are no hot_roots: this scan does not come across the link
    indexer.run(workers=1, paths=[str(index_env / "old")])
    assert "Plain notes" in _text("notes.txt")
    assert sorted(read) == ["bank_statement_2026.txt", "kitchen_renovation_plan.md"]
    assert not [p for p in sources if "/old/" in p]
    link = tmp_path / "link"  # the folder to index may itself be a link
    link.symlink_to(index_env / "home")
    _write_config(roots=[str(link)])
    assert indexer._readable(config.load())(str(link / "kitchen_renovation_plan.md"))


def test_a_queued_document_that_moves_during_a_run_is_not_read_through_a_link(index_env, monkeypatch):
    _write_config(exclude_substrings=["/locked"])
    indexer.run(workers=1)
    (index_env / "old").mkdir()
    (index_env / "old" / "last.txt").write_text("Plain notes from before the move. " * 3)
    indexer.run(workers=1)
    _queue_again()
    _sql("UPDATE files SET content_tries=-1 WHERE is_dir=0")  # read one by one
    real, read = indexer._extract_batch, []

    def extract_batch(pool, jobs, *args, **kw):
        if not read:
            _move_away(index_env, "last.txt")
        read.extend(os.path.basename(j[0]) for j in jobs)
        return real(pool, jobs, *args, **kw)
    monkeypatch.setattr(indexer, "_extract_batch", extract_batch)
    indexer.run(workers=1, quick=True)
    assert len(read) == 2 and _tries().keys() == {"last.txt"}


def test_a_document_that_moves_before_it_is_retried_is_not_read_through_a_link(index_env, monkeypatch):
    """A worker crashed or hung: the rest of the batch is read again one by one, maybe minutes later."""
    _write_config(exclude_substrings=["/locked"])
    (index_env / "old").mkdir()
    (index_env / "old" / "last.txt").write_text("Plain notes from before the move. " * 3)
    indexer.run(workers=1)
    _queue_again()
    kill_pool = indexer._kill_pool

    def move_and_kill(pool):
        if not (index_env / "locked").exists():
            _move_away(index_env, "last.txt")
        kill_pool(pool)
    _crash_the_worker(monkeypatch)
    monkeypatch.setattr(indexer, "_kill_pool", move_and_kill)
    indexer.run(workers=1, quick=True)
    assert _text("last.txt") == "" and _tries().keys() == {"last.txt"}


@pytest.mark.parametrize("step", ["ocr", "images"])
def test_a_queued_image_that_moves_during_a_run_is_not_read_through_a_link(index_env, monkeypatch, tmp_path, step):
    from semsearch import imagevec
    (index_env / "old").mkdir()
    for path, mtime in (("home/first.png", 2e9), ("old/last.png", 1e9)):  # OCR reads the newest first
        (index_env / path).write_bytes(b"x")
        os.utime(index_env / path, (mtime, mtime))
        indexer.run(workers=1)  # neither OCR nor the image model is there yet
    read, real = [], json.loads

    def moved(path):
        if not read:
            _move_away(index_env, "last.png")
        read.append(os.path.basename(path))

    def answer(s):
        if '"path"' in s:  # from the OCR helper
            moved(real(s)["path"])
        return real(s)
    _write_config(exclude_substrings=["/locked"], image_search=step == "images")
    if step == "ocr":
        _ocr_helper(monkeypatch, tmp_path, CONTRACT)
        monkeypatch.setattr(indexer.json, "loads", answer)
    monkeypatch.setattr(imagevec, "available", lambda: True)
    monkeypatch.setattr(imagevec, "image_vector", lambda path: moved(path) or np.ones(4, np.float32))
    indexer.run(workers=1, quick=True)
    assert read == ["first.png"]
