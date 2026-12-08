"""Build startup traversal and successful compile target regression coverage."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_backend import BACKEND
from build_service import BuildService
import resource_service


class BuildSpeedTests(unittest.TestCase):
    def test_workspace_open_uses_managed_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            service = BuildService.__new__(BuildService)
            service.root = Path(temp) / 'build-work'
            with patch('build_service.subprocess.Popen') as opened:
                self.assertEqual(service.open_workspace(), {})
                opened.assert_called_once_with(['explorer.exe', str(service.root)])
                self.assertTrue(service.root.is_dir())

    def test_tree_checks_ancestors_once_and_rejects_junctions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            nested = root / "project/src"
            nested.mkdir(parents=True)
            for index in range(100):
                (nested / f"{index}.cpp").touch()
            with patch.object(resource_service, "no_links", wraps=resource_service.no_links) as check:
                resource_service.safe_tree(root, root)
                self.assertEqual(check.call_count, 1)
            outside = root.parent / f"{root.name}-missing"
            link = nested / "junction"
            result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(outside)],
                                    capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            try:
                with self.assertRaisesRegex(ValueError, "不支持链接"):
                    resource_service.safe_tree(root, root)
            finally:
                link.rmdir()

    def test_build_gate_follows_environment_report(self):
        # $(SolutionDir) 由 build_env 展开后做存在性判断，门禁不再为「宏误报」
        # 开后门：报告说不行就是不行，避免把 LNK1104 推迟到 MSBuild。
        service = BuildService.__new__(BuildService)
        report = SimpleNamespace(ready=False, blockers=[object()],
                                 to_tip_text=lambda limit: "not ready")
        self.assertEqual(service._build_readiness("1.4.0", report), (False, "not ready"))
        report.ready = True
        self.assertEqual(service._build_readiness("1.4.0", report), (True, "not ready"))

    def test_source_flags_renamed_hook_as_unsupported_injector(self):
        # 官方 1.4.x 把 hook 文件改名为 DllMain.cpp，而仪式包的注入白名单是
        # 编译期常量（实测改模块属性无效），因此只能如实标为「深度注入不可用」。
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-1.4.5"
            (root / "DirectX11").mkdir(parents=True)
            (root / "DirectX11" / "DllMain.cpp").touch()
            bundle = SimpleNamespace(ALL_SAFE_FILES=[r"DirectX11\DLLMainHook.cpp"])
            prep = ModuleType("omg.core.source_prep")
            prep.describe = lambda path: {"label": "[official] official-vcpkg · 1.4.5",
                                          "hook": r"DirectX11\DllMain.cpp",
                                          "notes": [], "ready": True, "blockers": []}
            loader = ModuleType("omg.core.ritual_loader")
            loader.load_ritual_bundle = Mock(return_value=bundle)
            omg, core = ModuleType("omg"), ModuleType("omg.core")
            omg.core, core.ritual_loader, core.source_prep = core, loader, prep
            service = BuildService.__new__(BuildService)
            service.a = SimpleNamespace(project_dir_for=lambda v: str(root))
            service.options = {"project": "1.4.5"}
            service._source_cache = {}
            with patch.dict(sys.modules, {"omg": omg, "omg.core": core,
                                          "omg.core.ritual_loader": loader,
                                          "omg.core.source_prep": prep}):
                info = service.source()
                self.assertFalse(info["injector"]["supported"])
                self.assertIn("深度注入不可用", info["injector"]["note"])
                self.assertIn(info["injector"]["note"], info["notes"])
                # 第二次读取命中缓存，不再重复识别
                self.assertIs(info, service.source())

                bundle.ALL_SAFE_FILES = [r"DirectX11\DllMain.cpp"]
                service._source_cache.clear()
                self.assertTrue(service.source()["injector"]["supported"])

    def test_only_successful_compile_persists_artifact_as_ritual_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = BuildService.__new__(BuildService)
            service.root = root
            service.preferences = root / "build-options.json"
            service.registry = root / "build-products.json"
            service.options = dict(BuildService.defaults, target="previous.dll")
            service.products = {}
            service.environment = {}
            service.project = Mock(return_value="fixture")
            artifact = root / "artifact/d3d11.dll"
            artifact.parent.mkdir()
            service.a = SimpleNamespace(
                ARTIFACT_DLL=str(artifact),
                run_env_check=lambda *args: SimpleNamespace(ready=True, to_tip_text=lambda *args: "ready"),
                build_project=lambda *args, **kwargs: (False, "compile failed"))
            service.state = lambda: {"options": dict(service.options), "products": dict(service.products)}
            worker = SimpleNamespace(cancel=threading.Event(), progress=SimpleNamespace(emit=lambda data: None))
            with self.assertRaisesRegex(ValueError, "compile failed"):
                service.execute("compile", worker, None)
            self.assertEqual(service.options["target"], "previous.dll")
            def compile(*args, **kwargs):
                artifact.write_bytes(b"new build")
                return True, "built"
            service.a.build_project = compile
            result = service.execute("compile", worker, None)
            self.assertEqual(result["build"]["options"]["target"], str(artifact.absolute()))
            self.assertEqual(json.loads(service.preferences.read_text("utf-8"))["target"], str(artifact.absolute()))


if __name__ == "__main__":
    unittest.main()
