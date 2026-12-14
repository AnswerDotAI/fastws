"""Check which workspace repos have commits since their newest release.

Repos without GitHub releases report `None`. Commit messages matching `DEFAULT_SKIP`, `fastws.toml` `release_skip`, or `skip` are ignored; GitHub API failures per repo are captured inside `ReleaseReport`.
"""
# - order: 3
# - title: Checking unreleased commits
from __future__ import annotations

__all__ = ["DEFAULT_SKIP", "ws_releases", "check_releases", "check_release", "ReleaseReport"]

import re
from pathlib import Path

from fastcore.script import call_parse
from fastcore.parallel import parallel_async
from ghapi.core import APIError, GhApi, dep_closure, local_dep_graph
from packaging.version import InvalidVersion, Version

from .core import _fastws_cfg, _load_repo_entries, _resolve_path, _ws_root

# Start-of-message regexes for commits that need no release (curation noise, CI config, docs regen)
DEFAULT_SKIP = ["bump$", "Bump version to ", "meta", "auto", "README", "regen readme", "nbdev regen",
    "update .gitignore", r"\.?gitignore$", "workflow", "chkstyle skip", "tests$", "md$", "docs?$", "clean$", "CI$", "ignore$", "allowed_metadata_keys$"]

@call_parse
async def ws_releases(
    project: str = None,  # Limit to this package's transitive workspace dependencies (default: the repo containing cwd, if any)
    skip: str = None,  # Extra start-of-message regex for commits that need no release
    workspace: str = "",  # Workspace root (defaults to the active venv's parent, else cwd)
    repos_file: str = "repos.txt",  # File containing repo list
    nodeps: bool = False,  # Report only the project itself, not its dependency closure
):
    "Report workspace repos with commits since their newest release."
    print(repr(await check_releases(project=project, skip=skip, workspace=workspace, repos_file=repos_file, nodeps=nodeps)))

async def check_releases(
    project:str=None, # Limit to this package's transitive workspace dependencies (default: the repo containing cwd, if any)
    skip=None, # Extra start-of-message regex or list of regexes for commits that need no release
    workspace:str="", # Workspace root (defaults to the active venv's parent, else cwd)
    repos_file:str="repos.txt", # File containing the repo list
    nodeps:bool=False, # Report only `project` itself rather than its dependency closure
)->ReleaseReport: # Rows of `(repo, pending)` across the selected workspace repos
    """Check workspace repos for unreleased commits.

    Passing `project` (or running inside a member checkout) restricts the check to that package's transitive dependency closure, or to the package itself with `nodeps=True`. Repos listed in `fastws.toml` `release_exclude` (or `[tool.fastws].release_exclude`) are skipped.
    """
    root = _ws_root(workspace)
    repos = [r for r,_,_ in _load_repo_entries(_resolve_path(root, repos_file), root)]
    excl = {e.casefold() for e in _fastws_cfg(root).get("release_exclude", [])}
    repos = [r for r in repos if r.split("/")[-1].casefold() not in excl]
    if project is None: project = _cwd_project(root, repos_file)
    if nodeps and not project: raise SystemExit("nodeps requires a project: pass one, or run from inside a repo")
    if project:
        g = local_dep_graph(root)
        key = project.casefold()
        if key not in g: key = next((k for k, v in g.items() if v[0].casefold() == key), key)
        dirs = {g[key][0]} if nodeps else dep_closure(key, g)
        repos = [r for r in repos if r.split("/")[-1] in dirs]
    pats = _skip_pats(skip, root)
    res = await parallel_async(check_release, repos, skip=pats, return_exceptions=True)
    return ReleaseReport(zip([r.split("/")[-1] for r in repos], res))

def _skip_pats(skip=None, root: Path|None = None) -> list[re.Pattern]:
    "Compiled skip patterns: defaults + `[tool.fastws].release_skip` from the workspace `fastws.toml` (or `pyproject.toml`) + `skip`."
    pats = list(DEFAULT_SKIP)
    pats += _fastws_cfg(root or _ws_root()).get("release_skip", [])
    pats += [skip] if isinstance(skip, str) else list(skip or [])
    return [re.compile(p) for p in pats]

def _newest_tag(rels) -> str|None:
    "Tag of the highest-versioned release (publish timestamps can be out of order)."
    def key(r):
        try: return Version(r.tag_name.lstrip("v"))
        except InvalidVersion: return Version("0")
    return max(rels, key=key).tag_name if rels else None

async def check_release(
    repo:str, # Repository name (`'name'` or `'owner/name'`; default owner is `AnswerDotAI`)
    skip=None, # Extra start-of-message regex, list of regexes, or precompiled `re.Pattern` list to ignore
)->list[str]|None: # First lines of commits on the default branch since the newest release, or `None` when the repo has no releases
    "Return unreleased commit summaries for one GitHub repository."
    owner, _, name = repo.rpartition("/")
    api = GhApi(owner=owner or "AnswerDotAI", repo=name)
    tag = _newest_tag(await api.repos.list_releases(per_page=100))
    if tag is None: return None
    try: cmp = await api.repos.compare_commits(basehead=f"{tag}...main")
    except APIError:  # default branch isn't `main` (e.g. older repos on `master`)
        branch = (await api.repos.get()).default_branch
        cmp = await api.repos.compare_commits(basehead=f"{tag}...{branch}")
    pats = skip if skip and isinstance(skip[0], re.Pattern) else _skip_pats(skip)
    return [m for c in cmp.commits if not any(p.match(m := c.commit["message"].splitlines()[0]) for p in pats)]

class ReleaseReport(list):
    r"""Rows of `(repo, pending)` where `pending` is a list of commit summaries, `None` (no releases), or an `Exception`.

    ```{python}
    repr(ReleaseReport([('fastcore', ['Fix edge case']), ('fastship', []), ('newpkg', None)]))
    ```
    """
    def __repr__(self):
        out = []
        for repo, pending in self:
            if isinstance(pending, Exception): out.append(f"{repo}: ERROR {pending}")
            elif pending: out.extend([f"{repo} ({len(pending)} unreleased):", *(f"  - {m}" for m in pending)])
        quiet = [repo for repo, p in self if p is None]
        clean = [repo for repo, p in self if p == []]
        if quiet: out.append(f"no releases: {' '.join(quiet)}")
        if clean: out.append(f"up to date: {' '.join(clean)}")
        return "\n".join(out) or "nothing to check"

def _cwd_project(root: Path, repos_file: str = "repos.txt") -> str|None:
    "Dir name of the workspace member checkout containing cwd (None at the root or outside every member)."
    cwd = Path.cwd().resolve()
    for _, d, _ in _load_repo_entries(_resolve_path(root, repos_file), root):
        if cwd.is_relative_to(d.resolve()): return d.name
    return None


