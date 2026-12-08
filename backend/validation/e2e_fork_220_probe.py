"""诊断验证：用系统 TEMP（非 Flutter 注入的混合斜杠 AppData/temp）编译 fork 2.2.0。

若不注入仪式也能编译成功，则确认 UI 的 C1083 `Invalid argument` 源于
TEMP/TMP = '<dataRoot>/temp' 的混合斜杠路径，而非源码或工具集问题。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, r"G:\ObjNotFound\Tool4game\Landfill\OMG-RE\OMG-Neo\OMGLite\src")
from omg.core import alchemy, ritual_loader  # noqa: E402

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
    log_path = Path(__file__).with_suffix(".log")
    lines: list[str] = []

    def note(line: object) -> None:
        text = str(line)
        lines.append(text)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(text + "\n")

    log_path.write_text("", encoding="utf-8")
    # 复现 Flutter 注入的混合斜杠 TEMP/TMP（根因场景）
    mixed = "G:\\ObjNotFound\\Tool4game\\OMG-Neo" + "/AppData/temp"
    os.environ["TEMP"] = mixed
    os.environ["TMP"] = mixed
    note(f"TEMP {os.environ.get('TEMP')}")
    note(f"TMP {os.environ.get('TMP')}")
    version = "Forked-2.2.0"
    note(f"ROOT {alchemy.project_dir_for(version)}")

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
