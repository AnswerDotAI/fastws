r"""Workspace projects, Cargo builds and artifact installation.

`Project` is also available from `fastws`. Import standalone Cargo helpers from this module:

```python
from fastws.cargo import Project, cargo, members, sources
```

Cargo command failures raise `subprocess.CalledProcessError` with Cargo's standard error; missing `pyproject.toml` settings raise `ConfigError`.
"""
# - order: 1
# - title: Cargo builds and artifact installation

__all__ = ["Project", "cargo", "members", "sources", "replace", "ConfigError"]

import json, os, re, shutil, subprocess, sys, sysconfig
from fastcore.xtras import Path, loads_jsonl
from .venv import Venv

def _install_env():
    "Standalone cargo develop can install into the running Python's prefix without an active venv."
    return Venv.active(required=False) or Venv(sys.prefix)

class Project:
    """A checkout and its Python and Cargo settings, read once from `pyproject.toml`. `name` is None for checkouts without a Python package or with a template name.

    `develop` installs the extension and opted-in binaries. With `local=True` it installs the extension in-tree without touching `.venv`, for isolated git worktrees. `build` returns Cargo artifacts and `stage_binaries` prepares native binaries for wheels.
    """
    def __init__(self,
        root:str|Path, # Checkout directory (expands `~`)
        extras=(), # Python extras selected in the workspace repo lists
    ):
        self.root = Path(root).expanduser().resolve()
        self.extras = extras
        cfg = self.root/'pyproject.toml'
        pyproject = cfg.read_toml() if cfg.is_file() else {}
        package = pyproject.get('project', {})
        name = package.get('name')
        self.name = name if isinstance(name, str) and name and '{' not in name and '}' not in name else None
        build = pyproject.get('build-system', {})
        self.backend = build.get('build-backend')
        self.dependencies = package.get('dependencies', []) + build.get('requires', [])
        tool = pyproject.get('tool', {})
        self.maturin = tool.get('maturin', {})
        self.fastws = tool.get('fastws', {})
        self.bin_only = self.maturin.get('bindings') == 'bin'
        self.py_src = self.root/self.maturin['python-source'] if 'python-source' in self.maturin else None
        self.data = self.root/data if (data := self.maturin.get('data')) else None
        self.dev_profile = self.fastws.get('dev-profile', 'release')
        self.maturin_profile = self.maturin.get('profile')
        self.is_native = self.bin_only or self.py_src is not None
        self.native_binaries = self.fastws.get('native-binaries', False)
        self.generator = self.fastws.get('post-develop-module')

    def develop(
        self,
        *,
        profile:str=None, # Cargo profile; None uses `tool.fastws.dev-profile`, else `'release'`
        env:dict=None, # Extra environment variables for Cargo and any post-develop generator
        local:bool=False, # Install the extension in-tree without modifying the installation prefix?
        post:bool=True, # Run any `post-develop-module` generator and copy wheel data?
    ):
        "Build and atomically install a mixed Rust/Python project's extension and opted-in binaries."
        if not self.is_native: raise ConfigError(r'cargo develop requires tool.maturin.python-source')
        binaries = self.bin_only or self.native_binaries
        artifacts = self.build(library=not self.bin_only, binaries=binaries, profile=profile or self.dev_profile, env=env)
        if not self.bin_only:
            artifact, = [m for m in artifacts if 'cdylib' in m['target']['crate_types']]
            lib, = [Path(f) for f in artifact['filenames'] if Path(f).suffix in ('.dylib', '.so', '.dll')]
            module = self.maturin.get('module-name', artifact['target']['name'])
            ext = self.py_src/Path(*module.split('.'))
            replace(lib, ext.with_name(ext.name + sysconfig.get_config_var('EXT_SUFFIX')))
        if not local and binaries:
            scripts = _install_env().bin
            for m in artifacts:
                if exe := m.get('executable'): replace(Path(exe), scripts/Path(exe).name)
        if post: self.post_develop(env=env, local=local)

    def post_develop(
        self,
        *,
        env:dict=None, # Extra environment variables for any post-develop generator
        local:bool=False, # Skip copying wheel data into the installation prefix?
    )->bool: # True if a `post-develop-module` generator ran
        "Run any `post-develop-module` generator and copy wheel data into the installation prefix."
        if self.generator:
            gen_env = os.environ | (env or {})
            if local and not self.bin_only and self.py_src: gen_env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(self.py_src), gen_env.get('PYTHONPATH')]))
            subprocess.run([sys.executable, '-m', self.generator], cwd=self.root, env=gen_env, check=True)
        # Editable builds through `build_backend` don't install the wheel's data files, which a wheel install puts under the prefix.
        if not local and self.data and (data := self.data/'data').is_dir():
            venv = _install_env()
            for f in data.rglob('*'):
                if f.is_file(): replace(f, venv.path/f.relative_to(data))
        return bool(self.generator)

    def build(
        self,
        *,
        library=True, # Build the library target?
        binaries=False, # Build the binary targets?
        profile=None, # Cargo profile; None: `tool.maturin.profile`, or Cargo's default
        target=None, # Target triple; None: `CARGO_BUILD_TARGET` or the host
        features=None, # Features to enable, as a list or a string; None: `tool.maturin.features`
        all_features=False, # Enable every feature? `tool.maturin`'s `all-features` also turns this on
        no_default_features=False, # Leave out the default features? `tool.maturin`'s `no-default-features` also turns this on
        for_maturin=False, # Use the macOS linker flags that maturin's own wheel build uses?
        env=None, # Extra environment variables for Cargo
        zig=False, # Build via `cargo zigbuild` for Linux glibc targeting?
        manylinux=None, # Target glibc version for `zig`, e.g. `'2_31'` or `'manylinux_2_31'`
    )->list[dict]: # Cargo `compiler-artifact` JSON records for workspace members
        "Build with Cargo and return the compiler artifacts of the workspace's packages."
        cfg = self.maturin
        cmd, env = _cargo_command('zigbuild' if zig else 'build', '--manifest-path', str((self.root/'Cargo.toml').resolve()),
            '--message-format=json-diagnostic-short', env=env, root=self.root)
        target = _build_target(target, manylinux if zig else None, env)
        if library: cmd.append('--lib')
        if binaries: cmd.append('--bins')
        if profile := profile or self.maturin_profile: cmd += ['--profile', profile]
        if target: cmd += ['--target', target]
        if features := features or cfg.get('features'): cmd += ['--features', features if isinstance(features, str) else ','.join(features)]
        for flag, active in [('all-features', all_features), ('no-default-features', no_default_features)]:
            if active or cfg.get(flag): cmd.append('--' + flag)
        if for_maturin: _maturin_flags(cmd, env, target)
        result = subprocess.run(cmd, cwd=self.root, stdout=subprocess.PIPE, text=True, env=env)
        if log := env.get('FASTWS_CARGO_LOG'):
            with Path(log).expanduser().open('a') as capture: capture.write(result.stdout)
        messages = loads_jsonl(result.stdout, name='cargo')
        pkg_names = {}
        for m in messages:
            if m.get('reason') != 'compiler-message': continue
            mp = m['manifest_path']
            if mp not in pkg_names: pkg_names[mp] = Path(mp).read_toml()['package']['name']
            for line in m['message']['rendered'].splitlines(): print(f'[{pkg_names[mp]}] {line}', file=sys.stderr)
        result.check_returncode()
        workspace = members(self.root)
        return [m for m in messages if m.get('reason') == 'compiler-artifact' and Path(m['manifest_path']) in workspace]

    def stage_binaries(
        self,
        profile:str=None, # Cargo profile; None uses `tool.maturin.profile` or Cargo's default
        target:str=None, # Cargo target triple; None uses `CARGO_BUILD_TARGET` or the host
        features=None, # Features to enable, as a list or comma/space-separated string
        all_features:bool=False, # Enable all Cargo features?
        no_default_features:bool=False, # Disable default Cargo features?
        zig:bool=False, # Build via `cargo zigbuild` for Linux glibc targeting?
        manylinux:str=None, # Target glibc version for `zig`, e.g. `'2_31'` or `'manylinux_2_31'`
    )->list[Path]: # Paths of the staged executables inside `<root>/<tool.maturin.data>/scripts/`
        "Stage Python-free Cargo binaries for a maturin wheel build."
        if self.data is None: raise ConfigError(r'staging native binaries requires tool.maturin.data')
        dest = self.data/'scripts'
        artifacts = self.build(library=False, binaries=True, profile=profile, target=target, features=features,
            all_features=all_features, no_default_features=no_default_features, for_maturin=True, zig=zig, manylinux=manylinux)
        if dest.exists(): shutil.rmtree(dest)
        return [replace(m['executable'], dest/Path(m['executable']).name) for m in artifacts if m.get('executable')]


def cargo(
    root:str|Path, # Working directory for Cargo (expands `~`)
    *args:str, # Arguments passed to the `cargo` executable
    env:dict=None, # Extra environment variables for the Cargo subprocess
)->str: # Standard output from Cargo
    "Run Cargo in the project and return its standard output."
    cmd, env = _cargo_command(*args, env=env, root=Path(root).expanduser())
    return subprocess.run(cmd, cwd=Path(root).expanduser(), env=env, text=True, capture_output=True, check=True).stdout


"""## Helpers"""


def _cargo_command(*args, env, root):
    "One Cargo and optional shared target path for every fastws Cargo call."
    from .core import Workspace
    environment = os.environ | (env or {})
    workspace = Workspace(start=root)
    cfg = workspace.config
    configured = cfg.get('cargo')
    executable = str(workspace.root/Path(configured).expanduser()) if configured else 'cargo'
    if 'cargo-target-dir' in cfg: environment.setdefault('CARGO_TARGET_DIR', str(workspace.root/Path(cfg['cargo-target-dir']).expanduser()))
    environment['CARGO'] = executable
    return [executable, *args], environment


def members(
    root:str|Path, # Project or workspace directory (expands `~`)
)->set[Path]: # `Cargo.toml` paths of the workspace's member packages
    "The manifests of the workspace's member packages."
    return {Path(p['manifest_path']) for p in json.loads(cargo(root, 'metadata', '--no-deps', '--format-version', '1'))['packages']}


def sources(
    root:str|Path, # Project or workspace directory (expands `~`)
)->set[Path]: # Manifest paths and target source files or directories for local packages
    "The manifests, and the target directories or files, of the local packages that the workspace builds: its members and its path dependencies."
    res = set()
    for p in json.loads(cargo(root, 'metadata', '--format-version', '1'))['packages']:
        if p['source'] is not None: continue
        manifest = Path(p['manifest_path'])
        res.add(manifest)
        for t in p['targets']:
            src = Path(t['src_path'])
            res.add(src if src.parent == manifest.parent else src.parent)
    return res


# chkstyle: ignore
def _maturin_flags(cmd, env, target):
    "Match maturin's macOS linker flags so staged binaries and the extension reuse compiled dependencies."
    if not (target.endswith('-apple-darwin') if target else sys.platform == 'darwin'): return
    link_args = ['link-arg=-undefined', 'link-arg=dynamic_lookup']
    if 'CARGO_ENCODED_RUSTFLAGS' in env: flags = env['CARGO_ENCODED_RUSTFLAGS'].split('\x1f') if env['CARGO_ENCODED_RUSTFLAGS'] else []
    elif 'RUSTFLAGS' in env: flags = env['RUSTFLAGS'].split()
    else:
        flags = [arg for flag in link_args for arg in ('-C', flag)]
        cmd += ['--config', 'build.rustflags=' + json.dumps(flags)]
        return
    for flag in link_args:
        if flag not in flags and '-C'+flag not in flags: flags += ['-C', flag]
    env['CARGO_ENCODED_RUSTFLAGS'] = '\x1f'.join(flags)


_MANYLINUX_ALIASES = dict(manylinux2014='2.17', manylinux2010='2.12', manylinux1='2.5')


def _glibc_version(manylinux):
    if not manylinux: return None
    s = str(manylinux).strip().lower()
    if s in _MANYLINUX_ALIASES: return _MANYLINUX_ALIASES[s]
    m = re.fullmatch(r'(?:manylinux_)?(\d+)[_.](\d+)', s)
    return f'{m[1]}.{m[2]}' if m else None


def _build_target(target, manylinux, env):
    t = target or env.get('CARGO_BUILD_TARGET')
    glibc = _glibc_version(manylinux)
    if not glibc: return t
    if not t: t = subprocess.run(['rustc', '--print', 'host-tuple'], capture_output=True, text=True, check=True, env=env).stdout.strip()
    return f'{t}.{glibc}' if '-linux-gnu' in t and not re.search(r'\.\d+\.\d+$', t) else t


def replace(
    source:Path, # Newly built file to copy
    destination:Path, # Target path to replace atomically
)->Path: # `destination`
    "Replace an installed artifact without changing the file held by running processes."
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(f'{destination.name}.{os.getpid()}.tmp')
    shutil.copy2(source, tmp)
    os.replace(tmp, destination)
    return destination


class ConfigError(ValueError):
    "A project's `pyproject.toml` lacks a setting that a command needs."
