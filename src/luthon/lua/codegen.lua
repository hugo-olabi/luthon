--[[
  Luthon IR -> Lua codegen
  ======================
  Converts Luthon IR (produced by src/luthon/lua/ir.lua) to Lua source code.
]]

local M = {}

------------------------------------------------------------------------------
-- Operator mappings (IR op -> Lua op string)
------------------------------------------------------------------------------

local _OP_MAP = {
  ["add"] = "+", ["sub"] = "-", ["mul"] = "*", ["div"] = "/",
  ["mod"] = "%", ["pow"] = "^",
  ["concat"] = "..",
  ["lt"] = "<", ["le"] = "<=", ["gt"] = ">", ["ge"] = ">=",
  ["eq"] = "==", ["ne"] = "~=",
  ["Lt"] = "<", ["LtE"] = "<=", ["Gt"] = ">", ["GtE"] = ">=",
  ["Eq"] = "==", ["NotEq"] = "~=",
}

local _CMP_MAP = {
  ["eq"] = "==", ["ne"] = "~=", ["lt"] = "<", ["le"] = "<=",
  ["gt"] = ">", ["ge"] = ">=",
  ["Lt"] = "<", ["LtE"] = "<=", ["Gt"] = ">", ["GtE"] = ">=",
  ["Eq"] = "==", ["Neq"] = "~=",
  ["Is"] = "is", ["IsNot"] = "isnot",
  ["is"] = "is", ["isnot"] = "isnot",
  ["in"] = "_luthon_in", ["notin"] = "_luthon_not_in",
  ["In"] = "_luthon_in", ["NotIn"] = "_luthon_not_in",
}

------------------------------------------------------------------------------
-- Code generator
------------------------------------------------------------------------------

local function _lua_op(op)
  return _OP_MAP[op:lower()] or op
end

-- Emit a Lua numeric literal that round-trips to the exact same double.
-- tostring() uses "%.14g", which truncates values needing more digits
-- (1/3 -> 0.33333333333333), so use a shortest round-tripping decimal.
local function _lua_num_literal(v)
  if v ~= v then return "(0/0)" end
  if v == math.huge then return "(1/0)" end
  if v == -math.huge then return "(-1/0)" end
  if v == math.floor(v) and math.abs(v) < 1e16 then
    return string.format("%.0f", v)
  end
  for p = 15, 17 do
    local s = string.format("%." .. p .. "g", v)
    if tonumber(s) == v then return s end
  end
  return string.format("%.17g", v)
end

-- Decode a quoted Python source string (with escape sequences) into raw bytes.
local function _decode_py_string(qs)
  local body = qs
  if #body >= 2 then
    local q = body:sub(1, 1)
    if (q == '"' or q == "'") and body:sub(-1) == q then body = body:sub(2, -2) end
  end
  local out = {}
  local i = 1
  while i <= #body do
    local c = body:sub(i, i)
    if c == "\\" and i < #body then
      local n = body:sub(i+1, i+1)
      if n == "n" then out[#out+1] = "\10"; i = i + 2
      elseif n == "t" then out[#out+1] = "\9"; i = i + 2
      elseif n == "r" then out[#out+1] = "\13"; i = i + 2
      elseif n == "a" then out[#out+1] = "\7"; i = i + 2
      elseif n == "b" then out[#out+1] = "\8"; i = i + 2
      elseif n == "f" then out[#out+1] = "\12"; i = i + 2
      elseif n == "v" then out[#out+1] = "\11"; i = i + 2
      elseif n == "0" then out[#out+1] = "\0"; i = i + 2
      elseif n == "x" then
        local hex = body:sub(i+2, i+3)
        local val = tonumber(hex, 16)
        if val then out[#out+1] = string.char(val); i = i + 4 else out[#out+1] = "x"; i = i + 2 end
      elseif n:match("%d") then
        local digits = body:match("^%d%d?%d?", i+1)
        out[#out+1] = string.char(tonumber(digits))
        i = i + 1 + #digits
      else
        out[#out+1] = n; i = i + 2
      end
    else
      out[#out+1] = c; i = i + 1
    end
  end
  return table.concat(out)
end

-- Escape a raw byte string into a byte-exact Lua double-quoted literal.
local function _lua_str_literal(s)
  local out = {'"'}
  for i = 1, #s do
    local b = string.byte(s, i)
    local c = string.sub(s, i, i)
    if c == '"' then
      out[#out+1] = '\\"'
    elseif c == '\\' then
      out[#out+1] = '\\\\'
    elseif b == 10 then
      out[#out+1] = '\\n'
    elseif b == 13 then
      out[#out+1] = '\\r'
    elseif b == 9 then
      out[#out+1] = '\\t'
    elseif b >= 32 and b < 127 then
      out[#out+1] = c
    else
      out[#out+1] = string.format("\\%03d", b)
    end
  end
  out[#out+1] = '"'
  return table.concat(out)
end

local function _escape_for_quotes(s, q)
  return (s:gsub("(\\*)(" .. q .. ")", function(slashes, quote)
    if #slashes % 2 == 0 then
      return slashes .. "\\" .. quote
    else
      return slashes .. quote
    end
  end))
end

local function _emit(ins)
  local o = ins.op
  local args = ins.args or {}

  if o == "CONST" then
    local v = args[1]
    local is_raw = args[2] == true
    if v == true then
      return ins.result .. " = true"
    end
    if v == false then
      return ins.result .. " = false"
    end
    if v == nil then
      if args[3] == true then
        -- Distinguishable None marker from the Lua-side lowerer.
        return ins.result .. " = _G._luthon_none"
      end
      return ins.result .. " = nil"
    end
    if type(v) == "string" then
      if (v:sub(1,3) == '"""' and v:sub(-3,-1) == '"""') or (v:sub(1,3) == "'''" and v:sub(-3,-1) == "'''") then
        local q = v:sub(1, 1)
        local unquoted = v:sub(4, -4)
        if is_raw then
          unquoted = unquoted:gsub("\\", "\\\\")
        end
        unquoted = unquoted:gsub("\r\n", "\\n"):gsub("\n", "\\n"):gsub("\r", "\\r")
        local escaped = _escape_for_quotes(unquoted, q)
        return ins.result .. " = " .. q .. escaped .. q
      elseif (v:sub(1,1) == '"' and v:sub(-1,-1) == '"') or (v:sub(1,1) == "'" and v:sub(-1,-1) == "'") then
        local q = v:sub(1, 1)
        local unquoted = v:sub(2, -2)
        if is_raw then
          unquoted = unquoted:gsub("\\", "\\\\")
        end
        unquoted = unquoted:gsub("\r\n", "\\n"):gsub("\n", "\\n"):gsub("\r", "\\r")
        local escaped = _escape_for_quotes(unquoted, q)
        return ins.result .. " = " .. q .. escaped .. q
      end
      local escaped = v:gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("\n", "\\n"):gsub("\r", "\\r"):gsub("\t", "\\t")
      return ins.result .. " = \"" .. escaped .. "\""
    end
    if type(v) == "number" then
      return ins.result .. " = " .. _lua_num_literal(v)
    end
    return ins.result .. " = " .. tostring(v)
  elseif o == "LOAD" then
    return ins.result .. " = " .. args[1]
  elseif o == "STORE" then
    return args[1] .. " = " .. args[2]
  elseif o == "GET_ATTR" then
    return ins.result .. " = " .. args[1] .. "." .. args[2]
  elseif o == "SET_ATTR" then
    return args[1] .. "." .. args[2] .. " = " .. args[3]
  elseif o == "GET_ITEM" then
    return ins.result .. " = " .. args[1] .. "[" .. args[2] .. "]"
  elseif o == "SET_ITEM" then
    return args[1] .. "[" .. args[2] .. "] = " .. args[3]
  elseif o == "BINOP_DIRECT" then
    local l = args[2] or "nil"
    local r = args[3] or "nil"
    local mapped = _lua_op(args[1] or "+")
    return ins.result .. " = (" .. l .. " " .. mapped .. " " .. r .. ")"
  elseif o == "BINOP" then
    local l = args[2] or "nil"
    local r = args[3] or "nil"
    local raw_op = args[1] or ""
    local op_name = raw_op:lower()
    local is_typed_num = raw_op:find("^int%.__typed_") or raw_op:find("^float%.__typed_")
    local is_typed_str = raw_op:find("^str%.__typed_")
    if is_typed_num and (op_name == "int.__typed_add__" or op_name == "float.__typed_add__" or op_name == "add" or op_name == "+") then
      return ins.result .. " = (" .. l .. " + " .. r .. ")"
    elseif is_typed_num and (op_name == "int.__typed_sub__" or op_name == "float.__typed_sub__" or op_name == "sub" or op_name == "-") then
      return ins.result .. " = (" .. l .. " - " .. r .. ")"
    elseif is_typed_num and (op_name == "int.__typed_mul__" or op_name == "float.__typed_mul__" or op_name == "mul" or op_name == "*") then
      return ins.result .. " = (" .. l .. " * " .. r .. ")"
    elseif is_typed_num and (op_name == "int.__typed_mod__" or op_name == "float.__typed_mod__" or op_name == "mod" or op_name == "%") then
      return ins.result .. " = (" .. l .. " % " .. r .. ")"
    elseif is_typed_str and (op_name == "str.__typed_add__" or op_name == "add" or op_name == "+" or op_name == "concat") then
      return ins.result .. " = (" .. l .. " .. " .. r .. ")"
    elseif op_name == "concat" then
      return ins.result .. " = (" .. l .. " .. " .. r .. ")"
    elseif op_name == "floordiv" then
      return ins.result .. " = math.floor(" .. l .. " / " .. r .. ")"
    elseif op_name == "band" then
      return ins.result .. " = bit.band(" .. l .. ", " .. r .. ")"
    elseif op_name == "bor" then
      return ins.result .. " = bit.bor(" .. l .. ", " .. r .. ")"
    elseif op_name == "bxor" then
      return ins.result .. " = bit.bxor(" .. l .. ", " .. r .. ")"
    elseif op_name == "<<" or op_name == "lshift" then
      return ins.result .. " = bit.lshift(" .. l .. ", " .. r .. ")"
    elseif op_name == ">>" or op_name == "rshift" then
      return ins.result .. " = bit.rshift(" .. l .. ", " .. r .. ")"
    elseif op_name == "matmul" or op_name == "@" then
      return ins.result .. " = " .. l .. ":matmul(" .. r .. ")"
    elseif op_name == "add" or op_name == "+" then
      return ins.result .. " = _luthon_add(" .. l .. ", " .. r .. ")"
    end
    local mapped = _lua_op(raw_op)
    return ins.result .. " = " .. l .. " " .. mapped .. " " .. r
  elseif o == "UNOP" then
    local op = (args[1] or ""):lower()
    if op == "neg" or op == "usub" or op == "-" then
      return ins.result .. " = -" .. args[2]
    elseif op == "pos" or op == "uadd" or op == "+" then
      return ins.result .. " = +" .. args[2]
    elseif op == "not" then
      return ins.result .. " = (not _luthon_truthy(" .. args[2] .. "))"
    elseif op == "inv" or op == "invert" or op == "~" then
      return ins.result .. " = bit.bnot(" .. args[2] .. ")"
    end
    return ins.result .. " = " .. (args[2] or args[1])
  elseif o == "RETURN" then
    if args[1] then
      return "do return " .. args[1] .. " end"
    end
    return "do return end"
  elseif o == "TRY_RETURN" then
    local ret_val = args[1] or "nil"
    return "_luthon_ret_val = " .. ret_val .. "; _luthon_has_ret = true; do return end"
  elseif o == "TRY_BREAK" then
    return "_luthon_has_break = true; do return end"
  elseif o == "TRY_CONTINUE" then
    return "_luthon_has_continue = true; do return end"
  elseif o == "TRY_UNWIND" then
    local depth = (args and args[1]) and tonumber(args[1]) or 0
    local break_lbl = (args and args[2] and args[2] ~= "") and args[2] or nil
    local cont_lbl = (args and args[3] and args[3] ~= "") and args[3] or nil
    local lines = {}
    if depth > 0 then
      table.insert(lines, "if _luthon_has_ret or _luthon_has_break or _luthon_has_continue then do return end end")
    else
      table.insert(lines, "if _luthon_has_ret then local _r = _luthon_ret_val; _luthon_ret_val = nil; _luthon_has_ret = false; return _r end")
      if break_lbl then
        table.insert(lines, "if _luthon_has_break then _luthon_has_break = false; goto " .. break_lbl .. " end")
      end
      if cont_lbl then
        table.insert(lines, "if _luthon_has_continue then _luthon_has_continue = false; goto " .. cont_lbl .. " end")
      end
    end
    return table.concat(lines, "\n")
  elseif o == "JUMP" then
    return "goto " .. args[1]
  elseif o == "BRANCH" then
    if #args >= 4 and args[4] == "bool" then
      return "if " .. args[1] .. " then goto " .. args[2] .. " else goto " .. args[3] .. " end"
    elseif #args >= 4 and (args[4] == "list" or args[4] == "str") then
      return "if (#" .. args[1] .. " > 0) then goto " .. args[2] .. " else goto " .. args[3] .. " end"
    end
    return "if _luthon_truthy(" .. args[1] .. ") then goto " .. args[2] .. " else goto " .. args[3] .. " end"
  elseif o == "BRANCH_NONE" then
    -- nil is the sole iterator-exhaustion marker; the None sentinel is a
    -- legitimate element and must not terminate a loop.
    return "if " .. args[1] .. " == nil then goto " .. args[2] .. " end"
  elseif o == "BRANCH_TRUE" then
    if #args >= 3 and args[3] == "bool" then
      return "if " .. args[1] .. " then goto " .. args[2] .. " end"
    elseif #args >= 3 and (args[3] == "list" or args[3] == "str") then
      return "if (#" .. args[1] .. " > 0) then goto " .. args[2] .. " end"
    end
    return "if _luthon_truthy(" .. args[1] .. ") then goto " .. args[2] .. " end"
  elseif o == "BRANCH_FALSE" then
    if #args >= 3 and args[3] == "bool" then
      return "if not " .. args[1] .. " then goto " .. args[2] .. " end"
    elseif #args >= 3 and (args[3] == "list" or args[3] == "str") then
      return "if (#" .. args[1] .. " == 0) then goto " .. args[2] .. " end"
    end
    return "if not _luthon_truthy(" .. args[1] .. ") then goto " .. args[2] .. " end"
  elseif o == "IN_UNROLL" or o == "NOT_IN_UNROLL" then
    local lhs = args[1]
    local eqs = {}
    for i = 2, #args do
      local v = args[i]
      local rep
      if v == true then rep = "true"
      elseif v == false then rep = "false"
      elseif v == nil then rep = "nil"
      elseif type(v) == "string" then rep = string.format("%q", v)
      elseif type(v) == "number" then rep = _lua_num_literal(v)
      else rep = tostring(v) end
      table.insert(eqs, "(" .. lhs .. " == " .. rep .. ")")
    end
    local joined = table.concat(eqs, " or ")
    if o == "IN_UNROLL" then
      return ins.result .. " = (" .. joined .. ")"
    else
      return ins.result .. " = not (" .. joined .. ")"
    end
  elseif o == "CMP_DIRECT" then
    local cmp_op = args[1] or ""
    local mapped_op = cmp_op:gsub("eq","=="):gsub("ne","~="):gsub("lt","<"):gsub("le","<="):gsub("gt",">"):gsub("ge",">=")
    return ins.result .. " = (" .. args[2] .. " " .. mapped_op .. " " .. args[3] .. ")"
  elseif o == "BYTE_CMP" then
    local cmp_op = args[1] or ""
    local mapped_op = cmp_op:gsub("eq","=="):gsub("ne","~="):gsub("lt","<"):gsub("le","<="):gsub("gt",">"):gsub("ge",">=")
    local s = args[2]
    local lower = args[3]
    local ord_c = args[4]
    local l_expr
    if lower == "nil" or lower == nil then
      l_expr = "1"
    else
      local num = tonumber(lower)
      if num ~= nil then
        l_expr = tostring(num + 1)
      else
        l_expr = "(" .. tostring(lower) .. " + 1)"
      end
    end
    return ins.result .. " = (_luthon_byte_at(" .. tostring(s) .. ", " .. l_expr .. ") " .. mapped_op .. " " .. tostring(ord_c) .. ")"
  elseif o == "BYTE_SUBSCR" then
    local tbl = args[1]
    local s = args[2]
    local lower = args[3]
    local l_expr
    if lower == "nil" or lower == nil then
      l_expr = "1"
    else
      local num = tonumber(lower)
      if num ~= nil then
        l_expr = tostring(num + 1)
      else
        l_expr = "(" .. tostring(lower) .. " + 1)"
      end
    end
    return ins.result .. " = _" .. tostring(tbl) .. "_bytes[(_luthon_byte_at(" .. tostring(s) .. ", " .. l_expr .. ") or 0)]"
  elseif o == "IS_INSTANCE" then
    local val = tostring(args[1])
    local cls = tostring(args[2]):lower()
    if cls == "int" or cls == "integer" then
      return ins.result .. " = (type(" .. val .. ") == 'number' or type(" .. val .. ") == 'boolean')"
    elseif cls == "float" then
      return ins.result .. " = (type(" .. val .. ") == 'number')"
    elseif cls == "str" or cls == "string" then
      return ins.result .. " = (type(" .. val .. ") == 'string')"
    elseif cls == "bytes" then
      return ins.result .. " = (type(" .. val .. ") == 'table' and (getmetatable(" .. val .. ") == _bytes_mt or getmetatable(" .. val .. ") == _G._bytes_mt or (getmetatable(" .. val .. ") and getmetatable(" .. val .. ").__bytes__)))"
    elseif cls == "bool" or cls == "boolean" then
      return ins.result .. " = (type(" .. val .. ") == 'boolean')"
    elseif cls == "list" then
      return ins.result .. " = (type(" .. val .. ") == 'table' and (getmetatable(" .. val .. ") == _list_mt or getmetatable(" .. val .. ") == _G._list_mt or (getmetatable(" .. val .. ") and getmetatable(" .. val .. ").__list__)))"
    elseif cls == "dict" then
      return ins.result .. " = (type(" .. val .. ") == 'table' and (getmetatable(" .. val .. ") == _dict_mt or getmetatable(" .. val .. ") == _G._dict_mt or (getmetatable(" .. val .. ") and getmetatable(" .. val .. ").__dict__)))"
    elseif cls == "tuple" then
      return ins.result .. " = (type(" .. val .. ") == 'table' and (getmetatable(" .. val .. ") == _tuple_mt or getmetatable(" .. val .. ") == _G._tuple_mt or (getmetatable(" .. val .. ") and getmetatable(" .. val .. ").__tuple__)))"
    else
      return ins.result .. " = isinstance(" .. val .. ", " .. cls .. ")"
    end
  elseif o == "POPULATE_BYTE_DISPATCH" then
    local tbl = tostring(args[1])
    -- Keys may be 1-char strings or bytes values (normalized to "\1b" .. c
    -- by the dict key path).
    return "for _k, _v in pairs(" .. tbl .. " or {}) do "
      .. "local _kb = nil; "
      .. "if type(_k) == 'string' and #_k == 1 then _kb = _k end; "
      .. "if type(_k) == 'string' and #_k == 2 and string.byte(_k, 1) == 1 and string.byte(_k, 2) == 98 then _kb = string.char(string.byte(_k, 2)) end; "
      .. "if _kb then _" .. tbl .. "_bytes[string.byte(_kb)] = _v end end; _G._" .. tbl .. "_bytes = _" .. tbl .. "_bytes"
  elseif o == "CMP" then
    local c = _CMP_MAP[args[1]] or args[1]
    if c == "_luthon_in" or c == "_luthon_not_in" then
      return ins.result .. " = " .. c .. "(" .. args[2] .. ", " .. args[3] .. ")"
    end
    return ins.result .. " = _luthon_cmp('" .. c .. "', " .. args[2] .. ", " .. args[3] .. ")"
  elseif o == "CALL" then
    local lua_args = {}
    for i = 2, #args do
      table.insert(lua_args, tostring(args[i]))
    end
    if ins.result then
      return ins.result .. " = " .. args[1] .. "(" .. table.concat(lua_args, ", ") .. ")"
    end
    return args[1] .. "(" .. table.concat(lua_args, ", ") .. ")"
  elseif o == "TRY_BEGIN_HOISTED" then
    local fn_name = tostring(args[1])
    local inputs = type(args[2]) == "table" and args[2] or {}
    local outputs = type(args[3]) == "table" and args[3] or {}
    local inputs_str = table.concat(inputs, ", ")
    local call_arg = inputs_str ~= "" and (", " .. inputs_str) or ""
    if #outputs > 0 then
      local status_vars = {}
      for i = 1, #outputs do table.insert(status_vars, "_r" .. i) end
      local status_str = table.concat(status_vars, ", ")
      local out_str = table.concat(outputs, ", ")
      return "do\nlocal ok, err\nlocal _status, " .. status_str .. " = pcall(" .. fn_name .. call_arg .. ")\nif _status then\n    ok = true\n    " .. out_str .. " = " .. status_str .. "\nelse\n    ok = false\n    err = _r1\nend"
    else
      return "do\nlocal ok, err = pcall(" .. fn_name .. call_arg .. ")"
    end
  elseif o == "END_TRY_HOISTED" then
    return "if not ok then\n    local _exc = type(err) == \"string\" and (err:match(\"^.-:%d+: (.*)$\") or err) or err\n    local _exc_matched = false"
  elseif o == "TRY_BEGIN" or o == "WITH_BEGIN" then
    local scoped = {}
    for _, a in ipairs(args or {}) do table.insert(scoped, tostring(a)) end
    if #scoped > 0 then
      if #scoped > 180 then
        local capped = {}
        for i = 1, 180 do table.insert(capped, scoped[i]) end
        scoped = capped
      end
      return "do\nlocal ok, err = pcall(function()\n  local " .. table.concat(scoped, ", ")
    end
    return "do\nlocal ok, err = pcall(function()"
  elseif o == "WITH_END" then
    local mgr = args[1]
    return "end)\nif not ok then\n  local _suppressed = _luthon_with_exit(" .. mgr .. ", err)\n  if not _suppressed then error(err, 0) end\nelse\n  _luthon_with_exit(" .. mgr .. ", nil)\nend\nend"
  elseif o == "END_TRY" then
    return "end)\nif not ok then\n    local _exc = type(err) == \"string\" and (err:match(\"^.-:%d+: (.*)$\") or err) or err\n    local _exc_matched = false"
  elseif o == "CATCH_BEGIN" then
    if #args > 0 and args[1] and args[1] ~= "" then
      return "    if not _exc_matched and _luthon_exc_match(_exc, " .. args[1] .. ") then\n        _exc_matched = true"
    end
    return "    if not _exc_matched then\n        _exc_matched = true"
  elseif o == "END_CATCH" then
    return "    end"
  elseif o == "END_ALL_CATCH" then
    return "    if not _exc_matched then error(err, 0) end"
  elseif o == "TRY_ELSE" then
    return "else\n    if not _luthon_has_ret then"
  elseif o == "END_TRY_ELSE" then
    return "    end"
  elseif o == "TRY_CLOSE" then
    return "end\nend"
  elseif o == "FINALLY_BEGIN" then
    return "end)"
  elseif o == "FINALLY_END" then
    return "if not ok then error(err, 0) end\nend"
  elseif o == "DO" then
    return "do"
  elseif o == "END" then
    return "end"
  elseif o == "CELL_GET" then
    return ins.result .. " = " .. args[1] .. ".value"
  elseif o == "CELL_SET" then
    return args[1] .. ".value = " .. args[2]
  elseif o == "MAKE_CELL" then
    return ins.result .. " = {value = " .. args[1] .. "}"
  elseif o == "MAKE_FUNCTION" then
    return ins.result .. " = " .. args[1]
  elseif o == "MAKE_LIST" then
    if #args > 0 then
      -- Normalize nil elements (e.g. implicit-return call results) to the
      -- None sentinel so Lua table holes cannot truncate lists.
      local elems = {}
      for i, a in ipairs(args) do elems[i] = "(" .. a .. " == nil and _G._luthon_none or " .. a .. ")" end
      return ins.result .. " = setmetatable({" .. table.concat(elems, ", ") .. "}, _list_mt)"
    end
    return ins.result .. " = setmetatable({}, _list_mt)"
  elseif o == "MAKE_TUPLE" then
    if #args > 0 then
      local elems = {}
      for i, a in ipairs(args) do elems[i] = "(" .. a .. " == nil and _G._luthon_none or " .. a .. ")" end
      return ins.result .. " = setmetatable({" .. table.concat(elems, ", ") .. "}, _tuple_mt)"
    end
    return ins.result .. " = setmetatable({}, _tuple_mt)"
  elseif o == "MAKE_2TUPLE" then
    local a, b = args[1], args[2]
    return "_luthon_ret2[1] = " .. a .. "; _luthon_ret2[2] = " .. b .. "; " .. ins.result .. " = _luthon_ret2"
  elseif o == "MAKE_DICT" then
    local lines = {ins.result .. " = setmetatable({}, _dict_mt)"}
    for _, it in ipairs(args) do
      local k, v = it[1], it[2]
      if k then
        table.insert(lines, ins.result .. "[" .. k .. "] = " .. v)
      end
    end
    return table.concat(lines, "\n")
  elseif o == "IMPORT" then
    if #args > 2 and args[3] and args[3] ~= "" then
      return args[1] .. " = _luthon_import(\"" .. args[2] .. "\", \"" .. args[3] .. "\")"
    end
    return args[1] .. " = _luthon_import(\"" .. args[2] .. "\")"
  elseif o == "IMPORT_FROM" then
    return args[1] .. " = _luthon_import_from(\"" .. args[2] .. "\", \"" .. args[3] .. "\")"
  elseif o == "MAKE_CLASS" then
    return ins.result .. " = " .. args[1]
  elseif o == "MAKE_SET" then
    return ins.result .. " = setmetatable({}, _set_mt)"
  elseif o == "MAKE_BYTES" then
    return ins.result .. " = setmetatable({" .. _lua_str_literal(_decode_py_string(args[1])) .. "}, _bytes_mt)"
  elseif o == "MAKE_TABLE" then
    return ins.result .. " = {}"
  elseif o == "DEFAULT_ARG" then
    return "if " .. args[1] .. " == nil then " .. args[1] .. " = " .. args[2] .. " end"
  elseif o == "SUBSCR" then
    return ins.result .. " = __luthon_get(" .. args[1] .. ", " .. args[2] .. ")"
  elseif o == "SUBSCR_DIRECT" then
    local t = args[1]
    local idx = args[2]
    return ins.result .. " = _luthon_subscr_fast(" .. t .. ", " .. idx .. ")"
  elseif o == "SUBSCR_FAST_INDEX" or o == "SUBSCR_FAST_VAR_INDEX" then
    local t = args[1]
    local idx = tonumber(args[2])
    if idx then
      return ins.result .. " = " .. t .. "[" .. tostring(idx + 1) .. "]"
    else
      return ins.result .. " = " .. t .. "[" .. args[2] .. " + 1]"
    end
  elseif o == "PATH_EXISTS" then
    return ins.result .. " = _luthon_fast_path_exists(" .. args[1] .. ")"
  elseif o == "PATH_ISDIR" then
    return ins.result .. " = _luthon_fast_path_isdir(" .. args[1] .. ")"
  elseif o == "PATH_BASENAME" then
    return ins.result .. " = _luthon_fast_path_basename(" .. args[1] .. ")"
  elseif o == "PATH_DIRNAME" then
    return ins.result .. " = _luthon_fast_path_dirname(" .. args[1] .. ")"
  elseif o == "PATH_GETSIZE" then
    return ins.result .. " = _luthon_fast_path_getsize(" .. args[1] .. ")"
  elseif o == "PATH_JOIN" then
    if #args == 2 then
      return ins.result .. " = _luthon_fast_path_join2(" .. args[1] .. ", " .. args[2] .. ")"
    else
      local arg_strs = {}
      for i = 1, #args do table.insert(arg_strs, tostring(args[i])) end
      return ins.result .. " = os.path.join(" .. table.concat(arg_strs, ", ") .. ")"
    end
  elseif o == "STORE_SUBSCR" then
    return "__luthon_set(" .. args[1] .. ", " .. args[2] .. ", " .. args[3] .. ")"
  elseif o == "STORE_SUBSCR_DIRECT" then
    local t = args[1]
    local idx = args[2]
    local val = args[3]
    return "if rawget(" .. t .. ", '_buf') or rawget(" .. t .. ", '_py') then " .. t .. "[" .. idx .. "] = " .. val .. " else " .. t .. "[" .. idx .. " + 1] = " .. val .. " end"
  elseif o == "STORE_SUBSCR_FAST_LIST" then
    local t = args[1]
    local idx = tonumber(args[2])
    local val = args[3]
    if idx then
      return t .. "[" .. tostring(idx + 1) .. "] = " .. val
    else
      return t .. "[" .. args[2] .. " + 1] = " .. val
    end
  elseif o == "SET_ADD" then
    -- Sets are key-style tables (member -> true), matching the set() builtin.
    return args[1] .. "[(" .. args[2] .. " == nil and _G._luthon_none or " .. args[2] .. ")] = true"
  elseif o == "DICT_SET" then
    -- Normalize nil keys/values to the None sentinel.
    local k = args[2]
    if args[4] ~= "raw_key" then k = "(" .. args[2] .. " == nil and _G._luthon_none or " .. args[2] .. ")" end
    local v = "(" .. args[3] .. " == nil and _G._luthon_none or " .. args[3] .. ")"
    return args[1] .. "[" .. k .. "] = " .. v
  elseif o == "LIST_APPEND" then
    return args[1] .. "[#" .. args[1] .. "+1] = (" .. args[2] .. " == nil and _G._luthon_none or " .. args[2] .. ")"
  elseif o == "LIST_EXTEND" then
    local obj, seq = args[1], args[2]
    return "for _i = 1, #" .. seq .. " do " .. obj .. "[#" .. obj .. " + 1] = " .. seq .. "[_i] end"
  elseif o == "SUBSCR_FAST_KEY" then
    return ins.result .. " = " .. args[1] .. "[" .. args[2] .. "]"
  elseif o == "STR_FIND" then
    if #args == 2 then
      local s, sub = args[1], args[2]
      return ins.result .. " = ((string.find(" .. s .. ", " .. sub .. ", 1, true) or 0) - 1)"
    elseif #args == 3 then
      local s, sub, f = args[1], args[2], args[3]
      local init = "((" .. f .. " < 0 and (#" .. s .. " + " .. f .. " + 1) or (" .. f .. " + 1)))"
      return ins.result .. " = ((string.find(" .. s .. ", " .. sub .. ", " .. init .. ", true) or 0) - 1)"
    end
    return ins.result .. " = _luthon_fast_str_find(" .. table.concat(args, ", ") .. ")"
  elseif o == "STR_INDEX" then
    if #args == 2 then
      local s, sub = args[1], args[2]
      return ins.result .. " = ((string.find(" .. s .. ", " .. sub .. ", 1, true) or error(\"ValueError: substring not found\", 0)) - 1)"
    elseif #args == 3 then
      local s, sub, f = args[1], args[2], args[3]
      local init = "((" .. f .. " < 0 and (#" .. s .. " + " .. f .. " + 1) or (" .. f .. " + 1)))"
      return ins.result .. " = ((string.find(" .. s .. ", " .. sub .. ", " .. init .. ", true) or error(\"ValueError: substring not found\", 0)) - 1)"
    end
    return ins.result .. " = _luthon_fast_str_index(" .. table.concat(args, ", ") .. ")"
  elseif o == "SLICE_STR" then
    local s, l, u = args[1], args[2], args[3]
    local l_expr = (l == "nil" or l == nil) and "1" or ("(" .. l .. " + 1)")
    local u_expr = (u == "nil" or u == nil) and "" or (", " .. u)
    return ins.result .. " = string.sub(" .. s .. ", " .. l_expr .. u_expr .. ")"
  elseif o == "STR_JOIN" then
    local sep = tostring(args[1])
    local seq = tostring(args[2])
    -- Only reached when the separator is a proven string constant;
    -- bytes separators stay on _luthon_fast_join.
    return ins.result .. " = table.concat(" .. seq .. ", " .. sep .. ")"
  elseif o == "NEXT" then
    return ins.result .. " = " .. args[1] .. "()"
  elseif o == "SELECT" then
    return ins.result .. " = (" .. args[1] .. " and " .. args[2] .. " or " .. args[3] .. ")"
  elseif o == "NOP" then
    return "-- " .. ins.op
  else
    return "-- " .. (ins.op or "?")
  end
end

------------------------------------------------------------------------------
-- Module codegen
------------------------------------------------------------------------------

function M.generate(module, skip_prelude, sourcemap)
  local out = {
    "local _bit_band, _bit_bor, _bit_bxor, _bit_lshift, _bit_rshift = bit.band, bit.bor, bit.bxor, bit.lshift, bit.rshift",
    "local _math_floor, _math_abs, _math_min, _math_max = math.floor, math.abs, math.min, math.max",
    "local _table_insert, _table_concat, _string_sub = table.insert, table.concat, string.sub",
  }
  if not skip_prelude then
    table.insert(out, 1, M.prelude())
  end

  local dispatch_byte_tables = module.dispatch_byte_tables or {}
  for _, tbl in ipairs(dispatch_byte_tables) do
    table.insert(out, "local _" .. tbl .. "_bytes = {}")
  end
  local dispatch_2tuple_fns = module.dispatch_2tuple_fns or {}
  if #dispatch_2tuple_fns > 0 then
    table.insert(out, "local _luthon_ret2 = {nil, nil}")
  end

  -- Collect function names for upvalue propagation
  local fnames = {}
  for _, fn in ipairs(module.functions or {}) do
    table.insert(fnames, fn.name)
  end

  -- Hoist class tables
  local classes = {}
  for _, fn in ipairs(module.functions or {}) do
    local dot = fn.name:find("%.")
    if dot then
      local cls_name = fn.name:sub(1, dot - 1)
      classes[cls_name] = true
    end
    for _, b in ipairs(fn.blocks or {}) do
      for _, ins in ipairs(b.instrs or {}) do
        if ins.op == "MAKE_CLASS" and ins.args[1] then
          classes[ins.args[1]] = true
        end
      end
    end
  end
  for c in pairs(classes) do
    table.insert(out, c .. " = " .. c .. " or {}")
  end

  local builtins = {
    "len","range","print","list","round","math","os","sys","json","random","re",
    "str","int","float","abs","min","max","sum","sorted","reversed","enumerate","repr",
    "zip","map","filter","any","all","bool","datetime","collections","itertools",
    "functools","pathlib","string","base64","io","struct","hashlib","typing",
    "site","tempfile","open","dataclasses","subprocess","ast","bit","array","matrix","ffi","__name__","isinstance",
    "super","getattr","hasattr","setattr","delattr","iter","tuple","globals","locals",
    "dict","bytes","type","set","frozenset","_luthon_type","callable","issubclass","table",
    "Exception", "BaseException", "ValueError", "TypeError", "AssertionError",
    "NameError", "KeyError", "IndexError", "AttributeError", "RuntimeError",
    "StopIteration", "ZeroDivisionError", "FileNotFoundError", "IOError", "OSError",
    "True", "False", "None", "_luthon_add"
  }
  local builtins_set = {}
  for _, b in ipairs(builtins) do builtins_set[b] = true end

  local fn_map = {}
  for _, fn in ipairs(module.functions or {}) do
    fn_map[fn.name] = fn
  end

  -- Hoist module-level and cross-function locals that are captured as upvalues
  local all_upvalues = {}
  for _, fn in ipairs(module.functions or {}) do
    if not fn.is_nested then
      for _, uv in ipairs(fn.upvalues or {}) do
        all_upvalues[uv] = true
      end
    end
  end
  local hoisted_set = {}
  local hoisted = {}
  for uv in pairs(all_upvalues) do
    if not builtins_set[uv] and not classes[uv] then
      table.insert(hoisted, uv)
      hoisted_set[uv] = true
    end
  end
  table.sort(hoisted)
  if #hoisted > 0 then
    table.insert(out, "local " .. table.concat(hoisted, ", "))
  end

  local function emit_func_lines(fn, indent, is_anon, anon_res)
    if is_anon then
      table.insert(out, indent .. anon_res .. " = function(" .. table.concat(fn.params, ", ") .. ")")
    else
      local dot = fn.name:find("%.")
      if dot then
        local prefix = fn.name:sub(1, dot - 1)
        local meth = fn.name:sub(dot + 1)
        local kw = {["and"]=true,["break"]=true,["do"]=true,["else"]=true,["elseif"]=true,["end"]=true,["false"]=true,["for"]=true,["function"]=true,["goto"]=true,["if"]=true,["in"]=true,["local"]=true,["nil"]=true,["not"]=true,["or"]=true,["repeat"]=true,["return"]=true,["then"]=true,["true"]=true,["until"]=true,["while"]=true}
        if kw[meth] then
          table.insert(out, indent .. prefix .. "[\"" .. meth .. "\"] = function(" .. table.concat(fn.params, ", ") .. ")")
        else
          table.insert(out, indent .. prefix .. "." .. meth .. " = function(" .. table.concat(fn.params, ", ") .. ")")
        end
      elseif fn.name == "main" and fn.is_entry_point then
        -- Module entry point: use a distinct name to avoid recursion with user-defined main()
        table.insert(out, indent .. "local function _luthon_module_entry(" .. table.concat(fn.params, ", ") .. ")")
      elseif fn.name == "main" then
        table.insert(out, indent .. "local function " .. fn.name .. "(" .. table.concat(fn.params, ", ") .. ")")
      else
        table.insert(out, indent .. "function " .. fn.name .. "(" .. table.concat(fn.params, ", ") .. ")")
      end
    end
    if fn.upvalues and #fn.upvalues > 0 then
      table.insert(out, indent .. "  -- upvalues: " .. table.concat(fn.upvalues, ", "))
    end

    -- Emit locals (excluding builtins and function names)
    local locs = {}
    if fn.name == "main" then
      locs = {}
    else
      for _, l in ipairs(fn.locals or {}) do
        local is_builtin = builtins_set[l] or false
        local is_fn = false
        for _, f in ipairs(fnames) do if f == l then is_fn = true break end end
        local is_class = classes[l] or false
        local is_uv = false
        for _, uv in ipairs(fn.upvalues or {}) do if uv == l then is_uv = true break end end
        local is_param = false
        for _, p in ipairs(fn.params or {}) do if p == l then is_param = true break end end
        if not is_builtin and not is_fn and not is_class and not is_uv and not hoisted_set[l] and not is_param then
          table.insert(locs, l)
        end
      end
    end
    -- Find tmps that belong exclusively to a try or with block using LCA
    local try_stack = {}
    local tmp_paths = {}
    local outside_tmps = {}

    for _, b in ipairs(fn.blocks or {}) do
      for _, ins in ipairs(b.instrs or {}) do
        if ins.op == "TRY_BEGIN" or ins.op == "WITH_BEGIN" then
          table.insert(try_stack, ins)
        elseif ins.op == "END_TRY" or ins.op == "FINALLY_BEGIN" or ins.op == "WITH_END" then
          if #try_stack > 0 then table.remove(try_stack) end
        else
          local ins_tmps = {}
          if ins.result and (ins.result:sub(1, 2) == "_t" or ins.result:sub(1, 2) == "_r") then
            ins_tmps[ins.result] = true
          end
          if ins.op == "STORE" and type(ins.args[1]) == "string" and (ins.args[1]:sub(1, 2) == "_t" or ins.args[1]:sub(1, 2) == "_r") then
            ins_tmps[ins.args[1]] = true
          end
          for _, a in ipairs(ins.args or {}) do
            if type(a) == "string" and (a:sub(1, 2) == "_t" or a:sub(1, 2) == "_r") then
              ins_tmps[a] = true
            end
          end
          if #try_stack == 0 then
            for t in pairs(ins_tmps) do outside_tmps[t] = true end
          else
            local path = {}
            for i = 1, #try_stack do path[i] = try_stack[i] end
            for t in pairs(ins_tmps) do
              tmp_paths[t] = tmp_paths[t] or {}
              table.insert(tmp_paths[t], path)
            end
          end
        end
      end
    end

    local block_locals = {}
    for t, paths in pairs(tmp_paths) do
      if not outside_tmps[t] then
        local lca = paths[1]
        for pi = 2, #paths do
          local p = paths[pi]
          local new_lca = {}
          local min_len = math.min(#lca, #p)
          for k = 1, min_len do
            if lca[k] == p[k] then
              table.insert(new_lca, lca[k])
            else
              break
            end
          end
          lca = new_lca
          if #lca == 0 then break end
        end
        if #lca > 0 then
          local target_ins = lca[#lca]
          block_locals[target_ins] = block_locals[target_ins] or {}
          table.insert(block_locals[target_ins], t)
        else
          outside_tmps[t] = true
        end
      end
    end

    local try_exclusive_all = {}
    for _, b in ipairs(fn.blocks or {}) do
      for _, ins in ipairs(b.instrs or {}) do
        if ins.op == "TRY_BEGIN" or ins.op == "WITH_BEGIN" then
          local tmps_for_ins = block_locals[ins] or {}
          table.sort(tmps_for_ins)
          if #tmps_for_ins > 180 then
            local capped = {}
            for i = 1, 180 do table.insert(capped, tmps_for_ins[i]) end
            tmps_for_ins = capped
          end
          ins.args = tmps_for_ins
          for _, t in ipairs(tmps_for_ins) do try_exclusive_all[t] = true end
        end
      end
    end

    local tmps = {}
    for _, t in ipairs(fn.tmps or {}) do
      local found = false
      for _, l in ipairs(locs) do if l == t then found = true break end end
      for _, p in ipairs(fn.params or {}) do if p == t then found = true break end end
      if try_exclusive_all[t] then found = true end
      if not found then table.insert(tmps, t) end
    end

    local allvars = {}
    for _, l in ipairs(locs) do table.insert(allvars, l) end
    for _, t in ipairs(tmps) do table.insert(allvars, t) end
    if #allvars > 0 then
      local max_declared = math.min(#allvars, 140)
      for chunk_start = 1, max_declared, 80 do
        local chunk = {}
        for i = chunk_start, math.min(chunk_start + 79, max_declared) do
          table.insert(chunk, allvars[i])
        end
        table.insert(out, indent .. "  local " .. table.concat(chunk, ", "))
      end
    end

    -- Loop-level try...except closure hoisting (Phase 31/NYI JIT Unlock)
    local succs = {}
    local preds = {}
    local label_to_idx = {}
    for idx, b in ipairs(fn.blocks or {}) do
      succs[b.label] = {}
      preds[b.label] = {}
      label_to_idx[b.label] = idx
    end
    for idx, b in ipairs(fn.blocks or {}) do
      local instrs = b.instrs or {}
      for _, ins in ipairs(instrs) do
        local targets = {}
        if ins.op == "JUMP" and ins.args and ins.args[1] then
          table.insert(targets, ins.args[1])
        elseif (ins.op == "BRANCH" or ins.op == "BRANCH_NONE" or ins.op == "BRANCH_TRUE" or ins.op == "BRANCH_FALSE") and ins.args then
          for i = 2, #ins.args do
            if ins.args[i] then table.insert(targets, ins.args[i]) end
          end
        end
        for _, t in ipairs(targets) do
          if succs[b.label] then
            succs[b.label][t] = true
            if preds[t] then preds[t][b.label] = true end
          end
        end
      end
      local last = #instrs > 0 and instrs[#instrs]
      if (not last or (last.op ~= "JUMP" and last.op ~= "RETURN")) and idx < #(fn.blocks or {}) then
        local next_b = fn.blocks[idx + 1]
        succs[b.label][next_b.label] = true
        preds[next_b.label][b.label] = true
      end
    end

    local loop_blocks = {}
    for u, targets in pairs(succs) do
      for v, _ in pairs(targets) do
        if label_to_idx[v] and label_to_idx[u] and label_to_idx[v] <= label_to_idx[u] then
          loop_blocks[v] = true
          loop_blocks[u] = true
          local queue = {u}
          while #queue > 0 do
            local curr = table.remove(queue, 1)
            for p, _ in pairs(preds[curr] or {}) do
              if p ~= v and not loop_blocks[p] then
                loop_blocks[p] = true
                table.insert(queue, p)
              end
            end
          end
        end
      end
    end

    local hoisted_closures = {}
    local closure_counter = 0
    for _, b in ipairs(fn.blocks or {}) do
      local new_instrs = {}
      local idx = 1
      local instrs = b.instrs or {}
      while idx <= #instrs do
        local ins = instrs[idx]
        if ins.op == "TRY_BEGIN" then
          local end_idx = nil
          local nested_depth = 0
          for j = idx + 1, #instrs do
            if instrs[j].op == "TRY_BEGIN" then
              nested_depth = nested_depth + 1
            elseif instrs[j].op == "END_TRY" then
              if nested_depth == 0 then
                end_idx = j
                break
              else
                nested_depth = nested_depth - 1
              end
            end
          end
          if end_idx then
            local body_instrs = {}
            local has_cf = false
            for k = idx + 1, end_idx - 1 do
              local opk = instrs[k].op
              if opk == "JUMP" or opk == "BRANCH" or opk == "BRANCH_NONE" or opk == "BRANCH_TRUE" or opk == "BRANCH_FALSE" or opk == "TRY_BREAK" or opk == "TRY_CONTINUE" or opk == "RETURN" then
                has_cf = true
              end
              table.insert(body_instrs, instrs[k])
            end
            if not has_cf then
              closure_counter = closure_counter + 1
              local safe_fn_name = fn.name:gsub("%.", "_"):gsub("<", "_"):gsub(">", "_")
              local closure_name = "_try_closure_" .. safe_fn_name .. "_" .. closure_counter
              local scoped_vars = ins.args or {}
              table.insert(hoisted_closures, {name = closure_name, scoped = scoped_vars, instrs = body_instrs})
              table.insert(new_instrs, {op = "TRY_BEGIN_HOISTED", args = {closure_name}})
              table.insert(new_instrs, {op = "END_TRY_HOISTED", args = {}})
              idx = end_idx + 1
            else
              table.insert(new_instrs, ins)
              idx = idx + 1
            end
          else
            table.insert(new_instrs, ins)
            idx = idx + 1
          end
        else
          table.insert(new_instrs, ins)
          idx = idx + 1
        end
      end
      b.instrs = new_instrs
    end

    for _, c in ipairs(hoisted_closures) do
      table.insert(out, indent .. "  local " .. c.name .. " = function()")
      if #(c.scoped or {}) > 0 then
        local capped = {}
        for i = 1, math.min(#c.scoped, 180) do table.insert(capped, tostring(c.scoped[i])) end
        table.insert(out, indent .. "    local " .. table.concat(capped, ", "))
      end
      for _, b_ins in ipairs(c.instrs) do
        table.insert(out, indent .. "    " .. _emit(b_ins))
      end
      table.insert(out, indent .. "  end")
    end

    -- Emit blocks
    for _, b in ipairs(fn.blocks or {}) do
      table.insert(out, indent .. "  ::" .. b.label .. "::")
      for _, ins in ipairs(b.instrs or {}) do
        if ins.op == "MAKE_FUNCTION" and ins.args and fn_map[ins.args[1]] and fn_map[ins.args[1]].is_nested then
          local child_fn = fn_map[ins.args[1]]
          emit_func_lines(child_fn, indent .. "  ", true, ins.result)
        else
          if sourcemap and ins.lineno and ins.lineno > 0 then
            local src_file = sourcemap.file or (sourcemap.sources and sourcemap.sources[1] or "")
            sourcemap:add(#out + 1, #indent + 2, ins.lineno, ins.col_offset or 0, src_file)
          end
          table.insert(out, indent .. "  " .. _emit(ins))
        end
      end
    end
    if fn.name == "main" or fn.is_entry_point then
      for _, tbl in ipairs(dispatch_byte_tables) do
        table.insert(out, indent .. "  for _k, _v in pairs(" .. tbl .. " or {}) do if type(_k) == 'string' and #_k == 1 then _" .. tbl .. "_bytes[string.byte(_k)] = _v end end; _G._" .. tbl .. "_bytes = _" .. tbl .. "_bytes")
      end
    end
    table.insert(out, indent .. "end")
  end

  -- Emit functions
  for _, fn in ipairs(module.functions or {}) do
    if not fn.is_nested then
      emit_func_lines(fn, "", false, nil)
    end
  end

  -- Set up class metatables for __call (constructor emulation)
  for c in pairs(classes) do
    table.insert(out, c .. ".__index = " .. c)
    table.insert(out, c .. ".__name__ = '" .. c .. "'")
    table.insert(out, c .. ".__name = '" .. c .. "'")
    local mt_setup = c .. ".__instance_mt = {__index = function(inst, k) " ..
      "if k == '__class__' then return rawget(inst, '__class__') end; " ..
      "local ga = rawget(inst, '__getattribute__') or (rawget(inst, '__class__') and inst.__class__.__getattribute__); " ..
      "if type(ga) == 'function' then return ga(inst, k) end; " ..
      "local v = rawget(inst, k); if v ~= nil then return v end; " ..
      "local cv = " .. c .. "[k]; " ..
      "if type(cv) == 'table' and type(cv.__get__) == 'function' then return cv:__get__(inst, " .. c .. ") end; " ..
      "if type(cv) == 'function' then " ..
      "return (_G._luthon_bind_method and _G._luthon_bind_method(cv, inst)) or function(...) if select(1, ...) == inst then return cv(...) else return cv(inst, ...) end end end; " ..
      "if cv ~= nil then return cv end; " ..
      "local py = rawget(inst, '_py'); if py ~= nil then local ok, res = pcall(function() return py[k] end); if ok and res ~= nil then return res end end; " ..
      "local g = rawget(inst, '__getattr__') or (rawget(inst, '__class__') and inst.__class__.__getattr__); " ..
      "if type(g) == 'function' then return g(inst, k) end; " ..
      "return nil end, " ..
      "__newindex = function(inst, k, v) " ..
      "local sa = rawget(inst, '__setattr__') or (rawget(inst, '__class__') and inst.__class__.__setattr__); " ..
      "if type(sa) == 'function' then sa(inst, k, v) else rawset(inst, k, v) end; " ..
      "local py = rawget(inst, '_py'); if py ~= nil then pcall(function() py[k] = v end) end end, " ..
      "__tostring = function(inst) " ..
      "local s = inst.__str__; if type(s) == 'function' then return s(inst) end; " ..
      "local r = inst.__repr__; if type(r) == 'function' then return r(inst) end; " ..
      "local cls = rawget(inst, '__class__'); " ..
      "local name = cls and (cls.__name__ or rawget(cls, '__name__')) or '" .. c .. "'; " ..
      "return '<' .. tostring(name) .. ' object>' end, " ..
      "__eq = function(a, b) " ..
      "local eq = type(a) == 'table' and a.__eq__; " ..
      "if type(eq) == 'function' then return eq(a, b) end; " ..
      "return rawequal(a, b) end}"
    table.insert(out, mt_setup)
    local call_body = "local self; if (rawget(" .. c .. ", '__new__') and not (type(" .. c .. ".__new__) == 'table' and rawget(" .. c .. ".__new__, '_py'))) or (" .. c .. ".__new__ and not (type(" .. c .. ".__new__) == 'table' and rawget(" .. c .. ".__new__, '_py')) and " .. c .. ".__new__ ~= (rawget(_G, 'object') and _G.object.__new__)) then self = " .. c .. ".__new__(" .. c .. ", ...) else self = setmetatable({__class__ = " .. c .. "}, " .. c .. ".__instance_mt) end; if type(self) == 'table' and " .. c .. ".__init__ then " .. c .. ".__init__(self, ...) end; return self"
    local cls_mt = "{__index = function(t, k) local b = rawget(t, '__base__'); return b and b[k] end, __call = function(cls, ...) " .. call_body .. " end}"
    table.insert(out, "setmetatable(" .. c .. ", " .. cls_mt .. ")")
  end

  -- Runtime helpers for exceptions, asserts and context managers.
  if not skip_prelude then
    table.insert(out, "function _luthon_exc_match(exc, cls)")
    table.insert(out, "  if cls == nil then return false end")
    table.insert(out, "  if type(cls) == \"table\" and (rawget(cls, \"__is_tuple\") or (cls[1] and rawget(cls, \"__class__\") == nil)) then")
    table.insert(out, "    for i = 1, #cls do if _luthon_exc_match(exc, cls[i]) then return true end end")
    table.insert(out, "    return false")
    table.insert(out, "  end")
    table.insert(out, "  local tname = type(cls) == \"string\" and cls or (cls.__name or cls.__name__ or cls.__type or tostring(cls))")
    table.insert(out, "  if tname == \"Exception\" or tname == \"BaseException\" or cls == Exception or cls == BaseException then return true end")
    table.insert(out, "  if type(exc) ~= \"table\" then")
    table.insert(out, "    local str_exc = tostring(exc)")
    table.insert(out, "    if str_exc:find(tname, 1, true) then return true end")
    table.insert(out, "    if (tname == \"ImportError\" or cls == ImportError) and str_exc:find(\"ModuleNotFoundError\", 1, true) then return true end")
    table.insert(out, "    if (tname == \"OSError\" or cls == OSError) and (str_exc:find(\"IOError\", 1, true) or str_exc:find(\"FileNotFoundError\", 1, true)) then return true end")
    table.insert(out, "    return false")
    table.insert(out, "  end")
    table.insert(out, "  if exc.__type == tname or exc.__name == tname or exc.__name__ == tname then return true end")
    table.insert(out, "  local exc_cls = exc.__class__ or exc")
    table.insert(out, "  if type(cls) == \"table\" and issubclass and issubclass(exc_cls, cls) then return true end")
    table.insert(out, "  local curr = exc_cls")
    table.insert(out, "  while type(curr) == \"table\" do")
    table.insert(out, "    if curr == cls or curr.__name == tname or curr.__type == tname or curr.__name__ == tname then return true end")
    table.insert(out, "    curr = rawget(curr, \"__base__\")")
    table.insert(out, "  end")
    table.insert(out, "  return false")
    table.insert(out, "end")
    table.insert(out, "")
    table.insert(out, "function _luthon_assert_fail(test, msg)")
    table.insert(out, "  if not test then error({__type = \"AssertionError\", __msg = tostring(msg or \"\")}) end")
    table.insert(out, "  return true")
    table.insert(out, "end")
    table.insert(out, "")
    table.insert(out, "function _luthon_with_enter(ctx) return ctx.__enter__(ctx) end")
    table.insert(out, "function _luthon_with_exit(ctx) return ctx.__exit__(ctx, nil, nil, nil) end")
    table.insert(out, "")
    -- Exception classes that are both matchable by `except` and constructable via `raise X(...)`.
    for _, cls in ipairs({
      "Exception", "BaseException", "ValueError", "TypeError", "AssertionError",
      "NameError", "KeyError", "IndexError", "AttributeError", "RuntimeError",
      "StopIteration", "ZeroDivisionError", "FileNotFoundError", "IOError", "OSError"
    }) do
      table.insert(out, cls .. " = {__name = \"" .. cls .. "\", __type = \"" .. cls .. "\"}")
      table.insert(out, "setmetatable(" .. cls .. ", {__call = function(c, m) return {__name = c.__name, __type = c.__type, __msg = tostring(m or \"\")} end})")
    end
    table.insert(out, "")
  end

  -- Run module-level code
  table.insert(out, "local _entry_ok, _entry_err = xpcall(_luthon_module_entry, debug.traceback)")
  table.insert(out, "if not _entry_ok then")
  table.insert(out, "  if type(_entry_err) == 'table' and (_entry_err.__type == 'SystemExit' or (_entry_err.__class__ and _entry_err.__class__.__name__ == 'SystemExit')) then")
  table.insert(out, "    local _code = _entry_err.code or (_entry_err.args and _entry_err.args[1]) or 0")
  table.insert(out, "    if type(_code) == 'string' then io.stderr:write(_code .. '\\n'); os.exit(1) else os.exit(tonumber(_code) or 0) end")
  table.insert(out, "  elseif tostring(_entry_err):find('SystemExit:%s*0') or tostring(_entry_err):find('SystemExit:%s*nil') then")
  table.insert(out, "    os.exit(0)")
  table.insert(out, "  elseif tostring(_entry_err):find('SystemExit:%s*(%d+)') then")
  table.insert(out, "    local _c = tonumber(tostring(_entry_err):match('SystemExit:%s*(%d+)'))")
  table.insert(out, "    os.exit(_c or 0)")
  table.insert(out, "  else")
  table.insert(out, "    error(_entry_err, 0)")
  table.insert(out, "  end")
  table.insert(out, "end")

  return table.concat(out, "\n") .. "\n"
end

------------------------------------------------------------------------------
-- Builtin prelude (shared by every generated module)
------------------------------------------------------------------------------

function M.prelude()
  local lines = {}
  table.insert(lines, "function range(a, b, step)")
  table.insert(lines, "  if b == nil then a, b = 0, a; step = 1 end")
  table.insert(lines, "  if step == nil then step = 1 end")
  table.insert(lines, "  local r = {}")
  table.insert(lines, "  if step > 0 then for i = a, b - 1, step do r[#r+1] = i end")
  table.insert(lines, "  else for i = a, b + 1, step do r[#r+1] = i end end")
  table.insert(lines, "  return r")
  table.insert(lines, "end")
  table.insert(lines, "function len(t) return #t end")
  table.insert(lines, "function list(t) local r = {} for i,v in ipairs(t or {}) do r[i]=v end return r end")
  table.insert(lines, "function sum(t) local s = 0 for _,v in ipairs(t or {}) do s = s + v end return s end")
  table.insert(lines, "function iter(t)")
  table.insert(lines, "  local i = 0")
  table.insert(lines, "  return function()")
  table.insert(lines, "    i = i + 1")
  table.insert(lines, "    if t[i] ~= nil then return t[i] end")
  table.insert(lines, "    return nil")
  table.insert(lines, "  end")
  table.insert(lines, "end")
  return table.concat(lines, "\n") .. "\n"
end

return M
