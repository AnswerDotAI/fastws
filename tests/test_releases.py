from fastcore.basics import AttrDict

import fastws.releases as relmod


def _rel(tag): return AttrDict(tag_name=tag)


def test_newest_tag_by_version_not_publish_order():
    assert relmod._newest_tag([_rel("v0.1.17"), _rel("v0.1.18"), _rel("v0.1.9")]) == "v0.1.18"
    assert relmod._newest_tag([]) is None


def test_release_selection_uses_checkout_paths(tmp_path):
    (tmp_path/'repos.txt').write_text('org/app\norg/lib checkout\nother/lib elsewhere\n')
    for d,name,deps in [('app', 'app', ['pkg']), ('checkout', 'pkg', [])]:
        (tmp_path/d).mkdir()
        (tmp_path/d/'pyproject.toml').write_text(f'[project]\nname = "{name}"\ndependencies = {deps!r}\n')
    root,entries = relmod._ws_entries(tmp_path)
    assert relmod._release_repos(root, entries, 'app', False) == {'org/app':'app', 'org/lib':'lib'}
    assert relmod._release_repos(root, entries, 'checkout', True) == {'org/lib':'lib'}


def test_release_report_keeps_repo_order_and_duplicate_names():
    err = ValueError("missing tag")
    report = relmod.ReleaseReport([("lib", ["change"]), ("stable", []), ("lib", err), ("new", None)])
    assert report.details == [("lib", ["change"]), ("lib", err)]
    assert report.no_releases == ["new"] and report.up_to_date == ["stable"]
    text = repr(report)
    assert text.index("change") < text.index("missing tag") < text.index("no releases: new") < text.index("up to date: stable")
