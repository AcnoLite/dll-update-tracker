"""Tests for scripts/binaries.py: PE version parsing, zips, Range reads, caching.

All binaries are built in memory; no network access.
"""

import io
import os
import re
import struct
import sys
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import binaries  # noqa: E402


def make_pe(version=(310, 4, 0, 0), with_key=True, padding=0):
    """Build the smallest PE that pe_file_version can read: one .rsrc section."""
    a, b, c, d = version
    rsrc = b""
    if with_key:
        rsrc += b"\0" * 6 + "VS_VERSION_INFO".encode("utf-16-le") + b"\0\0" * 2
    rsrc += struct.pack("<IIIIII", 0xFEEF04BD, 0x00010000, (a << 16) | b, (c << 16) | d, 0, 0)

    pe_offset = 0x40
    section_table = pe_offset + 24
    rsrc_offset = section_table + 40 + padding
    dos = bytearray(64)
    dos[:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, pe_offset)
    coff = b"PE\0\0" + struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, 0, 0)
    section = b".rsrc\0\0\0" + struct.pack("<IIII", len(rsrc), 0x1000, len(rsrc), rsrc_offset) + b"\0" * 16
    return bytes(dos) + coff + section + b"\0" * padding + rsrc


def make_zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


class PeVersionTest(unittest.TestCase):
    def test_reads_file_version(self):
        self.assertEqual(binaries.pe_file_version(io.BytesIO(make_pe((2, 0, 2, 68)))), "2.0.2.68")

    def test_reads_version_without_utf16_key(self):
        self.assertEqual(binaries.pe_file_version(io.BytesIO(make_pe((1, 2, 3, 4), with_key=False))), "1.2.3.4")

    def test_rejects_non_pe(self):
        with self.assertRaises(binaries.BinaryError):
            binaries.pe_file_version(io.BytesIO(b"version https://git-lfs.github.com/spec/v1\n" + b"\0" * 64))

    def test_missing_version_resource(self):
        pe = bytearray(make_pe())
        sig = pe.find(b"\xbd\x04\xef\xfe")
        pe[sig:sig + 4] = b"\0\0\0\0"
        with self.assertRaises(binaries.BinaryError):
            binaries.pe_file_version(io.BytesIO(bytes(pe)))


class FakeRangeServer:
    """Answers SESSION.get with 206 slices of one in-memory file."""

    def __init__(self, data, extra_headers=None):
        self.data = data
        self.extra_headers = extra_headers or {}
        self.requests = 0
        self.urls = []

    def get(self, url, headers=None, **kwargs):
        self.requests += 1
        self.urls.append(url)
        start, end = map(int, re.prefixmatch(r"bytes=(\d+)-(\d+)", headers["Range"]).groups())
        resp = mock.Mock()
        resp.status_code = 206
        resp.url = url
        resp.content = self.data[start:end + 1]
        resp.headers = {"Content-Range": f"bytes {start}-{end}/{len(self.data)}", **self.extra_headers}
        return resp


class RemoteFileTest(unittest.TestCase):
    def test_reads_pe_over_range_requests(self):
        pe = make_pe((310, 9, 16, 0), padding=2_000_000)
        server = FakeRangeServer(pe)
        with mock.patch.object(binaries.net, "SESSION", server):
            raw, f = binaries.open_remote("https://example.test/nvngx_dlss.dll")
            self.assertEqual(binaries.pe_file_version(f), "310.9.16.0")
        # Only the headers and the resource section are read, not the 2 MB of padding.
        self.assertLess(raw.bytes_fetched, 600 * 1024)

    def test_reads_zip_member_over_range_requests(self):
        archive = make_zip({"bin/libxess.dll": make_pe((2, 0, 2, 68)), "readme.txt": b"hi"})
        with mock.patch.object(binaries.net, "SESSION", FakeRangeServer(archive)):
            _, f = binaries.open_remote("https://example.test/sdk.zip")
            found = binaries._versions_from_zip(lambda: f, re.compile(r".*\.dll"), "src", "k1", None)
        self.assertEqual(found["libxess.dll"]["version"], "2.0.2.68")

    def test_remote_pe_version_uses_last_modified_as_date(self):
        server = FakeRangeServer(make_pe((14, 44, 35211, 0)))
        original_get = server.get

        def get(url, headers=None, **kwargs):
            resp = original_get(url, headers=headers, **kwargs)
            resp.headers["Last-Modified"] = "Tue, 15 Apr 2025 10:00:00 GMT"
            return resp

        server.get = get
        with mock.patch.object(binaries.net, "SESSION", server):
            result = binaries.remote_pe_version("https://aka.ms/vs/17/release/vc_redist.x64.exe")
        self.assertEqual(result, {"version": "14.44.35211.0", "date": "2025-04-15"})

    def test_server_without_range_support_is_an_error(self):
        resp = mock.Mock(status_code=200)
        resp.raise_for_status.return_value = None
        session = mock.Mock()
        session.get.return_value = resp
        with mock.patch.object(binaries.net, "SESSION", session):
            with self.assertRaises(binaries.BinaryError):
                binaries.RemoteFile("https://example.test/file")
        # The probe is streamed and closed: a 200 body is never downloaded.
        self.assertTrue(session.get.call_args.kwargs["stream"])
        resp.close.assert_called_once()


class ZipTest(unittest.TestCase):
    def setUp(self):
        binaries._RUN_CACHE.clear()

    def test_backslash_paths_are_normalised(self):
        archive = make_zip({"bin\\x64\\dxcompiler.dll": make_pe((1, 9, 2609, 0)),
                            "bin\\x86\\dxcompiler.dll": make_pe((1, 9, 2609, 1))})
        found = binaries._versions_from_zip(lambda: io.BytesIO(archive), re.compile(r"bin/x64/.*\.dll"),
                                            "src", "k2", None)
        self.assertEqual(list(found), ["dxcompiler.dll"])
        self.assertEqual(found["dxcompiler.dll"]["version"], "1.9.2609.0")
        self.assertEqual(found["dxcompiler.dll"]["source"], "src:bin/x64/dxcompiler.dll")

    def test_dll_without_version_does_not_hide_its_siblings(self):
        # Reflex case: NvLowLatencyVk.dll ships without a version resource.
        unversioned = bytearray(make_pe())
        sig = unversioned.find(b"\xbd\x04\xef\xfe")
        unversioned[sig:sig + 4] = b"\0\0\0\0"
        archive = make_zip({"bin/x64/NvLowLatencyVk.dll": bytes(unversioned),
                            "bin/x64/sl.reflex.dll": make_pe((2, 14, 16, 0))})
        found = binaries._versions_from_zip(lambda: io.BytesIO(archive), re.compile(r"bin/x64/.*\.dll"),
                                            "src", "k4", None)
        self.assertEqual(list(found), ["sl.reflex.dll"])

    def test_same_archive_is_opened_once_per_run(self):
        archive = make_zip({"bin/x64/sl.reflex.dll": make_pe((2, 14, 16, 0))})
        opens = []

        def opener():
            opens.append(1)
            return io.BytesIO(archive)

        binaries._versions_from_zip(opener, re.compile(r".*\.dll"), "src", "k3", None)
        binaries._versions_from_zip(opener, re.compile(r".*\.dll"), "src", "k3", None)
        self.assertEqual(len(opens), 1)


class FetchDllVersionsTest(unittest.TestCase):
    TREE = {"tree": [
        {"type": "blob", "path": "lib/Windows_x86_64/rel/nvngx_dlss.dll", "sha": "aaa"},
        {"type": "blob", "path": "lib/Windows_x86_64/dev/nvngx_dlss.dll", "sha": "bbb"},
    ]}
    LOCATOR = {"type": "github-file", "repo": "NVIDIA/DLSS", "path_regex": r"lib/Windows_x86_64/rel/.*\.dll"}

    def test_unchanged_blob_is_not_downloaded(self):
        previous = {"nvngx_dlss.dll": {"version": "310.9.16.0", "date": "2026-10-16",
                                       "source": "github-file:x", "key": "blob:aaa"}}
        with mock.patch.object(binaries.net, "github_json", return_value=self.TREE), \
             mock.patch.object(binaries, "_github_file_version", side_effect=AssertionError("downloaded")):
            found, errors = binaries.fetch_dll_versions([self.LOCATOR], previous)
        self.assertEqual(errors, [])
        self.assertEqual(found["nvngx_dlss.dll"]["version"], "310.9.16.0")

    def test_changed_blob_is_read_again(self):
        previous = {"nvngx_dlss.dll": {"version": "310.4.0.0", "key": "blob:old", "source": "github-file:x"}}
        with mock.patch.object(binaries.net, "github_json", side_effect=[self.TREE, [{"commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}]]), \
             mock.patch.object(binaries, "_github_file_version", return_value=("310.9.16.0", 1024)):
            found, _ = binaries.fetch_dll_versions([self.LOCATOR], previous)
        self.assertEqual(found["nvngx_dlss.dll"]["version"], "310.9.16.0")
        self.assertEqual(found["nvngx_dlss.dll"]["date"], "2026-11-01")
        self.assertEqual(found["nvngx_dlss.dll"]["key"], "blob:aaa")

    def test_failure_keeps_previous_versions(self):
        previous = {"nvngx_dlss.dll": {"version": "310.4.0.0", "key": "blob:old",
                                       "source": "github-file:NVIDIA/DLSS/x"}}
        with mock.patch.object(binaries.net, "github_json", side_effect=RuntimeError("rate limited")):
            found, errors = binaries.fetch_dll_versions([self.LOCATOR], previous)
        self.assertEqual(found["nvngx_dlss.dll"]["version"], "310.4.0.0")
        self.assertEqual(len(errors), 1)
        self.assertIn("rate limited", errors[0])

    def test_no_match_is_reported(self):
        locator = dict(self.LOCATOR, path_regex=r"nothing/.*\.dll")
        with mock.patch.object(binaries.net, "github_json", return_value=self.TREE):
            found, errors = binaries.fetch_dll_versions([locator], {})
        self.assertEqual(found, {})
        self.assertEqual(len(errors), 1)

    def test_url_archive_substitutes_the_entry_version(self):
        archive = make_zip({"RenderDoc_1.47_64/renderdoc.dll": make_pe((1, 47, 0, 0)),
                            "RenderDoc_1.47_64/Qt5Core.dll": make_pe((5, 15, 0, 0))})
        server = FakeRangeServer(archive)
        locator = {"type": "url-archive", "url": "https://renderdoc.org/stable/{version}/RenderDoc_{version}_64.zip",
                   "path_regex": r"RenderDoc_[^/]+/renderdoc\.dll"}
        with mock.patch.object(binaries.net, "SESSION", server):
            found, errors = binaries.fetch_dll_versions([locator], {}, version="1.47")
        self.assertEqual(errors, [])
        self.assertEqual(found["renderdoc.dll"]["version"], "1.47.0.0")
        self.assertTrue(found["renderdoc.dll"]["key"].startswith("url:https://renderdoc.org/stable/1.47/RenderDoc_1.47_64.zip|"))

    def test_replaced_url_archive_is_read_again(self):
        # A vendor "latest.zip" keeps its URL: the ETag tells the files apart.
        locator = {"type": "url-archive", "url": "https://vendor.test/latest.zip", "path_regex": r".*\.dll"}
        old = make_zip({"sdk.dll": make_pe((1, 0, 0, 0))})
        new = make_zip({"sdk.dll": make_pe((2, 0, 0, 0))})
        binaries._RUN_CACHE.clear()
        with mock.patch.object(binaries.net, "SESSION", FakeRangeServer(old, {"ETag": '"v1"'})):
            first, _ = binaries.fetch_dll_versions([locator], {})
        binaries._RUN_CACHE.clear()
        with mock.patch.object(binaries.net, "SESSION", FakeRangeServer(new, {"ETag": '"v2"'})):
            second, errors = binaries.fetch_dll_versions([locator], first)
        self.assertEqual(errors, [])
        self.assertEqual(second["sdk.dll"]["version"], "2.0.0.0")

    def test_unchanged_url_archive_costs_only_the_probe(self):
        locator = {"type": "url-archive", "url": "https://vendor.test/latest.zip", "path_regex": r".*\.dll"}
        archive = make_zip({"sdk.dll": make_pe((1, 0, 0, 0))})
        binaries._RUN_CACHE.clear()
        with mock.patch.object(binaries.net, "SESSION", FakeRangeServer(archive, {"ETag": '"v1"'})):
            previous, _ = binaries.fetch_dll_versions([locator], {})
        binaries._RUN_CACHE.clear()
        server = FakeRangeServer(archive, {"ETag": '"v1"'})
        with mock.patch.object(binaries.net, "SESSION", server):
            found, _ = binaries.fetch_dll_versions([locator], previous)
        self.assertEqual(found, previous)
        self.assertEqual(server.requests, 1)

    def test_github_file_is_read_at_the_locator_ref(self):
        # The blob sha (the cache key) comes from the ref's tree: the bytes must too.
        tree = {"tree": [{"type": "blob", "path": "bin/sdk.dll", "sha": "ccc"}]}
        dated = [{"commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}]
        locator = {"type": "github-file", "repo": "o/r", "ref": "v2", "path_regex": r"bin/.*\.dll"}
        server = FakeRangeServer(make_pe((2, 0, 0, 0)))
        with mock.patch.object(binaries.net, "github_json", side_effect=[tree, dated]) as api, \
             mock.patch.object(binaries.net, "SESSION", server):
            found, errors = binaries.fetch_dll_versions([locator], {})
        self.assertEqual(errors, [])
        self.assertEqual(found["sdk.dll"]["version"], "2.0.0.0")
        self.assertEqual(server.urls[0], "https://raw.githubusercontent.com/o/r/v2/bin/sdk.dll")
        self.assertEqual(api.call_args_list[0].args[0], "/repos/o/r/git/trees/v2")
        self.assertEqual(api.call_args_list[1].kwargs["params"]["sha"], "v2")

    def test_url_template_without_version_is_reported(self):
        locator = {"type": "url-archive", "url": "https://x/{version}.zip", "path_regex": ".*"}
        found, errors = binaries.fetch_dll_versions([locator], {}, version=None)
        self.assertEqual(found, {})
        self.assertIn("{version}", errors[0])

    def test_widening_path_regex_reads_the_archive_again(self):
        # The previous run matched only sl.reflex.dll; the regex now also wants sl.pcl.dll.
        archive = make_zip({"bin/x64/sl.reflex.dll": make_pe((2, 14, 16, 0)),
                            "bin/x64/sl.pcl.dll": make_pe((2, 14, 16, 0))})
        old = {"type": "nuget", "package_id": "P", "path_regex": r"bin/x64/sl\.reflex\.dll"}
        new = dict(old, path_regex=r"bin/x64/sl\.(reflex|pcl)\.dll")
        previous = {"sl.reflex.dll": {"version": "2.14.16.0", "source": "nuget:P/1.0:bin/x64/sl.reflex.dll",
                                      "key": binaries._archive_key("nuget:p:1.0", old)}}
        binaries._RUN_CACHE.clear()
        with mock.patch.object(binaries, "latest_nuget_stable", return_value="1.0"), \
             mock.patch.object(binaries.net, "SESSION", FakeRangeServer(archive)):
            found, errors = binaries.fetch_dll_versions([new], previous)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(found), ["sl.pcl.dll", "sl.reflex.dll"])

    def test_unknown_locator_type_is_reported(self):
        found, errors = binaries.fetch_dll_versions([{"type": "ftp"}], {})
        self.assertEqual(found, {})
        self.assertIn("unknown", errors[0])


if __name__ == "__main__":
    unittest.main()
