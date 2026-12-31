import importlib.util, pytest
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
    (ws / "repos.txt").write_text("o/big\no/unborn\no/binonly\no/feat\no/clean clean[1]\n")
    gw.add("repos.txt")
    gw.commit(m="ws init")
    (ws / "clean1").mkdir()
    (ws / "clean1/notes.txt").write_text("root1\nroot2\n")

    # big: tracked edit + rename + untracked text and binary
    gb = _git(ws / "big")
    (ws / "big/a.py").write_text("def a(n=1):\n    return n\n")
    (ws / "big/old.txt").write_text("stay\n")
    gb.add("."); gb.commit(m="init")
    (ws / "big/a.py").write_text('"""Example"""\n# first\n# second\ndef a(n=2):\n    return n\nb = 3\nc = 4\n')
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
    gc = _git(ws / "clean[1]")
    (ws / "clean[1]/c.txt").write_text("ok\n")
    gc.add("."); gc.commit(m="init")

    # plain ws_status: filters member dirs from root, keeps leading space, detects non-main upstream
    await core.ws_status(workspace=str(ws))
    plain = capsys.readouterr().out
    assert "=== ws ===" in plain and "?? clean1/notes.txt" in plain
    assert "?? big/" not in plain and "clean[1]" not in plain
    assert " M a.py" in plain
    assert "=== feat ===\nunpushed commits" in plain

    if not importlib.util.find_spec('codefacts'): return
    repos = await core._status_repos(ws, "repos.txt", branches=False, detailed=True)
    rows = [core._review_row(r, 'Repo') for r in repos]
    assert [r['Repo'] for r in rows] == ['big', 'unborn', 'binonly', 'ws', 'feat']
    big,unborn,binary,root,ahead = rows
    assert big['Test']==2 and big['Other']==4
    assert big['??']==2 and root['??']==1
    assert unborn['Prod+']==3  # Compare the working tree with the empty tree, not the index.
    assert binary['Files']==1 and ahead['Status']=='unpushed'
    dirs = core._dir_rows(repos[0].files)
    assert [r['Dir'] for r in dirs] == ['.', 'tests/', 'docs/']
    assert dirs[0]['Signatures']==1 and dirs[0]['Docs']==1 and dirs[0]['Comments']==2 and dirs[0]['Strings']==0
    assert dirs[1]['Files']==dirs[1]['??']==1

    await core.ws_status(workspace=str(ws), summary=True, dirs=True, stat=True, branches=True)
    out = capsys.readouterr().out
    assert 'Other' in out and '=== binonly ===' in out and '=== feat ===' in out
    assert 'old.txt -> docs/new.txt' in out
    assert '?? tests/t.py' in out and '?? raw.bin' in out and 'img.bin' in out
    assert 'ahead on develop' in out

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
