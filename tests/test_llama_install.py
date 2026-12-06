"""Tests for utils/llama_install.py: install llama.cpp from the setup page, into the project's bin/ only.

Asset matching runs against tests/fixtures/llama_release_reconstructed.json. That file is NOT a saved API response:
its asset names follow llama.cpp's own release workflow (release-publish.yml), and its sizes and digests are made up
(see its "_provenance"). Downloads are faked (no network); archives are real zip / tar.gz files built here, so
extraction, checksum and size checks run for real. The machine (OS, chip, GPU, PATH) is always pinned (rule 2).
"""
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
import unittest
import unittest.mock
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "utils"))
import llama_install as li  # noqa: E402

RELEASE = json.loads((HERE / "fixtures" / "llama_release_reconstructed.json").read_text(encoding="utf-8"))
FAKE = str(HERE / "fake_llama_server.py")


def names(p):
    return [a["name"] for a in p["assets"]]


class TestPlan(unittest.TestCase):
    """Which release archive fits this machine: CUDA for NVIDIA, Vulkan for other GPUs, else CPU."""

    CASES = [
        ("Windows", "AMD64", "nvidia", "cuda", ["llama-b7777-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip"]),
        ("Windows", "ARM64", "nvidia", "cuda", ["llama-b7777-bin-win-cuda-13.4-arm64.zip", "cudart-llama-bin-win-cuda-13.4-arm64.zip"]),
        ("Windows", "AMD64", "gpu", "vulkan", ["llama-b7777-bin-win-vulkan-x64.zip"]),
        ("Windows", "AMD64", "none", "cpu", ["llama-b7777-bin-win-cpu-x64.zip"]),
        ("Windows", "ARM64", "none", "cpu", ["llama-b7777-bin-win-cpu-arm64.zip"]),
        ("Linux", "x86_64", "nvidia", "cuda", ["llama-b7777-bin-ubuntu-cuda-12.8-x64.tar.gz",
                                               "cudart-llama-b7777-bin-ubuntu-cuda-12.8-x64.tar.gz"]),
        ("Linux", "aarch64", "nvidia", "cuda", ["llama-b7777-bin-ubuntu-cuda-13.4-arm64.tar.gz",
                                                "cudart-llama-b7777-bin-ubuntu-cuda-13.4-arm64.tar.gz"]),
        ("Linux", "x86_64", "gpu", "vulkan", ["llama-b7777-bin-ubuntu-vulkan-x64.tar.gz"]),
        ("Linux", "x86_64", "none", "cpu", ["llama-b7777-bin-ubuntu-x64.tar.gz"]),
        ("Linux", "aarch64", "none", "cpu", ["llama-b7777-bin-ubuntu-arm64.tar.gz"]),
    ]

    def test_each_machine_gets_its_build(self):
        for system, machine, gpu, kind, expect in self.CASES:
            with self.subTest(system=system, machine=machine, gpu=gpu):
                p = li.plan(RELEASE, system, machine, gpu)
                self.assertEqual((p.get("kind"), names(p)), (kind, expect), p)
                self.assertEqual(p["tag"], "b7777")

    def test_oldest_cuda_major_is_preferred_because_it_needs_the_oldest_driver(self):
        p = li.plan(RELEASE, "Windows", "AMD64", "nvidia")
        self.assertIn("cuda-12.4", names(p)[0])

    def test_cuda_build_must_not_be_newer_than_the_driver_supports(self):
        """nvidia-smi reports the newest CUDA the driver runs ("CUDA Version: 12.4"). A newer build would not start."""
        cases = [
            ("Windows", "AMD64", "12.4", "llama-b7777-bin-win-cuda-12.4-x64.zip"),
            ("Windows", "AMD64", "13.0", "llama-b7777-bin-win-cuda-12.4-x64.zip"),     # oldest that fits
            ("Linux", "x86_64", "12.8", "llama-b7777-bin-ubuntu-cuda-12.8-x64.tar.gz"),
            ("Linux", "x86_64", "13.5", "llama-b7777-bin-ubuntu-cuda-12.8-x64.tar.gz"),
        ]
        for system, machine, driver, expect in cases:
            with self.subTest(system=system, driver=driver):
                p = li.plan(RELEASE, system, machine, "nvidia", cuda_max=driver)
                self.assertEqual((p["kind"], names(p)[0]), ("cuda", expect))

    def test_a_driver_too_old_for_every_cuda_build_gets_vulkan_and_is_told_why(self):
        p = li.plan(RELEASE, "Linux", "x86_64", "nvidia", cuda_max="12.4")      # this release's Linux CUDA: 12.8, 13.4
        self.assertEqual((p["kind"], names(p)), ("vulkan", ["llama-b7777-bin-ubuntu-vulkan-x64.tar.gz"]))
        self.assertIn("12.4", p["why"])
        self.assertIn("12.8", p["why"])
        self.assertIn("update", p["why"].lower())
        p = li.plan(RELEASE, "Windows", "ARM64", "nvidia", cuda_max="12.6")      # arm64 has only CUDA 13.4
        self.assertEqual(p["kind"], "vulkan")

    def test_an_unknown_driver_cuda_version_keeps_the_oldest_build_and_says_so(self):
        p = li.plan(RELEASE, "Windows", "AMD64", "nvidia", cuda_max="")
        self.assertEqual(names(p)[0], "llama-b7777-bin-win-cuda-12.4-x64.zip")
        self.assertIn("not known", p["why"])

    def test_installer_passes_the_drivers_cuda_version_on(self):
        rel = json.loads(json.dumps(RELEASE))
        seen = {}
        real = li.plan

        def spy(*a, **kw):
            seen.update(kw)
            return real(*a, **kw)
        inst = li.Installer(bin_dir=Path(tempfile.mkdtemp()), system="Linux", machine="x86_64", gpu_kind=lambda: "nvidia",
                            cuda_max=lambda: "12.4", find=lambda: "", which=lambda n: "", fetch_json=lambda u: rel,
                            fetch_file=lambda *a, **k: None, version=fake_version)
        self.addCleanup(shutil.rmtree, inst.bin, True)
        with unittest.mock.patch.object(li, "plan", spy):
            inst.start()
            for _ in range(200):
                if inst.status()["state"] not in ("checking", "downloading", "verifying", "installing", "idle"):
                    break
                time.sleep(0.01)
        self.assertEqual(seen.get("cuda_max"), "12.4")

    def test_cpu_can_be_asked_for(self):
        self.assertEqual(names(li.plan(RELEASE, "Linux", "x86_64", "nvidia", "cpu")), ["llama-b7777-bin-ubuntu-x64.tar.gz"])

    def test_never_picks_builds_for_other_hardware(self):
        avoid = ("android", "snapdragon", "rocm", "sycl", "openvino", "s390x", "xcframework", "opencl", "-ui.", "macos")
        for system, machine, gpu, _, _ in self.CASES:
            for a in li.plan(RELEASE, system, machine, gpu)["assets"]:
                self.assertFalse(any(x in a["name"] for x in avoid), a["name"])

    def test_cuda_without_its_runtime_archive_falls_back_to_vulkan(self):
        rel = dict(RELEASE, assets=[a for a in RELEASE["assets"] if not a["name"].startswith("cudart-")])
        p = li.plan(rel, "Windows", "AMD64", "nvidia")
        self.assertEqual(p["kind"], "vulkan")
        self.assertIn("CUDA", p["why"])

    def test_mac_and_unknown_chips_get_no_download(self):
        self.assertIn("error", li.plan(RELEASE, "Darwin", "arm64", "apple"))
        p = li.plan(RELEASE, "Linux", "riscv64", "none")
        self.assertIn("riscv64", p["error"])

    def test_a_release_without_a_matching_build_says_so(self):
        p = li.plan({"tag_name": "b1", "assets": []}, "Linux", "x86_64", "none")
        self.assertIn("error", p)

    def test_only_official_https_download_links_are_accepted(self):
        good = "https://github.com/ggml-org/llama.cpp/releases/download/b7777/llama-b7777-bin-ubuntu-x64.tar.gz"
        self.assertTrue(li.download_url_ok(good))
        for bad in (good.replace("https", "http"), good.replace("ggml-org", "evil"), "https://evil.example/x.zip",
                    "https://github.com.evil.example/ggml-org/llama.cpp/releases/download/b1/x.zip",
                    "https://github.com/ggml-org/llama.cpp/archive/x.zip"):
            self.assertFalse(li.download_url_ok(bad), bad)
        rel = {"tag_name": "b1", "assets": [dict(RELEASE["assets"][3], browser_download_url="https://evil.example/x.tar.gz")]}
        self.assertIn("error", li.plan(rel, "Linux", "x86_64", "none"), "a listing pointing elsewhere is not used")

    def test_redirects_may_only_go_to_github_over_https(self):
        self.assertTrue(li.redirect_ok("https://release-assets.githubusercontent.com/github-production-release-asset/1"))
        self.assertTrue(li.redirect_ok("https://objects.githubusercontent.com/x"))
        for bad in ("http://objects.githubusercontent.com/x", "https://evil.example/x", "https://githubusercontent.com.evil.example/x"):
            self.assertFalse(li.redirect_ok(bad), bad)


def tar_bytes(top, files, links=(), mode=0o755):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{top}/{name}" if top else name)
            info.size, info.mode = len(data), mode
            tf.addfile(info, io.BytesIO(data))
        for name, target in links:
            info = tarfile.TarInfo(f"{top}/{name}" if top else name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tf.addfile(info)
    return buf.getvalue()


def zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def fake_version(argv, timeout=60):
    """Stands in for running `llama-server --version`: a file starting FAKE-OK works, anything else does not."""
    try:
        data = Path(argv[0]).read_bytes()
    except OSError as e:
        return False, str(e)
    if data.startswith(b"FAKE-OK"):
        return True, "version: 4242 (abc1234)\nbuilt with fake-cc"
    return False, "error while loading shared libraries: libvulkan.so.1: cannot open shared object file"


class InstallBase(unittest.TestCase):
    system, machine, gpu = "Linux", "x86_64", "none"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = self.tmp / "proj"
        (self.project / "models").mkdir(parents=True)
        (self.project / "models" / "keep.gguf").write_bytes(b"model")
        self.bin = self.project / "bin"
        self.archives = {}               # url -> bytes served by the fake download
        self.release = json.loads(json.dumps(RELEASE))
        self.found = ""                  # what find_llama_server() returns after the install
        self.paths = {}                  # PATH: name -> path
        self.ran = []
        self.inst = self.make()

    def make(self, **kw):
        args = dict(bin_dir=self.bin, system=self.system, machine=self.machine, gpu_kind=lambda: self.gpu,
                    find=self.find, which=lambda n: self.paths.get(n, ""), fetch_json=self.fetch_json,
                    fetch_text=self.fetch_text, fetch_file=self.fetch_file, version=fake_version, run=self.run_brew)
        args.update(kw)
        return li.Installer(**args)

    # The real shape (llama.cpp's make-release.yml / release-publish.yml): /releases/latest is the stable vX.Y release,
    # whose only asset is nightly-tag.txt naming the bNNNN release that holds the binaries. bNNNN releases are
    # prereleases, so /releases/latest never returns them.
    STABLE = {"tag_name": "v0.8.0", "prerelease": False, "assets": [{
        "name": "nightly-tag.txt", "size": 6, "digest": None, "content_type": "text/plain",
        "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/v0.8.0/nightly-tag.txt"}]}

    def stable_points_to(self, tag="b7777"):
        self.api = {li.LATEST_RELEASE: self.STABLE, li.RELEASE_BY_TAG.format(tag="b7777"): self.release}
        self.texts = {self.STABLE["assets"][0]["browser_download_url"]: tag + "\n"}

    def find(self):
        """As hardware.find_llama_server: a copy found earlier in the lookup order (LLAMA_SERVER, PATH) wins over bin/."""
        if self.found:
            return self.found
        exe = self.bin / ("llama-server.exe" if self.system == "Windows" else "llama-server")
        return str(exe) if exe.is_file() else ""

    api = None                           # url -> JSON; None: /releases/latest is self.release (the old shape)
    texts = {}

    def fetch_json(self, url):
        self.asked = getattr(self, "asked", []) + [url]
        if self.api is None:
            self.assertEqual(url, li.LATEST_RELEASE)
            return self.release
        if url not in self.api:
            raise OSError(f"404 {url}")
        return self.api[url]

    def fetch_text(self, url):
        self.asked = getattr(self, "asked", []) + [url]
        return self.texts[url]

    def fetch_file(self, url, dest, on_progress=None):
        data = self.archives[url]
        for i in range(0, len(data), 1000):
            if on_progress:
                on_progress(i)
        Path(dest).write_bytes(data)

    def run_brew(self, argv, on_line):
        self.ran.append(list(argv))
        for line in ("==> Downloading llama.cpp", "==> Pouring llama.cpp"):
            on_line(line)
        return 0

    def serve(self, name, data, digest="auto"):
        """Put archive bytes behind the fixture asset `name` (and give it a matching size and digest)."""
        for a in self.release["assets"]:
            if a["name"] == name:
                a["size"] = len(data)
                a["digest"] = ("sha256:" + hashlib.sha256(data).hexdigest()) if digest == "auto" else digest
                self.archives[a["browser_download_url"]] = data
                return a
        raise KeyError(name)

    def wait(self, *states):
        for _ in range(400):
            s = self.inst.status()
            if s["state"] in states:
                return s
            time.sleep(0.02)
        self.fail(f"install never reached {states}: {self.inst.status()}")

    def snapshot(self):
        return {str(p.relative_to(self.project)) for p in self.project.rglob("*")}


class TestInstall(InstallBase):
    def test_linux_cpu_build_is_unpacked_into_bin_and_verified(self):
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz",
                   tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK", "libllama.so.0.0.1": b"lib", "LICENSE": b"MIT"},
                             links=[("libllama.so.0", "libllama.so.0.0.1")]))
        self.found = str(self.bin / "llama-server")
        self.assertEqual(self.inst.start()[0], 202)
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "done", s)
        self.assertTrue((self.bin / "llama-server").is_file())
        self.assertTrue((self.bin / "libllama.so.0.0.1").is_file())
        if os.name != "nt":
            self.assertTrue(os.access(self.bin / "llama-server", os.X_OK))
            self.assertEqual(os.readlink(self.bin / "libllama.so.0"), "libllama.so.0.0.1")
        self.assertIn("4242", s["version"])
        self.assertEqual(s["checksum"], "verified")
        self.assertEqual(s["kind"], "cpu")
        self.assertFalse(s.get("shadowed"))
        self.assertFalse((self.bin / li.STAGING).exists(), "the staging folder is removed")

    def test_windows_cuda_build_brings_its_runtime_dlls(self):
        self.system, self.machine, self.gpu = "Windows", "AMD64", "nvidia"
        self.inst = self.make()
        self.serve("llama-b7777-bin-win-cuda-12.4-x64.zip", zip_bytes({"llama-server.exe": b"FAKE-OK", "ggml-cuda.dll": b"d"}))
        self.serve("cudart-llama-bin-win-cuda-12.4-x64.zip", zip_bytes({"cudart64_12.dll": b"d", "cublas64_12.dll": b"d"}))
        self.found = str(self.bin / "llama-server.exe")
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "done", s)
        self.assertEqual(sorted(p.name for p in self.bin.iterdir()),
                         ["cublas64_12.dll", "cudart64_12.dll", "ggml-cuda.dll", "llama-server.exe"])
        self.assertEqual(s["kind"], "cuda")

    def test_the_stable_release_leads_to_its_binaries(self):
        """Regression (review on #3): /releases/latest is the stable vX.Y release with only nightly-tag.txt; the
        binaries are in the bNNNN prerelease it names. The installer must follow it, not report "no build"."""
        self.stable_points_to("b7777")
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}))
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "done", s)
        self.assertEqual(self.asked[:3], [li.LATEST_RELEASE, self.STABLE["assets"][0]["browser_download_url"],
                                          li.RELEASE_BY_TAG.format(tag="b7777")])
        self.assertIn("v0.8.0", "\n".join(s["log"]))

    def test_without_a_usable_nightly_tag_the_newest_release_with_a_build_is_used(self):
        for text in (None, "../../evil\n", ""):
            with self.subTest(nightly=text):
                stable = json.loads(json.dumps(self.STABLE))
                if text is None:
                    stable["assets"] = []
                self.api = {li.LATEST_RELEASE: stable,
                            li.RELEASES_LIST: [{"tag_name": "b9", "draft": True, "assets": self.release["assets"]},
                                               {"tag_name": "v0.8.0", "assets": []}, self.release]}
                self.texts = {self.STABLE["assets"][0]["browser_download_url"]: text or ""}
                self.archives.clear()
                self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}))
                self.inst = self.make()
                self.inst.start()
                s = self.wait("done", "failed")
                self.assertEqual((s["state"], s["tag"]), ("done", "b7777"), s)
                self.assertNotIn(li.RELEASE_BY_TAG.format(tag="../../evil"), self.asked)

    def test_no_release_with_a_build_says_so(self):
        self.api = {li.LATEST_RELEASE: self.STABLE, li.RELEASES_LIST: [self.STABLE]}
        self.texts = {self.STABLE["assets"][0]["browser_download_url"]: "b404\n"}
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "failed")
        self.assertIn("no build", s["error"])

    def test_it_writes_only_inside_bin(self):
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}))
        before = self.snapshot()
        self.inst.start()
        self.wait("done", "failed")
        added = self.snapshot() - before
        self.assertTrue(added)
        self.assertTrue(all(p == "bin" or p.startswith("bin" + os.sep) for p in added), added)
        self.assertEqual((self.project / "models" / "keep.gguf").read_bytes(), b"model")

    def test_installed_files_are_never_writable_by_other_users(self):
        """Security: archive modes were applied as given, so a 0777 llama-server could be changed by any local user.
        (Windows has no group/other mode bits: there only the install itself is checked.)"""
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}, mode=0o777))
        self.inst.start()
        self.assertEqual(self.wait("done", "failed")["state"], "done")
        if os.name != "nt":
            self.assertEqual((self.bin / "llama-server").stat().st_mode & 0o022, 0)

    def test_a_checksum_mismatch_installs_nothing(self):
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}),
                   digest="sha256:" + "0" * 64)
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "failed")
        self.assertIn("checksum", s["error"])
        self.assertFalse((self.bin / "llama-server").exists())
        self.assertFalse((self.bin / li.STAGING).exists())

    def test_the_staging_folder_is_gone_before_the_result_is_reported(self):
        """Regression (seen once in 3 runs): "failed" was reported before the staging folder was removed, so a page
        polling at that moment saw the result while bin/.launchpad-install still existed. Cleanup comes first."""
        real = li.shutil.rmtree

        def slow(path, *a, **kw):
            time.sleep(0.3)
            return real(path, *a, **kw)
        for digest in ("sha256:" + "0" * 64, "auto"):                  # a failed install, then a good one
            with self.subTest(digest=digest[:10]), unittest.mock.patch.object(li.shutil, "rmtree", slow):
                self.archives.clear()
                self.release = json.loads(json.dumps(RELEASE))
                self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}), digest=digest)
                self.inst = self.make()
                self.inst.start()
                self.wait("done", "failed")
                self.assertFalse((self.bin / li.STAGING).exists(), "reported before cleaning up")

    def test_without_a_published_checksum_it_says_the_size_was_checked_only(self):
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}), digest=None)
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual((s["state"], s["checksum"]), ("done", "none-published"))

    def test_without_a_published_checksum_the_status_carries_a_loud_warning(self):
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}), digest=None)
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "done")
        for word in ("WARNING", "SHA-256", "size", "same listing"):
            self.assertIn(word, s["warning"])
        self.assertTrue(any("WARNING" in line for line in s["log"]), s["log"])

    def test_with_a_published_checksum_there_is_no_warning(self):
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}))
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual((s["state"], s["checksum"], s["warning"]), ("done", "verified", ""))

    def test_a_size_mismatch_installs_nothing(self):
        a = self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}), digest=None)
        a["size"] += 1
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "failed")
        self.assertIn("size", s["error"])
        self.assertFalse((self.bin / "llama-server").exists())

    def test_archives_that_reach_outside_bin_are_refused(self):
        for evil in ({"../escape": b"x"}, {"/etc/evil": b"x"}, {"ok/../../escape": b"x"}):
            with self.subTest(evil=list(evil)):
                self.archives.clear()
                self.release = json.loads(json.dumps(RELEASE))
                self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("", {"llama-server": b"FAKE-OK", **evil}))
                self.inst = self.make()
                self.inst.start()
                s = self.wait("done", "failed")
                self.assertEqual(s["state"], "failed")
                self.assertIn("unsafe", s["error"])
                self.assertFalse((self.tmp / "escape").exists())
                self.assertFalse((self.bin / "llama-server").exists())
        links = tar_bytes("", {"llama-server": b"FAKE-OK"}, links=[("libx.so", "/etc/passwd")])
        self.archives.clear()
        self.release = json.loads(json.dumps(RELEASE))
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", links)
        self.inst = self.make()
        self.inst.start()
        self.assertIn("unsafe", self.wait("done", "failed")["error"])

    def test_a_drive_or_stream_name_in_any_part_of_a_path_is_refused(self):
        """Regression (review on #3): `wrapper/D:/escape.txt` passed the check (only the start was tested); after the
        top folder is stripped, Windows joins `D:/escape.txt` as an absolute path outside bin/. A ':' in a part is
        also an NTFS stream name. Refused on every OS, whatever the host would do with it."""
        for name in ("wrapper/D:/escape.txt", "wrapper/sub/C:escape.txt", "wrapper\\E:\\x.dll", "wrapper/file.txt:stream",
                     "D:/x", "wrapper/../x", "/abs"):
            with self.subTest(name=name):
                with self.assertRaises(li.UnsafeArchive):
                    li._clean(name)
        for name in ("llama-b1/llama-server", "llama-b1/lib/libggml.so.0", "ggml-cuda.dll"):
            self.assertEqual(str(li._clean(name)), name)
        self.archives.clear()
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("wrapper", {"llama-server": b"FAKE-OK", "D:/escape.txt": b"x"}))
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "failed")
        self.assertIn("unsafe", s["error"])

    def test_a_build_that_does_not_run_is_not_installed_and_the_cpu_build_is_offered(self):
        self.gpu = "gpu"
        self.serve("llama-b7777-bin-ubuntu-vulkan-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"BROKEN"}))
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "failed")
        self.assertIn("libvulkan.so.1", "\n".join(s["log"]))
        self.assertTrue(s["cpu_fallback"])
        self.assertFalse((self.bin / "llama-server").exists(), "a build that does not start is not left in bin/")
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}))
        self.assertEqual(self.inst.start("cpu")[0], 202)
        s = self.wait("done", "failed")
        self.assertEqual((s["state"], s["kind"]), ("done", "cpu"))

    def test_an_archive_with_a_single_file_is_unpacked_not_dropped(self):
        """A one-file archive (a runtime zip with one DLL) is not a wrapping folder: its file must arrive."""
        self.system, self.machine, self.gpu = "Windows", "AMD64", "nvidia"
        self.inst = self.make()
        self.serve("llama-b7777-bin-win-cuda-12.4-x64.zip", zip_bytes({"llama-server.exe": b"FAKE-OK", "ggml-cuda.dll": b"d"}))
        self.serve("cudart-llama-bin-win-cuda-12.4-x64.zip", zip_bytes({"cudart64_12.dll": b"d"}))
        self.inst.start()
        self.assertEqual(self.wait("done", "failed")["state"], "done")
        self.assertTrue((self.bin / "cudart64_12.dll").is_file())

    def test_a_file_that_cannot_be_replaced_is_reported_honestly(self):
        """Windows: a llama-server.exe started by serve.bat is locked. Say which file, and that bin/ is now mixed."""
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"a.so": b"lib", "llama-server": b"FAKE-OK"}))
        real = os.replace

        def locked(src, dst):
            if Path(dst).name == "llama-server":
                raise PermissionError(13, "The process cannot access the file because it is being used by another process")
            return real(src, dst)
        with unittest.mock.patch.object(li.os, "replace", locked):
            self.inst.start()
            s = self.wait("done", "failed")
        self.assertEqual(s["state"], "failed")
        self.assertIn("llama-server", s["error"])
        self.assertIn("still running", s["error"])
        self.assertNotIn("Nothing was installed", s["error"])
        self.assertIn("1 of 2 files", s["error"])

    def test_a_copy_on_path_that_shadows_bin_is_named(self):
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}))
        other = self.tmp / "usr" / "bin" / "llama-server"     # a working copy on PATH: the serve scripts pick it first
        other.parent.mkdir(parents=True)
        other.write_bytes(b"FAKE-OK")
        self.found = str(other)
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "done", s)
        self.assertIn(str(other), s["shadowed"])
        self.assertIn(str(self.bin), s["shadowed"])

    def test_no_network_is_a_clean_failure(self):
        def offline(url):
            raise OSError("no route to host")
        self.inst = self.make(fetch_json=offline)
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertIn("could not reach GitHub", s["error"])

    def test_one_install_at_a_time(self):
        gate = __import__("threading").Event()

        def slow(url):
            gate.wait(5)
            return self.release
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK"}))
        self.inst = self.make(fetch_json=slow)
        self.assertEqual(self.inst.start()[0], 202)
        self.assertEqual(self.inst.start()[0], 409)
        gate.set()
        self.wait("done", "failed")

    def test_progress_is_reported_while_downloading(self):
        seen = []
        self.serve("llama-b7777-bin-ubuntu-x64.tar.gz", tar_bytes("llama-b7777", {"llama-server": b"FAKE-OK" + os.urandom(20000)}))
        real = self.fetch_file

        def watching(url, dest, on_progress=None):
            real(url, dest, lambda n: (on_progress(n), seen.append(self.inst.status()["done"])))
        self.inst = self.make(fetch_file=watching)
        self.inst.start()
        s = self.wait("done", "failed")
        self.assertGreater(len(set(seen)), 2)
        self.assertEqual(s["total"], self.release["assets"][3]["size"])


class TestMac(InstallBase):
    system, machine, gpu = "Darwin", "arm64", "apple"

    def test_offers_homebrew_only_when_brew_was_found(self):
        self.assertEqual(self.inst.offer()["how"], "manual")
        self.paths["brew"] = "/opt/homebrew/bin/brew"
        offer = self.inst.offer()
        self.assertEqual((offer["how"], offer["cmd"]), ("brew", "brew install llama.cpp"))

    def test_brew_install_runs_brew_and_checks_the_result(self):
        self.paths["brew"] = "/opt/homebrew/bin/brew"
        self.found = "/opt/homebrew/bin/llama-server"
        Path(self.tmp / "llama-server").write_bytes(b"FAKE-OK")
        self.inst = self.make(find=lambda: str(self.tmp / "llama-server"))
        self.assertEqual(self.inst.start()[0], 202)
        s = self.wait("done", "failed")
        self.assertEqual(s["state"], "done", s)
        self.assertEqual(self.ran, [["/opt/homebrew/bin/brew", "install", "llama.cpp"]])
        self.assertIn("Pouring", "\n".join(s["log"]))
        self.assertFalse(self.bin.exists(), "Homebrew installs it; nothing is written into bin/")

    def test_without_brew_nothing_is_run(self):
        self.assertEqual(self.inst.start()[0], 409)
        self.assertEqual(self.ran, [])

    def test_linux_with_brew_still_downloads_the_release(self):
        inst = self.make(system="Linux", machine="x86_64")
        self.paths["brew"] = "/home/linuxbrew/.linuxbrew/bin/brew"
        self.assertEqual(inst.offer()["how"], "download")


class TestVersion(unittest.TestCase):
    """`llama-server --version` decides whether a copy works: run for real against the fake llama-server."""

    def test_a_working_server_reports_its_version(self):
        ok, text = li.server_version([sys.executable, FAKE])
        self.assertTrue(ok)
        self.assertIn("version: 4242", text)

    def test_a_server_that_cannot_start_is_not_working(self):
        with unittest.mock.patch.dict(os.environ, {"FAKE_LLAMA_VERSION_FAIL": "1"}):
            ok, text = li.server_version([sys.executable, FAKE])
        self.assertFalse(ok)
        self.assertIn("libggml", text)
        self.assertEqual(li.server_version([str(Path(tempfile.gettempdir()) / "no-such-llama-server")])[0], False)


class TestBuildNumbers(unittest.TestCase):
    """llama-server prints `version: 5123 (abc1234)`; releases are tagged b5123. Nothing else is a build number."""

    def test_the_build_number_of_a_version_banner(self):
        self.assertEqual(li.build_number("version: 5123 (abc1234)"), 5123)
        self.assertEqual(li.build_number("ggml_vulkan: Found 1 device\nversion: 5123 (abc1234)\nbuilt with cc"), 5123)
        self.assertEqual(li.build_number("version: 4242 (abc1234)\nbuilt with fake-cc for test"), 4242)

    def test_the_build_number_of_a_v1_banner(self):
        """Since llama.cpp v1.0 the banner is `Version: 1.1.0-dev (build 12810, commit ca123ba76)` (real output of b12810)."""
        real = (HERE / "fixtures" / "llama_server_version_b12810.txt").read_text(encoding="utf-8")
        self.assertEqual(li.build_number(real), 12810)
        self.assertEqual(li.build_number("Version: 1.1.0-dev (build 12810, commit ca123ba76)"), 12810)
        self.assertEqual(li.build_number("ggml_vulkan: Found 1 device\n" + real), 12810)
        self.assertEqual(li.build_number("version: 12810 (ca123ba76)"), 12810, "the old banner with a big number")

    def test_a_semver_is_never_a_build_number(self):
        for text in ("Version: 1.1.0-dev", "Version: 1.1.0-dev (commit ca123ba76)", "Version: 1.1.0 (build )",
                     "Version: 1.1.0 (build x12)", "garbage (build 12810) in the middle of a line"):
            with self.subTest(text=text):
                self.assertIsNone(li.build_number(text))

    def test_anything_else_is_not_guessed(self):
        for text in ("", "version: 0.8.0", "version: (unknown)", "error while loading shared libraries", "build: 5123"):
            with self.subTest(text=text):
                self.assertIsNone(li.build_number(text))

    def test_the_number_of_a_release_tag(self):
        self.assertEqual(li.tag_number("b5123"), 5123)
        for tag in ("v0.8.0", "b", "b12x", "", None, "5123"):
            with self.subTest(tag=tag):
                self.assertIsNone(li.tag_number(tag))


class LatestBase(unittest.TestCase):
    """The latest release tag, found without a network: fake listings, a fake clock."""
    STABLE = InstallBase.STABLE
    NIGHTLY_URL = STABLE["assets"][0]["browser_download_url"]

    def setUp(self):
        self.api = {li.LATEST_RELEASE: self.STABLE}
        self.texts = {self.NIGHTLY_URL: "b7777\n"}
        self.asked = []
        self.now = 1000.0

    def fetch_json(self, url):
        self.asked.append(url)
        if url not in self.api:
            raise OSError(f"unreachable {url}")
        return self.api[url]

    def fetch_text(self, url):
        self.asked.append(url)
        return self.texts[url]

    def make(self, **kw):
        return li.LatestBuild(self.fetch_json, self.fetch_text, clock=lambda: self.now, **kw)


class TestLatestBuild(LatestBase):
    def test_the_stable_release_leads_to_the_newest_build_through_nightly_tag(self):
        r = self.make().get()
        self.assertEqual((r["tag"], r["number"], r["error"]), ("b7777", 7777, ""))

    def test_a_bnnnn_tag_on_latest_is_used_directly(self):
        self.api[li.LATEST_RELEASE] = {"tag_name": "b8000", "assets": []}
        self.assertEqual(self.make().get()["number"], 8000)
        self.assertEqual(self.asked, [li.LATEST_RELEASE], "nothing else was needed")

    def test_without_a_usable_nightly_tag_the_newest_listed_build_is_used_and_the_miss_is_logged(self):
        self.texts[self.NIGHTLY_URL] = "not a tag"
        self.api[li.RELEASES_LIST] = [{"tag_name": "v0.8.0"}, {"tag_name": "b7001"}, {"tag_name": "b7003", "draft": True},
                                      {"tag_name": "b7002"}]
        r = self.make().get()
        self.assertEqual(r["number"], 7002, r)
        self.assertTrue(any("nightly-tag.txt" in line and "does not name" in line for line in r["looked"]), r["looked"])

    def test_unreachable_is_an_error_not_a_guess(self):
        self.api = {}
        r = self.make().get()
        self.assertIsNone(r["number"])
        self.assertIn("could not be reached", r["error"])
        self.assertTrue(any(li.LATEST_RELEASE in line for line in r["looked"]), "the miss says where it looked")

    def test_reachable_but_no_bnnnn_release_is_a_different_error(self):
        self.texts[self.NIGHTLY_URL] = "v9"
        self.api[li.RELEASES_LIST] = [{"tag_name": "v0.8.0"}]
        r = self.make().get()
        self.assertIsNone(r["number"])
        self.assertIn("no bNNNN release", r["error"])

    def test_the_lookup_is_cached_so_polling_does_not_ask_github_every_time(self):
        latest = self.make()
        for _ in range(5):
            latest.get()
        self.assertEqual(self.asked, [li.LATEST_RELEASE, self.NIGHTLY_URL])
        self.now += li.LATEST_TTL + 1
        latest.get()
        self.assertEqual(len(self.asked), 4, "asked again once the cache expired")

    def test_a_failed_lookup_is_retried_sooner_but_not_on_every_poll(self):
        self.api = {}
        latest = self.make()
        latest.get()
        latest.get()
        self.assertEqual(len(self.asked), 2, "the second call came from the cache (a miss tries /latest and the list once)")
        self.api = {li.LATEST_RELEASE: self.STABLE}
        self.now += li.FAIL_TTL + 1
        self.assertEqual(latest.get()["number"], 7777)
        self.assertLess(li.FAIL_TTL, li.LATEST_TTL)


class TestUpdateStatus(unittest.TestCase):
    """installed vs latest -> up to date / update available / unknown, with the reason for unknown."""
    LATEST = {"tag": "b7777", "number": 7777, "error": "", "looked": ["x"]}

    def status(self, found="/p/bin/llama-server", works=True, out="version: 7000 (abc1234)", latest=None):
        return li.update_status(found, works, out, latest or self.LATEST)

    def test_older_means_an_update_is_available(self):
        s = self.status()
        self.assertEqual((s["status"], s["installed"], s["latest"], s["latest_tag"]), ("update", 7000, 7777, "b7777"))

    def test_same_or_newer_is_up_to_date(self):
        self.assertEqual(self.status(out="version: 7777 (abc)")["status"], "up-to-date")
        self.assertEqual(self.status(out="version: 7800 (abc)")["status"], "up-to-date", "a newer local build is not outdated")

    def test_a_v1_llama_server_is_compared_with_the_latest_tag(self):
        real = (HERE / "fixtures" / "llama_server_version_b12810.txt").read_text(encoding="utf-8")
        newer = {"tag": "b12900", "number": 12900, "error": "", "looked": []}
        same = {"tag": "b12810", "number": 12810, "error": "", "looked": []}
        s = self.status(out=real, latest=newer)
        self.assertEqual((s["status"], s["installed"], s["latest"], s["latest_tag"]), ("update", 12810, 12900, "b12900"))
        s = self.status(out=real, latest=same)
        self.assertEqual((s["status"], s["installed"]), ("up-to-date", 12810))

    def test_unknown_says_why_and_never_guesses(self):
        cases = [(dict(found=""), "No llama-server"),
                 (dict(works=False, out="error while loading shared libraries"), "--version"),
                 (dict(out="version: 0.8.0"), "build number"),
                 (dict(latest={"tag": "", "number": None, "error": "The release list could not be reached (x).", "looked": []}),
                  "could not be reached")]
        for kw, word in cases:
            with self.subTest(word=word):
                s = self.status(**kw)
                self.assertEqual(s["status"], "unknown")
                self.assertIn(word, s["reason"])

    def test_the_release_list_is_not_asked_when_the_installed_version_is_already_unknown(self):
        asked = []
        s = li.update_status("", False, "", lambda: asked.append(1) or self.LATEST)
        self.assertEqual((s["status"], asked), ("unknown", []))


class TestUpdateHow(unittest.TestCase):
    """How the page may offer the update: only a way that is managed here, and only with the program it needs found."""
    BREW, WINGET = "/opt/homebrew/bin/brew", r"C:\Users\me\AppData\Local\Microsoft\WindowsApps\winget.exe"

    def how(self, found, which=None, offer="download", bin_dir="/p/proj/bin"):
        return li.update_how(found, bin_dir, offer, lambda n: (which or {}).get(n, ""))

    def test_a_copy_in_bin_is_updated_by_the_existing_install(self):
        self.assertEqual(self.how("/p/proj/bin/llama-server")["how"], "download")
        self.assertEqual(self.how(r"C:\p\proj\bin\llama-server.exe", bin_dir=r"C:\p\proj\bin")["how"], "download")

    def test_a_copy_in_bin_on_a_mac_is_not_updated_by_brew_or_a_download(self):
        self.assertEqual(self.how("/p/proj/bin/llama-server", offer="brew", which={"brew": self.BREW})["how"], "other")

    def test_homebrew_command_only_when_brew_was_found(self):
        found = "/opt/homebrew/Cellar/llama.cpp/7000/bin/llama-server"
        self.assertEqual(self.how(found, {"brew": self.BREW}, offer="brew"), {"how": "brew", "cmd": "brew upgrade llama.cpp"})
        self.assertEqual(self.how(found, {}, offer="manual"), {"how": "other", "cmd": ""})
        self.assertEqual(self.how("/home/linuxbrew/.linuxbrew/bin/llama-server", {"brew": "/x/brew"})["how"], "brew")

    def test_winget_command_only_when_winget_was_found(self):
        found = r"C:\Users\me\AppData\Local\Microsoft\WinGet\Packages\ggml.llamacpp_x\llama-server.exe"
        self.assertEqual(self.how(found, {"winget": self.WINGET}, bin_dir=r"C:\p\bin"),
                         {"how": "winget", "cmd": "winget upgrade ggml.llamacpp"})
        self.assertEqual(self.how(found, {}, bin_dir=r"C:\p\bin"), {"how": "other", "cmd": ""})

    def test_any_other_copy_only_gets_the_versions(self):
        self.assertEqual(self.how("/usr/local/bin/llama-server", {"brew": self.BREW, "winget": self.WINGET}),
                         {"how": "other", "cmd": ""})
        self.assertEqual(self.how("")["how"], "other")


class TestInstallerUpdateInfo(InstallBase):
    """Installer.update_info: the answer the page gets, from the server the app would use."""

    def setUp(self):
        super().setUp()
        self.api = {li.LATEST_RELEASE: self.release}        # b7777, with the builds for every machine
        self.found = str(self.bin / "llama-server")

    NEWEST_WITHOUT_BUILDS = {"tag_name": "b8000", "assets": []}      # published, but this machine's archive is not there yet

    def newest_has_no_build(self):
        self.api = {li.LATEST_RELEASE: self.NEWEST_WITHOUT_BUILDS,
                    li.RELEASES_LIST: [self.NEWEST_WITHOUT_BUILDS, self.release]}

    def test_a_copy_in_bin_is_only_told_about_the_build_the_installer_would_install(self):
        self.newest_has_no_build()
        u = self.inst.update_info(self.found, True, "version: 7000 (abc)")
        self.assertEqual((u["status"], u["latest"], u["latest_tag"], u["latest_is"]), ("update", 7777, "b7777", "installable"), u)

    def test_when_the_installable_build_is_not_newer_the_copy_in_bin_is_up_to_date(self):
        self.newest_has_no_build()
        u = self.inst.update_info(self.found, True, "version: 7777 (abc)")
        self.assertEqual((u["status"], u["latest_tag"]), ("up-to-date", "b7777"), "b8000 has nothing to install")

    def test_no_release_with_a_build_for_this_machine_is_unknown_not_an_update(self):
        self.api = {li.LATEST_RELEASE: self.NEWEST_WITHOUT_BUILDS, li.RELEASES_LIST: [self.NEWEST_WITHOUT_BUILDS]}
        u = self.inst.update_info(self.found, True, "version: 7000 (abc)")
        self.assertEqual(u["status"], "unknown")
        self.assertIn("no build", u["reason"].lower())

    def test_the_installable_build_follows_this_machines_gpu(self):
        """b8000 has only the Vulkan build: an update for a GPU machine, not for a CPU-only one (and the cached answer
        for one is not reused for the other when the hardware is detected again)."""
        vulkan = [a for a in self.release["assets"] if a["name"] == "llama-b7777-bin-ubuntu-vulkan-x64.tar.gz"]
        only = {"tag_name": "b8000", "assets": [dict(a, name=a["name"].replace("b7777", "b8000"),
                                                     browser_download_url=a["browser_download_url"].replace("b7777", "b8000"))
                                                for a in vulkan]}
        self.api = {li.LATEST_RELEASE: only, li.RELEASES_LIST: [only, self.release]}
        self.assertEqual(self.inst.update_info(self.found, True, "version: 7000 (abc)")["latest_tag"], "b7777")
        self.gpu = "gpu"
        self.assertEqual(self.inst.update_info(self.found, True, "version: 7000 (abc)")["latest_tag"], "b8000")

    def test_another_copy_gets_the_newest_tag_labelled_as_such(self):
        self.newest_has_no_build()
        u = self.inst.update_info("/usr/local/bin/llama-server", True, "version: 7000 (abc)")
        self.assertEqual((u["status"], u["latest_tag"], u["latest_is"], u["how"]), ("update", "b8000", "newest", "other"), u)

    def test_a_timeout_is_unknown_and_says_so_and_stops_asking(self):
        calls = []

        def hangs(url):
            calls.append(url)
            raise TimeoutError("timed out")
        self.inst.fetch_json = hangs
        u = self.inst.update_info(self.found, True, "version: 7000 (abc)")
        self.assertEqual(u["status"], "unknown")
        self.assertIn("timed out", u["reason"])
        self.assertIn("could not be reached", u["reason"])
        self.assertEqual(len(calls), 1, "after one timeout the other addresses are not tried (no 3 x wait)")

    def test_a_wrapped_timeout_from_urllib_counts_too(self):
        import urllib.error

        def hangs(url):
            raise urllib.error.URLError(TimeoutError("timed out"))
        self.inst.fetch_json = hangs
        self.assertIn("timed out", self.inst.update_info("/usr/local/bin/llama-server", True, "version: 7000 (abc)")["reason"])

    def test_the_default_lookup_uses_a_short_timeout_the_install_keeps_its_own(self):
        seen = []
        inst = li.Installer(bin_dir=self.bin, system="Linux", machine="x86_64", gpu_kind=lambda: "none", find=self.find,
                            which=lambda n: "")
        with unittest.mock.patch.object(li, "_open", lambda url, accept="*/*", timeout=60: seen.append(timeout) or io.BytesIO(
                json.dumps(self.release).encode())):
            inst.update_info(self.found, True, "version: 7000 (abc)")
            li.http_json("https://api.github.com/x")
        self.assertEqual(seen[-1], 60, "the install's own requests keep the long timeout")
        self.assertTrue(seen[:-1] and all(t <= 10 for t in seen[:-1]), seen)

    def test_a_server_that_never_answers_is_given_up_on(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        t0 = time.monotonic()
        with self.assertRaises(OSError):
            li.http_json(f"http://127.0.0.1:{srv.getsockname()[1]}/", timeout=0.4)
        self.assertLess(time.monotonic() - t0, 5)

    def test_an_older_copy_in_bin_offers_the_update_through_the_installer(self):
        u = self.inst.update_info(self.found, True, "version: 7000 (abc)")
        self.assertEqual((u["status"], u["installed"], u["latest"], u["how"]), ("update", 7000, 7777, "download"))

    def test_the_lookup_is_cached_across_calls(self):
        for _ in range(4):
            self.inst.update_info(self.found, True, "version: 7000 (abc)")
        self.assertEqual(self.asked, [li.LATEST_RELEASE])

    def test_no_network_is_unknown_with_the_reason_and_where_it_looked(self):
        self.api = {}
        u = self.inst.update_info(self.found, True, "version: 7000 (abc)")
        self.assertEqual(u["status"], "unknown")
        self.assertIn("could not be reached", u["reason"])
        self.assertTrue(any(li.LATEST_RELEASE in line for line in u["looked"]))

    def test_nothing_is_contacted_when_there_is_no_server(self):
        self.inst.update_info("", False, "")
        self.assertFalse(getattr(self, "asked", []))


class TestWhyInstall(unittest.TestCase):
    def hw(self, kind="none", usable=False, other="", other_usable=False):
        return unittest.mock.Mock(gpu_kind=kind, gpu_usable=usable, other_gpu=other, other_gpu_usable=other_usable)

    def test_an_amd_or_arc_gpu_the_build_cannot_use_is_a_reason_to_install(self):
        self.assertEqual(li.why_install("/x/llama-server", True, self.hw(other="AMD Radeon RX 6800")), "no-gpu")
        self.assertEqual(li.why_install("/x/llama-server", True, self.hw(other="AMD Radeon RX 6800", other_usable=True)), "")

    def test_reasons(self):
        self.assertEqual(li.why_install("", False, self.hw()), "missing")
        self.assertEqual(li.why_install("/x/llama-server", False, self.hw()), "broken")
        self.assertEqual(li.why_install("/x/llama-server", True, self.hw("nvidia", False)), "no-gpu")
        self.assertEqual(li.why_install("/x/llama-server", True, self.hw("nvidia", True)), "")
        self.assertEqual(li.why_install("/x/llama-server", True, self.hw("apple", True)), "")
        self.assertEqual(li.why_install("/x/llama-server", True, self.hw()), "")


if __name__ == "__main__":
    unittest.main()
