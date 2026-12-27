import json, shutil, subprocess, tarfile, pytest, fastws.core as core
from fastws.cargo import Project, _maturin_flags, _build_target
from pathlib import Path


def _mk_proj(root, name, extra=''):
    d = root/name
    d.mkdir()
    (d/'pyproject.toml').write_text(fr'''[project]
name = "{name}"
        {extra}
''')
    return d


def test_build_dependency_selection(tmp_path):
    root = tmp_path/'ws'
    root.mkdir()
    app = _mk_proj(root, 'app', r'''dependencies = ["My.Lib>=1", "unused-wasm"]
[tool.fastws]
js-packages = ["frontend"]''')
    _mk_proj(root, 'my-lib', r'''[build-system]
requires = ["external"]''')
    external = _mk_proj(tmp_path, 'external', r'''dependencies = ["app", "published-only"]''')
    used_wasm = _mk_proj(root, 'used-wasm', r'''[tool.fastws]
wasm-package = { name = "used-wasm-js", path = "wasm/pkg" }''')
    root_wasm = _mk_proj(root, 'root-wasm', r'''[tool.fastws]
wasm-package = { name = "root-wasm-js", path = "wasm/pkg" }''')
    (root_wasm/'package.json').write_text('{"name":"root-wasm-js","version":"0.1.0","private":true}')
    (root_wasm/'wasm'/'pkg').mkdir(parents=True)
    (root_wasm/'wasm'/'pkg'/'package.json').write_text('{"name":"root-wasm-js","version":"0.1.0"}')
    (root/'pnpm-workspace.yaml').write_text('packages:\n  - root-wasm/wasm/pkg\n')
    unused_wasm = _mk_proj(root, 'unused-wasm', r'''[tool.fastws]
wasm-package = { name = "@example/unused-wasm", path = "wasm/pkg" }''')
    _mk_proj(root, 'unrelated')
    (root/'repos.txt').write_text('owner/app\nowner/my-lib\nowner/used-wasm\nowner/root-wasm\nowner/unused-wasm\nowner/unrelated\n')
    (root/'repos-local.txt').write_text(f'owner/external {external}')
    frontend = app/'frontend'
    frontend.mkdir()
    deps = {"@example/assets":"^1", "used-wasm-js":">=0.1.0", "root-wasm-js":">=0.1.0"}
    (frontend/'package.json').write_json(dict(name='app-fe', workspaces=['tools'], dependencies=deps))
    assets = frontend/'tools'/'assets'
    assets.mkdir(parents=True)
    (assets.parent/'package.json').write_text('{"private":true,"workspaces":["assets"]}')
    (assets/'package.json').write_text('{"name":"@example/assets","version":"1.0.0"}')
    ws = core.Workspace(root).members
    assert root_wasm.resolve() in ws.js and (root_wasm/'wasm/pkg').resolve() not in ws.js
    py, packages, graph = core._build_selection(ws, 'APP')
    assert {p.name for p in py} == {'app', 'my-lib', 'external', 'unused-wasm', 'root-wasm'}
    assert set(packages) == {frontend, assets, root_wasm.resolve(), (used_wasm/'wasm/pkg').resolve()}
    assert (unused_wasm/'wasm/pkg').resolve() not in packages
    wasm = {p:w for p,w in ws.wasm.items() if w.link in packages}
    inputs = core._build_inputs(py, ws.nested, [frontend], graph, wasm, root/'pnpm-lock.yaml')
    assert inputs[app] == {app, frontend, assets, root/'pnpm-lock.yaml', used_wasm, used_wasm/'wasm/pkg', root_wasm, root_wasm/'wasm/pkg'}
    assert set(core._build_selection(ws, '@example/unused-wasm')[1]) == {(unused_wasm/'wasm/pkg').resolve()}
    assert set(core._build_selection(ws, '@example/assets')[1]) == {assets}
    with pytest.raises(SystemExit, match='No workspace project'): core._build_selection(ws, 'missing')

    (root/'pnpm-workspace.yaml').write_text('packages: [app/frontend]')
    (app/'pyproject.toml').write_text('[project]\nname = "app"\n')
    assert frontend not in core.Workspace(root).members.js
    (root/'pnpm-workspace.shared.yaml').write_text('packages: [app/frontend]')
    assert frontend in core.Workspace(root).members.js


def _write_cached_vp_shared(root):
    vp = Path(shutil.which('vp')).resolve().parent.parent
    pm = json.loads((vp/'package.json').read_text())['packageManager']
    node_vers = sorted(p.name for p in (vp.parent/'js_runtime'/'node').iterdir() if p.is_dir())
    (root / 'package.json.shared').write_text(json.dumps({'packageManager': pm,
        'devEngines': {'runtime': {'name': 'node', 'version': node_vers[-1]}}}))



def _archive_text(path, suffix):
    with tarfile.open(path) as archive:
        name = next(n for n in archive.getnames() if n.endswith(suffix))
        return archive.extractfile(name).read().decode()


@pytest.mark.skipif(not shutil.which('vp'), reason='JavaScript builds need Vite+ (vp)')
def test_mixed_distributions(tmp_path, capfd):
    app, styles, out = tmp_path/'app', tmp_path/'styles', tmp_path/'.dists'
    for d in app, styles: d.mkdir()
    (tmp_path/'repos.txt').write_text('owner/app')
    lock = tmp_path/'pnpm-lock.yaml'
    lock.write_text('lockfileVersion: "9.0"\npackages:\n  theme@1.0.0: {}\n')
    (app/'pyproject.toml').write_text(r'''[project]
name = "office-app"
version = "0.1.0"
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"
[tool.setuptools]
py-modules = ["office_app"]
[tool.fastws]
js-packages = ["frontend"]
''')
    (app/'office_app.py').write_text('')
    (app/'MANIFEST.in').write_text('include dist/style.txt')
    (styles/'source.txt').write_text('first')
    (styles/'build.js').write_text(r'''const fs = require('node:fs');
const text = fs.readFileSync('source.txt', 'utf8');
if (!fs.existsSync('generated.txt') || fs.readFileSync('generated.txt', 'utf8') !== text) fs.writeFileSync('generated.txt', text);
fs.writeFileSync('_modidx.py', '# generated metadata');
console.log('exported styles');
''')
    (app/'build.js').write_text(r'''const fs = require('node:fs');
fs.mkdirSync('dist', {recursive:true});
const version = fs.readFileSync('../pnpm-lock.yaml', 'utf8').match(/theme@([^\s:]+)/)[1];
fs.writeFileSync('dist/style.txt', fs.readFileSync('../styles/generated.txt', 'utf8') + ':' + version);
console.log('bundled app');
''')
    style_pkg = dict(name='@example/styles', version='0.1.0', files=['generated.txt'], scripts={'build':'node build.js'})
    (styles/'package.json').write_text(json.dumps(style_pkg))
    (app/'package.json').write_text(json.dumps(dict(name='@example/app', version='0.1.0', files=['dist'], dependencies={'@example/styles':'^0.1.0'}, scripts={'build':'node build.js'})))
    (app/'frontend/dist').mkdir(parents=True)
    (app/'frontend'/'package.json').write_text(json.dumps(dict(name='priv-fe', version='0.0.0', private=True,
        scripts={'build': 'node -e "require(\'node:fs\').writeFileSync(\'dist/built.txt\', \'ok\')"'})))
    _write_cached_vp_shared(tmp_path)
    members = core.Workspace(tmp_path).members
    members.js_config.sync(members.js, {})
    def build(): core.ws_build(workspace=str(tmp_path), project='office-app', workers=2)
    build()
    assert capfd.readouterr().out == f'{out}\n'
    sdist, = out.glob('*.tar.gz')
    app_tgz = out/'example-app-0.1.0.tgz'
    styles_tgz = out/'example-styles-0.1.0.tgz'
    assert _archive_text(sdist, 'dist/style.txt') == _archive_text(app_tgz, 'dist/style.txt') == 'first:1.0.0'
    assert set(out.glob('*.tgz')) == {app_tgz, styles_tgz} and (app/'frontend'/'dist/built.txt').read_text() == 'ok'

    # A dependency edit invalidates both generated app distributions, even though dist/ is a build output.
    (styles/'source.txt').write_text('second')
    build()
    assert _archive_text(sdist, 'dist/style.txt') == _archive_text(app_tgz, 'dist/style.txt') == 'second:1.0.0'
    lock.write_text(lock.read_text().replace('1.0.0', '1.0.1'))
    build()
    assert _archive_text(sdist, 'dist/style.txt') == _archive_text(app_tgz, 'dist/style.txt') == 'second:1.0.1'
    before = {p:p.stat().st_mtime_ns for p in out.iterdir()}
    build()
    assert before == {p:p.stat().st_mtime_ns for p in out.iterdir()}

    # pnpm writes its tarball before postpack. A failed attempt must not replace the last successful artifact.
    style_pkg['scripts']['postpack'] = 'node -e "process.exit(2)"'
    (styles/'package.json').write_text(json.dumps(style_pkg))
    with pytest.raises(SystemExit): build()
    assert styles_tgz.stat().st_mtime_ns == before[styles_tgz]
    assert not list(out.glob('.fastws-*'))


@pytest.mark.parametrize('body, diagnostic', [('', ''), ('let unused = 1;', 'warning'), ('compile_error!("broken\u2028message");', 'error')])
def test_build_diagnostics(tmp_path, capfd, monkeypatch, body, diagnostic):
    (tmp_path/'pyproject.toml').write_text('[tool.maturin]\n[tool.fastws]\ncargo = '+json.dumps(shutil.which('cargo'))+'\n')
    monkeypatch.delenv('UV_PROJECT_ENVIRONMENT', raising=False)
    monkeypatch.setenv('VIRTUAL_ENV', str(tmp_path/'.venv'))
    (tmp_path/'Cargo.toml').write_text('[package]\nname = "app"\nversion = "0.1.0"\n[dependencies]\ndep = { path = "dep" }\n')
    (tmp_path/'src').mkdir()
    (tmp_path/'src/lib.rs').write_text('extern crate dep; pub use dep::run;')
    (tmp_path/'dep/src').mkdir(parents=True)
    (tmp_path/'dep/Cargo.toml').write_text('[package]\nname = "dep"\nversion = "0.1.0"\n')
    (tmp_path/'dep/src/lib.rs').write_text(f'pub fn run() {{ {body} }}')
    (tmp_path/'.cargo').mkdir()
    (tmp_path/'.cargo/config.toml').write_text('[term]\nquiet = true\n')
    project = Project(tmp_path)
    if diagnostic == 'error':
        with pytest.raises(subprocess.CalledProcessError): project.build()
    else: assert [m['target']['name'] for m in project.build()] == ['app']
    stderr = capfd.readouterr().err
    if diagnostic: assert f'[dep] dep/src/lib.rs:1:' in stderr and f': {diagnostic}:' in stderr
    else: assert 'lib.rs:' not in stderr


def test_maturin_flags_keep_encoded_arguments_and_avoid_duplicates():
    flags = ['--cfg', 'label="a b"', '-Clink-arg=-undefined']
    env = dict(CARGO_ENCODED_RUSTFLAGS='\x1f'.join(flags), RUSTFLAGS='-C opt-level=3')
    cmd = []
    _maturin_flags(cmd, env, 'aarch64-apple-darwin')
    assert not cmd and env['CARGO_ENCODED_RUSTFLAGS'].split('\x1f') == flags + ['-C', 'link-arg=dynamic_lookup']

def test_build_target():
    t = 'x86_64-unknown-linux-gnu'
    env = dict(CARGO_BUILD_TARGET=t)
    assert _build_target(None, '2_31', env) == _build_target(t, '2.31', {}) == _build_target(t, 'manylinux_2_31', {}) == f'{t}.2.31'
    assert _build_target(t, 'manylinux2014', {}) == f'{t}.2.17'
    assert _build_target(f'{t}.2.17', '2_31', env) == f'{t}.2.17'
    assert _build_target('aarch64-apple-darwin', '2_31', env) == 'aarch64-apple-darwin'
    assert _build_target(t, 'off', {}) == _build_target(t, 'auto', {}) == _build_target(t, 'musllinux_1_2', {}) == t
