"""构建前预处理：v143/v145 双向向下兼容配置与工具集版本校验。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omg.core import build_env, source_prep


VCXPROJ = """<?xml version="1.0" encoding="utf-8"?>
<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">
  <PropertyGroup Condition="'$(Configuration)|$(Platform)'=='Release|x64'">
    <PlatformToolset>v145</PlatformToolset>
  </PropertyGroup>
  <ItemDefinitionGroup>
    <PostBuildEvent>
      <Command>powershell -File tools/generate-version.ps1</Command>
    </PostBuildEvent>
  </ItemDefinitionGroup>
</Project>
"""
# 上面的 Exec 写法在真实工程里是自闭合节点，这里单独给 patch_version_exec 用
VCXPROJ_EXEC = VCXPROJ.replace(
    "<Command>powershell -File tools/generate-version.ps1</Command>",
    '<Exec Command="powershell -File tools/generate-version.ps1" />',
)


class SourcePrepCompatTests(unittest.TestCase):
    def _make_project(self, root: Path):
        entry = root / "DirectX11" / "DirectX11.vcxproj"
        entry.parent.mkdir(parents=True)
        entry.write_text(VCXPROJ_EXEC, encoding="utf-8-sig")
        return entry

    def test_v145_downgraded_when_msvc_too_old(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-Forked-1.3.4-nhd.44"
            entry = self._make_project(root)
            with patch.object(source_prep, "has_cpp23_toolset", return_value=False):
                result = source_prep.prepare_source(str(root))
                self.assertTrue(result.ok)
                self.assertTrue(result.toolset_patched)
                self.assertTrue(result.header_written)
                self.assertTrue(result.exec_patched)
                text = entry.read_text(encoding="utf-8-sig")
                self.assertIn("<PlatformToolset>v143</PlatformToolset>", text)
                self.assertNotIn("v145", text)
                self.assertIn('ContinueOnError="true"', text)
                self.assertTrue((root / "version.generated.h").is_file())
                again = source_prep.prepare_source(str(root))
                self.assertFalse(again.changed)
                self.assertFalse(again.toolset_patched)

    def test_v145_kept_when_msvc_52_available(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-Forked-1.3.4-nhd.44"
            entry = self._make_project(root)
            with patch.object(source_prep, "has_cpp23_toolset", return_value=True):
                result = source_prep.prepare_source(str(root))
                self.assertTrue(result.ok)
                self.assertFalse(result.toolset_patched)
                self.assertIn("v145", entry.read_text(encoding="utf-8-sig"))

    def test_probe_toolsets_distinguishes_v143_from_v145(self):
        with tempfile.TemporaryDirectory() as temp:
            cl = Path(temp) / "VC" / "Tools" / "MSVC" / "14.44.35207" / "bin" / "Hostx64" / "x64" / "cl.exe"
            cl.parent.mkdir(parents=True)
            cl.touch()
            ok, detail, missing = build_env.probe_toolsets(temp, ["v143", "v145"])
            self.assertFalse(ok)
            self.assertIn("v143", detail)
            self.assertEqual(missing, ["v145"])

    def test_vs18_msvc_52_does_not_count_as_v143(self):
        """VS18 只装 14.52 时，MSBuild 仍找不到 v143，源码必须切到 v145。"""
        with tempfile.TemporaryDirectory() as temp:
            cl = Path(temp) / "VC" / "Tools" / "MSVC" / "14.52.37025" / "bin" / "Hostx64" / "x64" / "cl.exe"
            cl.parent.mkdir(parents=True)
            cl.touch()
            ok, detail, missing = build_env.probe_toolsets(temp, ["v143", "v145"])
            self.assertFalse(ok)
            self.assertIn("v145 (14.52.37025)", detail)
            self.assertEqual(missing, ["v143"])

    def test_v143_retargeted_to_v145_on_vs18(self):
        """官方 1.4.5 的 v143 工程在 VS18 上应被改成 v145（MSB8020 规避）。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-1.4.5"
            entry = self._make_project(root)
            entry.write_text(VCXPROJ_EXEC.replace("v145", "v143"), encoding="utf-8-sig")
            with patch.object(source_prep, "has_cpp23_toolset", return_value=True):
                result = source_prep.prepare_source(str(root))
                self.assertTrue(result.ok)
                self.assertTrue(result.toolset_patched)
                text = entry.read_text(encoding="utf-8-sig")
                self.assertIn("<PlatformToolset>v145</PlatformToolset>", text)
                self.assertNotIn("<PlatformToolset>v143</PlatformToolset>", text)


if __name__ == "__main__":
    unittest.main()
