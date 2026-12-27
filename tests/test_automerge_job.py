"""Runs the shell steps of the `disarm` and `automerge` jobs as ci.yml has them
(docs/decisions/002-dependabot-security-updates-merge-themselves.md).

Against a throwaway repository and a `gh` stand-in that only remembers whether auto-merge is
armed. It cannot see GitHub: that the token may arm and disarm, that a moved head is refused and
what dependabot/fetch-metadata puts out show only on a real Dependabot pull request. The jobs'
`if:` is evaluated here as Python, not by GitHub.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github/workflows/ci.yml").read_text()
HOLD = json.loads((ROOT / ".agent-config.json").read_text()).get("automerge_hold", [])
REAL_LOCK = tomllib.loads((ROOT / "poetry.lock").read_text())
REAL_PYPROJECT = (ROOT / "pyproject.toml").read_text()

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "jq", "git", "python3")) and not os.environ.get("CI"),
    reason="needs bash, jq, git and python3",
)


def job(name: str) -> str:
    found = re.search(rf"^  {name}:\n((?:    .*\n|[ \t]*\n)+)", WORKFLOW, re.M)
    assert found, f"no job {name}"
    return found[1]


def script(name: str) -> str:
    found = re.search(r"^ {8}run: \|\n((?: {10}.*\n|[ \t]*\n)+)", job(name), re.M)
    assert found, f"no run block in {name}"
    return re.sub(r"^ {10}", "", found[1], flags=re.M)


GH_STUB = """#!/usr/bin/env bash
echo "$*" >> "$STUB/calls"
[ -e "$STUB/broken" ] && [ "$2" = view ] && exit 1
case "$*" in
  "pr view "*) cat "$STUB/armed" ;;
  "api "*"/contents/.agent-config.json?ref=main") cat "$STUB/config" ;;
  "pr merge --disable-auto "*) [ -e "$STUB/stuck" ] || echo false > "$STUB/armed" ;;
  "pr merge --auto "*) echo true > "$STUB/armed" ;;
  *) exit 2 ;;
esac
"""


def entry(name, version="1.2.3", deps=None, **extra):
    return {
        "name": name,
        "version": version,
        "optional": False,
        "python-versions": ">=3.8",
        "groups": ["main"],
        "files": [{"file": f"{name}-{version}-py3-none-any.whl", "hash": "sha256:" + "0" * 64}],
        "dependencies": deps or {},
        **extra,
    }


PYPROJECT = """
[project]
dependencies = [
    "web[fast] (>=1,<2)",
    "meta (>=1,<2)",
    "plain (>=1,<2)",
]
[tool.poetry.group.dev.dependencies]
runner = "^1.0"
[tool.poetry.group.bench.dependencies]
benched = "^1.0"
"""

BASE = {
    "package": [
        entry(
            "web",
            deps={
                "core": ">=1",
                "speedup": {"version": "*", "optional": True, "markers": 'extra == "fast"'},
                "unasked": {"version": "*", "optional": True, "markers": 'extra == "slow"'},
                "win-only": {"version": "*", "markers": 'sys_platform == "win32"'},
                "bare-optional": {"version": "*", "optional": True},
                "odd-cond": {"version": "*", "markers": 'platform_release >= "6"'},
                "Under_Score": [
                    {"version": "*", "markers": 'sys_platform == "win32"'},
                    {"version": "*", "markers": 'python_version >= "3.10"'},
                ],
            },
        ),
        entry("core"),
        entry("speedup"),
        entry("unasked"),
        entry("win-only"),
        entry("bare-optional"),
        entry("odd-cond"),
        entry("under-score"),
        # A metapackage that asks an extra of what it lists, as fastmcp does of fastmcp-slim.
        entry("meta", deps={"slim": {"version": "*", "extras": ["mail"]}}),
        entry(
            "slim",
            deps={"mailer": {"version": "*", "optional": True, "markers": 'extra == "mail"'}},
        ),
        entry("mailer", deps={"dns": "*"}),
        entry("dns"),
        entry("plain", deps={"core": "*"}),
        entry("runner", groups=["dev"]),
        entry("benched", groups=["bench"]),
        entry("marked", markers='sys_platform == "win32"'),
    ],
    "metadata": {"lock-version": "2.1", "python-versions": ">=3.12", "content-hash": "abc"},
}


def toml(value) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(toml(v) for v in value) + "]"
    return json.dumps(value)


def lock_text(lock: dict) -> str:
    out = []
    for package in lock["package"]:
        out.append("[[package]]")
        out += [f"{json.dumps(k)} = {toml(v)}" for k, v in package.items()]
    out += [
        f"[{k}]" + "".join(f"\n{json.dumps(a)} = {toml(b)}" for a, b in v.items())
        for k, v in lock.items()
        if k != "package"
    ]
    return "\n".join(out) + "\n"


def next_version(version: str, part: int = -1, step: int = 1) -> str:
    parts = version.split(".")
    parts[part] = str(int(parts[part]) + step)
    return ".".join(parts)


def bump(name: str, lock: dict = BASE, part: int = -1, step: int = 1, **extra) -> dict:
    new = copy.deepcopy(lock)
    found = [p for p in new["package"] if p["name"] == name]
    assert found, name
    package = found[0]
    old = package["version"]
    package["version"] = next_version(old, part, step)
    package["files"] = [
        {**f, "file": f["file"].replace(old, package["version"])} for f in package["files"]
    ]
    package.update(extra)
    return new


def without(name: str) -> dict:
    return {**BASE, "package": [p for p in BASE["package"] if p["name"] != name]}


class Job:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.repo = tmp / "repo"
        for d in ("bin", "repo", "tmp"):
            (tmp / d).mkdir()
        (tmp / "bin/gh").write_text(GH_STUB)
        (tmp / "bin/gh").chmod(0o755)
        (tmp / "armed").write_text("false\n")

    def env(self, **extra) -> dict:
        return {
            "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp / "tmp"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "STUB": str(self.tmp),
            "REPO": "owner/app",
            "DEFAULT_BRANCH": "main",
            "PR_URL": "https://example.invalid/pull/1",
            **extra,
        }

    def git(self, *args: str) -> str:
        return subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=self.repo,
            env=self.env(),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def pull_request(
        self, head, config=..., base=BASE, pyproject=PYPROJECT, also: dict | None = None
    ) -> str:
        """A merge commit of a head onto main, as actions/checkout leaves a pull request."""
        config = {"automerge_hold": ["held"]} if config is ... else config
        self.git("init", "-q", "-b", "main")
        (self.repo / "poetry.lock").write_text(lock_text(base))
        (self.repo / "pyproject.toml").write_text(pyproject)
        (self.repo / ".github/scripts").mkdir(parents=True)
        shutil.copy(ROOT / ".github/scripts/automerge_judge.py", self.repo / ".github/scripts")
        # What the default branch serves now, which the job asks the API for.
        if config is not None:
            text = config if isinstance(config, str) else json.dumps(config)
            (self.tmp / "config").write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "pr")
        (self.repo / "poetry.lock").write_text(head if isinstance(head, str) else lock_text(head))
        for name, content in (also or {}).items():
            (self.repo / name).write_text(content)
        self.git("add", ".")
        self.git("commit", "-qm", "bump", "--allow-empty")
        sha = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "pr", "-m", "merge")
        return sha

    def run(self, name: str, **extra):
        return subprocess.run(  # noqa: S603
            ["bash", "-e", "-c", script(name)],  # noqa: S607
            cwd=self.repo,
            env=self.env(**extra),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def judge(self, sha: str, **overrides):
        event = {
            "ECOSYSTEM": "pip",
            "UPDATE_TYPE": "version-update:semver-patch",
            "NAMES": "core",
            "DIRECTORY": "/",
            "HEAD_SHA": sha,
        }
        return self.run("automerge", **{**event, **overrides})

    def push(self, head, overrides: dict | None = None, **pr):
        """Both jobs, in the order `needs:` gives them."""
        sha = self.pull_request(head, **pr)
        assert self.run("disarm").returncode == 0
        return self.judge(sha, **(overrides or {}))

    @property
    def armed(self) -> str:
        return (self.tmp / "armed").read_text().strip()

    @property
    def calls(self) -> str:
        path = self.tmp / "calls"
        return path.read_text() if path.exists() else ""


@pytest.fixture
def ci(tmp_path):
    return Job(tmp_path)


def test_arms_a_patch_bump_pinned_to_the_head_it_judged(ci):
    result = ci.push(bump("core"))
    assert result.returncode == 0, result.stderr
    assert "armed: merges" in result.stdout, result.stdout
    assert ci.armed == "true"
    head = ci.git("rev-parse", "pr")
    assert f"pr merge --auto --merge --match-head-commit {head} " in ci.calls


@pytest.mark.parametrize(
    "name",
    ["core", "speedup", "under-score", "slim", "mailer", "dns", "runner", "plain"],
)
def test_arms_what_the_tests_install_without_a_held_package(ci, name):
    result = ci.push(bump(name), {"NAMES": name})
    assert "armed: merges" in result.stdout, result.stdout + result.stderr


def rewritten(lock: dict) -> dict:
    """The same packages as a newer Poetry writes them: other notation, nothing else moved."""
    new = copy.deepcopy(lock)
    for package in new["package"]:
        if package["name"] == "web":
            package["dependencies"]["core"] = ">=1,!=1.1"
        if package["name"] == "plain":
            del package["markers"]
    return new


def with_marker(lock: dict, name: str, marker: str) -> dict:
    new = copy.deepcopy(lock)
    next(p for p in new["package"] if p["name"] == name)["markers"] = marker
    return new


def test_a_rewritten_entry_of_a_held_package_does_not_hold_the_update(ci):
    base = with_marker(BASE, "plain", 'sys_platform == "linux"')
    head = rewritten(bump("runner", base))
    result = ci.push(head, {"NAMES": "runner"}, base=base, config={"automerge_hold": ["web"]})
    assert "armed: merges" in result.stdout, result.stdout + result.stderr


def test_arms_a_moved_entry_that_only_lost_its_marker(ci):
    base = bump("core", markers='sys_platform == "linux"', step=0)
    result = ci.push(bump("core"), base=base)
    assert "armed: merges" in result.stdout, result.stdout + result.stderr


def with_extra_asked() -> dict:
    lock = bump("core")
    next(p for p in lock["package"] if p["name"] == "web")["dependencies"]["unasked"] = "*"
    return lock


def without_marker(name: str, lock: dict = BASE) -> dict:
    new = copy.deepcopy(lock)
    del next(p for p in new["package"] if p["name"] == name)["markers"]
    return new


def assert_held(ci, result, reason: str):
    assert result.returncode == 0, result.stderr
    assert "waits for a person:" in result.stdout, result.stdout + result.stderr
    assert reason in result.stdout, result.stdout
    assert ci.armed == "false"
    assert "pr merge --disable-auto" in ci.calls
    assert "pr merge --auto" not in ci.calls


def hold(*names):
    return {"config": {"automerge_hold": list(names)}}


ADDED = {**BASE, "package": [*BASE["package"], entry("newcomer")]}
SDIST = [{"file": "core-1.2.4.tar.gz", "hash": "sha256:" + "0" * 64}]
MAC = [{"file": "core-1.2.4-cp312-cp312-macosx_11_0_arm64.whl", "hash": "sha256:" + "0" * 64}]

HELD = [
    ("a_held_name", bump("core"), {}, hold("core"), "core is in automerge_hold"),
    ("a_held_name_dependabot_reports", bump("core"), {"NAMES": "core, Held"}, {}, "held is in"),
    ("a_held_name_spelled_otherwise", bump("under-score"), {}, hold("Under.Score"), "under-score"),
    (
        "what_only_a_held_package_needs",
        bump("speedup"),
        {},
        hold("web"),
        "no test install: speedup",
    ),
    ("what_it_needs_through_others", bump("dns"), {}, hold("slim"), "no test install: dns"),
    (
        "an_extra_only_a_package_behind_a_held_one_asks_for",
        bump("mailer"),
        {},
        hold("meta"),
        "no test install: mailer",
    ),
    ("an_extra_nothing_asks_for", bump("unasked"), {}, {}, "no test install: unasked"),
    ("a_line_off_on_the_runner", bump("win-only"), {}, {}, "no test install: win-only"),
    ("a_condition_it_does_not_understand", bump("odd-cond"), {}, {}, "no test install: odd-cond"),
    ("an_entry_marked_for_another_system", bump("marked"), {}, {}, "no test install: marked"),
    ("an_optional_line_with_no_extra", bump("bare-optional"), {}, {}, "no test install"),
    ("a_group_ci_does_not_install", bump("benched"), {}, {}, "no test install: benched"),
    ("a_removed_entry", without("unasked"), {}, {}, "removes: unasked"),
    ("a_downgrade", bump("core", step=-1), {}, {}, "downgrades core"),
    ("a_line_that_installs_more", with_extra_asked(), {}, {}, "changes what is installed"),
    (
        "a_marker_added",
        bump("core", markers='sys_platform == "linux"'),
        {},
        {},
        "groups, markers or optional",
    ),
    (
        "a_dropped_marker_that_installs",
        without_marker("marked", bump("core")),
        {},
        {},
        "installs marked",
    ),
    ("an_added_entry", ADDED, {}, {}, "adds: newcomer"),
    ("a_major_dependabot_calls_a_patch", bump("core", part=0), {}, {}, "a major of core"),
    ("a_version_it_cannot_order", bump("core", version="1.2.4rc1"), {}, {}, "cannot order"),
    ("the_same_version_changed", bump("core", step=0, files=SDIST), {}, {}, "same version"),
    ("no_wheel", bump("core", files=SDIST), {}, {}, "no wheel"),
    ("no_wheel_for_the_runner", bump("core", files=MAC), {}, {}, "no wheel"),
    ("a_source", bump("core", source={"type": "git", "url": "x"}), {}, {}, "source"),
    ("moved_groups", bump("core", groups=["dev"]), {}, {}, "groups, markers or optional"),
    (
        "a_changed_content_hash",
        {**bump("core"), "metadata": {**BASE["metadata"], "content-hash": "x"}},
        {},
        {},
        "metadata",
    ),
    ("nothing_moved", lock_text(BASE) + "# rewritten\n", {}, {}, "moves no entry"),
    ("an_unreadable_lock", "not = [toml", {}, {}, "the judge"),
    (
        "a_major_update_type",
        bump("core"),
        {"UPDATE_TYPE": "version-update:semver-major"},
        {},
        "update type",
    ),
    ("an_unknown_update_type", bump("core"), {"UPDATE_TYPE": ""}, {}, "update type 'unknown'"),
    ("an_action_pin", bump("core"), {"ECOSYSTEM": "github_actions"}, {}, "ecosystem"),
    ("another_directory", bump("core"), {"DIRECTORY": "/x"}, {}, "directory"),
    ("no_dependency_names", bump("core"), {"NAMES": ""}, {}, "no dependency names"),
    (
        "a_second_file",
        bump("core"),
        {},
        {"also": {"pyproject.toml": PYPROJECT + "\n"}},
        "more than poetry.lock",
    ),
    ("no_config_file", bump("core"), {}, {"config": None}, "no readable .agent-config.json"),
    ("no_hold_key", bump("core"), {}, {"config": {"review_path": "pr"}}, "automerge_hold"),
    ("an_empty_config", bump("core"), {}, {"config": ""}, "automerge_hold"),
    (
        "a_hold_key_that_is_no_array",
        bump("core"),
        {},
        {"config": {"automerge_hold": "x"}},
        "automerge_hold",
    ),
    ("a_hold_entry_with_a_wildcard", bump("core"), {}, hold("web*"), "automerge_hold"),
]


@pytest.mark.parametrize(
    ("head", "event", "pr", "reason"),
    [h[1:] for h in HELD],
    ids=[h[0] for h in HELD],
)
def test_holds_and_leaves_an_earlier_arming_disarmed(ci, head, event, pr, reason):
    sha = ci.pull_request(head, **pr)
    # Armed again after `disarm`, as by a re-run: the arming job's own hold has to take it away.
    (ci.tmp / "armed").write_text("true\n")
    assert_held(ci, ci.judge(sha, **event), reason)


def test_reads_the_hold_list_the_default_branch_serves_on_a_rerun_of_the_arming_job(ci):
    # "Re-run job" on automerge alone: armed by the earlier run, and no disarm before it.
    sha = ci.pull_request(bump("core"))
    (ci.tmp / "armed").write_text("true\n")
    (ci.tmp / "config").write_text(json.dumps({"automerge_hold": ["core"]}))
    assert_held(ci, ci.judge(sha), "core is in automerge_hold")


def test_holds_a_checkout_that_is_not_the_merge_of_the_event_head(ci):
    sha = ci.pull_request(bump("core"))
    (ci.tmp / "armed").write_text("true\n")
    assert ci.git("rev-parse", "pr") == sha
    assert_held(ci, ci.judge("0" * 40), "not the merge of this head")


def test_disarm_takes_an_earlier_arming_away(ci):
    ci.pull_request(bump("core"))
    (ci.tmp / "armed").write_text("true\n")
    assert ci.run("disarm").returncode == 0
    assert ci.armed == "false"
    assert "pr merge --disable-auto" in ci.calls


@pytest.mark.parametrize("fault", ["stuck", "broken"])
def test_a_hold_fails_when_auto_merge_may_still_be_armed(ci, fault):
    sha = ci.pull_request(bump("core"), config={"automerge_hold": ["core"]})
    (ci.tmp / "armed").write_text("true\n")
    (ci.tmp / fault).write_text("")
    assert ci.judge(sha).returncode != 0
    assert "pr merge --disable-auto" in ci.calls


def test_disarms_when_the_armed_state_cannot_be_read(ci):
    ci.pull_request(bump("core"))
    (ci.tmp / "armed").write_text("true\n")
    (ci.tmp / "broken").write_text("")
    assert ci.run("disarm").returncode != 0
    assert ci.armed == "false"


def starts(name: str, **change) -> bool:
    """A job's `if:`, evaluated against a Dependabot pip pull request with `change` applied."""
    expression = re.search(r"^ {4}if: (.+)$", job(name), re.M)
    assert expression, f"no if: in {name}"
    event = {
        "github.event_name": "pull_request",
        "github.event.pull_request.user.login": "dependabot[bot]",
        "github.actor": "dependabot[bot]",
        "github.head_ref": "dependabot/pip/anyio-4.14.2",
        **{f"github.{k}": v for k, v in change.items()},
    }
    source = expression[1].replace("&&", " and ")
    for key in sorted(event, key=len, reverse=True):
        source = source.replace(key, repr(event[key]))
    return eval(source, {"__builtins__": {}, "startsWith": str.startswith})  # noqa: S307


@pytest.mark.parametrize(
    ("change", "disarms", "arms"),
    [
        ({}, True, True),
        ({"head_ref": "dependabot/github_actions/actions/checkout-7.0.2"}, True, False),
        ({"actor": "someone"}, True, False),
        ({"event.pull_request.user.login": "someone"}, False, False),
        ({"event_name": "push"}, False, False),
    ],
    ids=["dependabot_pip", "action_pin", "a_persons_push", "a_persons_pr", "push_to_main"],
)
def test_starts_the_jobs_as_it_should(change, disarms, arms):
    assert starts("disarm", **change) is disarms
    assert starts("automerge", **change) is arms


def test_disarms_without_waiting_or_running_an_action_and_arms_after_the_tests():
    assert "needs:" not in job("disarm")
    # A pull_request run uses the pull request's own ci.yml: on an action pin pull request any
    # action here would run unapproved with the write token.
    assert "uses:" not in job("disarm")
    assert "needs: [disarm, lint-test]" in job("automerge")
    assert "persist-credentials: false" in job("automerge")
    # The judge is the base commit's, never the one the pull request brings.
    assert "git show HEAD^1:.github/scripts/automerge_judge.py" in script("automerge")


# The same judgement on this repository's own lockfile, pyproject and hold list.


def real_push(ci, name: str, config=None, **kw):
    sha = ci.pull_request(
        bump(name, REAL_LOCK, **kw),
        config=config or {"automerge_hold": HOLD},
        base=REAL_LOCK,
        pyproject=REAL_PYPROJECT,
    )
    return ci.judge(sha, NAMES=name)


@pytest.mark.parametrize("name", ["fastapi", "anyio", "sqlalchemy", "asyncpg", "fastmcp-slim"])
def test_arms_a_patch_in_the_real_lockfile(ci, name):
    result = real_push(ci, name)
    assert "armed: merges" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("name", HOLD)
def test_holds_every_listed_package_in_the_real_lockfile(ci, name):
    result = real_push(ci, name)
    assert f"{name} is in automerge_hold" in result.stdout, result.stdout + result.stderr


def test_holds_email_validator_behind_fastmcp_in_the_real_lockfile(ci):
    result = real_push(ci, "email-validator", config={"automerge_hold": ["fastmcp"]})
    assert "no test install: email-validator" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("name", ["h11", "httpcore", "httpx"])
def test_holds_what_carries_requests_no_test_sends(ci, name):
    ci.pull_request(
        bump(name, REAL_LOCK),
        config={"automerge_hold": HOLD},
        base=REAL_LOCK,
        pyproject=REAL_PYPROJECT,
    )
    result = ci.judge(ci.git("rev-parse", "pr"), NAMES=name)
    assert f"{name} is in automerge_hold" in result.stdout, result.stdout + result.stderr


def test_holds_a_bump_that_drops_the_windows_marker_of_colorama(ci):
    ci.pull_request(
        without_marker("colorama", bump("anyio", REAL_LOCK)),
        config={"automerge_hold": HOLD},
        base=REAL_LOCK,
        pyproject=REAL_PYPROJECT,
    )
    result = ci.judge(ci.git("rev-parse", "pr"), NAMES="anyio")
    assert "installs colorama" in result.stdout, result.stdout + result.stderr


def test_the_hold_list_names_locked_packages_once():
    locked = {p["name"].lower().replace("_", "-") for p in REAL_LOCK["package"]}
    assert HOLD
    assert len(HOLD) == len(set(HOLD))
    assert set(HOLD) <= locked, sorted(set(HOLD) - locked)
