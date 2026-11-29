"Fast workspace tools for multi-repo management."

__all__ = ["ws_setup", "ws_clone", "ws_pull", "ws_status", "ws_branches", "ws_build", "ws_sync", "ws_add", "ws_remove", "cargo_develop", "cargo_stage", "cargo_setup"]

import configparser, fnmatch, json, os, re, shlex, shutil, subprocess, sys, tarfile, time
from pathlib import Path
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, unquote, urlsplit

from fastcore.parallel import parallel_async, parallel_async_gen
from fastcore.script import call_parse
from fastcore.xdg import xdg_cache_home
from fastcore.xtras import dumps_toml, repo_details, write_if_changed
from fastgit import Git
from ghapi.core import EMPTY_TREE_SHA, dep_key
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
import tomllib, yaml

def parse_repo_lines(text: str) -> list[str]:
    "Non-empty, non-comment lines from a repos list."
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]

def _repo_lines(repos_file) -> list[str]:
    p = Path(repos_file)
    if not p.exists(): raise SystemExit(f"File not found: {repos_file}")
    return parse_repo_lines(p.read_text())

def _parse_repo_line(line: str) -> tuple[str, str|None, set[str]]:
    "Split owner/repo[extra,...] and an optional checkout location."
    m = re.fullmatch(r'([^\s\[\]]+)(?:\[([^\[\]]+)\])?(?:\s+(.+))?', line.strip())
    if not m: raise SystemExit(f'Invalid repo entry: {line}')
    repo, extras, loc = m.groups()
    return repo, loc, {canonicalize_name(e.strip()) for e in extras.split(',')} if extras else set()

def _load_repos(repos_file: str = "repos.txt") -> list[str]:
    return [_parse_repo_line(l)[0] for l in _repo_lines(repos_file)] if Path(repos_file).exists() else []

def _local_repos_path(repos_file) -> Path:
    p = Path(repos_file)
    return p.with_name(f'{p.stem}-local{p.suffix}')

def parse_repo_entries(sources: list, root: Path) -> list:
    "Merge `(label, lines)` repo sources against `root`, unioning extras and rejecting conflicting checkout locations."
    res, locations = {}, {}
    for label, lines in sources:
        for line in lines:
            repo, loc, extras = _parse_repo_line(line)
            key = _repo_key(repo)
            if key in res:
                res[key][2].update(extras)
                if loc is None: continue
            d = _resolve_path(root, Path(loc).expanduser()) if loc else root/_repo_dir(repo)
            resolved = d.resolve()
            if key in res and res[key][1].resolve() != resolved: raise SystemExit(f'Conflicting locations for {repo} in {label}')
            if resolved in locations and locations[resolved] != key:
                raise SystemExit(f'Checkout location {d} is shared by {repo} and {locations[resolved]}')
            res.setdefault(key, (repo, d, extras))
            locations[resolved] = key
    return list(res.values())

def _load_repo_entries(repos_file, root: Path) -> list[tuple[str, Path, set[str]]]:
    "Shared and local entries, with extras unioned by repo; conflicting checkout locations are errors."
    sources = [(str(p), _repo_lines(p)) for p in (Path(repos_file), _local_repos_path(repos_file)) if p.exists()]
    return parse_repo_entries(sources, root)

def _repo_dir(repo: str) -> str: return repo.split("/")[-1]

def _resolve_path(root: Path, path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else root/p

def _repo_key(repo: str) -> str: return repo.strip().rstrip("/").removesuffix(".git").casefold()

def _pkg_key(name: str) -> str: return canonicalize_name(name)

def _toml_table(doc, *keys):
    for k in keys: doc = doc.setdefault(k, {})
    return doc

def _ws_root(workspace: str = "", repos_file: str = "repos.txt", pyproject_file: str = "pyproject.toml",
    template_file: str = "pyproject.tmpl") -> Path:
    if workspace: return Path(workspace).expanduser().resolve()
    for env_name in "UV_PROJECT_ENVIRONMENT","VIRTUAL_ENV":
        if not (env := os.environ.get(env_name)): continue
        root = Path(env).expanduser().resolve().parent
        paths = (repos_file, _local_repos_path(repos_file), pyproject_file, template_file)
        if any(_resolve_path(root, p).exists() for p in paths): return root
    return Path.cwd().resolve()

def _parse_github_repo(remote: str) -> str|None:
    u = remote.strip().rstrip("/")
    if not (m := re.search(r"github\.com[:/](.+)$", u)) or m.group(1).count("/") != 1: return None
    owner, repo = repo_details(u)
    return f"{owner}/{repo}" if owner and repo else None

def _normalize_repo(repo: str) -> str:
    repo = repo.strip().rstrip("/").removesuffix(".git")
    if parsed := _parse_github_repo(repo): return parsed
    if re.fullmatch(r"[^/\s]+/[^/\s]+", repo): return repo
    raise SystemExit(f"Invalid repo: {repo}. Expected owner/repo or GitHub URL")

def _ws_cfg(root: Path):
    pyproject = root/"pyproject.toml"
    if not pyproject.exists(): return ["./*"], []
    try: data = pyproject.read_toml()
    except tomllib.TOMLDecodeError: return ["./*"], []
    ws = data.get("tool", {}).get("uv", {}).get("workspace", {})
    members = ws.get("members") or ["./*"]
    exclude = ws.get("exclude") or []
    return members, exclude

def _fastws_cfg(root: Path) -> dict:
    "The `[tool.fastws]` table from the workspace root pyproject.toml (empty when absent)."
    pyproj = root/"pyproject.toml"
    if not pyproj.exists(): return {}
    return pyproj.read_toml().get("tool", {}).get("fastws", {})

def _matches_ws(name: str, pattern: str) -> bool:
    pattern = pattern.strip()
    return any(fnmatch.fnmatch(candidate, normalized) for candidate in (name, f"./{name}") for normalized in (pattern, pattern.removeprefix("./")))

def _project_dirs(root: Path, manifest="", members=("*",), exclude=()) -> list[Path]:
    "Expand member patterns into unique directories, optionally requiring a manifest; exclusions are relative to root."
    dirs = dict.fromkeys(d for pat in members for d in sorted(root.glob(pat)))
    return [d for d in dirs if d.is_dir() and (not manifest or (d/manifest).is_file())
        and not any(_matches_ws(os.path.relpath(d, root), e) for e in exclude)]

def _ws_dirs(root: Path) -> list[Path]:
    members, exclude = _ws_cfg(root)
    return [d for d in _project_dirs(root, exclude=exclude) if not d.name.startswith(".") and any(_matches_ws(d.name, o) for o in members)]

def _root_git_dirs(root: Path) -> list[Path]:
    "Every git checkout directly under `root`, whatever the uv workspace config; `_`-prefixed dirs are private"
    return [d for d in sorted(root.iterdir()) if d.is_dir() and not d.name.startswith((".", "_")) and (d/".git").exists()]

async def _discover_ws_repos(root: Path) -> list[str]:
    exclude = _fastws_cfg(root).get("exclude", [])
    dirs = [d for d in _root_git_dirs(root) if not any(_matches_ws(d.name, e) for e in exclude)]
    async def origin(d):
        url = await Git(d, sync=False).remote("get-url", "origin", mute_errors=True)
        return _parse_github_repo(url) if url else None
    res = [None]*len(dirs)
    async for i, r in parallel_async_gen(origin, dirs, n_workers=32): res[i] = r
    return [r for r in res if r]

def filter_new_repos(existing: list[str], repos: list[str]) -> list[str]:
    "Return entries from `repos` not already present in `existing` (case-insensitively, deduplicating within `repos`)."
    seen = {_repo_key(r) for r in existing}
    missing = []
    for repo in repos:
        if (key := _repo_key(_parse_repo_line(repo)[0])) in seen: continue
        seen.add(key)
        missing.append(repo)
    return missing

def _update_repos_file(repos_path: Path, repos: list[str]) -> list[str]:
    existing = [repo for p in (repos_path, _local_repos_path(repos_path)) for repo in _load_repos(p)]
    missing = filter_new_repos(existing, repos)
    if not missing: return []
    repos_path = _local_repos_path(repos_path)
    content = repos_path.read_text() if repos_path.exists() else ""
    if content and not content.endswith("\n"): content += "\n"
    repos_path.write_text(content + "\n".join(missing) + "\n")
    return missing

def remove_repo_line(text: str, repo: str) -> tuple[str, bool]:
    "Remove lines matching `repo` (case-insensitively) from repos-file `text`, preserving comments; return `(updated_text, removed)`."
    key = _repo_key(repo)
    lines = text.splitlines()
    kept = [l for l in lines if l.startswith("#") or not l.strip() or _repo_key(_parse_repo_line(l.strip())[0]) != key]
    if len(kept) == len(lines): return text, False
    return "\n".join(kept) + ("\n" if kept else ""), True

def _remove_from_repos_file(repos_path: Path, repo: str) -> bool:
    if not repos_path.exists(): return False
    updated, removed = remove_repo_line(repos_path.read_text(), repo)
    if removed: repos_path.write_text(updated)
    return removed

def remove_from_pyproject_toml(text: str, names: list[str], dirs: list[str] = None) -> tuple[str, list[str]]:
    "Remove `names` (deps/sources) and `dirs` (workspace members) from `pyproject.toml` text; return `(updated_text, removed_names)`."
    doc = tomllib.loads(text)
    sources = doc.get("tool", {}).get("uv", {}).get("sources", {})
    deps = list(doc.get("project", {}).get("dependencies", []))
    ws = doc.get("tool", {}).get("uv", {}).get("workspace", {})
    targets = {_pkg_key(n) for n in names}
    removed = sorted({_pkg_key(s) for s in sources if _pkg_key(s) in targets} | {_pkg_key(dep_key(d)) for d in deps if _pkg_key(dep_key(d)) in targets})
    drop_dirs = set(dirs or ())
    cur_members = list(ws.get("members") or [])
    new_members = [m for m in cur_members if m.removeprefix("./") not in drop_dirs]
    if not removed and new_members == cur_members: return text, []
    for k in [k for k in sources if _pkg_key(k) in targets]: del sources[k]
    if removed: _toml_table(doc, "project")["dependencies"] = [d for d in deps if _pkg_key(dep_key(d)) not in targets]
    if new_members != cur_members: _toml_table(doc, "tool", "uv", "workspace")["members"] = new_members
    return dumps_toml(doc), removed

def _remove_from_pyproject(pyproject_path: Path, names: list[str], dirs: list[str] = None) -> list[str]:
    if not pyproject_path.exists(): return []
    updated, removed = remove_from_pyproject_toml(pyproject_path.read_text(), names, dirs=dirs)
    write_if_changed(pyproject_path, updated)
    return removed

def _pyproject_name(path: Path) -> str|None:
    "`[project].name` as written, with any `{placeholder}` slots left in"
    try: data = path.read_toml()
    except tomllib.TOMLDecodeError:
        print(f"Skipping invalid TOML: {path}")
        return None
    name = data.get("project", {}).get("name")
    return name if isinstance(name, str) and name else None

def _is_placeholder(name: str|None) -> bool: return bool(name) and ("{" in name or "}" in name)

def _read_pyproject_name(path: Path) -> str|None:
    "`[project].name`, or None when it is missing or still a template placeholder"
    name = _pyproject_name(path)
    return None if _is_placeholder(name) else name

def _ws_projects(root: Path) -> list[str]:
    return [name for d in (o for o in _ws_dirs(root) if (o/"pyproject.toml").exists())
        if (name := _read_pyproject_name(d/"pyproject.toml"))]

def _external_projects(root: Path, dirs: list[Path]) -> list[tuple[str,str]]:
    "(name, relpath from `root`) for each valid Python project in `dirs`: the dir itself if it is one, else its immediate subdirs"
    res = []
    for d in dirs:
        if not d.is_dir(): continue
        cands = [d] if (d/"pyproject.toml").exists() else [p for p in _project_dirs(d, "pyproject.toml") if not p.name.startswith((".", "_"))]
        for c in cands:
            if name := _read_pyproject_name(c/"pyproject.toml"): res.append((name, os.path.relpath(c, root)))
    return res

def _repo_extras(root: Path, entries) -> dict[str, set[str]]:
    "Package extras selected by the repo lists, including empty selections for removal on sync."
    return {_pkg_key(name): extras for _,d,extras in entries for name,_ in _external_projects(root, [d])}

def _valid_project_dir(d: Path) -> bool: return (d/"pyproject.toml").exists() and bool(_read_pyproject_name(d/"pyproject.toml"))

def sync_ws_members_toml(text: str, candidates: list[str]) -> tuple[str, list[str], list[str]]:
    "Regenerate explicit `tool.uv.workspace.members` in `pyproject.toml` text from valid `candidates`, respecting `[tool.fastws].exclude`."
    doc = tomllib.loads(text)
    ws = doc.get("tool", {}).get("uv", {}).get("workspace", {})
    cur = list(ws.get("members") or [])
    exclude = [e for e in doc.get("tool", {}).get("fastws", {}).get("exclude", []) if isinstance(e, str)]
    kept = [m for m in cur if (any(c in m for c in "*?[") and m not in ("*", "./*")) or "/" in m.removeprefix("./")]
    auto = [name for name in sorted(candidates) if not name.startswith((".", "_")) and not any(_matches_ws(name, e) for e in exclude)]
    new = kept + [d for d in auto if d not in kept]
    stale_ex = not any(any(c in m for c in "*?[") for m in new) and "exclude" in ws
    if new == cur and not stale_ex: return text, [], []
    ws_tbl = _toml_table(doc, "tool", "uv", "workspace")
    ws_tbl["members"] = new
    if stale_ex: del ws_tbl["exclude"]
    return dumps_toml(doc), *_entry_changes(cur, new)

def _sync_ws_members(pyproject_path: Path, root: Path) -> tuple[list[str], list[str]]:
    "Regenerate explicit `tool.uv.workspace.members` from valid top-level Python projects, respecting `[tool.fastws].exclude`."
    if not pyproject_path.exists(): return [], []
    candidates = [d.name for d in sorted(root.iterdir()) if d.is_dir() and _valid_project_dir(d)]
    updated, added, removed = sync_ws_members_toml(pyproject_path.read_text(), candidates)
    write_if_changed(pyproject_path, updated)
    return added, removed

def _init_ws_pyproject(path: Path, python: str = f"{sys.version_info.major}.{sys.version_info.minor}") -> bool:
    if path.exists(): return False
    major,minor = map(int, python.split(".")[:2])
    name = re.sub(r"[^a-z0-9]+", "-", path.parent.name.casefold()).strip("-") or "workspace"
    path.write_text(f'''[project]
name = "{name}"
version = "0.0.1"
requires-python = ">={major}.{minor},<{major}.{minor+1}"
dependencies = []

[tool.uv.workspace]
members = []
''')
    return True

def sync_ws_pyproject_toml(text: str, projects: list[str], externals: list[tuple] = None,
    extras: dict[str, set] = None) -> tuple[str, list[str]]:
    "Update workspace `pyproject.toml` text with `projects`, `externals`, and `extras`; return `(updated_text, added)`."
    doc = tomllib.loads(text)
    sources = doc.get("tool", {}).get("uv", {}).get("sources", {})
    source_keys = {_pkg_key(proj) for proj in sources}
    missing = [proj for proj in projects if _pkg_key(proj) not in source_keys]
    ext_missing = [(n,p) for n,p in (externals or []) if _pkg_key(n) not in source_keys]
    if missing or ext_missing:
        src_tbl = _toml_table(doc, "tool", "uv", "sources")
        for proj in missing: src_tbl[proj] = {"workspace": True}
        for n,p in ext_missing: src_tbl[n] = {"path": p, "editable": True}
    cur_deps = list(doc.get("project", {}).get("dependencies", []))
    deps = list(cur_deps)
    dep_keys = {_pkg_key(dep_key(dep)) for dep in deps}
    for proj in projects + [n for n,_ in (externals or [])]:
        if _pkg_key(proj) in dep_keys: continue
        deps.append(proj)
        dep_keys.add(_pkg_key(proj))
    for i,dep in enumerate(deps):
        if (key := _pkg_key(dep_key(dep))) not in (extras or {}): continue
        req = Requirement(dep)
        if {canonicalize_name(e) for e in req.extras} == extras[key]: continue
        req.extras = extras[key]
        deps[i] = str(req)
    if not (missing or ext_missing) and deps == cur_deps: return text, []
    if deps != cur_deps: _toml_table(doc, "project")["dependencies"] = deps
    return dumps_toml(doc), missing + [n for n,_ in ext_missing]

def _sync_ws_pyproject(pyproject_path: Path, template_path: Path, projects: list[str], externals: list[tuple] = None,
    extras: dict[str, set] = None) -> list[str]:
    if not pyproject_path.exists():
        if template_path.exists(): shutil.copyfile(template_path, pyproject_path)
        else: _init_ws_pyproject(pyproject_path)
    updated, added = sync_ws_pyproject_toml(pyproject_path.read_text(), projects, externals=externals, extras=extras)
    write_if_changed(pyproject_path, updated)
    return added

def sync_build_backend_toml(text: str, packages: list[str]) -> str:
    "Update uv's build-isolation and metadata-only settings in `pyproject.toml` text for `packages` using `fastws.build_backend`."
    from .build_backend import METADATA_ONLY
    doc = tomllib.loads(text)
    packages = sorted(set(packages))
    uv = doc.get('tool', {}).get('uv', {})
    cur_iso = list(uv.get('no-build-isolation-package', []))
    cur_cfg = {k: dict(v) for k, v in uv.get('config-settings-package', {}).items() if isinstance(v, dict)}
    pkg_keys = {_pkg_key(p): p for p in packages}
    new_cfg = {}
    for pkg, opts in cur_cfg.items():
        merged = {k: v for k, v in opts.items() if k != METADATA_ONLY}
        if (key := _pkg_key(pkg)) in pkg_keys:
            merged[METADATA_ONLY] = '1'
            new_cfg[pkg_keys[key]] = merged
        elif merged: new_cfg[pkg] = merged
    for pkg in packages: new_cfg.setdefault(pkg, {METADATA_ONLY: '1'})
    if packages == cur_iso and new_cfg == cur_cfg: return text
    if packages != cur_iso: _toml_table(doc, 'tool', 'uv')['no-build-isolation-package'] = packages
    if new_cfg != cur_cfg:
        if new_cfg: _toml_table(doc, 'tool', 'uv')['config-settings-package'] = {pkg: new_cfg[pkg] for pkg in sorted(new_cfg)}
        elif 'config-settings-package' in doc.get('tool', {}).get('uv', {}): del doc['tool']['uv']['config-settings-package']
    return dumps_toml(doc)

def _sync_build_backend(pyproject_path: Path, projects: list[tuple]):
    "Regenerate uv's build-isolation and metadata-only config settings for projects using the fastws backend."
    packages = [name for name, d in projects
        if (d/'pyproject.toml').read_toml().get('build-system', {}).get('build-backend') == 'fastws.build_backend']
    write_if_changed(pyproject_path, sync_build_backend_toml(pyproject_path.read_text(), packages))

def _site_packages(root: Path) -> Path|None:
    envs = []
    if uv_env := os.environ.get("UV_PROJECT_ENVIRONMENT"): envs.append(Path(uv_env))
    envs.append(root/".venv")
    if virtual_env := os.environ.get("VIRTUAL_ENV"): envs.append(Path(virtual_env))
    for env in envs:
        candidates = sorted(env.glob("lib/python*/site-packages")) + sorted(env.glob("Lib/site-packages"))
        if candidates: return candidates[0]
    return None

def _write_pytest_pth(root: Path):
    site = _site_packages(root)
    if not site: return
    pth = site / '_fastws_pytest.pth'
    line = 'import os; os.environ.setdefault("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")\n'
    write_if_changed(pth, line)

async def _clone_one(repo: str, d: Path) -> str|None:
    if d.exists(): return
    try:
        await Git(d.parent, sync=False, raise_exc=True).clone(f"git@github.com:{repo}.git", str(d))
        return f"✓ {d.name}: cloned"
    except subprocess.CalledProcessError as e: return f"✗ {d.name}: {e.stderr.strip()}"

async def _clone_repos(entries, workers):
    async def clone(e): return await _clone_one(e[0], e[1])
    async for _, res in parallel_async_gen(clone, entries, n_workers=workers):
        if res: print(res)
    if missing := [str(d) for _,d,_ in entries if not (d/'.git').exists()]:
        raise SystemExit(f'Could not clone repos (missing Git checkouts): {", ".join(missing)}')

async def _pull_workspace(root: Path):
    if not (root/'.git').exists(): return
    g = Git(root, sync=False, raise_exc=True)
    if await g.rev_parse('--abbrev-ref', '@{upstream}', mute_errors=True, raise_exc=False): await g.pull()

async def _pull_one(d: Path) -> str:
    if not d.exists(): return f"✗ {d.name}: directory not found"
    try:
        out = await Git(d, sync=False, raise_exc=True).pull("-q", "--stat")
        return f"✓ {d.name}" + (f"\n{out}" if out else "")
    except subprocess.CalledProcessError as e: return f"✗ {d}: {e.stderr.strip()}"

async def _pull(dirs: list[Path], workers: int = 64):
    async for _, res in parallel_async_gen(_pull_one, dirs, n_workers=workers): print(res)

def _repo_query(gql, spec: str, branch: str, check_pr: bool):
    if not check_pr: return gql.repo(spec).ref(qualifiedName=f"refs/heads/{branch}").target.oid
    ref, b = json.dumps(f"refs/heads/{branch}"), json.dumps(branch)
    return gql.repo(spec)(
        f'defaultBranchRef {{ name }} ref(qualifiedName: {ref}) {{ target {{ oid }} }} '
        f'pullRequests(headRefName: {b}, states: [OPEN, MERGED], last: 1) {{ nodes {{ number state baseRefName }} }}')

def _parse_remote(res, branch: str) -> tuple[str|None, dict|None]:
    "Extract `(remote_oid, merged_pr)` from a `_repo_query` result."
    if not isinstance(res, dict): return res, None
    oid = ((res.get("ref") or {}).get("target") or {}).get("oid")
    default = (res.get("defaultBranchRef") or {}).get("name")
    nodes = (res.get("pullRequests") or {}).get("nodes") or []
    pr = nodes[0] if nodes else None
    merged = pr if default and branch != default and pr and pr.get("state") == "MERGED" else None
    return oid, merged

async def _remote_heads(refs) -> list[tuple[str|None, dict|None]]:
    "Return `(head_oid, merged_pr)` on GitHub for each `(owner/name, branch, check_pr)`."
    from ghapi.graphql import GhGql
    gql = GhGql()
    res = await gql.batch(_repo_query(gql, s, b, cp) for s, b, cp in refs)
    return [_parse_remote(r, b) for (_, b, _), r in zip(refs, res)]

async def _changed_dirs(dirs: list[Path]) -> tuple[list[Path], list[tuple[Path, str, int, str]]]:
    "Dirs whose GitHub origin has moved past the local tracking ref (plus unchecked dirs), and merged-PR warnings."
    async def info(d):
        try:
            g = Git(d, sync=False, raise_exc=True)
            spec = _parse_github_repo(await g.remote("get-url", "origin"))
            branch = await g.current_branch
            if not spec or not branch: return None
            local = await g.rev_parse(f"origin/{branch}", mute_errors=True, raise_exc=False)
            dref = await g.symbolic_ref("--short", "refs/remotes/origin/HEAD", mute_errors=True, raise_exc=False)
            default = str(dref).removeprefix("origin/") if dref else ""
            return (spec, branch, str(local) or None, branch != default)
        except Exception: return None
    infos = [None]*len(dirs)
    async for i, r in parallel_async_gen(info, dirs, n_workers=32): infos[i] = r
    known = [(d, i) for d, i in zip(dirs, infos) if i]
    unknown = [d for d, i in zip(dirs, infos) if not i]
    if not known: return dirs, []
    remotes = await _remote_heads([(s, b, cp) for _, (s, b, _, cp) in known])
    changed, merged = [], []
    for (d, (_, b, local, _)), (oid, pr) in zip(known, remotes):
        if pr: merged.append((d, b, pr["number"], pr["baseRefName"]))
        if (not local or oid != local) and not (pr and oid is None): changed.append(d)
    return changed + unknown, merged

def _warn_merged(merged):
    for d, branch, num, base in merged:
        print(f"⚠️  {d.name}: on '{branch}' (PR #{num} merged into {base})")

async def _pull_changed(dirs: list[Path], workers: int = 64) -> list:
    merged = []
    try: dirs, merged = await _changed_dirs(dirs)
    except Exception: pass
    await _pull(dirs, workers=workers)
    return merged

def _prepend_path(env: dict, *dirs: Path):
    cur = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
    add = [str(d) for d in dirs if d.is_dir() and str(d) not in cur]
    if add: env["PATH"] = os.pathsep.join(add + cur)

def _setup_tools(root: Path, repos_file: str = "repos.txt", env: dict = None) -> tuple[list[str], dict]:
    "Check workspace toolchain and sccache prerequisites, installing or configuring anything missing."
    env = dict(os.environ if env is None else env)
    which = lambda cmd: shutil.which(cmd, path=env.get("PATH", ""))
    actions = []
    has_rust = bool(_crate_dirs(root))
    wasm_pkgs = _wasm_packages(root, repos_file)
    js_members = _js_dirs(root, repos_file)
    if has_rust or wasm_pkgs:
        if not which("rustup") and (wasm_pkgs or not which("cargo")):
            if os.name == "nt": raise SystemExit("Install rustup from https://rustup.rs, then rerun ws-setup.")
            subprocess.run(["sh", "-c", "curl --proto =https --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable"], env=env, check=True)
            _prepend_path(env, Path(env.get("CARGO_HOME", Path.home()/".cargo"))/"bin")
            actions.append("installed rustup (stable)")
        if rustup := which("rustup"):
            if wasm_pkgs:
                for tool in "rustc", "cargo":
                    p = which(tool)
                    if not (p and os.path.samefile(p, rustup)):
                        print(f"⚠️  {tool} resolves to {p or 'nothing'} rather than rustup; put $HOME/.cargo/bin first on PATH.")
                installed = subprocess.run([rustup, "target", "list", "--installed"], capture_output=True, text=True, env=env, check=True).stdout.splitlines()
                if "wasm32-unknown-unknown" not in installed:
                    subprocess.run([rustup, "target", "add", "wasm32-unknown-unknown"], env=env, check=True)
                    actions.append("added wasm32-unknown-unknown target")
        if has_rust:
            if not which("sccache"):
                if cargo := which("cargo"):
                    subprocess.run([cargo, "install", "sccache", "--locked"], env=env, check=True)
                    actions.append("installed sccache")
                else: print("⚠️  cargo not found; install Rust first, then rerun ws-setup to install sccache.")
            if _sync_sccache_config(root):
                actions.append("configured sccache for SCCACHE_R2")
                if sccache := which("sccache"):
                    subprocess.run([sccache, "--stop-server"], env=env | {"SCCACHE_CONF": str(_sccache_config_path(root))}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if (wrap := root/".cargo/rustc-wrapper").exists(): wrap.touch()  # invalidate Cargo's cached .rustc_info.json
            _sync_cargo_wrapper(root, env=env)
    if js_members:
        if not which("vp"):
            if os.name == "nt": raise SystemExit("Install Vite+ from https://viteplus.dev, then rerun ws-setup.")
            subprocess.run(["sh", "-c", "curl -fsSL https://vite.plus | bash"], env=env, check=True)
            _prepend_path(env, Path.home()/".vite-plus/bin", Path.home()/".local/bin")
            actions.append("installed Vite+ (vp)")
        if vp := which("vp"):
            if any(not ((p := which(t)) and os.path.samefile(p, vp)) for t in ("node", "pnpm")):
                subprocess.run([vp, "env", "on"], env=env, check=True)
                actions.append("enabled Vite+ managed shims")
                for t in ("node", "pnpm"):
                    p = which(t)
                    if not (p and os.path.samefile(p, vp)):
                        print(f"⚠️  {t} still resolves to {p or 'nothing'} rather than vp; put Vite+'s bin dir first on PATH (e.g. ~/.config/vite-plus/env).")
    return actions, env

@call_parse
def ws_setup(
    repo: str = "",  # Workspace repository (owner/repo or GitHub URL) to clone; omit to check/configure an existing workspace
    dest: str = "",  # New workspace directory (must not exist when `repo` is given)
    workspace: str = "",  # Existing workspace root when `repo` is omitted; defaults to active venv parent
    repos_file: str = "repos.txt",  # Repo list used to detect workspace requirements
    python: str = "3.13",  # Python version for a new workspace environment
    workers: int = None,  # Parallel workers for cloning and initial ws-sync; omit to use defaults
):
    "Bootstrap a new workspace, or check and complete missing toolchain and sccache setup on an existing workspace."
    if repo:
        if not dest: raise SystemExit("Destination directory is required when cloning a workspace repository.")
        root = Path(dest).expanduser().absolute()
        if root.exists() or root.is_symlink(): raise SystemExit(f'Destination exists: {root}; run bare `ws-setup` or `ws-sync` for an existing workspace')
        repo = _normalize_repo(repo)
        root.parent.mkdir(parents=True, exist_ok=True)
        Git(root.parent, raise_exc=True).clone(f'git@github.com:{repo}.git', str(root))
        venv = root/'.venv'
        bindir = venv/'bin'
        env = dict(os.environ, VIRTUAL_ENV=str(venv), UV_PROJECT_ENVIRONMENT=str(venv),
            UV_PROJECT=str(root), UV_WORKING_DIR=str(root), PATH=f'{bindir}{os.pathsep}{os.environ["PATH"]}')
        subprocess.run(['uv', 'venv', '--python', python, str(venv)], cwd=root, env=env, check=True)
        subprocess.run(['uv', 'pip', 'install', '--no-config', '--python', str(bindir/'python'), 'fastws-cli>=0.0.14'], cwd=root, env=env, check=True)
        clone = [str(bindir/'ws-clone'), '--repos-file', repos_file]
        if workers: clone += ['--workers', str(workers)]
        subprocess.run(clone, cwd=root, env=env, check=True)
        _, env = _setup_tools(root, repos_file, env=env)
        sync = [str(bindir/'ws-sync'), '--workspace', str(root), '--repos-file', repos_file]
        if workers: sync += ['--workers', str(workers)]
        subprocess.run(sync, cwd=root, env=env, check=True)
        print(f'Workspace ready: {root}\n\nsource {shlex.quote(str(bindir/"activate"))}\ncd {shlex.quote(str(root))}')
        if (root/'aai-coding/SETUP.md').exists(): print('Then ask your coding agent to follow aai-coding/SETUP.md.')
        return
    if dest: raise SystemExit(f'Unexpected destination without repo: {dest}; use --workspace to target an existing workspace')
    root = _ws_root(workspace, repos_file)
    actions, _ = _setup_tools(root, repos_file)
    if actions: print("Setup completed: " + ", ".join(actions))
    else: print(f"Workspace setup up to date: {root}")

def _ws_entries(workspace: str = "", repos_file: str = "repos.txt") -> tuple[Path, list[tuple[str, Path, set[str]]]]:
    root = _ws_root(workspace, repos_file)
    return root, _load_repo_entries(_resolve_path(root, repos_file), root)

def _repo_label(d: Path, root: Path) -> str:
    dr, rr = d.resolve(), root.resolve()
    if dr == rr: return rr.name
    try: return str(dr.relative_to(rr))
    except ValueError: return str(d)

def _count_lines(p: Path) -> int|None:
    if p.is_symlink() or not p.is_file(): return None
    try:
        with p.open("rb") as f:
            head = f.read(8192)
            if b"\x00" in head: return None
            data = head + f.read()
    except OSError: return None
    return len(data.splitlines())

def _parse_numstat(raw: str) -> list[tuple[str, int|None, int|None]]:
    res, parts, i = [], raw.split("\0"), 0
    while i < len(parts):
        if not parts[i]:
            i += 1
            continue
        add_s, del_s, path = parts[i].split("\t", 2)
        if not path and i + 2 < len(parts):
            path = f"{parts[i+1]} -> {parts[i+2]}"
            i += 3
        else: i += 1
        res.append((path, None if add_s == "-" else int(add_s), None if del_s == "-" else int(del_s)))
    return res

def _tracked_str(r: dict) -> str:
    if not (n := len(r["tracked"])): return ""
    s = f"{n} {'file' if n == 1 else 'files'}"
    return f"{s}, +{r['t_add']:,}/-{r['t_del']:,}" if any(a is not None for _, a, _ in r["tracked"]) else s

def _untracked_str(r: dict) -> str:
    if not (n := len(r["untracked"])): return ""
    u = f"{n} untracked"
    return f"{u} (+{r['u_lines']:,})" if any(c is not None for _, c in r["untracked"]) else u

async def _repo_status(d: Path, root: Path, branches: bool, detailed: bool, skip: tuple[str, ...] = ()):
    if not (d/".git").exists(): return None
    g = Git(d, sync=False)
    label = _repo_label(d, root)
    ex = skip if d.resolve() == root.resolve() else ()
    unpushed = (await g.log("--branches", "--not", "--remotes", format="%h %s", mute_errors=True)
        if branches else await g.log("@{upstream}..HEAD", "-1", format="%h %s", mute_errors=True)) or ""
    if not detailed:
        changes = (await (g.status("-s", "-u", mute_errors=True) if ex else g.status("-s", mute_errors=True))) or ""
        if ex and changes:
            changes = "\n".join(l for l in changes.splitlines() if not (l.startswith("?? ") and any(l[3:].strip('"').startswith(s) for s in ex)))
        return (label, changes, unpushed) if (changes or unpushed) else None
    diff_res = await g.diff("HEAD", "--numstat", "--no-ext-diff", "-z", mute_errors=True)
    if diff_res is None: diff_res = await g.diff(EMPTY_TREE_SHA, "--numstat", "--no-ext-diff", "-z", mute_errors=True)
    tracked = _parse_numstat(diff_res.stdout) if diff_res else []
    un_res = await g.ls_files("--others", "--exclude-standard", "-z", mute_errors=True)
    untracked = [(p, _count_lines(d/p)) for p in (un_res.stdout.split("\0") if un_res else [])
                 if p and not (ex and any(p.startswith(s) for s in ex))]
    if not (tracked or untracked or unpushed): return None
    t_add = sum(a for _, a, _ in tracked if a is not None)
    t_del = sum(dl for _, _, dl in tracked if dl is not None)
    u_lines = sum(n for _, n in untracked if n is not None)
    return dict(label=label, tracked=tracked, untracked=untracked, unpushed=unpushed,
                t_add=t_add, t_del=t_del, u_lines=u_lines, total=t_add + t_del + u_lines)

def _top_dir(p: str) -> str:
    p = p.split(" -> ")[-1]
    return f"{p.split('/', 1)[0]}/" if "/" in p else "."

def _repo_hdr(r: dict) -> str:
    parts = [s for s in (_tracked_str(r), _untracked_str(r)) if s]
    return f"\n=== {r['label']}" + (f" ({', '.join(parts)})" if parts else "") + " ==="

def _dir_groups(r: dict) -> list[dict]:
    groups = {}
    def slot(k): return groups.setdefault(k, dict(label=k, tracked=[], untracked=[], unpushed="", t_add=0, t_del=0, u_lines=0))
    for p, a, dl in r["tracked"]:
        g = slot(_top_dir(p))
        g["tracked"].append((p, a, dl))
        if a is not None: g["t_add"] += a
        if dl is not None: g["t_del"] += dl
    for p, n in r["untracked"]:
        g = slot(_top_dir(p))
        g["untracked"].append((p, n))
        if n is not None: g["u_lines"] += n
    for g in groups.values(): g["total"] = g["t_add"] + g["t_del"] + g["u_lines"]
    return sorted(groups.values(), key=lambda g: (-g["total"], -(len(g["tracked"]) + len(g["untracked"])), g["label"].casefold()))

def _print_table(rows: list[dict], branches: bool = False, indent: str = ""):
    if not rows: return
    w_lbl = max(len(r["label"]) for r in rows)
    t_strs = [_tracked_str(r) for r in rows]
    u_strs = [_untracked_str(r) for r in rows]
    p_strs = [(f"{len(r['unpushed'].splitlines())} unpushed" if branches else "unpushed") if r["unpushed"] else "" for r in rows]
    w_t, w_u = max(map(len, t_strs)), max(map(len, u_strs))
    for r, t, u, p in zip(rows, t_strs, u_strs, p_strs):
        cols = [f"{r['label']:<{w_lbl}}"]
        if w_t: cols.append(f"{t:<{w_t}}")
        if w_u: cols.append(f"{u:<{w_u}}")
        if p: cols.append(p)
        print(indent + "  ".join(cols).rstrip())

def _print_dirs(rows: list[dict], branches: bool):
    for r in rows:
        print(_repo_hdr(r))
        _print_table(_dir_groups(r), indent="  ")
        if r["unpushed"]: print(r["unpushed"] if branches else "unpushed commits")

def _print_stat(rows: list[dict], branches: bool):
    for r in rows:
        print(_repo_hdr(r))
        tracked = sorted(r["tracked"], key=lambda x: (x[1] is None, -((x[1] or 0) + (x[2] or 0)), x[0]))
        untracked = sorted(r["untracked"], key=lambda x: (x[1] is None, -(x[1] or 0), x[0]))
        lines = [(("-" if a is None else f"+{a:,}/-{dl:,}"), p) for p, a, dl in tracked]
        lines += [(("?? -" if n is None else f"?? +{n:,}"), p) for p, n in untracked]
        if lines:
            w = max(len(s) for s, _ in lines)
            for s, p in lines: print(f"  {s:>{w}}  {p}")
        if r["unpushed"]: print(r["unpushed"] if branches else "unpushed commits")

async def _branch_line(d: Path, root: Path, expected: str) -> str:
    label = _repo_label(d, root)
    if not d.exists(): return f"⚠️  {label}: directory not found"
    if not (d/".git").exists(): return f"⚠️  {label}: not a git repo"
    branch = (await Git(d, sync=False).branch(show_current=True, mute_errors=True) or "").strip()
    return f"✓ {label}: OK (on {expected})" if branch == expected else f"⚠️  {label}: WARNING (on {branch})"

@call_parse
async def ws_clone(
    repos_file: str = "repos.txt",  # File containing repo list (one per line: owner/repo, plus an optional checkout location)
    workers: int = 16,  # Number of parallel workers
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
):
    "Clone missing repos from the shared and local repo lists."
    _, entries = _ws_entries(workspace, repos_file)
    await _clone_repos(entries, workers)

@call_parse
async def ws_pull(
    repos_file: str = "repos.txt",  # File containing repo list
    workers: int = 64,  # Number of parallel workers
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
):
    "Pull updates for repos whose GitHub origin has moved (all repos when that can't be checked)."
    _, entries = _ws_entries(workspace, repos_file)
    _warn_merged(await _pull_changed([d for _, d, _ in entries], workers))

@call_parse
async def ws_status(
    repos_file: str = "repos.txt",  # File containing repo list
    branches: bool = False,  # Show unpushed commit details
    stat: bool = False,  # Show per-file line counts, including untracked files
    summary: bool = False,  # Show one-line-per-repo summary sorted by changed lines
    dirs: bool = False,  # Show line counts grouped by top-level folder
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
):
    "Show uncommitted changes and optionally unpushed commit details across repos."
    root, entries = _ws_entries(workspace, repos_file)
    rr = root.resolve()
    member_dirs = [d for _, d, _ in entries if d.resolve() != rr]
    skip = tuple(d.resolve().relative_to(rr).as_posix() + "/" for d in member_dirs if d.resolve().is_relative_to(rr))
    repo_dirs = ([root] if (root/".git").exists() else []) + member_dirs
    detailed = stat or summary or dirs
    res = [r for r in await parallel_async(_repo_status, repo_dirs, root, branches, detailed, skip, n_workers=64) if r]
    if not detailed:
        for label, changes, unpushed in res:
            print(f"\n=== {label} ===")
            if changes: print(changes)
            if unpushed: print(unpushed if branches else "unpushed commits")
        return
    res.sort(key=lambda r: (-r["total"], -(len(r["tracked"]) + len(r["untracked"])), r["label"].casefold()))
    if summary: _print_table(res, branches)
    if dirs: _print_dirs(res, branches)
    if stat: _print_stat(res, branches)

@call_parse
async def ws_branches(
    repos_file: str = "repos.txt",  # File containing repo list
    expected: str = "main",  # Expected branch name
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
):
    "Check if all repos are on the expected branch."
    root, entries = _ws_entries(workspace, repos_file)
    for line in await parallel_async(_branch_line, [d for _, d, _ in entries], root, expected, n_workers=64): print(line)

_BUILD_SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", "dist", "build", "target", ".ipynb_checkpoints", ".pytest_cache", ".mypy_cache"}

def _src_mtime(d: Path) -> float:
    "Newest file mtime under `d`, ignoring VCS internals and build outputs"
    newest = 0.0
    for dirpath, dirnames, filenames in os.walk(d):
        dirnames[:] = [o for o in dirnames if o not in _BUILD_SKIP_DIRS and not o.endswith(".egg-info")]
        for f in filenames:
            try: newest = max(newest, os.stat(os.path.join(dirpath, f)).st_mtime)
            except OSError: pass
    return newest

def _sdists_by_pkg(out: Path) -> dict[str, list[Path]]:
    "Existing sdists in `out`, grouped by normalized package name"
    res = {}
    for p in out.glob("*.tar.gz"): res.setdefault(_pkg_key(p.name.removesuffix(".tar.gz").rsplit("-", 1)[0]), []).append(p)
    return res

def _npm_dists_by_pkg(out: Path) -> dict[str, list[Path]]:
    "Existing npm tarballs, identified by their package metadata rather than ambiguous filename prefixes."
    res = {}
    for p in out.glob('*.tgz'):
        with tarfile.open(p) as archive: name = json.load(archive.extractfile('package/package.json'))['name']
        res.setdefault(name, []).append(p)
    return res

def _build_projects(root: Path, repos_file: str) -> list[tuple[str, Path]]:
    "(name, dir) for every Python project ws-sync installs: workspace members plus external checkouts."
    repos_path = _resolve_path(root, repos_file)
    entries = _load_repo_entries(repos_path, root)
    ext_dirs = [d for _,d,_ in entries if d.resolve().parent != root.resolve()]
    res = [(name, d) for d in _ws_dirs(root) if (d/"pyproject.toml").exists() and (name := _read_pyproject_name(d/"pyproject.toml"))]
    res += [(n, _resolve_path(root, p)) for n,p in _external_projects(root, ext_dirs)]
    return list(dict.fromkeys((name, d.resolve()) for name,d in res))

def _dependency_dirs(start: Path, graph: dict) -> set[Path]:
    "The starting directory and its transitive local dependencies."
    seen, todo = set(), [start]
    while todo:
        d = todo.pop()
        if d in seen: continue
        seen.add(d)
        todo.extend(graph[d] - seen)
    return seen

def _build_selection(root: Path, repos_file: str, project: str = None):
    "Python projects, JS metadata and JS dependency graph for the selected mixed-language closure."
    py = _build_projects(root, repos_file)
    wasm_pkgs = _wasm_packages(root, repos_file)
    packages, js_graph = _js_graph(_js_dirs(root, repos_file), wasm_pkgs)
    graph = {d: set(deps) for d,deps in js_graph.items()}
    names = {_pkg_key(n): d for n,d in py}
    for name, d in py:
        data = (d/'pyproject.toml').read_toml()
        deps = data.get('project', {}).get('dependencies', []) + data.get('build-system', {}).get('requires', [])
        graph.setdefault(d, set()).update(names[key] for dep in deps if (key := _pkg_key(dep_key(dep))) in names)
        graph[d].update(j for j in _js_package_specs(d) if j in packages)
    if project is None: return py, packages, js_graph
    matches = {d for n,d in py if _pkg_key(n) == _pkg_key(project)} | {d for d,p in packages.items() if p.get('name') == project}
    if not matches: raise SystemExit(f'No workspace project named {project}')
    if len(matches) > 1: raise SystemExit(f'Ambiguous workspace project {project}: {", ".join(map(str, sorted(matches)))}')
    dirs = _dependency_dirs(matches.pop(), graph)
    return [(n,d) for n,d in py if d in dirs], {d: p for d,p in packages.items() if d in dirs}, {d: deps for d,deps in js_graph.items() if d in dirs}

@contextmanager
def _cli_errors():
    "Exit without a traceback on command failures or missing settings, printing captured stderr and preserving command exit status."
    from .cargo import ConfigError
    try: yield
    except subprocess.CalledProcessError as e:
        if e.stderr: print(e.stderr, file=sys.stderr, end='')
        raise SystemExit(e.returncode) from None
    except ConfigError as e: raise SystemExit(str(e)) from None

@call_parse(pos=['command'])
def cargo_develop(
    command: str = 'develop', # Subcommand name supplied by Cargo
    path: str = '.', # Rust/Python project directory
    profile: str = None, # Cargo profile; default: tool.fastws.dev-profile, or release
    local: bool = False, # Install extension in-tree without modifying the active venv
):
    r"Build and install a mixed Rust/Python project's extension and opted-in binaries."
    from .cargo import develop
    with _cli_errors(): develop(Path(path).resolve(), profile=profile, local=local)

@call_parse(pos=['command'])
def cargo_stage(
    command: str = 'stage', # Subcommand name supplied by Cargo
    path: str = '.', # Rust/Python project directory
    profile: str = '', # Cargo profile; defaults to the maturin profile or dev
    target: str = '', # Cargo target triple
    features: str = '', # Space or comma separated Cargo features
    all_features: bool = False, # Enable all Cargo features
    no_default_features: bool = False, # Disable default Cargo features
    zig: bool = False, # Build via `cargo zigbuild` for Linux glibc targeting
    manylinux: str = '', # Target glibc version for `--zig`, e.g. `2_31` or `manylinux_2_31`
):
    r"Stage Python-free native binaries for maturin wheel builds."
    from .cargo import stage_binaries
    with _cli_errors():
        for dest in stage_binaries(Path(path).resolve(), profile or None, target or None, features,
            all_features, no_default_features, zig=zig, manylinux=manylinux or None): print(f'Staged {dest}')

@call_parse
def ws_build(
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
    out: str = ".dists",  # Output directory for Python sdists and npm tarballs, relative to the workspace root
    repos_file: str = "repos.txt",  # Repo list, for checkouts outside the workspace root
    force: bool = False,  # Rebuild every selected distribution, ignoring existing artifacts
    workers: int = 16,  # Number of parallel workers
    project: str = None,  # Build only this package and its transitive workspace dependencies
):
    "Build Python sdists and npm tarballs, preparing generated JS assets first; unchanged artifacts are skipped and superseded versions pruned."
    root = _ws_root(workspace, repos_file)
    out_path = _resolve_path(root, out)
    out_path.mkdir(parents=True, exist_ok=True)
    wasm_pkgs = _wasm_packages(root, repos_file)
    py, packages, js_graph = _build_selection(root, repos_file, project)
    selected_wasm = {repo: (name, pkg_dir) for repo, (name, pkg_dir) in wasm_pkgs.items()
        if pkg_dir in packages or (repo in packages and packages[repo].get('name') == name)}
    wasm_owner = {pkg_dir: repo for repo, (_, pkg_dir) in selected_wasm.items()}
    existing = {('sdist', n): paths for n,paths in _sdists_by_pkg(out_path).items()}
    existing.update({('npm', n): paths for n,paths in _npm_dists_by_pkg(out_path).items()})
    if selected_wasm:
        _check_rustup(wasm=True)
        from .cargo import develop
        try:
            native_wasm = [repo for repo in selected_wasm if _is_maturin_native(repo)]
            if native_wasm:
                with ThreadPoolExecutor(max_workers=workers) as ex: list(ex.map(develop, native_wasm))
            with ThreadPoolExecutor(max_workers=workers) as ex: list(ex.map(_build_wasm, selected_wasm))
        except subprocess.CalledProcessError as e: raise SystemExit(e.returncode) from None
    wasm_dists = {}
    for repo, (_, pkg_dir) in selected_wasm.items():
        meta = json.loads((pkg_dir/'package.json').read_text())
        if pkg_dir in packages: packages[pkg_dir] = meta
        else: wasm_dists[pkg_dir] = meta
    artifacts = [('sdist', n, d) for n,d in py]
    artifacts += [('npm', p['name'], d) for d,p in packages.items() if p.get('name') and p.get('version') and not p.get('private')]
    artifacts += [('npm', p['name'], d) for d,p in wasm_dists.items() if p.get('name') and p.get('version') and not p.get('private')]
    js_closure = {d: _dependency_dirs(d, js_graph) for d, p in packages.items() if p.get('scripts', {}).get('build')}
    for _, d in py:
        if nested := [j for j in _js_package_specs(d) if j in js_closure]: js_closure[d] = {d}.union(*(js_closure[j] for j in nested))
    lock = root/'pnpm-lock.yaml'
    def _dir_mtime(d):
        t = _src_mtime(d) if d.exists() else 0
        if d in wasm_owner: t = max(t, _src_mtime(wasm_owner[d]))
        if d in selected_wasm and selected_wasm[d][1].exists(): t = max(t, _src_mtime(selected_wasm[d][1]))
        return t
    def stale():
        mtimes = {d: _dir_mtime(d) for d in set(packages) | set(wasm_dists) | {d for _,d in py}}
        lock_mtime = lock.stat().st_mtime if lock.exists() else 0
        for d in js_closure: mtimes[d] = max(mtimes[d], lock_mtime)
        return [(kind, n, d) for kind,n,d in artifacts if force or not (cur := existing.get((kind, _pkg_key(n) if kind == 'sdist' else n)))
            or max(mtimes[p] for p in js_closure.get(d, {d})) > max(p.stat().st_mtime for p in cur)]
    todo = stale()
    if todo:
        build_dirs = [d for d,p in packages.items() if p.get('scripts', {}).get('build')]
        if build_dirs:
            _check_vp()
            try: _build_js(root, workers, dirs=build_dirs if project else None)
            except subprocess.CalledProcessError as e: raise SystemExit(e.returncode) from None
            todo = stale()
    if any(kind == 'npm' for kind, _, _ in todo): _check_vp()

    def bld(item):
        kind,n,d = item
        with TemporaryDirectory(prefix='.fastws-', dir=out_path) as tmp:
            if kind == 'sdist': cmd, cwd = ['uv', 'build', '--sdist', str(d), '-o', tmp], d
            else: cmd, cwd = ['vp', 'pm', 'pack', '--pack-destination', tmp, '--', '--dir', str(d)], root
            res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
            dest = None
            if not res.returncode:
                artifact, = Path(tmp).glob('*.tar.gz' if kind == 'sdist' else '*.tgz')
                dest = out_path/artifact.name
                artifact.replace(dest)
            return kind, n, dest, res.returncode, (res.stdout or '') + (res.stderr or '')

    built = failed = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for kind, name, dest, code, out_txt in ex.map(bld, todo):
            if code:
                failed += 1
                print(f"⚠️  {name}: build failed\n{out_txt}", file=sys.stderr)
                continue
            built += 1
            for p in existing.get((kind, _pkg_key(name) if kind == 'sdist' else name), []):
                if p != dest: p.unlink()
            print(f"✓ {name}", file=sys.stderr)
    print(f"{built} built, {len(artifacts)-len(todo)} up to date" + (f", {failed} failed" if failed else ""), file=sys.stderr)
    if failed: raise SystemExit(1)
    print(out_path)
def _upgrade_stamp(root: Path, name: str = "fastws-upgraded") -> Path:
    "Stamp whose mtime records the last dependency upgrade; kept inside .git (never tracked) when the root is a git repo."
    gitdir = root/".git"
    return gitdir/name if gitdir.is_dir() else root/f".{name}"

def _should_upgrade(root: Path, max_age: float = 86400, name: str = "fastws-upgraded") -> bool:
    "True when this workspace hasn't upgraded dependencies within `max_age` seconds."
    stamp = _upgrade_stamp(root, name)
    return not stamp.exists() or time.time() - stamp.stat().st_mtime > max_age

def _crate_dirs(root: Path) -> list[Path]:
    "Root dirs containing a Cargo.toml: the crate view of the workspace, independent of uv membership"
    return [d for d in _project_dirs(root, "Cargo.toml") if not d.name.startswith((".", "_"))]

def _crate_manifests(d: Path):
    "(parsed `Cargo.toml`, dir) for the crate or workspace at `d` and each of its cargo workspace members"
    try: data = (d/"Cargo.toml").read_toml()
    except tomllib.TOMLDecodeError: return
    yield data, d
    for m in _project_dirs(d, "Cargo.toml", data.get("workspace", {}).get("members", [])):
        try: sub = (m/"Cargo.toml").read_toml()
        except tomllib.TOMLDecodeError: continue
        yield sub, m

def _crate_pkgs(d: Path):
    "(`[package]` table, dir) for the crate at `d` and its cargo workspace members"
    for data, m in _crate_manifests(d):
        if "name" in (pkg := data.get("package", {})): yield pkg, m

def _local_crates(root: Path) -> list[tuple[dict, Path]]:
    "(`[package]` table, dir) for every crate under `root`, nested cargo workspace members included"
    return [p for crate in _crate_dirs(root) for p in _crate_pkgs(crate)]

def _registry_requirements_from(manifests) -> set[str]:
    "Packages that any parsed Cargo manifest requires from crates.io: a version with no `path`, `git`, `registry` or `workspace` key."
    return {spec.get("package", name) if isinstance(spec, dict) else name
        for data in manifests for deps in _cargo_dep_tables(data, every=True)
        for name, spec in deps.items() if isinstance(spec, str) or isinstance(spec, dict) and not {"path", "git", "registry", "workspace"} & spec.keys()}

def _registry_requirements(root: Path) -> set[str]:
    "Packages that some manifest under `root` requires from crates.io: a version with no `path`, `git`, `registry` or `workspace` key"
    return _registry_requirements_from(data for crate in _crate_dirs(root) for data, _ in _crate_manifests(crate))

def _git_dep_tables_from(manifests, crates: dict[str, Path]) -> dict[str, dict[str, Path]]:
    "Git URL -> {package: local dir} for parsed Cargo manifests' git deps that name a local crate."
    res = {}
    for data in manifests:
        for deps in _cargo_dep_tables(data):
            for name, spec in deps.items():
                if not isinstance(spec, dict) or not (url := spec.get("git")): continue
                pkg = spec.get("package", name)
                if path := crates.get(pkg): res.setdefault(url, {})[pkg] = path
    return res

def _git_dep_tables(root: Path, crates: dict[str, Path]) -> dict[str, dict[str, Path]]:
    "Git URL -> {package: local dir} for members' git deps that name a local crate"
    manifests = []
    for d in _crate_dirs(root):
        try: manifests.append((d/"Cargo.toml").read_toml())
        except tomllib.TOMLDecodeError: continue
    return _git_dep_tables_from(manifests, crates)

def cargo_desired_patches(all_manifests, crates: dict[str, Path], root_manifests=None) -> dict:
    "Desired `[patch.*]` tables from parsed manifests and `{crate_name: local_dir}`."
    required = _registry_requirements_from(all_manifests)
    desired = {"crates-io": {name: str(d) for name, d in crates.items() if name in required}}
    for url, entries in _git_dep_tables_from(all_manifests if root_manifests is None else root_manifests, crates).items():
        desired[url] = {name: str(d) for name, d in entries.items()}
    return desired

def _entry_changes(current, new):
    "Added and removed keys, in the order supplied."
    return [k for k in new if k not in current], [k for k in current if k not in new]

def cargo_setup(root, *, root_dir=False):
    "Regenerate local Cargo patches and the compile-lock wrapper without pulling or building; root_dir enables Cargo's common source root."
    root = Path(root).expanduser().resolve()
    _sync_cargo_wrapper(root)
    return _sync_cargo_patches(root, root_dir=root_dir)

def sync_cargo_patches_toml(text: str, desired: dict, root: Path, config_dir: Path = None,
    root_dir=False) -> tuple[str, list[str], list[str]]:
    "Update Cargo `config.toml` text with `desired` local patches, preserving foreign entries; return `(updated_text, added, removed)`."
    root = root.resolve()
    cfg_dir = (config_dir or root/".cargo").resolve()
    doc = tomllib.loads(text) if text else {}
    old = {u: dict(e) for u, e in doc.get("patch", {}).items() if isinstance(e, dict)}
    if root_dir or 'root-dir' in doc.get('unstable', {}): _toml_table(doc, 'unstable')['root-dir'] = str(root)
    if "quiet" not in doc.get("term", {}): _toml_table(doc, "term")["quiet"] = True
    def inside(spec):
        if not isinstance(spec, dict) or not (p := spec.get("path")): return False
        p = Path(p).expanduser()
        return (p if p.is_absolute() else cfg_dir/p).resolve().is_relative_to(root)
    tables = {}
    for url, entries in old.items():
        if foreign := {n: s for n, s in entries.items() if not inside(s)}: tables[url] = foreign
    for url, entries in desired.items():
        cur = tables.setdefault(url, {})
        for name, path in entries.items(): cur.setdefault(name, {"path": path})
    tables = {u: e for u, e in tables.items() if e}
    if tables: doc["patch"] = {u: {n: entries[n] for n in sorted(entries)} for u, entries in tables.items()}
    elif "patch" in doc: del doc["patch"]
    rendered = dumps_toml(doc)
    if rendered == text: return rendered, [], []
    before = {n for entries in old.values() for n in entries}
    after = {n for entries in tables.values() for n in entries}
    added, removed = _entry_changes(before, after)
    return rendered, sorted(added), sorted(removed)

def _sync_cargo_patches(root: Path, root_dir=False) -> tuple[list[str], list[str]]:
    """Regenerate workspace Cargo patches, default to quiet output, and return (added, removed).

    A local crate gets a `[patch.crates-io]` entry only where some local manifest requires it from crates.io (`_registry_requirements`); Cargo uses no other patch. A member's git dep on a local crate gets an entry under that URL. Builds anywhere under `root` then use the checkouts: the cargo analog of editable installs. Only entries whose path is inside `root` are managed; entries pointing elsewhere (and any other config sections) are kept as-is, and a kept entry wins over a generated one of the same name. An enabled `[unstable] root-dir` follows the actual root; `root_dir` enables it."""
    root = root.resolve()
    crates = {pkg["name"]: d for pkg, d in _local_crates(root)}
    desired = {"crates-io": {name: str(d) for name, d in crates.items() if name in _registry_requirements(root)}}
    for url, entries in _git_dep_tables(root, crates).items(): desired[url] = {name: str(d) for name, d in entries.items()}
    config = root/".cargo"/"config.toml"
    before = config.read_text() if config.exists() else ""
    rendered, added, removed = sync_cargo_patches_toml(before, desired, root, config.parent, root_dir=root_dir)
    config.parent.mkdir(exist_ok=True)
    if not write_if_changed(config, rendered): return [], []
    return added, removed

_SCCACHE_AWS_PROFILE = "r2-sccache"

def _sccache_config_path(root: Path) -> Path: return root/".cargo"/"sccache.toml"

def _sccache_disk_dir() -> Path: return Path(d).expanduser() if (d := os.environ.get("SCCACHE_DIR")) else xdg_cache_home()/"sccache"

def _aws_creds_path() -> Path: return Path(os.environ.get("AWS_SHARED_CREDENTIALS_FILE", Path.home()/".aws/credentials")).expanduser()

def _parse_sccache_r2(url: str) -> dict:
    "Parse `SCCACHE_R2` (`https://[key:secret@]<acct>.r2.cloudflarestorage.com/<bucket>[/prefix][?rw_mode=READ_ONLY]`)."
    u = urlsplit(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise SystemExit("Invalid SCCACHE_R2 URL: expected https://[key:secret@]<endpoint>/<bucket>")
    parts = [p for p in u.path.strip("/").split("/") if p]
    if not parts: raise SystemExit("Invalid SCCACHE_R2 URL: missing bucket name in path")
    if (u.username is None) != (u.password is None):
        raise SystemExit("Invalid SCCACHE_R2 URL: specify both access key and secret key, or neither")
    endpoint = f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")
    rw_mode = parse_qs(u.query).get("rw_mode", [None])[0]
    access_key = unquote(u.username) if u.username is not None else None
    secret_key = unquote(u.password) if u.password is not None else None
    return dict(endpoint=endpoint, bucket=parts[0], key_prefix="/".join(parts[1:]),
        use_ssl=(u.scheme == "https"), access_key=access_key, secret_key=secret_key, rw_mode=rw_mode)

def _has_aws_profile(profile: str = _SCCACHE_AWS_PROFILE) -> bool:
    path = _aws_creds_path()
    if not path.exists(): return False
    cp = configparser.RawConfigParser()
    cp.read(path)
    return cp.has_section(profile)

def _sync_aws_profile(access_key: str, secret_key: str, profile: str = _SCCACHE_AWS_PROFILE) -> bool:
    "Write or update `profile` in AWS credentials without disturbing other profiles; return True if changed."
    path = _aws_creds_path()
    cp = configparser.RawConfigParser()
    if path.exists(): cp.read(path)
    if cp.has_section(profile) and cp.get(profile, "aws_access_key_id", fallback=None) == access_key \
            and cp.get(profile, "aws_secret_access_key", fallback=None) == secret_key: return False
    if not cp.has_section(profile): cp.add_section(profile)
    cp.set(profile, "aws_access_key_id", access_key)
    cp.set(profile, "aws_secret_access_key", secret_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f: cp.write(f)
    if os.name != "nt": path.chmod(0o600)
    return True

def _sccache_uses_s3(root: Path) -> bool:
    path = _sccache_config_path(root)
    if not path.exists(): return False
    try: return "s3" in path.read_toml().get("cache", {})
    except tomllib.TOMLDecodeError: return False

def _render_sccache_config(root: Path, spec: dict, content: str) -> str:
    "Return sccache TOML config with `root` in `basedirs`, multilevel `disk`+`s3`, and `[cache.s3]` from `spec`."
    doc = tomllib.loads(content) if content else {}
    basedirs = list(doc.get("basedirs", []))
    ws_str = str(root.resolve())
    if ws_str not in basedirs: basedirs.append(ws_str)
    doc["basedirs"] = basedirs
    if "multilevel" not in doc.get("cache", {}):
        ml = _toml_table(doc, "cache", "multilevel")
        ml["chain"], ml["write_error_policy"] = ["disk", "s3"], "l0"
    if "disk" not in doc.get("cache", {}):
        dk = _toml_table(doc, "cache", "disk")
        dk["dir"], dk["size"] = str(_sccache_disk_dir()), 10737418240
    s3 = _toml_table(doc, "cache", "s3")
    for k, v in dict(bucket=spec["bucket"], endpoint=spec["endpoint"], region="auto", use_ssl=spec["use_ssl"]).items(): s3[k] = v
    if spec["key_prefix"]: s3["key_prefix"] = spec["key_prefix"]
    elif "key_prefix" in s3: del s3["key_prefix"]
    if spec["rw_mode"]: s3["rw_mode"] = spec["rw_mode"]
    elif not spec["access_key"]: s3["rw_mode"] = "READ_ONLY"
    s3["no_credentials"] = not spec["access_key"]
    return dumps_toml(doc)

def _sccache_r2_needs_setup(root: Path) -> bool:
    url = os.environ.get("SCCACHE_R2", "").strip()
    if not url: return False
    try: spec = _parse_sccache_r2(url)
    except SystemExit: return True
    cfg_path = _sccache_config_path(root)
    if not cfg_path.exists(): return True
    try:
        original = cfg_path.read_text()
        if _render_sccache_config(root, spec, original) != original: return True
    except tomllib.TOMLDecodeError: return True
    return bool(spec["access_key"]) and not _has_aws_profile()

def _sync_sccache_config(root: Path) -> bool:
    "Configure sccache multilevel local+R2 caching and isolated AWS profile from `SCCACHE_R2`; return True if anything changed."
    url = os.environ.get("SCCACHE_R2", "").strip()
    if not url: return False
    spec = _parse_sccache_r2(url)
    changed = bool(spec["access_key"]) and _sync_aws_profile(spec["access_key"], spec["secret_key"])
    cfg_path = _sccache_config_path(root)
    original = cfg_path.read_text() if cfg_path.exists() else ""
    new = _render_sccache_config(root, spec, original)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if write_if_changed(cfg_path, new): changed = True
    return changed

def _sync_cargo_wrapper(root: Path, env: dict = None):
    "Configure Cargo's `rustc-wrapper` for `sccache` (with workspace `SCCACHE_CONF`, R2 profile, and optional Linux `flock` timing lock)."
    config, script, legacy = root/".cargo"/"config.toml", root/".cargo"/"rustc-wrapper", root/".cargo"/"rustc-lock"
    doc = tomllib.loads(config.read_text()) if config.exists() else {}
    current = doc.get("build", {}).get("rustc-wrapper")
    path_env = (env or os.environ).get("PATH")
    if not (sccache := shutil.which("sccache", path=path_env)):
        print("⚠️  sccache not found; Rust builds won't use compiler caching. Run ws-setup to install it.")
    elif _sccache_r2_needs_setup(root):
        print("⚠️  SCCACHE_R2 is set, but sccache is not configured for it yet. Run ws-setup to configure it.")
    managed = bool(current) and (current in (str(script), str(legacy)) or Path(current).name.lower() in ("sccache", "sccache.exe"))
    if current and not managed: return
    if legacy.exists(): legacy.unlink()
    if not sccache:
        if managed:
            del doc["build"]["rustc-wrapper"]
            write_if_changed(config, dumps_toml(doc))
        return
    conf = _sccache_config_path(root)
    use_conf, use_profile = conf.exists(), _sccache_uses_s3(root) and _has_aws_profile()
    use_lock = bool(_fastws_cfg(root).get("timing-lock")) and bool(shutil.which("flock", path=path_env))
    if os.name == "nt" or not (use_conf or use_profile or use_lock):
        wrapper = sccache
        if script.exists(): script.unlink()
    else:
        lines = ["#!/bin/sh"]
        if use_profile:
            lines += ["unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN", f"export AWS_PROFILE={_SCCACHE_AWS_PROFILE}"]
        if use_conf: lines.append(f"export SCCACHE_CONF={shlex.quote(str(conf))}")
        if use_lock:
            lines += ["flock -s /tmp/aai-ws-timing.gate true", f'exec flock -s /tmp/aai-ws-timing.lock {shlex.quote(sccache)} "$@"']
        else: lines.append(f'exec {shlex.quote(sccache)} "$@"')
        script.parent.mkdir(exist_ok=True)
        if write_if_changed(script, "\n".join(lines) + "\n"): script.chmod(0o755)
        wrapper = str(script)
    if current == wrapper: return
    _toml_table(doc, "build")["rustc-wrapper"] = wrapper
    config.parent.mkdir(exist_ok=True)
    write_if_changed(config, dumps_toml(doc))

def _cargo_dep_tables(data, every=False):
    "A manifest's dependency and build-dependency tables, top-level and per target; with `every`, its dev-dependency tables and `[workspace.dependencies]` too"
    names = ("dependencies", "build-dependencies", "dev-dependencies")[:3 if every else 2]
    for name in names: yield data.get(name, {})
    for target in data.get("target", {}).values():
        for name in names: yield target.get(name, {})
    if every: yield data.get("workspace", {}).get("dependencies", {})

def _rustup_update(root: Path):
    "Update the stable Rust toolchain when the workspace has crates, rustup is installed, and no root toolchain pin exists."
    if not _crate_dirs(root) or not (rustup := shutil.which("rustup")): return
    if any((root/f).exists() for f in ("rust-toolchain.toml", "rust-toolchain")): return
    res = subprocess.run([rustup, "update", "stable"], capture_output=True, text=True)
    if res.returncode: print(f"⚠️  rustup update stable failed\n{((res.stdout or '') + (res.stderr or '')).strip()}")
    elif out := (res.stdout or "").strip(): print(out)

def _cargo_update(root: Path, workers: int = 16):
    "Float each member crate's Cargo.lock to latest matching versions, in parallel; prints what moved."
    crates = _crate_dirs(root)
    if not crates: return

    def upd(d):
        res = subprocess.run(["cargo", "update"], cwd=d, capture_output=True, text=True)
        return d.name, res.returncode, (res.stdout or "") + (res.stderr or "")

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for name, code, out in ex.map(upd, crates):
            if code: print(f"⚠️  {name}: cargo update failed\n{out}")
            elif lines := [l for l in out.splitlines() if l.lstrip().startswith(("Updating ", "Adding ", "Removing ")) and "crates.io index" not in l]:
                print(f"{name}:\n" + "\n".join(lines))

def _workspace_patterns(data, path):
    members = data.get("workspaces", [])
    if not isinstance(members, list): raise SystemExit(f"{path}: fastws requires `workspaces` to be a list of package paths.")
    return members

def _yaml_load(path: Path) -> dict:
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict): raise SystemExit(f"{path}: expected a YAML mapping.")
    return data

def _merge_shared(data: dict, shared: dict) -> dict:
    for k,v in shared.items(): data[k] = data[k] | v if isinstance(v, dict) and isinstance(data.get(k), dict) else v
    return data

def _rel_ws_path(root: Path, d: Path) -> str: return Path(os.path.relpath(d.resolve(), root.resolve())).as_posix()

def _maturin_cfg(d: Path) -> dict:
    p = d/'pyproject.toml'
    return p.read_toml().get('tool', {}).get('maturin', {}) if p.exists() else {}

def _is_maturin_native(d: Path) -> bool:
    cfg = _maturin_cfg(d)
    return 'python-source' in cfg or cfg.get('bindings') == 'bin'

def _is_bin_with_js(d: Path) -> bool: return (d/'package.json').is_file() and _maturin_cfg(d).get('bindings') == 'bin'

def _repo_roots(root: Path, repos_file="repos.txt") -> list[Path]:
    "Candidate top-level workspace directories plus registered external checkouts."
    exclude = _fastws_cfg(root).get("exclude", [])
    dirs = _project_dirs(root, exclude=exclude)
    dirs += [d for _,d,_ in _load_repo_entries(_resolve_path(root, repos_file), root) if d.is_dir()]
    return list(dict.fromkeys(d.resolve() for d in dirs if not d.name.startswith((".", "_")) and d.name != "node_modules"))

def _wasm_package_spec(d: Path) -> tuple[str, Path] | None:
    "Static `(npm_name, output_dir)` from `[tool.fastws].wasm-package`, or None."
    spec = _fastws_cfg(d).get("wasm-package")
    if spec is None: return None
    if not isinstance(spec, dict) or not isinstance(spec.get("name"), str) or not spec["name"] or not isinstance(spec.get("path"), str) or not spec["path"]:
        raise SystemExit(f"{d/'pyproject.toml'}: `[tool.fastws].wasm-package` requires non-empty `name` and `path` strings.")
    return spec["name"], (d/spec["path"]).resolve()

def _wasm_packages(root: Path, repos_file="repos.txt") -> dict:
    "`{repo_dir: (npm_name, pkg_dir)}` for repos declaring `[tool.fastws].wasm-package`."
    return {d: spec for d in _repo_roots(root, repos_file) if (spec := _wasm_package_spec(d))}

def _js_package_specs(d: Path) -> list[Path]:
    "Explicit nested JS package dirs from `[tool.fastws].js-packages`."
    specs = _fastws_cfg(d).get("js-packages", [])
    if not isinstance(specs, list) or not all(isinstance(s, str) and s for s in specs):
        raise SystemExit(f"{d/'pyproject.toml'}: `[tool.fastws].js-packages` must be a list of package paths.")
    return [(d/s).resolve() for s in specs if (d/s/"package.json").is_file()]

def _pnpm_patterns(root: Path) -> list[str]:
    declared = []
    for name in ("pnpm-workspace.yaml", "pnpm-workspace.shared.yaml"):
        path = root/name
        if path.exists() and isinstance(pkgs := _yaml_load(path).get("packages"), list): declared = pkgs
    return declared

def _js_dirs(root: Path, repos_file="repos.txt") -> list[Path]:
    "Find root, nested `[tool.fastws].js-packages`, generated `[tool.fastws].wasm-package` and registered external JS packages."
    exclude = _fastws_cfg(root).get("exclude", [])
    def ok(d):
        return (not d.name.startswith((".", "_")) and d.name != "node_modules"
            and not any(_matches_ws(_rel_ws_path(root, d), e) for e in exclude))
    roots = _project_dirs(root, "package.json", ["*", *_pnpm_patterns(root)])
    repo_roots = _repo_roots(root, repos_file)
    roots += [d for d in repo_roots if (d/"package.json").is_file()]
    res = []
    for d in dict.fromkeys(roots):
        if not ok(d): continue
        data = json.loads((d/"package.json").read_text())
        res += [d] + _project_dirs(d, "package.json", _workspace_patterns(data, d/"package.json"))
    superseded_wasm = set()
    for d in repo_roots:
        if not ok(d) or not (d/"pyproject.toml").is_file(): continue
        res += _js_package_specs(d)
        if spec := _wasm_package_spec(d):
            root_name = json.loads((d/"package.json").read_text()).get("name") if (d/"package.json").is_file() else None
            if root_name == spec[0]: superseded_wasm.add(spec[1])
            else: res.append(spec[1])
    return list(dict.fromkeys(d.resolve() for d in res if ok(d) and d.resolve() not in superseded_wasm))

_VP_AGE_EXCLUDES = (
    ("vite-plus", ("vite-plus", "@voidzero-dev/vite-plus-*")),
    ("vitest", ("vitest", "@vitest/*")),
    ("oxlint", ("oxlint", "@oxlint/*")),
    ("oxfmt", ("oxfmt", "@oxfmt/*")),
    ("tsrs", ("tsrs", "@tsrs/*")),
)

def merge_pnpm_workspace(data: dict, member_rels: list[str], root: Path, shared: dict = None,
    toolchain: dict[str, str] = None) -> tuple[dict, list[str], list[str]]:
    "Merge workspace packages, Vite+ toolchain overrides, and shared pnpm-workspace settings; return `(updated, added, removed)`."
    data = dict(data)
    cur = list(data.get("packages") or [])
    data.setdefault("linkWorkspacePackages", "deep")
    data.setdefault("preferWorkspacePackages", True)
    data.setdefault("minimumReleaseAge", 1440)
    shared = shared or {}
    shared_ov = shared.get("overrides") if isinstance(shared.get("overrides"), dict) else {}
    if toolchain:
        ov = dict(data.get("overrides") or {})
        if core_v := toolchain.get("vite-plus-core"):
            ov.pop("vite", None)
            if "vite" not in shared_ov: ov["vite@*"] = f"npm:@voidzero-dev/vite-plus-core@{core_v}"
            else: ov.pop("vite@*", None)
        if vitest_v := toolchain.get("vitest"):
            ov.pop("vitest", None)
            if "vitest" not in shared_ov: ov["vitest@*"] = vitest_v
            else: ov.pop("vitest@*", None)
        if ov: data["overrides"] = ov
    if shared: _merge_shared(data, shared)
    if toolchain and data.get("minimumReleaseAge"):
        ex = [p for k, pats in _VP_AGE_EXCLUDES if toolchain.get(k) for p in pats]
        if toolchain.get("vite-plus-core") and "@voidzero-dev/vite-plus-*" not in ex: ex.append("@voidzero-dev/vite-plus-core")
        if ex: data["minimumReleaseAgeExclude"] = ex + [e for e in (data.get("minimumReleaseAgeExclude") or []) if e not in ex]
    cur_after = list(data.get("packages") or [])
    kept = [e for e in cur_after if any(c in e for c in "*?[") or not (root/e).resolve().is_relative_to(root.resolve())]
    new = kept + [e for e in member_rels if e not in kept]
    data["packages"] = new
    return data, *_entry_changes(cur, new)

def _sync_ws_pnpm_workspace(root: Path, members: list[Path], toolchain: dict[str, str] = None) -> tuple[list[str], list[str]]:
    "Generate/update `pnpm-workspace.yaml`, applying Vite+ toolchain overrides and merging `pnpm-workspace.shared.yaml`; return `(added, removed)` packages."
    path, shared = root/"pnpm-workspace.yaml", root/"pnpm-workspace.shared.yaml"
    before = path.read_text() if path.exists() else ""
    data, added, removed = merge_pnpm_workspace(_yaml_load(path) if path.exists() else {}, [_rel_ws_path(root, d) for d in members],
        root, _yaml_load(shared) if shared.exists() else {}, toolchain=toolchain)
    rendered = yaml.safe_dump(data, sort_keys=False)
    if rendered == before: return [], []
    path.write_text(rendered)
    return added, removed

def merge_ws_package_json(data: dict, shared: dict = None, toolchain: dict[str, str] = None) -> dict:
    "Merge root `package.json` settings with Vite+ version and optional shared overrides."
    data = dict(data)
    data["private"] = True
    data.pop("workspaces", None)
    if toolchain and (vp_v := toolchain.get("vite-plus")): data["devDependencies"] = {**data.get("devDependencies", {}), "vite-plus": vp_v}
    if shared: _merge_shared(data, shared)
    return data

def _sync_ws_package_json(root: Path, toolchain: dict[str, str] = None) -> bool:
    "Maintain root `package.json`, applying the global `vite-plus` version and merging optional `package.json.shared`."
    path, shared = root/"package.json", root/"package.json.shared"
    data = json.loads(path.read_text()) if path.exists() else {}
    before = json.dumps(data)
    updated = merge_ws_package_json(data, json.loads(shared.read_text()) if shared.exists() else None, toolchain=toolchain)
    if json.dumps(updated) == before: return False
    path.write_text(json.dumps(updated, indent=2) + "\n")
    return True

def _js_graph(members: list[Path], wasm_pkgs: dict = None):
    "Package manifests and local build dependencies, keyed by package directory."
    wasm_by_dir = {pkg_dir: name for name, pkg_dir in (wasm_pkgs or {}).values()}
    packages = {}
    for d in members:
        if (d/"package.json").is_file(): packages[d] = json.loads((d/"package.json").read_text())
        elif d in wasm_by_dir: packages[d] = {"name": wasm_by_dir[d]}
    names = {data["name"]: d for d,data in packages.items() if data.get("name")}
    graph = {d: {names[n] for key in ("dependencies", "devDependencies", "optionalDependencies")
        for n in data.get(key, {}) if n in names} for d,data in packages.items()}
    return packages, graph

def _check_rustup(wasm: bool = False):
    "Require rustup's compiler proxies, and optionally the `wasm32-unknown-unknown` target."
    if not (rustup := shutil.which("rustup")):
        raise SystemExit("Rust-backed WebAssembly builds require rustup. Run ws-setup to install it.")
    for tool in "rustc","cargo":
        path = shutil.which(tool)
        if path and os.path.samefile(path, rustup): continue
        raise SystemExit(f"""Rust-backed WebAssembly builds require rustup-managed Rust, but {tool} resolves to {path or 'nothing'}. Put rustup's bin directory first on PATH after Homebrew or other toolchain setup in your shell profile (normally: export PATH="$HOME/.cargo/bin:$PATH"; use $CARGO_HOME/bin when customized). Homebrew Rust can remain installed. Open a new shell and rerun ws-sync.""")
    if wasm:
        installed = subprocess.run([rustup, "target", "list", "--installed"], capture_output=True, text=True, check=True).stdout.splitlines()
        if "wasm32-unknown-unknown" not in installed:
            raise SystemExit("WebAssembly builds require the wasm32-unknown-unknown Rust target. Run ws-setup to install it.")

def _check_vp():
    "Require Vite+ (`vp`) and its managed `node` and `pnpm` shims on PATH."
    if not (vp := shutil.which("vp")): raise SystemExit("JavaScript workspaces require Vite+ (vp). Run ws-setup to install it.")
    for tool in "node", "pnpm":
        path = shutil.which(tool)
        if path and os.path.samefile(path, vp): continue
        raise SystemExit(f"JavaScript workspaces require Vite+-managed {tool}, but {tool} resolves to {path or 'nothing'}. Run ws-setup to enable Vite+ managed shims, and put Vite+'s bin directory first on PATH (normally via `~/.config/vite-plus/env`), then open a new shell and rerun ws-sync.")

def _vp_toolchain() -> dict[str, str]:
    "Versions of `vite-plus`, `vite-plus-core`, and `vitest` from the global `vp` CLI."
    if not shutil.which("vp"): return {}
    raw = subprocess.run(["vp", "toolchain", "--json", "-g"], capture_output=True, text=True, check=True).stdout
    return {n["id"]: n["version"] for n in json.loads(raw).get("nodes", []) if "id" in n and "version" in n}

def _sync_cargo_env(repo: Path) -> dict[str, str] | None:
    "Disable Cargo incremental compilation for clean repos during sync so sccache can cache workspace crates."
    if "CARGO_INCREMENTAL" in os.environ: return None
    g = Git(repo)
    return {"CARGO_INCREMENTAL": "0"} if g.exists and g.status("--porcelain") == "" else None

def _build_wasm(repo: Path, env: dict = None):
    "Run `cargo wasm` in `repo` through the workspace's configured Cargo."
    from .cargo import _cargo_command
    cmd, cmd_env = _cargo_command("wasm", env=env)
    subprocess.run(cmd, cwd=repo, env=cmd_env, check=True)

def _run_quiet(cmd: list[str], cwd: Path):
    "Run `cmd`, hiding routine output on success and printing captured output to stderr on failure."
    try: subprocess.run(cmd, check=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except subprocess.CalledProcessError as e:
        if e.stdout: print(e.stdout, file=sys.stderr, end="")
        raise

def _build_js(root: Path, build_workers: int, *, dirs: list[Path] = None):
    "Run workspace JavaScript `build` scripts in topological order via pnpm."
    if dirs is not None:
        if not dirs: return
        filters = [arg for d in dirs for arg in ("--filter", f"{{{_rel_ws_path(root, d)}}}...")]
        cmd = ["pnpm", *filters, "--if-present", f"--workspace-concurrency={build_workers}", "run", "build"]
    else: cmd = ["pnpm", "-r", "--if-present", f"--workspace-concurrency={build_workers}", "run", "build"]
    _run_quiet(cmd, root)

def _sync_js(root: Path, build_workers: int):
    "Install the workspace with Vite+ and run topological JavaScript builds."
    _run_quiet(["vp", "install", "--silent"], root)
    _build_js(root, build_workers)

@call_parse
async def ws_sync(
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
    repos_file: str = "repos.txt",  # Repo list to update from local git remotes
    pyproject_file: str = "pyproject.toml",  # Workspace pyproject to update
    template_file: str = "pyproject.tmpl",  # Template copied when pyproject.toml is missing
    workers: int = 64,  # Number of parallel clone, pull and dependency-update workers
    upgrade: bool = False,  # Force the once-daily dependency upgrade pass
    build_workers: int = os.cpu_count() or 1,  # Concurrent projects per build phase; defaults to CPU count
):
    "Pull the workspace baseline, clone missing shared/local repos, then pull projects and sync; upgrade Python deps daily and Rust toolchain/Cargo deps weekly."
    with _cli_errors():
        root = _ws_root(workspace, repos_file, pyproject_file, template_file)
        repos_path = _resolve_path(root, repos_file)
        pyproject_path = _resolve_path(root, pyproject_file)
        template_path = _resolve_path(root, template_file)
        await _pull_workspace(root)
        entries = _load_repo_entries(repos_path, root)
        await _clone_repos(entries, workers)
        repos = await _discover_ws_repos(root)
    
        if missing_repos := _update_repos_file(repos_path, repos): print(f"Added local repos: {', '.join(missing_repos)}")
        entries = _load_repo_entries(repos_path, root)
        ext_dirs = [d for _,d,_ in entries if d.resolve().parent != root.resolve()]
        merged = await _pull_changed([d for _,d,_ in entries], workers=workers)
        try:
            if not pyproject_path.exists(): _sync_ws_pyproject(pyproject_path, template_path, [])
            added_m, removed_m = _sync_ws_members(pyproject_path, root)
            if added_m: print(f"Workspace members added: {', '.join(added_m)}")
            if removed_m: print(f"Workspace members removed: {', '.join(removed_m)}")
    
            missing_projects = _sync_ws_pyproject(pyproject_path, template_path, _ws_projects(root), _external_projects(root, ext_dirs),
                _repo_extras(root, entries))
            if missing_projects: print(f"Added workspace projects: {', '.join(missing_projects)}")
            projects = _build_projects(root, repos_file)
            _sync_build_backend(pyproject_path, projects)
    
            added_p, removed_p = cargo_setup(root)
            if added_p: print(f"Cargo patches added: {', '.join(added_p)}")
            if removed_p: print(f"Cargo patches removed: {', '.join(removed_p)}")
    
            wasm_pkgs = _wasm_packages(root, repos_file)
            js_members = _js_dirs(root, repos_file)
            if wasm_pkgs: _check_rustup(wasm=True)
            if js_members: _check_vp()
            if js_members or any((root/f).exists() for f in ("pnpm-workspace.yaml", "pnpm-workspace.shared.yaml", "package.json.shared")):
                tc = _vp_toolchain() if js_members else {}
                added_j, removed_j = _sync_ws_pnpm_workspace(root, js_members, toolchain=tc)
                _sync_ws_package_json(root, toolchain=tc)
                if added_j: print(f"JS workspace packages added: {', '.join(added_j)}")
                if removed_j: print(f"JS workspace packages removed: {', '.join(removed_j)}")

            up = upgrade or _should_upgrade(root)
            cargo_up = upgrade or _should_upgrade(root, max_age=7*86400, name="fastws-cargo-upgraded")
            if cargo_up:
                _rustup_update(root)
                _cargo_update(root, workers=workers)
            subprocess.run(["uv", "sync", "-U"] if up else ["uv", "sync"], check=True, cwd=root)
            _write_pytest_pth(root)
            from .cargo import develop
            native = [d.resolve() for _,d in projects if _is_maturin_native(d)]
            post_js = [d for d in native if _is_bin_with_js(d)]
            pre_js = [d for d in native if d not in post_js]
            sync_develop = lambda d: develop(d, env=_sync_cargo_env(d))
            if pre_js:
                with ThreadPoolExecutor(max_workers=build_workers) as ex: list(ex.map(sync_develop, pre_js))
            if wasm_pkgs:
                with ThreadPoolExecutor(max_workers=build_workers) as ex: list(ex.map(lambda d: _build_wasm(d, env=_sync_cargo_env(d)), wasm_pkgs))
            if up: _upgrade_stamp(root).touch()
            if cargo_up: _upgrade_stamp(root, "fastws-cargo-upgraded").touch()
            if js_members: _sync_js(root, build_workers)
            if post_js:
                with ThreadPoolExecutor(max_workers=build_workers) as ex: list(ex.map(sync_develop, post_js))
        finally: _warn_merged(merged)

@call_parse
async def ws_add(
    repo: str,  # Repo to add (owner/repo to clone), or an existing local folder (a path outside the workspace stays where it is)
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
    repos_file: str = "repos.txt",  # Repo list to update
    pyproject_file: str = "pyproject.toml",  # Workspace pyproject to update
    template_file: str = "pyproject.tmpl",  # Template copied when pyproject.toml is missing
    workers: int = 64,  # Number of parallel workers
):
    "Add a personal repo to the local list (a local folder resolves via its origin remote), then run ws-sync."
    root = _ws_root(workspace, repos_file, pyproject_file, template_file)
    repos_path = _resolve_path(root, repos_file)
    repo, local, location = _resolve_add_target(root, repo)
    added = _update_repos_file(repos_path, [f"{repo} {location}" if location else repo])
    if added: print(f"Added repo: {repo}")
    else: print(f"Repo already present: {repo}")
    if not local: print(await _clone_one(repo, root/_repo_dir(repo)))
    await ws_sync(str(root), repos_file, pyproject_file, template_file, workers=workers)

def _is_repo_spec(repo: str) -> bool:
    repo = repo.strip().rstrip("/").removesuffix(".git")
    return bool(_parse_github_repo(repo) or re.fullmatch(r"[^/\s]+/[^/\s]+", repo))

def _origin_repo(d: Path) -> str:
    "Canonical owner/repo from `d`'s GitHub origin remote"
    if not (d/".git").exists(): raise SystemExit(f"{d.name} is not a git repository: `git init` it and create a remote, e.g. `gh repo create <owner>/{d.name} --source={d} --push`")
    url = Git(d).remote("get-url", "origin", mute_errors=True)
    if not url or not (parsed := _parse_github_repo(url)):
        raise SystemExit(f"{d.name} has no GitHub 'origin' remote: create one, e.g. `gh repo create <owner>/{d.name} --source={d} --push`")
    return parsed

def _home_relative(loc: str) -> str:
    "Record locations under the home directory in portable `~/...` form"
    p = Path(loc).expanduser()
    try: return "~/" + str(p.relative_to(Path.home()))
    except ValueError: return str(loc)

def _resolve_add_target(root: Path, repo: str) -> tuple[str, bool, str|None]:
    "Canonical owner/repo for `repo`, whether it's already local, and its checkout location when outside the workspace root"
    if repo.startswith(("~", "/", ".")) and (d := Path(repo).expanduser()).is_dir():
        if d.resolve().parent == root.resolve(): repo = d.name  # a path naming an in-tree folder: fall through to the folder rules
        else: return _origin_repo(d), True, _home_relative(repo)
    if _is_repo_spec(repo): return _normalize_repo(repo), False, None
    d = root/repo
    if not d.is_dir(): return _normalize_repo(repo), False, None  # invalid spec and no such folder: raise the standard error
    parsed = _origin_repo(d)
    if not any((d/f).exists() for f in ("pyproject.toml", "Cargo.toml", "package.json")):
        raise SystemExit(f"{d.name} has no pyproject.toml, Cargo.toml or package.json: scaffold the project first, then re-run ws-add")
    return parsed, True, None

def _resolve_removal_target(root: Path, repo: str, repos_path: Path) -> str:
    "Canonical owner/repo for `repo`, matching an existing folder name when `repo` isn't a valid spec."
    if _is_repo_spec(repo): return _normalize_repo(repo)
    if not (root/repo).is_dir(): return _normalize_repo(repo)  # invalid spec and no such folder: raise
    for r,d,_ in _load_repo_entries(repos_path, root):
        if _repo_dir(r).casefold() == repo.casefold(): return r
    if (root/repo/".git").exists():
        url = Git(root/repo).remote("get-url", "origin", mute_errors=True)
        if url and (parsed := _parse_github_repo(url)): return parsed
    return repo

def _resolve_repo_dir(root: Path, repo: str) -> Path:
    root = root.resolve()
    d = root/_repo_dir(repo)
    if d.is_symlink(): raise SystemExit(f"Refusing to remove {d}: it is a symlink")
    if (rd := d.resolve()) == root or rd.parent != root: raise SystemExit(f"Refusing to remove {d}: not directly inside {root}")
    return d

def _repo_safety_issues(d: Path) -> list[str]:
    if not (d/".git").exists(): return [f"{d.name} is not a git repository"]
    g = Git(d, raise_exc=True)
    issues = []
    if g.remote("get-url", "origin", mute_errors=True, raise_exc=False) is None: issues.append(f"{d.name} has no 'origin' remote")
    if g.status("--porcelain"): issues.append(f"{d.name} has uncommitted changes")
    if g.log("--branches", "--not", "--remotes", format="%h"): issues.append(f"{d.name} has unpushed commits")
    return issues

@call_parse
def ws_remove(
    repo: str,  # Repo to remove, e.g. owner/repo or a local folder name
    *repos: str,  # Additional repos to remove
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
    repos_file: str = "repos.txt",  # Repo list to update
    pyproject_file: str = "pyproject.toml",  # Workspace pyproject to update
    template_file: str = "pyproject.tmpl",  # Template copied when pyproject.toml is missing
):
    "Remove personal repos and their local metadata; shared baseline members cannot be removed."
    root = _ws_root(workspace, repos_file, pyproject_file, template_file)
    repos_path = _resolve_path(root, repos_file)
    pyproject_path = _resolve_path(root, pyproject_file)
    local_path = _local_repos_path(repos_path)
    baseline = {_repo_key(r) for r in _load_repos(repos_path)}
    local = {_repo_key(r) for r in _load_repos(local_path)}
    entries = _load_repo_entries(repos_path, root)
    targets = {}
    for repo in (repo, *repos):
        repo = _resolve_removal_target(root, repo, repos_path)
        key = _repo_key(repo)
        if key in baseline: raise SystemExit(f'{repo} belongs to the shared baseline: edit {repos_path} deliberately to remove it')
        d = _resolve_repo_dir(root, repo)
        for r,location,_ in entries:
            if _repo_key(r) == key and location.resolve() != d:
                raise SystemExit(f'Refusing to remove {repo}: custom checkout location {location}; manage it explicitly')
        if d in targets: continue
        if not d.exists() and key not in local: raise SystemExit(f"Nothing to remove for {repo}")
        if d.exists() and (issues := _repo_safety_issues(d)):
            raise SystemExit("Refusing to remove:\n" + "\n".join(f"  - {i}" for i in issues))
        name = _read_pyproject_name(d/"pyproject.toml") if (d/"pyproject.toml").exists() else None
        targets[d] = repo, name or d.name
    for d,(repo,name) in targets.items():
        _remove_from_repos_file(local_path, repo)
        _remove_from_pyproject(pyproject_path, [name], [d.name])
        if d.exists():
            try: ans = input(f"Remove directory {d}? [y/N] ")
            except EOFError: ans = ""
            if ans.strip().lower() in ("y", "yes"): shutil.rmtree(d)
    subprocess.run(["uv", "sync"], check=True, cwd=root)
