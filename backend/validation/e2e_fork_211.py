"""本地端到端验证：用 OMGLite 构建链路编译 fork 版 2.1.1。

只用于当前工作区的真实验证，不参与打包；源码根目录固定为 AppData/build-work。
fork 2.1.1 的 SafetyHook/Zydis 由 CMake FetchContent 拉取，首次构建需联网，
或预置 build/safetyhook/Release/_deps；脚本会记录真实结果，不做模拟。
"""
import os
import sys
from pathlib import Path

# MSBuild(.NET Framework) 不接受大小写重复的代理变量，保留大写、去掉小写。
for key in ("http_proxy", "https_proxy"):
    if key in os.environ and key.upper() in os.environ:
        del os.environ[key]

sys.path.insert(0, r"G:\ObjNotFound\Tool4game\Landfill\OMG-RE\OMG-Neo\OMGLite\src")
from omg.core import alchemy, ritual_loader, source_prep  # noqa: E402

ritual_loader.RITUAL_BUNDLE_PYD = (
    r"G:\ObjNotFound\Tool4game\Landfill\OMG-RE\OMG-Neo\backend\vendor\ritual\ritual_bundle.pyd"
)

BASE = Path(r"G:\ObjNotFound\Tool4game\OMG-Neo\AppData\build-work")
alchemy.PROJECT_DIR = str(BASE / "project")
alchemy.ARTIFACT_DIR = str(BASE / "artifact")
alchemy.OUTPUT_DIR = str(BASE / "output")
alchemy.INPUT_DIR = str(BASE / "input")
alchemy.CLOUD_DIR = str(BASE / "cloud")
alchemy.ensure_dirs()


def main() -> int:
    import json

    log_path = Path(__file__).with_suffix(".log")
    lines: list[str] = []

    def note(line: object) -> None:
        text = str(line)
        lines.append(text)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(text + "\n")

    log_path.write_text("", encoding="utf-8")
    version = "Forked-2.1.1"  # 目录名 XXMI-Libs-Package-Forked-2.1.1 的项目标识
    root = alchemy.project_dir_for(version)
    note(f"ROOT {root}")
    import shutil

    cmake = shutil.which("cmake")
    note(f"CMAKE_IN_PATH {cmake}")
    if not cmake:
        cmake = (
            r"C:\Program Files\Microsoft Visual Studio\18\Community\Common7\IDE"
            r"\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe"
        )
        if Path(cmake).is_file():
            os.environ["PATH"] = str(Path(cmake).parent) + os.pathsep + os.environ.get("PATH", "")
            note(f"CMAKE_FROM_VS {cmake}")
    note(f"DESCRIBE {json.dumps(source_prep.describe(root), ensure_ascii=False)}")

    prep = source_prep.prepare_source(root)
    note(f"PREP {prep}")
    if not prep.ok:
        note("source prep blocked")
        return 2

    report = alchemy.run_env_check(version)
    note(f"ENV_READY {report.ready}")
    note(report.to_tip_text(600))
    if not report.ready:
        note("env blocked")
        return 3

    ok, info = alchemy.build_project(
        version,
        optimize=False,
        callback=lambda text, pct=-1: note(f"BUILD {pct}% {text}"),
    )
    note(f"BUILD_OK {ok}")
    note(f"BUILD_INFO {info}")
    return 0 if ok else 4


if __name__ == "__main__":
    raise SystemExit(main())
