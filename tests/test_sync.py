import importlib.util, os, subprocess, pytest
from fastgit import Git
import fastws.core as core

os.environ.update(GIT_AUTHOR_NAME='fastws', GIT_AUTHOR_EMAIL='fastws@example.com',
    GIT_COMMITTER_NAME='fastws', GIT_COMMITTER_EMAIL='fastws@example.com')


def mk_repo(d, origin=None):
    "Real git repo at `d`, committing any existing files; with `origin`, a bare remote with main pushed"
    d.mkdir(exist_ok=True)
    g = Git(d, raise_exc=True)
    g.init(b='main')
    if not [p for p in d.iterdir() if p.name != '.git']: (d/'f.txt').write_text('x')
    g.add('.')
    g.commit(m='init')
    if origin:
        origin.mkdir(parents=True)
        Git(origin, raise_exc=True).init(bare=True)
        g.remote('add', 'origin', str(origin))
        g.push('-u', 'origin', 'main')
    return g


@pytest.mark.asyncio
async def test_sync_reports_workspace_pull_failure(tmp_path, capsys):
    g = mk_repo(tmp_path, origin=tmp_path/'origin')
    g.config('pull.rebase', 'true')
    g.config('rebase.autoStash', 'false')
    (tmp_path/'f.txt').write_text('dirty')
    with pytest.raises(SystemExit) as e: await core.ws_sync(workspace=str(tmp_path))
    assert e.value.code != 0
    assert 'cannot pull with rebase' in capsys.readouterr().err


def test_repos_file_roundtrip():
    root = core.Path('/ws')
    base = '  # header\nAnswerDotAI/fastws[dev]\njph00/private[docs]\t~/my projects/private\nfastai/fastai sub/dir\n'
    base_lines = core.parse_repo_lines(base)
    assert core.parse_repo_entries([('repos.txt', base_lines)], root) == [
        ('AnswerDotAI/fastws', root/'fastws', {'dev'}),
        ('jph00/private', core.Path('~/my projects/private').expanduser(), {'docs'}),
        ('fastai/fastai', root/'sub'/'dir', set())]


def test_repo_lists_deduplicate_and_reject_conflicting_locations():
    root = core.Path('/ws')
    base = core.parse_repo_lines('org/core[dev]\norg/extra[docs] ../external\n')
    local = core.parse_repo_lines('ORG/core[TEST,dev]\norg/extra[dev]\n')
    assert core.parse_repo_entries([('repos.txt', base), ('repos-local.txt', local)], root) == [
        ('org/core', root/'core', {'dev', 'test'}), ('org/extra', root/'../external', {'docs', 'dev'})]
    with pytest.raises(SystemExit, match='location'):
        core.parse_repo_entries([('repos.txt', base), ('repos-local.txt', ['org/core ../elsewhere'])], root)
    with pytest.raises(SystemExit, match='location'):
        core.parse_repo_entries([('repos.txt', base), ('repos-local.txt', ['different/core'])], root)
    assert core.parse_repo_entries([('repos-local.txt', ['different/core'])], root) == [('different/core', root/'core', set())]


@pytest.mark.parametrize('entry', ['org/repo[dev', 'org/repo[dev]]', 'org/repo[]', 'org/repo[dev, test]'])
def test_invalid_repo_extras(entry):
    with pytest.raises(SystemExit, match='Invalid repo entry'): core._parse_repo_line(entry)
    with pytest.raises(SystemExit, match='Invalid repo entry'): core._resolve_add_target(core.Path('/ws'), entry)


def test_add_checkout_by_path(tmp_path, monkeypatch):
    root, external = tmp_path/'ws', tmp_path/'external'
    local = root/'my-app'
    local.mkdir(parents=True)
    (local/'pyproject.toml').write_text('')
    for d,name in ((local,'app'), (external,'external')): mk_repo(d).remote('add', 'origin', f'git@github.com:org/{name}.git')
    monkeypatch.chdir(local)
    for path in ('.', '../../external'): core._add_repo(core.Workspace(root), *core._resolve_add_target(root, path))
    assert core.Workspace(root).repos == {'org/app':local, 'org/external':external}
    with pytest.raises(SystemExit): core._resolve_add_target(root, '../missing')


def test_workspace_discovery_and_config(tmp_path, monkeypatch):
    ws, ext, group = tmp_path/'ws', tmp_path/'external checkout', tmp_path/'group'
    (ws/'app'/'src').mkdir(parents=True)
    (ws/'repos.txt').write_text(f'org/app[dev]\norg/skipme\norg/group {group}\norg/tmpl\n')
    (ws/'repos-local.txt').write_text('ORG/app[test]\n')
    (ws/'fastws.toml').write_text('exclude = ["skipme"]\nrelease_exclude = ["app"]\n')
    for d, name in ((ws/'app', 'my-app'), (ws/'skipme', 'skip-pkg'), (ws/'unlisted', 'unlisted'), (ws/'tmpl', '{repo}'),
                    (ext, 'ext-pkg'), (group/'child', 'nested')):
        d.mkdir(parents=True, exist_ok=True)
        (d/'pyproject.toml').write_text(f'[project]\nname = "{name}"\n')

    workspace = core.Workspace(start=ws/'app'/'src')
    assert workspace.root == ws.resolve()
    assert workspace.config == {'exclude': ['skipme'], 'release_exclude': ['app']}
    assert core._add_repo(core.Workspace(ws), *core._resolve_add_target(ws, f'org/ext[docs] {ext}'))
    assert workspace.repos['org/ext'] == ext
    assert not core._add_repo(workspace, *core._resolve_add_target(ws, 'ORG/ext[test]'))
    for d in (ws/'skipme', ws/'unlisted', ext): (d/'package.json').write_text('{}')
    members = workspace.members
    assert [(p.name, p.root, p.extras) for p in members.projects] == [
        ('my-app', (ws/'app').resolve(), {'dev', 'test'}),
        ('ext-pkg', ext.resolve(), {'docs'}),
    ]
    assert set(members.js) == {(ws/'unlisted').resolve(), ext.resolve()}

    if not importlib.util.find_spec('codefacts'): return
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path/'cache'))
    for d in (ws/'app', ext, ws/'unlisted'): (d/'module.py').write_text('def shared(): pass')
    core.ws_index(ws).update(workspace.repos.values())
    assert {core.Path(m.root) for m in core.ws_index(ws).defs('shared')} == {(ws/'app').resolve(), ext.resolve()}

@pytest.mark.skipif(os.name == 'nt', reason='Unix shell wrapper test')
def test_rustc_wrapper_preserves_custom_and_migrates_legacy(tmp_path):
    config, script = tmp_path/'.cargo'/'config.toml', tmp_path/'.cargo'/'sccache'
    old_wrap, legacy, wrap = tmp_path/'.cargo'/'rustc-wrapper', tmp_path/'.cargo'/'rustc-lock', tmp_path/'wrap'
    config.parent.mkdir()
    config.write_text(f'[build]\nrustc-wrapper = "{wrap}"\n')
    core._CargoConfig(core.Workspace(tmp_path)).sync_wrapper()
    assert core.tomllib.loads(config.read_text())['build']['rustc-wrapper'] == str(wrap)
    assert not script.exists()

    # Migrates legacy wrappers to minimal #!/bin/sh .cargo/sccache with SCCACHE_CONF (so cc-rs also wraps C/C++/asm)
    fake_bin = tmp_path/'bin'
    fake_bin.mkdir()
    sc = fake_bin/'sccache'
    sc.write_text('#!/bin/sh\nprintf "conf=%s args=%s" "$SCCACHE_CONF" "$*"\n')
    sc.chmod(0o755)
    legacy.write_text('#!/usr/bin/env python3\n')
    old_wrap.write_text('#!/bin/sh\n')
    (tmp_path/'.cargo'/'sccache.toml').write_text('[cache.multilevel]\nchain = ["disk", "s3"]\n[cache.disk]\ndir = "/tmp/sc"\n[cache.s3]\nbucket = "old"\n')
    config.write_text(f'[build]\nrustc-wrapper = "{old_wrap}"\n')
    core._CargoConfig(core.Workspace(tmp_path)).sync_wrapper(env={'PATH': str(fake_bin)})
    assert not legacy.exists() and not old_wrap.exists()
    assert config.read_toml() == {'build': {'rustc-wrapper': str(script)}}
    assert subprocess.run([str(script), 'hi'], capture_output=True, text=True, check=True).stdout == f'conf={tmp_path/".cargo/sccache.toml"} args=hi'
    sc_data = core.tomllib.loads((tmp_path/'.cargo'/'sccache.toml').read_text())
    assert sc_data['cache'] == {'disk': {'dir': '/tmp/sc'}} and 'AWS_PROFILE' not in script.read_text()

    # Upgrades bare sccache path to wrapper script when workspace sccache.toml exists
    script.unlink()
    config.write_text(f'[build]\nrustc-wrapper = "{sc}"\n')
    core._CargoConfig(core.Workspace(tmp_path)).sync_wrapper(env={'PATH': str(fake_bin)})
    assert core.tomllib.loads(config.read_text())['build']['rustc-wrapper'] == str(script)
    assert script.exists()


def test_checkout_ownership(tmp_path):
    missing = tmp_path/'gone away'
    for name,path,editable in [('ours',missing,True), ('other',tmp_path/'elsewhere',True), ('wheel',missing,False)]:
        dist = tmp_path/'Lib/site-packages'/f'{name}-1.dist-info'
        dist.mkdir(parents=True)
        (dist/'METADATA').write_text(f'Name: {name}\nVersion: 1\n')
        (dist/'direct_url.json').write_json(dict(url=path.as_uri(), dir_info=dict(editable=editable)))
    assert core.Venv(tmp_path).owned_editables({missing.resolve()}) == ['ours']


def test_ws_remove(tmp_path):
    shared, local = tmp_path/'repos.txt', tmp_path/'repos-local.txt'
    shared.write_text('  # keep repo notes\norg/team\n\norg/both\norg/repo1  ')
    local.write_text('org/repo2\norg/mine\nORG/both[dev]\norg/external ../external\n')
    repo, repo2 = tmp_path/'repo1', tmp_path/'repo2'
    for d in repo, repo2:
        d.mkdir()
        (d/'pyproject.toml').write_text(f'[project]\nname = "{d.name}pkg"\n')
        g = mk_repo(d, origin=tmp_path/'origins'/d.name)
    with pytest.raises(SystemExit, match='not listed'): core.ws_remove('repo1', 'other/repo2', workspace=tmp_path)
    with pytest.raises(SystemExit, match='location'): core.ws_remove('repo1', 'org/external', workspace=tmp_path)

    (repo2/'pyproject.toml').write_text('[project]\nname = "repo2pkg"\nversion = "1"\n')
    with pytest.raises(SystemExit, match='uncommitted'): core.ws_remove('repo1', 'repo2', workspace=tmp_path)
    g.commit('-a', m='ahead')
    with pytest.raises(SystemExit, match='unpushed'): core.ws_remove('repo1', 'repo2', workspace=tmp_path)
    assert repo.exists() and repo2.exists()

    core.ws_remove('team', 'org/mine', 'both', 'org/both', workspace=tmp_path)
    assert shared.read_text() == '  # keep repo notes\n\norg/repo1  '
    assert local.read_text() == 'org/repo2\norg/external ../external\n'


def test_sync_cargo_patches_generates_and_preserves(tmp_path):
    root = tmp_path.resolve()
    helper_d, family_d = root/'helper', root/'family'
    def crate(d, name, deps=''):
        d.mkdir()
        (d/'Cargo.toml').write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\n' + deps)
    crate(root/'crate1', 'crate1', '[dependencies]\nfamily = { git = "https://example.com/family" }\n[dev-dependencies]\nfamily-sub = "0.1"')
    crate(helper_d, 'helper')
    crate(family_d, 'family', '''publish = false
[workspace]
members = ["sub"]
[workspace.dependencies]
helper = "0.1"
crate1 = { path = "../crate1", version = "0.1" }''')
    crate(family_d/'sub', 'family-sub', '[dependencies]\nfamily = "0.1"\ncrate1 = { git = "https://example.com/nested" }')
    config = root/'.cargo'/'config.toml'
    config.parent.mkdir()
    config.write_text(f'''[term]
quiet = false

[build]
rustc-wrapper = "custom"

[patch.crates-io]
foreign = {{ path = "/elsewhere/foreign" }}
gone = {{ path = "{root.as_posix()}/gone" }}

[unstable]
checksum-freshness = true''')
    added, removed = core.cargo_setup(root, root_dir=True)
    data = config.read_toml()
    assert "https://example.com/nested" not in data['patch']
    cio = data['patch']['crates-io']
    assert set(cio) == {'foreign', 'family', 'family-sub', 'helper'}  # only the nested member requires family from crates.io
    assert cio['foreign']['path'] == '/elsewhere/foreign'  # entries pointing outside the root are kept as-is
    assert cio['family-sub']['path'] == str(family_d/'sub')  # required as a dev-dependency
    assert cio['helper']['path'] == str(helper_d)  # required in `[workspace.dependencies]`
    assert data['patch']['https://example.com/family']['family']['path'] == str(family_d)  # git deps on local crates get their URL table, published or not
    assert data['term']['quiet'] is False and data['build']['rustc-wrapper'] == 'custom'  # other sections untouched
    assert set(added) == {'family', 'family-sub', 'helper'} and removed == ['gone']
    assert data['unstable'] == {'root-dir': str(root), 'checksum-freshness': True}
    assert core.cargo_setup(root) == ([], [])


def test_sync_ws_pnpm_workspace_and_package_json():
    root = core.Path('/ws')
    ws = core.yaml.safe_load('packages:\n  - ../outside\n  - gone\n  - tools/*\nallowBuilds:\n  other: false\n')
    ws_shared = core.yaml.safe_load('allowBuilds:\n  esbuild: true\n')
    data, added, removed = core.merge_pnpm_workspace(ws, ['app'], root, ws_shared)
    assert (added, removed) == (['app'], ['gone'])
    assert data['packages'] == ['../outside', 'tools/*', 'app']
    assert data['allowBuilds'] == {'other': False, 'esbuild': True}
    assert 'overrides' not in data

    data['overrides'] = {'keep': '1.0.0', 'vite': 'npm:@voidzero-dev/vite-plus-core@8.0.0', 'vitest': '4.0.0'}
    tc = {'vite-plus': '1.8.0', 'vite-plus-core': '8.4.0', 'vitest': '5.2.0'}
    data, _, _ = core.merge_pnpm_workspace(data, ['app'], root, ws_shared, toolchain=tc)
    assert data['overrides'] == {'keep': '1.0.0', 'vite@*': 'npm:@voidzero-dev/vite-plus-core@8.4.0', 'vitest@*': '5.2.0'}

    ws_shared2 = core.yaml.safe_load('allowBuilds:\n  esbuild: true\nminimumReleaseAgeExclude:\n  - custom-pkg\noverrides:\n  vite: npm:@voidzero-dev/vite-plus-core@8.3.8000\n  vitest: 5.1.0\n')
    del data['overrides']['keep']
    data, _, _ = core.merge_pnpm_workspace(data, ['app'], root, ws_shared2, toolchain=tc)
    assert data['overrides'] == dict(vite='npm:@voidzero-dev/vite-plus-core@8.3.8000', vitest='5.1.0')
    assert data['minimumReleaseAgeExclude'] == ['vite-plus', '@voidzero-dev/vite-plus-*', 'vitest', '@vitest/*', 'custom-pkg']

    pkg = dict(name='local', workspaces=['stale'], devDependencies={'keep': '1'})
    out = core.merge_ws_package_json(pkg, {'packageManager': 'pnpm@10.34.9'}, toolchain=tc)
    assert 'workspaces' not in out and out['private'] is True
    assert out['devDependencies'] == {'keep': '1', 'vite-plus': '1.8.0'}
    assert out['packageManager'] == 'pnpm@10.34.9'

    out = core.merge_ws_package_json(out, {'packageManager': 'pnpm@10.34.9', 'devDependencies': {'vite-plus': '1.7.0'}}, toolchain=tc)
    assert out['devDependencies'] == {'keep': '1', 'vite-plus': '1.7.0'}


def test_parse_remote_merged_pr():
    assert core._parse_remote("abc", "main") == ("abc", None)
    assert core._parse_remote(None, "main") == (None, None)
    pr = lambda state: {"number": 42, "state": state, "baseRefName": "main"}
    mk = lambda default, oid, nodes: {"defaultBranchRef": {"name": default} if default else None,
        "ref": {"target": {"oid": oid}} if oid else None, "pullRequests": {"nodes": nodes}}
    assert core._parse_remote(mk("main", "abc", [pr("MERGED")]), "main") == ("abc", None)
    assert core._parse_remote(mk("main", "abc", [pr("OPEN")]), "feat") == ("abc", None)
    assert core._parse_remote(mk("main", None, [pr("MERGED")]), "feat") == (None, pr("MERGED"))
    assert core._parse_remote(mk(None, None, [pr("MERGED")]), "feat") == (None, None)
