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


DIRECT_NONE_PROBE = '''
def implicit():
    pass

def explicit():
    return None

lst = [1, None, "a"]
s = {1, None, 2}
d = {None: 5}

assert len(lst) == 3, "list len"
assert len(s) == 3, "set len"
assert d[None] == 5, "dict sentinel key"
d[None] = 7
assert d[None] == 7, "dict sentinel key update"
assert None in lst, "None in list"
assert None in d, "None in dict"
assert None in s, "None in set"
assert repr(lst) == "[1, None, 'a']", "list repr"
assert repr(None) == "None", "None repr"
assert str(None) == "None", "None str"
assert bool(None) is False, "None bool"
assert implicit() is None, "implicit return is None"
assert explicit() is None, "explicit return is None"
assert implicit() == explicit(), "implicit/explicit None equal"

x = None
assert x is None, "x is None after assignment"

print("NONE_SENTINEL_PASSED")
'''


DIRECT_BYTES_PROBE = '''
b = b"Hi"
assert len(b) == 2, "bytes len"
assert repr(b) == "b'Hi'", "bytes repr"
assert bytes(b"Hi") == b"Hi", "bytes copy equality"
assert bytes(b"Hi") != "Hi", "bytes != str"
assert b + b"!" == b"Hi!", "bytes concat"
raw = b"\\x00\\xef\\xffz"
assert len(raw) == 4, "binary bytes len"
assert b"".join([b"a", b"b", b"c"]) == b"abc", "bytes join"
assert b"-".join([b"x", b"y"]) == b"x-y", "bytes join sep"
assert "abc".encode("utf-8") == b"abc", "str.encode returns bytes"
assert b"abc".decode("utf-8") == "abc", "bytes decode"
assert int(b"42") == 42, "int of bytes"

print("BYTES_PASSED")
'''


NONE_SENTINEL_PROBE = '''
def implicit():
    pass

def explicit():
    return None

def gen():
    yield 1
    yield None
    yield 3

lst = [1, None, "a"]
tup = (1, None, 2)
s = {1, None, 2}
d = {None: 5}

assert len(lst) == 3, "list len"
assert len(tup) == 3, "tuple len"
assert len(s) == 3, "set len"
assert lst[1] is None, "list element is None"
assert lst == [1, None, "a"], "list equality"
assert tup == (1, None, 2), "tuple equality"
assert d[None] == 5, "dict sentinel key"
d[None] = 7
assert d[None] == 7, "dict sentinel key update"
assert d.get(None) == 7, "dict get sentinel key"
assert None in lst, "None in list"
assert None in d, "None in dict"
assert None in s, "None in set"
assert repr(lst) == "[1, None, 'a']", "list repr"
assert repr(tup) == "(1, None, 2)", "tuple repr"
assert repr(d) == "{None: 7}", "dict repr"
assert repr(None) == "None", "None repr"
assert str(None) == "None", "None str"
assert bool(None) is False, "None bool"
assert implicit() is None, "implicit return is None"
assert explicit() is None, "explicit return is None"
assert implicit() == explicit(), "implicit/explicit None equal"

collected = []
for x in gen():
    collected.append(x)
assert collected == [1, None, 3], "generator yields None"

values = []
for x in s:
    values.append(x)
assert len(values) == 3, "set iteration count"

d2 = {}
d2[None] = 1
assert len(d2) == 1 and d2[None] == 1, "empty dict sentinel key"

x = None
assert x is None, "x is None after assignment"

print("NONE_SENTINEL_PASSED")
'''


def _run_luajit(lua_path):
    res = subprocess.run(["luajit", str(lua_path)], capture_output=True, text=True)
    assert res.returncode == 0, f"Execution failed: {res.stderr}"
    return res.stdout


def test_none_sentinel_ir_pipeline(tmp_path):
    from luthon.transpiler import transpile_ir

    py_file = tmp_path / "none_probe.py"
    py_file.write_text(NONE_SENTINEL_PROBE)
    lua_file = tmp_path / "none_probe.lua"
    lua_file.write_text(transpile_ir(NONE_SENTINEL_PROBE))
    out = _run_luajit(lua_file)
    assert "NONE_SENTINEL_PASSED" in out


def test_none_sentinel_pure_lua_pipeline(tmp_path):
    py_file = tmp_path / "none_probe.py"
    py_file.write_text(NONE_SENTINEL_PROBE)
    lua_file = tmp_path / "none_probe.lua"

    res = subprocess.run(["luajit", "src/luthon/lua/luthon_lua.lua", str(py_file), str(lua_file)],
                         capture_output=True, text=True)
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"
    out = _run_luajit(lua_file)
    assert "NONE_SENTINEL_PASSED" in out


def test_none_sentinel_direct_pipeline(tmp_path):
    from luthon.transpiler import transpile

    # transpile() output is standalone (guarded shims, no prelude needed).
    # It is semantically looser than the IR pipelines (no index shifting,
    # untagged tables), so it gets an index-agnostic probe.
    lua_file = tmp_path / "none_probe_direct.lua"
    lua_file.write_text(transpile(DIRECT_NONE_PROBE))
    out = _run_luajit(lua_file)
    assert "NONE_SENTINEL_PASSED" in out


def test_set_semantics(tmp_path):
    from luthon.transpiler import transpile_ir

    prog = '''
s1 = {1, 2, 3}
s2 = set([2, 3, 4])

assert len(s1) == 3 and len(s2) == 3, "set len"
assert type(s1).__name__ == "set", "set type name"
assert repr(s1) == "{1, 2, 3}", "set repr"
assert 2 in s1 and 4 in s2, "set membership"
assert 9 not in s1, "set non-membership"

s1.add(5)
assert 5 in s1 and len(s1) == 4, "set add"
s1.remove(1)
assert 1 not in s1 and len(s1) == 3, "set remove"

members = []
for x in s1:
    members.append(x)
assert sorted(members) == [2, 3, 5], "set iterates members"

from_set = set([1, 2, 3])
assert repr(from_set) == "{1, 2, 3}", "set() from list"

comp = {x * x for x in [1, 2, 3]}
assert repr(comp) == "{1, 4, 9}", "set comprehension"

lst_from_set = list(s2)
assert sorted(lst_from_set) == [2, 3, 4], "list(set)"

print("SET_SEMANTICS_PASSED")
'''
    lua_file = tmp_path / "set_probe.lua"
    lua_file.write_text(transpile_ir(prog))
    out = _run_luajit(lua_file)
    assert "SET_SEMANTICS_PASSED" in out


BYTES_PROBE = '''
b = b"Hi"
assert type(b).__name__ == "bytes", "bytes type name"
assert isinstance(b, bytes) is True, "isinstance bytes"
assert isinstance("Hi", bytes) is False, "str is not bytes"
assert len(b) == 2, "bytes len"
assert b[0] == 72 and b[1] == 105 and b[-1] == 105, "bytes indexing"
assert repr(b) == "b'Hi'", "bytes repr"
assert bytes(b"Hi") == b"Hi", "bytes copy equality"
assert bytes(b"Hi") != "Hi", "bytes != str"
assert b + b"!" == b"Hi!", "bytes concat"
assert b"Hi" + b"!" == b"Hi!", "bytes concat 2"
assert b[0:1] == b"H" and repr(b[0:1]) == "b'H'", "bytes slice"
raw = b"\\x00\\xef\\xffz"
assert len(raw) == 4 and raw[0] == 0 and raw[1] == 0xef, "binary bytes"
assert b"".join([b"a", b"b", b"c"]) == b"abc", "bytes join"
assert b"-".join([b"x", b"y"]) == b"x-y", "bytes join sep"
assert "abc".encode("utf-8") == b"abc", "str.encode returns bytes"
assert type("abc".encode()) is bytes or type("abc".encode()).__name__ == "bytes", "encode type"
assert b"abc".decode("utf-8") == "abc", "bytes decode"
assert int(b"42") == 42, "int of bytes"
d = {}
d[b"k"] = 1
assert d.get(b"k") == 1, "bytes dict key"
d[bytes(b"k")] = 2
assert d[b"k"] == 2, "bytes dict key by content"
assert b"hello world".startswith(b"hello") is True, "bytes startswith"
import base64
assert base64.b64encode(b"hello") == b"aGVsbG8=", "base64 returns bytes"
assert base64.b64decode(b"aGVsbG8=") == b"hello", "base64 roundtrip"

print("BYTES_PASSED")
'''


def test_bytes_semantics_ir_pipeline(tmp_path):
    from luthon.transpiler import transpile_ir

    lua_file = tmp_path / "bytes_probe.lua"
    lua_file.write_text(transpile_ir(BYTES_PROBE))
    out = _run_luajit(lua_file)
    assert "BYTES_PASSED" in out


def test_bytes_semantics_pure_lua_pipeline(tmp_path):
    py_file = tmp_path / "bytes_probe.py"
    py_file.write_text(BYTES_PROBE)
    lua_file = tmp_path / "bytes_probe.lua"

    res = subprocess.run(["luajit", "src/luthon/lua/luthon_lua.lua", str(py_file), str(lua_file)],
                         capture_output=True, text=True)
    assert res.returncode == 0, f"Transpile failed: {res.stderr}"
    out = _run_luajit(lua_file)
    assert "BYTES_PASSED" in out


def test_bytes_semantics_direct_pipeline(tmp_path):
    from luthon.transpiler import transpile

    # transpile() output is standalone with reduced semantics (no index
    # shifting, plain tables), so it gets its own probe.
    lua_file = tmp_path / "bytes_probe_direct.lua"
    lua_file.write_text(transpile(DIRECT_BYTES_PROBE))
    out = _run_luajit(lua_file)
    assert "BYTES_PASSED" in out
