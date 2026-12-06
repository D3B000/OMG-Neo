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
"""

from __future__ import annotations

import glob
import logging
import os
import re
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

#: fork 上游把工具集升到 v145，要求 MSVC 14.52+；本机没有时降级到 v143。
_TOOLSET_RE = re.compile(
    r"(<PlatformToolset\b[^>]*>)\s*v145\s*(</PlatformToolset\s*>)",
    re.IGNORECASE,
)
_TOOLSET_COMPAT = "v143"
#: v145 的 Cxx23.props 明确要求 MSVC 14.52（VS2026 18.12）
_CPP23_MSVC_MIN = (14, 52)

#: 仪式包对 DLLMainHook.cpp 做定点死代码注入时依赖的锚点。2.0.0 fork 改写了
#: hook 实现，只保留 ``case DLL_PROCESS_ATTACH:``，导致只插调用不插定义，
#: MSBuild 报 C3861。这里补一个无副作用的兼容壳，让注入器补齐定义。
DLLMAIN_HOOK = os.path.join("DirectX11", "DLLMainHook.cpp")
RITUAL_ANCHOR_MARKER = "// XXMI ritual injector anchors"
_RITUAL_ANCHORS = (
    "CNktHookLib cHookMgr;",
    "static void RemoveHooks()",
    "cHookMgr.UnhookAll()",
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

    @property
    def ok(self) -> bool:
        """预处理是否处于「构建可以继续」的状态。

        兼容旧调用：只传 5 个字段时维持原有判定；:func:`prepare_source`
        会用 ``ready`` 明确覆盖（工具集补丁单独生效时也应放行）。
        """
        if not self.ready:
            return False
        if self.toolset_patched or self.anchors_patched:
            return True
        return not self.changed or (self.header_written and self.exec_patched)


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
# 工具集兼容（v145 → v143）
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


def needs_toolset_patch(root: str) -> bool:
    """源码是否仍要求本机装不了的 v145 工具集（只读判断）。"""
    if not root or not os.path.isdir(root):
        return False
    for path in _vcxproj_files(root):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                if _TOOLSET_RE.search(f.read()):
                    return True
        except OSError:
            continue
    return False


def has_cpp23_toolset() -> bool:
    """本机是否装了上游要求的 MSVC 14.52+（VS2026 18.12 工具集）。

    复用 :mod:`omg.core.build_env` 的探测口径（vswhere → 安装根 → MSVC 版本），
    但在函数内部导入，避免与 build_env 形成模块级循环依赖。
    探测失败一律按「没装」处理 —— 大不了做一次无害的降级补丁。
    """
    try:
        from omg.core import build_env
        msbuild, _ = build_env.locate_msbuild()
        if not msbuild:
            return False
        install = build_env._install_root(msbuild)
        versions = []
        for path in glob.glob(os.path.join(install, "VC", "Tools", "MSVC", "14.*")):
            if os.path.isdir(path):
                versions.append(build_env._ver_key(os.path.basename(path)))
        return any(v >= _CPP23_MSVC_MIN for v in versions)
    except Exception as e:  # noqa: BLE001 - 探测异常不能拖垮构建
        logger.debug("C++23 工具集探测失败: %s", e)
        return False


def patch_toolset(root: str) -> bool:
    """把全部 vcxproj 的 ``v145`` 改成 ``v143``；幂等，返回是否真的改了磁盘。

    ``Cxx23.props`` 的硬门槛只在 ``PlatformToolset == v145`` 时触发，降级后
    自动失效；v170 目标把 ``stdcpp23`` 映射成 ``/std:c++23preview``，本机
    MSVC 14.44 已能编译源码实际用到的 ``std::expected``。
    """
    changed = False
    for path in _vcxproj_files(root):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                text = f.read()
            patched = _TOOLSET_RE.sub(r"\g<1>" + _TOOLSET_COMPAT + r"\g<2>", text)
            if patched == text:
                continue
            _atomic_write_text(path, patched, bom=True)
            changed = True
        except OSError as e:
            logger.warning("工具集补丁 %s 失败: %s", path, e)
    if changed:
        logger.info("已将源码工具集 v145 降级为 v143（本机 MSVC < 14.52）")
    return changed


def _ritual_anchor_targets(root: str) -> List[str]:
    """仪式注入会读 ``<file>.clean`` 基线，因此当前文件与基线都要补。"""
    path = os.path.join(root, DLLMAIN_HOOK)
    targets = [path]
    baseline = path + ".clean"
    if os.path.isfile(baseline):
        targets.append(baseline)
    return targets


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
        logger.info("已为 %s（含 .clean 基线）补仪式注入锚点", DLLMAIN_HOOK)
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


def prepare_source(root: str) -> PrepResult:
    """对一份解压好的源码工程做构建前预处理，返回 :class:`PrepResult`。

    三类预处理互不依赖：

    1. 非 Git 包补 ``version.generated.h`` + 给 ``GenerateVersionHeader`` 放行；
    2. 本机 MSVC < 14.52 时把 fork 的 v145 工具集降级为 v143；
    3. 给 2.0.0 fork 的 ``DLLMainHook.cpp`` 补仪式注入锚点，避免 C3861。

    幂等：已打过的补丁不再动磁盘。任何 IO 异常都在内部吞掉并降级，
    绝不让预处理把构建流程本身搞挂。
    """
    if not root or not os.path.isdir(root):
        return PrepResult(False, False, False, "源码目录不存在", "源码目录不存在", ready=False)

    git = is_git_repo(root)
    ver = version_tuple(root)
    entry = os.path.isfile(os.path.join(root, ENTRY_VCXPROJ))
    cpp23 = has_cpp23_toolset()
    toolset_needed = needs_toolset_patch(root) and not cpp23
    anchors_needed = needs_ritual_anchors(root)
    version_needed = (not git and ver is not None and entry
                      and (needs_patch(root)
                           or not os.path.isfile(os.path.join(root, GENERATED_HEADER))))

    if not version_needed and not toolset_needed and not anchors_needed:
        if git:
            return PrepResult(False, False, False, "Git 仓库",
                              "源码是 Git 仓库，工具集满足要求，无需处理")
        if ver is None:
            return PrepResult(False, False, False, "版本号无法识别",
                              f"目录名不含版本号，跳过预处理：{os.path.basename(root)}")
        if not entry:
            return PrepResult(False, False, False, "入口工程缺失",
                              f"缺少 {ENTRY_VCXPROJ}，跳过预处理")
        return PrepResult(False, False, False, "已处理", "预处理已生效，无需重复处理")

    header = ensure_generated_header(root) if version_needed else False
    patched = patch_version_exec(root) if version_needed else False
    toolset = patch_toolset(root) if toolset_needed else False
    anchors = ensure_ritual_anchors(root) if anchors_needed else False

    header_path = os.path.join(root, GENERATED_HEADER)
    version_pending = version_needed and (
        needs_patch(root) or not os.path.isfile(header_path))
    toolset_pending = needs_toolset_patch(root) and not cpp23
    anchors_pending = needs_ritual_anchors(root)
    ready = not version_pending and not toolset_pending and not anchors_pending

    done = [name for name, ok in (
        ("版本头", header), ("Exec 容错", patched), ("工具集 v143", toolset),
        ("仪式锚点", anchors)) if ok]
    pending = [name for name, ok in (
        ("版本头", version_pending), ("工具集", toolset_pending),
        ("仪式锚点", anchors_pending)) if ok]
    detail = ("已生成版本头并放行生成步骤" if header and patched
              else "、".join(done) if done else "预处理未生效")
    if toolset:
        detail += "；工具集 v145→v143"
    if anchors:
        detail += "；已补 DLLMainHook 仪式锚点"
    if pending:
        detail += "；仍待处理：" + "、".join(pending)
    return PrepResult(bool(done), header, patched, "", detail,
                      toolset_patched=toolset, ready=ready, anchors_patched=anchors)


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
        if is_git_repo(full) and not needs_toolset_patch(full) and not needs_ritual_anchors(full):
            continue
        if needs_patch(full) or needs_toolset_patch(full) or needs_ritual_anchors(full):
            out.append(full)
    return out
