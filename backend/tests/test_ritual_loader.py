"""ritual_loader 双路径加载契约：PYZ 纯 Python 优先，.pyd 回退。"""
import importlib
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / '..' / 'OMGLite' / 'src'
sys.path.insert(0, str(SRC.resolve()))

_MOD = "ritual_bundle"  # 固定契约：loader 挂载的模块名


class RitualLoaderTest(unittest.TestCase):
    def setUp(self):
        # 其它测试可能污染 sys.modules 里的 omg.core.ritual_loader，
        # 每个用例都从磁盘重新加载真实模块，保证自给自足。
        key = 'omg.core.ritual_loader'
        self._saved_module = sys.modules.pop(key, None)
        self.rl = importlib.import_module(key)
        self._mod = self.rl._RITUAL_BUNDLE_MOD
        self._saved_bundle = sys.modules.pop(self._mod, None)

    def tearDown(self):
        sys.modules.pop(self._mod, None)
        if self._saved_bundle is not None:
            sys.modules[self._mod] = self._saved_bundle
        if self._saved_module is not None:
            sys.modules['omg.core.ritual_loader'] = self._saved_module

    def test_pyz_takes_priority_over_pyd(self):
        """PYZ 模块可用时，即使 pyd 存在也优先用 PYZ（拿到最新注入逻辑）。"""
        fake = types.ModuleType(self._mod)
        fake.run_build = lambda **kw: 'pyz'
        with patch.object(self.rl, '_load_from_pyz', return_value=fake), \
             patch.object(self.rl, '_load_from_pyd') as pyd:
            got = self.rl.load_ritual_bundle()
        self.assertIs(got, fake)
        pyd.assert_not_called()

    def test_falls_back_to_pyd(self):
        """PYZ 无此模块时回退到 vendor 的 .pyd。"""
        fake = types.ModuleType(self._mod)
        fake.run_build = lambda **kw: 'pyd'
        with patch.object(self.rl, '_load_from_pyz', return_value=None), \
             patch.object(self.rl, '_load_from_pyd', return_value=fake):
            got = self.rl.load_ritual_bundle()
        self.assertIs(got, fake)

    def test_both_missing_returns_none(self):
        with patch.object(self.rl, '_load_from_pyz', return_value=None), \
             patch.object(self.rl, '_load_from_pyd', return_value=None):
            self.assertIsNone(self.rl.load_ritual_bundle())

    def test_module_cached_in_sys_modules(self):
        """已加载时不重复走加载路径。"""
        fake = types.ModuleType(self._mod)
        sys.modules[self._mod] = fake
        with patch.object(self.rl, '_load_from_pyz') as pyz, \
             patch.object(self.rl, '_load_from_pyd') as pyd:
            self.assertIs(self.rl.load_ritual_bundle(), fake)
        pyz.assert_not_called()
        pyd.assert_not_called()

    def test_pyd_loader_missing_file_returns_none(self):
        with patch.object(self.rl, 'RITUAL_BUNDLE_PYD',
                          str(SRC / '__no_such_pyd__.pyd')):
            self.assertIsNone(self.rl._load_from_pyd())

    def test_extend_omg_path_for_cython_submodules(self):
        """Cython 多模块形态：扩展 omg/omg.domain.__path__ 让子模块可见。"""
        import tempfile
        import omg
        import omg.domain
        with tempfile.TemporaryDirectory() as td:
            fake_omg = Path(td) / 'omg' / 'domain' / 'ritual'
            fake_omg.mkdir(parents=True)
            (fake_omg / 'dummy.pyd').write_bytes(b'')
            with patch.object(self.rl, 'RITUAL_BUNDLE_PYD',
                              str(Path(td) / 'ritual_bundle.pyd')):
                saved_omg = list(getattr(omg, '__path__', []))
                saved_domain = list(getattr(omg.domain, '__path__', []))
                try:
                    self.rl._extend_omg_path_for_pyd()
                    self.assertIn(str(Path(td) / 'omg'), omg.__path__)
                    self.assertIn(str(Path(td) / 'omg' / 'domain'),
                                  omg.domain.__path__)
                finally:
                    omg.__path__ = saved_omg
                    omg.domain.__path__ = saved_domain

    def test_import_does_not_load_bundle(self):
        """import ritual_loader 不应触发 bundle 加载（service 启动约束）。"""
        # 用 stderr 输出结果：logging_setup 在 import 时把 stdout 重定向进
        # logger，print 不会出现在 subprocess 的 stdout 里（项目既有行为）。
        code = (
            "import sys;"
            "sys.path.insert(0, r'%s');"
            "import omg.core.ritual_loader;"
            "sys.stderr.write('RESULT: ' + str('ritual_bundle' in sys.modules))"
            % str(SRC.resolve())
        )
        import subprocess
        result = subprocess.run([sys.executable, '-c', code],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('RESULT: False', result.stderr)


if __name__ == '__main__':
    unittest.main()
