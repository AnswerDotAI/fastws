"Python virtual environments used by workspace and Cargo installs."
import importlib.metadata, importlib.util, json, os, subprocess, sys, tomllib, urllib.parse, urllib.request
from fastcore.xtras import Path, read_config_file, write_if_changed
from packaging.utils import canonicalize_name

_CLEAN_ENV_VARS = ("UV_PROJECT_ENVIRONMENT", "UV_PROJECT", "UV_WORKING_DIR", "UV_CONSTRAINT", "PIP_CONSTRAINT", "PYTHONNOUSERSITE", "RUSTYGATE_ENV_DIR", "JUPYGATE_ENV_DIR")

_ACTIVATE_CLEAN = r"""
# fastws clean-env: isolate from ambient production constraints and prior venv PATH
_FASTWS_PREV_VENV="${_FASTWS_PREV_VENV%/}"
if [ -n "${_FASTWS_PREV_VENV-}" ] && [ "$_FASTWS_PREV_VENV" != "$VIRTUAL_ENV" ]; then
    _p=":$PATH:"
    while [ "${_p#*:"$_FASTWS_PREV_VENV/bin":}" != "$_p" ]; do
        _p="${_p%%:"$_FASTWS_PREV_VENV/bin":*}:${_p#*:"$_FASTWS_PREV_VENV/bin":}"
    done
    _p="${_p#:}"; PATH="${_p%:}"; export PATH; unset _p
fi
unset _FASTWS_PREV_VENV PIP_CONSTRAINT UV_CONSTRAINT PYTHONNOUSERSITE RUSTYGATE_ENV_DIR JUPYGATE_ENV_DIR
hash -r 2>/dev/null || true
"""

def _uv_sets_editable_mode(root: Path) -> bool:
    "True when uv's config already defines `editable_mode` under `config-settings` (passing `-C` again duplicates it into a list)."
    cfg_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home()/".config")).expanduser()
    proj_cfg = (root/"uv.toml", ()) if (root/"uv.toml").exists() else (root/"pyproject.toml", ("tool", "uv"))
    for p, path in (proj_cfg, (cfg_dir/"uv/uv.toml", ())):
        if not p.exists(): continue
        try: data = p.read_toml()
        except tomllib.TOMLDecodeError: continue
        for k in path: data = data.get(k, {})
        if "editable_mode" in (data.get("config-settings") or {}) or "editable_mode" in (data.get("pip", {}).get("config-settings") or {}): return True
    return False

def _editable_path(dist):
    if not (raw := dist.read_text("direct_url.json")): return
    data = json.loads(raw)
    if not data.get("dir_info", {}).get("editable"): return
    url = data.get("url", "")
    if url.startswith("file://"): return Path(urllib.request.url2pathname(urllib.parse.urlparse(url).path)).resolve()

class Venv:
    "A virtual environment, including one that setup is about to create."
    def __init__(self, path): self.path = Path(path).expanduser().resolve()

    @classmethod
    def active(cls, root=None, required=True):
        "Use VIRTUAL_ENV or the running interpreter's venv. Refuse a mismatch with an existing workspace .venv."
        if env := os.environ.get("VIRTUAL_ENV"): venv = cls(env)
        elif sys.prefix != sys.base_prefix: venv = cls(sys.prefix)
        elif not required: return
        else:
            hint = root/".venv" if root and (root/".venv").is_dir() else "the workspace venv"
            raise SystemExit(f"No active virtual environment: activate {hint} first.")
        if root and (ws_venv := root/".venv").is_dir() and ws_venv.resolve() != venv.path:
            raise SystemExit(f"Active venv ({venv.path}) differs from {ws_venv.resolve()}: activate {ws_venv} first.")
        return venv

    @property
    def bin(self): return self.path/("Scripts" if os.name == "nt" else "bin")
    @property
    def python(self): return self.bin/("python.exe" if os.name == "nt" else "python")
    @property
    def site_packages(self):
        dirs = sorted(self.path.glob("lib/python*/site-packages")) + sorted(self.path.glob("Lib/site-packages"))
        return dirs[0] if dirs else None

    @property
    def system_site_packages(self):
        cfg = read_config_file(self.path/'pyvenv.cfg', sectionless=True, interpolation=None)
        return cfg.get('include-system-site-packages', '').lower()=='true'

    def owned_editables(self, projects):
        "Names installed as editables from the corresponding (name, directory) pairs."
        if not projects or not (site := self.site_packages): return []
        installed = {}
        for dist in importlib.metadata.distributions(path=[str(site)]):
            if name := dist.name: installed.setdefault(canonicalize_name(name), dist)
        return [name for name,d in projects if (dist := installed.get(canonicalize_name(name))) and _editable_path(dist)==d.resolve()]

    def install(self, root, projects, upgrade=False):
        "Install workspace projects as editables with pip or uv."
        from .build_backend import METADATA_ONLY
        py = str(self.python)
        specs = [f"{d}[{','.join(sorted(extras))}]" if extras else str(d) for _, d, extras in projects]
        if self.system_site_packages:
            editables = [arg for spec in specs for arg in ("-e", spec)]
            return subprocess.run([py, "-m", "pip", "install", "-C", f"{METADATA_ONLY}=1", "-C", "editable_mode=compat", *editables], cwd=root, check=True)
        cmd = ["uv", "pip", "install", "--python", py]
        if not _uv_sets_editable_mode(root): cmd += ["-C", "editable_mode=compat"]
        if upgrade: cmd.append("-U")
        if (overrides := root/"overrides.txt").is_file(): cmd += ["--overrides", str(overrides)]
        backend_pkgs = sorted({name for name, d, _ in projects
            if (d/"pyproject.toml").read_toml().get("build-system", {}).get("build-backend") == "fastws.build_backend"})
        if backend_pkgs:
            use_no_iso = self.path == Path(sys.prefix).resolve() and importlib.util.find_spec("maturin") is not None
            for pkg in backend_pkgs:
                cmd += ["--config-settings-package", f"{pkg}:{METADATA_ONLY}=1"]
                if use_no_iso: cmd += ["--no-build-isolation-package", pkg]
        # uv forces a reinstall for each source tree passed directly on the command line.
        return subprocess.run(cmd + ["-r", "-"], input="".join(f"-e {spec}\n" for spec in specs), text=True, cwd=root, check=True)

    def uninstall(self, names):
        py = str(self.python)
        cmd = [py, "-m", "pip", "uninstall", "-y", *names] if self.system_site_packages else ["uv", "pip", "uninstall", "--python", py, *names]
        subprocess.run(cmd, check=True)

    def write_pytest_pth(self):
        if site := self.site_packages:
            write_if_changed(site/"_fastws_pytest.pth", 'import os; os.environ.setdefault("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")\n')

    def child_env(self) -> dict:
        "Clean child environment for `ws_setup`: activates this venv, strips prior venv `bin` from `PATH`, and clears inherited constraints."
        bindir = self.bin
        env = {k: v for k, v in os.environ.items() if k not in _CLEAN_ENV_VARS}
        env["VIRTUAL_ENV"] = str(self.path)
        drop = {bindir.resolve()}
        if cur := os.environ.get("VIRTUAL_ENV"): drop.add(Venv(cur).bin.resolve())
        rest = [p for p in env.get("PATH", "").split(os.pathsep) if p and Path(p).expanduser().resolve() not in drop]
        env["PATH"] = os.pathsep.join([str(bindir), *rest])
        return env

    def patch_activate(self):
        "Patch `<venv>/bin/activate` so sourcing it clears inherited constraints and prior unactivated venv PATH."
        act = self.path/"bin"/"activate"
        if not act.is_file(): return
        text = act.read_text()
        if "# fastws clean-env:" in text: return
        text = text.replace("deactivate nondestructive", '_FASTWS_PREV_VENV="${VIRTUAL_ENV-}"\ndeactivate nondestructive', 1)
        act.write_text(text.rstrip() + "\n" + _ACTIVATE_CLEAN.lstrip())
