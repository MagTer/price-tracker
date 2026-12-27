"""May this poetry.lock bump merge with nobody behind it?

ci.yml's `automerge` job runs the base commit's copy with `python3 -I` (standard library only):
  automerge_judge.py <base lock> <head lock> <pyproject.toml> <.agent-config.json>
with NAMES holding Dependabot's dependency names. It prints `arm`, or why a person has to look;
anything else, a crash included, holds. Why: docs/decisions/002-*.md.
"""

import json
import os
import re
import sys
import tomllib

# The tests' runner and the image: CPython 3.12 on linux x86_64.
ENVIRONMENT = {
    "python_version": "3.12",
    "sys_platform": "linux",
    "platform_system": "Linux",
    "platform_machine": "x86_64",
    "platform_python_implementation": "CPython",
    "implementation_name": "cpython",
    "os_name": "posix",
}
RELEASE = re.compile(r"\d+(\.\d+)*")
TOKEN = re.compile(r"""\s*(\(|\)|'[^']*'|"[^"]*"|===|[<>=!~]=|[<>]|\w+)""")


class HeldError(Exception):
    pass


def canon(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def release(text: str) -> tuple | None:
    if not RELEASE.fullmatch(text):
        return None
    parts = [int(p) for p in text.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def compare(variable: str, operator: str, value: str, extras: set) -> bool | None:
    """One `variable op "value"` on the runner; None where this cannot tell."""
    if variable == "extra":
        return canon(value) in extras if operator == "==" else None
    if variable in ("python_version", "python_full_version"):
        want = release(value)
        if want is None:
            return None
        have = (3, 12)
        if variable == "python_full_version":
            # The runner's patch release is not known: only decide what every 3.12.x answers.
            if want[:2] == have and not (len(want) == 2 and operator in (">=", "<")):
                return None
        return {
            "==": have == want,
            "!=": have != want,
            "<": have < want,
            "<=": have <= want,
            ">": have > want,
            ">=": have >= want,
        }.get(operator)
    if variable in ENVIRONMENT and operator in ("==", "!="):
        return (ENVIRONMENT[variable] == value) == (operator == "==")
    return None


def marker_holds(marker: str, extras: set) -> bool:
    """True only where the marker is certainly true: unknown reads as not installed."""
    tokens, at = [], 0
    marker = marker.strip()
    while at < len(marker):
        found = TOKEN.match(marker, at)
        if not found:
            return False
        tokens.append(found[1])
        at = found.end()

    def either():
        value = both()
        while tokens[:1] == ["or"]:
            tokens.pop(0)
            other = both()
            value = True if True in (value, other) else None if None in (value, other) else False
        return value

    def both():
        value = atom()
        while tokens[:1] == ["and"]:
            tokens.pop(0)
            other = atom()
            value = False if False in (value, other) else None if None in (value, other) else True
        return value

    def atom():
        first = tokens.pop(0)
        if first == "(":
            value = either()
            if tokens.pop(0) != ")":
                raise ValueError("unbalanced")
            return value
        operator, second = tokens.pop(0), tokens.pop(0)
        if second[:1] not in "\"'":
            return None
        return compare(first, operator, second[1:-1], extras)

    try:
        value = either()
    except (IndexError, ValueError):
        return False
    return value is True and not tokens


def entry_installs(package: dict) -> bool:
    markers = package.get("markers")
    if markers is None:
        return True
    if isinstance(markers, str):
        return marker_holds(markers, set())
    return any(g not in markers or marker_holds(markers[g], set()) for g in package["groups"])


def requirement_roots(pyproject: dict):
    """(name, extras) of every direct dependency CI installs (`poetry install --with dev`)."""
    for line in pyproject["project"]["dependencies"]:
        requirement, _, marker = line.partition(";")
        found = re.match(r"\s*([A-Za-z0-9._-]+)\s*(?:\[([^\]]*)\])?", requirement)
        if found and (not marker or marker_holds(marker, set())):
            yield canon(found[1]), {canon(e.strip()) for e in (found[2] or "").split(",") if e}
    for name, spec in pyproject["tool"]["poetry"]["group"]["dev"]["dependencies"].items():
        if isinstance(spec, str):
            yield canon(name), set()
        elif isinstance(spec, dict) and not {"markers", "optional", "platform"} & set(spec):
            yield canon(name), {canon(e) for e in spec.get("extras", [])}


def installed_without(packages: dict, pyproject: dict, held: set) -> set:
    """What the tests' runner still installs with every held package taken away."""
    wanted: dict[str, set] = {}
    todo = list(requirement_roots(pyproject))
    while todo:
        name, extras = todo.pop()
        package = packages.get(name)
        if package is None or name in held or not entry_installs(package):
            continue
        if name in wanted and extras <= wanted[name]:
            continue
        wanted[name] = wanted.get(name, set()) | extras
        for dependency, lines in package.get("dependencies", {}).items():
            for line in lines if isinstance(lines, list) else [lines]:
                line = line if isinstance(line, dict) else {"version": line}
                marker = line.get("markers")
                if marker is None and line.get("optional"):
                    continue
                if marker is None or marker_holds(marker, wanted[name]):
                    asked = {canon(e) for e in line.get("extras", [])}
                    todo.append((canon(dependency), asked))
    return set(wanted)


def by_name(lock: dict) -> dict:
    packages = {}
    for package in lock["package"]:
        name = canon(package["name"])
        if name in packages:
            raise HeldError(f"two entries for {name}")
        if "source" in package:
            raise HeldError(f"{name} has a source other than the default index")
        packages[name] = package
    return packages


def usable_wheel(filename: str) -> bool:
    if not filename.endswith(".whl"):
        return False
    python, abi, platform = filename[:-4].split("-")[-3:]
    pure = platform == "any" and any(p in ("py3", "py312") for p in python.split("."))
    native = any(re.fullmatch(r"manylinux\w*x86_64", p) for p in platform.split("."))
    abi3 = abi == "abi3" and re.fullmatch(r"cp3(\d|1[012])", python) is not None
    return pure or (native and (python == "cp312" or abi3 or python == "py3"))


def judge(base: dict, head: dict, pyproject: dict, config: dict, names: list[str]) -> str:
    held = config.get("automerge_hold") if isinstance(config, dict) else None
    if not isinstance(held, list) or not all(
        isinstance(h, str) and re.fullmatch(r"[^\s*]+", h) for h in held
    ):
        raise HeldError("no usable automerge_hold")
    held = {canon(h) for h in held}

    if set(head) - {"package", "metadata", "extras"} or head.get("extras") != base.get("extras"):
        raise HeldError("the lockfile changes a table other than its packages")
    was, now = base["metadata"], head["metadata"]
    if now != was or now.get("lock-version") != "2.1":
        raise HeldError("the lockfile changes its metadata, or its lock-version is unknown")
    old, new = by_name(base), by_name(head)

    added, removed = sorted(set(new) - set(old)), sorted(set(old) - set(new))
    if added:
        raise HeldError(f"the update adds: {' '.join(added)}")
    if removed:
        raise HeldError(f"the update removes: {' '.join(removed)}")
    # Moved is what another file gets installed for. A newer Poetry, as Dependabot's is, rewrites
    # other fields of entries it does not update: what those change on the runner is asked below.
    moved = sorted(
        n for n in new if any(new[n].get(k) != old[n].get(k) for k in ("version", "files"))
    )
    for name, after in sorted(new.items()):
        before = old[name]
        # Poetry installs every locked entry whose marker holds, asked for by a line or not.
        if entry_installs(before) != entry_installs(after):
            raise HeldError(f"the update changes whether the runner installs {name}")
        # A dropped marker only installs in more places, which `review` allows too.
        if any(before.get(k) != after.get(k) for k in ("groups", "optional")) or (
            after.get("markers") not in (None, before.get("markers"))
        ):
            raise HeldError(f"{name} changes its groups, markers or optional")
    if not moved:
        raise HeldError("the update moves no entry")

    for name in moved + sorted({canon(n) for n in names} - set(moved)):
        if name in held:
            raise HeldError(f"{name} is in automerge_hold")

    for name in moved:
        before, after = old[name], new[name]
        x, y = release(before["version"]), release(after["version"])
        if x is None or y is None:
            raise HeldError(f"cannot order the versions of {name}")
        if x == y:
            raise HeldError(f"{name} changes under the same version")
        if y < x:
            raise HeldError(f"the update downgrades {name}")
        if x[0] != y[0]:
            raise HeldError(f"a major of {name}")
        # With no wheel for the runner the install runs the package's own build code.
        if not any(usable_wheel(f["file"]) for f in after["files"]):
            raise HeldError(f"no wheel of {name} for the runner")

    if installed_without(old, pyproject, set()) != installed_without(new, pyproject, set()):
        raise HeldError("the update changes what is installed, not only its versions")
    unseen = sorted(set(moved) - installed_without(new, pyproject, held))
    if unseen:
        raise HeldError(f"without the held packages no test install: {' '.join(unseen)}")
    return "arm"


def main(base: str, head: str, pyproject: str, config: str) -> None:
    def toml(path):
        with open(path, "rb") as handle:
            return tomllib.load(handle)

    try:
        try:
            with open(config, encoding="utf-8") as handle:
                settings = json.load(handle)
        except ValueError:
            raise HeldError("no usable automerge_hold") from None
        names = [n.strip() for n in os.environ.get("NAMES", "").split(",") if n.strip()]
        print(judge(toml(base), toml(head), toml(pyproject), settings, names))
    except HeldError as reason:
        print(reason)


if __name__ == "__main__":
    main(*sys.argv[1:])
