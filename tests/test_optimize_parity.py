"""Differential tests: the optimizer must not change example program behavior.

Every example is compiled twice through the IR pipeline, once without and once
with the `-O` optimizer passes. Both Lua programs must print identical output,
and that output must also match CPython whenever CPython can run the example
(some examples import Luthon-only modules such as `ffi`).
"""

import subprocess
from pathlib import Path

import pytest

from luthon.cli import compile_file
from test_examples import _get_isolated_env

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
EXAMPLES = sorted(EXAMPLES_DIR.glob("*.py"))


def _run_lua(py_file: Path, optimize: bool, out_dir: Path) -> str:
    lua_file = out_dir / f"{py_file.stem}.{'opt' if optimize else 'plain'}.lua"
    compile_file(
        input_path=py_file,
        use_ir=True,
        optimize=optimize,
        no_cache=True,
        output_path=lua_file,
    )
    res = subprocess.run(
        ["luajit", str(lua_file)],
        capture_output=True,
        text=True,
        env=_get_isolated_env(),
    )
    assert res.returncode == 0, f"-O={'on' if optimize else 'off'} failed for {py_file.name}: {res.stderr}"
    return res.stdout


def _normalize(text: str) -> str:
    # Luthon's print separates arguments with tabs where CPython uses spaces.
    return " ".join(text.split())


@pytest.mark.parametrize("py_file", EXAMPLES, ids=lambda p: p.name)
def test_example_output_is_identical_with_and_without_optimizer(py_file, tmp_path):
    plain = _run_lua(py_file, False, tmp_path)
    optimized = _run_lua(py_file, True, tmp_path)
    assert optimized == plain, f"-O changed the output of {py_file.name}"

    cpython = subprocess.run(["python3", str(py_file)], capture_output=True, text=True)
    if cpython.returncode == 0:
        assert _normalize(optimized) == _normalize(cpython.stdout), (
            f"{py_file.name} output differs from CPython"
        )
