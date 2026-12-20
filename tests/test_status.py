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
    (ws / "big/a.py").write_text("a = 1\n")
    (ws / "big/old.txt").write_text("stay\n")
    gb.add("."); gb.commit(m="init")
    (ws / "big/a.py").write_text('"""Example"""\n# first\n# second\na = 2\nb = 3\nc = 4\n')
    (ws / "big/docs").mkdir(); gb.mv("old.txt", "docs/new.txt")
    (ws / "big/tests").mkdir(); (ws / "big/tests/t.py").write_text("u1\nu2\n")
    (ws / "big/raw.bin").write_bytes(b"\x00\x01\x02")

    # unborn: staged then edited again in working tree (must not double-count)
    gu = _git(ws / "unborn")
    (ws / "unborn/init.py").write_text("a\nb\n")
    gu.add("init.py")
    (ws / "unborn/init.py").write_text("a\nb\nc\n")

    # binonly: tracked binary change only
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
    assert " M a.py" in plain
    assert "=== feat ===\nunpushed commits" in plain

    # Detailed views include files with zero source edits.
    await core.ws_status(workspace=str(ws), summary=True)
    header,*rows = [l.split() for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert [r[0] for r in rows] == ['big', 'unborn', 'binonly', 'ws', 'feat']
    big,unborn,binary,root,ahead = (dict(zip(header, row)) for row in rows)
    assert big['Test']=='2' and big['Other']=='3'
    assert big['??']=='2' and root['??']=='1'
    assert unborn['Prod+']=='3'  # Compare the working tree with the empty tree, not the index.
    assert binary['Files']=='1' and ahead['Status']=='unpushed'

    await core.ws_status(workspace=str(ws), dirs=True)
    dirs_out = capsys.readouterr().out
    big = dirs_out.split('=== big ===')[1].split('===')[0]
    header,*rows = [line.split() for line in big.splitlines() if line.strip()]
    assert header[-5:] == ['Strings', 'Docs', 'Comments', 'Files', '??']
    assert [row[0] for row in rows] == ['.', 'tests/', 'docs/']
    assert '=== binonly ===' in dirs_out and '=== feat ===' in dirs_out

    await core.ws_status(workspace=str(ws), stat=True, branches=True)
    stat = capsys.readouterr().out
    assert 'old.txt -> docs/new.txt' in stat
    assert '?? tests/t.py' in stat and '?? raw.bin' in stat and 'img.bin' in stat
    assert 'ahead on develop' in stat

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
