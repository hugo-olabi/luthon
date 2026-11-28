"""Compile helper for Luthon's lightweight modular CPython C-API proxy library."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional


def get_native_library_path() -> Path:
    """Returns the expected path of libluthon.so / .dylib / .dll."""
    native_dir = Path(__file__).parent.resolve()
    ext = ".dylib" if sys.platform == "darwin" else (".dll" if sys.platform == "win32" else ".so")
    return native_dir / f"libluthon{ext}"


def get_capi_library_path() -> Path:
    """Returns the expected path of libluthon.so / .dylib / .dll."""
    return get_native_library_path()


def get_native_static_library_path() -> Path:
    """Returns the expected path of libluthon.a."""
    native_dir = Path(__file__).parent.resolve()
    return native_dir / "libluthon.a"


def get_capi_static_library_path() -> Path:
    """Returns the expected path of libluthon.a."""
    return get_native_static_library_path()


def get_source_files() -> List[Path]:
    """Collects all modular C source files under src/luthon/native/."""
    native_dir = Path(__file__).parent.resolve()
    sources = []
    for sub in ["core", "protocols", "io", "modules", "stdlib"]:
        sub_dir = native_dir / sub
        if sub_dir.exists():
            sources.extend(sorted(sub_dir.glob("*.c")))
    if not sources:
        # Fallback to single file if modular directory not populated
        legacy = native_dir / "capi_proxy.c"
        if legacy.exists():
            sources.append(legacy)
    return sources


def _libpng_available() -> bool:
    """Detect libpng headers+library availability for the native build.

    Uses pkg-config first, then falls back to a preprocessor-only header
    probe (works without pkg-config when png.h is on the default include
    path). When unavailable, png-dependent sources are excluded so the
    library still builds; PNG codec features degrade at runtime.
    """
    try:
        subprocess.run(["pkg-config", "--exists", "libpng"], check=True, capture_output=True)
        return True
    except Exception:
        pass
    cc = os.environ.get("CC") or shutil.which("gcc") or shutil.which("clang") or "cc"
    try:
        r = subprocess.run([cc, "-E", "-x", "c", "-"], input="#include <png.h>\n",
                           capture_output=True, text=True)
        return r.returncode == 0
    except Exception:
        return False


def compile_capi_proxy(force: bool = False) -> Path:
    """Compiles modular C translation units into libluthon_capi.so and libluthon_capi.a."""
    native_dir = Path(__file__).parent.resolve()
    include_dir = native_dir / "include"
    build_dir = native_dir / "build"
    build_dir.mkdir(parents=True, exist_ok=True)

    lib_path = get_capi_library_path()
    static_lib_path = get_capi_static_library_path()
    sources = get_source_files()

    if not sources:
        raise RuntimeError(f"No C source files found in {native_dir}")

    # Degrade gracefully when libpng is unavailable: exclude png-dependent
    # translation units instead of failing the whole build.
    if not _libpng_available():
        sources = [s for s in sources
                   if "#include <png.h>" not in s.read_text(errors="replace")]
        if not sources:
            raise RuntimeError(f"No C source files found in {native_dir}")

    # Check timestamps for incremental rebuild
    if not force and lib_path.exists():
        newest_src_mtime = max(s.stat().st_mtime for s in sources)
        newest_hdr_mtime = max((h.stat().st_mtime for h in include_dir.glob("*.h")), default=0)
        max_input_mtime = max(newest_src_mtime, newest_hdr_mtime)
        if lib_path.stat().st_mtime >= max_input_mtime:
            return lib_path

    cc = os.environ.get("CC") or shutil.which("gcc") or shutil.which("clang") or "cc"
    ar = os.environ.get("AR") or shutil.which("ar") or "ar"

    cflags = [
        "-O3",
        "-fPIC",
        "-Wall",
        "-Wextra",
        "-pthread",
        f"-I{include_dir}",
        "-fvisibility=default",
    ]

    import platform
    mach = platform.machine().lower()
    if mach in ("x86_64", "amd64"):
        cflags.extend(["-mavx2", "-mfma"])
    elif "arm" in mach or "aarch64" in mach:
        if mach == "aarch64":
            cflags.append("-march=armv8-a+simd")
        else:
            cflags.extend(["-mfpu=neon", "-mfloat-abi=hard"])

    # Check if libpng is available and add flags
    ldflags = []
    if _libpng_available():
        try:
            png_cflags = subprocess.check_output(["pkg-config", "--cflags", "libpng"], text=True).strip().split()
            png_libs = subprocess.check_output(["pkg-config", "--libs", "libpng"], text=True).strip().split()
            cflags.extend(png_cflags)
            ldflags.extend(png_libs)
        except Exception:
            ldflags.append("-lpng")

    obj_files = []
    # 1. Compile each translation unit to .o
    for src in sources:
        rel_name = src.stem + ".o"
        obj = build_dir / rel_name
        obj_files.append(obj)

        if not force and obj.exists() and obj.stat().st_mtime >= src.stat().st_mtime:
            continue

        cmd = [cc] + cflags + ["-c", str(src), "-o", str(obj)]
        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"Failed to compile {src}: {e.stderr}\nCommand: {' '.join(cmd)}")

    # 2. Link shared library libluthon_capi.so (libraries must follow object files)
    link_cmd = [cc, "-shared", "-fPIC", "-pthread"] + [str(o) for o in obj_files] + ldflags + ["-lm", "-lpthread", "-o", str(lib_path)]
    try:
        subprocess.run(link_cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to link {lib_path}: {e.stderr}\nCommand: {' '.join(link_cmd)}")

    # 3. Create static archive libluthon_capi.a
    ar_cmd = [ar, "rcs", str(static_lib_path)] + [str(o) for o in obj_files]
    try:
        subprocess.run(ar_cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError:
        pass  # Non-fatal if ar fails

    return lib_path


compile_native_library = compile_capi_proxy


def compile_wasi_target(
    output_path: Optional[Path] = None,
    sources: Optional[List[Path]] = None,
    entrypoint: Optional[str] = None,
    force: bool = False,
    extra_cflags: Optional[List[str]] = None,
    extra_ldflags: Optional[List[str]] = None,
) -> Path:
    """Compiles C translation units into a WebAssembly/WASI binary (.wasm) via clang or emcc with -O3 -flto."""
    native_dir = Path(__file__).parent.resolve()
    platform_dir = native_dir / "platform"
    include_dir = native_dir / "include"
    build_dir = native_dir / "build"
    build_dir.mkdir(parents=True, exist_ok=True)

    if output_path is None:
        output_path = native_dir / "libluthon_wasi.wasm"
    output_path = Path(output_path).resolve()

    if sources is None:
        wasi_c = platform_dir / "wasi.c"
        if not wasi_c.exists():
            raise FileNotFoundError(f"WASI platform source not found: {wasi_c}")
        sources = [wasi_c]

    # Check timestamps for incremental rebuild
    if not force and output_path.exists():
        newest_src_mtime = max(s.stat().st_mtime for s in sources)
        newest_hdr_mtime = max(
            (h.stat().st_mtime for h in platform_dir.glob("*.h")), default=0
        )
        if output_path.stat().st_mtime >= max(newest_src_mtime, newest_hdr_mtime):
            return output_path

    # Try emcc first, then clang
    emcc = shutil.which("emcc")
    clang = shutil.which("clang")

    if emcc:
        cmd = [
            emcc,
            "-O3",
            "-flto",
            "-sSTANDALONE_WASM=1",
            f"-I{platform_dir}",
            f"-I{include_dir}",
        ]
        if extra_cflags:
            cmd.extend(extra_cflags)
        cmd.extend([str(s) for s in sources])
        if entrypoint:
            cmd.extend([f"-sEXPORTED_FUNCTIONS=['_{entrypoint}']"])
        else:
            cmd.append("-sEXPORT_ALL=1")
        if extra_ldflags:
            cmd.extend(extra_ldflags)
        cmd.extend(["-o", str(output_path)])
    elif clang:
        cmd = [
            clang,
            "--target=wasm32",
            "-nostdlib",
            "-O3",
            "-flto",
            f"-I{platform_dir}",
            f"-I{include_dir}",
        ]
        if extra_cflags:
            cmd.extend(extra_cflags)
        cmd.extend([str(s) for s in sources])
        if entrypoint:
            cmd.extend([f"-Wl,--export={entrypoint}"])
        else:
            cmd.append("-Wl,--no-entry")
        if extra_ldflags:
            cmd.extend(extra_ldflags)
        cmd.extend(["-o", str(output_path)])
    else:
        raise RuntimeError("Neither 'emcc' nor 'clang' found for WebAssembly compilation")

    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"WebAssembly compilation failed: {e.stderr}\nCommand: {' '.join(cmd)}"
        )

    return output_path


if __name__ == "__main__":
    out = compile_capi_proxy(force=True)
    print(f"[+] Compiled modular C library {out} ({out.stat().st_size} bytes)")
    wasi_out = compile_wasi_target(force=True)
    print(f"[+] Compiled WASI WebAssembly library {wasi_out} ({wasi_out.stat().st_size} bytes)")
