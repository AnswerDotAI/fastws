"""Fast workspace tools for multi-repo management.

Each command is exposed both as a `ws-*` or `cargo-*` CLI entry point and as a Python function re-exported at top-level `fastws`. Commands locate the workspace root from `workspace`, the current directory or its ancestors, or the active virtual environment's parent, and raise `SystemExit` on invalid arguments or repository state.
"""
# - order: 2
# - title: Workspace commands

__all__ = ["ws_setup", "ws_clone", "ws_pull", "ws_index", "ws_status", "ws_branches", "ws_build", "ws_sync", "ws_add", "ws_remove",
           "cargo_develop", "cargo_stage", "cargo_setup"]

import asyncio, fnmatch, json, os, re, shlex, shutil, subprocess, sys, tarfile, time
from pathlib import Path
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property, partial
from tempfile import TemporaryDirectory

from fastcore.basics import AttrDict, groupby, partition
from fastcore.parallel import parallel_async, parallel_async_gen
from fastcore.script import call_parse, is_cli
from fastcore.xdg import xdg_cache_home
from fastcore.xtras import dumps_toml, repo_details, write_if_changed
from fastgit import Git
from ghapi.core import EMPTY_TREE_SHA, dep_key
from packaging.utils import canonicalize_name
import tomllib, yaml
from .cargo import CargoProject, ConfigError, _cargo_command
from .venv import Venv

def _is_repo_line(line):
    return bool(line.strip()) and not line.lstrip().startswith('#')

def parse_repo_lines(text: str) -> list[str]:
    "Non-empty, non-comment lines from a repos list."
    return [line.strip() for line in text.splitlines() if _is_repo_line(line)]

def _repo_lines(repos_file) -> list[str]:
    p = Path(repos_file)
    if not p.exists(): raise SystemExit(f"File not found: {repos_file}")
    return parse_repo_lines(p.read_text())

# chkstyle: ignore
def _parse_repo_line(line: str) -> tuple[str, str|None, set[str]]:
    "Split owner/repo[extra,...] from an optional checkout path that may contain spaces."
    fields = line.strip().split(maxsplit=1)
    repo, bracket, tail = (fields[0] if fields else '').partition('[')
    extras = tail.removesuffix(']')
    bad_extras = bracket and (not tail.endswith(']') or not extras or '[' in extras or ']' in extras)
    if not repo or ']' in repo or bad_extras: raise SystemExit(f'Invalid repo entry: {line}')
    location = fields[1] if len(fields)>1 else None
    return repo, location, {canonicalize_name(e) for e in extras.split(',')} if extras else set()

def _load_repos(repos_file: Path) -> list[str]:
    return [_parse_repo_line(l)[0] for l in _repo_lines(repos_file)] if repos_file.exists() else []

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

def _ws_root(workspace: str = "", repos_file: str = "repos.txt", *, start: str|Path = None) -> Path:
    if workspace: return Path(workspace).expanduser().resolve()
    base = (Path(start).expanduser() if start else Path.cwd()).resolve()
    markers = (repos_file, _local_repos_path(repos_file), "fastws.toml")
    for d in (base, *base.parents):
        if any(_resolve_path(d, m).exists() for m in markers): return d
    if env := os.environ.get("VIRTUAL_ENV"):
        root = Path(env).expanduser().resolve().parent
        if any(_resolve_path(root, m).exists() for m in (*markers, "pyproject.toml")): return root
    return base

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

def _fastws_cfg(root: Path, pyproject=None) -> dict:
    "Workspace `fastws.toml` (top-level keys) or `[tool.fastws]` from `pyproject.toml` (empty when absent)."
    cfg = root/"fastws.toml"
    if cfg.exists():
        data = cfg.read_toml()
        return data.get("tool", {}).get("fastws", data)
    pyproj = root/"pyproject.toml"
    if pyproject is None: pyproject = pyproj.read_toml() if pyproj.exists() else {}
    return pyproject.get("tool", {}).get("fastws", {})

def _matches_ws(name: str, pattern: str) -> bool:
    pattern = pattern.strip()
    return any(fnmatch.fnmatch(candidate, normalized) for candidate in (name, f"./{name}") for normalized in (pattern, pattern.removeprefix("./")))

def _project_dirs(root: Path, manifest="", members=("*",), exclude=()) -> list[Path]:
    "Expand member patterns into unique directories, optionally requiring a manifest; exclusions are relative to root."
    dirs = dict.fromkeys(d for pat in members for d in sorted(root.glob(pat)))
    return [d for d in dirs if d.is_dir() and (not manifest or (d/manifest).is_file())
        and not any(_matches_ws(os.path.relpath(d, root), e) for e in exclude)]

def _add_repo(repos_path: Path, repo: str, location, extras) -> bool:
    "Append one personal entry unless either repo list already contains it."
    local = _local_repos_path(repos_path)
    key = _repo_key(repo)
    if any(_repo_key(r) == key for p in (repos_path, local) for r in _load_repos(p)): return False
    content = local.read_text() if local.exists() else ""
    if content and not content.endswith("\n"): content += "\n"
    if extras: repo += f"[{','.join(sorted(extras))}]"
    if location: repo += f" {location}"
    local.write_text(content + repo + "\n")
    return True

def _remove_from_repos_file(path: Path, keys: set[str]):
    "Drop all matching entries in one pass, retaining the other lines verbatim."
    if not path.exists(): return
    with path.open(newline='') as f: lines = f.readlines()
    kept = [l for l in lines if not _is_repo_line(l) or _repo_key(_parse_repo_line(l)[0]) not in keys]
    if len(kept) != len(lines): path.write_text(''.join(kept), newline='')

def _pyproject(d: Path) -> dict|None:
    path = d/'pyproject.toml'
    if not path.is_file(): return None
    try: return path.read_toml()
    except tomllib.TOMLDecodeError:
        print(f"Skipping invalid TOML: {path}")

def _project_name(data) -> str|None:
    "Python project at the checkout root, skipping templates."
    if data is None: return
    name = data.get("project", {}).get("name")
    if isinstance(name, str) and name and '{' not in name and '}' not in name: return name

def _is_excluded(root: Path, d: Path, exclude) -> bool:
    if not exclude: return False
    rel = os.path.relpath(d.resolve(), root.resolve())
    return any(_matches_ws(rel, e) or _matches_ws(d.name, e) for e in exclude)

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

async def _pull(dirs: list[Path], workers: int):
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

async def _pull_changed(dirs: list[Path], workers: int) -> list:
    merged = []
    try: dirs, merged = await _changed_dirs(dirs)
    except Exception: pass
    await _pull(dirs, workers=workers)
    return merged

def _prepend_path(env: dict, *dirs: Path):
    cur = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
    add = [str(d) for d in dirs if d.is_dir() and str(d) not in cur]
    if add: env["PATH"] = os.pathsep.join(add + cur)

def _unmanaged(manager, tools, which=shutil.which):
    for tool in tools:
        path = which(tool)
        if not path or not os.path.samefile(path, manager): yield tool, path

def _wasm_installed(rustup, env=None):
    installed = subprocess.run([rustup, "target", "list", "--installed"], capture_output=True, text=True, env=env, check=True)
    return "wasm32-unknown-unknown" in installed.stdout.splitlines()

def _setup_tools(root: Path, repos_file: str, env: dict = None) -> tuple[list[str], dict]:
    "Check workspace toolchain and sccache prerequisites, installing or configuring anything missing."
    env = dict(os.environ if env is None else env)
    which = lambda cmd: shutil.which(cmd, path=env.get("PATH", ""))
    actions = []
    has_rust = bool(_crate_dirs(root))
    ws = _discover(*_ws_entries(root, repos_file))
    if (has_rust or ws.wasm) and not which("rustup") and (ws.wasm or not which("cargo")):
        if os.name == "nt": raise SystemExit("Install rustup from https://rustup.rs, then rerun ws-setup.")
        subprocess.run(["sh", "-c", "curl --proto =https --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain stable"], env=env, check=True)
        _prepend_path(env, Path(env.get("CARGO_HOME", Path.home()/".cargo"))/"bin")
        actions.append("installed rustup (stable)")
    if ws.wasm and (rustup := which("rustup")):
        for tool, path in _unmanaged(rustup, ("rustc", "cargo"), which):
            print(f"⚠️  {tool} resolves to {path or 'nothing'} rather than rustup; put $HOME/.cargo/bin first on PATH.")
        if not _wasm_installed(rustup, env):
            subprocess.run([rustup, "target", "add", "wasm32-unknown-unknown"], env=env, check=True)
            actions.append("added wasm32-unknown-unknown target")
    if has_rust:
        if not which("sccache"):
            if cargo := which("cargo"):
                subprocess.run([cargo, "install", "sccache", "--locked"], env=env, check=True)
                actions.append("installed sccache")
            else: print("⚠️  cargo not found; install Rust first, then rerun ws-setup to install sccache.")
        if _CargoConfig(root).sync_wrapper(env): actions.append("configured sccache")
    if ws.js:
        if not which("vp"):
            if os.name == "nt": raise SystemExit("Install Vite+ from https://viteplus.dev, then rerun ws-setup.")
            subprocess.run(["sh", "-c", "curl -fsSL https://vite.plus | bash"], env=env, check=True)
            _prepend_path(env, Path.home()/".vite-plus/bin", Path.home()/".local/bin")
            actions.append("installed Vite+ (vp)")
        if (vp := which("vp")) and any(_unmanaged(vp, ("node", "pnpm"), which)):
            subprocess.run([vp, "env", "on"], env=env, check=True)
            actions.append("enabled Vite+ managed shims")
            for tool, path in _unmanaged(vp, ("node", "pnpm"), which):
                print(f"⚠️  {tool} still resolves to {path or 'nothing'} rather than vp; put Vite+'s bin dir first on PATH (e.g. ~/.config/vite-plus/env).")
    return actions, env

"""## Setup, cloning, and status"""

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
        venv = Venv(root/'.venv')
        bindir = venv.bin
        env = venv.child_env()
        subprocess.run(['uv', 'venv', '--python', python, str(venv.path)], cwd=root, env=env, check=True)
        venv.patch_activate()
        subprocess.run(['uv', 'pip', 'install', '--no-config', '--python', str(venv.python), 'pip', 'fastws-cli>=0.0.45'], cwd=root, env=env, check=True)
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

def _ws_entries(workspace: str|Path, repos_file: str = "repos.txt") -> tuple[Path, list[tuple[str, Path, set[str]]]]:
    root = _ws_root(workspace, repos_file)
    return root, _load_repo_entries(_resolve_path(root, repos_file), root)

def _checkout_dirs(entries): return [d for _, d, _ in entries]

def _repo_label(d: Path, root: Path) -> str:
    dr, rr = d.resolve(), root.resolve()
    if dr == rr: return rr.name
    try: return str(dr.relative_to(rr))
    except ValueError: return str(d)

async def _repo_status(d: Path, root: Path, branches: bool, diff, skip: tuple[str, ...]):
    if not (d/".git").exists(): return None
    g = Git(d, sync=False)
    label = _repo_label(d, root)
    ex = skip if d.resolve() == root.resolve() else ()
    unpushed = (await g.log("--branches", "--not", "--remotes", format="%h %s", mute_errors=True)
        if branches else await g.log("@{upstream}..HEAD", "-1", format="%h %s", mute_errors=True)) or ""
    if diff is None:
        paths = [f':(exclude,literal){s}' for s in ex]
        changes = await g.status("-s", u=bool(ex), __=paths, mute_errors=True) or ""
        return AttrDict(label=label, changes=changes, unpushed=unpushed) if (changes or unpushed) else None
    rev = None if await g.rev_parse("--verify", "HEAD", mute_errors=True) else EMPTY_TREE_SHA
    report = await asyncio.to_thread(diff, d, rev=rev)
    files = [_status_file(f) for f in report.files if not (f.status=='untracked' and f.path.startswith(ex))]
    if files or unpushed: return _group(label, files, unpushed)

def _status_file(f):
    untracked = f.status=='untracked'
    label = f'{f.old_path} -> {f.path}' if f.old_path else f.path
    if untracked: label = f'?? {label}'
    directory = f.path.split('/', 1)[0] + '/' if '/' in f.path else '.'
    return AttrDict(label=label, directory=directory, untracked=untracked, edits=f.edits)

def _group(label, files, unpushed=""):
    from nlines import EditCounts
    edits = sum((f.edits for f in files), EditCounts())
    return AttrDict(label=label, edits=edits, files=files, untracked=sum(f.untracked for f in files), unpushed=unpushed)

def _review_order(row): return -row.edits.touched, -len(row.get('files', ())), row.label.casefold()

def _review_row(row, title, branches=False):
    e = row.edits
    cells = {title:row.label, 'Prod+':e.prod.added, 'Prod~':e.prod.changed, 'Prod-':e.prod.removed, 'Test':e.test.touched}
    other = dict(Strings=e.strings.touched, Docs=e.docs.touched, Comments=e.comments.touched)
    if title=='Repo': cells['Other'] = sum(other.values())
    else: cells.update(other)
    if title!='File': cells.update({'Files':len(row.files), '??':row.untracked})
    if title=='Repo':
        status = f'{len(row.unpushed.splitlines())} unpushed' if branches else 'unpushed'
        cells['Status'] = status if row.unpushed else ''
    return cells

def _dir_rows(files):
    groups = groupby(files, lambda f: f.directory)
    dirs = (_group(name, group) for name,group in groups.items())
    return [_review_row(d, 'Dir') for d in sorted(dirs, key=_review_order)]

def _print_table(rows):
    if not rows: return
    def fmt(v): return f'{v:,}' if isinstance(v, int) else v
    table = [list(rows[0])] + [list(map(fmt, row.values())) for row in rows]
    widths = [max(map(len,col)) for col in zip(*table)]
    for line in table: print('  '.join(s.ljust(w) if i==0 else s.rjust(w) for i,(s,w) in enumerate(zip(line,widths))).rstrip())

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
    _warn_merged(await _pull_changed(_checkout_dirs(entries), workers))

def _code_index(root, *, optional=False):
    try: from nlines import CodeIndex
    except ImportError:
        if optional: return
        raise SystemExit("ws-index requires nlines. Install it with: pip install 'nlines>=0.1.2'") from None
    return CodeIndex(root)

@call_parse
def ws_index(
    workspace: str = "",  # Workspace root; defaults to cwd ancestors or active venv parent
    repos_file: str = "repos.txt",  # Shared repo list for the CLI refresh
):
    "Open the cached workspace code index. The ws-index CLI refreshes it from the shared and local repo lists."
    if not is_cli(ws_index): return _code_index(_ws_root(workspace, repos_file))
    root, entries = _ws_entries(workspace, repos_file)
    idx = _code_index(root)
    n = idx.update(_checkout_dirs(entries))
    print(f"{idx.path}: {n} files updated")

async def _status_repos(workspace, repos_file, branches, detailed):
    diff = None
    if detailed:
        try: from nlines import diff
        except ImportError: raise SystemExit("Detailed ws-status requires nlines. Install it with: pip install nlines") from None
    root, entries = _ws_entries(workspace, repos_file)
    rr = root.resolve()
    member_dirs = [d for _, d, _ in entries if d.resolve() != rr]
    skip = tuple(d.resolve().relative_to(rr).as_posix() + "/" for d in member_dirs if d.resolve().is_relative_to(rr))
    repo_dirs = ([root] if (root/".git").exists() else []) + member_dirs
    res = [r for r in await parallel_async(_repo_status, repo_dirs, root, branches, diff, skip, n_workers=64) if r]
    return sorted(res, key=_review_order) if detailed else res

@call_parse
async def ws_status(
    repos_file: str = "repos.txt",  # File containing repo list
    branches: bool = False,  # Show unpushed commit details
    stat: bool = False,  # Show review counts per changed file
    summary: bool = False,  # Show one row per repo, largest review first
    dirs: bool = False,  # Group review counts by top-level directory
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
):
    "Show workspace changes and unpushed commits. Detailed views use nlines."
    detailed = stat or summary or dirs
    res = await _status_repos(workspace, repos_file, branches, detailed)
    if summary:
        _print_table([_review_row(r, 'Repo', branches) for r in res])
        if not (dirs or stat): return
    for r in res:
        print(f"\n=== {r.label} ===")
        if not detailed and r.changes: print(r.changes)
        if dirs: _print_table(_dir_rows(r.files))
        if stat: _print_table([_review_row(f, 'File') for f in sorted(r.files, key=_review_order)])
        if r.unpushed: print(r.unpushed if branches else "unpushed commits")

@call_parse
async def ws_branches(
    repos_file: str = "repos.txt",  # File containing repo list
    expected: str = "main",  # Expected branch name
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
):
    "Check if all repos are on the expected branch."
    root, entries = _ws_entries(workspace, repos_file)
    for line in await parallel_async(_branch_line, _checkout_dirs(entries), root, expected, n_workers=64): print(line)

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

def _dependency_dirs(start: Path, graph: dict) -> set[Path]:
    "The starting directory and its transitive local dependencies."
    seen, todo = set(), [start]
    while todo:
        d = todo.pop()
        if d in seen: continue
        seen.add(d)
        todo.extend(graph[d] - seen)
    return seen

def _build_selection(ws, project: str|None):
    "Python projects, JS metadata and JS dependency graph for the selected mixed-language closure."
    py = [(name, d) for name, d, _ in ws.projects]
    packages, js_graph = _js_graph(ws)
    if project is None: return py, packages, js_graph
    graph = {d: set(deps) for d,deps in js_graph.items()}
    names = {_pkg_key(n): d for n,d in py}
    for name, d in py:
        data = ws.python[d]
        deps = data.get('project', {}).get('dependencies', []) + data.get('build-system', {}).get('requires', [])
        graph.setdefault(d, set()).update(names[key] for dep in deps if (key := _pkg_key(dep_key(dep))) in names)
        graph[d].update(j for j in ws.nested.get(d, ()) if j in packages)
    matches = {d for n,d in py if _pkg_key(n) == _pkg_key(project)} | {d for d,p in packages.items() if p.get('name') == project}
    if not matches: raise SystemExit(f'No workspace project named {project}')
    if len(matches) > 1: raise SystemExit(f'Ambiguous workspace project {project}: {", ".join(map(str, sorted(matches)))}')
    dirs = _dependency_dirs(matches.pop(), graph)
    return [(n,d) for n,d in py if d in dirs], {d: p for d,p in packages.items() if d in dirs}, {d: deps for d,deps in js_graph.items() if d in dirs}

@contextmanager
def _cli_errors():
    "Exit without a traceback on command failures or missing settings, printing captured stderr and preserving command exit status."
    try: yield
    except subprocess.CalledProcessError as e:
        if e.stderr: print(e.stderr, file=sys.stderr, end='')
        raise SystemExit(e.returncode) from None
    except ConfigError as e: raise SystemExit(str(e)) from None

"""## Building and Cargo"""

@call_parse(pos=['command'])
def cargo_develop(
    command: str = 'develop', # Subcommand name supplied by Cargo
    path: str = '.', # Rust/Python project directory
    profile: str = None, # Cargo profile; default: tool.fastws.dev-profile, or release
    local: bool = False, # Install extension in-tree without modifying the active venv
):
    r"Build and install a mixed Rust/Python project's extension and opted-in binaries."
    with _cli_errors(): CargoProject(Path(path).resolve()).develop(profile=profile, local=local)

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
    with _cli_errors():
        for dest in CargoProject(Path(path).resolve()).stage_binaries(profile or None, target or None, features,
            all_features, no_default_features, zig=zig, manylinux=manylinux or None): print(f'Staged {dest}')

@call_parse
def ws_build(
    workspace: str = "",  # Workspace root; defaults to active venv parent when available
    out: str = ".dists",  # Output directory for Python sdists and npm tarballs, relative to the workspace root
    repos_file: str = "repos.txt",  # Shared repo list, read alongside its local counterpart
    force: bool = False,  # Rebuild every selected distribution, ignoring existing artifacts
    workers: int = 16,  # Number of parallel workers
    project: str = None,  # Build only this package and its transitive workspace dependencies
):
    "Build Python sdists and npm tarballs, preparing generated JS assets first; unchanged artifacts are skipped and superseded versions pruned."
    root, entries = _ws_entries(workspace, repos_file)
    out_path = _resolve_path(root, out)
    out_path.mkdir(parents=True, exist_ok=True)
    ws = _discover(root, entries)
    py, packages, js_graph = _build_selection(ws, project)
    selected_wasm = {repo: (name, pkg_dir) for repo, (name, pkg_dir) in ws.wasm.items()
        if pkg_dir in packages or (repo in packages and packages[repo].get('name') == name)}
    wasm_owner = {pkg_dir: repo for repo, (_, pkg_dir) in selected_wasm.items()}
    existing = {('sdist', n): paths for n,paths in _sdists_by_pkg(out_path).items()}
    existing.update({('npm', n): paths for n,paths in _npm_dists_by_pkg(out_path).items()})
    if selected_wasm:
        _check_wasm_toolchain()
        try:
            _build_native_and_wasm(_native_projects(selected_wasm), selected_wasm, workers)
        except subprocess.CalledProcessError as e: raise SystemExit(e.returncode) from None
    for pkg_dir in wasm_owner: packages[pkg_dir] = json.loads((pkg_dir/'package.json').read_text())
    artifacts = [('sdist', n, d) for n,d in py]
    artifacts += [('npm', p['name'], d) for d,p in packages.items() if p.get('name') and p.get('version') and not p.get('private')]
    build_dirs = [d for d in js_graph if packages[d].get('scripts', {}).get('build')]
    js_closure = {d: _dependency_dirs(d, js_graph) for d in build_dirs}
    for _, d in py:
        if nested := [j for j in ws.nested.get(d, ()) if j in js_closure]: js_closure[d] = {d}.union(*(js_closure[j] for j in nested))
    lock = root/'pnpm-lock.yaml'
    def stale():
        if force: return artifacts
        dirs = set(packages) | set(selected_wasm) | {d for _,d in py}
        mtimes = {d: _src_mtime(d) if d.exists() else 0 for d in dirs}
        for pkg, owner in wasm_owner.items(): mtimes[pkg] = mtimes[owner] = max(mtimes[pkg], mtimes[owner])
        lock_mtime = lock.stat().st_mtime if lock.exists() else 0
        for d in js_closure: mtimes[d] = max(mtimes[d], lock_mtime)
        return [(kind, n, d) for kind,n,d in artifacts if not (cur := existing.get((kind, _pkg_key(n) if kind == 'sdist' else n)))
            or max(mtimes[p] for p in js_closure.get(d, {d})) > max(p.stat().st_mtime for p in cur)]
    todo = stale()
    if todo and build_dirs:
        _check_vp()
        try: _build_js(root, workers, dirs=build_dirs if project else None)
        except subprocess.CalledProcessError as e: raise SystemExit(e.returncode) from None
        todo = stale()
    elif any(kind == 'npm' for kind, _, _ in todo): _check_vp()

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

def _upgrade_stamp(root: Path, name: str) -> Path:
    "Stamp whose mtime records the last dependency upgrade; kept inside .git (never tracked) when the root is a git repo."
    gitdir = root/".git"
    return gitdir/name if gitdir.is_dir() else root/f".{name}"

def _should_upgrade(stamp: Path, days: int) -> bool:
    return not stamp.exists() or time.time() - stamp.stat().st_mtime > days*86400

def _crate_dirs(root: Path) -> list[Path]:
    "Root dirs containing a Cargo.toml: the crate view of the workspace, independent of uv membership"
    return [d for d in _project_dirs(root, "Cargo.toml") if not d.name.startswith((".", "_"))]

def _read_manifests(dirs):
    manifests = {}
    for d in dirs:
        try: manifests[d] = (d/"Cargo.toml").read_toml()
        except tomllib.TOMLDecodeError: continue
    return manifests

def _registry_requirements_from(manifests) -> set[str]:
    "Packages that any parsed Cargo manifest requires from crates.io: a version with no `path`, `git`, `registry` or `workspace` key."
    return {spec.get("package", name) if isinstance(spec, dict) else name
        for data in manifests for deps in _cargo_dep_tables(data, every=True)
        for name, spec in deps.items() if isinstance(spec, str) or isinstance(spec, dict) and not {"path", "git", "registry", "workspace"} & spec.keys()}

def _entry_changes(current, new):
    "Added and removed keys, in the order supplied."
    return [k for k in new if k not in current], [k for k in current if k not in new]

def _sccache_disk_dir() -> Path: return Path(d).expanduser() if (d := os.environ.get("SCCACHE_DIR")) else xdg_cache_home()/"sccache"

def _render_sccache_config(root: Path, content: str) -> str:
    "Return local-disk sccache TOML config with `root` in `basedirs` and `[cache.disk]`, removing legacy R2 sections."
    doc = tomllib.loads(content) if content else {}
    basedirs = doc.setdefault("basedirs", [])
    ws_str = str(root.resolve())
    if ws_str not in basedirs: basedirs.append(ws_str)
    cache = _toml_table(doc, "cache")
    cache.pop("multilevel", None)
    cache.pop("s3", None)
    if "disk" not in cache: cache["disk"] = dict(dir=str(_sccache_disk_dir()), size=10737418240)
    return dumps_toml(doc)

def cargo_setup(
    root:str|Path, # Workspace root directory (expands `~`)
    *,
    root_dir:bool=False, # Write `[unstable] root-dir` so Cargo uses a common source root
)->tuple[list[str], list[str]]: # `(added, removed)` patch crate names
    "Regenerate local Cargo patches and the compile-lock wrapper without pulling or building."
    return _CargoConfig(root).sync(root_dir)

class _CargoConfig:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.dir = self.root/".cargo"
        self.script, self.conf = self.dir/"sccache", self.dir/"sccache.toml"
        self.config = self.dir/"config.toml"
        self.before = self.config.read_text() if self.config.exists() else ""
        self.doc = tomllib.loads(self.before)

    @cached_property
    def crates(self): return _crate_dirs(self.root)

    @property
    def _wrapper(self): return self.doc.get("build", {}).get("rustc-wrapper")

    def sync_wrapper(self, env=None):
        old = self._wrapper
        changed = self._set_wrapper(env)
        if old != self._wrapper: self._save()
        return changed

    def _save(self):
        text = dumps_toml(self.doc)
        if text == self.before: return
        self.dir.mkdir(exist_ok=True)
        self.config.write_text(text)

    def sync(self, root_dir=False):
        self._set_wrapper(None)
        if root_dir or 'root-dir' in self.doc.get('unstable', {}): _toml_table(self.doc, 'unstable')['root-dir'] = str(self.root)
        _toml_table(self.doc, 'term').setdefault('quiet', True)
        changes = self._patches()
        self._save()
        return changes

    def _local(self, spec):
        return isinstance(spec, dict) and (p := spec.get("path")) and (self.dir/Path(p).expanduser()).resolve().is_relative_to(self.root)

    def _desired_patches(self):
        "Include nested member requirements for crates.io, but only root manifests for git dependencies."
        roots = _read_manifests(self.crates)
        members = (m for d,data in roots.items() for m in _project_dirs(d, "Cargo.toml", data.get("workspace", {}).get("members", [])) if m not in roots)
        manifests = roots | _read_manifests(members)
        crates = {pkg["name"]:d for d,data in manifests.items() if "name" in (pkg := data.get("package", {}))}
        for name in _registry_requirements_from(manifests.values()):
            if path := crates.get(name): yield "crates-io", name, path
        for data in roots.values():
            for deps in _cargo_dep_tables(data):
                for name, spec in deps.items():
                    if not isinstance(spec, dict) or not (url := spec.get("git")): continue
                    pkg = spec.get("package", name)
                    if path := crates.get(pkg): yield url, pkg, path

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
        path_env = (env or os.environ).get("PATH")
        if not (sccache := shutil.which("sccache", path=path_env)):
            print("⚠️  sccache not found; Rust builds won't use compiler caching. Run ws-setup to install it.")
        if current and current not in {str(p) for p in (self.script, *legacy)} and Path(current).name.lower() not in ("sccache", "sccache.exe"): return False
        for p in legacy: p.unlink(missing_ok=True)
        if not sccache:
            if current: del self.doc["build"]["rustc-wrapper"]
            return False
        self.dir.mkdir(parents=True, exist_ok=True)
        changed = self._sync_cache(sccache, env)
        if os.name == "nt":
            self.script.unlink(missing_ok=True)
            wrapper = sccache
        else:
            lines = ["#!/bin/sh", f"export SCCACHE_CONF={shlex.quote(str(self.conf))}"]
            if _fastws_cfg(self.root).get("timing-lock") and shutil.which("flock", path=path_env):
                lines += ["flock -s /tmp/aai-ws-timing.gate true", f'exec flock -s /tmp/aai-ws-timing.lock {shlex.quote(sccache)} "$@"']
            else: lines.append(f'exec {shlex.quote(sccache)} "$@"')
            if write_if_changed(self.script, "\n".join(lines) + "\n"):
                self.script.chmod(0o755)
                changed = True
            wrapper = str(self.script)
        if current == wrapper: return changed
        _toml_table(self.doc, "build")["rustc-wrapper"] = wrapper
        return True

def _cargo_dep_tables(data, every=False):
    "A manifest's dependency and build-dependency tables, top-level and per target; with `every`, its dev-dependency tables and `[workspace.dependencies]` too"
    names = ("dependencies", "build-dependencies", "dev-dependencies")[:3 if every else 2]
    for name in names: yield data.get(name, {})
    for target in data.get("target", {}).values():
        for name in names: yield target.get(name, {})
    if every: yield data.get("workspace", {}).get("dependencies", {})

def _rustup_update(root: Path):
    "Update the stable Rust toolchain when rustup is installed, and no root toolchain pin exists."
    if not (rustup := shutil.which("rustup")): return
    if any((root/f).exists() for f in ("rust-toolchain.toml", "rust-toolchain")): return
    res = subprocess.run([rustup, "update", "stable"], capture_output=True, text=True)
    if res.returncode: print(f"⚠️  rustup update stable failed\n{((res.stdout or '') + (res.stderr or '')).strip()}")
    elif out := (res.stdout or "").strip(): print(out)

def _cargo_update(crates, workers: int):
    "Float each member crate's Cargo.lock to latest matching versions, in parallel; prints what moved."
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

def _native_projects(dirs):
    return [p for p in map(CargoProject, dirs) if p.is_native]

def _wasm_package_spec(d: Path, cfg) -> tuple[str, Path] | None:
    "Static `(npm_name, output_dir)` from `[tool.fastws].wasm-package`, or None."
    spec = cfg.get("wasm-package")
    if spec is None: return None
    if not isinstance(spec, dict) or not isinstance(spec.get("name"), str) or not spec["name"] or not isinstance(spec.get("path"), str) or not spec["path"]:
        raise SystemExit(f"{d/'pyproject.toml'}: `[tool.fastws].wasm-package` requires non-empty `name` and `path` strings.")
    return spec["name"], (d/spec["path"]).resolve()

def _js_package_specs(d: Path, cfg) -> list[Path]:
    "Explicit nested JS package dirs from `[tool.fastws].js-packages`."
    specs = cfg.get("js-packages", [])
    if not isinstance(specs, list) or not all(isinstance(s, str) and s for s in specs):
        raise SystemExit(f"{d/'pyproject.toml'}: `[tool.fastws].js-packages` must be a list of package paths.")
    return [(d/s).resolve() for s in specs if (d/s/"package.json").is_file()]

def _pnpm_patterns(root: Path) -> list[str]:
    declared = []
    for name in ("pnpm-workspace.yaml", "pnpm-workspace.shared.yaml"):
        path = root/name
        if path.exists() and isinstance(pkgs := _yaml_load(path).get("packages"), list): declared = pkgs
    return declared

def _discover(root: Path, entries):
    "Python uses listed checkouts. JS and WASM also include unlisted directories under the workspace root."
    exclude = _fastws_cfg(root).get("exclude", [])
    listed = {d.resolve():extras for _,d,extras in entries if not _is_excluded(root, d, exclude)}
    python = {d:_pyproject(d) for d in listed}
    projects = [(name, d, extras) for d,extras in listed.items() if (name := _project_name(python[d]))]

    def ok(d):
        return (not d.name.startswith((".", "_")) and d.name != "node_modules"
            and not any(_matches_ws(_rel_ws_path(root, d), e) for e in exclude))

    local = _project_dirs(root, exclude=exclude)
    repos = dict.fromkeys(d.resolve() for d in [*local, *listed] if d.is_dir() and ok(d))
    roots = [d for d in local if (d/"package.json").is_file()]
    roots += _project_dirs(root, "package.json", _pnpm_patterns(root))
    roots += [d for d in listed if (d/"package.json").is_file()]
    npm, members = {}, []
    for d in dict.fromkeys(roots):
        if not ok(d): continue
        data = json.loads((d/"package.json").read_text())
        npm[d.resolve()] = data
        members += [d] + _project_dirs(d, "package.json", _workspace_patterns(data, d/"package.json"))

    wasm, nested, superseded = {}, {}, set()
    for d in repos:
        cfg = _fastws_cfg(d, python.get(d))
        if spec := _wasm_package_spec(d, cfg): wasm[d] = spec
        if not (d/"pyproject.toml").is_file(): continue
        if paths := _js_package_specs(d, cfg):
            nested[d] = paths
            members += paths
        if spec:
            if npm.get(d, {}).get("name") == spec[0]: superseded.add(spec[1])
            else: members.append(spec[1])
    js = list(dict.fromkeys(d.resolve() for d in members if ok(d) and d.resolve() not in superseded))
    return AttrDict(projects=projects, js=js, wasm=wasm, nested=nested, npm=npm, python=python)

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
        for name,key in (("vite","vite-plus-core"), ("vitest","vitest")):
            if not (version := toolchain.get(key)): continue
            ov.pop(name, None)
            wildcard = f"{name}@*"
            if name in shared_ov: ov.pop(wildcard, None)
            else: ov[wildcard] = f"npm:@voidzero-dev/vite-plus-core@{version}" if name=="vite" else version
        if ov or "overrides" in data: data["overrides"] = ov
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

def _js_graph(ws):
    "Package manifests and local build dependencies, keyed by package directory."
    wasm_by_dir = {pkg_dir: name for name, pkg_dir in ws.wasm.values()}
    packages = {}
    for d in ws.js:
        if d in ws.npm: packages[d] = ws.npm[d]
        elif (d/"package.json").is_file(): packages[d] = json.loads((d/"package.json").read_text())
        elif d in wasm_by_dir: packages[d] = {"name": wasm_by_dir[d]}
    names = {data["name"]: d for d,data in packages.items() if data.get("name")}
    graph = {d: {names[n] for key in ("dependencies", "devDependencies", "optionalDependencies")
        for n in data.get(key, {}) if n in names} for d,data in packages.items()}
    return packages, graph

def _check_wasm_toolchain():
    "Require rustup's compiler proxies and the `wasm32-unknown-unknown` target."
    if not (rustup := shutil.which("rustup")):
        raise SystemExit("Rust-backed WebAssembly builds require rustup. Run ws-setup to install it.")
    for tool, path in _unmanaged(rustup, ("rustc", "cargo")):
        raise SystemExit(f"""Rust-backed WebAssembly builds require rustup-managed Rust, but {tool} resolves to {path or 'nothing'}. Put rustup's bin directory first on PATH after Homebrew or other toolchain setup in your shell profile (normally: export PATH="$HOME/.cargo/bin:$PATH"; use $CARGO_HOME/bin when customized). Homebrew Rust can remain installed. Open a new shell and rerun ws-sync.""")
    if not _wasm_installed(rustup):
        raise SystemExit("WebAssembly builds require the wasm32-unknown-unknown Rust target. Run ws-setup to install it.")

def _check_vp():
    "Require Vite+ (`vp`) and its managed `node` and `pnpm` shims on PATH."
    if not (vp := shutil.which("vp")): raise SystemExit("JavaScript workspaces require Vite+ (vp). Run ws-setup to install it.")
    for tool, path in _unmanaged(vp, ("node", "pnpm")):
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

def _build_wasm(repo: Path, env: dict|None):
    "Run `cargo wasm` in `repo` through the workspace's configured Cargo, isolated under `<target>/wasm`."
    cmd, cmd_env = _cargo_command("wasm", env=env, root=repo)
    base = cmd_env.get("CARGO_TARGET_DIR")
    target = (repo.resolve() / Path(base).expanduser() if base else repo.resolve() / "target") / "wasm"
    cmd_env["CARGO_TARGET_DIR"] = str(target)
    subprocess.run(cmd, cwd=repo, env=cmd_env, check=True)

def _build_native_and_wasm(native: list[CargoProject], wasm_pkgs, workers: int, *, env_fn=None):
    "Build native Rust/Python projects and wasm packages concurrently, then run post-develop hooks and refresh wasm assets."
    if not native and not wasm_pkgs: return
    envs = {d: env_fn(d) for d in wasm_pkgs.keys() | {p.root for p in native}} if env_fn else {}
    jobs = [partial(_build_wasm, d, env=envs.get(d)) for d in wasm_pkgs]
    jobs.extend(partial(p.develop, env=envs.get(p.root), post=False) for p in native)
    with ThreadPoolExecutor(max_workers=workers) as ex: list(ex.map(lambda fn: fn(), jobs))
    refresh = [p.root for p in native if p.post_develop(env=envs.get(p.root)) and p.root in wasm_pkgs]
    if refresh:
        with ThreadPoolExecutor(max_workers=workers) as ex: list(ex.map(lambda d: _build_wasm(d, env=envs.get(d)), refresh))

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
    _run_quiet(["vp", "install"], root)
    _build_js(root, build_workers)

"""## Syncing and membership"""

@call_parse
async def ws_sync(
    workspace: str = "",  # Workspace root; defaults to cwd ancestors or active venv parent
    repos_file: str = "repos.txt",  # Shared repo list, read alongside its local counterpart
    workers: int = 64,  # Number of parallel clone, pull and dependency-update workers
    upgrade: bool = False,  # Force the once-daily dependency upgrade pass
    build_workers: int = os.cpu_count() or 1,  # Concurrent projects per build phase; defaults to CPU count
):
    "Pull the workspace baseline, clone missing shared/local repos, then pull projects and sync; upgrade Python deps daily and Rust toolchain/Cargo deps weekly."
    with _cli_errors():
        root = _ws_root(workspace, repos_file)
        repos_path = _resolve_path(root, repos_file)
        await _pull_workspace(root)
        entries = _load_repo_entries(repos_path, root)
        await _clone_repos(entries, workers)
        dirs = _checkout_dirs(entries)
        merged = await _pull_changed(dirs, workers=workers)
        try:
            ws = _discover(root, entries)
            projects = ws.projects
            cargo = _CargoConfig(root)
            added_p, removed_p = cargo.sync()
            if added_p: print(f"Cargo patches added: {', '.join(added_p)}")
            if removed_p: print(f"Cargo patches removed: {', '.join(removed_p)}")

            if ws.wasm: _check_wasm_toolchain()
            if ws.js: _check_vp()
            if ws.js or any((root/f).exists() for f in ("pnpm-workspace.yaml", "pnpm-workspace.shared.yaml", "package.json.shared")):
                tc = _vp_toolchain() if ws.js else {}
                added_j, removed_j = _sync_ws_pnpm_workspace(root, ws.js, toolchain=tc)
                _sync_ws_package_json(root, toolchain=tc)
                if added_j: print(f"JS workspace packages added: {', '.join(added_j)}")
                if removed_j: print(f"JS workspace packages removed: {', '.join(removed_j)}")

            py_stamp, cargo_stamp = _upgrade_stamp(root, "fastws-upgraded"), _upgrade_stamp(root, "fastws-cargo-upgraded")
            up, cargo_up = upgrade or _should_upgrade(py_stamp, 1), upgrade or _should_upgrade(cargo_stamp, 7)
            if cargo_up and cargo.crates:
                _rustup_update(root)
                _cargo_update(cargo.crates, workers)
            native = _native_projects(d for _,d,_ in projects)
            venv = Venv.active(root, required=bool(projects))
            if projects: venv.install(root, projects, upgrade=up)
            if venv: venv.write_pytest_pth()
            post_js, pre_js = partition(native, lambda p: p.bin_only and (p.root/'package.json').is_file())
            _build_native_and_wasm(pre_js, ws.wasm, build_workers, env_fn=_sync_cargo_env)
            if up: py_stamp.touch()
            if cargo_up: cargo_stamp.touch()
            if ws.js: _sync_js(root, build_workers)
            if post_js:
                with ThreadPoolExecutor(max_workers=build_workers) as ex: list(ex.map(lambda p: p.develop(env=_sync_cargo_env(p.root)), post_js))
        finally: _warn_merged(merged)
        if (idx := _code_index(root, optional=True)) is not None: idx.update(dirs)

@call_parse
async def ws_add(
    repo: str,  # Repo entry (owner/repo[dev,test] with optional checkout path) or existing local folder
    workspace: str = "",  # Workspace root; defaults to cwd ancestors or active venv parent
    repos_file: str = "repos.txt",  # Repo list to update
    workers: int = 64,  # Number of parallel workers
):
    "Add a personal repo to the local list (a local folder resolves via its origin remote), then run ws-sync."
    root = _ws_root(workspace, repos_file)
    repos_path = _resolve_path(root, repos_file)
    repo, location, extras = _resolve_add_target(root, repo)
    if _add_repo(repos_path, repo, location, extras): print(f"Added repo: {repo}")
    else: print(f"Repo already present: {repo}")
    await ws_sync(str(root), repos_file, workers=workers)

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

def _resolve_add_target(root: Path, repo: str) -> tuple[str, str|None, set[str]]:
    "Return the repo, optional checkout location and extras for a personal entry."
    if repo.startswith(("~", "/", ".")) and (d := Path(repo).expanduser()).is_dir():
        if d.resolve().parent == root.resolve(): repo = d.name
        else: return _origin_repo(d), _home_relative(repo), set()
    d = root/repo
    if _is_repo_spec(repo) or not d.is_dir():
        spec, location, extras = _parse_repo_line(repo)
        return _normalize_repo(spec), location, extras
    parsed = _origin_repo(d)
    if not any((d/f).exists() for f in ("pyproject.toml", "Cargo.toml", "package.json")):
        raise SystemExit(f"{d.name} has no pyproject.toml, Cargo.toml or package.json: scaffold the project first, then re-run ws-add")
    return parsed, None, set()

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
    workspace: str = "",  # Workspace root; defaults to cwd ancestors or active venv parent
    repos_file: str = "repos.txt",  # Shared repo list, read alongside its local counterpart
):
    "Remove listed repos from both lists, uninstall their editable packages, and ask before deleting each checkout."
    root, entries = _ws_entries(workspace, repos_file)
    repos_path = _resolve_path(root, repos_file)
    local_path = _local_repos_path(repos_path)
    targets = {}
    for arg in (repo, *repos):
        key = _repo_key(_parse_github_repo(arg) or arg)
        matches = [(r, d) for r, d, _ in entries if key in (_repo_key(r), _repo_dir(r).casefold())]
        if not matches: raise SystemExit(f"Repo not listed: {arg}")
        if len(matches) > 1: raise SystemExit(f"Ambiguous repo: {arg}. Specify owner/repo.")
        repo, location = matches[0]
        d = _resolve_repo_dir(root, repo)
        if location.resolve() != d: raise SystemExit(f'Refusing to remove {repo}: custom checkout location {location}; manage it explicitly')
        if d in targets: continue
        if d.exists() and (issues := _repo_safety_issues(d)):
            raise SystemExit("Refusing to remove:\n" + "\n".join(f"  - {i}" for i in issues))
        targets[d] = repo
    venv = Venv.active(root, required=False)
    pkg_names = venv.owned_editables([(name,d) for d in targets if (name := _project_name(_pyproject(d)))]) if venv else []
    keys = {_repo_key(r) for r in targets.values()}
    for path in (repos_path, local_path): _remove_from_repos_file(path, keys)
    for d in targets:
        if d.exists():
            try: ans = input(f"Remove directory {d}? [y/N] ")
            except EOFError: ans = ""
            if ans.strip().lower() in ("y", "yes"): shutil.rmtree(d)
    if pkg_names: venv.uninstall(pkg_names)
