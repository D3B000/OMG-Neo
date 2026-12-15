"""本地端到端验证：fork 3.2.1（fork 身份 + vcpkg-installed 布局）实编。

验证修复后的 source_prep 会为 fork 3.x 布置 vcpkg 库并加 restore guard，
编译入口自动准备环境（cmake PATH / 代理 / TEMP），且仪式注入可用。
"""
import os
import sys
import shutil
from pathlib import Path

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
    version = "Forked-3.2.1"
    root = alchemy.project_dir_for(version)
    note(f"ROOT {root}")
    note(f"CMAKE_IN_PATH_BEFORE {shutil.which('cmake')}")

    desc = source_prep.describe(root)
    note(f"DESCRIBE {json.dumps(desc, ensure_ascii=False)}")

    prep = source_prep.prepare_source(root)
    note(f"PREP ok={prep.ok} ready={prep.ready} staged={prep.vcpkg_staged} "
         f"guard={prep.restore_patched} profile={prep.profile} detail={prep.detail}")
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
        optimize=True,
        callback=lambda text, pct=-1: note(f"BUILD {pct}% {text}"),
    )
    note(f"BUILD_OK {ok}")
    note(f"BUILD_INFO {info}")
    note(f"CMAKE_IN_PATH_AFTER {shutil.which('cmake')}")
    return 0 if ok else 4


if __name__ == "__main__":
    raise SystemExit(main())
