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

    def test_macro_lib_false_positive_does_not_block_140(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-1.4.0"
            lib = root / "ThirdPartyLibs" / "x64-windows-static" / "lib" / "minhook.x64.lib"
            lib.parent.mkdir(parents=True)
            lib.touch()
            service = BuildService.__new__(BuildService)
            service.a = SimpleNamespace(project_dir_for=lambda v: str(root))
            blocker = SimpleNamespace(
                key="project.libs",
                detail=r"缺 DirectX11\$(SolutionDir)ThirdPartyLibs\x64-windows-static\lib\minhook.x64.lib")
            report = SimpleNamespace(ready=False, blockers=[blocker],
                                     to_tip_text=lambda limit: "not ready")
            ready, text = service._build_readiness("1.4.0", report)
            self.assertTrue(ready)
            self.assertIn("宏路径误报", text)
            lib.unlink()
            self.assertFalse(service._build_readiness("1.4.0", report)[0])

    def test_injection_retargets_140_and_restores(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-1.4.0"
            (root / "DirectX11").mkdir(parents=True)
            (root / "DirectX11" / "DllMain.cpp").touch()
            original = [r"DirectX11\DLLMainHook.cpp", r"DirectX11\lock.cpp"]
            bundle = SimpleNamespace(ALL_SAFE_FILES=original)
            loader = ModuleType("omg.core.ritual_loader")
            loader.load_ritual_bundle = Mock(return_value=bundle)
            omg = ModuleType("omg")
            core = ModuleType("omg.core")
            omg.core, core.ritual_loader = core, loader
            service = BuildService.__new__(BuildService)
            service.a = SimpleNamespace(project_dir_for=lambda v: str(root))
            with patch.dict(sys.modules, {"omg": omg, "omg.core": core,
                                          "omg.core.ritual_loader": loader}):
                patched = service._prepare_injection("1.4.0", True)
                self.assertIsNotNone(patched)
                self.assertEqual(bundle.ALL_SAFE_FILES[0], r"DirectX11\DllMain.cpp")
                self.assertEqual(original[0], r"DirectX11\DLLMainHook.cpp")
                _, saved = patched
                bundle.ALL_SAFE_FILES = saved
                self.assertEqual(bundle.ALL_SAFE_FILES[0], r"DirectX11\DLLMainHook.cpp")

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
