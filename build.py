import platform
import subprocess
import sys
from pathlib import Path


APP_NAME = "照片按拍摄日期整理工具"
ROOT = Path(__file__).resolve().parent


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=ROOT, check=True)


def main() -> None:
    run([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])

    pyinstaller_args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onefile",
        "--name",
        APP_NAME,
        "photo_date_sorter.py",
    ]
    run(pyinstaller_args)

    system = platform.system()
    if system == "Windows":
        artifact = ROOT / "dist" / f"{APP_NAME}.exe"
    elif system == "Darwin":
        app_bundle = ROOT / "dist" / f"{APP_NAME}.app"
        artifact = app_bundle if app_bundle.exists() else ROOT / "dist" / APP_NAME
    else:
        artifact = ROOT / "dist" / APP_NAME

    print()
    print("Build complete:")
    print(artifact)


if __name__ == "__main__":
    main()
