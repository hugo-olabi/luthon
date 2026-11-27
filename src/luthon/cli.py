"""Command-line interface for Luthon."""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .transpiler import transpile
from .cache import CompilationCache
from .semantic import analyze


def cache_key(
    input_path: Path | str,
    use_ir: bool = True,
    optimize: bool = False,
    sourcemap: bool = False,
    pure: bool = False,
) -> str:
    """Build a cache key that captures every flag affecting the emitted artifact."""
    key = f"{input_path}:{'ir' if use_ir else 'ast'}"
    if optimize:
        key += ":opt"
    if sourcemap:
        key += ":map"
    if pure:
        key += ":pure"
    return key


def compile_file(
    input_path: Path,
    use_ir: bool = True,
    optimize: bool = False,
    sourcemap: bool = False,
    no_cache: bool = False,
    cache_dir: str | None = None,
    output_path: Path | None = None,
    pure: bool = False,
    dump_vectorization: bool = False,
) -> tuple[str, Path | None]:
    """Compiles a Python file to Lua using cache and specified pipeline."""
    src = input_path.read_text()
    key = cache_key(input_path, use_ir=use_ir, optimize=optimize, sourcemap=sourcemap, pure=pure)
    cache = None if (no_cache or dump_vectorization) else CompilationCache(cache_dir)
    deps = {}
    lua = None
    if cache is not None:
        lua = cache.lookup(key, deps)
        if lua is not None:
            if output_path:
                output_path.write_text(lua)
            return lua, output_path

    if use_ir:
        from .transpiler import transpile_ir
        if sourcemap:
            import json
            lua, sm = transpile_ir(src, optimize=optimize, sourcemap=True, filename=str(input_path), dump_vectorization=dump_vectorization)
            sm_path = (output_path.with_suffix(".lua.map") if output_path else input_path.with_suffix(".lua.map"))
            sm_path.write_text(json.dumps(sm.to_dict(), indent=2))
        else:
            lua = transpile_ir(src, optimize=optimize, filename=str(input_path), dump_vectorization=dump_vectorization)
    else:
        lua = transpile(src)

    if dump_vectorization:
        from .cir import print_vectorization_report
        print_vectorization_report()

    if pure:
        lua = "_G.__LUTHON_PURE__ = true\n" + lua

    if cache is not None:
        cache.store(key, lua, deps)

    if output_path:
        output_path.write_text(lua)

    return lua, output_path


def run_file(
    input_path: Path,
    script_args: list[str] | None = None,
    use_ir: bool = True,
    optimize: bool = False,
    no_cache: bool = False,
    cache_dir: str | None = None,
    profile: bool = False,
    dump_traces: bool = False,
    direct_jit: bool = False,
    pure: bool = False,
    dump_vectorization: bool = False,
    module_cache: bool = True,
) -> int:
    """Compiles a Python file and executes it immediately under LuaJIT."""
    # Fast path: direct execution of valid cached Lua artifact
    if direct_jit and not no_cache:
        cache = CompilationCache(cache_dir)
        cached_lua = cache.get_cached_output_path(
            cache_key(input_path, use_ir=use_ir, optimize=optimize, pure=pure)
        )
        if cached_lua is not None:
            cmd = ["luajit"]
            if profile:
                cmd.extend(["-jp"])
            if dump_traces:
                cmd.extend(["-jdump"])
            cmd.append(str(cached_lua))
            if script_args:
                cmd.extend(script_args)
            env = os.environ.copy()
            if no_cache:
                if not module_cache:
                    env["LUTHON_NO_CACHE"] = "1"
            elif cache_dir:
                env["LUTHON_CACHE_DIR"] = str(Path(cache_dir).resolve())
            else:
                env["LUTHON_CACHE_DIR"] = str((Path.cwd() / ".luthon_cache").resolve())
            env["LUTHON_EXECUTED_FILE"] = str(Path(input_path).resolve())
            luthon_sp = str(Path.home() / ".luthon" / "site-packages")
            env["LUTHON_SITE_PACKAGES"] = luthon_sp
            script_dir = str(Path(input_path).resolve().parent)
            cwd_dir = str(Path.cwd().resolve())
            existing_py_path = env.get("PYTHONPATH", "")
            paths_to_add = [script_dir]
            if cwd_dir != script_dir:
                paths_to_add.append(cwd_dir)
            paths_to_add.append(luthon_sp)
            if existing_py_path:
                paths_to_add.append(existing_py_path)
            env["PYTHONPATH"] = os.pathsep.join(paths_to_add)
            if pure:
                env["LUTHON_PURE"] = "1"
            pkg_src = str(Path(__file__).parent.parent)
            pkg_root = str(Path(__file__).parent.parent.parent)
            current_lua_path = env.get("LUA_PATH", ";;")
            if pure:
                extra_paths = f"{pkg_root}/?.lua;{pkg_src}/?.lua;{pkg_src}/?/init.lua;{pkg_src}/luthon/lua/?.lua"
            else:
                extra_paths = f"{pkg_root}/?.lua;{pkg_src}/?.lua;{pkg_src}/?/init.lua;{pkg_src}/luthon/lua/?.lua;{pkg_src}/luthon/lua/native/?.lua;{pkg_src}/luthon/lua/native/?/init.lua"
            env["LUA_PATH"] = f"{extra_paths};{current_lua_path}" if current_lua_path != ";;" else f"{extra_paths};;"
            try:
                from .native.build_capi import get_native_library_path, compile_native_library
                native_lib = get_native_library_path()
                if not native_lib.exists():
                    native_lib = compile_native_library()
                if native_lib.exists():
                    env["LUTHON_LIB"] = str(native_lib.resolve())
            except Exception:
                pass
            proc = subprocess.run(cmd, env=env)
            return proc.returncode

    with tempfile.NamedTemporaryFile(suffix=".lua", delete=False) as tmp:
        tmp_lua_path = Path(tmp.name)

    try:
        compile_file(
            input_path=input_path,
            use_ir=use_ir,
            optimize=optimize,
            no_cache=no_cache,
            cache_dir=cache_dir,
            output_path=tmp_lua_path,
            pure=pure,
            dump_vectorization=dump_vectorization,
        )

        cmd = ["luajit"]
        if profile:
            cmd.extend(["-jp"])
        if dump_traces:
            cmd.extend(["-jdump"])
        cmd.append(str(tmp_lua_path))
        if script_args:
            cmd.extend(script_args)

        env = os.environ.copy()
        if no_cache:
            if not module_cache:
                env["LUTHON_NO_CACHE"] = "1"
        elif cache_dir:
            env["LUTHON_CACHE_DIR"] = str(Path(cache_dir).resolve())
        else:
            env["LUTHON_CACHE_DIR"] = str((Path.cwd() / ".luthon_cache").resolve())
        env["LUTHON_EXECUTED_FILE"] = str(Path(input_path).resolve())
        luthon_sp = str(Path.home() / ".luthon" / "site-packages")
        env["LUTHON_SITE_PACKAGES"] = luthon_sp
        if "VIRTUAL_ENV" not in env and sys.prefix != getattr(sys, "base_prefix", sys.prefix):
            env["VIRTUAL_ENV"] = sys.prefix
        script_dir = str(Path(input_path).resolve().parent)
        cwd_dir = str(Path.cwd().resolve())
        existing_py_path = env.get("PYTHONPATH", "")
        paths_to_add = [script_dir]
        if cwd_dir != script_dir:
            paths_to_add.append(cwd_dir)
        paths_to_add.append(luthon_sp)
        if existing_py_path:
            paths_to_add.append(existing_py_path)
        env["PYTHONPATH"] = os.pathsep.join(paths_to_add)
        if pure:
            env["LUTHON_PURE"] = "1"
        pkg_src = str(Path(__file__).parent.parent)
        pkg_root = str(Path(__file__).parent.parent.parent)
        current_lua_path = env.get("LUA_PATH", ";;")
        if pure:
            extra_paths = f"{pkg_root}/?.lua;{pkg_src}/?.lua;{pkg_src}/?/init.lua;{pkg_src}/luthon/lua/?.lua"
        else:
            extra_paths = f"{pkg_root}/?.lua;{pkg_src}/?.lua;{pkg_src}/?/init.lua;{pkg_src}/luthon/lua/?.lua;{pkg_src}/luthon/lua/native/?.lua;{pkg_src}/luthon/lua/native/?/init.lua"
        env["LUA_PATH"] = f"{extra_paths};{current_lua_path}" if current_lua_path != ";;" else f"{extra_paths};;"

        import sysconfig
        libdir = sysconfig.get_config_var('LIBDIR')
        ldlib = sysconfig.get_config_var('LDLIBRARY')
        if libdir and ldlib:
            libpy_path = Path(libdir) / ldlib
            if libpy_path.exists():
                env["LUTHON_LIBPYTHON"] = str(libpy_path)

        try:
            from .native.build_capi import get_native_library_path, compile_native_library
            native_lib = get_native_library_path()
            if not native_lib.exists():
                native_lib = compile_native_library()
            if native_lib.exists():
                env["LUTHON_LIB"] = str(native_lib.resolve())
        except Exception:
            pass

        proc = subprocess.run(cmd, env=env)
        return proc.returncode
    finally:
        try:
            if tmp_lua_path.exists():
                tmp_lua_path.unlink()
        except OSError:
            pass


def run_code(
    code: str,
    script_args: list[str] | None = None,
    use_ir: bool = True,
    optimize: bool = False,
    profile: bool = False,
    dump_traces: bool = False,
    pure: bool = False,
    dump_vectorization: bool = False,
    no_cache: bool = False,
    cache_dir: str | None = None,
) -> int:
    """Compiles and runs a code string directly under LuaJIT."""
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tmp_py:
        tmp_py.write(code)
        tmp_py_path = Path(tmp_py.name)
    try:
        if "LUTHON_NYI_FILE" not in os.environ:
            os.environ["LUTHON_NYI_FILE"] = str((Path.cwd() / "luthon_inline.luthon-nyi").resolve())
        return run_file(
            input_path=tmp_py_path,
            script_args=script_args,
            use_ir=use_ir,
            optimize=optimize,
            no_cache=True,
            cache_dir=cache_dir,
            profile=profile,
            dump_traces=dump_traces,
            pure=pure,
            dump_vectorization=dump_vectorization,
            module_cache=not no_cache,
        )
    finally:
        try:
            if tmp_py_path.exists():
                tmp_py_path.unlink()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv

    # Direct -c code execution check: `luthon -c "print(1)"`
    if raw_argv and raw_argv[0] == "-c":
        code = raw_argv[1] if len(raw_argv) > 1 else ""
        script_args = raw_argv[2:] if len(raw_argv) > 2 else []
        is_pure = "--pure" in script_args
        no_nyi = "--no-nyi" in script_args
        if no_nyi:
            os.environ["LUTHON_NYI_DISABLED"] = "1"
        filtered_args = [a for a in script_args if a not in ("--pure", "--no-nyi")]
        return run_code(code=code, script_args=filtered_args, pure=is_pure)

    # Direct execution check: if first argument is a .py file or an existing file (not a known command or option flag)
    # e.g.: `luthon ./main.py` or `luthon script.py arg1 arg2` or `luthon script.py --pure`
    known_commands = {"transpile", "analyze", "run", "pip", "install", "venv", "build", "vendor", "reflect", "-h", "--help"}
    if raw_argv and raw_argv[0] not in known_commands and not raw_argv[0].startswith("-"):
        candidate = Path(raw_argv[0])
        if candidate.suffix == ".py" or candidate.is_file():
            is_pure = "--pure" in raw_argv[1:]
            filtered_args = [a for a in raw_argv[1:] if a != "--pure"]
            return run_file(input_path=candidate, script_args=filtered_args, direct_jit=True, pure=is_pure)

    parser = argparse.ArgumentParser(prog="luthon", description="Python -> LuaJIT transpiler & runner")
    sub = parser.add_subparsers(dest="command")

    # install command shorthand: `luthon install <package>`
    inst = sub.add_parser("install", help="Install a package from PyPI into Luthon site-packages")
    inst.add_argument("packages", nargs="+", help="Package(s) to install")
    inst.add_argument("--no-aot", action="store_true", help="Skip AOT pre-compilation to Lua")
    inst.add_argument("--no-deps", action="store_true", help="Do not install dependencies")
    inst.add_argument("--target", default=None, help="Target installation directory")

    # pip command: `luthon pip <install|uninstall|list|freeze>`
    p = sub.add_parser("pip", help="Luthon package manager")
    p_sub = p.add_subparsers(dest="pip_action")

    p_install = p_sub.add_parser("install", help="Install package(s)")
    p_install.add_argument("packages", nargs="*", help="Package(s) to install")
    p_install.add_argument("-r", "--requirement", help="Install from requirements.txt")
    p_install.add_argument("--no-aot", action="store_true", help="Skip AOT pre-compilation to Lua")
    p_install.add_argument("--no-deps", action="store_true", help="Do not install dependencies")
    p_install.add_argument("--target", default=None, help="Target installation directory")

    p_uninstall = p_sub.add_parser("uninstall", help="Uninstall package(s)")
    p_uninstall.add_argument("packages", nargs="+", help="Package(s) to uninstall")
    p_uninstall.add_argument("--target", default=None, help="Target installation directory")

    p_list = p_sub.add_parser("list", help="List installed packages")
    p_list.add_argument("--target", default=None, help="Target installation directory")

    p_freeze = p_sub.add_parser("freeze", help="Output installed packages in requirements format")
    p_freeze.add_argument("--target", default=None, help="Target installation directory")

    # venv command: `luthon venv <env_dir>`
    v = sub.add_parser("venv", help="Create a local isolated Luthon virtual environment")
    v.add_argument("env_dir", nargs="?", default=".luthon_env", help="Directory for the environment (default: .luthon_env)")

    # run command: `luthon run <file.py> [args...]` or `luthon run -c <code> [args...]`
    r = sub.add_parser("run", help="Compile and run a Python file under LuaJIT")
    r.add_argument("input", nargs="?", default=None, help="Input .py file")
    r.add_argument("-c", "--code", default=None, help="Program passed in as string")
    r.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to the script")
    r.add_argument("--ir", action="store_true", default=True, help="Use IR pipeline (default: True)")
    r.add_argument("--no-ir", dest="ir", action="store_false", help="Use direct AST visitor pipeline")
    r.add_argument("--optimize", "-O", action="store_true", help="Run IR optimizations")
    r.add_argument("--dump-vectorization", action="store_true", help="Dump auto-vectorization diagnostics for loop nests")
    r.add_argument("--profile", action="store_true", help="Run with LuaJIT JIT profiler enabled (-jp)")
    r.add_argument("--dump-traces", action="store_true", help="Dump JIT trace bytecode and IR (-jdump)")
    r.add_argument("--direct", "--jit", dest="direct_jit", action="store_true", help="Execute directly via LuaJIT if cached artifact exists")
    r.add_argument("--no-cache", action="store_true", help="Disable compilation cache")
    r.add_argument("--cache-dir", default=None, help="Cache directory")
    r.add_argument("--pure", action="store_true", default=False, help="Disable native Lua shims; use only Luthon stdlib native and C-API proxy / binary reflection")
    r.add_argument("--no-nyi", action="store_true", default=False, help="Disable generation of .luthon-nyi fallback report")
    r.add_argument("--debug", action="store_true", default=False, help="Generate lowering decision diary in .luthon-debug/")

    t = sub.add_parser("transpile", help="Transpile a Python file to Lua")
    t.add_argument("input", help="Input .py file")
    t.add_argument("-o", "--output", help="Output .lua file (default stdout)")
    t.add_argument("--ir", action="store_true", default=True, help="Use IR pipeline instead of direct transpiler")
    t.add_argument("--no-ir", dest="ir", action="store_false", help="Use direct AST visitor pipeline")
    t.add_argument("--optimize", "-O", action="store_true", help="Run IR optimizations (constant folding, DCE, copy propagation)")
    t.add_argument("--dump-vectorization", action="store_true", help="Dump auto-vectorization diagnostics for loop nests")
    t.add_argument("--sourcemap", action="store_true", help="Generate VLQ source map")
    t.add_argument("--no-cache", action="store_true", help="Disable compilation cache")
    t.add_argument("--cache-dir", default=None, help="Cache directory")
    t.add_argument("--pure", action="store_true", default=False, help="Emit pure runtime mode (disables native Lua shims)")
    t.add_argument("--debug", action="store_true", default=False, help="Generate lowering decision diary in .luthon-debug/")

    a = sub.add_parser("analyze", help="Run semantic analysis on a Python file")
    a.add_argument("input", help="Input .py file")

    # build command: `luthon build <file.py> -o <binary>`
    b = sub.add_parser("build", help="Build a standalone executable bundle from a Python file")
    b.add_argument("input", help="Input .py file")
    b.add_argument("-o", "--output", required=True, help="Output executable binary path")
    b.add_argument("--target", default="native", choices=["native", "wasi", "wasm", "browser"], help="Compilation target: native executable, wasi preview 1, or browser wasm")
    b.add_argument("--standalone", action="store_true", default=True, help="Package as self-contained standalone bundle")
    b.add_argument("--optimize", "-O", action="store_true", default=True, help="Run IR optimizations")

    # vendor command: `luthon vendor <source_path_or_wheel> [-o <target_dir>]`
    ven = sub.add_parser("vendor", help="Transpile Python packages or wheels AOT into pure Lua libraries")
    ven.add_argument("source", help="Python source file, package directory, or .whl file to convert")
    ven.add_argument("-o", "--target", default=None, help="Output directory to store transpiled Lua package")
    ven.add_argument("--name", default=None, help="Override package name")
    ven.add_argument("--clean", action="store_true", help="Clean destination directory before transpiling")
    ven.add_argument("--no-optimize", action="store_true", help="Disable IR optimizations during conversion")

    # reflect command: `luthon reflect <binary.so> [-o <target_dir>]`
    ref = sub.add_parser("reflect", help="Reflect precompiled Python C-extension binary (.so/.pyd) and emit LuaJIT FFI binding")
    ref.add_argument("binary", help="Path to precompiled .so or .pyd binary")
    ref.add_argument("-o", "--target", default=None, help="Output directory or output .lua file path")
    ref.add_argument("--name", default=None, help="Override module name")

    args, extra = parser.parse_known_args(raw_argv)

    if getattr(args, "debug", False):
        os.environ["LUTHON_DEBUG"] = "1"

    if args.command == "run":
        if getattr(args, "no_nyi", False):
            os.environ["LUTHON_NYI_DISABLED"] = "1"
        if args.code is not None:
            script_args = ([args.input] if args.input else []) + (args.args or []) + extra
            return run_code(
                code=args.code,
                script_args=script_args,
                use_ir=args.ir,
                optimize=args.optimize,
                profile=args.profile,
                dump_traces=args.dump_traces,
                pure=getattr(args, "pure", False),
                dump_vectorization=getattr(args, "dump_vectorization", False),
                no_cache=getattr(args, "no_cache", False),
                cache_dir=getattr(args, "cache_dir", None),
            )
        if not args.input:
            parser.error("either input file or -c <code> must be specified")
        inp = Path(args.input)
        script_args = (args.args or []) + extra
        return run_file(
            input_path=inp,
            script_args=script_args,
            use_ir=args.ir,
            optimize=args.optimize,
            no_cache=args.no_cache,
            cache_dir=args.cache_dir,
            profile=args.profile,
            dump_traces=args.dump_traces,
            direct_jit=getattr(args, "direct_jit", False),
            pure=getattr(args, "pure", False),
            dump_vectorization=getattr(args, "dump_vectorization", False),
        )

    if args.command == "venv":
        from .pip import create_venv
        create_venv(Path(args.env_dir))
        return 0

    if args.command in ("install", "pip"):
        from .pip import PipInstaller
        target = Path(args.target) if getattr(args, "target", None) else None
        installer = PipInstaller(target_dir=target)

        # Handling `luthon install <package>`
        if args.command == "install":
            for pkg in args.packages:
                installer.install(pkg, aot_compile=not args.no_aot, install_deps=not args.no_deps)
            return 0

        # Handling `luthon pip <action>`
        action = getattr(args, "pip_action", None)
        if action == "install":
            pkgs = list(args.packages or [])
            if args.requirement:
                req_path = Path(args.requirement)
                if req_path.is_file():
                    for line in req_path.read_text().splitlines():
                        line = line.strip()
                        if line and not line.startswith("#"):
                            pkgs.append(line)
            if not pkgs:
                print("[-] No packages specified to install.")
                return 1
            for pkg in pkgs:
                installer.install(pkg, aot_compile=not args.no_aot, install_deps=not args.no_deps)
            return 0

        elif action == "uninstall":
            for pkg in args.packages:
                installer.uninstall(pkg)
            return 0

        elif action == "list":
            installed = installer.list_installed()
            if not installed:
                print(f"No packages installed in {installer.target_dir}")
                return 0
            print(f"Package{' ' * 20}Version")
            print(f"{'-' * 27}{'-' * 15}")
            for name, ver in installed:
                print(f"{name:<27}{ver}")
            return 0

        elif action == "freeze":
            for name, ver in installer.list_installed():
                print(f"{name}=={ver}")
            return 0

        else:
            p.print_help()
            return 0

    if args.command == "build":
        from .bundle import StandaloneBundler
        bundler = StandaloneBundler(optimize=args.optimize, target=args.target)
        out_bin = bundler.build_bundle(Path(args.input), Path(args.output))
        print(f"Built standalone executable: {out_bin} ({out_bin.stat().st_size} bytes)")
        return 0

    if args.command == "vendor":
        from .vendor import PackageVendor
        target_dir = Path(args.target) if args.target else None
        vendor = PackageVendor(target_dir=target_dir, optimize=not args.no_optimize)
        src_path = Path(args.source)
        stats = vendor.vendor_from_source(src_path, package_name=args.name, clean=args.clean)
        print(f"[+] Successfully converted {stats.succeeded_files}/{stats.total_files} files to Lua")
        print(f"    Target directory: {vendor.target_dir}")
        print(f"    Python bytes: {stats.total_bytes_py} -> Lua bytes: {stats.total_bytes_lua}")
        if stats.failed_files > 0:
            print(f"[-] {stats.failed_files} file(s) failed during conversion:")
            for path, err in stats.errors.items():
                print(f"    - {path}: {err}")
            return 1
        return 0

    if args.command == "reflect":
        from .reflect import BinaryReflector
        bin_path = Path(args.binary).resolve()
        reflector = BinaryReflector()
        meta = reflector.reflect_binary(bin_path, module_name=args.name)
        trampoline = reflector.generate_lua_trampoline(meta)

        target = Path(args.target) if args.target else Path(".")
        if target.is_dir():
            out_file = target / f"{meta.name}.lua"
        else:
            out_file = target
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(trampoline, encoding="utf-8")
        print(f"[+] Reflected {meta.name} ({len(meta.methods)} methods) -> {out_file}")
        for m in meta.methods:
            print(f"    - {m.name}: {m.doc or 'no docstring'}")
        return 0

    if args.command == "analyze":
        src = Path(args.input).read_text()
        root = analyze(src)
        print(f"module scope: {len(root.locals)} symbols, {len(root.children)} child scopes")
        return 0

    if args.command == "transpile":
        inp = Path(args.input)
        out_path = Path(args.output) if args.output else None
        lua, _ = compile_file(
            input_path=inp,
            use_ir=args.ir,
            optimize=args.optimize,
            sourcemap=args.sourcemap,
            no_cache=args.no_cache,
            cache_dir=args.cache_dir,
            output_path=out_path,
            pure=getattr(args, "pure", False),
            dump_vectorization=getattr(args, "dump_vectorization", False),
        )
        if out_path:
            print(f"Wrote {args.output}")
        else:
            sys.stdout.write(lua)
        return 0

    # default: print help
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
