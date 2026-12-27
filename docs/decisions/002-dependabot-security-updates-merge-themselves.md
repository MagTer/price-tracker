---
status: accepted
date: 2026-12-27
scope: [price-tracker]
rule: "A Dependabot patch or minor that changes only poetry.lock merges itself once lint-test and review are green, and only when ci.yml's job can tell that the tests install every moved entry without any package in .agent-config.json's automerge_hold; everything else waits for a person, disarmed."
source: "agent-config:DEPENDENCY-UPDATES-U19 (plan signed by the operator 2026-12-08) under agent-config:ADR-028; what that row and ADR leave to the builder (the judge, what counts as a moved entry, the hold list) is the building session's choice from the measurements below, not an answer of the operator's"
---
# ADR 002: Dependabot's Python security updates merge themselves

## Status

**Accepted** 2026-12-27.

## Decision

Two jobs in `.github/workflows/ci.yml`; the judgement is `.github/scripts/automerge_judge.py`,
and `tests/test_automerge_job.py` runs both jobs and states each hold.

- `disarm` takes auto-merge away on every push to a pull request Dependabot authored. It has no
  `needs:` and runs no action.
- `automerge` needs `disarm` and `lint-test`, runs only for Dependabot's own push to a
  `dependabot/pip/` branch (an action pin pull request would run its own unapproved action with
  the write token), reads the pull request without installing or running any of it, takes the
  judge, the old lockfile and `pyproject.toml` from the base commit and the hold list from the
  default branch, and arms with `--match-head-commit`. `review` still decides the merge.
- It holds, and disarms: any file but `poetry.lock`; an update type that is not patch or minor; an
  added, removed or downgraded entry, or a major read from the lockfile; a source; no wheel for
  CPython 3.12 on linux x86_64 (installing would run the package's build code); a held name; an
  entry the tests would not install with every held package taken away (walked from
  `pyproject.toml`'s direct dependencies; a marker it cannot evaluate reads as off); and whatever
  it cannot read.

**A moved entry is one whose version or files changed.** Dependabot writes the lockfile with a
newer Poetry than the one that wrote `main`'s (2.5.1 against 2.3.2 in its pull requests #9, #14
and #21), which rewrites the notation of entries it does not update, `uvicorn`'s among them.
Judging every changed field held six of the fifteen Python pull requests (#9, #14, #16, #17,
#19, #21) for `uvicorn`, which none of them updates. What the other fields can change is asked
separately: whether the runner installs each entry (Poetry installs every locked entry whose
marker holds, asked for or not) and what the requirement lines reach must stay the same, `groups` and `optional` must not change,
and a marker may only be dropped.

Replayed 2026-12-27 over those fifteen, each against its merge base with `main`, using this
list: #16, #19 and #21 arm; #17 holds as a major; #9 and #14 move no entry; #10 and #25 also
change `pyproject.toml`; the other seven bump a held package. Of the 90 locked packages, 28 can
arm with a patch.

## The hold list

Measured 2026-12-27 on the lockfile of that day, for each installed package:

1. Its files (dist-info included) renamed away in a copy of `.venv`, then
   `python -m pytest -q -x` against a real Postgres. Blocking the import with a `meta_path`
   finder was tried first and rejected: pytest's rewrite hook goes round it for plugins, and
   `pytest-asyncio` read as unused.
2. One full run with a `sys.monitoring` `PY_START` hook set only while a test runs, recording
   which functions under `site-packages` ran.

| Why it is held | Packages |
|---|---|
| The suite stays green without it | aiofile, authlib, caio, cyclopts, dnspython, docstring-parser, exceptiongroup, h2, hpack, httptools, hyperframe, jaraco-classes, jaraco-context, jaraco-functools, jeepney, jsonschema-path, keyring, markdown-it-py, mdurl, more-itertools, openapi-pydantic, pathable, pycparser, pyjwt, pyperclip, pyyaml, rich-rst, secretstorage, uvloop, watchfiles, websockets |
| Its absence turns the suite red, but no test runs any of its functions | annotated-doc, annotated-types, attrs, cffi, click, email-validator, httpx-sse, idna, iniconfig, jsonref, jsonschema, jsonschema-specifications, mako, markupsafe, packaging, platformdirs, pydantic-settings, pygments, python-dotenv, referencing, rich, rpds-py |
| Not installed on the tests' runner | colorama, pywin32, pywin32-ctypes |
| What it does in production is never driven: no test opens a TLS connection (only `where()` runs) | certifi |
| Every test replaces the client's request method (`tests/test_fetcher.py`), so the transport and its Chrome fingerprint are unseen | curl-cffi |
| No test starts the server, which is the image's command; only its log formatter runs | uvicorn |
| No test sends a real request: `httpx` is mocked or driven in process, so what sends the Resend mail, the fallback fetch and the fetch of the Cloudflare Access signing keys is unseen (of `h11` and `httpcore` only constructors and exception classes run) | h11, httpcore, httpx |

Not held although one of the two measurements would say so: `fastmcp` has no module of its own
(its code is `fastmcp-slim`, pinned by it), `ruff` is run by `lint-test`'s lint steps rather than
by the suite, and `greenlet` and `cryptography` run as native code the second measurement cannot
see (removing `greenlet` fails the database tests; `tests/test_cf_access.py` verifies RSA
signatures).

The second measurement says that some function ran, not that the one production depends on did:
`h11`, `httpcore` and `httpx` passed it, and the host review of this change found them.

A package is held when the tests drive nothing of what the app uses it for. One they drive for
some of its uses is not, and no suite drives every part of any package. `anyio` is the known case:
every request the tests make in process runs through it, but its sockets and TLS carry only the
outbound requests no test sends.

**A new dependency is not on the list until someone puts it there.** The job holds the update that
adds it, but not the later bumps: measure it when it is added.

## Rejected

- **Judging by the lockfile's direct dependencies only.** Most of what moves is transitive.
- **Regenerating `main`'s lockfile with Dependabot's Poetry** so no notation differs: it ties this
  job to a version Dependabot chooses and changes without notice.
- **Allowing a removed or downgraded entry.** Not decided by the operator (the `quality-layer`
  skill holds it open).

## Not covered

- Never observed live: that the job's token arms and disarms, that a moved head is refused
  (`--match-head-commit`, read in `gh`'s help), and what `dependabot/fetch-metadata` puts out for
  a real poetry pull request. An output it leaves empty holds.
- No required check builds the image, and none makes a request over the network or starts the
  server.
- `disarm` is not a required check. If it fails on a person's push to an armed pull request,
  `automerge` is skipped there, the old arming can stand, and green checks merge it.
- If `automerge` is re-run alone and fails before its script (the checkout or
  `fetch-metadata`), nothing disarms an arming from the earlier run.
- Arming rests on the repository setting "Allow auto-merge" (on, read 2026-12-27). What the
  branch rule's `require_extra_approval_for_unattributed_changes` does to a merge armed with the
  workflow's token was not observed.
- A merge made with the workflow's token starts no workflow, so CI does not run on `main` after
  it, and the branch rule does not require the head to be up to date.
- A merge releases nothing: the update reaches production with the next tag.
