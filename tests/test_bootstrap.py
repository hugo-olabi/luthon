"""Test Phase 7 bootstrap pipeline: pure-Lua transpiler vs CPython."""

import subprocess
from pathlib import Path


def test_python_and_pure_lua_runtime_preludes_match():
    from luthon.stdlib import STDLIB_LUA

    bootstrap = (Path(__file__).parent.parent / "src/luthon/lua/bootstrap.lua").read_text()
    assert STDLIB_LUA.lstrip("\n") == bootstrap


def test_pure_lua_bootstrap_transpile_and_run(tmp_path):
    prog = """
def is_even(n):
    return n % 2 == 0

def square(n):
    return n * n

def sum_even_squares(limit):
    total = 0
    for i in range(limit):
        if is_even(i):
            total += square(i)
    return total

print("Result:", sum_even_squares(10))
"""
    py_file = tmp_path / "test_prog.py"
    py_file.write_text(prog)

    lua_file = tmp_path / "test_prog.lua"

    # Transpile via pure-Lua pipeline
    cmd_transpile = ["luajit", "src/luthon/lua/luthon_lua.lua", str(py_file), str(lua_file)]
    res = subprocess.run(cmd_transpile, capture_output=True, text=True)
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"
    assert lua_file.exists()

    # Execute under LuaJIT
    cmd_run = ["luajit", str(lua_file)]
    run_res = subprocess.run(cmd_run, capture_output=True, text=True)
    assert run_res.returncode == 0, f"Execution failed: {run_res.stderr}"
    assert run_res.stdout.strip() == "Result:\t120" or run_res.stdout.strip() == "Result: 120"


def test_pure_lua_fib(tmp_path):
    fib_py = Path("bench/parser_test.py")
    lua_file = tmp_path / "fib.lua"

    res = subprocess.run(["luajit", "src/luthon/lua/luthon_lua.lua", str(fib_py), str(lua_file)],
                         capture_output=True, text=True)
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"

    run_res = subprocess.run(["luajit", str(lua_file)], capture_output=True, text=True)
    assert run_res.returncode == 0, f"Execution failed: {run_res.stderr}"
    assert run_res.stdout.strip() == "55"


NUMERIC_PRECISION_PROG = """
print(1/3)
print(1/3*3 == 1.0)
print(0.1 + 0.2)
print(2**10)
"""


def test_pure_lua_constant_folding_keeps_double_precision(tmp_path):
    """Constant folding must not truncate doubles via LuaJIT's %.14g tostring."""
    py_file = tmp_path / "nums.py"
    py_file.write_text(NUMERIC_PRECISION_PROG)
    lua_file = tmp_path / "nums.lua"

    res = subprocess.run(["luajit", "src/luthon/lua/luthon_lua.lua", str(py_file), str(lua_file)],
                         capture_output=True, text=True)
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"

    run_res = subprocess.run(["luajit", str(lua_file)], capture_output=True, text=True)
    assert run_res.returncode == 0, f"Execution failed: {run_res.stderr}"
    assert run_res.stdout.strip().splitlines() == [
        "0.3333333333333333",
        "True",
        "0.30000000000000004",
        "1024",
    ]


def test_python_pipeline_constant_folding_keeps_double_precision(tmp_path):
    """The Python pipeline must fold 1/3 to the same full-precision double."""
    import sys

    py_file = tmp_path / "nums.py"
    py_file.write_text(NUMERIC_PRECISION_PROG)
    lua_file = tmp_path / "nums.lua"

    res = subprocess.run(
        [sys.executable, "-m", "luthon.main", "transpile", str(py_file),
         "-o", str(lua_file), "--no-cache"],
        capture_output=True, text=True, env={"PYTHONPATH": "src"}
    )
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"

    run_res = subprocess.run(["luajit", str(lua_file)], capture_output=True, text=True)
    assert run_res.returncode == 0, f"Execution failed: {run_res.stderr}"
    assert run_res.stdout.strip().splitlines() == [
        "0.3333333333333333",
        "True",
        "0.30000000000000004",
        "1024",
    ]


def test_special_float_values_are_lua_literals(tmp_path):
    """inf/-inf/nan must be emitted as Lua expressions, not undefined globals."""
    import sys

    py_file = tmp_path / "specials.py"
    py_file.write_text("print(1e400)\nprint(-1e400)\n")
    lua_file = tmp_path / "specials.lua"

    res = subprocess.run(
        [sys.executable, "-m", "luthon.main", "transpile", str(py_file),
         "-o", str(lua_file), "--no-cache"],
        capture_output=True, text=True, env={"PYTHONPATH": "src"}
    )
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"

    run_res = subprocess.run(["luajit", str(lua_file)], capture_output=True, text=True)
    assert run_res.returncode == 0, f"Execution failed: {run_res.stderr}"
    assert run_res.stdout.strip().splitlines() == ["inf", "-inf"]


def test_pure_lua_special_float_values_are_lua_literals(tmp_path):
    py_file = tmp_path / "specials.py"
    py_file.write_text("print(1e400)\nprint(-1e400)\n")
    lua_file = tmp_path / "specials.lua"

    res = subprocess.run(["luajit", "src/luthon/lua/luthon_lua.lua", str(py_file), str(lua_file)],
                         capture_output=True, text=True)
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"

    run_res = subprocess.run(["luajit", str(lua_file)], capture_output=True, text=True)
    assert run_res.returncode == 0, f"Execution failed: {run_res.stderr}"
    assert run_res.stdout.strip().splitlines() == ["inf", "-inf"]
