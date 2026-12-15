"""
omg.core.ritual_loader — 仪式整包的运行时加载器。

公开仓库不含 ``omg.domain.ritual`` 源码。打包时私仓源码被临时合并进公开仓
并由 PyInstaller 编入 PYZ，入口垫片 ``ritual_bundle`` 以纯 Python 模块随包
分发；旧部署则回退到 Nuitka 编译的 ``ritual_bundle.pyd``。两条路径暴露同一
组符号（prlib 的 analyze_internal / apply_patches / plan_patches /
TransformOptions / validate_transformation、d3d11_builder 的 find_msbuild /
ALL_SAFE_FILES、d3d11InOMG 的 run_pack / run_paint）。

本模块只依赖标准库 + omg.core.paths，刻意不依赖 alchemy，以避免
alchemy / build_env 之间的循环导入——二者都从这里取 load_ritual_bundle()。
"""
from __future__ import annotations

import os
import sys
import importlib.machinery
import importlib.util

from omg.core.paths import BINARIES_DIR
from omg.core.logging_setup import logger

#: 仪式整包编译产物（单一 .pyd）。开发态位于 src/omg/resources/binaries/ritual/，
#: 由 PyInstaller datas 收集到运行态 bin/resources/binaries/ritual/。
RITUAL_BUNDLE_PYD = os.path.join(BINARIES_DIR, "ritual", "ritual_bundle.pyd")

#: 挂到 sys.modules 的模块名。
#: 必须与 .pyd 导出的初始化函数一致：CPython 会按导入时使用的模块名查找
#: ``PyInit_<name>``。Nuitka 以入口 ritual_bundle.py 编译，导出的是
#: ``PyInit_ritual_bundle``，故此处只能用 "ritual_bundle"；若改成其它名字，
#: 加载会报 "dynamic module does not define module export function"。
_RITUAL_BUNDLE_MOD = "ritual_bundle"

#: Cython BFS 加速模块，随包单独分发（与 ritual_bundle.pyd 同目录）。
#: Nuitka 无法把扩展模块(.pyd)嵌入单一 bundle（报 "Extension modules cannot
#: be inspected"），故 Cython 加速只能随包分发；其源码 _cython_analysis.pyx 是
#: 重度 C 级实现（malloc / C 数组 / 位图），改写成纯 Python 会丢失全部收益，
#: 因此不做重写，改为运行期预注册。
CYTHON_ANALYSIS_PYD = os.path.join(BINARIES_DIR, "ritual", "_cython_analysis.pyd")

#: 必须与 pyd 导出的 PyInit__cython_analysis 一致（已扫二进制确认），
#: 且正好等于 bundle 内 analysis.py 所 import 的名字。
_CYTHON_ANALYSIS_MOD = "_cython_analysis"


def ensure_cython_analysis() -> bool:
    """把随包分发的 ``_cython_analysis.pyd`` 注册为顶层模块 ``_cython_analysis``。

    bundle 内 ``analysis.py`` 的 ``import _cython_analysis`` 是运行期真实 import
    （Nuitka 无法静态解析扩展模块），会先查 ``sys.modules``；此处提前注册即可命中，
    从而启用 Cython BFS。注册失败则 prlib 自动回落纯 Python BFS（结果一致、较慢）。

    Returns:
        True 表示 Cython BFS 加速可用。
    """
    if _CYTHON_ANALYSIS_MOD in sys.modules:
        return True
    if not os.path.isfile(CYTHON_ANALYSIS_PYD):
        return False
    try:
        loader = importlib.machinery.ExtensionFileLoader(
            _CYTHON_ANALYSIS_MOD, CYTHON_ANALYSIS_PYD
        )
        spec = importlib.util.spec_from_file_location(
            _CYTHON_ANALYSIS_MOD, CYTHON_ANALYSIS_PYD, loader=loader
        )
        if spec is None:
            return False
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        sys.modules[_CYTHON_ANALYSIS_MOD] = mod
        return True
    except Exception:
        logger.warning("Cython 加速模块注册失败: %s",
                       CYTHON_ANALYSIS_PYD, exc_info=True)
        return False


def _load_from_pyz():
    """从 PyInstaller PYZ（或开发态 sys.path）加载纯 Python 的 ritual_bundle。

    PyInstaller 打包时把私仓 ``omg.domain.ritual`` 源码打进 PYZ，入口垫片
    ``ritual_bundle.py`` 以普通模块形式随包分发。与 .pyd 路径加载相比，
    这条路不依赖 Nuitka 编译器，是本机构建能拿到最新注入逻辑的主路径。

    ``test_memory`` 要求 service 启动阶段不加载 ritual_bundle —— 本函数只在
    :func:`load_ritual_bundle` 被显式调用时执行，import 本模块不触发。
    """
    try:
        import importlib
        return importlib.import_module(_RITUAL_BUNDLE_MOD)
    except Exception:
        # 打包环境里 PYZ 无此模块、或开发态私仓源码不在 sys.path —— 正常，
        # 回退到 vendor 里的旧 .pyd。用 debug 级，避免每次状态查询都告警。
        logger.debug("ritual_bundle 不在 PYZ/sys.path，回退 .pyd 加载",
                     exc_info=True)
        return None


def _extend_omg_path_for_pyd():
    """让 Cython 编译的 ``omg.domain.ritual.*`` 子模块可被 import 找到。

    Cython 一个 .py → 一个 .pyd，无法像 Nuitka 那样烘焙进单一文件。
    部署时这些子模块放在 vendor/ritual/omg/domain/ritual/ 下。公开仓的
    ``omg`` 是普通包（有 __init__.py），sys.modules 里已锁定它的路径，
    单纯把 vendor/ritual 加进 sys.path 不会生效——必须扩展 ``omg.__path__``。

    对 Nuitka 的单文件 pyd（无子模块目录）也无害：目录不存在就跳过。
    """
    pyd_dir = os.path.dirname(RITUAL_BUNDLE_PYD)
    # Cython 产物镜像了包结构：vendor/ritual/omg/domain/ritual/*.pyd。
    # omg / omg.domain 都是普通包，__path__ 在首次导入时锁定，必须显式扩展。
    omg_pkg_dir = os.path.join(pyd_dir, "omg")
    if not os.path.isdir(omg_pkg_dir):
        return
    try:
        import omg
        paths = list(getattr(omg, "__path__", []))
        if omg_pkg_dir not in paths:
            paths.append(omg_pkg_dir)
            omg.__path__ = paths
        # omg.domain 的 __path__ 独立于 omg.__path__，需单独扩展，
        # 否则 import omg.domain.ritual 只会搜公开仓的 omg/domain/。
        import omg.domain
        domain_pkg_dir = os.path.join(omg_pkg_dir, "domain")
        dpaths = list(getattr(omg.domain, "__path__", []))
        if domain_pkg_dir not in dpaths:
            dpaths.append(domain_pkg_dir)
            omg.domain.__path__ = dpaths
        logger.debug("扩展 omg/omg.domain.__path__: %s", omg_pkg_dir)
    except Exception:
        logger.debug("扩展 omg.__path__ 失败", exc_info=True)


def _load_from_pyd():
    """回退路径：按文件路径加载编译的 ``ritual_bundle.pyd``。

    兼容两种产物：Nuitka 单文件 pyd，以及 Cython 编译的一组 pyd
    （入口 + omg/domain/ritual/ 子模块目录）。
    """
    if not os.path.isfile(RITUAL_BUNDLE_PYD):
        return None
    # Cython 多模块形态：先让子模块目录可见
    _extend_omg_path_for_pyd()
    try:
        loader = importlib.machinery.ExtensionFileLoader(
            _RITUAL_BUNDLE_MOD, RITUAL_BUNDLE_PYD
        )
        spec = importlib.util.spec_from_file_location(
            _RITUAL_BUNDLE_MOD, RITUAL_BUNDLE_PYD, loader=loader
        )
        if spec is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        sys.modules[_RITUAL_BUNDLE_MOD] = mod
        return mod
    except Exception:
        logger.warning("仪式整包加载失败: %s", RITUAL_BUNDLE_PYD, exc_info=True)
        return None


def load_ritual_bundle():
    """加载仪式整包，返回模块；不可用返回 ``None``。

    加载优先级：

    1. ``sys.modules`` 已有缓存（幂等）
    2. PyInstaller PYZ / 开发态 sys.path 中的纯 Python ``ritual_bundle``
       —— 打包时由私仓源码编入，包含最新注入逻辑，不依赖 Nuitka 编译
    3. vendor 目录下编译的 ``ritual_bundle.pyd``（Nuitka 单文件，或
       Cython 入口 + omg/domain/ritual/ 子模块目录）

    加载 bundle 前会先尝试注册 Cython BFS 加速模块，使 bundle 内
    ``import _cython_analysis`` 能命中。两种路径都保持懒加载，满足
    service 启动不加载仪式的约束。
    """
    # 先挂 Cython 加速，再加载 bundle（bundle 内的 import 才会命中 sys.modules）
    ensure_cython_analysis()
    if _RITUAL_BUNDLE_MOD in sys.modules:
        return sys.modules[_RITUAL_BUNDLE_MOD]
    mod = _load_from_pyz()
    if mod is not None:
        return mod
    return _load_from_pyd()
