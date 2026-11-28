import json, os, subprocess, pytest
from fastgit import Git
import fastws.core as core

os.environ.update(GIT_AUTHOR_NAME='fastws', GIT_AUTHOR_EMAIL='fastws@example.com',
    GIT_COMMITTER_NAME='fastws', GIT_COMMITTER_EMAIL='fastws@example.com')

WS_META = '[project]\nname = "uvws"\ndependencies = [\n    "repo1pkg",\n    "repo2pkg",\n    "keeppkg",\n]\n\n[tool.uv.sources]\nrepo1pkg = { workspace = true }\nrepo2pkg = { workspace = true }\nkeeppkg = { workspace = true }\n'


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


def test_repos_file_roundtrip(tmp_path):
    repos_path = tmp_path/'repos.txt'
    repos_path.write_text('# header\nAnswerDotAI/fastws[dev]\njph00/private[docs] ~/private\nfastai/fastai sub/dir\n')

    assert core._load_repo_entries(repos_path, tmp_path) == [
        ('AnswerDotAI/fastws', tmp_path/'fastws', {'dev'}),
        ('jph00/private', core.Path('~/private').expanduser(), {'docs'}),
        ('fastai/fastai', tmp_path/'sub'/'dir', set())]

    # discovery and ws-add write only extras, never change the shared baseline
    original = repos_path.read_text()
    local = tmp_path/'repos-local.txt'
    added = core._update_repos_file(repos_path, ['answerdotai/fastws', 'jph00/private', 'fastai/new[dev]'])
    assert added == ['fastai/new[dev]']
    assert local.read_text() == 'fastai/new[dev]\n'
    assert repos_path.read_text() == original
    assert core._load_repo_entries(repos_path, tmp_path)[-1] == ('fastai/new', tmp_path/'new', {'dev'})

    # remove matches case-insensitively, preserves other lines (including comments), and reports absence
    assert core._remove_from_repos_file(local, 'FASTAI/new') is True
    assert core._remove_from_repos_file(repos_path, 'AnswerDotAI/gone') is False
    assert repos_path.read_text() == original


def test_repo_lists_deduplicate_and_reject_conflicting_locations(tmp_path):
    base, local = tmp_path/'repos.txt', tmp_path/'repos-local.txt'
    base.write_text('org/core[dev]\norg/extra[docs] ../external\n')
    local.write_text('ORG/core[TEST, dev]\norg/extra[dev]\n')
    assert core._load_repo_entries(base, tmp_path) == [
        ('org/core', tmp_path/'core', {'dev', 'test'}), ('org/extra', tmp_path/'../external', {'docs', 'dev'})]
    local.write_text('org/core ../elsewhere\n')
    with pytest.raises(SystemExit, match='location'): core._load_repo_entries(base, tmp_path)
    local.write_text('different/core\n')
    with pytest.raises(SystemExit, match='location'): core._load_repo_entries(base, tmp_path)
    base.unlink()
    assert core._load_repo_entries(base, tmp_path) == [('different/core', tmp_path/'core', set())]


@pytest.mark.parametrize('entry', ['org/repo[dev', 'org/repo[dev]]', 'org/repo[]'])
def test_invalid_repo_extras(entry):
    with pytest.raises(SystemExit, match='Invalid repo entry'): core._parse_repo_line(entry)


def test_sync_extras_preserves_constraints_markers_and_unrelated_settings(tmp_path):
    pyproject = tmp_path/'pyproject.toml'
    pyproject.write_text('''[project]
name = "ws"
dependencies = ['My_Pkg[old]>=1; python_version >= "3.10"', "other[keep]"]
[tool.uv.sources]
My_Pkg = { path = "../somewhere", editable = true }
''')
    for extras in ({'dev', 'test'}, set()):
        core._sync_ws_pyproject(pyproject, tmp_path/'pyproject.tmpl', ['my-pkg'], extras={'my-pkg': extras})
        data = core.tomllib.loads(pyproject.read_text())
        dep, other = data['project']['dependencies']
        req = core.Requirement(dep)
        assert req.extras == extras and str(req.specifier) == '>=1' and str(req.marker) == 'python_version >= "3.10"'
        assert other == 'other[keep]' and len(data['project']['dependencies']) == 2
        assert data['tool']['uv']['sources'] == {'My_Pkg': {'path': '../somewhere', 'editable': True}}

@pytest.mark.skipif(os.name == 'nt', reason='Unix shell wrapper test')
def test_rustc_wrapper_preserves_custom_and_migrates_legacy(tmp_path):
    config, script, legacy, wrap = tmp_path/'.cargo'/'config.toml', tmp_path/'.cargo'/'rustc-wrapper', tmp_path/'.cargo'/'rustc-lock', tmp_path/'wrap'
    config.parent.mkdir()
    config.write_text(f'[build]\nrustc-wrapper = "{wrap}"\n')
    core._sync_cargo_wrapper(tmp_path)
    assert core.tomllib.loads(config.read_text())['build']['rustc-wrapper'] == str(wrap)
    assert not script.exists()

    # Migrates legacy python rustc-lock to minimal #!/bin/sh wrapper with SCCACHE_CONF
    fake_bin = tmp_path/'bin'
    fake_bin.mkdir()
    sc = fake_bin/'sccache'
    sc.write_text('#!/bin/sh\nprintf "conf=%s args=%s" "$SCCACHE_CONF" "$*"\n')
    sc.chmod(0o755)
    legacy.write_text('#!/usr/bin/env python3\n')
    (tmp_path/'.cargo'/'sccache.toml').write_text('[cache.disk]\ndir = "/tmp/sc"\n')
    config.write_text(f'[build]\nrustc-wrapper = "{legacy}"\n')
    core._sync_cargo_wrapper(tmp_path, env={'PATH': str(fake_bin)})
    assert not legacy.exists()
    assert core.tomllib.loads(config.read_text())['build']['rustc-wrapper'] == str(script)
    assert subprocess.run([str(script), 'hi'], capture_output=True, text=True, check=True).stdout == f'conf={tmp_path/".cargo/sccache.toml"} args=hi' 

    # Upgrades bare sccache path to wrapper script when workspace sccache.toml exists
    script.unlink()
    config.write_text(f'[build]\nrustc-wrapper = "{sc}"\n')
    core._sync_cargo_wrapper(tmp_path, env={'PATH': str(fake_bin)})
    assert core.tomllib.loads(config.read_text())['build']['rustc-wrapper'] == str(script)
    assert script.exists()


def test_remove_from_pyproject(tmp_path):
    pyproject = tmp_path/'pyproject.toml'
    pyproject.write_text('[project]\nname = "uvws"\ndependencies = [\n    "alpha",\n    "mytool",\n]\n\n[tool.uv.workspace]\nmembers = ["alpha", "keep"]\n\n[tool.uv.sources]\nalpha = { workspace = true }\nmytool = { path = "../private/mytool", editable = true }\n')

    assert core._remove_from_pyproject(pyproject, ['Alpha'], ['alpha']) == ['alpha']  # case-insensitive
    content = pyproject.read_text()
    assert 'alpha' not in content
    assert '"keep"' in content
    assert 'mytool = { path = "../private/mytool", editable = true }' in content  # path sources survive


def test_sync_ws_members(tmp_path):
    pyproject = tmp_path/'pyproject.toml'
    pyproject.write_text('[project]\nname = "ws"\n\n[tool.uv.workspace]\nmembers = ["./*", "nested/pkg"]\nexclude = ["_priv", "rustonly"]\n\n[tool.fastws]\nexclude = ["skipme"]\n')
    for name, body in [('good', '[project]\nname = "good"\n'), ('skipme', '[project]\nname = "skipme"\n'),
        ('tmpl', '[project]\nname = "{repo}"\n'), ('_priv', '[project]\nname = "priv"\n')]:
        (tmp_path/name).mkdir()
        (tmp_path/name/'pyproject.toml').write_text(body)
    (tmp_path/'rustonly').mkdir()
    (tmp_path/'rustonly'/'Cargo.toml').write_text('[package]\nname = "r"\n')
    added, removed = core._sync_ws_members(pyproject, tmp_path)
    ws = core.tomllib.loads(pyproject.read_text())['tool']['uv']['workspace']
    assert ws == {'members': ['nested/pkg', 'good']}
    assert added == ['good'] and removed == ['./*']
    assert core._sync_ws_members(pyproject, tmp_path) == ([], [])


def test_ws_remove_refuses_unsafe_repos(tmp_path):
    (tmp_path/'repos.txt').write_text('AnswerDotAI/keep\n')
    local = tmp_path/'repos-local.txt'
    local.write_text('AnswerDotAI/repo1\nAnswerDotAI/repo2\norg/external ../external\n')
    (tmp_path/'pyproject.toml').write_text(WS_META)
    repo, repo2 = tmp_path/'repo1', tmp_path/'repo2'
    for d in repo, repo2:
        d.mkdir()
        (d/'pyproject.toml').write_text(f'[project]\nname = "{d.name}pkg"\n')
        g = mk_repo(d, origin=tmp_path/'origins'/d.name)
    with pytest.raises(SystemExit, match='baseline'): core.ws_remove('repo1', 'AnswerDotAI/keep', workspace=str(tmp_path))
    with pytest.raises(SystemExit, match='location'): core.ws_remove('repo1', 'org/external', workspace=str(tmp_path))

    (repo2/'pyproject.toml').write_text('[project]\nname = "repo2pkg"\nversion = "1"\n')
    with pytest.raises(SystemExit, match='uncommitted'): core.ws_remove('repo1', 'repo2', workspace=str(tmp_path))
    g.commit('-a', m='ahead')
    with pytest.raises(SystemExit, match='unpushed'): core.ws_remove('repo1', 'repo2', workspace=str(tmp_path))
    assert repo.exists() and repo2.exists()
    assert local.read_text() == 'AnswerDotAI/repo1\nAnswerDotAI/repo2\norg/external ../external\n'
    assert (tmp_path/'pyproject.toml').read_text() == WS_META
    assert (tmp_path/'repos.txt').read_text() == 'AnswerDotAI/keep\n'


def test_sync_cargo_patches_generates_and_preserves(tmp_path):
    (tmp_path/'.cargo').mkdir()
    config = tmp_path/'.cargo'/'config.toml'
    config.write_text(f'''[term]
quiet = true

[patch.crates-io]
foreign = {{ path = "/elsewhere/foreign" }}
gone = {{ path = "{tmp_path}/gone" }}
''')
    config.write_text(config.read_text() + '\n[unstable]\nchecksum-freshness = true\n')
    crate1, helper = tmp_path/'crate1', tmp_path/'helper'
    crate1.mkdir()
    helper.mkdir()
    (crate1/'Cargo.toml').write_text('''[package]
name = "crate1"
version = "0.1.0"

[dependencies]
family = { git = "https://example.com/family" }

[dev-dependencies]
family-sub = { version = "0.1" }
''')
    (helper/'Cargo.toml').write_text('[package]\nname = "helper"\nversion = "0.1.0"\n')
    family = tmp_path/'family'
    (family/'sub').mkdir(parents=True)
    (family/'Cargo.toml').write_text('''[package]
name = "family"
version = "0.1.0"
publish = false

[workspace]
members = ["sub"]

[workspace.dependencies]
helper = "0.1"
crate1 = { path = "../crate1", version = "0.1" }
''')
    (family/'sub'/'Cargo.toml').write_text('[package]\nname = "family-sub"\nversion = "0.1.0"\n')

    added, removed = core._sync_cargo_patches(tmp_path, root_dir=True)
    data = core.tomllib.loads(config.read_text())
    cio = data['patch']['crates-io']
    assert set(cio) == {'foreign', 'family-sub', 'helper'}  # only crates that a local manifest requires from crates.io; `crate1` is required by path
    assert cio['foreign']['path'] == '/elsewhere/foreign'  # entries pointing outside the root are kept as-is
    assert cio['family-sub']['path'] == str(family/'sub')  # required as a dev-dependency
    assert cio['helper']['path'] == str(helper)  # required in `[workspace.dependencies]`
    assert data['patch']['https://example.com/family']['family']['path'] == str(family)  # git deps on local crates get their URL table, published or not
    assert data['term']['quiet'] is True  # other sections untouched
    assert set(added) == {'family', 'family-sub', 'helper'} and removed == ['gone']
    assert data['unstable'] == {'root-dir': str(tmp_path), 'checksum-freshness': True}
    before = config.read_text()
    assert core._sync_cargo_patches(tmp_path) == ([], []) and config.read_text() == before


def test_sync_ws_pnpm_workspace_and_package_json(tmp_path):
    ws, ws_shared = tmp_path/'pnpm-workspace.yaml', tmp_path/'pnpm-workspace.shared.yaml'
    ws.write_text('packages:\n  - ../outside\n  - gone\n  - tools/*\nallowBuilds:\n  other: false\n')
    ws_shared.write_text('allowBuilds:\n  esbuild: true\n')
    assert core._sync_ws_pnpm_workspace(tmp_path, [tmp_path/'app']) == (['app'], ['gone'])
    data = core._yaml_load(ws)
    assert data['packages'] == ['../outside', 'tools/*', 'app']
    assert data['allowBuilds'] == {'other': False, 'esbuild': True}
    assert 'overrides' not in data

    ws.write_text(ws.read_text() + 'overrides:\n  keep: 1.0.0\n  vite: npm:@voidzero-dev/vite-plus-core@8.0.0\n  vitest: 4.0.0\n')
    tc = {'vite-plus': '1.8.0', 'vite-plus-core': '8.4.0', 'vitest': '5.2.0'}
    core._sync_ws_pnpm_workspace(tmp_path, [tmp_path/'app'], toolchain=tc)
    assert core._yaml_load(ws)['overrides'] == {'keep': '1.0.0', 'vite@*': 'npm:@voidzero-dev/vite-plus-core@8.4.0', 'vitest@*': '5.2.0'}

    ws_shared.write_text('allowBuilds:\n  esbuild: true\nminimumReleaseAgeExclude:\n  - custom-pkg\noverrides:\n  vite: npm:@voidzero-dev/vite-plus-core@8.3.8000\n  vitest: 5.1.0\n')
    core._sync_ws_pnpm_workspace(tmp_path, [tmp_path/'app'], toolchain=tc)
    assert core._yaml_load(ws)['overrides'] == dict(keep='1.0.0', vite='npm:@voidzero-dev/vite-plus-core@8.3.8000', vitest='5.1.0')
    assert core._yaml_load(ws)['minimumReleaseAgeExclude'] == ['vite-plus', '@voidzero-dev/vite-plus-*', 'vitest', '@vitest/*', 'custom-pkg']

    pkg, pkg_shared = tmp_path/'package.json', tmp_path/'package.json.shared'
    pkg.write_text(json.dumps(dict(name='local', workspaces=['stale'], devDependencies={'keep': '1'})))
    pkg_shared.write_text(json.dumps({'packageManager': 'pnpm@10.34.9'}))
    assert core._sync_ws_package_json(tmp_path, toolchain=tc) is True
    out = json.loads(pkg.read_text())
    assert 'workspaces' not in out and out['private'] is True
    assert out['devDependencies'] == {'keep': '1', 'vite-plus': '1.8.0'}
    assert out['packageManager'] == 'pnpm@10.34.9'

    pkg_shared.write_text(json.dumps({'packageManager': 'pnpm@10.34.9', 'devDependencies': {'vite-plus': '1.7.0'}}))
    assert core._sync_ws_package_json(tmp_path, toolchain=tc) is True
    assert json.loads(pkg.read_text())['devDependencies'] == {'keep': '1', 'vite-plus': '1.7.0'}


def test_sync_build_backend(tmp_path):
    ws = tmp_path/'pyproject.toml'
    ws.write_text('[project]\nname = "ws"\n\n[tool.uv.config-settings-package]\na = { "maturin.build-args" = ["--features", "x"] }\nb = { metadata-only = "1", custom = "yes" }\ngone = { metadata-only = "1" }\n')
    a, b = tmp_path/'a', tmp_path/'b'
    a.mkdir()
    b.mkdir()
    (a/'pyproject.toml').write_text('[build-system]\nbuild-backend = "fastws.build_backend"\n[project]\nname = "a"\n')
    (b/'pyproject.toml').write_text('[build-system]\nbuild-backend = "maturin"\n[project]\nname = "b"\n')
    core._sync_build_backend(ws, [('a', a), ('b', b)])
    uv = core.tomllib.loads(ws.read_text())['tool']['uv']
    assert uv['no-build-isolation-package'] == ['a']
    assert uv['config-settings-package'] == {'a': {'maturin.build-args': ['--features', 'x'], 'metadata-only': '1'}, 'b': {'custom': 'yes'}}
    (a/'pyproject.toml').write_text('[build-system]\nbuild-backend = "maturin"\n[project]\nname = "a"\n')
    ws.write_text('[project]\nname = "ws"\n\n[tool.uv]\nno-build-isolation-package = ["a"]\n\n[tool.uv.config-settings-package]\na = { metadata-only = "1" }\n')
    core._sync_build_backend(ws, [('a', a), ('b', b)])
    uv = core.tomllib.loads(ws.read_text())['tool']['uv']
    assert uv['no-build-isolation-package'] == [] and 'config-settings-package' not in uv
