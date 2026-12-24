"""
omg.core.source_prep —源码工程的「构建前预处理」。

背景
----
XXMI-Libs-Package 从 1.2.0 起，入口工程 ``DirectX11\\DirectX11.vcxproj`` 多了一个
自定义 Target：

.. code-block:: xml

    <Target Name="GenerateVersionHeader" BeforeTargets="PrepareForBuild">
      <Exec Command="powershell.exe ... -File tools\\generate-version.ps1 ..." />
    </Target>

``generate-version.ps1`` 会用 ``git rev-parse`` / ``git describe`` / ``git status``
拼出版本信息写进 ``version.generated.h``，而这些命令**只在 Git 仓库内可用**，
否则脚本第一段就``throw "Not inside a Git repository."``，PowerShell 退出码 1，
MSBuild 记``error MSB3073``，入口工程整个失败 —— d3d11.dll 编不出来。

而便捷构建拉的是 GitHub 自动生成的 **tag 归档 zip**
（``archive/refs/tags/<tag>.zip``），解压后只有 ``.gitattributes`` / ``.gitignore``，
**没有 ``.git`` 目录**，于是 100% 触发。1.1.7 没有这个 Target，所以旧版本能编过。

对策（本模块）
-------------
不去``git init`` 伪造仓库（脚本后续还要 ``remote.origin.url`` 和 ``describe --tags``，
光造空仓库不够，还得commit + tag 整棵树，又慢又脏），改为**让这一步变得可选**：

1. **预写** ``version.generated.h``：版本号直接取自源码目录名
   （``XXMI-Libs-Package-1.2.0`` → 1.2.0.0），``VER_COMMENTS_STR`` 填仓库地址。
   有了它，``version.h`` 的 ``#include "version.generated.h"`` 一定能找到文件，
   版本号也仍然是对的（就是所选的那个 release 版本）。
2. **给那行** ``<Exec>`` **加** ``ContinueOnError="true"``：脚本失败降级为警告，
   不再中断构建。反正头文件已经由第1 步备好，脚本跑不跑都不影响结果。

两条都是**幂等**的，且都以「``.git`` 存在则原样跳过」为前提 —— 用户若自行
``git clone`` 了源码，走的还是上游原生流程，我们不碰。

时机
----
解压完成后调一次（``download_and_extract``），构建前再调一次兜底
（``build_project``）—— 后者是为了让**已经躺在 project/ 里的老目录**
（如本次失败的 1.2.0）也能被就地修好，不必让用户重新下载一遍源码。

只依赖标准库，headless 可直接导入与自测。

工具集兼容（Forked-1.3.4-nhd.44）
--------------------------------
上游 fork 把全部 ``.vcxproj`` 的 ``PlatformToolset`` 从 v143 升到 v145，并在
``tools/msbuild/Cxx23.props`` 里加了硬门槛：v145 要求 VS2026 18.12 + MSVC
14.52。源码实际只用到 ``std::expected``，本机 MSVC 14.44 在
``/std:c++23preview``（v170 目标里 ``stdcpp23`` 映射到此开关）下已经能编过。
因此本机没装 14.52+ 时，把 v145 就地降级为 v143；``Cxx23.props`` 的守卫因为
``PlatformToolset != v145`` 而自动失效，无需改动 props。装了 VS2026 的机器
跳过该补丁，继续走上游原生的 v145 流程。

hook 文件改名（官方 1.4.x）
--------------------------
官方 1.4.0 起把 ``DirectX11\\DLLMainHook.cpp`` 改名为 ``DirectX11\\DllMain.cpp``
（内容结构不变，仍是 ``BOOL WINAPI DllMain`` + ``case DLL_PROCESS_ATTACH:``）。
仪式注入器的锚点策略必须跟着文件走，因此 :func:`ritual_hook_file` 按
:data:`DLLMAIN_HOOK_CANDIDATES` 择一；否则 1.4.x 会被误判成「没有 hook 文件」
而静默跳过锚点。

识别与策略描述
--------------
:func:`describe` 只读地汇总一次识别结果（flavor / profile / 工具集 / 依赖方案 /
待处理项 / 阻塞项），供 UI 与日志展示；它不写盘，可以随时调用。
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import shutil
from typing import List, NamedTuple, Optional

logger = logging.getLogger("OMG")


# ===========================================================================
# 常量
# ===========================================================================
#: 入口工程（与 :mod:`omg.core.build_env` 的 ENTRY_PROJECT 一致）
ENTRY_VCXPROJ = os.path.join("DirectX11", "DirectX11.vcxproj")

#: 源码目录名前缀，与 :mod:`omg.core.alchemy` 的 PROJECT_PREFIX 一致
PROJECT_PREFIX = "XXMI-Libs-Package-"

#: 脚本产出的头文件（version.h 会无条件 #include 它）
GENERATED_HEADER = "version.generated.h"

#: 需要打补丁的那个 Target 名
VERSION_TARGET = "GenerateVersionHeader"

#: 匹配 vcxproj 里那行 Exec（只认带 generate-version.ps1 的，避开 PostBuildEvent 的 xcopy）
_EXEC_RE = re.compile(
    r"<Exec\b(?=[^>]*generate-version\.ps1)(?![^>]*ContinueOnError)[^>]*/>",
    re.IGNORECASE,
)

#: 目录名尾部的版本号：XXMI-Libs-Package-1.2.0 → 1.2.0
_VERSION_SUFFIX_RE = re.compile(r"(\d+(?:\.\d+)*)\s*$")

#: 官方仓库地址（写进 VER_COMMENTS_STR，语义上等价于脚本里的 remote.origin.url）
UPSTREAM_URL = "https://github.com/SpectrumQT/XXMI-Libs-Package"

#: 工具集向下兼容配置：源码 v145/v143 双向切到本机 MSBuild 真正能用的工具集。
#: VS18 只装 MSVC 14.52 时，v143 会触发 MSB8020，必须改成 v145；
#: 反过来老机器只有 VS2022 14.3x 时，v145 要降成 v143。
_TOOLSET_RE = re.compile(
    r"(<PlatformToolset\b[^>]*>)\s*v(143|145)\s*(</PlatformToolset\s*>)",
    re.IGNORECASE,
)
_TOOLSET_V143 = "v143"
_TOOLSET_V145 = "v145"
#: v145 的 Cxx23.props 明确要求 MSVC 14.52（VS2026 18.12）
_CPP23_MSVC_MIN = (14, 52)

#: 仪式包对 DLLMainHook.cpp 做定点死代码注入时依赖的锚点。2.0.0 fork 改写了
#: hook 实现，只保留 ``case DLL_PROCESS_ATTACH:``，导致只插调用不插定义，
#: MSBuild 报 C3861。这里补一个无副作用的兼容壳，让注入器补齐定义。
DLLMAIN_HOOK = os.path.join("DirectX11", "DLLMainHook.cpp")
#: 官方 1.4.x 把 hook 文件改名为 DllMain.cpp，锚点内容与注入规则不变；
#: 按「存在哪个用哪个」择一，避免 1.4.x 被判成没有 hook 文件。
DLLMAIN_HOOK_CANDIDATES = (DLLMAIN_HOOK, os.path.join("DirectX11", "DllMain.cpp"))
RITUAL_ANCHOR_MARKER = "// Animibox ritual injector anchors"
_RITUAL_ANCHORS = (
    "CNktHookLib cHookMgr;",
    "static void RemoveHooks()",
    "cHookMgr.UnhookAll()",
)

# ---------------------------------------------------------------------------
# 官方版 vcpkg 依赖（1.4.5+）
# ---------------------------------------------------------------------------
# 目录名只有版本号的是 XXMI 官方维护版；带 Forked 字样的是爱好者 fork。
# 官方版 1.4.5 起把静态库改成 vcpkg 恢复：入口工程 BeforeTargets=PrepareForBuild
# 调 tools\restore-deps.ps1，脚本第一步就 `git submodule sync`，tag 归档 ZIP 无
# .git → throw → MSB3073。而 fork 自带 ThirdPartyLibs\*-lib\，走的是另一套布局。
# 因此必须先辨别来源，再决定用哪套依赖方案，不能混用。
FORK_MARKER = "Forked"
RESTORE_DEPS = os.path.join("tools", "restore-deps.ps1")
VCPKG_REL = os.path.join("vcpkg-installed", "x64-windows-static", "lib")
SHARED_LIBS = "ThirdPartyLibs"

#: fork 2.1.x 把 SafetyHook 改成 CMake FetchContent（构建时 git clone
#: cursey/safetyhook + zyantific/zydis），不再像 2.0.x 那样只靠 ThirdPartyLibs
#: 里的预编译库。这里只做识别：首次构建需要联网，或由外部预置 _deps 源码。
SAFETYHOOK_CMAKE = os.path.join(SHARED_LIBS, "SafetyHook", "CMakeLists.txt")

#: 官方版入口工程实际链接的 vcpkg 静态库（Release|x64）；与 vcxproj 的
#: AdditionalDependencies 对齐，debug  cereal 仅 Debug 配置用，本链路只编 Release。
VCPKG_LIBS = (
    "minhook.x64.lib", "pcre2-8.lib", "DirectXTex.lib", "DirectXTK.lib",
)

#: 公共池里“库名 → 相对 ThirdPartyLibs 的路径”（fork 2.0.0 布局）。
_SHARED_LIB_PATHS = {
    "minhook.x64.lib": os.path.join("MinHook-lib", "x64-windows-static", "lib", "minhook.x64.lib"),
    "pcre2-8.lib": os.path.join("pcre2-lib", "x64-windows-static", "lib", "pcre2-8.lib"),
    "DirectXTex.lib": os.path.join("DirectXTex-lib", "x64-windows-static", "lib", "DirectXTex.lib"),
    "DirectXTK.lib": os.path.join("DirectXTK-lib", "x64-windows-static", "lib", "DirectXTK.lib"),
}

#: 官方版 vcxproj 的 include 指向 ``vcpkg-installed/.../include[/directxtk]``，
#: 这些头文件来自 DirectXTK/DirectXTex/MinHook/pcre2 的 vcpkg 包；fork 池里
#: 按 ``*-lib\\x64-windows-static\\include\\`` 原样带着，布置时整棵合并过去。
VCPKG_INCLUDE_REL = os.path.join("vcpkg-installed", "x64-windows-static", "include")
_SHARED_INCLUDE_DIRS = (
    os.path.join("MinHook-lib", "x64-windows-static", "include"),
    os.path.join("pcre2-lib", "x64-windows-static", "include"),
    os.path.join("DirectXTex-lib", "x64-windows-static", "include"),
    os.path.join("DirectXTK-lib", "x64-windows-static", "include"),
)

#: 官方版 submodule 清单：``(目标相对源码路径, 公共池 ThirdPartyLibs 下目录名)``。
#: tag ZIP 会把它们解成空目录；构建前可由前端从公共池（同 gitlink 版本）补齐。
#: 池里也没有时才按 BUILDING.md 要求阻断，提示改用完整 Git clone。
OFFICIAL_SUBMODULES = (
    (os.path.join(SHARED_LIBS, "d3d12"), "d3d12"),
    (os.path.join(SHARED_LIBS, "utfcpp"), "utfcpp"),
)

#: 下载阶段解析 gitlink 后写入源码根的隐藏清单（由 omg.core.submodule_pins 写）。
PINS_MANIFEST = ".omg-submodule-pins.json"
#: 精确 submodule 缓存：<公共池>/_pinned/<owner>__<repo>/<sha>/。
PINNED_DIR = "_pinned"
PIN_MARKER = ".omg-pinned.json"
_SAFE_GITHUB_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_GITHUB_URL_RE = re.compile(
    r"^https?://github\.com/([^/#]+)/([^/#]+?)(?:\.git)?/?$", re.IGNORECASE)
_GITMODULE_SECTION_RE = re.compile(r'^\s*\[submodule\s+"?([^"\]]+)"?\]\s*$')
_GITMODULE_KV_RE = re.compile(r"^\s*(path|url)\s*=\s*(.+?)\s*$", re.IGNORECASE)


#: restore-deps.ps1 的离线 guard 标记（幂等）
_RESTORE_GUARD = "# Animibox offline source-package guard"
_RESTORE_GUARD_BLOCK = (
    "\n" + _RESTORE_GUARD + "\n"
    "# Tag archives have no .git, so `git submodule sync` below would always throw.\n"
    "# The build frontend stages the pinned libs from the shared ThirdPartyLibs pool\n"
    "# into vcpkg-installed before the build; when they are present, finish here\n"
    "# instead of cloning/bootstrapping vcpkg over the network.\n"
    "$_animiboxRepo = $PSScriptRoot | Split-Path -Parent\n"
    "$_animiboxLibDir = Join-Path $_animiboxRepo \"vcpkg-installed\\x64-windows-static\\lib\"\n"
    "$_animiboxRequired = @(\n"
    "    \"minhook.x64.lib\", \"pcre2-8.lib\", \"DirectXTex.lib\", \"DirectXTK.lib\"\n"
    ")\n"
    "$_animiboxMissing = @($_animiboxRequired | Where-Object {\n"
    "    !(Test-Path -LiteralPath (Join-Path $_animiboxLibDir $_))\n"
    "})\n"
    "if ($_animiboxMissing.Count -eq 0) {\n"
    "    Write-Host \"Animibox: offline source package, using pre-staged vcpkg libs.\" -ForegroundColor Green\n"
    "    return\n"
    "}\n"
)


# ===========================================================================
# 结果类型
# ===========================================================================
class PrepResult(NamedTuple):
    """一次预处理的结果。``changed`` 为 False 表示无需 / 无法处理。"""

    changed: bool                  # 是否真的改了磁盘
    header_written: bool           # 是否补写了 version.generated.h
    exec_patched: bool             # 是否给 Exec 加了 ContinueOnError
    skipped: str                   # 跳过原因（中文，仅供日志/UI 展示）
    detail: str                    # 一行摘要
    toolset_patched: bool = False  # 是否把 v145 降级成 v143
    ready: bool = True             # prepare_source 明确给出的「可以继续构建」结论
    anchors_patched: bool = False  # 是否补了 DLLMainHook 仪式注入锚点
    vcpkg_staged: bool = False     # 是否从公共 ThirdPartyLibs 布置了 vcpkg 库
    restore_patched: bool = False  # 是否给 restore-deps.ps1 加了离线 guard
    flavor: str = "official"       # official（纯版本号）/ fork（爱好者分支）
    profile: str = "official-vcpkg"  # 本次实际采用的编译配置
    submodules_pending: bool = False  # 官方版缺少 DirectX-Headers/utfcpp submodule
    submodules_staged: bool = False  # 是否布置了官方 submodule（精确缓存或旧池）
    submodule_pin_fallback: bool = False  # gitlink 已知但缓存缺失，回退旧池（未校验提交）

    @property
    def ok(self) -> bool:
        """预处理是否处于「构建可以继续」的状态。

        兼容旧调用：只传 5 个字段时维持原有判定；:func:`prepare_source`
        会用 ``ready`` 明确覆盖（工具集/锚点/vcpkg 补丁单独生效时也应放行）。
        """
        if not self.ready:
            return False
        if any((self.toolset_patched, self.anchors_patched, self.vcpkg_staged,
                self.restore_patched, self.submodules_staged)):
            return True
        return not self.changed or (self.header_written and self.exec_patched)


class BuildProfile(NamedTuple):
    """按源码特征选出的编译配置。

    两套分支不能混用依赖：官方版用 vcpkg 清单 + restore 脚本 + Git submodule，
    fork 用自带的 ``ThirdPartyLibs/*-lib``。这里只描述“应采用哪套策略”，
    是否真的要改磁盘仍由各补丁函数按幂等规则判断。
    """

    flavor: str                 # official / fork
    name: str                   # official-vcpkg / fork-bundled
    vcpkg: bool                 # 走官方版 vcpkg 库布置
    restore_guard: bool         # 给 restore-deps.ps1 加离线 guard
    bundled_libs: bool          # fork 自带预编译库（只作识别，不改源码）
    d3d12: bool                 # 入口工程是否编译 d3d12 源码
    vulkan: bool                # 入口工程是否出现 Vulkan 相关项
    requires_full_clone: bool   # 官方版 submodule 是否缺失（需完整 Git clone）


# ===========================================================================
# 版本号
# ===========================================================================
def version_tuple(root: str) -> Optional[tuple]:
    """从源码目录名解析版本号，返回 ``(major, minor, revision, build)``。

    ``XXMI-Libs-Package-1.2.0`` → ``(1, 2, 0, 0)``；
    ``...-1.4.0.7`` → ``(1, 4, 0, 7)``。解析不出返回 None。
    """
    name = os.path.basename(os.path.normpath(root or ""))
    if name.lower().startswith(PROJECT_PREFIX.lower()):
        name = name[len(PROJECT_PREFIX):]
    match = _VERSION_SUFFIX_RE.search(name)
    if not match:
        return None
    parts = [int(p) for p in match.group(1).split(".")[:4]]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


# ===========================================================================
# 头文件
# ===========================================================================
def render_generated_header(root: str) -> Optional[str]:
    """生成 ``version.generated.h`` 的内容；版本号解析不出返回 None。

    格式与 ``generate-version.ps1`` 的 here-string 逐行对齐（含尾部空行），
    这样即使将来有人在真仓库里跑脚本重新生成，也不会产生无谓diff。
    """
    ver = version_tuple(root)
    if ver is None:
        return None
    major, minor, revision, build = ver
    return (
        f"#define VERSION_MAJOR               {major}\n"
        f"#define VERSION_MINOR               {minor}\n"
        f"#define VERSION_REVISION            {revision}\n"
        f"#define VERSION_BUILD               {build}\n"
        "\n"
        '#define VER_COMPANYNAME_STR         "Built by OMGLite"\n'
        f'#define VER_COMMENTS_STR            "{UPSTREAM_URL}"\n'
        "\n"
    )


def _atomic_write_text(path: str, text: str, bom: bool = False) -> None:
    """原子落盘（.tmp + os.replace），bom=True 时保留 UTF-8 BOM（vcxproj 需要） \\n。

    与 d3dx.ini 那套写入纪律一致：中断时不留半截文件，原文件完好。
    """
    tmp = path + ".omgtmp"
    with open(tmp, "w", encoding="utf-8-sig" if bom else "utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def ensure_generated_header(root: str) -> bool:
    """确保 ``version.generated.h`` 存在。已存在则不动，返回是否新写。"""
    ver = version_tuple(root)
    if ver is None:
        return False
    path = os.path.join(root, GENERATED_HEADER)
    if os.path.isfile(path):
        return False
    content = render_generated_header(root)
    if content is None:
        return False
    try:
        _atomic_write_text(path, content)
    except OSError as e:
        logger.warning("补写 %s 失败: %s", GENERATED_HEADER, e)
        return False
    logger.info("已补写 %s（版本 %s）", GENERATED_HEADER,
                ".".join(str(p) for p in ver))
    return True


# ===========================================================================
# vcxproj 补丁
# ===========================================================================
def _patch_vcxproj_text(text: str) -> Optional[str]:
    """给那行 Exec 加 ``ContinueOnError="true"``；无需改或改不动返回 None。

    以**文本**而非 XML 处理：vcxproj 带 UTF-8 BOM，且 MSBuild 对属性顺序不敏感，
    走 ElementTree 会顺手改掉整份文件的空白与自闭合风格，diff 变成噪音。
    只动匹配到的那一行，其余字节原样保留。
    """
    match = _EXEC_RE.search(text)
    if not match:
        return None
    line = match.group(0)
    # 属性插在标签名之后，与 MSBuild 自己生成的习惯一致
    patched = line.replace("<Exec", '<Exec ContinueOnError="true"', 1)
    return text[:match.start()] + patched + text[match.end():]


def patch_version_exec(root: str) -> bool:
    """给入口工程里 ``GenerateVersionHeader`` 的 Exec 加 ``ContinueOnError``。

    已打过补丁 / 找不到那行/ 文件不可读时返回 False（不抛）。
    """
    path = os.path.join(root, ENTRY_VCXPROJ)
    if not os.path.isfile(path):
        return False
    try:
        # encoding="utf-8-sig" 读掉 BOM，写回时再补上，避免 MSBuild 报文件头非法
        with open(path, "r", encoding="utf-8-sig") as f:
            text = f.read()
        patched = _patch_vcxproj_text(text)
        if patched is None:
            return False
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            f.write(patched)
    except OSError as e:
        logger.warning("补丁 %s 失败: %s", ENTRY_VCXPROJ, e)
        return False
    logger.info("已为 %s 的 GenerateVersionHeader 加 ContinueOnError（源码包非 Git 仓库）",
                ENTRY_VCXPROJ)
    return True


# ===========================================================================
# 工具集向下兼容配置（v143 ↔ v145 双向）
# ===========================================================================
def _vcxproj_files(root: str) -> List[str]:
    """列出源码树里的 vcxproj（跳过构建产物目录，避免改到中间文件）。"""
    out: List[str] = []
    skip = {"x64", "debug", "release", ".git", "ipch"}
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in skip]
        for name in files:
            if name.lower().endswith(".vcxproj"):
                out.append(os.path.join(base, name))
    return sorted(out)


def _toolset_scan(root: str, target: str) -> tuple:
    """一次遍历拿到（声明的工具集, 是否与本机可用工具集不一致）。

    ``declared_toolsets`` 与 ``needs_toolset_patch`` 原本各走一遍源码树，
    在 build.get 这种高频路径上白白多花一倍 IO；这里合并成单次读取。
    """
    declared, mismatch = set(), False
    wanted = (target or "").lower()
    for path in _vcxproj_files(root):
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for match in _TOOLSET_RE.finditer(text):
            flag = "v" + match.group(2)
            declared.add(flag)
            if flag.lower() != wanted:
                mismatch = True
    return sorted(declared), mismatch


#: 本机是否装了 MSVC 14.52+（vswhere 子进程约 50~90ms，进程生命周期内不会变）。
_CPP23_CACHE: Optional[bool] = None


def has_cpp23_toolset(force: bool = False) -> bool:
    """本机是否装了 MSVC 14.52+（VS2026 18.12 / v145 工具集）。

    复用 :mod:`omg.core.build_env` 的探测口径（vswhere → 安装根 → MSVC 版本），
    但在函数内部导入，避免与 build_env 形成模块级循环依赖。
    探测失败一律按「没装」处理 —— 大不了做一次无害的兼容配置。
    结果在进程内缓存：工具链不会在运行期变化，反复起 vswhere 只是拖慢 UI。
    """
    global _CPP23_CACHE
    if _CPP23_CACHE is not None and not force:
        return _CPP23_CACHE
    try:
        from omg.core import build_env
        msbuild, _ = build_env.locate_msbuild()
        if not msbuild:
            _CPP23_CACHE = False
            return _CPP23_CACHE
        install = build_env._install_root(msbuild)
        versions = []
        for path in glob.glob(os.path.join(install, "VC", "Tools", "MSVC", "14.*")):
            if os.path.isdir(path):
                versions.append(build_env._ver_key(os.path.basename(path)))
        _CPP23_CACHE = any(v >= _CPP23_MSVC_MIN for v in versions)
    except Exception as e:  # noqa: BLE001 - 探测异常不能拖垮构建
        logger.debug("C++23 工具集探测失败: %s", e)
        _CPP23_CACHE = False
    return _CPP23_CACHE


def preferred_toolset(cpp23: Optional[bool] = None) -> str:
    """本机 MSBuild 真正能用的工具集：有 14.52 走 v145，否则走 v143。"""
    available = has_cpp23_toolset() if cpp23 is None else cpp23
    return _TOOLSET_V145 if available else _TOOLSET_V143


def needs_toolset_patch(root: str, target: Optional[str] = None) -> bool:
    """源码工具集是否不等于本机可用工具集（只读判断）。"""
    if not root or not os.path.isdir(root):
        return False
    return _toolset_scan(root, target or preferred_toolset())[1]


def patch_toolset(root: str, target: Optional[str] = None) -> bool:
    """把全部 vcxproj 的 v143/v145 统一到本机可用工具集；幂等。

    VS18 只装 MSVC 14.52 时，v143 工程会被 MSBuild 报 MSB8020，必须切成 v145；
    老机器只有 VS2022 14.3x 时，v145 工程仍降成 v143。两条都是向下兼容配置。
    """
    wanted = (target or preferred_toolset()).lower()
    changed = False
    for path in _vcxproj_files(root):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                text = f.read()
            patched = _TOOLSET_RE.sub(
                lambda m: m.group(1) + wanted + m.group(3), text)
            if patched == text:
                continue
            _atomic_write_text(path, patched, bom=True)
            changed = True
        except OSError as e:
            logger.warning("工具集补丁 %s 失败: %s", path, e)
    if changed:
        logger.info("已采用向下兼容配置：工具集统一为 %s", wanted)
    return changed


# ===========================================================================
# 来源辨别（官方版 vs fork）
# ===========================================================================
def source_flavor(root: str) -> str:
    """按**目录结构特征**辨别源码来源：``official`` / ``fork``。

    不能只看目录名——用户可能在任意文件夹里解压源码。真正可靠的是两套分支
    互不兼容的布局特征（来自两个仓库的实际差异）：

    ==============  ============================  ==============================
    特征             official (SpectrumQT)         fork (myparsleycat)
    ==============  ============================  ==============================
    依赖清单         ``vcpkg.json`` +              ``ThirdPartyLibs/*-lib/``
                    ``vcpkg-configuration.json``   （自带预编译 lib/include）
    恢复脚本         ``tools/restore-deps.ps1``    无
    git submodule   d3d12 / utfcpp（空目录）       无
    d3d12 源码      14 个 cpp + d3d12.cpp          无（fork 已剔除）
    ==============  ============================  ==============================

    判定顺序：明显的 fork 专属目录优先（最可靠），其次官方专属文件，最后才用
    目录名 ``Forked`` 兜底。两类特征同时出现时以目录结构为准并记 warning。
    """
    name = os.path.basename(os.path.normpath(root or ""))
    # 目录不存在时只能按名字兜底（单测/UI 预检会传纯目录名）
    if not root or not os.path.isdir(root):
        return "fork" if FORK_MARKER.casefold() in name.casefold() else "official"
    tp = os.path.join(root, "ThirdPartyLibs")
    # fork 专属：自带预编译库目录（官方版 ThirdPartyLibs 下没有 *-lib）
    fork_score = 0
    if os.path.isdir(tp):
        for libdir in ("MinHook-lib", "pcre2-lib", "DirectXTK-lib", "DirectXTex-lib"):
            if os.path.isdir(os.path.join(tp, libdir)):
                fork_score += 1
    # 官方专属：vcpkg 清单 + restore-deps.ps1
    official_score = 0
    if os.path.isfile(os.path.join(root, "vcpkg.json")):
        official_score += 1
    if os.path.isfile(os.path.join(root, RESTORE_DEPS)):
        official_score += 1
    if os.path.isfile(os.path.join(root, ".gitmodules")):
        official_score += 1

    if fork_score >= 2 and official_score == 0:
        return "fork"
    if official_score >= 2 and fork_score == 0:
        return "official"
    # 目录名兜底（旧版 fork 没有 *-lib 目录时）
    if FORK_MARKER.casefold() in name.casefold():
        return "fork"
    if fork_score > official_score:
        return "fork"
    return "official"


def is_official(root: str) -> bool:
    """是否为 XXMI 官方维护版（纯版本号目录名）。"""
    return source_flavor(root) == "official"


def _entry_text(root: str) -> str:
    path = os.path.join(root, ENTRY_VCXPROJ)
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            return f.read().casefold()
    except OSError:
        return ""


def _dir_has_content(path: str) -> bool:
    """目录存在且至少有一个非 ``.git``/标记条目。"""
    if not os.path.isdir(path):
        return False
    with os.scandir(path) as entries:
        return any(entry.name not in (".git", PIN_MARKER) for entry in entries)


def _norm_rel_path(path: str) -> str:
    """把相对路径归一为本机分隔符；拒绝绝对路径 / 盘符 / ``..``。"""
    text = (path or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or ":" in text.split("/")[0]:
        return ""
    parts = [p for p in text.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return ""
    return os.path.normpath("/".join(parts))


def parse_gitmodules(root: str) -> List[dict]:
    """解析源码根 ``.gitmodules``，返回 ``[{name, path, url}]``（只读）。

    ZIP 不含 gitlink 提交号，但保留 ``.gitmodules`` 的路径与地址；
    精确提交号由下载阶段经 GitHub API 解析（见 omg.core.submodule_pins）。
    """
    path = os.path.join(root, ".gitmodules")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    raw_items: List[dict] = []
    current: Optional[dict] = None
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        sec = _GITMODULE_SECTION_RE.match(line)
        if sec:
            current = {"name": sec.group(1).strip(), "path": "", "url": ""}
            raw_items.append(current)
            continue
        kv = _GITMODULE_KV_RE.match(line)
        if current is not None and kv:
            current[kv.group(1).lower()] = kv.group(2).strip()
    out: List[dict] = []
    for item in raw_items:
        rel = _norm_rel_path(item.get("path", ""))
        if rel:
            out.append({"name": item.get("name", ""), "path": rel,
                        "url": item.get("url", "")})
    return out


def _official_submodule_specs(root: str) -> List[dict]:
    """官方 submodule 规格：优先 ``.gitmodules``；解析不到时回退内置两项。

    内置回退兼容只有占位 ``.gitmodules`` 的老源码包/测试夹具。
    """
    parsed = parse_gitmodules(root)
    if parsed:
        return parsed
    return [{"name": os.path.basename(rel), "path": rel, "url": ""}
            for rel, _ in OFFICIAL_SUBMODULES]


def missing_official_submodules(root: str) -> List[str]:
    """官方版中为空/缺失的 submodule 目标相对路径（只读）。"""
    missing: List[str] = []
    for spec in _official_submodule_specs(root):
        if not _dir_has_content(os.path.join(root, spec["path"])):
            missing.append(spec["path"])
    return missing


def official_submodules_missing(root: str) -> bool:
    """官方版 ZIP 是否留下空的 submodule 目录。

    BUILDING.md 要求完整 Git clone；tag ZIP 会把 submodule 解成空目录。
    此时复用 Windows SDK 的 d3d12.h 会因缺 ``ID3D12CommandQueue1`` 报 C3668，
    不能当作“官方版没有 d3d12”来裁剪——那是上游正式编译单元。
    """
    if not is_official(root):
        return False
    if not os.path.isfile(os.path.join(root, ".gitmodules")):
        return False
    return bool(missing_official_submodules(root))


def github_repo_parts(url: str) -> Optional[tuple]:
    """解析 ``https://github.com/<owner>/<repo>[.git]`` → (owner, repo)。"""
    match = _GITHUB_URL_RE.match((url or "").strip())
    if not match:
        return None
    owner, repo = match.group(1), match.group(2)
    if not (_SAFE_GITHUB_PART_RE.match(owner)
            and _SAFE_GITHUB_PART_RE.match(repo)):
        return None
    return owner, repo


def pinned_repo_slug(url: str) -> Optional[str]:
    """GitHub 子仓 → ``owner__repo`` 缓存目录名；非 GitHub 返回 None。"""
    parts = github_repo_parts(url)
    return f"{parts[0]}__{parts[1]}" if parts else None


def pinned_cache_dir(pool_root: str, url: str, sha: str) -> Optional[str]:
    """精确缓存目录 ``<pool>/_pinned/<owner>__<repo>/<sha>``；参数非法返回 None。"""
    slug = pinned_repo_slug(url)
    sha_text = (sha or "").strip().lower()
    if not pool_root or not slug or not _SHA40_RE.match(sha_text):
        return None
    return os.path.join(pool_root, PINNED_DIR, slug, sha_text)


def pinned_cache_ready(cache_dir: Optional[str], url: str, sha: str) -> bool:
    """校验精确缓存：marker 的 url/sha 一致且存在实际文件内容。"""
    if not cache_dir or not os.path.isdir(cache_dir):
        return False
    marker = os.path.join(cache_dir, PIN_MARKER)
    if not os.path.isfile(marker):
        return False
    try:
        with open(marker, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if str(data.get("sha", "")).strip().lower() != (sha or "").strip().lower():
        return False
    if data.get("url") and pinned_repo_slug(str(data["url"])) != pinned_repo_slug(url):
        return False
    return _dir_has_content(cache_dir)


def read_submodule_pins(root: str) -> Optional[dict]:
    """读取源码根 gitlink 清单；不存在/损坏返回 None。"""
    path = os.path.join(root, PINS_MANIFEST)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pin_for(root: str, rel: str) -> Optional[dict]:
    pins = read_submodule_pins(root)
    if not pins:
        return None
    for item in pins.get("submodules") or []:
        if not isinstance(item, dict):
            continue
        if _norm_rel_path(str(item.get("path", ""))) == rel:
            return item
    return None


def _submodule_pool_dir(root: str, pool_name: str,
                        pool_root: Optional[str] = None) -> Optional[str]:
    """公共 ThirdPartyLibs 池里的 submodule 源码目录；无实际内容返回 None。"""
    path = os.path.join(_pool_root_for(root, pool_root), pool_name)
    return path if _dir_has_content(path) else None


def submodule_stage_plan(root: str, pool_root: Optional[str] = None) -> List[dict]:
    """为缺失的官方 submodule 计算布置方案（只读，不访问网络）。

    每项字段：``path`` / ``url`` / ``source``（``pinned``：按 gitlink 精确缓存；
    ``pool``：旧公共池回退；``None``：无可用来源）/ ``pin_sha`` / ``pin_ready`` /
    ``pin_fallback``（已知 gitlink 但精确缓存不可用，只能回退旧池）。

    优先级：精确缓存 → 旧公共池；已知 gitlink 但缓存缺失时回退旧池并标记
    ``pin_fallback``，供上层在 detail/notes 中显式告警。
    """
    if not is_official(root):
        return []
    if not os.path.isfile(os.path.join(root, ".gitmodules")):
        return []
    pool = _pool_root_for(root, pool_root)
    plan: List[dict] = []
    for spec in _official_submodule_specs(root):
        rel = spec["path"]
        if _dir_has_content(os.path.join(root, rel)):
            continue
        url = spec.get("url", "")
        pin = _pin_for(root, rel)
        pin_sha = ""
        pin_ready = False
        pin_known = False
        pin_url = url
        if pin:
            sha = str(pin.get("sha", "")).strip().lower()
            if _SHA40_RE.match(sha):
                pin_known = True
                pin_sha = sha
                pin_url = str(pin.get("url") or url)
                cache = pinned_cache_dir(pool, pin_url, pin_sha)
                pin_ready = pinned_cache_ready(cache, pin_url, pin_sha)
        if pin_ready:
            source = "pinned"
            pin_fallback = False
        elif _submodule_pool_dir(root, os.path.basename(rel), pool_root):
            source = "pool"
            pin_fallback = bool(pin_known)
        else:
            source = None
            pin_fallback = False
        plan.append({"path": rel, "url": pin_url or url, "source": source,
                     "pin_sha": pin_sha, "pin_ready": pin_ready,
                     "pin_fallback": pin_fallback})
    return plan


def needs_submodule_stage(root: str, pool_root: Optional[str] = None) -> bool:
    """官方版 tag ZIP 缺 submodule，且缓存或公共池能提供 → 需要布置。"""
    return any(item["source"] for item in submodule_stage_plan(root, pool_root))


def stage_official_submodules(root: str, pool_root: Optional[str] = None,
                              plan: Optional[List[dict]] = None) -> bool:
    """把缺失的官方 submodule 布置到源码空目录（精确缓存优先，旧池回退）。

    只补「目标目录为空/缺失」且有来源的项；已有内容的目录一律不动。
    精确缓存来自 ``_pinned/<owner>__<repo>/<sha>``（下载阶段写入），复制时排除
    ``.git`` 与 ``.omg-pinned.json``；旧池复制同样排除 ``.git``。幂等。
    已有来源信息写回 ``plan`` 的 ``staged`` 字段（供 detail 区分来源）。
    """
    if not is_official(root):
        return False
    if not os.path.isfile(os.path.join(root, ".gitmodules")):
        return False
    plan = submodule_stage_plan(root, pool_root) if plan is None else plan
    pool = _pool_root_for(root, pool_root)
    copied_files = 0
    staged_any = False
    for item in plan:
        rel = item.get("path", "")
        source = item.get("source")
        if not rel or not source:
            continue
        dest = os.path.join(root, rel)
        if _dir_has_content(dest):
            continue
        src: Optional[str] = None
        skip_names = {".git"}
        if source == "pinned":
            src = pinned_cache_dir(pool, item.get("url", ""), item.get("pin_sha", ""))
            if not src or not pinned_cache_ready(src, item.get("url", ""), item.get("pin_sha", "")):
                # 计划后缓存失效 → 回退旧池并标记告警
                src = _submodule_pool_dir(root, os.path.basename(rel), pool_root)
                if src:
                    source = item["source"] = "pool"
                    item["pin_fallback"] = True
                else:
                    src = None
            else:
                skip_names.add(PIN_MARKER)
        else:
            src = _submodule_pool_dir(root, os.path.basename(rel), pool_root)
        if not src:
            continue
        module_files = 0
        try:
            os.makedirs(dest, exist_ok=True)
            for base, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if d != ".git"]
                sub = os.path.relpath(base, src)
                out_dir = dest if sub == "." else os.path.join(dest, sub)
                os.makedirs(out_dir, exist_ok=True)
                for name in files:
                    if name in skip_names:
                        continue
                    target = os.path.join(out_dir, name)
                    if os.path.isfile(target):
                        continue
                    shutil.copy2(os.path.join(base, name), target)
                    module_files += 1
        except OSError as e:
            logger.warning("布置官方 submodule %s 失败: %s", rel, e)
            continue
        if module_files:
            item["staged"] = True
            staged_any = True
            copied_files += module_files
    if staged_any:
        logger.info("已布置官方 submodule（%d 个文件）", copied_files)
    return staged_any


#: vcxproj 实际链接 vcpkg-installed 静态库的引用特征。fork 3.x 起 fork 分支
#: 也改用这套布局，依赖处理必须跟随实际布局，不能只看 flavor 标签。
_VCPKG_LIB_REF_RE = re.compile(
    r"vcpkg-installed[\\/]x64-windows-static[\\/]lib[\\/]", re.IGNORECASE)


def uses_vcpkg_deps(root: str) -> bool:
    """vcxproj 是否实际引用 ``vcpkg-installed\\...\\lib\\*.lib``（只读）。

    fork 3.2.1 目录名含 ``Forked``、带 ``*-lib`` 与 SafetyHook FetchContent，
    但入口工程链接的是 vcpkg-installed 库，还用 ``BeforeTargets`` 调
    ``restore-deps.ps1``——与官方 1.4.5 同一套依赖机制，必须同样布置库并加 guard。
    """
    if not root or not os.path.isdir(root):
        return False
    for path in _vcxproj_files(root):
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                if _VCPKG_LIB_REF_RE.search(f.read()):
                    return True
        except OSError:
            continue
    return False


def _uses_vcpkg_layout(root: str) -> bool:
    """是否走 vcpkg 依赖机制：官方版，或源码实际引用 vcpkg-installed 库。"""
    return is_official(root) or uses_vcpkg_deps(root)


def detect_build_profile(root: str) -> BuildProfile:
    """按目录名 + 目录结构 + 文件特征选择本次编译配置。

    判定信号（只读取，不改源码）：

    * 官方版：``vcpkg.json`` / ``tools/restore-deps.ps1`` / ``.gitmodules``；
      入口工程含 d3d12 编译项；submodule 目录为空则需完整 clone。
    * fork：``ThirdPartyLibs/*-lib`` 自带预编译库；入口工程无 d3d12，
      2.0.0 起出现 Vulkan 相关项。
    """
    flavor = source_flavor(root)
    text = _entry_text(root)
    official = flavor == "official"
    restore = os.path.isfile(os.path.join(root, RESTORE_DEPS))
    manifest = os.path.isfile(os.path.join(root, "vcpkg.json"))
    tp = os.path.join(root, SHARED_LIBS)
    bundled = any(os.path.isdir(os.path.join(tp, d)) for d in (
        "MinHook-lib", "pcre2-lib", "DirectXTK-lib", "DirectXTex-lib"))
    # fork 3.x 起 fork 分支也用 vcpkg-installed 布局：只要 vcxproj 实际引用，
    # 就按 vcpkg 机制布置库/加 guard，不再用 is_official() 卡住。
    vcpkg = uses_vcpkg_deps(root) or (official and (restore or manifest))
    d3d12 = "d3d12" in text
    vulkan = "vulkan" in text
    requires_full_clone = official and official_submodules_missing(root)
    if official:
        name = "official-vcpkg" if vcpkg else "official-source"
    else:
        # 2.1.x 把 SafetyHook 改成 CMake FetchContent；虽然仍有 *-lib 预编译库，
        # 但首次配置会 git clone 上游，离线机器会卡在这里，故单独命名。
        fetch = os.path.isfile(os.path.join(root, SAFETYHOOK_CMAKE))
        name = ("fork-fetch" if fetch
                else "fork-bundled" if bundled else "fork-source")
    return BuildProfile(flavor, name, vcpkg, vcpkg, bundled,
                        d3d12, vulkan, requires_full_clone)


def _pool_root_for(root: str, pool_root: Optional[str] = None) -> str:
    """公共池根目录：显式 pool_root 优先，否则从源码 root 推导。

    布局固定为 ``<build-work>/project/<version>`` 与 ``<build-work>/ThirdPartyLibs``
    并列——所以从源码根上溯两级就是 build-work。
    """
    if pool_root:
        return os.path.abspath(pool_root)
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(root))), SHARED_LIBS)


def _shared_lib_source(name: str, root: str, pool_root: Optional[str] = None) -> Optional[str]:
    """在公共池里定位某个静态库；找不到返回 None。

    公共池保留 fork 2.0.0 的原始布局（``*-lib\\x64-windows-static\\lib\\``），
    这里按 :data:`_SHARED_LIB_PATHS` 映射；也接受平铺的 ``<pool>/<name>`` 兜底。
    """
    base = _pool_root_for(root, pool_root)
    candidates = []
    rel = _SHARED_LIB_PATHS.get(name)
    if rel:
        candidates.append(os.path.join(base, rel))
    candidates.append(os.path.join(base, name))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def vcpkg_libs_missing(root: str) -> bool:
    """vcpkg-installed 是否缺库（只读，用于构建门禁）。

    官方 1.4.5+ 与 fork 3.2.1+ 都走这套布局；取决于源码是否实际引用
    vcpkg-installed，而非 flavor 标签。

    与 :func:`needs_vcpkg_stage` 的区别：这里不要求公共池能提供——池缺失时也
    必须让门禁拦下构建，否则 restore-deps 会在 MSBuild 里报 MSB3073。
    """
    if not _uses_vcpkg_layout(root):
        return False
    if not (os.path.isfile(os.path.join(root, ENTRY_VCXPROJ))
            and os.path.isfile(os.path.join(root, RESTORE_DEPS))):
        return False
    dest = os.path.join(root, VCPKG_REL)
    libs_ok = all(os.path.isfile(os.path.join(dest, name)) for name in VCPKG_LIBS)
    # 头文件：directxtk 子目录里的 WICTextureLoader.h 是 CommandList.h 的必需项
    inc = os.path.join(root, VCPKG_INCLUDE_REL)
    headers_ok = os.path.isfile(os.path.join(inc, "directxtk", "WICTextureLoader.h"))
    return not (libs_ok and headers_ok)


def needs_vcpkg_stage(root: str, pool_root: Optional[str] = None) -> bool:
    """官方版 1.4.5+：vcpkg-installed 缺库且公共池能提供 → 需要布置。"""
    if not vcpkg_libs_missing(root):
        return False
    pool = _pool_root_for(root, pool_root)
    libs = any(_shared_lib_source(name, root, pool_root) for name in VCPKG_LIBS)
    headers = any(os.path.isdir(os.path.join(pool, rel)) for rel in _SHARED_INCLUDE_DIRS)
    return libs or headers


def stage_vcpkg_libs(root: str, pool_root: Optional[str] = None) -> bool:
    """从公共 ThirdPartyLibs 池把官方版所需静态库布置成 vcpkg-installed 布局。

    只处理走 vcpkg-installed 布局的源码（官方 1.4.5+ 与 fork 3.2.1+）；
    fork 2.x 自带 ThirdPartyLibs 原生库，布局不同，不能混用。复制采用
    ``copy2`` 保留时间戳；已齐全则不动磁盘。返回是否真的复制了文件。
    pool_root 显式传入时优先使用，否则按固定布局从 build-work 推导。
    """
    if not needs_vcpkg_stage(root, pool_root):
        return False
    dest = os.path.join(root, VCPKG_REL)
    copied = 0
    try:
        os.makedirs(dest, exist_ok=True)
        for name in VCPKG_LIBS:
            target = os.path.join(dest, name)
            if os.path.isfile(target):
                continue
            src = _shared_lib_source(name, root, pool_root)
            if not src:
                continue
            shutil.copy2(src, target)
            copied += 1
    except OSError as e:
        logger.warning("布置 vcpkg 依赖失败: %s", e)
        return False
    # 头文件：把各 *-lib/x64-windows-static/include 整棵合并到 vcpkg-installed/include
    inc_dest = os.path.join(root, VCPKG_INCLUDE_REL)
    headers_copied = 0
    try:
        for rel in _SHARED_INCLUDE_DIRS:
            src_dir = os.path.join(_pool_root_for(root, pool_root), rel)
            if not os.path.isdir(src_dir):
                continue
            for base, _dirs, files in os.walk(src_dir):
                sub = os.path.relpath(base, src_dir)
                out_dir = inc_dest if sub == "." else os.path.join(inc_dest, sub)
                os.makedirs(out_dir, exist_ok=True)
                for name in files:
                    target = os.path.join(out_dir, name)
                    if os.path.isfile(target):
                        continue
                    shutil.copy2(os.path.join(base, name), target)
                    headers_copied += 1
    except OSError as e:
        logger.warning("布置 vcpkg 头文件失败: %s", e)
        return copied > 0
    if copied or headers_copied:
        logger.info("已从公共池布置 %d 个库 + %d 个头文件到 vcpkg-installed",
                    copied, headers_copied)
    return copied > 0 or headers_copied > 0


def needs_restore_patch(root: str) -> bool:
    """走 vcpkg 布局时，restore-deps.ps1 是否缺少离线 guard（只读判断）。

    官方 1.4.5+ 与 fork 3.2.1+ 都在 ``BeforeTargets`` 里调 restore-deps.ps1；
    非 Git 源码包若没有 guard，第一步 ``git submodule sync`` 必报 MSB3073。
    """
    if not _uses_vcpkg_layout(root):
        return False
    path = os.path.join(root, RESTORE_DEPS)
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            return _RESTORE_GUARD not in f.read()
    except OSError:
        return False


def patch_restore_deps(root: str) -> bool:
    """给 restore-deps.ps1 加离线 guard：非 Git 包且库已齐时成功退出。

    插在 ``param(...)`` 块之后、脚本主体之前。库未齐时 guard 不生效，脚本仍按
    上游原流程走 vcpkg 恢复；这样真缺库不会被掩盖。幂等，返回是否改了磁盘。
    """
    if not needs_restore_patch(root):
        return False
    path = os.path.join(root, RESTORE_DEPS)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            text = f.read()
        with open(path, "rb") as raw:
            bom = raw.read(3) == b"\xef\xbb\xbf"
        # 定位 param(...) 块结束（第一个 ')' 单独成行处），插在其后
        lines = text.splitlines(keepends=True)
        insert_at = 0
        depth = 0
        in_param = False
        for i, line in enumerate(lines):
            stripped = line.strip().casefold()
            if stripped.startswith("param("):
                in_param = True
            if in_param:
                depth += line.count("(") - line.count(")")
                if depth <= 0:
                    insert_at = i + 1
                    break
        lines.insert(insert_at, _RESTORE_GUARD_BLOCK)
        _atomic_write_text(path, "".join(lines), bom=bom)
    except OSError as e:
        logger.warning("补丁 %s 失败: %s", RESTORE_DEPS, e)
        return False
    logger.info("已为 %s 加离线源码包 guard（非 Git 且库齐全时跳过 vcpkg 恢复）", RESTORE_DEPS)
    return True


def _ritual_anchor_targets(root: str) -> List[str]:
    """仪式注入会读 ``<file>.clean`` 基线，因此当前文件与基线都要补。"""
    rel = ritual_hook_file(root)
    if not rel:
        return []
    path = os.path.join(root, rel)
    targets = [path]
    baseline = path + ".clean"
    if os.path.isfile(baseline):
        targets.append(baseline)
    return targets


def ritual_hook_file(root: str) -> Optional[str]:
    """返回本工程的 hook 源文件（相对源码根）；都没有返回 None。

    官方 1.4.x 用 ``DllMain.cpp``，fork 用 ``DLLMainHook.cpp``；两者注入规则
    相同，因此这里只做「存在性择一」，让下游按实际文件名找锚点。
    """
    for rel in DLLMAIN_HOOK_CANDIDATES:
        if os.path.isfile(os.path.join(root, rel)):
            return rel
    return None


def _needs_anchors_in(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
    except OSError:
        return False
    if RITUAL_ANCHOR_MARKER in text:
        return False
    return not all(anchor in text for anchor in _RITUAL_ANCHORS)


def needs_ritual_anchors(root: str) -> bool:
    """DLLMainHook.cpp 或其 ``.clean`` 基线是否缺少仪式注入锚点（只读判断）。"""
    return any(_needs_anchors_in(path) for path in _ritual_anchor_targets(root))


def ensure_ritual_anchors(root: str) -> bool:
    """给 anchor-less 的 DLLMainHook.cpp（含 ``.clean`` 基线）补兼容壳。

    注入器会在 ``static void RemoveHooks()`` 前插入生成的函数定义，在
    ``cHookMgr.UnhookAll()`` 后插清理调用，并把 ``case DLL_PROCESS_ATTACH:``
    之后的调用插到定义之后。空壳本身不被调用，只为给注入器提供合法落点。
    """
    changed = False
    for path in _ritual_anchor_targets(root):
        if not _needs_anchors_in(path):
            continue
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
            with open(path, "rb") as raw:
                bom = raw.read(3) == b"\xef\xbb\xbf"
            lines = text.splitlines()
            insert_at = next((i for i, line in enumerate(lines)
                              if "static void RemoveHooks(" in line), None)
            if insert_at is None:
                insert_at = next((i for i, line in enumerate(lines)
                                  if "BOOL WINAPI DllMain" in line), 0)
            shim = [
                RITUAL_ANCHOR_MARKER,
                "// CNktHookLib cHookMgr;",
                "static void RemoveHooks()",
                "{",
                "\t// cHookMgr.UnhookAll();",
                "}",
                "",
            ]
            lines[insert_at:insert_at] = shim
            _atomic_write_text(path, "\n".join(lines) + "\n", bom=bom)
            changed = True
        except OSError as e:
            logger.warning("补丁 %s 的仪式锚点失败: %s", path, e)
    if changed:
        logger.info("已为 %s（含 .clean 基线）补仪式注入锚点",
                    ritual_hook_file(root) or DLLMAIN_HOOK)
    return changed


def needs_patch(root: str) -> bool:
    """该目录是否**待**打补丁（只读判断，供环境检测用）。"""
    path = os.path.join(root, ENTRY_VCXPROJ)
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return _patch_vcxproj_text(f.read()) is not None
    except OSError:
        return False


# ===========================================================================
# 入口
# ===========================================================================
def is_git_repo(root: str) -> bool:
    """是否是真正的 Git 工作区（``.git`` 目录或文件，兼容 worktree / submodule）。"""
    return os.path.exists(os.path.join(root, ".git"))


def prepare_source(root: str, profile: Optional[BuildProfile] = None) -> PrepResult:
    """对一份解压好的源码工程做构建前预处理，返回 :class:`PrepResult`。

    点击编译 / 环境检测时先由 :func:`detect_build_profile` 选配置，再按配置执行：

    1. 非 Git 包补 ``version.generated.h`` + 给 ``GenerateVersionHeader`` 放行；
    2. 把源码 v143/v145 双向切到本机 MSBuild 真正可用的工具集（向下兼容配置）；
    3. 给 2.0.0 fork 的 ``DLLMainHook.cpp`` 补仪式注入锚点，避免 C3861；
    4. ``official-vcpkg``：从公共 ThirdPartyLibs 池布置 vcpkg-installed 库/头文件；
    5. ``official-vcpkg``：给 restore-deps.ps1 加离线 guard，跳过非 Git 下的 vcpkg 恢复；
    6. ``official-vcpkg``：把缺失的官方 submodule 布置到空目录——优先按下载阶段
       记录的 gitlink 用精确缓存（``_pinned/<repo>/<sha>``），缓存不可用再回退
       旧公共池并显式告警；两者都没有才阻断，按 BUILDING.md 要求完整 Git clone。

    vcpkg 两招对「实际走 vcpkg-installed 布局」的源码生效（官方 1.4.5+、
    fork 3.2.1+）；fork 2.x 自带 ThirdPartyLibs 原生库，两套布局不能混用。
    幂等：已打过的补丁不再动磁盘。任何 IO 异常都在内部吞掉并降级，
    绝不让预处理把构建流程本身搞挂。
    """
    if not root or not os.path.isdir(root):
        return PrepResult(False, False, False, "源码目录不存在", "源码目录不存在", ready=False)

    profile = profile or detect_build_profile(root)
    flavor = profile.flavor
    git = is_git_repo(root)
    ver = version_tuple(root)
    entry = os.path.isfile(os.path.join(root, ENTRY_VCXPROJ))
    cpp23 = has_cpp23_toolset()
    toolset_target = preferred_toolset(cpp23)
    toolset_needed = needs_toolset_patch(root, toolset_target)
    anchors_needed = needs_ritual_anchors(root)
    vcpkg_needed = profile.vcpkg and needs_vcpkg_stage(root)
    restore_needed = profile.restore_guard and needs_restore_patch(root)
    submodules_needed = profile.requires_full_clone and official_submodules_missing(root)
    submodule_plan = submodule_stage_plan(root) if submodules_needed else []
    version_needed = (not git and ver is not None and entry
                      and (needs_patch(root)
                           or not os.path.isfile(os.path.join(root, GENERATED_HEADER))))

    if not (version_needed or toolset_needed or anchors_needed
            or vcpkg_needed or restore_needed or submodules_needed):
        if git:
            return PrepResult(False, False, False, "Git 仓库",
                              "源码是 Git 仓库，工具集满足要求，无需处理",
                              flavor=flavor, profile=profile.name)
        if ver is None:
            return PrepResult(False, False, False, "版本号无法识别",
                              f"目录名不含版本号，跳过预处理：{os.path.basename(root)}",
                              flavor=flavor, profile=profile.name)
        if not entry:
            return PrepResult(False, False, False, "入口工程缺失",
                              f"缺少 {ENTRY_VCXPROJ}，跳过预处理",
                              flavor=flavor, profile=profile.name)
        return PrepResult(False, False, False, "已处理", "预处理已生效，无需重复处理",
                          flavor=flavor, profile=profile.name)

    header = ensure_generated_header(root) if version_needed else False
    patched = patch_version_exec(root) if version_needed else False
    toolset = patch_toolset(root, toolset_target) if toolset_needed else False
    anchors = ensure_ritual_anchors(root) if anchors_needed else False
    vcpkg = stage_vcpkg_libs(root) if vcpkg_needed else False
    restore = patch_restore_deps(root) if restore_needed else False
    submodules = (stage_official_submodules(root, plan=submodule_plan)
                  if submodules_needed else False)

    header_path = os.path.join(root, GENERATED_HEADER)
    version_pending = version_needed and (
        needs_patch(root) or not os.path.isfile(header_path))
    toolset_pending = needs_toolset_patch(root, toolset_target)
    anchors_pending = needs_ritual_anchors(root)
    vcpkg_pending = profile.vcpkg and vcpkg_libs_missing(root)  # 缺库即拦，不管池在不在
    restore_pending = profile.restore_guard and needs_restore_patch(root)
    # 布置后再判定：公共池能补齐的不再阻断，池也没有才维持完整 clone 提示
    submodules_pending = profile.requires_full_clone and official_submodules_missing(root)
    ready = not (version_pending or toolset_pending or anchors_pending
                 or vcpkg_pending or restore_pending or submodules_pending)

    done = [name for name, ok in (
        ("版本头", header), ("Exec 容错", patched),
        ("工具集", toolset),
        ("仪式锚点", anchors), ("vcpkg 库", vcpkg), ("离线 guard", restore),
        ("官方 submodule", submodules)) if ok]
    pending = [name for name, ok in (
        ("版本头", version_pending), ("工具集", toolset_pending),
        ("仪式锚点", anchors_pending), ("vcpkg 库", vcpkg_pending),
        ("离线 guard", restore_pending),
        ("官方 submodule", submodules_pending)) if ok]
    detail = ("已生成版本头并放行生成步骤" if header and patched
              else ("已处理：" + "、".join(done)) if done else "预处理未生效")
    if toolset:
        detail += f"；向下兼容配置 → {toolset_target}"
    if anchors:
        detail += "；已补 DLLMainHook 仪式锚点"
    if vcpkg:
        detail += "；已从公共池布置 vcpkg 库"
    if restore:
        detail += "；已跳过非 Git 下的 vcpkg 恢复"
    pin_fallback = False
    if submodules:
        staged_items = [e for e in submodule_plan if e.get("staged")]
        has_pin = any(e.get("source") == "pinned" for e in staged_items)
        has_pool = any(e.get("source") == "pool" for e in staged_items)
        if has_pin and not has_pool:
            detail += "；已按 gitlink 精确布置官方 submodule"
        elif any(e.get("pin_fallback") for e in staged_items):
            pin_fallback = True
            detail += "；已从公共池布置官方 submodule（精确缓存不可用，未校验提交）"
        else:
            detail += "；已从公共池布置官方 submodule"
    if pending:
        detail += "；仍待处理：" + "、".join(pending)
    if submodules_pending:
        detail += "；官方版须用完整 Git clone（含 DirectX-Headers/utfcpp submodule），不能用 tag ZIP"
    return PrepResult(bool(done), header, patched, "", detail,
                      toolset_patched=toolset, ready=ready, anchors_patched=anchors,
                      vcpkg_staged=vcpkg, restore_patched=restore, flavor=flavor,
                      profile=profile.name, submodules_pending=submodules_pending,
                      submodules_staged=submodules,
                      submodule_pin_fallback=pin_fallback)


# ===========================================================================
# 识别与策略描述（只读，供 UI / 日志）
# ===========================================================================
def declared_toolsets(root: str) -> List[str]:
    """源码里声明的 v143/v145 工具集（只读；不区分配置，只看存在哪些）。"""
    if not root or not os.path.isdir(root):
        return []
    return _toolset_scan(root, preferred_toolset())[0]


def describe(root: str, cpp23: Optional[bool] = None) -> dict:
    """把一次「识别 + 策略」结论汇总成可直接展示的字典（不写盘）。

    返回字段：

    ==================  =====================================================
    flavor              ``official`` / ``fork``
    profile             ``official-vcpkg`` / ``official-source`` /
                        ``fork-bundled`` / ``fork-source``
    version             目录名版本号（解析不出为 ""）
    label               一行结论，如 ``[fork] fork-bundled · 2.1.1``
    hook                仪式注入的 hook 源文件（相对源码根），没有为 ""
    toolset             ``{declared, effective, patch_needed}``
    deps                ``{mode, pending, missing, submodules}``
    anchors_pending     是否需要补仪式锚点
    restore_pending     是否需要给 restore-deps.ps1 加离线 guard
    blockers            会阻断构建的原因（中文）
    notes               不阻断构建的提示（中文）
    ready               ``blockers`` 为空即可继续
    ==================  =====================================================

    只读：不生成版本头、不改工具集、不布置依赖。可以随时调用。
    """
    if not root or not os.path.isdir(root):
        return {"root": root or "", "flavor": "", "profile": "", "version": "",
                "label": "源码未就绪", "hook": "",
                "toolset": {"declared": [], "effective": "", "patch_needed": False},
                "deps": {"mode": "", "pending": False, "missing": False,
                         "submodules": False},
                "anchors_pending": False, "restore_pending": False,
                "blockers": ["源码目录不存在"] if root else [], "notes": [],
                "ready": False}

    profile = detect_build_profile(root)
    ver = version_tuple(root)
    hook = ritual_hook_file(root)
    cpp23 = has_cpp23_toolset() if cpp23 is None else cpp23
    effective = preferred_toolset(cpp23)
    declared, patch_needed = _toolset_scan(root, effective)
    anchors_pending = needs_ritual_anchors(root)
    deps_pending = profile.vcpkg and needs_vcpkg_stage(root)
    deps_missing = profile.vcpkg and vcpkg_libs_missing(root)
    restore_pending = profile.restore_guard and needs_restore_patch(root)
    submodules_missing = profile.requires_full_clone and official_submodules_missing(root)
    submodule_plan = submodule_stage_plan(root) if submodules_missing else []
    submodules_blocked = any(e.get("source") is None for e in submodule_plan)
    submodules = submodules_blocked
    # fork 3.2.1 同时走 vcpkg 布局与 SafetyHook FetchContent，两种提示都要给
    fetch_cmake = os.path.isfile(os.path.join(root, SAFETYHOOK_CMAKE))
    fetch_ready = bool(glob.glob(os.path.join(root, "build", "safetyhook", "*",
                                             "_deps", "safetyhook-src", "include")))

    blockers: List[str] = []
    notes: List[str] = []
    if deps_missing and not deps_pending:
        blockers.append("缺少 vcpkg 静态库，且公共 ThirdPartyLibs 池无法补足")
    if submodules:
        missing_paths = [str(e.get("path", "")) for e in submodule_plan
                         if e.get("source") is None]
        detail_paths = "、".join(p for p in missing_paths if p)
        blockers.append("官方版 submodule 为空且无可用缓存/公共池"
                        + (f"（{detail_paths}）" if detail_paths else "")
                        + "（请用完整 Git clone，含 DirectX-Headers/utfcpp）")
    elif submodule_plan:
        if all(e.get("source") == "pinned" for e in submodule_plan):
            notes.append("官方 submodule 为空，将按 gitlink 精确提交从缓存自动布置")
        elif any(e.get("pin_fallback") for e in submodule_plan):
            notes.append("官方 submodule gitlink 已记录但精确缓存不可用，"
                         "将回退公共池自动布置（未校验提交）")
        elif any(e.get("source") == "pinned" for e in submodule_plan):
            notes.append("官方 submodule 为空，部分按 gitlink 精确缓存，"
                         "其余从公共池自动布置（未校验提交）")
        else:
            notes.append("官方 submodule 为空，将从公共池自动布置（未校验提交）")
    if fetch_cmake and not fetch_ready:
        notes.append("SafetyHook/Zydis 由 CMake FetchContent 拉取，首次构建需联网"
                     "（离线请预置 build/safetyhook/Release/_deps）")
    if not hook:
        notes.append("未找到 hook 文件（DLLMainHook.cpp / DllMain.cpp），深度注入不可用")
    elif anchors_pending:
        notes.append("hook 文件缺少仪式锚点，构建前会自动补齐")
    if patch_needed:
        notes.append(f"工具集将统一为 {effective}（向下兼容配置）")
    if deps_pending:
        notes.append("依赖将从公共池布置到 vcpkg-installed")
    if restore_pending:
        notes.append("restore-deps.ps1 将加离线 guard（非 Git 源码包）")

    version_text = ".".join(str(p) for p in ver) if ver else ""
    label = f"[{profile.flavor}] {profile.name}"
    if version_text:
        label += f" · {version_text}"
    return {
        "root": os.path.abspath(root),
        "flavor": profile.flavor,
        "profile": profile.name,
        "version": version_text,
        "label": label,
        "hook": hook or "",
        "toolset": {"declared": declared, "effective": effective,
                    "patch_needed": bool(patch_needed)},
        "deps": {"mode": ("vcpkg" if profile.vcpkg
                          else "cmake-fetch" if fetch_cmake
                          else "bundled" if profile.bundled_libs else "source"),
                 "pending": bool(deps_pending), "missing": bool(deps_missing),
                 "submodules": bool(submodules), "fetch": bool(fetch_cmake),
                 "fetch_ready": bool(fetch_ready)},
        "anchors_pending": bool(anchors_pending),
        "restore_pending": bool(restore_pending),
        "blockers": blockers,
        "notes": notes,
        "ready": not blockers,
    }


def scan_projects(project_dir: str) -> List[str]:
    """列出 project/ 下所有待预处理的源码目录（供 UI 提示或批量修复用）。"""
    out: List[str] = []
    if not project_dir or not os.path.isdir(project_dir):
        return out
    try:
        names = sorted(os.listdir(project_dir))
    except OSError:
        return out
    for name in names:
        full = os.path.join(project_dir, name)
        if not name.startswith(PROJECT_PREFIX) or not os.path.isdir(full):
            continue
        if (is_git_repo(full) and not needs_toolset_patch(full)
                and not needs_ritual_anchors(full) and not vcpkg_libs_missing(full)
                and not needs_restore_patch(full) and not official_submodules_missing(full)):
            continue
        if (needs_patch(full) or needs_toolset_patch(full) or needs_ritual_anchors(full)
                or vcpkg_libs_missing(full) or needs_restore_patch(full)
                or official_submodules_missing(full)):
            out.append(full)
    return out
