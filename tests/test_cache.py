import tempfile, os
from pathlib import Path
from luthon.cache import CompilationCache
from luthon.cli import cache_key, compile_file

def test_cache_hit_unchanged():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / 'a.py'
        src.write_text('x = 1\n')
        cache = CompilationCache(os.path.join(d, 'cache'))
        cache.store(str(src), '-- lua', {})
        assert cache.lookup(str(src), {}) == '-- lua'

def test_cache_miss_changed():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / 'a.py'
        src.write_text('x = 1\n')
        cache = CompilationCache(os.path.join(d, 'cache'))
        cache.store(str(src), '-- lua', {})
        src.write_text('x = 2\n')
        assert cache.lookup(str(src), {}) is None


def test_cache_key_separates_pipeline_and_flags():
    base = cache_key("prog.py")
    assert cache_key("prog.py", use_ir=False) != base
    assert cache_key("prog.py", optimize=True) != base
    assert cache_key("prog.py", sourcemap=True) != base
    assert cache_key("prog.py", pure=True) != base
    assert cache_key("prog.py", use_ir=False) != cache_key("prog.py", optimize=True)


def test_optimized_flag_does_not_reuse_plain_cache_entry(tmp_path):
    src = tmp_path / "prog.py"
    # Constant folding changes the emitted Lua, so an incorrectly shared cache
    # entry would return the unoptimized artifact verbatim.
    src.write_text("x = 2 * 3\nprint(x)\n")
    cache_dir = tmp_path / "cache"

    plain, _ = compile_file(
        input_path=src, use_ir=True, optimize=False,
        cache_dir=str(cache_dir), output_path=tmp_path / "plain.lua",
    )
    optimized, _ = compile_file(
        input_path=src, use_ir=True, optimize=True,
        cache_dir=str(cache_dir), output_path=tmp_path / "optimized.lua",
    )

    assert plain != optimized
    entries = [p for p in cache_dir.iterdir() if p.is_dir()]
    assert len(entries) == 2


def test_no_ir_flag_does_not_reuse_ir_cache_entry(tmp_path):
    src = tmp_path / "prog.py"
    src.write_text("print(1)\n")
    cache_dir = tmp_path / "cache"

    ir_lua, _ = compile_file(
        input_path=src, use_ir=True, cache_dir=str(cache_dir),
        output_path=tmp_path / "ir.lua",
    )
    ast_lua, _ = compile_file(
        input_path=src, use_ir=False, cache_dir=str(cache_dir),
        output_path=tmp_path / "ast.lua",
    )

    assert ir_lua != ast_lua
    entries = [p for p in cache_dir.iterdir() if p.is_dir()]
    assert len(entries) == 2
