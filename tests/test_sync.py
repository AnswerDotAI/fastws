import os, subprocess, pytest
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


def test_repos_file_roundtrip():
    root = core.Path('/ws')
    base = '# header\nAnswerDotAI/fastws[dev]\njph00/private[docs] ~/private\nfastai/fastai sub/dir\n'
    base_lines = core.parse_repo_lines(base)
    assert core.parse_repo_entries([('repos.txt', base_lines)], root) == [
        ('AnswerDotAI/fastws', root/'fastws', {'dev'}),
        ('jph00/private', core.Path('~/private').expanduser(), {'docs'}),
        ('fastai/fastai', root/'sub'/'dir', set())]

    added = core.filter_new_repos([core._parse_repo_line(l)[0] for l in base_lines], ['answerdotai/fastws', 'jph00/private', 'fastai/new[dev]'])
    assert added == ['fastai/new[dev]']
    assert core.parse_repo_entries([('repos.txt', base_lines), ('repos-local.txt', added)], root)[-1] == ('fastai/new', root/'new', {'dev'})

    assert core.remove_repo_line('fastai/new[dev]\n', 'FASTAI/new') == ('', True)
    assert core.remove_repo_line(base, 'AnswerDotAI/gone') == (base, False)


def test_repo_lists_deduplicate_and_reject_conflicting_locations():
    root = core.Path('/ws')
    base = core.parse_repo_lines('org/core[dev]\norg/extra[docs] ../external\n')
    local = core.parse_repo_lines('ORG/core[TEST, dev]\norg/extra[dev]\n')
    assert core.parse_repo_entries([('repos.txt', base), ('repos-local.txt', local)], root) == [
        ('org/core', root/'core', {'dev', 'test'}), ('org/extra', root/'../external', {'docs', 'dev'})]
    with pytest.raises(SystemExit, match='location'):
        core.parse_repo_entries([('repos.txt', base), ('repos-local.txt', ['org/core ../elsewhere'])], root)
    with pytest.raises(SystemExit, match='location'):
        core.parse_repo_entries([('repos.txt', base), ('repos-local.txt', ['different/core'])], root)
    assert core.parse_repo_entries([('repos-local.txt', ['different/core'])], root) == [('different/core', root/'core', set())]


@pytest.mark.parametrize('entry', ['org/repo[dev', 'org/repo[dev]]', 'org/repo[]'])
def test_invalid_repo_extras(entry):
    with pytest.raises(SystemExit, match='Invalid repo entry'): core._parse_repo_line(entry)


def test_sync_extras_preserves_constraints_markers_and_unrelated_settings():
    text = '''[project]
name = "ws"
dependencies = ['My_Pkg[old]>=1; python_version >= "3.10"', "other[keep]"]
[tool.uv.sources]
My_Pkg = { path = "../somewhere", editable = true }
'''
    for extras in ({'dev', 'test'}, set()):
        text, _, removed = core.sync_ws_pyproject_toml(text, ['my-pkg'], extras={'my-pkg': extras})
        assert removed == []
        data = core.tomllib.loads(text)
        dep, other = data['project']['dependencies']
        req = core.Requirement(dep)
        assert req.extras == extras and str(req.specifier) == '>=1' and str(req.marker) == 'python_version >= "3.10"'
        assert other == 'other[keep]' and len(data['project']['dependencies']) == 2
        assert data['tool']['uv']['sources'] == {'My_Pkg': {'path': '../somewhere', 'editable': True}}


def test_sync_ws_pyproject_prunes_stale_and_renamed_sources():
    text = '''[project]
name = "ws"
dependencies = ["solvecdp[dev]", "oldext", "moved>=1", "pytest>=8", "custom"]
[tool.uv.sources]
solvecdp = { workspace = true }
oldext = { path = "../ext/pkg", editable = true }
moved = { workspace = true }
custom = { git = "https://example.com/custom.git" }'''
    exts = [('newext', '../ext/pkg'), ('moved', '../moved')]
    updated, added, removed = core.sync_ws_pyproject_toml(text, ['solvelink'], externals=exts)
    assert added == ['solvelink', 'newext', 'moved'] and removed == ['solvecdp', 'oldext']
    data = core.tomllib.loads(updated)
    assert data['project']['dependencies'] == ['moved>=1', 'pytest>=8', 'custom', 'solvelink', 'newext']
    assert data['tool']['uv']['sources'] == dict(custom=dict(git='https://example.com/custom.git'),
        solvelink=dict(workspace=True), newext=dict(path='../ext/pkg', editable=True), moved=dict(path='../moved', editable=True))
    assert core.sync_ws_pyproject_toml(updated, ['solvelink'], externals=exts) == (updated, [], [])

@pytest.mark.skipif(os.name == 'nt', reason='Unix shell wrapper test')
def test_rustc_wrapper_preserves_custom_and_migrates_legacy(tmp_path):
    config, script = tmp_path/'.cargo'/'config.toml', tmp_path/'.cargo'/'sccache'
    old_wrap, legacy, wrap = tmp_path/'.cargo'/'rustc-wrapper', tmp_path/'.cargo'/'rustc-lock', tmp_path/'wrap'
    config.parent.mkdir()
    config.write_text(f'[build]\nrustc-wrapper = "{wrap}"\n')
    core._sync_cargo_wrapper(tmp_path)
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
    core._sync_cargo_wrapper(tmp_path, env={'PATH': str(fake_bin)})
    assert not legacy.exists() and not old_wrap.exists()
    assert core.tomllib.loads(config.read_text())['build']['rustc-wrapper'] == str(script)
    assert subprocess.run([str(script), 'hi'], capture_output=True, text=True, check=True).stdout == f'conf={tmp_path/".cargo/sccache.toml"} args=hi'
    sc_data = core.tomllib.loads((tmp_path/'.cargo'/'sccache.toml').read_text())
    assert sc_data['cache'] == {'disk': {'dir': '/tmp/sc'}} and 'AWS_PROFILE' not in script.read_text()

    # Upgrades bare sccache path to wrapper script when workspace sccache.toml exists
    script.unlink()
    config.write_text(f'[build]\nrustc-wrapper = "{sc}"\n')
    core._sync_cargo_wrapper(tmp_path, env={'PATH': str(fake_bin)})
    assert core.tomllib.loads(config.read_text())['build']['rustc-wrapper'] == str(script)
    assert script.exists()


def test_remove_from_pyproject():
    text = '[project]\nname = "uvws"\ndependencies = [\n    "alpha",\n    "mytool",\n]\n\n[tool.uv.workspace]\nmembers = ["alpha", "keep"]\n\n[tool.uv.sources]\nalpha = { workspace = true }\nmytool = { path = "../private/mytool", editable = true }\n'
    content, removed = core.remove_from_pyproject_toml(text, ['Alpha'], ['alpha'])
    assert removed == ['alpha']  # case-insensitive
    assert 'alpha' not in content
    assert '"keep"' in content
    assert 'mytool = { path = "../private/mytool", editable = true }' in content  # path sources survive


def test_sync_ws_members():
    text = '[project]\nname = "ws"\n\n[tool.uv.workspace]\nmembers = ["./*", "nested/pkg"]\nexclude = ["_priv", "rustonly"]\n\n[tool.fastws]\nexclude = ["skipme"]\n'
    assert core._is_placeholder('{repo}') and not core._is_placeholder('good')
    updated, added, removed = core.sync_ws_members_toml(text, ['good', 'skipme', '_priv'])
    ws = core.tomllib.loads(updated)['tool']['uv']['workspace']
    assert ws == {'members': ['nested/pkg', 'good']}
    assert added == ['good'] and removed == ['./*']
    assert core.sync_ws_members_toml(updated, ['good', 'skipme', '_priv']) == (updated, [], [])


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


def test_sync_cargo_patches_generates_and_preserves():
    root = core.Path('/ws')
    crate1_d, helper_d, family_d = root/'crate1', root/'helper', root/'family'
    crate1 = core.tomllib.loads('[package]\nname = "crate1"\nversion = "0.1.0"\n[dependencies]\nfamily = { git = "https://example.com/family" }\n[dev-dependencies]\nfamily-sub = { version = "0.1" }\n')
    helper = core.tomllib.loads('[package]\nname = "helper"\nversion = "0.1.0"\n')
    family = core.tomllib.loads('[package]\nname = "family"\nversion = "0.1.0"\npublish = false\n[workspace]\nmembers = ["sub"]\n[workspace.dependencies]\nhelper = "0.1"\ncrate1 = { path = "../crate1", version = "0.1" }\n')
    family_sub = core.tomllib.loads('[package]\nname = "family-sub"\nversion = "0.1.0"\n')
    crates = {'crate1': crate1_d, 'helper': helper_d, 'family': family_d, 'family-sub': family_d/'sub'}
    desired = core.cargo_desired_patches([crate1, helper, family, family_sub], crates, root_manifests=[crate1, helper, family])

    before = f'[term]\nquiet = true\n\n[patch.crates-io]\nforeign = {{ path = "/elsewhere/foreign" }}\ngone = {{ path = "{root}/gone" }}\n\n[unstable]\nchecksum-freshness = true\n'
    rendered, added, removed = core.sync_cargo_patches_toml(before, desired, root, root/'.cargo', root_dir=True)
    data = core.tomllib.loads(rendered)
    cio = data['patch']['crates-io']
    assert set(cio) == {'foreign', 'family-sub', 'helper'}  # only crates that a local manifest requires from crates.io; `crate1` is required by path
    assert cio['foreign']['path'] == '/elsewhere/foreign'  # entries pointing outside the root are kept as-is
    assert cio['family-sub']['path'] == str(family_d/'sub')  # required as a dev-dependency
    assert cio['helper']['path'] == str(helper_d)  # required in `[workspace.dependencies]`
    assert data['patch']['https://example.com/family']['family']['path'] == str(family_d)  # git deps on local crates get their URL table, published or not
    assert data['term']['quiet'] is True  # other sections untouched
    assert set(added) == {'family', 'family-sub', 'helper'} and removed == ['gone']
    assert data['unstable'] == {'root-dir': str(root), 'checksum-freshness': True}
    assert core.sync_cargo_patches_toml(rendered, desired, root, root/'.cargo') == (rendered, [], [])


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
    data, _, _ = core.merge_pnpm_workspace(data, ['app'], root, ws_shared2, toolchain=tc)
    assert data['overrides'] == dict(keep='1.0.0', vite='npm:@voidzero-dev/vite-plus-core@8.3.8000', vitest='5.1.0')
    assert data['minimumReleaseAgeExclude'] == ['vite-plus', '@voidzero-dev/vite-plus-*', 'vitest', '@vitest/*', 'custom-pkg']

    pkg = dict(name='local', workspaces=['stale'], devDependencies={'keep': '1'})
    out = core.merge_ws_package_json(pkg, {'packageManager': 'pnpm@10.34.9'}, toolchain=tc)
    assert 'workspaces' not in out and out['private'] is True
    assert out['devDependencies'] == {'keep': '1', 'vite-plus': '1.8.0'}
    assert out['packageManager'] == 'pnpm@10.34.9'

    out = core.merge_ws_package_json(out, {'packageManager': 'pnpm@10.34.9', 'devDependencies': {'vite-plus': '1.7.0'}}, toolchain=tc)
    assert out['devDependencies'] == {'keep': '1', 'vite-plus': '1.7.0'}


def test_sync_build_backend():
    ws = '[project]\nname = "ws"\n\n[tool.uv.config-settings-package]\na = { "maturin.build-args" = ["--features", "x"] }\nb = { metadata-only = "1", custom = "yes" }\ngone = { metadata-only = "1" }\n'
    uv = core.tomllib.loads(core.sync_build_backend_toml(ws, ['a']))['tool']['uv']
    assert uv['no-build-isolation-package'] == ['a']
    assert uv['config-settings-package'] == {'a': {'maturin.build-args': ['--features', 'x'], 'metadata-only': '1'}, 'b': {'custom': 'yes'}}
    ws2 = '[project]\nname = "ws"\n\n[tool.uv]\nno-build-isolation-package = ["a"]\n\n[tool.uv.config-settings-package]\na = { metadata-only = "1" }\n'
    uv = core.tomllib.loads(core.sync_build_backend_toml(ws2, []))['tool']['uv']
    assert uv['no-build-isolation-package'] == [] and 'config-settings-package' not in uv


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

@pytest.mark.asyncio
async def test_repo_sync_info_behind_and_ahead(tmp_path):
    bare, d, other = tmp_path/'origin.git', tmp_path/'repo', tmp_path/'other'
    g = mk_repo(d, origin=bare)
    Git(tmp_path, raise_exc=True).clone(str(bare), str(other))
    go = Git(other, raise_exc=True)
    g.remote('set-url', 'origin', 'git@github.com:org/repo.git')
    def push_remote(txt):
        (other/'f.txt').write_text(txt)
        go.add('.')
        go.commit(m=txt)
        go.push('origin', 'main')
        g.fetch(str(bare), 'refs/heads/main:refs/remotes/origin/main')

    spec, br, oid, behind, _ = await core._repo_sync_info(d)
    assert (spec, br, behind) == ('org/repo', 'main', False)
    push_remote('r1')
    _, _, oid2, behind, _ = await core._repo_sync_info(d)
    assert oid2 != oid and behind is True
    g.merge('--ff-only', 'origin/main')
    (d/'local.txt').write_text('l1')
    g.add('.')
    g.commit(m='l1')
    assert (await core._repo_sync_info(d))[3] is False
    push_remote('r2')
    assert (await core._repo_sync_info(d))[3] is True
    g.checkout('-b', 'unpushed')
    assert (await core._repo_sync_info(d))[2:4] == (None, False)
