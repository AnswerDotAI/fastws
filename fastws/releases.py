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
from fastcore.xtras import repo_details
from ghapi.core import GhApi, dep_closure, local_dep_graph
from packaging.version import InvalidVersion, Version

from .core import Workspace, _repo_dir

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
    ws = Workspace(workspace, repos_file)
    repos = _release_repos(ws, project, nodeps)
    res = await parallel_async(_check_release, repos, GhApi(), _skip_pats(skip, ws), return_exceptions=True)
    return ReleaseReport(zip(repos.values(), res))

def _release_repos(ws, project, nodeps):
    "Map GitHub specs to display names, selecting dependencies by checkout path."
    entries = ws.repos.items()
    if project is None:
        cwd = Path.cwd().resolve()
        project = next((d.name for _,d in entries if cwd.is_relative_to(d.resolve())), None)
    if nodeps and not project: raise SystemExit("nodeps requires a project: pass one, or run from inside a repo")
    if project:
        g = local_dep_graph(ws.root)
        key = project.casefold()
        if key not in g: key = next((k for k, v in g.items() if v[0].casefold() == key), key)
        dirs = {g[key][0]} if nodeps else dep_closure(key, g)
        paths = {(ws.root/d).resolve() for d in dirs}
        entries = [e for e in entries if e[1].resolve() in paths]
    excl = {e.casefold() for e in ws.config.get("release_exclude", [])}
    return {r:name for r,_ in entries if (name := _repo_dir(r)).casefold() not in excl}

def _skip_pats(skip, ws: Workspace|None = None) -> list[re.Pattern]:
    "Compiled skip patterns: defaults + `[tool.fastws].release_skip` from the workspace `fastws.toml` (or `pyproject.toml`) + `skip`."
    pats = list(DEFAULT_SKIP)
    pats += (ws or Workspace()).config.get("release_skip", [])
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
    return await _check_release(repo, GhApi(), skip)

async def _check_release(repo, api, skip):
    owner, name = repo_details(repo, default_owner='AnswerDotAI')
    tag = _newest_tag(await api.repos.list_releases(owner, name, per_page=100))
    if tag is None: return None
    branch = await api.default_branch(owner=owner, repo=name)
    cmp = await api.repos.compare_commits(owner, name, f"{tag}...{branch}")
    pats = skip if skip and isinstance(skip[0], re.Pattern) else _skip_pats(skip)
    headlines = (c.commit["message"].splitlines()[0] for c in cmp.commits)
    return [m for m in headlines if not any(p.match(m) for p in pats)]

def _release_block(repo, pending):
    if isinstance(pending, Exception): return f"{repo}: ERROR {pending}"
    commits = "\n".join(f"  - {m}" for m in pending)
    return f"{repo} ({len(pending)} unreleased):\n{commits}"

class ReleaseReport(list):
    r"""Rows of `(repo, pending)` where `pending` is a list of commit summaries, `None` (no releases), or an `Exception`.

    `.details` keeps rows with unreleased commits or errors in input order. `.no_releases` and `.up_to_date` list the remaining repo names.

    ```{python}
    repr(ReleaseReport([('fastcore', ['Fix edge case']), ('fastship', []), ('newpkg', None)]))
    ```
    """
    @property
    def details(self): return [(r,p) for r,p in self if isinstance(p, Exception) or p]

    @property
    def no_releases(self): return [r for r,p in self if p is None]

    @property
    def up_to_date(self): return [r for r,p in self if p == []]

    def __repr__(self):
        blocks = [_release_block(repo, pending) for repo,pending in self.details]
        if names := self.no_releases: blocks.append(f"no releases: {' '.join(names)}")
        if names := self.up_to_date: blocks.append(f"up to date: {' '.join(names)}")
        return "\n".join(blocks) or "nothing to check"
