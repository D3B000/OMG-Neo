"""编译入口环境准备：VS 内 cmake 注入 PATH + 代理变量大小写清理。"""
import os
import sys
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_backend import BACKEND

OMGLITE_SRC = BACKEND.parent / "OMGLite" / "src"
if str(OMGLITE_SRC) not in sys.path:
    sys.path.insert(0, str(OMGLITE_SRC))
from omg.core import alchemy  # noqa: E402


class BuildEnvironmentTests(unittest.TestCase):
    def test_cmake_in_path_leaves_environment_untouched(self):
        fake_cmake = os.path.join("C:", "tools", "cmake.exe")
        with patch.object(alchemy.shutil, "which", return_value=fake_cmake), \
             patch.object(alchemy, "_vs_cmake_dir") as locate:
            with alchemy._build_environment() as info:
                self.assertEqual(info["cmake_path"], "")
            locate.assert_not_called()

    def test_vs_cmake_prepended_and_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            cmake_dir = os.path.join(temp, "vs-cmake", "bin")
            original_path = os.environ.get("PATH", "")
            with patch.object(alchemy.shutil, "which", return_value=None), \
                 patch.object(alchemy, "_vs_cmake_dir", return_value=cmake_dir):
                with alchemy._build_environment() as info:
                    self.assertEqual(info["cmake_path"], cmake_dir)
                    self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], cmake_dir)
                    self.assertIn(original_path, os.environ["PATH"])
                self.assertEqual(os.environ.get("PATH", ""), original_path)

    def test_duplicate_proxy_removed_and_restored(self):
        # Windows 的 os.environ 大小写不敏感：HTTP_PROXY/http_proxy 是同一个键，
        # 因此 patch 后实际只保留一个值；编译期两种写法都必须查不到。
        scoped = {"HTTP_PROXY": "http://upper", "http_proxy": "http://lower",
                  "HTTPS_PROXY": "https://upper", "https_proxy": "https://lower"}
        with patch.dict(os.environ, scoped):
            original_http = os.environ.get("http_proxy")
            original_https = os.environ.get("https_proxy")
            with patch.object(alchemy.shutil, "which", return_value="cmake"), \
                 patch.object(alchemy, "_vs_cmake_dir", return_value=""):
                with alchemy._build_environment() as info:
                    self.assertEqual(sorted(info["proxies_cleaned"]),
                                     ["http_proxy", "https_proxy"])
                    self.assertNotIn("http_proxy", os.environ)
                    self.assertNotIn("HTTP_PROXY", os.environ)
                    self.assertNotIn("https_proxy", os.environ)
                    self.assertNotIn("HTTPS_PROXY", os.environ)
                self.assertEqual(os.environ.get("http_proxy"), original_http)
                self.assertEqual(os.environ.get("https_proxy"), original_https)

    def test_lowercase_proxy_kept_when_no_uppercase_duplicate(self):
        # 只有小写时同样要移除：Windows 上大小写指向同一项，POSIX 上则保留
        # 大写（这里没有大写，所以两种平台都不该在编译期看到 http_proxy）。
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HTTP_PROXY", None)
            os.environ.pop("https_proxy", None)
            os.environ["http_proxy"] = "only-lower"
            with patch.object(alchemy.shutil, "which", return_value="cmake"), \
                 patch.object(alchemy, "_vs_cmake_dir", return_value=""):
                with alchemy._build_environment() as info:
                    self.assertIn("http_proxy", info["proxies_cleaned"])
                    self.assertNotIn("http_proxy", os.environ)
                self.assertEqual(os.environ.get("http_proxy"), "only-lower")

    def test_temp_mixed_slash_normalized_and_restored(self):
        # Flutter 注入的 '<dataRoot>/temp' 混用斜杠，编译期须规范为反斜杠，
        # 否则 cl.exe 的 LTCG _CL_*.gl 中间文件报 C1083 Invalid argument。
        mixed = r"G:\ObjNotFound\Tool4game\OMG-Neo/AppData/temp"
        scoped = {"TEMP": mixed, "TMP": mixed, "HTTP_PROXY": "unused"}
        with patch.dict(os.environ, scoped):
            os.environ.pop("http_proxy", None)
            os.environ.pop("https_proxy", None)
            with patch.object(alchemy.shutil, "which", return_value="cmake"), \
                 patch.object(alchemy, "_vs_cmake_dir", return_value=""):
                with alchemy._build_environment() as info:
                    self.assertEqual(sorted(info["paths_normalized"]), ["TEMP", "TMP"])
                    self.assertEqual(os.environ["TEMP"], os.path.normpath(mixed))
                    self.assertEqual(os.environ["TMP"], os.path.normpath(mixed))
                    self.assertNotIn("/", os.environ["TEMP"])
                self.assertEqual(os.environ["TEMP"], mixed)
                self.assertEqual(os.environ["TMP"], mixed)

    def test_temp_native_path_left_untouched(self):
        native = r"G:\ObjNotFound\Tool4game\OMG-Neo\AppData\temp"
        with patch.dict(os.environ, {"TEMP": native, "TMP": native}):
            with patch.object(alchemy.shutil, "which", return_value="cmake"), \
                 patch.object(alchemy, "_vs_cmake_dir", return_value=""):
                with alchemy._build_environment() as info:
                    self.assertEqual(info["paths_normalized"], [])
                    self.assertEqual(os.environ["TEMP"], native)

    def test_vs_cmake_dir_from_msbuild_install_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "VS"
            cmake_bin = (root / "Common7" / "IDE" / "CommonExtensions" /
                         "Microsoft" / "CMake" / "CMake" / "bin")
            cmake_bin.mkdir(parents=True)
            (cmake_bin / "cmake.exe").touch()
            msbuild = str(root / "MSBuild" / "Current" / "Bin" / "MSBuild.exe")
            with patch.object(alchemy.build_env, "locate_msbuild",
                              return_value=(msbuild, "VS18")):
                self.assertEqual(alchemy._vs_cmake_dir(), str(cmake_bin))

    def test_build_project_applies_environment_during_run_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-1.4.5"
            root.mkdir(parents=True)
            (root / alchemy.SOLUTION_NAME).touch()
            seen = {}

            def fake_run_build(**kwargs):
                seen["cmake_first"] = os.environ.get("PATH", "").split(os.pathsep)[0]
                seen["lower_proxy"] = os.environ.get("http_proxy")
                return True, {"ok": True}

            bundle = SimpleNamespace(run_build=fake_run_build)
            prep = SimpleNamespace(changed=False, ok=True, detail="ok")
            with patch.object(alchemy, "project_dir_for", return_value=str(root)), \
                 patch.object(alchemy, "load_ritual_bundle", return_value=bundle), \
                 patch.object(alchemy.source_prep, "prepare_source", return_value=prep), \
                 patch.object(alchemy, "ensure_dirs"), \
                 patch.object(alchemy.shutil, "which", return_value=None), \
                 patch.object(alchemy, "_vs_cmake_dir", return_value=r"C:\VS\CMake\bin"), \
                 patch.dict(os.environ, {"HTTP_PROXY": "upper", "http_proxy": "lower"}):
                original_proxy = os.environ.get("http_proxy")
                ok, _ = alchemy.build_project("1.4.5")
                self.assertTrue(ok)
                self.assertEqual(seen["cmake_first"], r"C:\VS\CMake\bin")
                self.assertIsNone(seen["lower_proxy"])
                self.assertEqual(os.environ.get("http_proxy"), original_proxy)


if __name__ == "__main__":
    unittest.main()
