r"""Build and install Cargo artifacts for mixed Rust/Python projects.

`fastws.cargo` is not re-exported from `fastws`, so import it explicitly:

```python
from fastws.cargo import build, develop, stage_binaries
```

Cargo command failures raise `subprocess.CalledProcessError` with Cargo's standard error; missing `pyproject.toml` settings raise `ConfigError`.
"""
# - order: 1
# - title: Cargo builds and artifact installation

__all__ = ["develop", "post_develop", "build", "stage_binaries", "cargo", "settings", "members", "sources", "replace", "ConfigError"]

import json, os, re, shutil, subprocess, sys, sysconfig
from fastcore.xtras import Path

"""## Building and installing artifacts

`develop` builds and atomically installs a project's extension and opted-in binaries (`local=True` installs the extension in-tree without touching `.venv`, for isolated git worktrees). `build` and `stage_binaries` compile Cargo artifacts and stage native binaries for wheels.
"""

def develop(
    root:str|Path, # Project directory containing `pyproject.toml` and `Cargo.toml` (expands `~`)
    *,
    profile:str=None, # Cargo profile; None uses `tool.fastws.dev-profile`, else `'release'`
    env:dict=None, # Extra environment variables for Cargo and any post-develop generator
    local:bool=False, # Install the extension in-tree without modifying the active virtual environment?
    post:bool=True, # Run any `post-develop-module` generator and copy wheel data?
):
    "Build and atomically install a mixed Rust/Python project's extension and opted-in binaries."
    root = Path(root).expanduser()
    tool = settings(root)
    cfg = tool['maturin']
    bin_only = cfg.get('bindings') == 'bin'
    if not bin_only and 'python-source' not in cfg: raise ConfigError(r'cargo develop requires tool.maturin.python-source')
    binaries = bin_only or tool.get('fastws', {}).get('native-binaries', False)
    artifacts = build(root, library=not bin_only, binaries=binaries, profile=profile or _dev_profile(root), env=env)
    py_src = None if bin_only else root/cfg['python-source']
    if not bin_only:
        artifact, = [m for m in artifacts if 'cdylib' in m['target']['crate_types']]
        lib, = [Path(f) for f in artifact['filenames'] if Path(f).suffix in ('.dylib', '.so', '.dll')]
        module = cfg.get('module-name', artifact['target']['name'])
        ext = py_src/Path(*module.split('.'))
        replace(lib, ext.with_name(ext.name + sysconfig.get_config_var('EXT_SUFFIX')))
    venv = Path(os.environ.get('VIRTUAL_ENV', sys.prefix))
    if not local:
        scripts = venv/('Scripts' if os.name == 'nt' else 'bin')
        for m in artifacts:
            if binaries and (exe := m.get('executable')): replace(Path(exe), scripts/Path(exe).name)
    if post: post_develop(root, env=env, local=local)


def post_develop(
    root:str|Path, # Project directory containing `pyproject.toml` (expands `~`)
    *,
    env:dict=None, # Extra environment variables for any post-develop generator
    local:bool=False, # Skip copying wheel data into the active virtual environment?
)->bool: # True if a `post-develop-module` generator ran
    "Run any `post-develop-module` generator and copy wheel data into the active venv."
    root = Path(root).expanduser()
    tool = settings(root)
    cfg = tool.get('maturin', {})
    ran = False
    if generator := tool.get('fastws', {}).get('post-develop-module'):
        gen_env = os.environ | (env or {})
        py_src = None if cfg.get('bindings') == 'bin' else (root/cfg['python-source'] if 'python-source' in cfg else None)
        if local and py_src: gen_env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(py_src), gen_env.get('PYTHONPATH')]))
        subprocess.run([sys.executable, '-m', generator], cwd=root, env=gen_env, check=True)
        ran = True
    # Editable builds through `build_backend` don't install the wheel's data files, which a wheel install puts under the prefix.
    if not local and 'data' in cfg:
        venv = Path(os.environ.get('VIRTUAL_ENV', sys.prefix))
        data = root/cfg['data']/'data'
        for f in data.rglob('*'):
            if f.is_file(): replace(f, venv/f.relative_to(data))
    return ran


def build(
    root, # The project directory, whose `tool.maturin` gives the defaults (expands `~`)
    *,
    library=True, # Build the library target?
    binaries=False, # Build the binary targets?
    profile=None, # Cargo profile; None: `tool.maturin.profile`, or Cargo's default
    target=None, # Target triple; None: the host
    features=None, # Features to enable, as a list or a string; None: `tool.maturin.features`
    all_features=False, # Enable every feature? `tool.maturin`'s `all-features` also turns this on
    no_default_features=False, # Leave out the default features? `tool.maturin`'s `no-default-features` also turns this on
    for_maturin=False, # Use the macOS linker flags that maturin's own wheel build uses?
    env=None, # Extra environment variables for Cargo
    zig=False, # Build via `cargo zigbuild` for Linux glibc targeting?
    manylinux=None, # Target glibc version for `zig`, e.g. `'2_31'` or `'manylinux_2_31'`
)->list[dict]: # Cargo `compiler-artifact` JSON records for workspace members
    "Build with Cargo and return the compiler artifacts of the workspace's packages."
    root = Path(root).expanduser()
    cfg = settings(root)['maturin']
    base_env = os.environ | (env or {})
    if zig: target = _zig_target(target, manylinux, base_env)
    cmd = ['zigbuild' if zig else 'build', '--manifest-path', str((root/'Cargo.toml').resolve()), '--message-format=json-diagnostic-short']
    if library: cmd.append('--lib')
    if binaries: cmd.append('--bins')
    if profile := profile or cfg.get('profile'): cmd += ['--profile', profile]
    if target: cmd += ['--target', target]
    if features := features or cfg.get('features'): cmd += ['--features', features if isinstance(features, str) else ','.join(features)]
    for flag, active in [('all-features', all_features), ('no-default-features', no_default_features)]:
        if active or cfg.get(flag): cmd.append('--' + flag)
    extra, maturin_env = _maturin_flags(target, base_env) if for_maturin else ([], None)
    cmd, env = _cargo_command(*cmd, *extra, env=maturin_env or env, root=root)
    result = subprocess.run(cmd, cwd=root, stdout=subprocess.PIPE, text=True, env=env)
    if log := env.get('FASTWS_CARGO_LOG'):
        with Path(log).expanduser().open('a') as capture: capture.write(result.stdout)
    messages = [json.loads(line) for line in result.stdout.splitlines()]
    pkg_names = {}
    for m in messages:
        if m.get('reason') != 'compiler-message': continue
        mp = m['manifest_path']
        if mp not in pkg_names: pkg_names[mp] = Path(mp).read_toml()['package']['name']
        for line in m['message']['rendered'].splitlines(): print(f'[{pkg_names[mp]}] {line}', file=sys.stderr)
    result.check_returncode()
    workspace = members(root)
    return [m for m in messages if m.get('reason') == 'compiler-artifact' and Path(m['manifest_path']) in workspace]


def stage_binaries(
    root:str|Path, # Project directory whose `tool.maturin.data` sets the staging root (expands `~`)
    profile:str=None, # Cargo profile; None uses `tool.maturin.profile` or Cargo's default
    target:str=None, # Cargo target triple; None targets the host
    features=None, # Features to enable, as a list or comma/space-separated string
    all_features:bool=False, # Enable all Cargo features?
    no_default_features:bool=False, # Disable default Cargo features?
    zig:bool=False, # Build via `cargo zigbuild` for Linux glibc targeting?
    manylinux:str=None, # Target glibc version for `zig`, e.g. `'2_31'` or `'manylinux_2_31'`
)->list[Path]: # Paths of the staged executables inside `<root>/<tool.maturin.data>/scripts/`
    "Stage Python-free Cargo binaries for a maturin wheel build."
    root = Path(root).expanduser()
    cfg = settings(root)['maturin']
    if 'data' not in cfg: raise ConfigError(r'staging native binaries requires tool.maturin.data')
    dest = root/cfg['data']/'scripts'
    artifacts = build(root, library=False, binaries=True, profile=profile, target=target, features=features,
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




def settings(
    root:str|Path, # Project directory containing `pyproject.toml` (expands `~`)
)->dict: # Parsed `[tool]` table from `pyproject.toml` (empty dict when absent)
    "Read the project's tool configuration."
    return (Path(root).expanduser()/'pyproject.toml').read_toml().get('tool', {})


def _dev_profile(root):
    return settings(root).get('fastws', {}).get('dev-profile', 'release') if (root/'pyproject.toml').exists() else 'release'


def _cargo_command(*args, env=None, root=None):
    "One Cargo and optional shared target path for every fastws Cargo call."
    from .core import _fastws_cfg, _ws_root
    environment = os.environ | (env or {})
    workspace = _ws_root(start=root)
    cfg = _fastws_cfg(workspace)
    configured = cfg.get('cargo')
    executable = str(workspace/Path(configured).expanduser()) if configured else 'cargo'
    if 'cargo-target-dir' in cfg: environment.setdefault('CARGO_TARGET_DIR', str(workspace/Path(cfg['cargo-target-dir']).expanduser()))
    return [executable, *args], environment | {'CARGO': executable}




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


def _maturin_flags(target, env):
    "Maturin's macOS linker flags without replacing existing compiler flags."
    target = target or env.get('CARGO_BUILD_TARGET')
    if not (target.endswith('-apple-darwin') if target else sys.platform == 'darwin'): return [], None
    link_args = ['link-arg=-undefined', 'link-arg=dynamic_lookup']
    if 'CARGO_ENCODED_RUSTFLAGS' in env: flags = env['CARGO_ENCODED_RUSTFLAGS'].split('\x1f') if env['CARGO_ENCODED_RUSTFLAGS'] else []
    elif 'RUSTFLAGS' in env: flags = env['RUSTFLAGS'].split()
    else:
        flags = [arg for flag in link_args for arg in ('-C', flag)]
        return ['--config', 'build.rustflags=' + json.dumps(flags)], None
    for flag in link_args:
        if flag not in flags and '-C'+flag not in flags: flags += ['-C', flag]
    return [], dict(env, CARGO_ENCODED_RUSTFLAGS='\x1f'.join(flags))


_MANYLINUX_ALIASES = dict(manylinux2014='2.17', manylinux2010='2.12', manylinux1='2.5')


def _glibc_version(manylinux):
    if not manylinux: return None
    s = str(manylinux).strip().lower()
    if s in ('off', 'linux', 'auto'): return None
    if s in _MANYLINUX_ALIASES: return _MANYLINUX_ALIASES[s]
    m = re.fullmatch(r'(?:manylinux_)?(\d+)[_.](\d+)', s)
    return f'{m[1]}.{m[2]}' if m else None


def _host_triple(env=None):
    out = subprocess.run(['rustc', '-vV'], capture_output=True, text=True, check=True, env=env).stdout
    return next(l.split(':', 1)[1].strip() for l in out.splitlines() if l.startswith('host:'))


def _zig_target(target, manylinux, env=None):
    t = target or (env or {}).get('CARGO_BUILD_TARGET')
    glibc = _glibc_version(manylinux)
    if not glibc: return t
    if not t: t = _host_triple(env)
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
