r"""Workspace projects, Cargo builds and artifact installation.

`Project` is also available from `fastws`. Import standalone Cargo helpers from this module:

```python
from fastws.cargo import Project, cargo, members, sources
```

Cargo command failures raise `subprocess.CalledProcessError` with Cargo's standard error; missing `pyproject.toml` settings raise `ConfigError`.
"""
# - order: 1
# - title: Cargo builds and artifact installation

__all__ = ["Project", "CargoConfig", "build_projects", "project_dirs", "cargo", "members", "sources", "replace", "ConfigError"]

import json, os, re, shlex, shutil, subprocess, sys, sysconfig, tomllib
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from fastcore.basics import partition
from fastcore.meta import delegates
from fastcore.xdg import xdg_cache_home
from fastcore.xtras import Path, dumps_toml, loads_jsonl, write_if_changed
from fastgit import Git
from .venv import Venv

def _install_env():
    "Standalone cargo develop can install into the running Python's prefix without an active venv."
    return Venv.active(required=False) or Venv(sys.prefix)

def _install_binaries(artifacts, dest):
    return [replace(exe, dest/Path(exe).name) for m in artifacts if (exe := m.get('executable'))]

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
        self.dev_features = self.fastws.get('dev-features')
        self.maturin_profile = self.maturin.get('profile')
        self.is_native = self.bin_only or self.py_src is not None
        self.native_binaries = self.fastws.get('native-binaries', False)
        self.generator = self.fastws.get('post-develop-module')

    def develop(
        self,
        *,
        profile:str=None, # Cargo profile; None uses `tool.fastws.dev-profile`, else `'release'`
        features=None, # Cargo features; None uses `tool.fastws.dev-features`
        env:dict=None, # Extra environment variables for Cargo and any post-develop generator
        local:bool=False, # Install the extension in-tree without modifying the installation prefix?
        post:bool=True, # Run any `post-develop-module` generator and copy wheel data?
    ):
        "Build and atomically install a mixed Rust/Python project's extension and opted-in binaries."
        if not self.is_native: raise ConfigError(r'cargo develop requires tool.maturin.python-source')
        binaries = self.bin_only or self.native_binaries
        artifacts = self.build(library=not self.bin_only, binaries=binaries, profile=profile or self.dev_profile, features=features or self.dev_features, env=env)
        if not self.bin_only:
            artifact, = [m for m in artifacts if 'cdylib' in m['target']['crate_types']]
            lib, = [Path(f) for f in artifact['filenames'] if Path(f).suffix in ('.dylib', '.so', '.dll')]
            module = self.maturin.get('module-name', artifact['target']['name'])
            ext = self.py_src/Path(*module.split('.'))
            replace(lib, ext.with_name(ext.name + sysconfig.get_config_var('EXT_SUFFIX')))
        if not local and binaries: _install_binaries(artifacts, _install_env().bin)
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
        profile:str=None, # Cargo profile; None: `tool.maturin.profile`, or Cargo's default
        target:str=None, # Target triple; None: `CARGO_BUILD_TARGET` or the host
        features=None, # Features to enable, as a list or a comma/space-separated string; None: `tool.maturin.features`
        all_features:bool=False, # Enable every feature? `tool.maturin`'s `all-features` also turns this on
        no_default_features:bool=False, # Leave out the default features? `tool.maturin`'s `no-default-features` also turns this on
        for_maturin=False, # Use the macOS linker flags that maturin's own wheel build uses?
        env=None, # Extra environment variables for Cargo
        zig:bool=False, # Build via `cargo zigbuild` for Linux glibc targeting?
        manylinux:str=None, # Target glibc version for `zig`, e.g. `'2_31'` or `'manylinux_2_31'`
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

    @delegates(build, but='library,binaries,for_maturin,env')
    def stage_binaries(self, **kwargs)->list[Path]: # Paths of the staged executables inside `<root>/<tool.maturin.data>/scripts/`
        "Stage Python-free Cargo binaries for a maturin wheel build."
        if self.data is None: raise ConfigError(r'staging native binaries requires tool.maturin.data')
        dest = self.data/'scripts'
        artifacts = self.build(library=False, binaries=True, for_maturin=True, **kwargs)
        if dest.exists(): shutil.rmtree(dest)
        return _install_binaries(artifacts, dest)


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
    return Workspace(start=root).cargo.command(*args, env=env)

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


"""## Workspace builds"""
def _sync_cargo_env(repo: Path) -> dict[str, str] | None:
    "Disable Cargo incremental compilation for clean repos during sync so sccache can cache workspace crates."
    if "CARGO_INCREMENTAL" in os.environ: return None
    if Git(repo).status("--porcelain", mute_errors=True) == "": return {"CARGO_INCREMENTAL": "0"}

def _build_wasm(repo: Path, env: dict|None):
    "Run `cargo wasm` in `repo` through the workspace's configured Cargo, isolated under `<target>/wasm`."
    cmd, cmd_env = _cargo_command("wasm", env=env, root=repo)
    base = cmd_env.get("CARGO_TARGET_DIR")
    target = (repo.resolve() / Path(base).expanduser() if base else repo.resolve() / "target") / "wasm"
    cmd_env["CARGO_TARGET_DIR"] = str(target)
    subprocess.run(cmd, cwd=repo, env=cmd_env, check=True)

def build_projects(native: list[Project], wasm_pkgs, workers: int, *, sync=False):
    "Build native and WASM projects in parallel, deferring WASM packages that need generated assets."
    if not native and not wasm_pkgs: return
    envs = {p: _sync_cargo_env(p.root) for p in {*wasm_pkgs, *native}} if sync else {}
    deferred, ready = partition(wasm_pkgs, lambda p: p in native and bool(p.generator))
    def wasm(p): _build_wasm(p.root, env=envs.get(p))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        jobs = [ex.submit(wasm, p) for p in ready]
        jobs.extend(ex.submit(p.develop, env=envs.get(p), post=False) for p in native)
        for job in jobs: job.result()
        for p in native: p.post_develop(env=envs.get(p))
        list(ex.map(wasm, deferred))

class CargoConfig:
    def __init__(self, ws):
        self.ws, self.root = ws, ws.root
        self.dir = self.root/".cargo"
        self.script, self.conf = self.dir/"sccache", self.dir/"sccache.toml"
        self.config = self.dir/"config.toml"

    @cached_property
    def doc(self): return self.config.read_toml() if self.config.exists() else {}

    @cached_property
    def dirs(self) -> list[Path]:
        "Cargo roots, independent of Python project membership."
        return [d for d in project_dirs(self.root, "Cargo.toml") if not d.name.startswith((".", "_"))]

    def command(self, *args, env=None):
        environment = os.environ | (env or {})
        cfg = self.ws.config
        configured = cfg.get('cargo')
        executable = str(self.root/Path(configured).expanduser()) if configured else 'cargo'
        if 'cargo-target-dir' in cfg: environment.setdefault('CARGO_TARGET_DIR', str(self.root/Path(cfg['cargo-target-dir']).expanduser()))
        environment['CARGO'] = executable
        return [executable, *args], environment

    @property
    def _wrapper(self): return self.doc.get("build", {}).get("rustc-wrapper")

    def sync_wrapper(self, env=None):
        old = self._wrapper
        changed = self._set_wrapper(env)
        if old != self._wrapper: self._save()
        return changed

    def _save(self): write_if_changed(self.config, dumps_toml(self.doc))

    def sync(self, root_dir=False):
        self._set_wrapper(None)
        if root_dir or 'root-dir' in self.doc.get('unstable', {}): self.doc.setdefault('unstable', {})['root-dir'] = str(self.root)
        self.doc.setdefault('term', {}).setdefault('quiet', True)
        changes = self._patches()
        self._save()
        return changes

    def _local(self, spec):
        return isinstance(spec, dict) and (p := spec.get("path")) and (self.dir/Path(p).expanduser()).resolve().is_relative_to(self.root)

    def _desired_patches(self):
        "Patch crates.io dependencies in roots and nested members unless they specify a path, Git source, alternate registry or workspace inheritance. Only root manifests supply Git patches."
        roots = _read_manifests(self.dirs)
        members = (m for d,data in roots.items() for m in project_dirs(d, "Cargo.toml", data.get("workspace", {}).get("members", [])) if m not in roots)
        manifests = roots | _read_manifests(members)
        crates = {pkg["name"]:d for d,data in manifests.items() if "name" in (pkg := data.get("package", {}))}
        for d,data in manifests.items():
            for section in (data, *data.get("target", {}).values()):
                for k in ("dependencies", "build-dependencies"): yield from _cargo_patches(section.get(k, {}), crates, git=d in roots)
                yield from _cargo_patches(section.get("dev-dependencies", {}), crates)
            yield from _cargo_patches(data.get("workspace", {}).get("dependencies", {}), crates)

    def _patches(self):
        "Keep patches outside the workspace, even if a local crate has the same name."
        old = {u:e for u,e in self.doc.get("patch", {}).items() if isinstance(e, dict)}
        tables = {}
        for url, entries in old.items():
            if foreign := {n:s for n,s in entries.items() if not self._local(s)}: tables[url] = foreign
        for url, name, path in self._desired_patches():
            tables.setdefault(url, {}).setdefault(name, {"path": str(path)})
        tables = {u:dict(sorted(e.items())) for u,e in tables.items()}
        if tables: self.doc["patch"] = tables
        else: self.doc.pop("patch", None)
        before = {n for entries in old.values() for n in entries}
        after = {n for entries in tables.values() for n in entries}
        return sorted(after-before), sorted(before-after)

    def _sync_cache(self, sccache, env):
        original = self.conf.read_text() if self.conf.exists() else ""
        new = _render_sccache_config(self.root, original)
        if original == new: return False
        self.conf.write_text(new)
        subprocess.run([sccache, "--stop-server"], env=(os.environ if env is None else env) | {"SCCACHE_CONF": str(self.conf)},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if self.script.exists(): self.script.touch()  # invalidate Cargo's cached .rustc_info.json
        return True

    def _set_wrapper(self, env):
        "Configure Cargo's rustc-wrapper without touching patches."
        current = self._wrapper
        legacy = self.dir/"rustc-wrapper", self.dir/"rustc-lock"
        if current and current not in map(str, legacy) and Path(current).name.lower() not in ("sccache", "sccache.exe"): return False
        for p in legacy: p.unlink(missing_ok=True)
        path_env = (env or os.environ).get("PATH")
        if not (sccache := shutil.which("sccache", path=path_env)):
            print("⚠️  sccache not found; Rust builds won't use compiler caching. Run ws-setup to install it.")
            if current: del self.doc["build"]["rustc-wrapper"]
            return False
        self.dir.mkdir(parents=True, exist_ok=True)
        changed = self._sync_cache(sccache, env)
        if os.name == "nt":
            self.script.unlink(missing_ok=True)
            wrapper = sccache
        else:
            lines = ["#!/bin/sh", f"export SCCACHE_CONF={shlex.quote(str(self.conf))}"]
            cmd = f'{shlex.quote(sccache)} "$@"'
            if self.ws.config.get("timing-lock") and shutil.which("flock", path=path_env):
                lines.append("flock -s /tmp/aai-ws-timing.gate true")
                cmd = f"flock -s /tmp/aai-ws-timing.lock {cmd}"
            lines.append(f"exec {cmd}")
            if write_if_changed(self.script, "\n".join(lines) + "\n"):
                self.script.chmod(0o755)
                changed = True
            wrapper = str(self.script)
        if current == wrapper: return changed
        self.doc.setdefault("build", {})["rustc-wrapper"] = wrapper
        return True

    def update(self, workers: int):
        "Float each member crate's Cargo.lock to latest matching versions, in parallel; prints what moved."
        _rustup_update(self.root)
        cmd, env = self.command("update")
        def upd(d):
            return d.name, subprocess.run(cmd, env=env, cwd=d, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for name,res in ex.map(upd, self.dirs):
                if res.returncode: print(f"⚠️  {name}: cargo update failed\n{res.stdout}")
                elif lines := [l for l in res.stdout.splitlines() if l.lstrip().startswith(("Updating ", "Adding ", "Removing ")) and "crates.io index" not in l]:
                    print(f"{name}:\n" + "\n".join(lines))

def _rustup_update(root: Path):
    "Update the stable Rust toolchain when rustup is installed, and no root toolchain pin exists."
    if not (rustup := shutil.which("rustup")): return
    if any((root/f).exists() for f in ("rust-toolchain.toml", "rust-toolchain")): return
    res = subprocess.run([rustup, "update", "stable"], capture_output=True, text=True)
    if res.returncode: print(f"⚠️  rustup update stable failed\n{((res.stdout or '') + (res.stderr or '')).strip()}")
    elif out := (res.stdout or "").strip(): print(out)

def _read_manifests(dirs):
    manifests = {}
    for d in dirs:
        try: manifests[d] = (d/"Cargo.toml").read_toml()
        except tomllib.TOMLDecodeError: continue
    return manifests

def _cargo_patches(deps, crates, *, git=False):
    "Yield (source, name, path) for dependencies redirected to workspace checkouts."
    for name, spec in deps.items():
        source = "crates-io"
        if isinstance(spec, dict):
            name = spec.get("package", name)
            if git and (url := spec.get("git")): source = url
            elif {"path", "git", "registry", "workspace"} & spec.keys(): continue
        elif not isinstance(spec, str): continue
        if name in crates: yield source, name, crates[name]

def _sccache_disk_dir() -> Path: return Path(d).expanduser() if (d := os.environ.get("SCCACHE_DIR")) else xdg_cache_home()/"sccache"

def _render_sccache_config(root: Path, content: str) -> str:
    "Return local-disk sccache TOML config with `root` in `basedirs` and `[cache.disk]`, removing legacy R2 sections."
    doc = tomllib.loads(content) if content else {}
    basedirs = doc.setdefault("basedirs", [])
    ws_str = str(root.resolve())
    if ws_str not in basedirs: basedirs.append(ws_str)
    cache = doc.setdefault("cache", {})
    cache.pop("multilevel", None)
    cache.pop("s3", None)
    if "disk" not in cache: cache["disk"] = dict(dir=str(_sccache_disk_dir()), size=10737418240)
    return dumps_toml(doc)

def project_dirs(root: Path, manifest="", members=("*",)) -> list[Path]:
    "Expand member patterns into unique directories, optionally requiring a manifest."
    dirs = dict.fromkeys(d for pat in members for d in sorted(root.glob(pat)))
    return [d for d in dirs if d.is_dir() and (not manifest or (d/manifest).is_file())]

