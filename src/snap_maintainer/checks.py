"""Milestone 2: decide whether each discovered snap needs a rebuild or a new release.

Signals, most urgent first:
  security  a USN fixes a source package the snap stages: exactly, from the
            snap's build manifest, or inferred from stage-packages + dependencies
            and the USN's date, counting only packages whose files are in the snap.
            Each one is urgent (rebuild now) or can wait for the next release.
  source    the snap's repo has commits, or declares a different version,
            since the published revision was uploaded. Changes that can't affect
            the snap (docs, tests, CI), or that are probably the uploaded one, are notes
  upstream  a part pulls a remote git source that has moved on (newer tag than
            the pinned source-tag, or new commits on the tracked branch)

When those call for work now, newer revisions in less stable channels are checked the
same way: if one is clean, the snap needs promoting, not rebuilding.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
from datetime import datetime, timezone

from snap_maintainer import archive, debver, manifests, repo as repo_mod, snapcraft_yaml, store, usn

RISK_ORDER = ("stable", "candidate", "beta", "edge")

VERDICT_REBUILD = "rebuild"  # urgent security fixes waiting
VERDICT_PROMOTE = "promote"  # a newer revision in a less stable channel is already clean
VERDICT_UPDATE = "update-available"  # new code or upstream release
VERDICT_LATER = "rebuild-later"  # only security fixes that can wait for the next release
VERDICT_OK = "up-to-date"
VERDICT_UNKNOWN = "unknown"
VERDICT_UNPUBLISHED = "unpublished"

# commits this close after an upload may be the very change that was uploaded
# (built from the working tree, committed afterwards)
SAME_CHANGE_WINDOW_S = 24 * 3600

# a fix that could wait for the next release stops waiting after this long
URGENT_AFTER_DAYS = 60
URGENT_SEVERITIES = ("critical", "high")

# top-level paths that don't end up in a snap, unless a part packages them
_IGNORED_DIRS = ("docs", "doc", "tests", "test", "store", "screenshots", ".github", ".gitlab")
_IGNORED_FILES = re.compile(
    r"^([^/]+\.(md|rst)|LICENSE|COPYING|\.gitignore|\.gitattributes|\.editorconfig|"
    r"\.gitlab-ci\.yml|\.travis\.yml)$", re.I)
# snapcraft.yaml keys that only change the store listing
_LINK_KEYS = ("website", "source-code", "issues", "contact", "donation")
# GitHub's compare API lists at most this many files
_COMPARE_MAX_FILES = 300


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _hm(s: str) -> str:
    return _ts(s).strftime("%Y-%m-%d %H:%M UTC")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def reference_targets(channels: list[dict], revisions: dict[int, dict]) -> list[dict]:
    """The most stable published revision per (track, arch), with its upload time.

    Only the default 'latest' track is considered when it exists.
    """
    tracks = {c["track"] for c in channels}
    track = "latest" if "latest" in tracks else min(tracks, default=None)
    best: dict[str, dict] = {}
    for c in channels:
        if c["track"] != track or c.get("revision") is None:
            continue
        cur = best.get(c["arch"])
        if cur is None or RISK_ORDER.index(c["risk"]) < RISK_ORDER.index(cur["risk"]):
            best[c["arch"]] = c
    out = []
    for arch, c in sorted(best.items()):
        rev = revisions.get(c["revision"], {})
        out.append({**c, "uploaded": rev.get("uploaded") or c.get("released_at")})
    return out


def newer_targets(channels: list[dict], revisions: dict[int, dict],
                  targets: list[dict]) -> list[list[dict]]:
    """What ``targets`` would become by promoting the newer revisions of each less stable
    channel, most stable channel first. Architectures with nothing newer there keep
    their current revision."""
    out, seen = [], set()
    for risk in RISK_ORDER[1:]:
        there = {c["arch"]: c for c in channels if c["risk"] == risk and c.get("revision")
                 and c["track"] == targets[0]["track"]}
        after = []
        for t in targets:
            c = there.get(t["arch"])
            if c and c["revision"] > t["revision"]:
                uploaded = revisions.get(c["revision"], {}).get("uploaded") or c.get("released_at")
                after.append({**c, "uploaded": uploaded})
            else:
                after.append(dict(t))
        key = tuple(t["revision"] for t in after)
        if key == tuple(t["revision"] for t in targets) or key in seen:
            continue
        seen.add(key)
        if all(t.get("uploaded") for t in after):
            out.append(after)
    return out


def staged_sources(staged: dict[str, str], index: dict) -> dict[str, dict]:
    """Group a manifest's {binary: version} by source package, adding the archive's
    current source version. ``staged`` is the oldest staged version of that source."""
    out: dict[str, dict] = {}
    for pkg, version in staged.items():
        entry = index.get(pkg)
        src = entry["source"] if entry else pkg
        s = out.setdefault(src, {"binaries": [], "version": None, "staged": version})
        s["binaries"].append(pkg)
        if debver.compare(version, s["staged"]) < 0:
            s["staged"] = version
        if entry and (s["version"] is None or debver.compare(entry["version"], s["version"]) > 0):
            s["version"] = entry["version"]
    for s in out.values():
        s["binaries"].sort()
    return out


def match_notices(notices: list[dict], sources: dict[str, dict], uploaded: datetime | None,
                  series: str, notes: list[str]) -> list[tuple[dict, str, str]]:
    """(notice, source, fixed version) for each USN a rebuild would fix.

    With exact staged versions (``"staged"`` in a source entry), a USN applies when
    the staged version is older than the fix. Without them, we can only assume it
    applies when it was issued after the revision was uploaded. Either way the fix
    must be in the public archive, or a rebuild wouldn't pick it up.
    """
    hits = []
    for n in notices:
        recent = uploaded is None or _ts(n["issued"]) > uploaded
        for src, fixed in n["sources"].items():
            s = sources.get(src)
            if s is None:
                continue
            if "staged" in s:
                if debver.compare(s["staged"], fixed) >= 0:
                    continue
            elif not recent:
                continue
            if s["version"] is None or debver.compare(s["version"], fixed) < 0:
                # e.g. fixed only in Ubuntu Pro/ESM
                note = (f"{n['usn']} ({src} {fixed}) affects this snap but the fix isn't "
                        f"in the public {series} archive (has {s['version'] or 'nothing'})")
                if note not in notes:
                    notes.append(note)
                continue
            hits.append((n, src, fixed))
    return hits


# files snapcraft leaves out of the snap; a package with nothing else can't be looked for
_UNPRIMED = ("usr/share/doc/", "usr/share/man/", "usr/share/info/", "usr/share/lintian/",
             "usr/share/bug/")


def in_snap(binaries: list[str], shipped: dict[str, list[str]], files: list[str]) -> bool | None:
    """Whether any of ``binaries`` has a file in the snap (``files``), given what each
    one ships. None when it can't be told: a package the index doesn't list, or one
    with only files snapcraft leaves out. Files are matched by their tail, so a
    package moved under a prefix by ``organize`` still counts."""
    by_name: dict[str, list[str]] = {}
    for f in files:
        by_name.setdefault(f.rsplit("/", 1)[-1], []).append(f)
    decidable = False
    for pkg in binaries:
        paths = [p for p in shipped.get(pkg, []) if not p.startswith(_UNPRIMED)]
        if not paths:
            continue
        decidable = True
        for p in paths:
            for f in by_name.get(p.rsplit("/", 1)[-1], ()):
                if f == p or f.endswith("/" + p):
                    return True
    return False if decidable else None


def drop_absent(hits: list[tuple[dict, str, str]], sources: dict[str, dict], files: list[str],
                series: str, arch: str, refresh: bool, notes: list[str]) -> list[tuple[dict, str, str]]:
    """Leave out the hits whose package has no file in the snap: the base or a content
    snap provides it, or the build dropped it at prime, so a rebuild changes nothing."""
    if not hits:
        return hits
    wanted = {b for _, src, _ in hits for b in sources[src]["binaries"]}
    try:
        shipped = archive.package_files(series, arch, wanted, refresh=refresh)
    except Exception as e:  # keep the hits rather than lose the whole check
        notes.append(f"couldn't read the {series}/{arch} Contents index ({e}); "
                     "packages weren't checked against the snap's files")
        return hits
    kept = []
    for n, src, fixed in hits:
        if in_snap(sources[src]["binaries"], shipped, files) is False:
            note = (f"{n['usn']} ({src}): none of its files are in the snap (the base or a "
                    "content snap provides it, or the build dropped it), so a rebuild wouldn't "
                    "change it")
            if note not in notes:
                notes.append(note)
            continue
        kept.append((n, src, fixed))
    return kept


def notice_covers(binaries: list[str], listed: list[str], shipped: dict[str, list[str]],
                  files: list[str] | None) -> bool | None:
    """Whether a notice's own package list (``listed``) names one of ``binaries``.

    None when the list says nothing useful: it's empty, or it names only packages
    without files, such as a metapackage standing in for the library it installs.
    False is a hint, not proof, so it lowers a notice's priority but never hides it."""
    present = [b for b in binaries if files is None or in_snap([b], shipped, files) is not False]
    if set(present) & set(listed):
        return True
    if not any(not p.startswith(_UNPRIMED) for b in listed for p in shipped.get(b, [])):
        return None
    return False


def add_details(reasons: list[dict], series: str, files: dict[str, list[str] | None],
                refresh: bool, notes: list[str]) -> None:
    """Add each notice's CVEs, summary and whether it names the staged packages.
    ``files`` has the snap's file list per architecture (None when unknown)."""
    failed = []
    for r in reasons:
        r["url"] = usn.NOTICE_URL.format(usn=r["usn"])
        r.update(cves=[], summary=None, listed=[], covers=None)
        try:
            d = usn.details(r["usn"], refresh=refresh)
        except Exception:  # extra detail only: the notice still counts
            failed.append(r["usn"])
            continue
        r["cves"], r["summary"] = d["cves"], d["summary"]
        r["listed"] = d["listed"].get(series, {}).get(r["source"], [])
    if failed:
        notes.append(f"couldn't get the details of {', '.join(sorted(set(failed)))} from ubuntu.com")
    for arch in {a for r in reasons for a in r["arches"]}:
        rs = [r for r in reasons if arch in r["arches"] and r["listed"]]
        if not rs:
            continue
        try:
            shipped = archive.package_files(
                series, arch, {b for r in rs for b in r["binaries"] + r["listed"]})
        except Exception:
            continue  # drop_absent already noted it
        for r in rs:
            covers = notice_covers(r["binaries"], r["listed"], shipped, files.get(arch))
            # one affected architecture is enough; otherwise unknown beats "not named"
            if r["covers"] is not True:
                known = [c for c in (r["covers"], covers) if c is not None]
                r["covers"] = True if covers else (False if known else None)


def urgency(r: dict, roots: set[str], now: datetime) -> tuple[str, str]:
    """("now" or "later", why) for a security reason."""
    if (r.get("severity") or "").lower() in URGENT_SEVERITIES:
        return "now", f"{r['severity']} severity"
    if r.get("covers") is False:
        return "later", f"the notice names {', '.join(r['listed'][:3])}, not what this snap stages"
    direct = sorted(roots & set(r["binaries"]))
    if direct:
        return "now", f"{', '.join(direct)} is in your stage-packages"
    days = (now - _ts(r["issued"])).days
    if days >= URGENT_AFTER_DAYS:
        return "now", f"waiting for {days} days"
    return "later", "pulled in as a dependency"


def security_reasons(name: str, sy, targets: list[dict], refresh: bool,
                     notes: list[str]) -> list[dict]:
    series = sy.series or snapcraft_yaml.BASE_SERIES.get(targets[0].get("base") or "")
    if not series:
        notes.append(f"unknown base {sy.base!r}; security check skipped")
        return []
    notices = usn.notices(series, refresh=refresh)
    base = sy.base or targets[0].get("base")
    exclude = None

    found: dict[str, dict] = {}
    files: dict[str, list[str] | None] = {}
    staged_roots: set[str] = set()
    for t in targets:
        index = archive.package_index(series, t["arch"], refresh=refresh)
        try:
            snap = manifests.inspect(name, t["revision"], t.get("download_url"))
        except manifests.ManifestUnavailable as e:
            notes.append(f"{t['arch']} r{t['revision']}: couldn't inspect the published snap ({e})")
            snap = None
        files[t["arch"]] = snap["files"] if snap else None
        staged_roots.update(sy.stage_packages(t["arch"]))
        manifest = snap.get("packages") if snap and snap.get("has_manifest") else None

        if manifest is not None:
            t["security_method"] = "manifest"
            sources = staged_sources(manifest, index)
            uploaded = None
        else:
            roots = sy.stage_packages(t["arch"])
            if not roots or not t.get("uploaded"):
                t["security_method"] = "none"
                continue
            t["security_method"] = "contents" if snap else "inferred"
            if exclude is None:
                exclude = archive.base_packages(base)
                if exclude is None:
                    if snap is None:
                        notes.append(f"{base} isn't installed locally, so its packages couldn't "
                                     "be excluded (results may include packages the base "
                                     "already ships)")
                    exclude = set()
            pkgs, missing = archive.closure(roots, index, exclude)
            if missing:
                notes.append(f"{t['arch']}: not in the {series} archive: {', '.join(sorted(missing))}")
            sources = archive.sources_of(pkgs, index)
            # the build can't have a fix published after it; the upload came later still
            uploaded = _ts(snap["built_at"]) if snap and snap.get("built_at") else _ts(t["uploaded"])

        hits = match_notices(notices, sources, uploaded, series, notes)
        if snap is not None:
            hits = drop_absent(hits, sources, snap["files"], series, t["arch"], refresh, notes)
        for n, src, fixed in hits:
            r = found.setdefault(f"{n['usn']}/{src}", {
                "kind": "security",
                "usn": n["usn"],
                "title": n["title"],
                "severity": n["severity"],
                "issued": n["issued"],
                "source": src,
                "fixed_version": fixed,
                "staged_version": sources[src].get("staged"),
                "binaries": sources[src]["binaries"],
                "arches": [],
                "method": t["security_method"],
            })
            r["arches"].append(t["arch"])
    reasons = sorted(found.values(), key=lambda r: r["issued"], reverse=True)
    add_details(reasons, series, files, refresh, notes)
    now = datetime.now(timezone.utc)
    for r in reasons:
        r["urgency"], r["urgency_why"] = urgency(r, staged_roots, now)
    return sorted(reasons, key=lambda r: r["urgency"] != "now")  # stable: newest first within


def affects_snap(path: str, sy) -> bool:
    """Whether a changed repo file could change the snap. Docs, tests, CI and store art
    can't, unless a part takes its source from there or dumps the whole repo."""
    for part in (sy.raw.get("parts") or {}).values():
        src = (part or {}).get("source")
        if not isinstance(src, str) or "://" in src:
            continue
        src = posixpath.normpath(src)
        if src == "." and part.get("plugin") == "dump":
            return True
        if src != "." and (path == src or path.startswith(src + "/")):
            return True
    top, sep, _ = path.partition("/")
    return not ((sep and top in _IGNORED_DIRS) or _IGNORED_FILES.match(path))


def _read_yaml(repo: dict, ref: str) -> tuple[int, str]:
    return repo_mod.run_gh([
        "api", "-H", "Accept: application/vnd.github.raw",
        f"repos/{repo['owner']}/{repo['name']}/contents/{repo['snapcraft_yaml']}?ref={ref}",
    ])


def irrelevant_changes(repo: dict, sy, commits: list[dict]) -> str | None:
    """What the commits changed, when none of it can affect the snap. None when it
    can, or when that can't be told."""
    parents = commits[-1].get("parents") or []
    if not parents or len(commits) == 100:  # 100: a full page, so there may be more
        return None
    base = parents[0]["sha"]
    code, out = repo_mod.run_gh([
        "api", f"repos/{repo['owner']}/{repo['name']}/compare/{base}...{commits[0]['sha']}",
        "--jq", "{n: (.files | length), files: [.files[] | .filename, (.previous_filename // empty)]}",
    ])
    if code != 0:
        return None
    changed = json.loads(out)
    if changed["n"] >= _COMPARE_MAX_FILES:
        return None
    relevant = {f for f in changed["files"] if affects_snap(f, sy)}
    if not relevant:
        return "only docs, tests, CI or store files"
    if relevant != {repo["snapcraft_yaml"]}:
        return None
    code, text = _read_yaml(repo, base)
    if code != 0:
        return None
    try:
        before = snapcraft_yaml.parse(text).raw
    except Exception:
        return None

    def rest(raw: dict) -> dict:
        return {k: v for k, v in raw.items() if k not in _LINK_KEYS}

    return "only links in snapcraft.yaml" if rest(before) == rest(sy.raw) else None


def repo_is_behind(declared: str, published: str) -> bool:
    """Whether ``declared`` is an older version than ``published``. False when the two
    can't be ordered, e.g. a commit hash."""
    a, b = declared.removeprefix("v"), published.removeprefix("v")
    if not (re.match(r"\d+(\.|$)", a) and re.match(r"\d+(\.|$)", b)):
        return False
    try:
        return debver.compare(a, b) < 0
    except ValueError:
        return False


def source_reasons(repo: dict, sy, targets: list[dict], notes: list[str]) -> list[dict]:
    reasons = []
    ref = targets[0]
    since = min(t["uploaded"] for t in targets if t.get("uploaded"))
    code, out = repo_mod.run_gh([
        "api", f"repos/{repo['owner']}/{repo['name']}/commits"
        f"?sha={repo['default_branch']}&since={since}&per_page=100",
    ])
    if code == 0:
        commits = json.loads(out)
        if commits:
            last = commits[0]["commit"]["committer"]["date"]
            reason = {
                "kind": "source",
                "detail": f"{len(commits)}{'+' if len(commits) == 100 else ''} commit(s) on "
                          f"{repo['default_branch']} since {ref['risk']} r{ref['revision']} "
                          f"was uploaded on {since[:10]}",
                "commits": [
                    {"sha": c["sha"][:10], "date": c["commit"]["committer"]["date"],
                     "message": c["commit"]["message"].splitlines()[0]}
                    for c in commits[:10]
                ],
            }
            if (_ts(last) - _ts(since)).total_seconds() <= SAME_CHANGE_WINDOW_S:
                notes.append(
                    f"{len(commits)} commit(s) within a day of the upload, probably what was "
                    f"uploaded: last commit at {_hm(last)}, snap uploaded at {_hm(since)}"
                )
            elif what := irrelevant_changes(repo, sy, commits):
                notes.append(f"{reason['detail']}, but they change {what}")
            else:
                reasons.append(reason)
    else:
        notes.append(f"couldn't list the commits on {repo['default_branch']}")
    if sy.version and ref.get("version") and sy.version != ref["version"]:
        if repo_is_behind(sy.version, ref["version"]):
            notes.append(f"{ref['risk']} has {ref['version']}, but the repo declares the older "
                         f"{sy.version}: is there work that wasn't pushed?")
        else:
            reasons.append({
                "kind": "source",
                "detail": f"repo declares version {sy.version}, {ref['risk']} has {ref['version']}",
            })
    return reasons


def _version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", tag))


def _is_prerelease(tag: str) -> bool:
    return bool(re.search(r"(alpha|beta|rc|pre|dev)", tag, re.I))


def newer_tags(pinned: str, tags: list[str]) -> list[str]:
    """Tags that look like later releases than ``pinned`` (same prefix style, no pre-releases)."""
    prefix = re.match(r"^\D*", pinned).group(0)
    key = _version_key(pinned)
    if not key:
        return []
    out = [t for t in tags
           if t.startswith(prefix) and _version_key(t) > key
           and (_is_prerelease(pinned) or not _is_prerelease(t))]
    return sorted(out, key=_version_key, reverse=True)


def _ls_remote_tags(url: str) -> list[str] | None:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(["git", "ls-remote", "--tags", "--refs", url],
                              capture_output=True, text=True, timeout=60, env=env)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if proc.returncode != 0:
        return None
    return [l.split("refs/tags/", 1)[1] for l in proc.stdout.splitlines() if "refs/tags/" in l]


def upstream_reasons(sy, targets: list[dict], notes: list[str]) -> list[dict]:
    reasons = []
    since = min(t["uploaded"] for t in targets if t.get("uploaded"))
    for src in sy.remote_sources():
        label = f"part '{src.part}' ({src.url})"
        if src.type != "git":
            notes.append(f"{label}: {src.type} source not checked")
            continue
        if src.commit:
            notes.append(f"{label}: pinned to commit {src.commit[:10]}, not checked")
            continue
        if src.tag:
            tags = _ls_remote_tags(src.url)
            if tags is None:
                notes.append(f"{label}: couldn't list tags")
                continue
            newer = newer_tags(src.tag, tags)
            if newer:
                reasons.append({
                    "kind": "upstream", "part": src.part, "url": src.url,
                    "detail": f"part '{src.part}' pins {src.tag}; latest is {newer[0]}",
                    "pinned": src.tag, "newer": newer[:5],
                })
            continue
        # tracks a branch: we can only tell whether it moved on GitHub
        gh = repo_mod.parse_github(src.url)
        if not gh:
            notes.append(f"{label}: tracks a branch on a non-GitHub host, not checked")
            continue
        q = f"repos/{gh[0]}/{gh[1]}/commits?since={since}&per_page=100"
        if src.branch:
            q += f"&sha={src.branch}"
        code, out = repo_mod.run_gh(["api", q])
        if code == 0 and json.loads(out):
            n = len(json.loads(out))
            reasons.append({
                "kind": "upstream", "part": src.part, "url": src.url,
                "detail": f"part '{src.part}' tracks {src.branch or 'the default branch'}, "
                          f"which has {n}{'+' if n == 100 else ''} new commit(s) since {since[:10]}",
            })
        elif code != 0:
            notes.append(f"{label}: couldn't list commits")
    return reasons


def lacks_manifest(targets: list[dict] | None) -> bool:
    """Whether a published revision was seen to have no build manifest."""
    return any(t.get("security_method") == "contents" for t in targets or [])


def find_promotion(name: str, repo: dict, sy, channels: list[dict], revisions: dict[int, dict],
                   targets: list[dict]) -> list[dict] | None:
    """The newer revisions to promote when that alone would leave nothing to do, or None.

    Anything that couldn't be verified counts against promoting."""
    for after in newer_targets(channels, revisions, targets):
        notes: list[str] = []
        try:
            # one at a time for the source: each has its own version and upload time
            if (security_reasons(name, sy, after, False, notes)
                    or any(source_reasons(repo, sy, [t], notes) for t in after)
                    or upstream_reasons(sy, after, notes)):
                continue
        except Exception:  # can't vouch for it; the rebuild advice still stands
            continue
        if any("couldn't" in n for n in notes):
            continue
        return [{"arch": new["arch"], "revision": new["revision"], "version": new.get("version"),
                 "track": new["track"], "risk": new["risk"], "to_risk": old["risk"],
                 "from_version": old.get("version"), "uploaded": new["uploaded"],
                 "security_method": new.get("security_method")}
                for old, new in zip(targets, after) if new["revision"] != old["revision"]]
    return None


def check_snap(entry: dict, refresh: bool = False) -> dict:
    result = {"checked_at": _now(), "verdict": VERDICT_UNKNOWN, "reasons": [], "notes": [],
              "targets": []}
    notes = result["notes"]
    repo = entry.get("repo") or {}
    if entry.get("status") != "ok":
        notes.append(f"discovery status is {entry.get('status')!r}; fix the repo first")
        return result

    # the channel map may have moved since discovery
    try:
        info = store.public_info(entry["name"])
        channels = info.channels if info else store.private_channels(entry["name"])
        entry["channels"] = [c.__dict__ for c in channels]
    except store.StoreError as e:
        notes.append(f"using the channel map from discovery: {e}")
    try:
        revs = store.revisions(entry["name"])
    except store.StoreError as e:
        notes.append(str(e))
        revs = {}
    targets = reference_targets(entry.get("channels", []), revs)

    def summarize_targets() -> list[dict]:
        return [{k: t.get(k) for k in ("track", "risk", "arch", "revision", "version",
                                       "uploaded", "security_method")} for t in targets]

    result["targets"] = summarize_targets()
    if not targets:
        result["verdict"] = VERDICT_UNPUBLISHED
        return result
    if not any(t.get("uploaded") for t in targets):
        notes.append("couldn't determine when the published revisions were uploaded")
        return result

    code, text = _read_yaml(repo, repo["default_branch"])
    if code != 0:
        notes.append(f"couldn't read {repo['snapcraft_yaml']}: {text.strip()[:200]}")
        return result
    try:
        sy = snapcraft_yaml.parse(text)
    except Exception as e:
        notes.append(f"couldn't parse {repo['snapcraft_yaml']}: {e}")
        return result

    published = targets[0].get("version")
    if sy.version and published and repo_is_behind(sy.version, published):
        result["repo_behind"] = sy.version  # building from the repo would be a downgrade

    reasons = result["reasons"]
    for step in (lambda: security_reasons(entry["name"], sy, targets, refresh, notes),
                 lambda: source_reasons(repo, sy, targets, notes),
                 lambda: upstream_reasons(sy, targets, notes)):
        try:
            reasons.extend(step())
        except Exception as e:  # one failing signal shouldn't hide the others
            notes.append(f"check failed: {type(e).__name__}: {e}")
    result["targets"] = summarize_targets()

    kinds = {r["kind"] for r in reasons}
    if any(r.get("urgency") == "now" for r in reasons):
        result["verdict"] = VERDICT_REBUILD
    elif kinds - {"security"}:
        result["verdict"] = VERDICT_UPDATE
    elif kinds:
        result["verdict"] = VERDICT_LATER
    elif not any(n.startswith("check failed") for n in notes):
        result["verdict"] = VERDICT_OK
    if result["verdict"] in (VERDICT_REBUILD, VERDICT_UPDATE):
        promote = find_promotion(entry["name"], repo, sy, entry["channels"], revs, targets)
        if promote:
            result["verdict"], result["promote"] = VERDICT_PROMOTE, promote
    return result
