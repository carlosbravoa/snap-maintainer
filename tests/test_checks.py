import json
import types

from snap_maintainer import archive, checks, debver, snapcraft_yaml, usn
from snap_maintainer.checks import newer_tags, reference_targets
from snap_maintainer.store import parse_revisions_table


def test_debver_compare():
    assert debver.compare("1.0", "1.0") == 0
    assert debver.compare("1.0~rc1", "1.0") < 0
    assert debver.compare("2:1.0", "1:9.9") > 0
    assert debver.compare("2.3.4-1ubuntu0.1~esm1", "2.3.4-1ubuntu0.1") < 0
    assert debver.compare("2.3.4-1build3", "2.3.4-1ubuntu0.1~esm1") < 0
    assert debver.compare("1.24.0-2ubuntu7.19", "1.24.0-2ubuntu7.9") > 0
    assert debver.compare("1.0a", "1.0+") < 0


PACKAGES = """\
Package: nginx
Version: 1.24.0-2ubuntu7
Depends: nginx-common (= 1.24.0-2ubuntu7), libc6 (>= 2.34), libssl3t64 (>= 3.0.0) | libssl-alt

Package: nginx-common
Source: nginx
Version: 1.24.0-2ubuntu7
Depends: debconf (>= 0.5) | debconf-2.0

Package: libssl3t64
Source: openssl (3.0.13-0ubuntu3)
Version: 3.0.13-0ubuntu3.1

Package: nginx
Version: 1.24.0-2ubuntu7.19
Depends: nginx-common (= 1.24.0-2ubuntu7), libc6 (>= 2.34), libssl3t64 (>= 3.0.0)

Package: nginx
Version: 1.24.0-2ubuntu7.5
Depends: something-old
"""


def test_closure_and_sources():
    index: dict = {}
    archive.parse_packages(PACKAGES, index)
    assert index["nginx"]["bin_version"] == "1.24.0-2ubuntu7.19"  # newest wins, in any order
    pkgs, missing = archive.closure(["nginx"], index, exclude={"libc6", "debconf"})
    assert pkgs == {"nginx", "nginx-common", "libssl3t64"}
    assert missing == []
    srcs = archive.sources_of(pkgs, index)
    assert srcs["openssl"]["version"] == "3.0.13-0ubuntu3"
    assert srcs["nginx"] == {"binaries": ["nginx", "nginx-common"], "version": "1.24.0-2ubuntu7.19"}


YAML = """
name: demo
base: core24
version: '1.2'
parts:
  app:
    plugin: nil
    source: .
    stage-packages:
      - libfoo1:amd64
      - on amd64: [only-amd64]
      - else: [not-amd64]
  lib:
    plugin: cmake
    source: https://github.com/example/lib.git
    source-tag: v1.2.0
  tarball:
    plugin: make
    source: https://example.com/x-1.0.tar.gz
"""


def test_snapcraft_yaml():
    sy = snapcraft_yaml.parse(YAML)
    assert sy.series == "noble"
    assert sy.stage_packages("amd64") == ["libfoo1", "only-amd64"]
    assert sy.stage_packages("arm64") == ["libfoo1", "not-amd64"]
    srcs = {s.part: s for s in sy.remote_sources()}
    assert srcs["lib"].type == "git" and srcs["lib"].tag == "v1.2.0"
    assert srcs["tarball"].type == "tarball"
    assert "app" not in srcs


def test_newer_tags():
    tags = ["v1.1.0", "v1.2.0", "v1.3.0", "v1.10.0", "v2.0.0-rc1", "1.9.9", "nightly"]
    assert newer_tags("v1.2.0", tags) == ["v1.10.0", "v1.3.0"]


OVAL = b"""<oval_definitions xmlns="http://oval.mitre.org/XMLSchema/oval-definitions-5">
<definitions>
<definition id="d1" class="patch"><metadata><title>USN-1-1 -- nginx vulnerabilities</title>
<advisory><severity>Medium</severity><issued date="2026-10-26T15:34:05Z" /></advisory></metadata>
<criteria><criterion test_ref="t1" comment="nginx source package in noble, is affected and has been fixed (note: '1.24.0-2ubuntu7.19')." /></criteria>
</definition>
<definition id="d2" class="patch"><metadata><title>LSN-0104-1 -- Kernel Live Patch</title>
<advisory><issued date="2024-06-10T07:15:31Z" /></advisory></metadata></definition>
</definitions></oval_definitions>"""


def test_parse_oval():
    assert usn.parse_oval(OVAL) == [{
        "usn": "USN-1-1", "title": "nginx vulnerabilities", "severity": "Medium",
        "issued": "2026-10-26T15:34:05Z", "sources": {"nginx": "1.24.0-2ubuntu7.19"},
    }]


def test_reference_targets_prefers_most_stable_per_arch():
    revs = parse_revisions_table(
        "Rev.    Uploaded              Arches    Version    Channels\n"
        "29      2026-10-16T12:30:34Z  arm64     0.9.1      latest/stable*\n"
        "28      2026-10-16T12:29:46Z  amd64     0.9.1      latest/stable*\n"
        "30      2026-10-20T00:00:00Z  amd64     1.0        latest/edge*\n"
    )
    channels = [
        {"track": "latest", "risk": "edge", "arch": "amd64", "revision": 30, "version": "1.0"},
        {"track": "latest", "risk": "stable", "arch": "amd64", "revision": 28, "version": "0.9.1"},
        {"track": "latest", "risk": "stable", "arch": "arm64", "revision": 29, "version": "0.9.1"},
    ]
    t = reference_targets(channels, revs)
    assert [(x["arch"], x["revision"], x["uploaded"]) for x in t] == [
        ("amd64", 28, "2026-10-16T12:29:46Z"), ("arm64", 29, "2026-10-16T12:30:34Z")]


def test_manifest_parse_staged():
    from snap_maintainer.manifests import parse_staged
    m = {"primed-stage-packages": ["git=1:2.43.0-1ubuntu7.3", "libfoo:amd64=1.0", "junk"]}
    assert parse_staged(m) == {"git": "1:2.43.0-1ubuntu7.3", "libfoo": "1.0"}


NOTICES = [
    {"usn": "USN-2-1", "title": "old", "severity": "Low", "issued": "2026-01-01T00:00:00Z",
     "sources": {"nginx": "1.24.0-2ubuntu7.5"}},
    {"usn": "USN-3-1", "title": "new", "severity": "Medium", "issued": "2026-10-26T00:00:00Z",
     "sources": {"nginx": "1.24.0-2ubuntu7.19"}},
    {"usn": "USN-4-1", "title": "esm", "severity": "Medium", "issued": "2026-10-26T00:00:00Z",
     "sources": {"openssl": "3.0.13-0ubuntu3.9~esm1"}},
]


def _index():
    index: dict = {}
    archive.parse_packages(PACKAGES, index)
    return index


def test_match_notices_exact_uses_staged_versions_not_dates():
    from snap_maintainer.checks import match_notices, staged_sources
    # staged before the old fix: both USNs apply, regardless of upload date
    srcs = staged_sources({"nginx": "1.24.0-2ubuntu7", "libssl3t64": "3.0.13-0ubuntu3"}, _index())
    assert srcs["nginx"]["staged"] == "1.24.0-2ubuntu7"
    notes: list = []
    hits = match_notices(NOTICES, srcs, None, "noble", notes)
    assert [h[0]["usn"] for h in hits] == ["USN-2-1", "USN-3-1"]
    assert any("USN-4-1" in n for n in notes)  # ESM-only fix becomes a note
    # staged with the newest fix: nothing applies
    srcs = staged_sources({"nginx": "1.24.0-2ubuntu7.19"}, _index())
    assert match_notices(NOTICES, srcs, None, "noble", []) == []


def test_match_notices_inferred_uses_upload_date():
    from datetime import datetime, timezone
    from snap_maintainer.checks import match_notices
    srcs = archive.sources_of({"nginx"}, _index())
    uploaded = datetime(2026, 10, 13, tzinfo=timezone.utc)
    assert [h[0]["usn"] for h in match_notices(NOTICES, srcs, uploaded, "noble", [])] == ["USN-3-1"]


REPO = {"owner": "o", "name": "n", "default_branch": "main", "snapcraft_yaml": "snap/snapcraft.yaml"}
BASE_YAML = "name: n\nversion: '1.0'\nwebsite: https://old\nparts: {app: {plugin: nil, source: .}}\n"


def _commits(*dates):
    return json.dumps([{"sha": f"{i:040x}", "parents": [{"sha": f"{i + 1:040x}"}],
                        "commit": {"committer": {"date": d}, "message": "m"}}
                       for i, d in enumerate(dates)])


def _source(monkeypatch, commits, changed=("src/main.c",), yaml=BASE_YAML, published=None,
            before=BASE_YAML, n=None):
    """source_reasons() for a snap uploaded on 2026-10-27, with gh faked."""
    def run_gh(args):
        path = next(a for a in args if a.startswith("repos/"))
        if "/compare/" in path:
            return 0, json.dumps({"n": n or len(changed), "files": list(changed)})
        if "/contents/" in path:
            return 0, before
        return 0, commits
    monkeypatch.setattr(checks.repo_mod, "run_gh", run_gh)
    targets = [{"risk": "stable", "revision": 5, "uploaded": "2026-10-27T20:04:26Z",
                "version": published}]
    notes: list = []
    return checks.source_reasons(REPO, snapcraft_yaml.parse(yaml), targets, notes), notes


LATER = _commits("2026-11-02T09:00:00Z", "2026-10-27T20:46:29Z")


def test_source_commit_soon_after_upload_is_a_note(monkeypatch):
    reasons, [note] = _source(monkeypatch, _commits("2026-10-27T20:46:29Z"))
    assert reasons == []
    assert note == ("1 commit(s) within a day of the upload, probably what was uploaded: last "
                    "commit at 2026-10-27 20:46 UTC, snap uploaded at 2026-10-27 20:04 UTC")


def test_source_commit_long_after_upload_counts(monkeypatch):
    [r], notes = _source(monkeypatch, LATER)
    assert r["detail"].startswith("2 commit(s)") and notes == []


def test_source_docs_and_tests_only_is_a_note(monkeypatch):
    # hello-nginx
    changed = [".gitignore", "AGENTS.md", "README.md", "docs/deploying.md", "tests/ec2.sh"]
    reasons, [note] = _source(monkeypatch, LATER, changed)
    assert reasons == [] and "only docs, tests, CI or store files" in note
    assert _source(monkeypatch, LATER, changed + ["src/a.c"])[0]
    # the file list is cut at 300, so it can't be trusted
    assert _source(monkeypatch, LATER, changed, n=300)[0]


def test_source_links_only_is_a_note(monkeypatch):
    # paint98
    changed = ["snap/snapcraft.yaml"]
    reasons, [note] = _source(monkeypatch, LATER, changed, BASE_YAML.replace("old", "new"))
    assert reasons == [] and "only links" in note
    assert _source(monkeypatch, LATER, changed, BASE_YAML + "confinement: strict\n")[0]


def test_source_version_direction(monkeypatch):
    # void-arcade: the published version is newer than the repo's
    reasons, [note] = _source(monkeypatch, "[]", published="2.1.1")
    assert reasons == [] and "wasn't pushed" in note
    [r], notes = _source(monkeypatch, "[]", published="0.9")
    assert r["detail"] == "repo declares version 1.0, stable has 0.9" and notes == []
    assert _source(monkeypatch, "[]", published="abc123")[0]  # can't be ordered


def test_affects_snap_respects_what_parts_package():
    sy = snapcraft_yaml.parse("parts: {a: {plugin: dump, source: docs/site}, b: {source: .}}")
    assert checks.affects_snap("docs/site/index.html", sy)
    assert not checks.affects_snap("docs/other.md", sy)
    assert checks.affects_snap("src/docs/help.md", sy)
    whole = snapcraft_yaml.parse("parts: {a: {plugin: dump, source: ./}}")
    assert checks.affects_snap("README.md", whole)


def test_parse_details():
    d = usn.parse_details({"summary": "Crash\nin it", "cves_ids": ["CVE-2", "CVE-1"],
        "release_packages": {"noble": [
            {"name": "gcc-14", "is_source": True, "is_visible": None, "source_link": None},
            {"name": "gcc-14", "is_source": False, "is_visible": True,
             "source_link": "https://launchpad.net/ubuntu/+source/gcc-14"},
            {"name": "libgomp1", "is_source": False, "is_visible": False,
             "source_link": "https://launchpad.net/ubuntu/+source/gcc-14"}]}})
    assert d == {"summary": "Crash in it", "cves": ["CVE-1", "CVE-2"],
                 "listed": {"noble": {"gcc-14": ["gcc-14"]}}}


def test_notice_covers():
    shipped = {"libgomp1": ["usr/lib/libgomp.so.1"], "gcc-14": ["usr/bin/gcc-14"],
               "nghttp2": ["usr/share/doc/nghttp2/copyright"], "libnghttp2-14": ["usr/lib/libng.so"]}
    assert checks.notice_covers(["libgomp1"], ["libgomp1"], shipped, None) is True
    assert checks.notice_covers(["libgomp1"], ["gcc-14"], shipped, None) is False
    # a metapackage stands in for the library, so it says nothing
    assert checks.notice_covers(["libnghttp2-14"], ["nghttp2"], shipped, None) is None
    assert checks.notice_covers(["libgomp1"], [], shipped, None) is None
    # named and staged, but dropped from the snap
    assert checks.notice_covers(["libgomp1", "gcc-14"], ["gcc-14"], shipped,
                                ["usr/lib/libgomp.so.1"]) is False


def test_urgency():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    r = {"severity": "Medium", "source": "nginx", "binaries": ["nginx"], "covers": True,
         "listed": ["nginx"], "issued": "2026-12-01T00:00:00Z"}

    def level(roots=(), **kw):
        return checks.urgency({**r, **kw}, set(roots), now)[0]

    assert level() == "later"
    assert level(["nginx"]) == "now"
    assert level(severity="High") == "now"
    assert level(issued="2026-10-01T00:00:00Z") == "now"
    # the notice names other packages: never urgent by age or staging, only by severity
    assert level(["nginx"], covers=False, issued="2026-10-01T00:00:00Z") == "later"
    assert level(covers=False, severity="Critical") == "now"


def test_details_failure_keeps_the_notice(monkeypatch):
    def boom(*a, **k):
        raise OSError("offline")
    monkeypatch.setattr(usn, "details", boom)
    reasons = [{"usn": "USN-1-1", "source": "nginx", "binaries": ["nginx"], "arches": ["amd64"]}]
    notes: list = []
    checks.add_details(reasons, "noble", {"amd64": None}, False, notes)
    assert reasons[0]["covers"] is None and "USN-1-1" in notes[0]


def test_verdicts(monkeypatch):
    target = {"track": "latest", "risk": "stable", "arch": "amd64", "revision": 1,
              "version": "1.0", "released_at": "2026-10-27T20:04:26Z"}
    monkeypatch.setattr(checks.store, "public_info",
                        lambda n: types.SimpleNamespace(channels=[types.SimpleNamespace(**target)]))
    monkeypatch.setattr(checks.store, "revisions", lambda n: {})
    monkeypatch.setattr(checks.repo_mod, "run_gh", lambda a: (0, BASE_YAML))
    monkeypatch.setattr(checks, "upstream_reasons", lambda *a: [])

    def verdict(security, source):
        monkeypatch.setattr(checks, "security_reasons", lambda *a: [
            {"kind": "security", "urgency": u} for u in security])
        monkeypatch.setattr(checks, "source_reasons", lambda *a: [{"kind": "source"}] * source)
        return checks.check_snap({"name": "n", "status": "ok", "repo": REPO})["verdict"]

    assert verdict(["later", "now"], 1) == checks.VERDICT_REBUILD
    assert verdict(["later"], 1) == checks.VERDICT_UPDATE
    assert verdict(["later"], 0) == checks.VERDICT_LATER
    assert verdict([], 0) == checks.VERDICT_OK


LISTING = """\
drwxr-xr-x root/root                49 2026-10-13 13:08 squashfs-root
drwxr-xr-x root/root                 3 2026-10-13 13:08 squashfs-root/meta
-rw-r--r-- root/root              2747 2026-10-13 13:08 squashfs-root/meta/snap.yaml
-rwxr-xr-x root/root              1234 2026-10-13 09:48 squashfs-root/snap/command-chain/run
-rw-r--r-- root/root            667864 2025-09-23 13:26 squashfs-root/usr/lib/x86_64-linux-gnu/libssh.so.4.9.6
lrwxrwxrwx root/root                16 2025-09-23 13:26 squashfs-root/usr/lib/x86_64-linux-gnu/libssh.so.4 -> libssh.so.4.9.6
-rwxr-xr-x root/root           1234567 2025-07-02 16:23 squashfs-root/usr/sbin/nginx
-rw-r--r-- root/root                 1 2026-10-13 13:08 squashfs-root/www/hello world.html
"""


def test_parse_listing_keeps_files_and_symlinks_only():
    from snap_maintainer.manifests import parse_listing
    assert parse_listing(LISTING) == [
        "usr/lib/x86_64-linux-gnu/libssh.so.4.9.6",
        "usr/lib/x86_64-linux-gnu/libssh.so.4",
        "usr/sbin/nginx",
        "www/hello world.html",
    ]


def test_parse_creation_time():
    from datetime import datetime
    from snap_maintainer.manifests import parse_creation_time
    stamp = parse_creation_time("Found a valid SQUASHFS 4:0 superblock on x.snap.\n"
                                "Creation or last append time Tue Oct 13 13:08:10 2026\n")
    assert datetime.fromisoformat(stamp).utcoffset() is not None
    assert parse_creation_time("no such line") is None


def test_parse_contents_collects_wanted_packages_only():
    lines = [
        "bin/archdetect                                      admin/ubiquity",
        "usr/lib/x86_64-linux-gnu/libX11.so.6                libs/libx11-6",
        "usr/lib/x86_64-linux-gnu/libX11.so.6.4.0            libs/libx11-6",
        "usr/share/doc/libx11-6/copyright                    libs/libx11-6,universe/libs/libx11-6-dbg",
        "garbage line",
    ]
    wanted = {"libx11-6": [], "libx11-6-dbg": []}
    archive.parse_contents(lines, wanted)
    assert wanted["libx11-6"] == ["usr/lib/x86_64-linux-gnu/libX11.so.6",
                                  "usr/lib/x86_64-linux-gnu/libX11.so.6.4.0",
                                  "usr/share/doc/libx11-6/copyright"]
    assert wanted["libx11-6-dbg"] == ["usr/share/doc/libx11-6/copyright"]


SHIPPED = {
    "libx11-6": ["usr/lib/x86_64-linux-gnu/libX11.so.6", "usr/share/doc/libx11-6/copyright"],
    "libx11-data": ["usr/share/doc/libx11-data/copyright"],
    "nginx": ["usr/sbin/nginx"],
}


def test_in_snap():
    from snap_maintainer.checks import in_snap
    files = ["usr/sbin/nginx", "lib/other.so"]
    assert in_snap(["nginx"], SHIPPED, files) is True
    # removed at prime (e.g. the gpu extension's cleanup): not in the snap
    assert in_snap(["libx11-6"], SHIPPED, files) is False
    # only files snapcraft never primes, or not in the index: can't tell
    assert in_snap(["libx11-data"], SHIPPED, files) is None
    assert in_snap(["unknown-pkg"], SHIPPED, files) is None
    # one present binary is enough for the source
    assert in_snap(["libx11-data", "nginx"], SHIPPED, files) is True
    # moved under a prefix by `organize`
    assert in_snap(["libx11-6"], SHIPPED, ["mesa-2404/usr/lib/x86_64-linux-gnu/libX11.so.6"]) is True
    assert in_snap(["libx11-6"], SHIPPED, ["usr/lib/x86_64-linux-gnu/libX11.so.6.4.0"]) is False


def test_drop_absent_notes_packages_missing_from_snap(monkeypatch):
    from snap_maintainer.checks import drop_absent
    monkeypatch.setattr(archive, "package_files", lambda series, arch, pkgs, refresh=False:
                        {p: SHIPPED[p] for p in pkgs if p in SHIPPED})
    sources = {"nginx": {"binaries": ["nginx"]}, "libx11": {"binaries": ["libx11-6", "libx11-data"]}}
    hits = [(NOTICES[1], "nginx", "1"), (NOTICES[2], "libx11", "2")]
    notes: list = []
    kept = drop_absent(hits, sources, ["usr/sbin/nginx"], "noble", "amd64", False, notes)
    assert [src for _, src, _ in kept] == ["nginx"]
    assert len(notes) == 1 and notes[0].startswith("USN-4-1 (libx11): none of its files are in the snap")


def test_match_notices_build_time_counts_notices_before_upload():
    from datetime import datetime, timezone
    from snap_maintainer.checks import match_notices
    srcs = archive.sources_of({"nginx"}, _index())
    # built before USN-2-1 was issued, uploaded after it: the build can't have the fix
    built = datetime(2025, 12, 31, tzinfo=timezone.utc)
    assert [h[0]["usn"] for h in match_notices(NOTICES, srcs, built, "noble", [])] == ["USN-2-1", "USN-3-1"]


def _promotion(monkeypatch, channels, clean, note=None):
    """check_snap() where only the revisions in ``clean`` have nothing pending."""
    chans = [types.SimpleNamespace(track="latest", risk=risk, arch=arch, revision=rev,
                                   version="1.0", released_at="2026-10-27T20:04:26Z")
             for risk, arch, rev in channels]
    monkeypatch.setattr(checks.store, "public_info", lambda n: types.SimpleNamespace(channels=chans))
    monkeypatch.setattr(checks.store, "revisions", lambda n: {})
    monkeypatch.setattr(checks.repo_mod, "run_gh", lambda a: (0, BASE_YAML))
    monkeypatch.setattr(checks, "upstream_reasons", lambda *a: [])
    monkeypatch.setattr(checks, "source_reasons", lambda *a: [])

    def security(name, sy, targets, refresh, notes):
        if note:
            notes.append(note)
        return [{"kind": "security", "urgency": "now"} for t in targets if t["revision"] not in clean]
    monkeypatch.setattr(checks, "security_reasons", security)
    res = checks.check_snap({"name": "n", "status": "ok", "repo": REPO})
    return res["verdict"], [(p["arch"], p["revision"], p["risk"], p["to_risk"])
                            for p in res.get("promote", [])]


def test_promote_a_clean_newer_revision(monkeypatch):
    chans = [("stable", "amd64", 6), ("edge", "amd64", 7)]
    assert _promotion(monkeypatch, chans, {7}) == (
        checks.VERDICT_PROMOTE, [("amd64", 7, "edge", "stable")])
    assert _promotion(monkeypatch, chans, set()) == (checks.VERDICT_REBUILD, [])
    assert _promotion(monkeypatch, chans, {6, 7}) == (checks.VERDICT_OK, [])
    # an older revision left behind in edge is never suggested
    assert _promotion(monkeypatch, [("stable", "amd64", 6), ("edge", "amd64", 5)], {5}) == (
        checks.VERDICT_REBUILD, [])


def test_promote_prefers_the_most_stable_clean_channel(monkeypatch):
    chans = [("stable", "amd64", 6), ("candidate", "amd64", 7), ("edge", "amd64", 8)]
    assert _promotion(monkeypatch, chans, {7, 8})[1] == [("amd64", 7, "candidate", "stable")]
    assert _promotion(monkeypatch, chans, {8})[1] == [("amd64", 8, "edge", "stable")]


def test_promote_must_fix_every_arch(monkeypatch):
    chans = [("stable", "amd64", 6), ("stable", "arm64", 5), ("edge", "amd64", 7)]
    assert _promotion(monkeypatch, chans, {7}) == (checks.VERDICT_REBUILD, [])
    assert _promotion(monkeypatch, chans, {5, 7})[1] == [("amd64", 7, "edge", "stable")]


def test_promote_needs_a_complete_check(monkeypatch):
    chans = [("stable", "amd64", 6), ("edge", "amd64", 7)]
    assert _promotion(monkeypatch, chans, {7}, "amd64 r7: couldn't inspect the published snap") == (
        checks.VERDICT_REBUILD, [])
