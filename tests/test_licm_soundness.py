"""Regression tests for LICM soundness (Phase 31).

Loop-Invariant Code Motion must not hoist attribute/subscript reads out of a loop
that writes heap state (container stores, attribute stores, method calls), because
the read can observe a different value on every iteration. Reads of immutable
strings are the exception: container writes cannot change them, so they still
move to the preheader.
"""

import ast
import subprocess
import tempfile
from pathlib import Path

import pytest

from luthon.cir import optimize_cir
from luthon.ir import IRLowerer
from luthon.optimizer import loop_invariant_code_motion_function
from luthon.semantic import SemanticAnalyzer
from luthon.transpiler import transpile_ir


def _run(source: str, optimize: bool = True) -> list[str]:
    lua = transpile_ir(source, optimize=optimize)
    with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False) as f:
        f.write(lua)
        path = Path(f.name)
    try:
        res = subprocess.run(["luajit", str(path)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        return res.stdout.split()
    finally:
        path.unlink(missing_ok=True)


def _hoisted_ops(source: str) -> tuple[int, set[str]]:
    """Run LICM over every function and report (preheader count, hoisted ops)."""
    tree = ast.parse(source)
    SemanticAnalyzer().analyze(tree)
    module = IRLowerer().lower(tree)
    return _licm_hoisted_ops(module)


def _specialized_hoisted_ops(source: str) -> tuple[int, set[str]]:
    """Like _hoisted_ops, but after CIR specialization (string/subscript ops)."""
    tree = ast.parse(source)
    scope = SemanticAnalyzer().analyze(tree)
    module = IRLowerer().lower_module(tree, scope)
    optimize_cir(module)
    return _licm_hoisted_ops(module)


def _licm_hoisted_ops(module) -> tuple[int, set[str]]:
    ops: set[str] = set()
    preheaders = 0
    for fn in module.functions:
        loop_invariant_code_motion_function(fn)
        for b in fn.blocks:
            if "_preheader" in b.label:
                preheaders += 1
                ops.update(ins.op for ins in b.instrs)
    return preheaders, ops


CASES = {
    "list_element_write": """
t = [1, 2]
for i in range(3):
    t[0] = i
    print(t[0])
""",
    "dict_key_write": """
d = {"a": 1}
for i in range(3):
    d["a"] = i
    print(d["a"])
""",
    "nested_container_write": """
t = [[0], [0]]
for i in range(3):
    t[0][0] = i
    print(t[0][0])
""",
    "attribute_write": """
class Box:
    def __init__(self):
        self.v = 0

b = Box()
acc = 0
for i in range(3):
    b.v = b.v + 1
    acc = acc + b.v
print(acc)
""",
    "method_call_mutates": """
class Counter:
    def __init__(self):
        self.n = 0

    def bump(self):
        self.n = self.n + 1

c = Counter()
acc = 0
for i in range(3):
    c.bump()
    acc = acc + c.n
print(acc)
""",
    "operator_dispatch_mutates_attribute": """
class Box:
    def __init__(self):
        self.v = 0

class Adder:
    def __init__(self):
        self.box = None

    def __add__(self, other):
        self.box.v = self.box.v + 1
        return 1

def run():
    box = Box()
    adder = Adder()
    adder.box = box
    acc = 0
    for i in range(3):
        unused = adder + 0
        acc = acc + box.v
    return acc

print(run())
""",
    "operator_dispatch_side_effect": """
class Counter:
    def __init__(self):
        self.n = 0

    def __add__(self, other):
        self.n = self.n + 1
        return self.n

def run():
    counter = Counter()
    total = 0
    for i in range(3):
        total = total + (counter + 0)
    return total

print(run())
""",
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_optimized_loop_matches_unoptimized(name):
    source = CASES[name]
    assert _run(source, optimize=True) == _run(source, optimize=False)


@pytest.mark.parametrize("name", sorted(CASES))
def test_optimized_loop_matches_cpython(name):
    source = CASES[name]
    res = subprocess.run(["python3", "-c", source], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert _run(source, optimize=True) == res.stdout.split()


def test_licm_does_not_hoist_attr_read_from_mutating_loop():
    preheaders, hoisted = _hoisted_ops(CASES["attribute_write"])
    assert preheaders
    assert "GET_ATTR" not in hoisted


# Every opcode that reads mutable heap state; none may be hoisted out of a loop
# that stores into a container or attribute. Immutable string reads
# (SLICE_STR/STR_FIND/BYTE_SUBSCR) are deliberately absent.
MUTABLE_HEAP_READ_OPS = {
    "GET_ATTR", "SUBSCR", "SUBSCR_DIRECT", "SUBSCR_FAST_INDEX",
    "SUBSCR_FAST_VAR_INDEX", "SUBSCR_FAST_KEY", "STR_JOIN",
}


def test_licm_does_not_hoist_subscript_read_from_mutating_loop():
    preheaders, hoisted = _hoisted_ops(CASES["list_element_write"])
    assert preheaders
    assert not (hoisted & MUTABLE_HEAP_READ_OPS)


STRING_READ_CASES = {
    "string_slice": """
def run():
    s = "abcdef"
    data = [0, 0, 0]
    for i in range(3):
        data[0] = i
        keep = s[1:3]
    return keep

print(run())
""",
    "string_find": """
def run():
    s = "abcdef"
    data = [0, 0, 0]
    for i in range(3):
        data[0] = i
        keep = s.find("cd")
    return keep

print(run())
""",
}


@pytest.mark.parametrize("name", sorted(STRING_READ_CASES))
def test_licm_hoists_string_read_from_container_writing_loop(name):
    source = STRING_READ_CASES[name]
    preheaders, hoisted = _specialized_hoisted_ops(source)
    assert preheaders
    # Python strings are immutable, so a container store cannot invalidate them.
    assert hoisted & {"SLICE_STR", "STR_FIND"}
    assert _run(source, optimize=True) == _run(source, optimize=False)
    res = subprocess.run(["python3", "-c", source], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert _run(source, optimize=True) == res.stdout.split()


def test_licm_does_not_hoist_global_string_read_past_calls():
    # Module-level names are globals: a call in the loop can rebind `s`, so the
    # string read must stay in the body even though it cannot be mutated.
    source = """
s = "abcdef"
data = [0, 0, 0]

def touch(x):
    return x

for i in range(3):
    data[0] = i
    keep = s[1:3]
    touch(keep)
print(keep)
"""
    preheaders, hoisted = _specialized_hoisted_ops(source)
    assert preheaders
    assert "SLICE_STR" not in hoisted


def test_licm_does_not_hoist_dispatching_binop():
    preheaders, hoisted = _hoisted_ops(CASES["operator_dispatch_side_effect"])
    assert preheaders
    # `counter + 0` lowers to _luthon_add, which may run __add__.
    assert "BINOP" not in hoisted


def test_licm_still_hoists_arithmetic_from_pure_loop():
    preheaders, hoisted = _hoisted_ops("""
def calc(n):
    total = 0
    for i in range(n):
        inv = 42 * 10
        total = total + i + inv
    return total
""")
    assert preheaders
    # The lowering already folds 42 * 10, so the invariant value is a CONST here.
    assert "CONST" in hoisted
