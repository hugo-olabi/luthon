"""Python AST -> LuaJIT code generator.

Translates a broad subset of Python into Lua source that runs under LuaJIT.
"""

import ast
from typing import Any


class TranspileError(Exception):
    pass

# Minimal standalone runtime helpers emitted by the direct AST pipeline.
# Each definition is guarded so that a full prelude prepended ahead of the
# output is never clobbered.
_DIRECT_HELPERS_LUA = r"""if not _G._luthon_none then
  _G._luthon_none = setmetatable({
    __is_none__ = true,
    __bool__ = function() return false end,
    __tostring = function() return "None" end,
  }, {
    __tostring = function() return "None" end,
    __call = function() error("TypeError: 'NoneType' object is not callable") end,
    __index = function(t, k)
      if k == "__is_none__" then return true end
      error("AttributeError: 'NoneType' object has no attribute '" .. tostring(k) .. "'")
    end,
  })
end
None = _G._luthon_none

if not _G._luthon_truthy then
  function _luthon_truthy(x)
    if x == nil or x == false or x == _G._luthon_none then return false end
    local tx = type(x)
    if tx == "number" then return x ~= 0 end
    if tx == "string" then return #x > 0 end
    if tx == "table" then
      local mt = getmetatable(x)
      if mt and (mt.__list__ or mt.__tuple__) then return #x > 0 end
      if mt and (mt.__dict__ or mt.__set__ or mt.__frozenset__) then return next(x) ~= nil end
      if rawget(x, "__is_none__") then return false end
      return next(x) ~= nil
    end
    return true
  end
  _G._luthon_truthy = _luthon_truthy
end

if not _G._luthon_cmp then
  function _luthon_cmp(op, a, b)
    local a_none = (a == nil) or (a == _G._luthon_none) or (type(a) == "table" and rawget(a, "__is_none__") == true)
    local b_none = (b == nil) or (b == _G._luthon_none) or (type(b) == "table" and rawget(b, "__is_none__") == true)
    if a_none or b_none then
      if op == "is" or op == "==" or op == "eq" then return a_none and b_none end
      if op == "isnot" or op == "~=" or op == "ne" then return a_none ~= b_none end
      return false
    end
    if op == "is" then return rawequal(a, b) end
    if op == "isnot" then return not rawequal(a, b) end
    if op == "==" or op == "eq" then return a == b end
    if op == "~=" or op == "ne" then return a ~= b end
    if op == "<" or op == "lt" then return a < b end
    if op == "<=" or op == "le" then return a <= b end
    if op == ">" or op == "gt" then return a > b end
    if op == ">=" or op == "ge" then return a >= b end
    return false
  end
  _G._luthon_cmp = _luthon_cmp
end

if not _G._luthon_in then
  function _luthon_in(a, b)
    if type(b) == "table" then
      if b[a] ~= nil then return true end
      for i = 1, #b do if b[i] == a then return true end end
      return false
    end
    if type(b) == "string" and type(a) == "string" then return string.find(b, a, 1, true) ~= nil end
    return false
  end
  function _luthon_not_in(a, b) return not _luthon_in(a, b) end
end

if not _G.repr then
  local function _repr_quote(s)
    local has_s = string.find(s, "'", 1, true) ~= nil
    local has_d = string.find(s, '"', 1, true) ~= nil
    local q = (has_s and not has_d) and '"' or "'"
    local esc = s:gsub("\\", "\\\\")
    esc = esc:gsub("\n", "\\n"):gsub("\r", "\\r"):gsub("\t", "\\t")
    if q == "'" then
      esc = esc:gsub("'", "\\'")
    else
      esc = esc:gsub('"', '\\"')
    end
    return q .. esc .. q
  end
  function repr(x)
    if x == nil or x == _G._luthon_none then return "None" end
    local tx = type(x)
    if tx == "boolean" then return x and "True" or "False" end
    if tx == "number" then return tostring(x) end
    if tx == "string" then return _repr_quote(x) end
    if tx == "table" then
      local mt = getmetatable(x)
      local parts = {}
      if mt and mt.__bytes__ then
        return "b" .. _repr_quote(rawget(x, 1) or "")
      end
      if mt and mt.__set__ then
        for k in pairs(x) do parts[#parts+1] = repr(k) end
        return "{" .. table.concat(parts, ", ") .. "}"
      end
      if #x > 0 or next(x) == nil then
        for i = 1, #x do parts[#parts+1] = repr(x[i]) end
        return "[" .. table.concat(parts, ", ") .. "]"
      end
      for k, v in pairs(x) do parts[#parts+1] = repr(k) .. ": " .. repr(v) end
      return "{" .. table.concat(parts, ", ") .. "}"
    end
    return tostring(x)
  end
end

if not _G._luthon_str_encode then
  _luthon_str_encode = function(v)
    if type(v) == "table" then
      local mt = getmetatable(v)
      if mt and mt.__bytes__ then return setmetatable({v[1] or ""}, mt) end
    end
    return bytes(tostring(v or ""))
  end
  _luthon_str_decode = function(v)
    if type(v) == "table" then
      local mt = getmetatable(v)
      if mt and mt.__bytes__ then return v[1] or "" end
    end
    return tostring(v or "")
  end
end

if not _G.range then
  function range(a, b, step)
    if b == nil then a, b = 0, a; step = 1 end
    if step == nil then step = 1 end
    local r = {}
    if step > 0 then for i = a, b - 1, step do r[#r+1] = i end
    else for i = a, b + 1, step do r[#r+1] = i end end
    return r
  end
end

if not _G.bytes then
  local _dbytes_mt = {__bytes__ = true}
  local _direct_bytes_methods = {
    decode = function(self) return self[1] or "" end,
    join = function(self, iterable)
      local sep = self[1] or ""
      local parts = {}
      for _, e in ipairs(iterable) do
        if type(e) == "table" then parts[#parts+1] = e[1] or tostring(e) else parts[#parts+1] = tostring(e) end
      end
      return setmetatable({table.concat(parts, sep)}, _dbytes_mt)
    end,
    startswith = function(self, prefix)
      local s = self[1] or ""
      local p = type(prefix) == "table" and (prefix[1] or "") or tostring(prefix or "")
      return string.sub(s, 1, #p) == p
    end,
    endswith = function(self, suffix)
      local s = self[1] or ""
      local p = type(suffix) == "table" and (suffix[1] or "") or tostring(suffix or "")
      if #p == 0 then return true end
      return string.sub(s, -#p) == p
    end,
    hex = function(self)
      local s = self[1] or ""
      local hex = {}
      for i = 1, #s do hex[i] = string.format("%02x", string.byte(s, i)) end
      return setmetatable({table.concat(hex)}, _dbytes_mt)
    end,
    upper = function(self) return setmetatable({string.upper(self[1] or "")}, _dbytes_mt) end,
    lower = function(self) return setmetatable({string.lower(self[1] or "")}, _dbytes_mt) end,
  }
  _dbytes_mt.__tostring = function(t) return t[1] or "" end
  _dbytes_mt.__len = function(t) return #(t[1] or "") end
  _dbytes_mt.__eq = function(a, b) if type(b) == "table" then return (a[1] or "") == (b[1] or "") end return false end
  _dbytes_mt.__add = function(a, b)
    local sa = a[1] or ""
    local sb = type(b) == "table" and (b[1] or "") or tostring(b)
    return setmetatable({sa .. sb}, _dbytes_mt)
  end
  _dbytes_mt.__mul = function(a, b)
    if type(a) == "number" then a, b = b, a end
    local s = a[1] or ""
    local n = type(b) == "number" and b or 0
    return setmetatable({string.rep(s, n)}, _dbytes_mt)
  end
  _dbytes_mt.__index = function(t, k)
    if type(k) == "number" then
      local s = t[1] or ""
      if k < 0 then k = #s + k + 1 else k = k + 1 end
      return s:byte(k)
    end
    local bm = _direct_bytes_methods[k]
    if bm ~= nil then return bm end
    return nil
  end
  function bytes(s)
    if type(s) == "number" then
      local n = math.floor(s)
      if n < 0 then n = 0 end
      return setmetatable({string.rep("\0", n)}, _dbytes_mt)
    end
    if type(s) == "table" then return setmetatable({s[1] or tostring(s)}, _dbytes_mt) end
    return setmetatable({tostring(s or "")}, _dbytes_mt)
  end
end

if not _G.len then
  function len(t)
    local n = #t
    if n > 0 then
      local mt = getmetatable(t)
      if mt and (mt.__set__ or mt.__frozenset__ or mt.__bytes__) then n = 0 else return n end
    end
    local mt = getmetatable(t)
    if mt and mt.__bytes__ then return #(rawget(t, 1) or "") end
    local c = 0
    for _ in pairs(t) do c = c + 1 end
    return c
  end
end

open = open or io.open
ValueError = ValueError or function(m) return m end
sqrt = sqrt or math.sqrt
if not os.path then os.path = {join = function(...) local a={...}; return table.concat(a, '/') end} end
str = str or function(x) return tostring(x) end
int = int or function(x) if type(x) == "table" then local xmt = getmetatable(x) if xmt and xmt.__bytes__ then x = x[1] or "" end end return math.floor(tonumber(x) or 0) end
float = float or function(x) return tonumber(x) or 0.0 end
bool = bool or function(x) return not not _luthon_truthy(x) end
list = list or function(t) local r={} for i,v in ipairs(t or {}) do r[i]=v end return r end
dict = dict or function(t) return t or {} end
set = set or function(t) local r={} for _,v in ipairs(t or {}) do r[v]=true end return setmetatable(r, {__set__ = true}) end
tuple = tuple or function(t) return t end
abs = abs or math.abs
min = min or function(...) local a={...}; local m=a[1]; for i=2,#a do if a[i]<m then m=a[i] end end return m end
max = max or function(...) local a={...}; local m=a[1]; for i=2,#a do if a[i]>m then m=a[i] end end return m end
sum = sum or function(t) local s=0; for _,v in ipairs(t) do s=s+v end return s end
sorted = sorted or function(t) local r=list(t); table.sort(r); return r end
enumerate = enumerate or function(t) local r={}; for i,v in ipairs(t) do r[i]={i-1,v} end return r end
zip = zip or function(a,b) local r={}; for i=1,math.min(#a,#b) do r[i]={a[i],b[i]} end return r end
any = any or function(t) for _,v in ipairs(t) do if v then return true end end return false end
all = all or function(t) for _,v in ipairs(t) do if not v then return false end end return true end"""


class LuaEmitter:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.indent = 0

    def emit(self, text: str) -> None:
        self.lines.append("    " * self.indent + text)

    def block(self, text: str) -> None:
        self.emit(text)
        self.indent += 1

    def dedent(self) -> None:
        self.indent = max(0, self.indent - 1)

    def result(self) -> str:
        return "\n".join(self.lines) + "\n"


class Transpiler(ast.NodeVisitor):
    def __init__(self) -> None:
        self.out = LuaEmitter()
        self._in_class = False

    def transpile(self, source: str) -> str:
        tree = ast.parse(source)
        self.out.emit("-- Luthon runtime helpers")
        self.out.emit("local bit = require('bit')")
        # Shims are guarded (`if not _G.x`) so a full runtime prelude
        # prepended ahead of this output (e.g. STDLIB_LUA) is never
        # clobbered; standalone use gets a minimal self-sufficient set.
        self.out.emit(_DIRECT_HELPERS_LUA)
        self.out.emit("")
        for node in tree.body:
            self.visit(node)
        return self.out.result()

    # ---- statements ----

    def visit_Module(self, node: ast.Module) -> None:
        for stmt in node.body:
            self.visit(stmt)

    def visit_Expr(self, node: ast.Expr) -> None:
        val = self._expr(node.value)
        if val is not None:
            self.out.emit(val)

    def visit_Assign(self, node: ast.Assign) -> None:
        # multiple targets / unpacking
        if len(node.targets) == 1 and isinstance(node.targets[0], (ast.Tuple, ast.List)):
            t = node.targets[0]
            names = [self._expr(e) for e in t.elts]
            val = self._expr(node.value)
            # unpack via temp
            self.out.emit(f"do")
            self.out.indent += 1
            self.out.emit(f"local __tmp = {val}")
            for i, n in enumerate(names, start=1):
                self.out.emit(f"{n} = __tmp[{i}]")
            self.out.indent -= 1
            self.out.emit("end")
            return
        targets = [self._expr(t) for t in node.targets]
        value = self._expr(node.value)
        for t in targets:
            self.out.emit(f"{t} = {value}")

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        target = self._expr(node.target)
        value = self._expr(node.value) if node.value else "nil"
        self.out.emit(f"{target} = {value}")

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        target = self._expr(node.target)
        value = self._expr(node.value)
        op = self._binop(node.op)
        self.out.emit(f"{target} = {target} {op} {value}")

    def visit_Delete(self, node: ast.Delete) -> None:
        for t in node.targets:
            self.out.emit(f"{self._expr(t)} = nil")

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is None:
            self.out.emit("return")
        else:
            self.out.emit(f"return {self._expr(node.value)}")

    def visit_If(self, node: ast.If) -> None:
        # Conditions must route through _luthon_truthy: Lua treats 0, "" and
        # the None sentinel-table as truthy, Python does not.
        cond = self._expr(node.test)
        self.out.block(f"if _luthon_truthy({cond}) then")
        for s in node.body:
            self.visit(s)
        if node.orelse:
            # elif
            if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
                self.out.dedent()
                self.out.emit("elseif " + self._expr(node.orelse[0].test) + " then")
                self.out.indent += 1
                for s in node.orelse[0].body:
                    self.visit(s)
                # handle nested else of elif
                if node.orelse[0].orelse:
                    self.out.dedent()
                    self.out.block("else")
                    for s in node.orelse[0].orelse:
                        self.visit(s)
                    self.out.dedent()
                    self.out.emit("end")
                    return
                self.out.dedent()
                self.out.emit("end")
                return
            self.out.dedent()
            self.out.block("else")
            for s in node.orelse:
                self.visit(s)
        self.out.dedent()
        self.out.emit("end")

    def visit_While(self, node: ast.While) -> None:
        cond = self._expr(node.test)
        self.out.block(f"while _luthon_truthy({cond}) do")
        for s in node.body:
            self.visit(s)
        if node.orelse:
            # while-else: else runs if no break; approximate with flag
            pass
        self.out.dedent()
        self.out.emit("end")

    def visit_For(self, node: ast.For) -> None:
        target = self._expr(node.target)
        iterable = self._expr(node.iter)
        self.out.block(f"for _, {target} in ipairs({iterable}) do")
        for s in node.body:
            self.visit(s)
        self.out.emit("::__continue::")
        self.out.dedent()
        self.out.emit("end")
        if node.orelse:
            self.out.emit("-- for-else (approximated)")
            for s in node.orelse:
                self.visit(s)

    def visit_Break(self, node: ast.Break) -> None:
        self.out.emit("break")

    def visit_Continue(self, node: ast.Continue) -> None:
        self.out.emit("-- continue (not native in Lua; use goto)")
        self.out.emit("goto __continue")

    def _collect_locals(self, stmts):
        names = set()
        for s in stmts:
            if isinstance(s, ast.Assign):
                for t in s.targets:
                    if isinstance(t, ast.Name):
                        names.add(t.id)
                    elif isinstance(t, (ast.Tuple, ast.List)):
                        for e in t.elts:
                            if isinstance(e, ast.Name):
                                names.add(e.id)
            elif isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name):
                names.add(s.target.id)
            elif isinstance(s, ast.AugAssign) and isinstance(s.target, ast.Name):
                names.add(s.target.id)
            elif isinstance(s, ast.For) and isinstance(s.target, ast.Name):
                names.add(s.target.id)
                names |= self._collect_locals(s.body)
                names |= self._collect_locals(s.orelse)
            elif isinstance(s, ast.If):
                names |= self._collect_locals(s.body)
                names |= self._collect_locals(s.orelse)
            elif isinstance(s, ast.While):
                names |= self._collect_locals(s.body)
                names |= self._collect_locals(s.orelse)
            elif isinstance(s, ast.With):
                for item in s.items:
                    if item.optional_vars and isinstance(item.optional_vars, ast.Name):
                        names.add(item.optional_vars.id)
                names |= self._collect_locals(s.body)
            elif isinstance(s, ast.Try):
                names |= self._collect_locals(s.body)
                for h in s.handlers:
                    if h.name:
                        names.add(h.name)
                    names |= self._collect_locals(h.body)
                names |= self._collect_locals(s.orelse)
                names |= self._collect_locals(s.finalbody)
            # do not descend into nested functions/classes
        return names

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        posonly = [a.arg for a in getattr(node.args, "posonlyargs", [])]
        args = [a.arg for a in node.args.args]
        kwonly = [a.arg for a in node.args.kwonlyargs]
        params = posonly + args + kwonly
        if node.args.vararg:
            params.append("...")
        defaults = node.args.defaults + (node.args.kw_defaults or [])
        self.out.block(f"function {node.name}({', '.join(params)})")
        locals_ = self._collect_locals(node.body)
        locals_ -= set(params)
        if locals_:
            self.out.emit(f"local {', '.join(sorted(locals_))}")
        if node.args.vararg:
            self.out.emit(f"local {node.args.vararg.arg} = {{...}}")
        if node.args.kwarg:
            self.out.emit(f"local {node.args.kwarg.arg} = {{}}")
        # defaults
        if defaults:
            off = len(args) - len(defaults)
            for i, d in enumerate(defaults):
                idx = off + i
                self.out.emit(f"if {args[idx]} == nil then {args[idx]} = {self._expr(d)} end")
        for s in node.body:
            self.visit(s)
        self.out.dedent()
        self.out.emit("end")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)  # type: ignore

    def visit_Await(self, node: ast.Await) -> None:
        # await is a no-op in this transpiler
        pass

    def visit_Yield(self, node: ast.Yield) -> None:
        if node.value is None:
            self.out.emit("coroutine.yield()")
        else:
            self.out.emit(f"coroutine.yield({self._expr(node.value)})")

    def visit_YieldFrom(self, node: ast.YieldFrom) -> None:
        it = self._expr(node.value)
        self.out.block(f"for _, __y in ipairs({it}) do")
        self.out.emit("coroutine.yield(__y)")
        self.out.dedent()
        self.out.emit("end")

    def visit_Match(self, node: ast.Match) -> None:
        subj = self._expr(node.subject)
        first = True
        for case in node.cases:
            pat = case.pattern
            guard = f" and {self._expr(case.guard)}" if case.guard else ""
            if isinstance(pat, ast.MatchAs) and pat.name is None and pat.pattern is None:
                self.out.block("else")
            elif isinstance(pat, ast.MatchValue):
                kw = "if" if first else "elseif"
                self.out.block(f"{kw} {subj} == {self._expr(pat.value)}{guard} then")
            elif isinstance(pat, ast.MatchAs):
                name = pat.name or "_"
                kw = "if" if first else "elseif"
                self.out.block(f"{kw} true{guard} then")
                self.out.emit(f"local {name} = {subj}")
            elif isinstance(pat, ast.MatchOr):
                kw = "if" if first else "elseif"
                alts = " or ".join(f"{subj} == {self._expr(p.value)}" for p in pat.patterns if isinstance(p, ast.MatchValue))
                self.out.block(f"{kw} {alts}{guard} then")
            else:
                kw = "if" if first else "elseif"
                self.out.block(f"{kw} true{guard} then")
            for s in case.body:
                self.visit(s)
            self.out.dedent()
            first = False
        if first:
            pass
        self.out.emit("end")

    def visit_Lambda(self, node: ast.Lambda) -> None:
        # handled in _expr
        pass

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bases = [self._expr(b) for b in node.bases] if node.bases else []
        base = bases[0] if bases else "nil"
        self.out.block(f"local {node.name} = {{}}")
        self.out.emit(f"{node.name}.__index = {node.name}")
        self.out.emit(f"setmetatable({node.name}, {{__call = function(cls, ...) return cls.new(...) end}})")
        if bases:
            self.out.emit(f"setmetatable({node.name}, {{__index = {base}}})")
        self.out.block(f"function {node.name}.new(...)")
        self.out.emit("local self = setmetatable({}, " + node.name + ")")
        self.out.emit("if self.init then self:init(...) end")
        self.out.emit("return self")
        self.out.dedent()
        self.out.emit("end")
        for item in node.body:
            if isinstance(item, ast.FunctionDef):
                self.out.block(f"function {node.name}:{item.name}({', '.join(a.arg for a in item.args.args[1:])})")
                for s in item.body:
                    self.visit(s)
                self.out.dedent()
                self.out.emit("end")
            else:
                self.visit(item)
        self.out.dedent()

    def visit_Try(self, node: ast.Try) -> None:
        self.out.block("local __ok, __err = pcall(function()")
        for s in node.body:
            self.visit(s)
        self.out.dedent()
        self.out.emit("end)")
        self.out.emit("if not __ok then")
        self.out.indent += 1
        if node.handlers:
            for h in node.handlers:
                name = h.name if h.name else "_"
                if h.type:
                    self.out.emit(f"if tostring(__err):find('{h.type.id if isinstance(h.type, ast.Name) else ''}') then")
                    self.out.indent += 1
                self.out.emit(f"local {name} = __err")
                for s in h.body:
                    self.visit(s)
                if h.type:
                    self.out.indent -= 1
                    self.out.emit("end")
        else:
            self.out.emit("error(__err)")
        self.out.indent -= 1
        self.out.emit("end")
        if node.finalbody:
            for s in node.finalbody:
                self.visit(s)

    def visit_Raise(self, node: ast.Raise) -> None:
        if node.exc is None:
            self.out.emit("error()")
        else:
            self.out.emit(f"error({self._expr(node.exc)})")

    def visit_Assert(self, node: ast.Assert) -> None:
        cond = self._expr(node.test)
        msg = self._expr(node.msg) if node.msg else '"assertion failed"'
        self.out.emit(f"assert({cond}, {msg})")

    def visit_Import(self, node: ast.Import) -> None:
        for n in node.names:
            mod = n.name.replace(".", "_")
            alias = n.asname or mod
            self.out.emit(f"local {alias} = require('{n.name}')")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        for n in node.names:
            alias = n.asname or n.name
            self.out.emit(f"local {alias} = require('{mod}').{n.name}")

    def visit_Global(self, node: ast.Global) -> None:
        self.out.emit(f"-- global: {', '.join(node.names)}")

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.out.emit(f"-- nonlocal: {', '.join(node.names)}")

    def visit_Pass(self, node: ast.Pass) -> None:
        self.out.emit("-- pass")

    def visit_With(self, node: ast.With) -> None:
        for i, item in enumerate(node.items):
            ctx = self._expr(item.context_expr)
            alias = self._expr(item.optional_vars) if item.optional_vars else f"__ctx{i}"
            self.out.emit(f"local {alias} = {ctx}")
            self.out.emit(f"if {alias}.__enter__ then {alias}:__enter__() end")
        self.out.block("do")
        for s in node.body:
            self.visit(s)
        self.out.dedent()
        self.out.emit("end")
        for i, item in enumerate(node.items):
            alias = self._expr(item.optional_vars) if item.optional_vars else f"__ctx{i}"
            self.out.emit(f"if {alias}.__exit__ then {alias}:__exit__() end")

    # ---- expressions ----

    def _expr(self, node: Any) -> str:
        if node is None:
            return "nil"
        if isinstance(node, ast.Constant):
            v = node.value
            if v is None:
                # None is a first-class singleton: storable as a value and as
                # a dict key, identity-comparable, and truthy-safe in Lua.
                return "_G._luthon_none"
            if isinstance(v, bool):
                return "true" if v else "false"
            if isinstance(v, str):
                # f-string already parsed as JoinedStr, not Constant
                return repr(v)
            if isinstance(v, bytes):
                # Real bytes value via the bytes() constructor (the runtime
                # prelude's or the guarded standalone shim); the payload is
                # emitted byte-exactly.
                res = ['"']
                for byte in v:
                    if byte == 34:
                        res.append('\\"')
                    elif byte == 92:
                        res.append('\\\\')
                    elif 32 <= byte < 127:
                        res.append(chr(byte))
                    else:
                        res.append(f"\\{byte:03d}")
                res.append('"')
                return f'bytes({"".join(res)})'
            return repr(v)
        if isinstance(node, ast.JoinedStr):
            # f-string -> string concatenation
            parts = []
            for v in node.values:
                if isinstance(v, ast.Constant):
                    parts.append(repr(v.value))
                else:
                    parts.append(f"tostring({self._expr(v.value)})")
            return " .. ".join(parts) if parts else '""'
        if isinstance(node, ast.Yield):
            return "coroutine.yield(" + (self._expr(node.value) if node.value else "") + ")"
        if isinstance(node, ast.Await):
            return self._expr(node.value)
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.BoolOp):
            op = "and" if isinstance(node.op, ast.And) else "or"
            vals = [self._expr(v) for v in node.values]
            return f"({(' ' + op + ' ').join(vals)})"
        if isinstance(node, ast.BinOp):
            left = self._expr(node.left)
            right = self._expr(node.right)
            op = self._binop(node.op)
            return f"({left} {op} {right})"
        if isinstance(node, ast.UnaryOp):
            operand = self._expr(node.operand)
            if isinstance(node.op, ast.Not):
                return f"(not _luthon_truthy({operand}))"
            if isinstance(node.op, ast.USub):
                return f"(-{operand})"
            if isinstance(node.op, ast.UAdd):
                return f"(+{operand})"
            if isinstance(node.op, ast.Invert):
                return f"(bit.bnot({operand}))"
            return operand
        if isinstance(node, ast.Compare):
            left = self._expr(node.left)
            parts = []
            cur = left
            for op, comp in zip(node.ops, node.comparators):
                right = self._expr(comp)
                if isinstance(op, ast.Is):
                    # _luthon_cmp('is') unifies Lua nil (implicit returns) and
                    # the None sentinel; rawequal cannot.
                    parts.append(f"_luthon_cmp('is', {cur}, {right})")
                elif isinstance(op, ast.IsNot):
                    parts.append(f"_luthon_cmp('isnot', {cur}, {right})")
                elif isinstance(op, ast.In):
                    parts.append(f"_luthon_in({cur}, {right})")
                elif isinstance(op, ast.NotIn):
                    parts.append(f"_luthon_not_in({cur}, {right})")
                elif isinstance(op, ast.Eq):
                    # Route through _luthon_cmp so Lua nil (implicit returns)
                    # and the None sentinel compare equal.
                    parts.append(f"_luthon_cmp('==', {cur}, {right})")
                elif isinstance(op, ast.NotEq):
                    parts.append(f"_luthon_cmp('~=', {cur}, {right})")
                else:
                    parts.append(f"{cur} {self._cmpop(op)} {right}")
                cur = right
            return " and ".join(parts) if len(parts) > 1 else parts[0]
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                # "str".encode()/bytes.decode() on string constants: route
                # through the helpers (a ':method' call on a Lua string
                # literal is invalid).
                if isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str) and attr in ("encode", "decode"):
                    base = self._expr(node.func.value)
                    helper = "_luthon_str_encode" if attr == "encode" else "_luthon_str_decode"
                    return f"{helper}({base})"
                base = self._expr(node.func.value)
                args = [self._expr(a) for a in node.args]
                if node.keywords:
                    kw = ", ".join(f"{kw.arg} = {self._expr(kw.value)}" for kw in node.keywords if kw.arg)
                    if kw:
                        args.append("{" + kw + "}")
                modules = {"os", "math", "string", "table", "io", "debug", "bit", "coroutine", "utf8", "package", "luthon"}
                root = base.split(".")[0].split(":")[0]
                if root in modules:
                    return f"{base}.{attr}({', '.join(args)})"
                return f"{base}:{attr}({', '.join(args)})"
            func = self._expr(node.func)
            args = [self._expr(a) for a in node.args]
            if node.keywords:
                kw = ", ".join(f"{kw.arg} = {self._expr(kw.value)}" for kw in node.keywords if kw.arg)
                if kw:
                    args.append("{" + kw + "}")
            return f"{func}({', '.join(args)})"
        if isinstance(node, ast.Attribute):
            return f"{self._expr(node.value)}.{node.attr}"
        if isinstance(node, ast.Subscript):
            base = self._expr(node.value)
            sl = node.slice
            if isinstance(sl, ast.Slice):
                lower = self._expr(sl.lower) if sl.lower else "1"
                upper = self._expr(sl.upper) if sl.upper else f"#({base})"
                step = self._expr(sl.step) if sl.step else "1"
                return f"(function() local r={{}}; local i=0; for idx={lower},{upper},{step} do i=i+1; r[i]={base}[idx] end return r end)()"
            idx = self._expr(sl)
            return f"{base}[{idx}]"
        if isinstance(node, ast.List):
            items = [self._expr(e) for e in node.elts]
            return "{" + ", ".join(items) + "}"
        if isinstance(node, ast.Tuple):
            items = [self._expr(e) for e in node.elts]
            return "{" + ", ".join(items) + "}"
        if isinstance(node, ast.Set):
            items = [self._expr(e) for e in node.elts]
            # key-style set table with the set metatable (matches the
            # set() builtin: repr, iteration, len and type name).
            return "setmetatable({" + ", ".join(f"[{it}] = true" for it in items) + "}, _set_mt or {__set__ = true})"
        if isinstance(node, ast.Dict):
            pairs = []
            for k, v in zip(node.keys, node.values):
                if k is None:
                    # **unpack not supported; skip
                    continue
                pairs.append(f"[{self._expr(k)}] = {self._expr(v)}")
            return "{" + ", ".join(pairs) + "}"
        if isinstance(node, ast.ListComp):
            target = self._expr(node.elt)
            # build simple: { f(x) for x in iter if cond }
            gen = node.generators[0]
            it = self._expr(gen.iter)
            var = self._expr(gen.target)
            cond = " and ".join(self._expr(c) for c in gen.ifs) if gen.ifs else "true"
            return f"(function() local r={{}}; for _,{var} in ipairs({it}) do if {cond} then r[#r+1]={target} end end return r end)()"
        if isinstance(node, ast.DictComp):
            gen = node.generators[0]
            it = self._expr(gen.iter)
            var = self._expr(gen.target)
            key = self._expr(node.key)
            val = self._expr(node.value)
            cond = " and ".join(self._expr(c) for c in gen.ifs) if gen.ifs else "true"
            return f"(function() local r={{}}; for _,{var} in ipairs({it}) do if {cond} then r[{key}]={val} end end return r end)()"
        if isinstance(node, ast.SetComp):
            gen = node.generators[0]
            it = self._expr(gen.iter)
            var = self._expr(gen.target)
            elt = self._expr(node.elt)
            cond = " and ".join(self._expr(c) for c in gen.ifs) if gen.ifs else "true"
            return f"(function() local r={{}}; for _,{var} in ipairs({it}) do if {cond} then r[{elt}]=true end end return r end)()"
        if isinstance(node, ast.GeneratorExp):
            # treat as list comp (eager)
            return self._expr(ast.ListComp(node.elt, node.generators)) if False else self._expr_listcomp_like(node)
        if isinstance(node, ast.IfExp):
            return f"({self._expr(node.test)} and {self._expr(node.body)} or {self._expr(node.orelse)})"
        if isinstance(node, ast.Lambda):
            args = [a.arg for a in node.args.args]
            return f"function({', '.join(args)}) return {self._expr(node.body)} end"
        if isinstance(node, ast.Starred):
            return self._expr(node.value)
        raise TranspileError(f"Unsupported expression: {ast.dump(node)}")

    def _expr_listcomp_like(self, node) -> str:
        return self._expr(ast.ListComp(node.elt, node.generators))

    def _binop(self, op: ast.operator) -> str:
        mapping = {
            ast.Add: "+",
            ast.Sub: "-",
            ast.Mult: "*",
            ast.Div: "/",
            ast.FloorDiv: "//",
            ast.Mod: "%",
            ast.Pow: "^",
            ast.BitAnd: "bit.band",
            ast.BitOr: "bit.bor",
            ast.BitXor: "bit.bxor",
            ast.LShift: "<<",
            ast.RShift: ">>",
        }
        if type(op) in mapping:
            m = mapping[type(op)]
            return m
        raise TranspileError(f"Unsupported binop: {type(op).__name__}")

    def _cmpop(self, op: ast.cmpop) -> str:
        mapping = {
            ast.Eq: "==",
            ast.NotEq: "~=",
            ast.Lt: "<",
            ast.LtE: "<=",
            ast.Gt: ">",
            ast.GtE: ">=",
        }
        if type(op) in mapping:
            return mapping[type(op)]
        raise TranspileError(f"Unsupported cmpop: {type(op).__name__}")


def transpile(source: str) -> str:
    return Transpiler().transpile(source)


def transpile_ir(source: str, optimize: bool = False, sourcemap: bool = False, filename: str = "", package: str = "", dump_vectorization: bool = False):
    """Transpile via the IR pipeline (semantic -> IR -> Lua codegen)."""
    import ast
    from pathlib import Path
    from .semantic import analyze
    from .ir import IRLowerer
    from .codegen import generate, generate_with_sourcemap
    from .stdlib import build_stdlib_prelude, collect_optional_imports
    from .debug import start_diary, stop_diary, get_active_diary

    diary_created = False
    if get_active_diary() is None:
        mod_name = package or (Path(filename).stem if filename else "module")
        start_diary(mod_name, source_file=filename)
        diary_created = True

    tree = ast.parse(source)
    scope = analyze(tree)
    ir = IRLowerer(package=package)
    module = ir.lower_module(tree, scope)
    if optimize:
        from .cir import clear_vectorization_records
        if dump_vectorization:
            clear_vectorization_records()
        from .optimizer import optimize as opt_pass
        opt_pass(module, dump_vectorization=dump_vectorization)
    elif dump_vectorization:
        from .cir import clear_vectorization_records, optimize_cir
        clear_vectorization_records()
        optimize_cir(module, dump_vectorization=True)
    else:
        # Automatically run register allocation if a function's variable count threatens LuaJIT limits
        from .optimizer import allocate_registers_function
        for fn in module.functions:
            total_vars = len(getattr(fn, "locals", [])) + len(getattr(fn, "tmps", []))
            if total_vars > 80:
                allocate_registers_function(fn)
    has_module_entry = any(getattr(f, "is_entry_point", False) for f in module.functions)
    base_fn = "_luthon_module_entry" if has_module_entry else "main"
    entry_call = (
        f"local _entry_ok, _entry_err = xpcall({base_fn}, debug.traceback)\n"
        "if not _entry_ok then\n"
        "  if type(_entry_err) == 'table' and (_entry_err.__type == 'SystemExit' or (_entry_err.__class__ and _entry_err.__class__.__name__ == 'SystemExit')) then\n"
        "    local _code = _entry_err.code or (_entry_err.args and _entry_err.args[1]) or 0\n"
        "    if type(_code) == 'string' then io.stderr:write(_code .. '\\n'); os.exit(1) else os.exit(tonumber(_code) or 0) end\n"
        "  elseif tostring(_entry_err):find('SystemExit:%s*0') or tostring(_entry_err):find('SystemExit:%s*nil') then\n"
        "    os.exit(0)\n"
        "  elseif tostring(_entry_err):find('SystemExit:%s*(%d+)') then\n"
        "    local _c = tonumber(tostring(_entry_err):match('SystemExit:%s*(%d+)'))\n"
        "    os.exit(_c or 0)\n"
        "  else\n"
        "    error(_entry_err, 0)\n"
        "  end\n"
        "end"
    )
    module_export = "\nlocal _M = setmetatable({}, {\n  __index = function(t, k) return _G[k] end,\n  __newindex = function(t, k, v) _G[k] = v end,\n})\nreturn _M"
    file_prefix = ""
    from pathlib import Path
    try:
        import luthon
        luthon_root = str(Path(luthon.__file__).parent.parent)
        file_prefix += f'package.path = package.path .. ";{luthon_root}/?.lua;{luthon_root}/luthon/lua/?.lua;{luthon_root}/?/init.lua"\n'
        from .native.build_capi import get_native_library_path
        native_path = get_native_library_path()
        if native_path.exists():
            file_prefix += f'_G.__LUTHON_LIB__ = os.getenv("LUTHON_LIB") or "{native_path.resolve()}"\n'
    except Exception:
        pass
    if filename:
        import os
        abs_fn = os.path.abspath(filename)
        file_prefix += f'__file__ = __file__ or "{abs_fn}"\n'
    if package:
        file_prefix += f'__package__ = __package__ or "{package}"\n'
    # Lean prelude: embed the core runtime plus only the optional stdlib
    # chunks (socket, asyncio, ...) the program actually imports; the rest
    # load on demand via _luthon_import. The marker line lets tooling locate
    # the prelude/user-code boundary in the generated file.
    needed = collect_optional_imports(tree)
    prelude = build_stdlib_prelude(needed) + "\n-- __LUTHON_PRELUDE_END__\n"
    if sourcemap:
        lua, sm = generate_with_sourcemap(module, filename=filename)
        res_lua = prelude + file_prefix + lua + chr(10) + entry_call + chr(10) + module_export
        if diary_created:
            stop_diary(flush=True)
        return res_lua, sm
    res_lua = prelude + file_prefix + generate(module) + chr(10) + entry_call + chr(10) + module_export
    if diary_created:
        stop_diary(flush=True)
    return res_lua
