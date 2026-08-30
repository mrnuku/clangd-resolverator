from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from .discovery import inspect_database


class CMakeError(RuntimeError):
    pass


def _executable(explicit: str | None, name: str) -> Path | None:
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        if not candidate.is_file():
            raise CMakeError(f"{name} executable does not exist: {candidate}")
        return candidate
    discovered = shutil.which(name)
    return Path(discovered).resolve() if discovered else None


def visual_studio_tools() -> dict[str, Path]:
    if os.name != "nt" or not os.environ.get("ProgramFiles(x86)"):
        return {}
    vswhere = (Path(os.environ["ProgramFiles(x86)"]) /
               "Microsoft Visual Studio/Installer/vswhere.exe")
    if not vswhere.is_file():
        return {}
    result = subprocess.run(
        [str(vswhere), "-latest", "-products", "*",
         "-requires", "Microsoft.VisualStudio.Component.VC.CMake.Project",
         "-property", "installationPath"],
        capture_output=True, text=True, encoding="utf-8", check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    values = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode or not values:
        return {}
    root = Path(values[0]).resolve()
    tools = {
        "cmake": root / "Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin/cmake.exe",
        "ninja": root / "Common7/IDE/CommonExtensions/Microsoft/CMake/Ninja/ninja.exe",
        "developerCommand": root / "Common7/Tools/VsDevCmd.bat",
    }
    return {key: path.resolve() for key, path in tools.items() if path.is_file()}


def visual_studio_environment(developer_command: Path) -> dict[str, str]:
    command_processor = os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe")
    command = f'call "{developer_command}" -no_logo -arch=x64 -host_arch=x64 >nul && set'
    command_line = f'"{command_processor}" /d /c {command}'
    result = subprocess.run(
        command_line, executable=command_processor,
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise CMakeError(result.stderr.strip() or "Visual Studio environment initialization failed")
    environment = dict(os.environ)
    for line in result.stdout.splitlines():
        if line.startswith("=") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        environment[name] = value
    return environment


def preset_generator(root: Path, name: str) -> str | None:
    presets: dict[str, dict[str, Any]] = {}
    for filename in ("CMakePresets.json", "CMakeUserPresets.json"):
        path = root / filename
        if path.is_file():
            document = json.loads(path.read_text(encoding="utf-8"))
            presets.update({value["name"]: value for value in document.get("configurePresets", [])})

    def resolve(value: str, seen: set[str]) -> str | None:
        if value in seen or value not in presets:
            return None
        seen.add(value)
        preset = presets[value]
        if preset.get("generator"):
            return str(preset["generator"])
        inherited = preset.get("inherits", [])
        if isinstance(inherited, str):
            inherited = [inherited]
        for parent in inherited:
            generator = resolve(parent, seen)
            if generator:
                return generator
        return None

    return resolve(name, set())


def configure_cmake(root: Path, build: Path, *, preset: str | None = None,
                    generator: str = "Ninja", build_type: str = "Debug",
                    cmake: str | None = None, ninja: str | None = None,
                    extra_args: list[str] | None = None) -> dict[str, Any]:
    root = root.resolve()
    build = build if build.is_absolute() else root / build
    build = build.resolve()
    vs_tools = visual_studio_tools()
    cmake_path = _executable(cmake, "cmake") or vs_tools.get("cmake")
    if cmake_path is None:
        raise CMakeError("CMake was not found; pass --cmake or install it on PATH")
    effective_generator = preset_generator(root, preset) if preset else generator
    ninja_path = None
    if effective_generator and "ninja" in effective_generator.casefold():
        ninja_path = _executable(ninja, "ninja") or vs_tools.get("ninja")
        if ninja_path is None:
            raise CMakeError("Ninja was not found; pass --ninja or choose another generator")
    environment = dict(os.environ)
    if vs_tools.get("developerCommand"):
        environment = visual_studio_environment(vs_tools["developerCommand"])
    command = [str(cmake_path)]
    if preset:
        command.extend(["--preset", preset])
    else:
        command.extend(["-S", str(root), "-B", str(build), "-G", generator,
                        f"-DCMAKE_BUILD_TYPE={build_type}"])
    command.append("-DCMAKE_EXPORT_COMPILE_COMMANDS=ON")
    if ninja_path:
        command.append(f"-DCMAKE_MAKE_PROGRAM={ninja_path}")
    command.extend(extra_args or [])
    process_options: dict[str, Any] = {}
    if os.name == "nt":
        process_options["creationflags"] = subprocess.CREATE_NO_WINDOW
    result = subprocess.run(command, cwd=root, env=environment, check=False,
                            **process_options)
    if result.returncode:
        raise CMakeError(f"CMake configuration failed with exit code {result.returncode}")
    database = build / "compile_commands.json"
    report = inspect_database(database, root)
    if not report.get("exists"):
        raise CMakeError(
            f"CMake completed without producing {database}; verify the preset build directory "
            "and use a Makefile or Ninja generator")
    return {"root": str(root), "build": str(build), "preset": preset,
            "generator": effective_generator, "buildType": build_type,
            "cmake": str(cmake_path), "ninja": str(ninja_path) if ninja_path else None,
            "command": command, "database": report}
