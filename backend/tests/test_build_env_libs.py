"""Regression: $(SolutionDir) in AdditionalDependencies must not be reported
as a missing static library (the .lib files really exist under the source root).

Headless-only; the compiled ritual pyd is stubbed because importing it from a
bare Python process can terminate the interpreter silently.
"""
import sys
import tempfile
import types
import unittest
from pathlib import Path

SRC = r"G:/ObjNotFound/Tool4game/Landfill/OMG-RE/OMG-Neo/OMGLite/src"
sys.path.insert(0, SRC)

import omg.core  # noqa: F401  (ensure the package exists before stubbing)

_stub = types.ModuleType("omg.core.ritual_loader")
_stub.load_ritual_bundle = lambda: None
sys.modules.setdefault("omg.core.ritual_loader", _stub)

from omg.core import build_env  # noqa: E402

VCXPROJ = r'''<?xml version="1.0" encoding="utf-8"?>
<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">
  <PropertyGroup Condition="'$(Configuration)|$(Platform)'=='Release|x64'">
    <PlatformToolset>v143</PlatformToolset>
    <WindowsTargetPlatformVersion>10.0</WindowsTargetPlatformVersion>
  </PropertyGroup>
  <ItemDefinitionGroup Condition="'$(Configuration)|$(Platform)'=='Release|x64'">
    <Link><AdditionalDependencies>{macro}ThirdPartyLibs\MinHook-lib\x64-windows-static\lib\minhook.x64.lib;XINPUT9_1_0.lib</AdditionalDependencies></Link>
  </ItemDefinitionGroup>
  <ItemGroup><ClCompile Include="main.cpp" /></ItemGroup>
</Project>
'''

LIB_REL = Path("ThirdPartyLibs") / "MinHook-lib" / "x64-windows-static" / "lib" / "minhook.x64.lib"


class SolutionDirMacroTest(unittest.TestCase):
    def _make_tree(self, macro="$(SolutionDir)", with_lib=True):
        tmp = tempfile.TemporaryDirectory(prefix="build-env-macro-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        dx = root / "DirectX11"
        dx.mkdir(parents=True)
        (dx / "DirectX11.vcxproj").write_text(VCXPROJ.format(macro=macro), encoding="utf-8")
        lib = root / LIB_REL
        if with_lib:
            lib.parent.mkdir(parents=True, exist_ok=True)
            lib.write_bytes(b"fake lib")
        return root, lib

    def _libs_item(self, needs):
        items = build_env.check_project(needs)
        return next(i for i in items if i.key == "project.libs")

    def test_macro_expands_to_source_root(self):
        root, lib = self._make_tree()
        needs = build_env.inspect_project(str(root))
        self.assertEqual(len(needs.libs), 1, needs.libs)
        entry = needs.libs[0]
        self.assertTrue(Path(entry["abs"]).is_file(), entry["abs"])
        self.assertEqual(Path(entry["abs"]).resolve(), lib.resolve())
        self.assertIn("$(SolutionDir)", entry["raw"])  # raw preserved for UI

    def test_project_libs_is_ok_when_present(self):
        root, _ = self._make_tree()
        item = self._libs_item(build_env.inspect_project(str(root)))
        self.assertEqual(item.status, build_env.STATUS_OK, item.detail)

    def test_macro_name_is_case_insensitive(self):
        root, _ = self._make_tree(macro="$(solutiondir)")
        needs = build_env.inspect_project(str(root))
        self.assertEqual(len(needs.libs), 1)
        self.assertTrue(Path(needs.libs[0]["abs"]).is_file())

    def test_real_missing_lib_is_still_reported(self):
        root, _ = self._make_tree(with_lib=False)
        item = self._libs_item(build_env.inspect_project(str(root)))
        self.assertEqual(item.status, build_env.STATUS_MISS, item.detail)

    def test_real_2_0_0_source_has_all_libs(self):
        real = Path(r"G:/ObjNotFound/Tool4game/OMG-Neo/AppData/build-work/project/XXMI-Libs-Package-Forked-2.0.0")
        if not real.is_dir():
            self.skipTest("real 2.0.0 source not present on this machine")
        needs = build_env.inspect_project(str(real))
        self.assertTrue(needs.libs, "no libs parsed from real source")
        missing = [lib["abs"] for lib in needs.libs if not Path(lib["abs"]).is_file()]
        self.assertEqual(missing, [], missing)


if __name__ == "__main__":
    unittest.main(verbosity=2)
