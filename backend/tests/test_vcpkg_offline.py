"""官方版 vcpkg 离线依赖：来源辨别 + 库布置 + restore-deps guard（A+B）。

场景：XXMI 官方 1.4.5 把静态库改成 vcpkg 动态恢复，tag 归档 ZIP 无 .git，
restore-deps.ps1 第一步 git submodule sync 必挂（MSB3073）。fork 版自带
ThirdPartyLibs/*-lib，布局不同——两套方案必须先辨别来源再适配。
"""
import tempfile
import unittest
from pathlib import Path

from omg.core import source_prep


class VcpkgOfflineTests(unittest.TestCase):
    def _make_project(self, root: Path, *, flavor: str, with_restore: bool = True):
        entry = root / "DirectX11" / "DirectX11.vcxproj"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("<Project />", encoding="utf-8")
        if with_restore:
            tools = root / "tools"
            tools.mkdir(exist_ok=True)
            (tools / "restore-deps.ps1").write_text(
                '[CmdletBinding()]\nparam(\n    [string]$VcpkgRoot,\n    [switch]$Force\n)\n'
                '$ErrorActionPreference = "Stop"\n'
                'git submodule sync --recursive\n',
                encoding="utf-8")
        return root

    def _make_pool(self, work: Path):
        pool = work / source_prep.SHARED_LIBS
        for name, rel in source_prep._SHARED_LIB_PATHS.items():
            path = pool / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"MOCKLIB" + name.encode("ascii"))
        # 头文件：WICTextureLoader.h 是 CommandList.h 的必需项
        dtk = pool / "DirectXTK-lib" / "x64-windows-static" / "include" / "directxtk"
        dtk.mkdir(parents=True, exist_ok=True)
        (dtk / "WICTextureLoader.h").write_text("// mock\n", encoding="utf-8")
        return pool

    def test_source_flavor_official_vs_fork(self):
        self.assertEqual(source_prep.source_flavor("XXMI-Libs-Package-1.4.5"), "official")
        self.assertEqual(source_prep.source_flavor("XXMI-Libs-Package-Forked-2.0.0"), "fork")
        # 大小写不敏感
        self.assertEqual(source_prep.source_flavor("XXMI-Libs-Package-forked-1.3.4"), "fork")

    def test_official_stages_libs_and_patches_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            pool = self._make_pool(work)
            root = self._make_project(work / "project" / "XXMI-Libs-Package-1.4.5",
                                      flavor="official")
            self.assertTrue(source_prep.is_official(str(root)))
            self.assertTrue(source_prep.needs_vcpkg_stage(str(root)))
            self.assertTrue(source_prep.needs_restore_patch(str(root)))

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ok)
            self.assertTrue(result.vcpkg_staged)
            self.assertTrue(result.restore_patched)
            self.assertEqual(result.flavor, "official")
            self.assertIn("vcpkg", result.detail)

            # 库被布置成 vcpkg-installed 布局
            for name in source_prep.VCPKG_LIBS:
                target = root / source_prep.VCPKG_REL / name
                self.assertTrue(target.is_file(), f"缺库 {target}")
                self.assertEqual(target.read_bytes(), (pool / source_prep._SHARED_LIB_PATHS[name]).read_bytes())

            # guard 已插入且幂等
            text = (root / "tools" / "restore-deps.ps1").read_text(encoding="utf-8")
            self.assertIn(source_prep._RESTORE_GUARD, text)
            self.assertLess(text.index(source_prep._RESTORE_GUARD), text.index("git submodule sync"))

            again = source_prep.prepare_source(str(root))
            self.assertFalse(again.changed)
            self.assertFalse(again.vcpkg_staged)
            self.assertFalse(again.restore_patched)
            self.assertTrue(again.ok)

    def test_fork_never_touched_by_vcpkg_patch(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            pool = self._make_pool(work)
            root = self._make_project(work / "project" / "XXMI-Libs-Package-Forked-2.0.0",
                                      flavor="fork")
            # fork 即使有 restore-deps.ps1 与缺库，也不应触发官方版补丁
            self.assertFalse(source_prep.is_official(str(root)))
            self.assertFalse(source_prep.needs_vcpkg_stage(str(root)))
            self.assertFalse(source_prep.needs_restore_patch(str(root)))
            result = source_prep.prepare_source(str(root))
            self.assertFalse(result.vcpkg_staged)
            self.assertFalse(result.restore_patched)
            self.assertFalse((root / source_prep.VCPKG_REL).exists())
            self.assertNotIn(source_prep._RESTORE_GUARD,
                             (root / "tools" / "restore-deps.ps1").read_text(encoding="utf-8"))

    def test_missing_pool_leaves_build_blocked(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            root = self._make_project(work / "project" / "XXMI-Libs-Package-1.4.5",
                                      flavor="official")
            # 没有公共池：vcpkg 补丁无法生效，ready 必须为 False 阻止构建
            self.assertFalse(source_prep.needs_vcpkg_stage(str(root)))
            self.assertFalse(source_prep.stage_vcpkg_libs(str(root)))
            self.assertTrue(source_prep.needs_restore_patch(str(root)))
            result = source_prep.prepare_source(str(root))
            self.assertFalse(result.ready)
            self.assertFalse(result.ok)
            self.assertIn("vcpkg", result.detail)


    def test_detect_build_profile_by_structure(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            official = self._make_project(work / "project" / "XXMI-Libs-Package-1.4.5",
                                          flavor="official")
            (official / "vcpkg.json").write_text("{}", encoding="utf-8")
            (official / ".gitmodules").write_text('[submodule "d3d12"]\n', encoding="utf-8")
            entry = official / "DirectX11" / "DirectX11.vcxproj"
            entry.write_text(entry.read_text(encoding="utf-8") + "<d3d12 />", encoding="utf-8")
            for rel in ("ThirdPartyLibs/d3d12", "ThirdPartyLibs/utfcpp"):
                d = official / rel
                d.mkdir(parents=True, exist_ok=True)
                (d / "keep.h").write_text("// submodule\n", encoding="utf-8")

            profile = source_prep.detect_build_profile(str(official))
            self.assertEqual(profile.flavor, "official")
            self.assertEqual(profile.name, "official-vcpkg")
            self.assertTrue(profile.vcpkg)
            self.assertTrue(profile.d3d12)
            self.assertFalse(profile.vulkan)
            self.assertFalse(profile.requires_full_clone)

            # 空 submodule（tag ZIP 的典型形态）→ 必须要求完整 Git clone
            (official / "ThirdPartyLibs" / "d3d12" / "keep.h").unlink()
            self.assertTrue(source_prep.detect_build_profile(str(official)).requires_full_clone)

            fork = self._make_project(work / "fork-project" / "XXMI-Libs-Package-Forked-2.0.0",
                                      flavor="fork", with_restore=False)
            fentry = fork / "DirectX11" / "DirectX11.vcxproj"
            fentry.write_text(fentry.read_text(encoding="utf-8") + "<vulkan />", encoding="utf-8")
            for name in ("MinHook-lib", "pcre2-lib", "DirectXTK-lib", "DirectXTex-lib"):
                (fork / "ThirdPartyLibs" / name).mkdir(parents=True, exist_ok=True)
            fp = source_prep.detect_build_profile(str(fork))
            self.assertEqual(fp.flavor, "fork")
            self.assertEqual(fp.name, "fork-bundled")
            self.assertTrue(fp.bundled_libs)
            self.assertFalse(fp.vcpkg)
            self.assertTrue(fp.vulkan)
            self.assertFalse(fp.d3d12)

    def test_official_zip_submodule_blocks_build(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            self._make_pool(work)
            root = self._make_project(work / "project" / "XXMI-Libs-Package-1.4.5",
                                      flavor="official")
            (root / ".gitmodules").write_text('[submodule "d3d12"]\n', encoding="utf-8")
            (root / "ThirdPartyLibs" / "d3d12").mkdir(parents=True, exist_ok=True)
            (root / "ThirdPartyLibs" / "utfcpp").mkdir(parents=True, exist_ok=True)

            desc = source_prep.describe(str(root))
            self.assertFalse(desc["ready"])
            self.assertTrue(any("完整 Git clone" in b for b in desc["blockers"]))

            result = source_prep.prepare_source(str(root))
            self.assertFalse(result.ready)
            self.assertFalse(result.ok)
            self.assertTrue(result.submodules_pending)
            self.assertFalse(result.submodules_staged)
            self.assertEqual(result.profile, "official-vcpkg")
            self.assertIn("完整 Git clone", result.detail)
            # 库/脚本补丁本身仍应完成，不能因为 submodule 门禁而跳过
            self.assertTrue(result.vcpkg_staged)
            self.assertTrue(result.restore_patched)

    def _make_pool_submodules(self, work: Path, *, which=("d3d12", "utfcpp")):
        pool = work / source_prep.SHARED_LIBS
        if "d3d12" in which:
            header = pool / "d3d12" / "include" / "directx" / "d3d12.h"
            header.parent.mkdir(parents=True, exist_ok=True)
            header.write_text("// d3d12\n", encoding="utf-8")
        if "utfcpp" in which:
            header = pool / "utfcpp" / "source" / "utf8.h"
            header.parent.mkdir(parents=True, exist_ok=True)
            header.write_text("// utf8\n", encoding="utf-8")
        # 公共池是 git 工作树：布置时必须剔除 .git
        (pool / "d3d12" / ".git").mkdir(parents=True, exist_ok=True)
        return pool

    def test_official_submodules_staged_from_pool(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            self._make_pool(work)
            self._make_pool_submodules(work)
            root = self._make_project(work / "project" / "XXMI-Libs-Package-1.4.6",
                                      flavor="official")
            (root / ".gitmodules").write_text('[submodule "d3d12"]\n', encoding="utf-8")
            (root / "ThirdPartyLibs" / "d3d12").mkdir(parents=True, exist_ok=True)
            (root / "ThirdPartyLibs" / "utfcpp").mkdir(parents=True, exist_ok=True)
            (root / "ThirdPartyLibs" / "d3d12" / ".git").write_text("gitdir: x\n", encoding="utf-8")

            desc = source_prep.describe(str(root))
            self.assertEqual(desc["blockers"], [])
            self.assertFalse(desc["deps"]["submodules"])
            self.assertTrue(any("自动布置" in n for n in desc["notes"]))

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ok)
            self.assertTrue(result.ready)
            self.assertTrue(result.submodules_staged)
            self.assertFalse(result.submodules_pending)
            self.assertIn("官方 submodule", result.detail)
            self.assertTrue((root / "ThirdPartyLibs" / "d3d12" / "include"
                             / "directx" / "d3d12.h").is_file())
            self.assertTrue((root / "ThirdPartyLibs" / "utfcpp" / "source" / "utf8.h").is_file())

            # 幂等：第二次不再复制，但仍 ready
            again = source_prep.prepare_source(str(root))
            self.assertTrue(again.ok)
            self.assertFalse(again.submodules_staged)
            self.assertFalse(again.submodules_pending)

    def test_partial_pool_submodules_still_block(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            self._make_pool(work)
            self._make_pool_submodules(work, which=("d3d12",))
            root = self._make_project(work / "project" / "XXMI-Libs-Package-1.4.6",
                                      flavor="official")
            (root / ".gitmodules").write_text('[submodule "d3d12"]\n', encoding="utf-8")
            (root / "ThirdPartyLibs" / "d3d12").mkdir(parents=True, exist_ok=True)
            (root / "ThirdPartyLibs" / "utfcpp").mkdir(parents=True, exist_ok=True)

            result = source_prep.prepare_source(str(root))
            self.assertFalse(result.ready)
            self.assertFalse(result.ok)
            self.assertTrue(result.submodules_staged)
            self.assertTrue(result.submodules_pending)
            self.assertTrue((root / "ThirdPartyLibs" / "d3d12" / "include"
                             / "directx" / "d3d12.h").is_file())


class ForkVcpkgLayoutTests(unittest.TestCase):
    """fork 3.2.1+ 混合形态：fork 身份 + vcpkg-installed 依赖布局。

    依赖处理必须跟随 vcxproj 实际引用的布局，不能因 flavor=fork 就跳过
    库布置与 restore guard，否则静态库检查报缺、构建时报 MSB3073。
    """

    def _make_fork(self, root: Path, *, vcpkg_ref: bool = True) -> Path:
        entry = root / "DirectX11" / "DirectX11.vcxproj"
        entry.parent.mkdir(parents=True, exist_ok=True)
        if vcpkg_ref:
            entry.write_text(
                r"<Project><ItemDefinitionGroup><AdditionalDependencies>"
                r"$(SolutionDir)vcpkg-installed\x64-windows-static\lib\pcre2-8.lib;"
                r"$(SolutionDir)vcpkg-installed\x64-windows-static\lib\DirectXTex.lib"
                r"</AdditionalDependencies></ItemDefinitionGroup></Project>",
                encoding="utf-8")
        else:
            entry.write_text("<Project />", encoding="utf-8")
        tools = root / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "restore-deps.ps1").write_text(
            '[CmdletBinding()]\nparam(\n    [string]$VcpkgRoot\n)\n'
            'git submodule sync --recursive\n', encoding="utf-8")
        # fork 专属结构：预编译库目录 + SafetyHook FetchContent
        for name in ("MinHook-lib", "pcre2-lib", "DirectXTK-lib", "DirectXTex-lib"):
            (root / "ThirdPartyLibs" / name).mkdir(parents=True, exist_ok=True)
        cmake = root / "ThirdPartyLibs" / "SafetyHook" / "CMakeLists.txt"
        cmake.parent.mkdir(parents=True, exist_ok=True)
        cmake.write_text("# cmake\n", encoding="utf-8")
        return root

    def _make_pool(self, work: Path) -> Path:
        pool = work / source_prep.SHARED_LIBS
        for name, rel in source_prep._SHARED_LIB_PATHS.items():
            path = pool / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"MOCKLIB" + name.encode("ascii"))
        dtk = pool / "DirectXTK-lib" / "x64-windows-static" / "include" / "directxtk"
        dtk.mkdir(parents=True, exist_ok=True)
        (dtk / "WICTextureLoader.h").write_text("// mock\n", encoding="utf-8")
        return pool

    def test_uses_vcpkg_deps_reads_vcxproj_ref(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            with_ref = self._make_fork(work / "project" / "XXMI-Libs-Package-Forked-3.2.1")
            without_ref = self._make_fork(
                work / "project" / "XXMI-Libs-Package-Forked-2.0.0", vcpkg_ref=False)
            self.assertTrue(source_prep.uses_vcpkg_deps(str(with_ref)))
            self.assertFalse(source_prep.uses_vcpkg_deps(str(without_ref)))

    def test_fork_vcpkg_profile_keeps_fork_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            self._make_pool(work)
            root = self._make_fork(work / "project" / "XXMI-Libs-Package-Forked-3.2.1")
            profile = source_prep.detect_build_profile(str(root))
            self.assertEqual(profile.flavor, "fork")
            self.assertEqual(profile.name, "fork-fetch")
            self.assertTrue(profile.vcpkg)
            self.assertTrue(profile.restore_guard)
            desc = source_prep.describe(str(root))
            self.assertEqual(desc["deps"]["mode"], "vcpkg")
            self.assertTrue(desc["deps"]["pending"])
            self.assertTrue(desc["restore_pending"])
            self.assertTrue(desc["deps"]["fetch"])  # SafetyHook 提示仍在

    def test_fork_vcpkg_stages_libs_and_guard(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            pool = self._make_pool(work)
            root = self._make_fork(work / "project" / "XXMI-Libs-Package-Forked-3.2.1")

            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ok)
            self.assertTrue(result.ready)
            self.assertTrue(result.vcpkg_staged)
            self.assertTrue(result.restore_patched)
            self.assertEqual(result.flavor, "fork")
            self.assertEqual(result.profile, "fork-fetch")

            for name in source_prep.VCPKG_LIBS:
                target = root / source_prep.VCPKG_REL / name
                self.assertTrue(target.is_file(), f"缺库 {target}")
                self.assertEqual(target.read_bytes(),
                                 (pool / source_prep._SHARED_LIB_PATHS[name]).read_bytes())
            text = (root / "tools" / "restore-deps.ps1").read_text(encoding="utf-8")
            self.assertIn(source_prep._RESTORE_GUARD, text)

    def test_fork_without_vcpkg_ref_untouched(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            self._make_pool(work)
            root = self._make_fork(
                work / "project" / "XXMI-Libs-Package-Forked-2.0.0", vcpkg_ref=False)
            profile = source_prep.detect_build_profile(str(root))
            self.assertFalse(profile.vcpkg)
            result = source_prep.prepare_source(str(root))
            self.assertFalse(result.vcpkg_staged)
            self.assertFalse(result.restore_patched)
            self.assertFalse((root / source_prep.VCPKG_REL).exists())


if __name__ == "__main__":
    unittest.main()
