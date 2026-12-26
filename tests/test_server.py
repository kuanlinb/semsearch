"""Which requests the local search service answers."""
import sys
from types import SimpleNamespace

import pytest

from semsearch import config, indexer, server

PORT = 8901  # not the one in config.json, which can change while the service runs


def _request(path, **headers):
    h = server.Handler.__new__(server.Handler)
    h.path = path
    h.headers = headers
    h.server = SimpleNamespace(server_port=PORT)
    return h


def test_only_this_mac_and_never_another_site():
    host = f"127.0.0.1:{PORT}"
    assert _request("/search?q=x", Host=host)._trusted()                       # the app, ss
    assert _request("/search?q=x", Host=host, **{"Sec-Fetch-Site": "same-origin"})._trusted()  # the page
    assert not _request("/search?q=x", Host="evil.example:8799")._trusted()    # DNS rebinding
    assert not _request("/search?q=x", Host=host, **{"Sec-Fetch-Site": "cross-site"})._trusted()
    assert not _request("/search?q=x", Host=host, **{"Sec-Fetch-Site": "same-site"})._trusted()  # another local port
    assert not _request("/status", Host=host, Origin="https://evil.example")._trusted()
    assert _request("/", Host=host, **{"Sec-Fetch-Site": "cross-site"})._trusted(), "a link to the page itself is fine"


def test_a_folder_allowed_later_is_indexed_right_away(index_env, monkeypatch):
    """Its warning went away, but its files were missing until the next full scan, up to 6 hours later."""
    for name, value in [("_access", {}), ("_probes", {}), ("_changed_dirs", set()), ("_changed", [0.0]), ("_first_change", [0.0])]:
        monkeypatch.setattr(server, name, value)
    listdir = server.os.listdir

    def denied(path):
        raise PermissionError(1, "Operation not permitted", path)
    monkeypatch.setattr(server.os, "listdir", denied)
    server._check_access()
    monkeypatch.setattr(server.os, "listdir", listdir)
    assert not server._changed_dirs
    server._check_access()
    assert server._changed_dirs == {str(index_env)} and server._changed[0] > 0


def test_every_account_gets_its_own_port(monkeypatch):
    for uid, port in [(501, 8799), (502, 8800), (510, 8808), (0, 8799), (1000, 8799)]:
        monkeypatch.setattr("os.getuid", lambda uid=uid: uid)
        assert config.default_port() == port


class _Stop(BaseException):
    pass


def _watch_rounds(monkeypatch, exit_codes, on_round=lambda **kw: None):
    """Run the service's loop for 100 minutes on a fake clock with an indexer that ends with these exit
    codes at once. Returns [(minutes since the start, folders)] for the runs the file watcher started."""
    clock = SimpleNamespace(now=1e6)
    codes, runs = iter(exit_codes), []

    def sleep(s):
        clock.now += s
        if clock.now > 1e6 + 6000:
            raise _Stop

    def start(quick=False, paths=None):
        if quick:
            return False
        runs.append((round((clock.now - 1e6) / 60), paths))
        server.indexer_proc = SimpleNamespace(poll=lambda code=next(codes, 0): code)
        return True
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(server, "start_indexer", start)
    monkeypatch.setattr(server, "searcher", SimpleNamespace(maybe_reload=on_round))
    monkeypatch.setattr(server, "_check_access", lambda: None)
    monkeypatch.setattr(server, "_lock_held", lambda: False)  # by an earlier test, until it is collected
    monkeypatch.setattr(server, "_last_watch_run", [0.0])
    monkeypatch.setattr(server, "_changed", [clock.now])
    monkeypatch.setattr(server, "_first_change", [clock.now])
    monkeypatch.setattr(server, "_changed_dirs", {"/a/Documents"})
    monkeypatch.setattr(server, "indexer_proc", None)
    with pytest.raises(_Stop):
        server._watch()
    return runs


def test_folders_that_change_later_get_their_own_tries(monkeypatch):
    """/a/New changes before the last try of /a/Documents: it was given up on together with it."""
    def change(**kw):  # called every round
        if server.time.time() == 1e6 + 900:
            server._changed_dirs.add("/a/New")
            server._changed[0] = server._first_change[0] = server.time.time()
    docs, new = "/a/Documents", "/a/New"
    runs = _watch_rounds(monkeypatch, [4] * 99, on_round=change)
    assert [d for _, d in runs] == [[docs], [docs], [docs, new], [new], [new]]
    assert not server._changed_dirs


def test_changed_folders_are_kept_until_a_run_finishes(monkeypatch):
    docs = ["/a/Documents"]
    # stopped by the memory limit (4): tried again later, not every minute
    assert _watch_rounds(monkeypatch, [4, 0]) == [(1, docs), (11, docs)]
    # always stopped: left to the next full scan after three runs
    assert _watch_rounds(monkeypatch, [4] * 99) == [(1, docs), (11, docs), (21, docs)]
    assert not server._changed_dirs
    # config.json is broken: kept for as long as that takes
    runs = _watch_rounds(monkeypatch, [indexer.EXIT_CONFIG] * 5 + [0])
    assert len(runs) == 6 and runs[-1][1] == docs
    # another indexer was faster: right after it
    assert _watch_rounds(monkeypatch, [indexer.EXIT_BUSY, 0])[1][0] <= 3


def test_the_indexer_says_when_it_did_not_run(index_env, monkeypatch):
    import fcntl
    monkeypatch.setattr(sys, "argv", ["indexer", "--workers", "1"])
    with open(config.DATA_DIR / "indexer.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with pytest.raises(SystemExit) as e:
            indexer.main()
    assert e.value.code == indexer.EXIT_BUSY
    (config.DATA_DIR / "config.json").write_text("{")
    with pytest.raises(SystemExit) as e:
        indexer.main()
    assert e.value.code == indexer.EXIT_CONFIG
