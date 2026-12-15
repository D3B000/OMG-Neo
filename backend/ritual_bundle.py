# backend/ritual_bundle.py
# PyInstaller 打包期入口垫片：把私仓 omg.domain.ritual 的仪式符号重导出到
# 模块顶层，供 omg.core.ritual_loader.load_ritual_bundle() 用普通 import
# 从 PYZ 取用（不必编译 .pyd，绕开 Nuitka 与 VS2026 的兼容问题）。
#
# 打包前由 build_backend_with_ritual.py 把私仓源码临时合并进公开仓
# OMGLite/src/omg/domain/ritual/，使这里的 import 能被 PyInstaller 静态解析；
# 打包结束即清理临时源码，公开仓不保留仪式实现。
from omg.domain.ritual.prlib.transform import (
    analyze_internal,
    apply_patches,
    plan_patches,
)
from omg.domain.ritual.prlib.types import TransformOptions
from omg.domain.ritual.prlib.validate import validate_transformation
from omg.domain.ritual.d3d11_builder import find_msbuild, ALL_SAFE_FILES, run_build
from omg.domain.ritual.d3d11InOMG import run_pack, run_paint
from omg.domain.ritual._upx.upxPlus import compress_with_upx, add_junk_section
from omg.domain.ritual._upx.upxBlurrer import patch_plus_file, patch_pe_file

__all__ = [
    "analyze_internal", "apply_patches", "plan_patches", "TransformOptions",
    "validate_transformation", "find_msbuild", "run_build", "ALL_SAFE_FILES",
    "run_pack", "run_paint", "compress_with_upx", "add_junk_section",
    "patch_plus_file", "patch_pe_file",
]
