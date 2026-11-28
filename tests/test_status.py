import pytest
from fastgit import Git
import fastws.core as core

def _git(p, branch="main"):
    p.mkdir(parents=True, exist_ok=True)
    g = Git(p, raise_exc=True)
    g.init(b=branch)
    g.config("user.email", "test@example.com")
    g.config("user.name", "Test")
    return g

@pytest.mark.asyncio
async def test_ws_status_stat_summary_root_unborn_and_upstream(tmp_path, capsys):
    ws = tmp_path / "ws"
    gw = _git(ws)
    (ws / "repos.txt").write_text("o/big\no/unborn\no/binonly\no/feat\no/clean\n")
    gw.add("repos.txt")
    gw.commit(m="ws init")
    (ws / "notes.txt").write_text("root1\nroot2\n")

    # big: tracked edit + rename + untracked text and binary
    gb = _git(ws / "big")
    (ws / "big/a.txt").write_text("1\n2\n3\n")
    (ws / "big/old.txt").write_text("stay\n")
    gb.add("."); gb.commit(m="init")
    (ws / "big/a.txt").write_text("1\n2\n3\n4\n5\n6\n")
    (ws / "big/docs").mkdir(); gb.mv("old.txt", "docs/new.txt")
    (ws / "big/tests").mkdir(); (ws / "big/tests/t.py").write_text("u1\nu2\n")
    (ws / "big/raw.bin").write_bytes(b"\x00\x01\x02")

    # unborn: staged then edited again in working tree (must not double-count)
    gu = _git(ws / "unborn")
    (ws / "unborn/init.txt").write_text("a\nb\n")
    gu.add("init.txt")
    (ws / "unborn/init.txt").write_text("a\nb\nc\n")

    # binonly: tracked binary change only (must omit +0/-0)
    gbin = _git(ws / "binonly")
    (ws / "binonly/img.bin").write_bytes(b"\x00\x01")
    gbin.add("."); gbin.commit(m="init")
    (ws / "binonly/img.bin").write_bytes(b"\x00\x02\x03")

    # feat: non-main branch with unpushed commit on its upstream
    remote = tmp_path / "feat.git"
    Git(remote.parent, raise_exc=True).init("--bare", str(remote))
    gf = _git(ws / "feat", branch="develop")
    (ws / "feat/f.txt").write_text("v1\n")
    gf.add("."); gf.commit(m="init")
    gf.remote("add", "origin", str(remote))
    gf.push("-u", "origin", "develop")
    (ws / "feat/f.txt").write_text("v2\n")
    gf.commit(am="ahead on develop")

    # clean: should not appear
    gc = _git(ws / "clean")
    (ws / "clean/c.txt").write_text("ok\n")
    gc.add("."); gc.commit(m="init")

    # plain ws_status: filters member dirs from root, keeps leading space, detects non-main upstream
    await core.ws_status(workspace=str(ws))
    plain = capsys.readouterr().out
    assert "=== ws ===" in plain and "?? notes.txt" in plain
    assert "?? big/" not in plain and "=== clean ===" not in plain
    assert " M a.txt" in plain
    assert "=== feat ===\nunpushed commits" in plain

    # --summary: sorted largest-first, accurate counts, omits +0/-0 for binary-only
    await core.ws_status(workspace=str(ws), summary=True)
    lines = [l for l in capsys.readouterr().out.splitlines() if l.strip()]
    names = [l.split()[0] for l in lines]
    assert names == ["big", "unborn", "ws", "binonly", "feat"]
    assert "2 files, +3/-0" in lines[0] and "2 untracked (+2)" in lines[0]
    assert "1 file, +3/-0" in lines[1]
    assert "1 untracked (+2)" in lines[2]
    assert "1 file" in lines[3] and "+0/-0" not in lines[3]
    assert "unpushed" in lines[4]

    # --dirs: top-level folder rollup, rename destination, combined tracked+untracked, binary-only
    await core.ws_status(workspace=str(ws), dirs=True)
    dirs_out = capsys.readouterr().out
    big_blk = dirs_out.split("=== big ")[1].split("\n=== ")[0]
    big_dirs = [l.split()[0] for l in big_blk.splitlines()[1:] if l.strip()]
    assert big_dirs == [".", "tests/", "docs/"]
    assert "1 file, +3/-0" in big_blk and "1 untracked" in big_blk and "(+0)" not in big_blk
    assert "1 untracked (+2)" in big_blk
    assert "=== binonly (1 file) ===" in dirs_out and "+0/-0" not in dirs_out.split("=== binonly ")[1].split("\n=== ")[0]
    assert "=== feat ===\nunpushed commits" in dirs_out

    # --stat with --branches: per-file rename, binary markers, and commit summary
    await core.ws_status(workspace=str(ws), stat=True, branches=True)
    stat_out = capsys.readouterr().out
    assert "old.txt -> docs/new.txt" in stat_out
    assert "?? +2  tests/t.py" in stat_out and "?? -  raw.bin" in stat_out
    assert "  -  img.bin" in stat_out
    assert "ahead on develop" in stat_out

@pytest.mark.asyncio
async def test_ws_branches_ignores_parent_git_for_non_git_member(tmp_path, capsys):
    ws = tmp_path / "ws"
    _git(ws)
    (ws / "repos.txt").write_text("o/ok\no/plaindir\no/missing\n")
    _git(ws / "ok", branch="main")
    (ws / "plaindir").mkdir()
    await core.ws_branches(workspace=str(ws))
    out = capsys.readouterr().out
    assert "ok: OK (on main)" in out
    assert "plaindir: not a git repo" in out
    assert "missing: directory not found" in out
