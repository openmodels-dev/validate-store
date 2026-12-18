from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

import validate_store as vs

STORES = Path(__file__).parent / "stores"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def store(tmp_path: Path, name: str, repo: bool = False) -> Path:
    root = tmp_path / name
    shutil.copytree(STORES / name, root)
    if repo:
        git(root, "init", "-q", "-b", "main")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "store")
    return root


def entry(version: str = "1.0.0", **extra: Any) -> Dict[str, Any]:
    found: Dict[str, Any] = {
        "version": version,
        "url": f"models/m/{version}/model.json",
    }
    found.update(extra)
    return found


def catalog(*versions: Dict[str, Any], license: Optional[str] = "MIT") -> vs.Catalog:
    model: Dict[str, Any] = {"name": "m", "versions": list(versions)}
    if license:
        model["license"] = license
    return {"name": "s", "models": [model]}


# --- settings and parsing --------------------------------------------------------------------


def test_settings_from_env_defaults_and_lists() -> None:
    settings = vs.Settings.from_env(
        {"VS_ESTIMATORS": "a:b\n\n  c:d  \n", "VS_VERIFY": "false"}
    )
    assert settings.directory == Path(".")
    assert settings.estimators == ["a:b", "c:d"]
    assert settings.verify is False
    assert settings.mode == "check"
    assert settings.max_verification_rows == 100


@pytest.mark.parametrize(
    "env",
    [{"VS_MODE": "write"}, {"VS_VERIFY": "maybe"}, {"VS_WARN_SIZE_MB": "lots"}],
)
def test_settings_refuse_bad_values(env: Dict[str, str]) -> None:
    with pytest.raises(vs.ActionError):
        vs.Settings.from_env(env)


def test_parse_index_output() -> None:
    stderr = "note: a.json: no license\nproblem: b.json: refused\nnoise\n"
    assert vs.parse_index_output(1, stderr) == (
        ["b.json: refused"],
        ["a.json: no license"],
    )


def test_parse_index_output_keeps_an_error_without_problem_lines() -> None:
    problems, _ = vs.parse_index_output(2, "openmodels store index: bad store.toml\n")
    assert problems == ["openmodels store index: bad store.toml"]


# --- catalogs and limits ---------------------------------------------------------------------


def test_diff_catalogs() -> None:
    old = catalog(entry("1.0.0", size=1), entry("0.9.0", size=1))
    new = catalog(entry("1.1.0", size=1), entry("1.0.0", size=2))
    changes = [(c.kind, c.version) for c in vs.diff_catalogs(old, new)]
    assert changes == [("new", "1.1.0"), ("changed", "1.0.0"), ("removed", "0.9.0")]
    assert vs.diff_catalogs(new, new) == []
    assert [c.kind for c in vs.diff_catalogs(None, new)] == ["new", "new"]


def test_limits() -> None:
    settings = vs.Settings(Path("."), warn_size_mb=1, max_verification_rows=5)
    big = entry("1.0.0", size=2 * 1024 * 1024, verification={"rows": 6})
    huge = entry("2.0.0", size=vs.GITHUB_FILE_LIMIT + 1)
    asset = entry("3.0.0", size=vs.GITHUB_FILE_LIMIT + 1)
    asset["url"] = "https://github.com/o/r/releases/download/v3/model.json"
    new = catalog(big, huge, asset, license=None)
    problems, warnings = vs.check_limits(new, vs.diff_catalogs(None, new), settings)
    assert any("no license" in p for p in problems)
    assert any("m 1.0.0: 6 verification rows" in p for p in problems)
    assert any("m 2.0.0" in p and "100 MB" in p for p in problems)
    assert not any("3.0.0" in p for p in problems + warnings)
    assert warnings == [
        "m 1.0.0: 2.0 MB in the repository; large files are better published as "
        "release assets"
    ]


def test_limits_only_for_changed_versions_and_license_optional() -> None:
    settings = vs.Settings(Path("."), max_verification_rows=1, require_license=False)
    same = catalog(entry(verification={"rows": 9}), license=None)
    assert vs.check_limits(same, [], settings) == ([], [])


def test_base_sha() -> None:
    pr = {"pull_request": {"base": {"sha": "abc"}, "number": 3}}
    assert vs.base_sha("pull_request", pr) == "abc"
    assert vs.base_sha("push", {"before": "def"}) == "def"
    assert vs.base_sha("push", {"before": "0" * 40}) is None
    assert vs.base_sha("workflow_dispatch", {}) is None


# --- the check, against real stores -------------------------------------------------------


def test_good_store_passes(tmp_path: Path) -> None:
    root = store(tmp_path, "good")
    report = vs.check_store(vs.Settings(root))
    assert report.ok, report.problems
    assert report.built and report.up_to_date
    assert report.changes == []  # compared with the committed catalog


def test_changes_are_against_the_base_branch(tmp_path: Path) -> None:
    root = store(tmp_path, "good", repo=True)
    base = git(root, "rev-parse", "HEAD")
    toml = root / "store.toml"
    toml.write_text(
        toml.read_text("utf-8").replace("Replace it with your own.", "Changed."),
        "utf-8",
    )
    assert vs.check_store(vs.Settings(root)).ok is False  # out of date
    subprocess.run(vs.openmodels_command() + ["store", "index", str(root)], check=True)
    git(root, "commit", "-q", "-am", "describe")
    event = {"pull_request": {"base": {"sha": base}, "number": 1}}
    report = vs.check_store(vs.Settings(root), "pull_request", event)
    assert report.ok, report.problems
    # A description isn't part of a version entry: no version changed.
    assert report.changes == []


def test_new_store_lists_every_version_as_new(tmp_path: Path) -> None:
    root = store(tmp_path, "good", repo=True)
    (root / vs.CATALOG_FILE).unlink()
    git(root, "commit", "-q", "-am", "no catalog yet")
    base = git(root, "rev-parse", "HEAD")
    subprocess.run(vs.openmodels_command() + ["store", "index", str(root)], check=True)
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "catalog")
    event = {"pull_request": {"base": {"sha": base}, "number": 1}}
    report = vs.check_store(vs.Settings(root), "pull_request", event)
    assert report.ok, report.problems
    assert [(c.kind, c.model, c.version) for c in report.changes] == [
        ("new", "example-pls", "1.0.0")
    ]
    assert "example-pls 1.0.0" in report.inspect
    body = vs.render(report, vs.Settings(root))
    assert "Model store check passed" in body
    assert (
        "| example-pls | 1.0.0 | new | 101 features, 9000 ... 4000 | regression" in body
    )
    assert "passed (3 rows)" in body


def test_out_of_date_catalog_fails_and_is_restored(tmp_path: Path) -> None:
    root = store(tmp_path, "good")
    path = root / vs.CATALOG_FILE
    before = path.read_bytes()
    stale = json.loads(before)
    stale["description"] = "stale"
    path.write_text(json.dumps(stale, indent=2) + "\n", "utf-8")
    report = vs.check_store(vs.Settings(root))
    assert any("out of date" in p for p in report.problems)
    assert path.read_text("utf-8") != before.decode("utf-8")  # the stale file is back
    assert json.loads(path.read_text("utf-8"))["description"] == "stale"


def test_missing_catalog_fails_and_stays_missing(tmp_path: Path) -> None:
    root = store(tmp_path, "good")
    (root / vs.CATALOG_FILE).unlink()
    report = vs.check_store(vs.Settings(root))
    assert any("out of date" in p for p in report.problems)
    assert not (root / vs.CATALOG_FILE).exists()


def test_refused_function_fails_with_the_reason(tmp_path: Path) -> None:
    root = store(tmp_path, "refused")
    report = vs.check_store(vs.Settings(root))
    assert not report.ok
    assert any("os.system" in p for p in report.problems)
    body = vs.render(report, vs.Settings(root))
    assert "Model store check failed" in body
    assert "os.system" in body
    assert "Store **refused-store**: the catalog couldn't be built" in body
    commands = vs.workflow_commands(report, vs.Settings(root))
    assert any(c.startswith("::error file=") and "model.json" in c for c in commands)


def test_commit_mode_pushes_the_catalog(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    root = store(tmp_path, "good", repo=True)
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-q", "origin", "main")
    (root / vs.CATALOG_FILE).unlink()
    git(root, "commit", "-q", "-am", "drop the catalog")
    settings = vs.Settings(root, mode="commit")
    report = vs.check_store(settings, "push", {}, "refs/heads/main")
    assert report.ok, report.problems
    assert report.committed
    log = git(remote, "log", "-1", "--format=%s %an", "main")
    assert log == f"chore: update {vs.CATALOG_FILE} github-actions[bot]"


def test_commit_mode_on_a_pull_request_only_checks(tmp_path: Path) -> None:
    root = store(tmp_path, "good")
    (root / vs.CATALOG_FILE).unlink()
    report = vs.check_store(vs.Settings(root, mode="commit"), "pull_request", {})
    assert any("out of date" in p for p in report.problems)
    assert not report.committed


# --- GitHub ----------------------------------------------------------------------------------


class FakeGitHub:
    def __init__(self, comments: List[Dict[str, Any]]) -> None:
        self.comments = comments
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []

    def __call__(
        self, method: str, url: str, token: str, body: Optional[Dict[str, Any]] = None
    ) -> Any:
        assert token == "t"
        self.calls.append((method, url, body))
        return self.comments if method == "GET" else {}


def test_comment_updates_its_own_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = {"login": vs.BOT_LOGIN, "type": "Bot"}
    fake = FakeGitHub(
        [{"id": 1, "body": "hi"}, {"id": 2, "body": vs.MARKER + "\nold", "user": bot}]
    )
    monkeypatch.setattr(vs, "_request", fake)
    assert vs.post_comment("new", "t", "o/r", 7) == "updated"
    assert fake.calls[-1] == (
        "PATCH",
        "https://api.github.com/repos/o/r/issues/comments/2",
        {"body": "new"},
    )


def test_comment_is_created_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub([{"id": 1, "body": "hi"}])
    monkeypatch.setattr(vs, "_request", fake)
    assert vs.post_comment("new", "t", "o/r", 7) == "created"
    assert fake.calls[-1] == (
        "POST",
        "https://api.github.com/repos/o/r/issues/7/comments",
        {"body": "new"},
    )


def test_main_reports_and_fails_on_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = store(tmp_path, "refused")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 4}}), "utf-8")
    summary, output = tmp_path / "summary.md", tmp_path / "output.txt"
    posted: List[str] = []
    monkeypatch.setattr(vs, "post_comment", lambda body, *a: posted.append(body))
    env = {
        "VS_DIRECTORY": str(root),
        "VS_TOKEN": "t",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_OUTPUT": str(output),
        "PATH": os.environ["PATH"],
    }
    assert vs.main(env) == 1
    assert "os.system" in summary.read_text("utf-8")
    assert posted and posted[0] == summary.read_text("utf-8")
    assert "problems=" in output.read_text("utf-8")
    assert "Model store check failed" in capsys.readouterr().out


# --- review fixes ----------------------------------------------------------------------------


def with_fake_asset(root: Path) -> None:
    """Add a release asset to store.toml and a made-up entry for it to the catalog, as a
    contributor could commit without the asset ever existing."""
    url = "https://127.0.0.1:9/example-pls-2.0.0/model.json"
    toml = root / "store.toml"
    toml.write_text(
        toml.read_text("utf-8")
        + f'\n[[models.example-pls.assets]]\nversion = "2.0.0"\nurl = "{url}"\n',
        "utf-8",
    )
    path = root / vs.CATALOG_FILE
    data = json.loads(path.read_text("utf-8"))
    model = data["models"][0]
    fake = dict(model["versions"][0], version="2.0.0", url=url)
    model["versions"].insert(0, fake)
    model["tags"] = {"latest": "2.0.0"}
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf-8")


def test_release_assets_are_downloaded_not_taken_from_the_catalog(
    tmp_path: Path,
) -> None:
    root = store(tmp_path, "good")
    with_fake_asset(root)
    # Without --refresh-assets, `store index` trusts the committed entry.
    trusted = subprocess.run(
        vs.openmodels_command() + ["store", "index", "--check", str(root)]
    )
    assert trusted.returncode == 0
    assert "--refresh-assets" in vs.index_args(vs.Settings(root))
    report = vs.check_store(vs.Settings(root))
    assert not report.ok
    assert any("127.0.0.1" in p for p in report.problems), report.problems


def test_commit_mode_doesnt_commit_a_store_with_problems(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    root = store(tmp_path, "good", repo=True)
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-q", "origin", "main")
    toml = root / "store.toml"
    toml.write_text(toml.read_text("utf-8").replace('license = "CC0-1.0"', ""), "utf-8")
    git(root, "commit", "-q", "-am", "drop the license")
    head = git(root, "rev-parse", "HEAD")
    before = (root / vs.CATALOG_FILE).read_bytes()
    report = vs.check_store(
        vs.Settings(root, mode="commit"), "push", {}, "refs/heads/main"
    )
    assert any("no license" in p for p in report.problems)
    assert not report.committed
    assert git(root, "rev-parse", "HEAD") == head
    assert git(remote, "log", "-1", "--format=%s", "main") == "store"
    assert (root / vs.CATALOG_FILE).read_bytes() == before


def test_limits_apply_to_every_version_without_a_base(tmp_path: Path) -> None:
    root = store(tmp_path, "good", repo=True)
    settings = vs.Settings(root, max_verification_rows=1)
    # No event, or a base that can't be read: the unchanged model is still checked.
    for event_name, event in (
        ("workflow_dispatch", {}),
        ("pull_request", {"pull_request": {"base": {"sha": "f" * 40}}}),
    ):
        report = vs.check_store(settings, event_name, event)
        assert report.changes == []
        assert any("3 verification rows" in p for p in report.problems), event_name
    # With a base, only what changed is checked.
    head = git(root, "rev-parse", "HEAD")
    event = {"pull_request": {"base": {"sha": head}}}
    assert vs.check_store(settings, "pull_request", event).ok


def big_report(versions: int) -> vs.Report:
    report = vs.Report(built=True, output="x" * vs.OUTPUT_CHARS)
    report.catalog = catalog(*(entry(f"{i}.0.0") for i in range(versions)))
    report.changes = vs.diff_catalogs(None, report.catalog)
    report.inspect = {
        f"m {i}.0.0": "\n".join("y" * 80 for _ in range(vs.INSPECT_LINES))
        for i in range(versions)
    }
    return report


def test_comment_is_kept_under_githubs_size_limit() -> None:
    report = big_report(30)
    settings = vs.Settings(Path("."))
    full = vs.render(report, settings)
    assert len(full) > 65_536
    comment = vs.render(report, settings, vs.COMMENT_CHARS)
    assert len(comment) <= vs.COMMENT_CHARS
    assert "| m | 29.0.0 | new |" in comment
    assert "left out to fit GitHub's size limit" in comment
    assert vs.render(big_report(1), settings, vs.COMMENT_CHARS) == vs.render(
        big_report(1), settings
    )


def test_a_refused_comment_gets_its_own_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = store(tmp_path, "good")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 4}}), "utf-8")

    def refuse(*args: Any) -> str:
        raise urllib.error.HTTPError("u", 422, "Unprocessable", Message(), None)

    monkeypatch.setattr(vs, "post_comment", refuse)
    env = {
        "VS_DIRECTORY": str(root),
        "VS_TOKEN": "t",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event),
        "PATH": os.environ["PATH"],
    }
    assert vs.main(env) == 0
    out = capsys.readouterr().out
    assert "HTTP 422" in out and "size" in out
    assert "fork" not in out
    assert "fork" in vs.comment_failure(403)


def test_store_text_cant_mention_people_or_break_the_layout() -> None:
    report = vs.Report(
        problems=["models/@org-team: names are lowercase <b>bold</b> | cell"],
        inspect={"m 1.0.0": "before\n```\n# Heading\n````\nafter"},
        built=True,
    )
    report.catalog = catalog(entry())
    report.changes = vs.diff_catalogs(None, report.catalog)
    body = vs.render(report, vs.Settings(Path(".")))
    assert "@org-team" not in body
    assert "@\u200dorg-team" in body
    assert "<b>" not in body and "&lt;b&gt;" in body
    assert "\\| cell" in body
    assert "`````text\nbefore\n```\n# Heading\n````\nafter\n`````" in body


# --- final review fixes ----------------------------------------------------------------------


def test_log_output_cant_run_workflow_commands(
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = vs.Report(
        output="problem: x\n::error file=a::forged\n::stop-commands::x",
        inspect={"m 1.0.0": "::add-mask::secret"},
    )
    vs.print_log(report)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("::stop-commands::")
    token = lines[0][len("::stop-commands::") :]
    assert len(token) == 32 and lines[-1] == f"::{token}::"
    assert "::error file=a::forged" in lines[1:-1]
    assert "::add-mask::secret" in lines[1:-1]


def test_comment_ignores_a_pasted_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    impostor = {"id": 1, "body": vs.MARKER, "user": {"login": "someone"}}
    ours = {"id": 2, "body": vs.MARKER, "user": {"login": vs.BOT_LOGIN}}
    fake = FakeGitHub([impostor, ours])
    monkeypatch.setattr(vs, "_request", fake)
    assert vs.post_comment("new", "t", "o/r", 7) == "updated"
    assert fake.calls[-1][1].endswith("/issues/comments/2")
    fake = FakeGitHub([impostor])
    monkeypatch.setattr(vs, "_request", fake)
    assert vs.post_comment("new", "t", "o/r", 7) == "created"


def test_commit_mode_never_pushes_to_a_tag(tmp_path: Path) -> None:
    root = store(tmp_path, "good", repo=True)
    (root / vs.CATALOG_FILE).unlink()
    head = git(root, "rev-parse", "HEAD")
    report = vs.check_store(
        vs.Settings(root, mode="commit"), "push", {}, "refs/tags/v1.0.0"
    )
    assert any("out of date" in p for p in report.problems)
    assert not report.committed
    assert git(root, "rev-parse", "HEAD") == head
    assert not (root / vs.CATALOG_FILE).exists()


def test_a_malformed_committed_catalog_is_reported_not_crashed_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = store(tmp_path, "refused")
    bad_entry = {
        "version": "1.0.0",
        "signature": {"inputs": {"n_features": 2, "axis": {"first": "9000"}}},
        "verification": "many",
        "size": "big",
    }
    malformed = {
        "name": "refused-store",
        "models": [
            {"name": "bad-func", "versions": [bad_entry, "junk"]},
            {"name": "other", "versions": "none"},
            5,
        ],
    }
    (root / vs.CATALOG_FILE).write_text(json.dumps(malformed), "utf-8")
    report = vs.check_store(vs.Settings(root))
    assert not report.ok and not report.built
    # As if the base had none of it, so the table draws the malformed entry.
    report.changes = vs.diff_catalogs(None, report.catalog)
    body = vs.render(report, vs.Settings(root))
    assert "| bad-func | 1.0.0 | new | 2 features | - | - | no rows |" in body
    summary = tmp_path / "summary.md"
    monkeypatch.setattr(vs, "check_store", lambda *a: report)
    env = {"VS_DIRECTORY": str(root), "GITHUB_STEP_SUMMARY": str(summary)}
    assert vs.main(env) == 1
    assert "os.system" in summary.read_text("utf-8")


def test_job_summary_is_kept_under_githubs_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = big_report(300)
    assert len(vs.render(report, vs.Settings(Path(".")))) > vs.SUMMARY_CHARS
    monkeypatch.setattr(vs, "check_store", lambda *a: report)
    posted: List[str] = []
    monkeypatch.setattr(vs, "post_comment", lambda body, *a: posted.append(body))
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 4}}), "utf-8")
    summary = tmp_path / "summary.md"
    env = {
        "VS_TOKEN": "t",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    vs.main(env)
    text = summary.read_text("utf-8")
    assert len(text) <= vs.SUMMARY_CHARS
    assert "they are in the job log" in text
    # The summary was cut too, so the comment can't send readers there.
    assert "they are in the job log" in posted[0]
    assert len(posted[0]) <= vs.COMMENT_CHARS


def test_docs_say_commit_mode_pushes_with_checkouts_credentials() -> None:
    root = Path(__file__).parent.parent
    action = (root / "action.yml").read_text("utf-8")
    readme = (root / "README.md").read_text("utf-8")
    assert "pushes with the credentials actions/checkout set up" in action
    assert "pushed with the credentials `actions/checkout` set up" in readme
    assert "private release assets and `mode: commit`" not in readme
    # And the code agrees: the push has no token of its own.
    assert "VS_TOKEN" not in vs.commit_catalog.__code__.co_names
