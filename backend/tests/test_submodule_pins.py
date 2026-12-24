"""官方 submodule 精确缓存（H1）+ 旧公共池回退（H4）测试。"""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from omg.core import source_prep, submodule_pins

SHA_A = "a" * 40
SHA_B = "b" * 40
D3D12_URL = "https://github.com/microsoft/DirectX-Headers.git"
UTFCPP_URL = "https://github.com/nemtrif/utfcpp.git"

GITMODULES = (
    '[submodule "d3d12"]\n'
    '\tpath = ThirdPartyLibs/d3d12\n'
    f'\turl = {D3D12_URL}\n'
    '[submodule "utfcpp"]\n'
    '\tpath = ThirdPartyLibs/utfcpp\n'
    f'\turl = {UTFCPP_URL}\n'
)


def _make_project(work: Path, *, gitmodules: str = GITMODULES, version: str = "1.4.6") -> Path:
    root = work / "project" / f"XXMI-Libs-Package-{version}"
    entry = root / "DirectX11" / "DirectX11.vcxproj"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("<Project />", encoding="utf-8")
    tools = root / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "restore-deps.ps1").write_text(
        '[CmdletBinding()]\nparam(\n    [string]$VcpkgRoot\n)\n'
        '$ErrorActionPreference = "Stop"\n'
        'git submodule sync --recursive\n',
        encoding="utf-8")
    (root / ".gitmodules").write_text(gitmodules, encoding="utf-8")
    for rel in ("ThirdPartyLibs/d3d12", "ThirdPartyLibs/utfcpp"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    return root


def _make_vcpkg_pool(work: Path):
    pool = work / "ThirdPartyLibs"
    for name, rel in source_prep._SHARED_LIB_PATHS.items():
        path = pool / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"LIB" + name.encode("ascii"))
    dtk = pool / "DirectXTK-lib" / "x64-windows-static" / "include" / "directxtk"
    dtk.mkdir(parents=True, exist_ok=True)
    (dtk / "WICTextureLoader.h").write_text("// mock\n", encoding="utf-8")
    return pool


def _write_legacy_pool(work: Path) -> None:
    pool = work / "ThirdPartyLibs"
    for rel, text in (
            ("d3d12/include/directx/d3d12.h", "// legacy d3d12\n"),
            ("utfcpp/source/utf8.h", "// legacy utf8\n")):
        path = pool / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _write_pinned_cache(pool: Path, url: str, sha: str, files: dict,
                        *, marker_sha: str = None) -> Path:
    slug = source_prep.pinned_repo_slug(url)
    cache = pool / source_prep.PINNED_DIR / slug / sha
    for rel, text in files.items():
        path = cache / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    marker = {"url": url, "sha": marker_sha or sha, "fetchedAt": 0}
    (cache / source_prep.PIN_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    return cache


def _write_pins(root: Path, entries, *, api_ok: bool = True) -> None:
    manifest = {"version": "1.4.6", "tag": "v1.4.6", "resolvedAt": 0,
                "apiOk": api_ok, "submodules": entries}
    (root / source_prep.PINS_MANIFEST).write_text(
        json.dumps(manifest), encoding="utf-8")


class SubmodulePinFallbackTests(unittest.TestCase):
    def test_pinned_cache_priority_and_marker_excluded(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            _make_vcpkg_pool(work)
            _write_legacy_pool(work)
            root = _make_project(work)
            pool = work / "ThirdPartyLibs"
            _write_pinned_cache(pool, D3D12_URL, SHA_A,
                                {"include/directx/d3d12.h": "// pinned d3d12\n"})
            _write_pinned_cache(pool, UTFCPP_URL, SHA_B,
                                {"source/utf8.h": "// pinned utf8\n"})
            _write_pins(root, [
                {"path": "ThirdPartyLibs/d3d12", "url": D3D12_URL,
                 "sha": SHA_A, "cacheState": "ready"},
                {"path": "ThirdPartyLibs/utfcpp", "url": UTFCPP_URL,
                 "sha": SHA_B, "cacheState": "ready"},
            ])

            desc = source_prep.describe(str(root))
            self.assertEqual(desc["blockers"], [])
            self.assertTrue(any("gitlink" in n for n in desc["notes"]))

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ok)
            self.assertTrue(result.ready)
            self.assertTrue(result.submodules_staged)
            self.assertFalse(result.submodule_pin_fallback)
            self.assertIn("gitlink 精确", result.detail)
            dest12 = root / "ThirdPartyLibs" / "d3d12"
            self.assertEqual(
                (dest12 / "include" / "directx" / "d3d12.h").read_text(encoding="utf-8"),
                "// pinned d3d12\n")
            self.assertFalse((dest12 / source_prep.PIN_MARKER).exists())

    def test_pin_known_but_cache_missing_warns_and_falls_back_to_pool(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            _make_vcpkg_pool(work)
            _write_legacy_pool(work)
            root = _make_project(work)
            _write_pins(root, [
                {"path": "ThirdPartyLibs/d3d12", "url": D3D12_URL,
                 "sha": SHA_A, "cacheState": "download-failed"},
                {"path": "ThirdPartyLibs/utfcpp", "url": UTFCPP_URL,
                 "sha": SHA_B, "cacheState": "download-failed"},
            ], api_ok=True)

            desc = source_prep.describe(str(root))
            self.assertEqual(desc["blockers"], [])
            self.assertTrue(any("精确缓存不可用" in n for n in desc["notes"]))

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ready)
            self.assertTrue(result.submodules_staged)
            self.assertTrue(result.submodule_pin_fallback)
            self.assertIn("未校验提交", result.detail)
            self.assertEqual(
                (root / "ThirdPartyLibs" / "d3d12" / "include" / "directx"
                 / "d3d12.h").read_text(encoding="utf-8"),
                "// legacy d3d12\n")

    def test_pin_manifest_api_failed_uses_legacy_pool_silently(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            _make_vcpkg_pool(work)
            _write_legacy_pool(work)
            root = _make_project(work)
            _write_pins(root, [
                {"path": "ThirdPartyLibs/d3d12", "url": D3D12_URL,
                 "sha": "", "cacheState": "api-failed"},
                {"path": "ThirdPartyLibs/utfcpp", "url": UTFCPP_URL,
                 "sha": "", "cacheState": "api-failed"},
            ], api_ok=False)

            desc = source_prep.describe(str(root))
            self.assertEqual(desc["blockers"], [])
            self.assertTrue(any("自动布置" in n for n in desc["notes"]))
            self.assertFalse(any("缓存不可用" in n for n in desc["notes"]))

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ready)
            self.assertTrue(result.submodules_staged)
            self.assertFalse(result.submodule_pin_fallback)
            self.assertIn("已从公共池布置官方 submodule", result.detail)
            self.assertNotIn("未校验提交", result.detail)

    def test_invalid_pinned_marker_falls_back_with_warning(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            _make_vcpkg_pool(work)
            _write_legacy_pool(work)
            root = _make_project(work)
            pool = work / "ThirdPartyLibs"
            # marker 的 sha 与 gitlink 不一致 → 缓存视作无效
            _write_pinned_cache(pool, D3D12_URL, SHA_A,
                                {"include/directx/d3d12.h": "// bad\n"},
                                marker_sha=SHA_B)
            _write_pins(root, [
                {"path": "ThirdPartyLibs/d3d12", "url": D3D12_URL,
                 "sha": SHA_A, "cacheState": "ready"},
                {"path": "ThirdPartyLibs/utfcpp", "url": UTFCPP_URL,
                 "sha": "", "cacheState": "api-failed"},
            ])

            desc = source_prep.describe(str(root))
            self.assertEqual(desc["blockers"], [])
            self.assertTrue(any("精确缓存不可用" in n for n in desc["notes"]))

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ready)
            self.assertTrue(result.submodule_pin_fallback)
            self.assertIn("未校验提交", result.detail)
            self.assertEqual(
                (root / "ThirdPartyLibs" / "d3d12" / "include" / "directx"
                 / "d3d12.h").read_text(encoding="utf-8"),
                "// legacy d3d12\n")

    def test_dynamic_new_submodule_staged_from_pinned_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            _make_vcpkg_pool(work)
            root = _make_project(work, gitmodules=(
                '[submodule "extra"]\n'
                '\tpath = ThirdPartyLibs/extra\n'
                '\turl = https://github.com/example/extra.git\n'))
            (root / "ThirdPartyLibs" / "extra").mkdir(parents=True, exist_ok=True)
            pool = work / "ThirdPartyLibs"
            url = "https://github.com/example/extra.git"
            _write_pinned_cache(pool, url, SHA_A, {"include/extra.h": "// extra\n"})
            _write_pins(root, [{"path": "ThirdPartyLibs/extra", "url": url,
                                "sha": SHA_A, "cacheState": "ready"}])

            desc = source_prep.describe(str(root))
            self.assertEqual(desc["blockers"], [])
            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ready)
            self.assertTrue(result.submodules_staged)
            self.assertFalse(result.submodule_pin_fallback)
            self.assertIn("gitlink 精确", result.detail)
            self.assertTrue((root / "ThirdPartyLibs" / "extra" / "include"
                             / "extra.h").is_file())

    def test_sync_submodule_pins_mocked_network_then_stage_pinned(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            _make_vcpkg_pool(work)
            root = _make_project(work)

            def fake_api(url, **kwargs):
                sha = SHA_A if "d3d12" in url else SHA_B
                sub_url = D3D12_URL if sha == SHA_A else UTFCPP_URL
                return {"type": "submodule", "sha": sha,
                        "submodule_git_url": sub_url}

            def fake_download(url, dest_path, **kwargs):
                sha = SHA_A if "DirectX-Headers" in url else SHA_B
                with zipfile.ZipFile(dest_path, "w") as zf:
                    zf.writestr(f"repo-{sha}/include/marker.h",
                                f"// pinned {sha}\n")
                return True, ""

            with mock.patch.object(submodule_pins.download,
                                   "fetch_json_api_smart",
                                   side_effect=fake_api), \
                    mock.patch.object(submodule_pins.download,
                                      "download_file_smart",
                                      side_effect=fake_download):
                manifest = submodule_pins.sync_submodule_pins(
                    str(root), tag="v1.4.6", version="1.4.6")

            self.assertIsInstance(manifest, dict)
            self.assertTrue(manifest["apiOk"])
            states = {source_prep._norm_rel_path(item["path"]): item["cacheState"]
                      for item in manifest["submodules"]}
            self.assertEqual(states[source_prep._norm_rel_path("ThirdPartyLibs/d3d12")], "ready")
            self.assertEqual(states[source_prep._norm_rel_path("ThirdPartyLibs/utfcpp")], "ready")
            self.assertTrue((root / source_prep.PINS_MANIFEST).is_file())
            pool = work / "ThirdPartyLibs"
            self.assertTrue(source_prep.pinned_cache_ready(
                source_prep.pinned_cache_dir(pool, D3D12_URL, SHA_A),
                D3D12_URL, SHA_A))

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ready)
            self.assertTrue(result.submodules_staged)
            self.assertFalse(result.submodule_pin_fallback)
            self.assertIn("gitlink 精确", result.detail)
            self.assertEqual(
                (root / "ThirdPartyLibs" / "d3d12" / "include"
                 / "marker.h").read_text(encoding="utf-8"),
                f"// pinned {SHA_A}\n")


if __name__ == "__main__":
    unittest.main()
