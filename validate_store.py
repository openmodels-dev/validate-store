"""Check an openmodels model store: the script the validate-store action runs.

It runs `openmodels store index` on the store, compares the catalog it builds with the
committed one and with the base branch's, applies the action's limits, and reports in the
job summary, as annotations and, on a pull request, as one comment it keeps up to date.

Only the standard library is used: the action installs openmodels-hub, which brings the
`openmodels` command this script calls.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CATALOG_FILE = "openmodels-store.json"
MARKER = "<!-- openmodels-validate-store -->"
GITHUB_FILE_LIMIT = 100 * 1024 * 1024  # GitHub refuses files over 100 MB
INSPECT_LINES = 60
OUTPUT_CHARS = 20_000
COMMENT_CHARS = 60_000  # GitHub refuses comments over 65,536 characters
SUMMARY_CHARS = 1_000_000  # and step summaries over 1 MiB
BOT_LOGIN = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

Catalog = Dict[str, Any]


class ActionError(Exception):
    """A setting or environment the action can't work with."""


def _flag(value: Optional[str], default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    text = value.strip().lower()
    if text in ("true", "yes", "1", "on"):
        return True
    if text in ("false", "no", "0", "off"):
        return False
    raise ActionError(f"expected true or false, got {value!r}")


def _number(value: Optional[str], default: float, name: str) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        number = float(value)
    except ValueError:
        raise ActionError(f"{name}: expected a number, got {value!r}") from None
    if number < 0:
        raise ActionError(f"{name}: must not be negative")
    return number


@dataclass
class Settings:
    directory: Path
    verify: bool = True
    estimators: List[str] = field(default_factory=list)
    mode: str = "check"
    comment: bool = True
    token: str = ""
    warn_size_mb: float = 50.0
    max_verification_rows: int = 100
    require_license: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        mode = (env.get("VS_MODE") or "check").strip()
        if mode not in ("check", "commit"):
            raise ActionError(f"mode: expected check or commit, got {mode!r}")
        estimators = [
            line.strip()
            for line in (env.get("VS_ESTIMATORS") or "").splitlines()
            if line.strip()
        ]
        return cls(
            directory=Path(env.get("VS_DIRECTORY") or "."),
            verify=_flag(env.get("VS_VERIFY"), True),
            estimators=estimators,
            mode=mode,
            comment=_flag(env.get("VS_COMMENT"), True),
            token=env.get("VS_TOKEN") or "",
            warn_size_mb=_number(env.get("VS_WARN_SIZE_MB"), 50.0, "warn-size-mb"),
            max_verification_rows=int(
                _number(
                    env.get("VS_MAX_VERIFICATION_ROWS"), 100, "max-verification-rows"
                )
            ),
            require_license=_flag(env.get("VS_REQUIRE_LICENSE"), True),
        )


@dataclass
class Change:
    kind: str  # new, changed or removed
    model: str
    version: str
    entry: Optional[Dict[str, Any]]  # the new entry; the old one for "removed"


@dataclass
class Report:
    problems: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    catalog: Optional[Catalog] = None
    built: bool = False
    up_to_date: Optional[bool] = None
    changes: List[Change] = field(default_factory=list)
    inspect: Dict[str, str] = field(default_factory=dict)
    output: str = ""
    committed: bool = False

    @property
    def ok(self) -> bool:
        return not self.problems


# --- running openmodels ----------------------------------------------------------------------


def openmodels_command() -> List[str]:
    found = shutil.which("openmodels")
    return [found] if found else [sys.executable, "-m", "openmodels"]


def _run(
    args: Sequence[str],
    cwd: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[int, str, str]:
    done = subprocess.run(
        list(args),
        cwd=cwd,
        env={**os.environ, **env} if env else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.returncode, done.stdout, done.stderr


def index_args(settings: Settings) -> List[str]:
    # --refresh-assets: otherwise `store index` reuses an asset's entry from the
    # committed catalog while its URL is unchanged, and the asset is never checked.
    args = openmodels_command() + [
        "store",
        "index",
        str(settings.directory),
        "--refresh-assets",
    ]
    if settings.verify:
        args.append("--verify")
    for spec in settings.estimators:
        args += ["--estimators", spec]
    return args


def parse_index_output(code: int, stderr: str) -> Tuple[List[str], List[str]]:
    """Problems and notes from `store index`'s stderr ("problem: ..." / "note: ...")."""
    problems: List[str] = []
    notes: List[str] = []
    other: List[str] = []
    for line in stderr.splitlines():
        if line.startswith("problem: "):
            problems.append(line[len("problem: ") :])
        elif line.startswith("note: "):
            notes.append(line[len("note: ") :])
        elif line.strip():
            other.append(line.strip())
    if code != 0 and not problems:
        # A settings error or a crash: the message is all there is.
        problems.append(
            " ".join(other) or f"`openmodels store index` failed (exit {code})"
        )
    return problems, notes


# --- catalogs ------------------------------------------------------------------------------


def _entries(catalog: Optional[Catalog]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    found: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for model in (catalog or {}).get("models", []) or []:
        for entry in model.get("versions", []) or []:
            found[(str(model.get("name")), str(entry.get("version")))] = entry
    return found


def diff_catalogs(old: Optional[Catalog], new: Optional[Catalog]) -> List[Change]:
    """Versions added, changed or removed between two catalogs, in the new one's order."""
    before, after = _entries(old), _entries(new)
    changes = [
        Change("new" if key not in before else "changed", key[0], key[1], entry)
        for key, entry in after.items()
        if before.get(key) != entry
    ]
    changes += [
        Change("removed", key[0], key[1], entry)
        for key, entry in before.items()
        if key not in after
    ]
    return changes


def is_asset(entry: Mapping[str, Any]) -> bool:
    return str(entry.get("url", "")).startswith(("https://", "http://"))


def check_limits(
    catalog: Optional[Catalog], changes: Sequence[Change], settings: Settings
) -> Tuple[List[str], List[str]]:
    """Problems and warnings from the action's own rules, for the versions in `changes`."""
    problems: List[str] = []
    warnings: List[str] = []
    if catalog is None:
        return problems, warnings
    if settings.require_license:
        for model in catalog.get("models", []) or []:
            if not model.get("license"):
                name = model.get("name")
                problems.append(
                    f"model {name} has no license: add `license` to [models.{name}] "
                    "in store.toml"
                )
    warn_bytes = settings.warn_size_mb * 1024 * 1024
    for change in changes:
        entry = change.entry or {}
        if change.kind == "removed":
            continue
        where = f"{change.model} {change.version}"
        size = entry.get("size")
        if isinstance(size, int) and not is_asset(entry):
            if size > GITHUB_FILE_LIMIT:
                problems.append(
                    f"{where}: {_size(size)} is over GitHub's 100 MB file limit; "
                    "publish it as a release asset"
                )
            elif size > warn_bytes:
                warnings.append(
                    f"{where}: {_size(size)} in the repository; large files are better "
                    "published as release assets"
                )
        rows = _dict(entry.get("verification")).get("rows")
        if isinstance(rows, int) and rows > settings.max_verification_rows:
            problems.append(
                f"{where}: {rows} verification rows, more than the "
                f"{settings.max_verification_rows} allowed (max-verification-rows)"
            )
    return problems, warnings


def _size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB"):
        if value < 1024 or unit == "MB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} MB"  # pragma: no cover


# --- git -----------------------------------------------------------------------------------


def _git(
    args: Sequence[str], cwd: Path, env: Optional[Mapping[str, str]] = None
) -> Tuple[int, str]:
    code, out, err = _run(["git"] + list(args), cwd=cwd, env=env)
    return code, out if code == 0 else err


def base_sha(event_name: str, event: Mapping[str, Any]) -> Optional[str]:
    """The commit to compare with: the pull request's base, or the push's previous head."""
    if event_name.startswith("pull_request"):
        sha = ((event.get("pull_request") or {}).get("base") or {}).get("sha")
        return str(sha) if sha else None
    if event_name == "push":
        sha = event.get("before")
        if sha and set(str(sha)) != {"0"}:
            return str(sha)
    return None


def base_catalog(directory: Path, sha: str) -> Tuple[Optional[Catalog], Optional[str]]:
    """The catalog at a commit, and a note when it can't be read."""
    code, top = _git(["rev-parse", "--show-toplevel"], directory)
    if code != 0:
        return (
            None,
            "not a git checkout; changes are shown against the committed catalog",
        )
    root = Path(top.strip())
    path = (directory.resolve() / CATALOG_FILE).relative_to(root.resolve()).as_posix()
    unreadable = (
        None,
        f"couldn't read {path} at {sha[:12]}; changes are shown against the committed "
        "catalog, and the limits are applied to every version",
    )
    commit = ["cat-file", "-e", f"{sha}^{{commit}}"]
    if _git(commit, root)[0] != 0:
        _git(["fetch", "--quiet", "--depth=1", "origin", sha], root)
        if _git(commit, root)[0] != 0:
            return unreadable  # git show would say the file "does not exist" too
    code, text = _git(["show", f"{sha}:{path}"], root)
    if code != 0:
        if "does not exist" in text or "exists on disk, but not in" in text:
            return {"models": []}, None  # a new store: everything is new
        return unreadable
    try:
        loaded = well_formed(json.loads(text))
    except ValueError:
        loaded = None
    return (loaded, None) if loaded is not None else unreadable


def commit_catalog(directory: Path, ref: str) -> Optional[str]:
    """Commit and push the regenerated catalog; an error message, or None."""
    bot = {"name": "github-actions[bot]", "email": BOT_EMAIL}
    identity = {
        f"GIT_{who}_{key.upper()}": value
        for who in ("AUTHOR", "COMMITTER")
        for key, value in bot.items()
    }
    steps = [
        ["add", "--", CATALOG_FILE],
        ["commit", "--quiet", "-m", f"chore: update {CATALOG_FILE}"],
        ["push", "--quiet", "origin", f"HEAD:{ref}"],
    ]
    for step in steps:
        code, text = _git(step, directory, identity)
        if code != 0:
            return f"git {step[0]} failed: {text.strip()}"
    return None


# --- the check -----------------------------------------------------------------------------


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _load(data: Optional[bytes]) -> Optional[Catalog]:
    if data is None:
        return None
    try:
        return well_formed(json.loads(data))
    except ValueError:
        return None


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def well_formed(loaded: Any) -> Optional[Catalog]:
    """The catalog with only the parts shaped as the format says: a committed catalog
    is whatever the pull request put there, and may not be valid."""
    if not isinstance(loaded, dict):
        return None
    models = []
    for model in loaded.get("models") or []:
        if not isinstance(model, dict):
            continue
        versions = model.get("versions")
        versions = versions if isinstance(versions, list) else []
        models.append(
            dict(model, versions=[v for v in versions if isinstance(v, dict)])
        )
    return dict(loaded, models=models)


def inspect_changes(settings: Settings, changes: Sequence[Change]) -> Dict[str, str]:
    """`openmodels inspect` output for each new or changed file in the repository."""
    found: Dict[str, str] = {}
    for change in changes:
        entry = change.entry or {}
        if change.kind == "removed" or is_asset(entry):
            continue
        path = settings.directory / str(entry.get("url", ""))
        if not path.is_file():
            continue
        args = openmodels_command() + ["inspect", str(path)]
        for spec in settings.estimators:
            args += ["--estimators", spec]
        _, out, err = _run(args)
        lines = (out + err).strip().splitlines()
        if len(lines) > INSPECT_LINES:
            lines = lines[:INSPECT_LINES] + ["..."]
        found[f"{change.model} {change.version}"] = "\n".join(lines)
    return found


def check_store(
    settings: Settings,
    event_name: str = "",
    event: Optional[Mapping[str, Any]] = None,
    ref: str = "",
) -> Report:
    """Run `store index`, compare catalogs and apply the limits."""
    report = Report()
    directory = settings.directory
    if not directory.is_dir():
        report.problems.append(f"{directory}: no such folder")
        return report
    catalog_path = directory / CATALOG_FILE
    committed_bytes = _read(catalog_path)
    committed = _load(committed_bytes)

    code, out, err = _run(index_args(settings))
    report.output = (out + err).strip()
    problems, notes = parse_index_output(code, err)
    report.problems += problems
    report.notes += notes
    built_bytes = _read(catalog_path) if code == 0 else None
    report.built = built_bytes is not None
    report.catalog = _load(built_bytes) if report.built else committed
    if report.built:
        report.up_to_date = built_bytes == committed_bytes

    sha = base_sha(event_name, event or {})
    base: Optional[Catalog] = None
    if sha:
        base, note = base_catalog(directory, sha)
        if note:
            report.notes.append(note)
    report.changes = diff_catalogs(committed if base is None else base, report.catalog)

    # Without a base to compare with, every version gets the limits, not only the
    # changed ones: otherwise a run with no base would check nothing.
    checked = (
        report.changes if base is not None else diff_catalogs(None, report.catalog)
    )
    limits, warnings = check_limits(report.catalog, checked, settings)
    report.problems += limits
    report.warnings += warnings

    if report.up_to_date is False:
        commit = (
            settings.mode == "commit"
            and event_name == "push"
            and ref.startswith("refs/heads/")
        )
        if commit and report.ok:
            error = commit_catalog(directory, ref)
            if error:
                report.problems.append(f"couldn't commit {CATALOG_FILE}: {error}")
            else:
                report.committed = True
        else:
            if not commit:
                report.problems.append(
                    f"{CATALOG_FILE} is out of date: run `openmodels store index` and "
                    "commit it"
                )
            _restore(catalog_path, committed_bytes)

    report.inspect = inspect_changes(settings, report.changes)
    return report


def _restore(path: Path, data: Optional[bytes]) -> None:
    if data is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(data)


# --- reporting -----------------------------------------------------------------------------


def _cell(text: Any) -> str:
    """Text from the store, made inert in Markdown: no tables broken, no HTML, no
    @mentions (a zero-width joiner after each @)."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "\\|")
        .replace("@", "@\u200d")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _fenced(text: str) -> List[str]:
    """A code block that the text can't close: a fence longer than its longest run of
    backticks."""
    longest = run = 0
    for char in text:
        run = run + 1 if char == "`" else 0
        longest = max(longest, run)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}text", text, fence]


def _inputs(entry: Mapping[str, Any]) -> str:
    inputs = _dict(_dict(entry.get("signature")).get("inputs"))
    n = inputs.get("n_features")
    text = f"{n} features" if n is not None else "-"
    axis = _dict(inputs.get("axis"))
    first, last = axis.get("first"), axis.get("last")
    numbers = all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in (first, last)
    )
    if numbers:
        text += f", {first:g} ... {last:g}"
    return text


def _verification(entry: Mapping[str, Any], report: Report, settings: Settings) -> str:
    rows = _dict(entry.get("verification")).get("rows")
    if not rows:
        return "no rows"
    url = str(entry.get("url", ""))
    if any(url in p and "verification" in p for p in report.problems):
        return f"failed ({rows} rows)"
    if settings.verify and report.built:
        return f"passed ({rows} rows)"
    return f"not run ({rows} rows)"


def store_name(directory: Path) -> str:
    """The store's name from store.toml, or its folder when that can't be read."""
    try:
        with open(directory / "store.toml", "rb") as f:
            name = tomllib.load(f).get("name")
    except (OSError, tomllib.TOMLDecodeError):
        name = None
    return str(name) if name else str(directory)


def render(
    report: Report,
    settings: Settings,
    limit: Optional[int] = None,
    elsewhere: str = "the job log",
) -> str:
    """The pull request comment and job summary, in Markdown.

    With `limit`, the text is kept under that many characters: the inspect reports go
    first, then the index output, then the end of the text; a line says they are in
    `elsewhere`.
    """
    body = _render(report, settings, inspect=True, output=True)
    if limit is None or len(body) <= limit:
        return body
    left_out = (
        "\n_Some details were left out to fit GitHub's size limit: they are in "
        f"{elsewhere}._\n"
    )
    for inspect, output in ((False, True), (False, False)):
        body = _render(report, settings, inspect=inspect, output=output) + left_out
        if len(body) <= limit:
            return body
    return body[: limit - len(left_out)] + left_out


def _render(report: Report, settings: Settings, inspect: bool, output: bool) -> str:
    lines = [MARKER]
    catalog = report.catalog or {}
    name = catalog.get("name") or store_name(settings.directory)
    models = catalog.get("models", []) or []
    versions = sum(len(m.get("versions", []) or []) for m in models)
    status = "passed" if report.ok else "failed"
    icon = ":white_check_mark:" if report.ok else ":x:"
    lines.append(f"## {icon} Model store check {status}")
    lines.append("")
    if report.built:
        line = f"Store **{_cell(name)}**: {len(models)} models, {versions} versions."
        if report.committed:
            line += f" {CATALOG_FILE} was regenerated and committed."
    else:
        line = (
            f"Store **{_cell(name)}**: the catalog couldn't be built; see the problems "
            "below."
        )
    lines.append(line)
    for title, items in (("Problems", report.problems), ("Warnings", report.warnings)):
        if items:
            lines += ["", f"### {title}", ""]
            lines += [f"- {_cell(item)}" for item in items]
    lines += ["", "### Changed models", ""]
    if not report.changes:
        lines.append("No model versions changed.")
    else:
        lines.append(
            "| Model | Version | Change | Inputs | Task | Size | Verification |"
        )
        lines.append("|---|---|---|---|---|---|---|")
        for change in report.changes:
            entry = change.entry or {}
            if change.kind == "removed":
                lines.append(
                    f"| {_cell(change.model)} | {_cell(change.version)} | removed "
                    "| | | | |"
                )
                continue
            outputs = _dict(_dict(entry.get("signature")).get("outputs"))
            size = entry.get("size")
            where = " (release asset)" if is_asset(entry) else ""
            lines.append(
                f"| {_cell(change.model)} | {_cell(change.version)} | {change.kind}{where} "
                f"| {_cell(_inputs(entry))} | {_cell(outputs.get('task', '-'))} "
                f"| {_size(size) if isinstance(size, int) else '-'} "
                f"| {_verification(entry, report, settings)} |"
            )
    for key, text in report.inspect.items() if inspect else ():
        lines += [
            "",
            f"<details><summary><code>openmodels inspect</code>: {_cell(key)}</summary>",
            "",
            *_fenced(text),
            "",
            "</details>",
        ]
    if report.notes:
        lines += ["", "### Notes", ""]
        lines += [f"- {_cell(note)}" for note in report.notes]
    if report.output and output:
        lines += [
            "",
            "<details><summary><code>openmodels store index</code> output</summary>",
            "",
            *_fenced(report.output[-OUTPUT_CHARS:]),
            "",
            "</details>",
        ]
    return "\n".join(lines) + "\n"


def _escape(text: str, prop: bool = False) -> str:
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


def workflow_commands(report: Report, settings: Settings) -> List[str]:
    """Workflow commands that mark problems and warnings on the files they name."""
    commands: List[str] = []
    for level, items in (("error", report.problems), ("warning", report.warnings)):
        for item in items:
            head, sep, rest = item.partition(": ")
            path = settings.directory / head
            if sep and not head.startswith("http") and path.is_file():
                file = _escape(path.as_posix(), prop=True)
                commands.append(f"::{level} file={file}::{_escape(rest)}")
            else:
                commands.append(f"::{level}::{_escape(item)}")
    return commands


# --- GitHub --------------------------------------------------------------------------------


def _request(
    method: str, url: str, token: str, body: Optional[Dict[str, Any]] = None
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=30) as response:
        text = response.read().decode("utf-8")
    return json.loads(text) if text else None


def post_comment(
    body: str,
    token: str,
    repository: str,
    number: int,
    api: str = "https://api.github.com",
) -> str:
    """Create the action's comment on a pull request, or update the one it made before.

    Only a comment by the workflow's bot counts: anyone can paste the marker.
    """
    base = f"{api.rstrip('/')}/repos/{repository}/issues"
    for page in range(1, 11):
        comments = _request(
            "GET", f"{base}/{number}/comments?per_page=100&page={page}", token
        )
        for comment in comments or []:
            author = _dict(comment.get("user")).get("login")
            if author == BOT_LOGIN and MARKER in (comment.get("body") or ""):
                _request(
                    "PATCH", f"{base}/comments/{comment['id']}", token, {"body": body}
                )
                return "updated"
        if not comments or len(comments) < 100:
            break
    _request("POST", f"{base}/{number}/comments", token, {"body": body})
    return "created"


def comment_failure(status: int) -> str:
    """Why GitHub refused the comment, from the HTTP status."""
    if status in (401, 403, 404):
        return (
            f"couldn't comment on the pull request (HTTP {status}): the token can't "
            "write comments. A pull request from a fork gets a read-only token; "
            "otherwise give the job `pull-requests: write`. The summary is in the job "
            "summary."
        )
    if status == 422:
        return (
            "GitHub refused the comment (HTTP 422), probably for its size; the summary "
            "is in the job summary."
        )
    return (
        f"couldn't comment on the pull request (HTTP {status}); the summary is in the "
        "job summary."
    )


def _write(path: Optional[str], text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


def print_log(report: Report) -> None:
    """The index output and inspect reports, in the job log with workflow commands off:
    they hold text from the store, and a line in them starting with `::` must not run.
    """
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}")
    print(report.output)
    for key, text in report.inspect.items():
        print(f"\n--- openmodels inspect: {key}\n{text}")
    print(f"::{token}::")


def main(env: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if env is None else env
    try:
        settings = Settings.from_env(env)
    except ActionError as e:
        print(f"::error::{_escape(str(e))}")
        return 1
    event_name = env.get("GITHUB_EVENT_NAME", "")
    event: Dict[str, Any] = {}
    if env.get("GITHUB_EVENT_PATH"):
        try:
            event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text("utf-8"))
        except (OSError, ValueError):
            event = {}
    ref = env.get("GITHUB_REF", "")

    report = check_store(settings, event_name, event, ref)
    summary = render(report, settings, SUMMARY_CHARS, "the job log")
    whole = summary == render(report, settings)
    print_log(report)
    for command in workflow_commands(report, settings):
        print(command)
    _write(env.get("GITHUB_STEP_SUMMARY"), summary)
    _write(
        env.get("GITHUB_OUTPUT"),
        f"problems={len(report.problems)}\n"
        f"warnings={len(report.warnings)}\n"
        f"changed={sum(1 for c in report.changes if c.kind != 'removed')}\n",
    )

    number = (event.get("pull_request") or {}).get("number")
    if settings.comment and event_name.startswith("pull_request") and number:
        if not settings.token:
            print("::warning::no token; the summary is in the job summary only")
        else:
            try:
                post_comment(
                    render(
                        report,
                        settings,
                        COMMENT_CHARS,
                        "the job summary" if whole else "the job log",
                    ),
                    settings.token,
                    env.get("GITHUB_REPOSITORY", ""),
                    int(number),
                    env.get("GITHUB_API_URL", "https://api.github.com"),
                )
            except urllib.error.HTTPError as e:
                print(f"::warning::{_escape(comment_failure(e.code))}")
            except (urllib.error.URLError, OSError, ValueError) as e:
                print(
                    "::warning::couldn't comment on the pull request "
                    f"({_escape(str(e))}); the summary is in the job summary."
                )
    status = "passed" if report.ok else f"failed: {len(report.problems)} problem(s)"
    print(f"Model store check {status}.")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
