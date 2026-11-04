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


def _commits(*dates):
    return json.dumps([{"sha": f"{i:040x}", "commit": {"committer": {"date": d}, "message": "m"}}
                       for i, d in enumerate(dates)])


def _source(monkeypatch, out):
    monkeypatch.setattr(checks.repo_mod, "run_gh", lambda args: (0, out))
    repo = {"owner": "o", "name": "n", "default_branch": "main"}
    sy = types.SimpleNamespace(version=None)
    targets = [{"risk": "stable", "revision": 5, "uploaded": "2026-10-27T20:04:26Z"}]
    return checks.source_reasons(repo, sy, targets)


def test_source_commit_soon_after_upload_warns(monkeypatch):
    [r] = _source(monkeypatch, _commits("2026-10-27T20:46:29Z"))
    assert r["warning"] == ("1 commit(s) after the upload: last commit at 2026-10-27 20:46 UTC, "
                            "snap uploaded at 2026-10-27 20:04 UTC")


def test_source_commit_long_after_upload_no_warning(monkeypatch):
    [r] = _source(monkeypatch, _commits("2026-11-02T09:00:00Z", "2026-10-27T20:46:29Z"))
    assert "warning" not in r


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
