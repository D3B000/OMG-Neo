"""仪式注入锚点：2.0.0 fork 的 DLLMainHook.cpp 必须能被定点注入。"""
import tempfile
import unittest
from pathlib import Path

from omg.core import source_prep


class RitualAnchorTests(unittest.TestCase):
    def _make_project(self, root: Path, body: str):
        entry = root / "DirectX11" / "DirectX11.vcxproj"
        entry.parent.mkdir(parents=True)
        entry.write_text("<Project />", encoding="utf-8")
        hook = root / "DirectX11" / "DLLMainHook.cpp"
        hook.write_text(body, encoding="utf-8")
        return hook

    def test_anchorless_dllmain_gets_compatible_shim(self):
        body = (
            "static void RemoveHooks(bool process_terminating)\n{\n}\n\n"
            "BOOL WINAPI DllMain()\n{\n\tcase DLL_PROCESS_ATTACH:\n\t\tbreak;\n}\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-Forked-2.0.0"
            hook = self._make_project(root, body)
            baseline = hook.with_suffix(".cpp.clean")
            baseline.write_text(body, encoding="utf-8")
            self.assertTrue(source_prep.needs_ritual_anchors(str(root)))
            result = source_prep.prepare_source(str(root))
            self.assertTrue(result.ok)
            self.assertIn("仪式锚点", result.detail)
            for path in (hook, baseline):
                text = path.read_text(encoding="utf-8")
                for anchor in ("CNktHookLib cHookMgr;", "static void RemoveHooks()",
                               "cHookMgr.UnhookAll()", "case DLL_PROCESS_ATTACH:"):
                    self.assertIn(anchor, text)
                self.assertLess(text.index("static void RemoveHooks()"),
                                text.index("case DLL_PROCESS_ATTACH:"))
            self.assertFalse(source_prep.needs_ritual_anchors(str(root)))
            self.assertFalse(source_prep.ensure_ritual_anchors(str(root)))

    def test_existing_anchors_are_left_alone(self):
        body = (
            "CNktHookLib cHookMgr;\n"
            "static void RemoveHooks()\n{\n\tcHookMgr.UnhookAll();\n}\n"
            "BOOL WINAPI DllMain()\n{\n\tcase DLL_PROCESS_ATTACH:\n\t\tbreak;\n}\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "XXMI-Libs-Package-1.4.0"
            hook = self._make_project(root, body)
            self.assertFalse(source_prep.needs_ritual_anchors(str(root)))
            self.assertFalse(source_prep.ensure_ritual_anchors(str(root)))
            self.assertEqual(hook.read_text(encoding="utf-8"), body)


if __name__ == "__main__":
    unittest.main()
