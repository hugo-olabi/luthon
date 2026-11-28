"""Persistent compilation cache for Luthon."""

import hashlib
import json
import os
from pathlib import Path

LUTHON_VERSION = "0.12.0"

_CACHED_COMPILER_HASH = None


def _compiler_hash():
    """Hash all source files in the luthon package to automatically invalidate cache on compiler changes."""
    global _CACHED_COMPILER_HASH
    if _CACHED_COMPILER_HASH is not None:
        return _CACHED_COMPILER_HASH
    pkg_dir = Path(__file__).parent
    h = hashlib.sha256()
    try:
        for p in sorted(pkg_dir.rglob("*.py")):
            h.update(p.read_bytes())
        for p in sorted(pkg_dir.rglob("*.lua")):
            h.update(p.read_bytes())
        _CACHED_COMPILER_HASH = h.hexdigest()[:16]
    except Exception:
        _CACHED_COMPILER_HASH = LUTHON_VERSION
    return _CACHED_COMPILER_HASH


def _path_hash(path):
    return hashlib.sha256(str(path).encode()).hexdigest()[:16]


def _content_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class CompilationCache:
    def __init__(self, cache_dir=None):
        self.cache_dir = Path(cache_dir) if cache_dir else Path(".luthon_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _entry_dir(self, path):
        return self.cache_dir / _path_hash(path)

    def _deps_valid(self, deps):
        """Validate caller-declared dependencies against the recorded hashes.

        ``deps`` maps module name -> (path, content_hash). A dependency fails
        validation when its current content hash differs from the recorded one;
        unreadable or missing dependency files also fail.
        """
        for _name, (dpath, dhash) in (deps or {}).items():
            try:
                if _content_hash(dpath) != dhash:
                    return False
            except OSError:
                return False
        return True

    def _valid_meta(self, path):
        """Load and validate the cache metadata for *path*; returns meta or None."""
        entry = self._entry_dir(path)
        meta_path = entry / "meta.json"
        if not meta_path.exists() or not (entry / "output.lua").exists():
            return None
        try:
            meta = json.loads(meta_path.read_text())
        except (json.JSONDecodeError, OSError):
            return None
        if meta.get("version") != LUTHON_VERSION or meta.get("compiler_hash") != _compiler_hash():
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        # Tier one: stat (mtime + size) check. Tier two: content hash, only
        # when the stat check fails (e.g. a same-content touch or a copied file).
        stat_match = (meta.get("mtime") == getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)) and meta.get("size") == st.st_size)
        if not stat_match:
            try:
                if _content_hash(path) != meta.get("content_hash"):
                    return None
            except OSError:
                return None
        return meta

    def lookup(self, path, deps=None):
        if self._valid_meta(path) is None or not self._deps_valid(deps):
            return None
        out_path = self._entry_dir(path) / "output.lua"
        try:
            return out_path.read_text()
        except OSError:
            return None

    def store(self, path, lua, deps=None):
        deps = deps or {}
        entry = self._entry_dir(path)
        entry.mkdir(parents=True, exist_ok=True)
        try:
            st = os.stat(path)
        except OSError:
            return
        meta = {
            "version": LUTHON_VERSION,
            "compiler_hash": _compiler_hash(),
            "mtime": getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)),
            "size": st.st_size,
            "content_hash": _content_hash(path),
            "deps": {k: v[1] for k, v in (deps or {}).items()},
        }
        meta_path = entry / "meta.json"
        out_path = entry / "output.lua"
        tmp_meta = entry / "meta.json.tmp"
        tmp_out = entry / "output.lua.tmp"
        tmp_out.write_text(lua)
        tmp_meta.write_text(json.dumps(meta))
        os.replace(tmp_out, out_path)
        os.replace(tmp_meta, meta_path)

    def get_cached_output_path(self, path):
        """Returns the Path to output.lua if cache entry is valid, else None."""
        if self._valid_meta(path) is None:
            return None
        return self._entry_dir(path) / "output.lua"

    def invalidate(self, path):
        import shutil
        entry = self._entry_dir(path)
        if entry.exists():
            shutil.rmtree(entry)
