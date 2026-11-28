def _is_mt_type(val, mt_name, flag):
    """Emit a Lua predicate that checks whether *val* has the container metatable.

    Accepts either a local metatable binding, the ``_G`` fallback, or the
    ``__flag__`` marker (set by every Luthon container metatable).
    """
    return (
        f"(getmetatable({val}) == {mt_name} or getmetatable({val}) == _G.{mt_name} "
        f"or (getmetatable({val}) and getmetatable({val}).{flag}))"
    )


def _op(op):
    return {"add": "+", "sub": "-", "mul": "*", "div": "/", "mod": "%", "pow": "^", "concat": ".."}.get(op, op)


def _lua_repr(v):
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "_G._luthon_none"
    if isinstance(v, float):
        # repr(inf) -> "inf" is not a Lua literal (it is an undefined global),
        # so emit expressions that evaluate to the special values.
        if v != v:
            return "(0/0)"
        if v == float("inf"):
            return "(1/0)"
        if v == float("-inf"):
            return "(-1/0)"
    if isinstance(v, bytes):
        res = ['"']
        for b in v:
            if b == 34:
                res.append('\\"')
            elif b == 92:
                res.append('\\\\')
            elif 32 <= b < 127:
                res.append(chr(b))
            else:
                res.append(f"\\{b:03d}")
        res.append('"')
        return "".join(res)
    return repr(v)


def _emit(ins):
    o = ins.op
    if o == "CONST":
        v = ins.args[0]
        return ins.result + " = " + _lua_repr(v)
    if o == "LOAD":
        return ins.result + " = " + ins.args[0]
    if o == "STORE":
        return ins.args[0] + " = " + ins.args[1]
    if o == "BINOP_DIRECT":
        l = ins.args[1] if ins.args[1] is not None else "nil"
        r = ins.args[2] if ins.args[2] is not None else "nil"
        op_sym = _op(ins.args[0])
        return f"{ins.result} = ({l} {op_sym} {r})"
    if o == "BINOP":
        l = ins.args[1] if ins.args[1] is not None else "nil"
        r = ins.args[2] if ins.args[2] is not None else "nil"
        orig_op = ins.args[0] or ""
        is_typed_num = orig_op.startswith("int.__typed_") or orig_op.startswith("float.__typed_")
        is_typed_str = orig_op.startswith("str.__typed_")
        raw_op = orig_op.lower()
        # Clean typed magic method signatures (e.g. int.__typed_add__ -> add)
        if "__typed_" in raw_op:
            raw_op = raw_op.split("__typed_")[1].rstrip("_")
        if is_typed_num and raw_op in ("add", "+"):
            return f"{ins.result} = ({l} + {r})"
        elif is_typed_num and raw_op in ("sub", "-"):
            return f"{ins.result} = ({l} - {r})"
        elif is_typed_num and raw_op in ("mul", "*"):
            return f"{ins.result} = ({l} * {r})"
        elif is_typed_num and raw_op in ("mod", "%"):
            return f"{ins.result} = ({l} % {r})"
        elif is_typed_str and raw_op in ("add", "+", "concat"):
            return f"{ins.result} = ({l} .. {r})"
        elif raw_op == "concat":
            return f"{ins.result} = ({l} .. {r})"
        elif raw_op in ("floordiv", "//"):
            return ins.result + " = math.floor(" + l + " / " + r + ")"
        elif raw_op in ("band", "bitand", "&"):
            return ins.result + " = bit.band(" + l + ", " + r + ")"
        elif raw_op in ("bor", "bitor", "|"):
            return ins.result + " = bit.bor(" + l + ", " + r + ")"
        elif raw_op in ("bxor", "bitxor", "^"):
            return ins.result + " = bit.bxor(" + l + ", " + r + ")"
        elif raw_op in ("<<", "lshift"):
            return ins.result + " = bit.lshift(" + l + ", " + r + ")"
        elif raw_op in (">>", "rshift"):
            return ins.result + " = bit.rshift(" + l + ", " + r + ")"
        elif raw_op in ("matmul", "@"):
            return ins.result + " = " + l + ":matmul(" + r + ")"
        elif raw_op in ("add", "+"):
            return ins.result + " = _luthon_add(" + l + ", " + r + ")"
        return ins.result + " = " + l + " " + _op(raw_op) + " " + r
    if o == "UNOP":
        if ins.args[0] == "neg":
            return ins.result + " = -" + ins.args[1]
        elif ins.args[0] == "not":
            # Python not: route through _luthon_truthy (0, "" and the None
            # sentinel-table are truthy to raw Lua).
            return ins.result + " = (not _luthon_truthy(" + ins.args[1] + "))"
        elif ins.args[0] in ("inv", "invert"):
            return ins.result + " = bit.bnot(" + ins.args[1] + ")"
        return ins.result + " = " + ins.args[1]
    if o == "RETURN":
        return "do return " + (ins.args[0] if ins.args and ins.args[0] else "") + " end"
    if o == "TRY_RETURN":
        ret_val = ins.args[0] if ins.args and ins.args[0] else "nil"
        return f"_luthon_ret_val = {ret_val}; _luthon_has_ret = true; do return end"
    if o == "TRY_BREAK":
        return "_luthon_has_break = true; do return end"
    if o == "TRY_CONTINUE":
        return "_luthon_has_continue = true; do return end"
    if o == "TRY_UNWIND":
        depth = int(ins.args[0]) if (ins.args and ins.args[0]) else 0
        break_lbl = ins.args[1] if (len(ins.args) > 1 and ins.args[1]) else None
        cont_lbl = ins.args[2] if (len(ins.args) > 2 and ins.args[2]) else None
        lines = []
        if depth > 0:
            lines.append("if _luthon_has_ret or _luthon_has_break or _luthon_has_continue then do return end end")
        else:
            lines.append("if _luthon_has_ret then local _r = _luthon_ret_val; _luthon_ret_val = nil; _luthon_has_ret = false; return _r end")
            if break_lbl:
                lines.append(f"if _luthon_has_break then _luthon_has_break = false; goto {break_lbl} end")
            if cont_lbl:
                lines.append(f"if _luthon_has_continue then _luthon_has_continue = false; goto {cont_lbl} end")
        return "\n".join(lines)
    if o == "JUMP":
        return "goto " + ins.args[0]
    if o == "BRANCH":
        flag = ins.args[3] if len(ins.args) >= 4 else None
        if flag == "bool":
            return "if " + ins.args[0] + " then goto " + ins.args[1] + " else goto " + ins.args[2] + " end"
        elif flag in ("list", "str"):
            return "if (#" + ins.args[0] + " > 0) then goto " + ins.args[1] + " else goto " + ins.args[2] + " end"
        return "if _luthon_truthy(" + ins.args[0] + ") then goto " + ins.args[1] + " else goto " + ins.args[2] + " end"
    if o == "BRANCH_NONE":
        # nil is the sole iterator-exhaustion marker: every __next__ in the
        # prelude returns nil at end of iteration.  The None sentinel is a
        # legitimate element and must not terminate a loop.
        return "if " + ins.args[0] + " == nil then goto " + ins.args[1] + " end"
    if o == "BRANCH_TRUE":
        flag = ins.args[2] if len(ins.args) >= 3 else None
        if flag == "bool":
            return "if " + ins.args[0] + " then goto " + ins.args[1] + " end"
        elif flag in ("list", "str"):
            return "if (#" + ins.args[0] + " > 0) then goto " + ins.args[1] + " end"
        return "if _luthon_truthy(" + ins.args[0] + ") then goto " + ins.args[1] + " end"
    if o == "BRANCH_FALSE":
        flag = ins.args[2] if len(ins.args) >= 3 else None
        if flag == "bool":
            return "if not " + ins.args[0] + " then goto " + ins.args[1] + " end"
        elif flag in ("list", "str"):
            return "if (#" + ins.args[0] + " == 0) then goto " + ins.args[1] + " end"
        return "if not _luthon_truthy(" + ins.args[0] + ") then goto " + ins.args[1] + " end"
    if o == "CMP":
        cmp_op = (ins.args[0] or "")
        if cmp_op in ("in", "In"):
            return ins.result + " = _luthon_in(" + ins.args[1] + ", " + ins.args[2] + ")"
        elif cmp_op in ("notin", "NotIn", "not in"):
            return ins.result + " = _luthon_not_in(" + ins.args[1] + ", " + ins.args[2] + ")"
        mapped_op = cmp_op.replace("eq","==").replace("ne","~=").replace("lt","<").replace("le","<=").replace("gt",">").replace("ge",">=")
        return ins.result + " = _luthon_cmp('" + mapped_op + "', " + ins.args[1] + ", " + ins.args[2] + ")"
    if o in ("IN_UNROLL", "NOT_IN_UNROLL"):
        lhs = ins.args[0]
        eqs = []
        for v in ins.args[1:]:
            eqs.append(f"({lhs} == {_lua_repr(v)})")
        joined = " or ".join(eqs)
        if o == "IN_UNROLL":
            return ins.result + " = (" + joined + ")"
        else:
            return ins.result + " = not (" + joined + ")"
    if o == "CMP_DIRECT":
        cmp_op = (ins.args[0] or "")
        mapped_op = cmp_op.replace("eq","==").replace("ne","~=").replace("lt","<").replace("le","<=").replace("gt",">").replace("ge",">=")
        return ins.result + " = (" + ins.args[1] + " " + mapped_op + " " + ins.args[2] + ")"
    if o == "BYTE_CMP":
        cmp_op = (ins.args[0] or "")
        mapped_op = cmp_op.replace("eq","==").replace("ne","~=").replace("lt","<").replace("le","<=").replace("gt",">").replace("ge",">=")
        s = ins.args[1]
        lower = ins.args[2]
        ord_c = ins.args[3]
        if lower in ("nil", None):
            l_expr = "1"
        else:
            try:
                l_int = int(lower)
                l_expr = str(l_int + 1)
            except (ValueError, TypeError):
                l_expr = f"({lower} + 1)"
        return f"{ins.result} = (_luthon_byte_at({s}, {l_expr}) {mapped_op} {ord_c})"
    if o == "BYTE_SUBSCR":
        tbl = ins.args[0]
        s = ins.args[1]
        lower = ins.args[2]
        if lower in ("nil", None):
            l_expr = "1"
        else:
            try:
                l_int = int(lower)
                l_expr = str(l_int + 1)
            except (ValueError, TypeError):
                l_expr = f"({lower} + 1)"
        return f"{ins.result} = _{tbl}_bytes[(_luthon_byte_at({s}, {l_expr}) or 0)]"
    if o == "IS_INSTANCE":
        val = str(ins.args[0])
        cls = str(ins.args[1]).lower()
        if cls in ("int", "integer"):
            return f"{ins.result} = (type({val}) == 'number' or type({val}) == 'boolean')"
        elif cls == "float":
            return f"{ins.result} = (type({val}) == 'number')"
        elif cls in ("str", "string"):
            return f"{ins.result} = (type({val}) == 'string')"
        elif cls == "bytes":
            return f"{ins.result} = (type({val}) == 'table' and {_is_mt_type(val, '_bytes_mt', '__bytes__')})"
        elif cls in ("bool", "boolean"):
            return f"{ins.result} = (type({val}) == 'boolean')"
        elif cls == "list":
            return f"{ins.result} = (type({val}) == 'table' and {_is_mt_type(val, '_list_mt', '__list__')})"
        elif cls == "dict":
            return f"{ins.result} = (type({val}) == 'table' and {_is_mt_type(val, '_dict_mt', '__dict__')})"
        elif cls == "tuple":
            return f"{ins.result} = (type({val}) == 'table' and {_is_mt_type(val, '_tuple_mt', '__tuple__')})"
        else:
            return f"{ins.result} = isinstance({val}, {cls})"
    if o == "POPULATE_BYTE_DISPATCH":
        tbl = str(ins.args[0])
        # Keys may be 1-char strings or bytes values (normalized to "\x01b" .. c
        # by the dict key path).
        return (f"for _k, _v in pairs({tbl} or {{}}) do "
                f"local _kb = nil; "
                f"if type(_k) == 'string' and #_k == 1 then _kb = _k end; "
                f"if type(_k) == 'string' and #_k == 2 and string.byte(_k, 1) == 1 and string.byte(_k, 2) == 98 then _kb = string.char(string.byte(_k, 2)) end; "
                f"if _kb then _{tbl}_bytes[string.byte(_kb)] = _v end end; _G._{tbl}_bytes = _{tbl}_bytes")
    if o == "CALL":
        args = ", ".join(str(a) for a in ins.args[1:])
        if ins.result:
            return ins.result + " = " + str(ins.args[0]) + "(" + args + ")"
        return str(ins.args[0]) + "(" + args + ")"
    if o == "DO":
        return "do"
    if o == "END":
        return "end"
    if o == "TRY_BEGIN_HOISTED":
        fn_name = ins.args[0]
        inputs = ins.args[1] if len(ins.args) > 1 and isinstance(ins.args[1], list) else []
        outputs = ins.args[2] if len(ins.args) > 2 and isinstance(ins.args[2], list) else []
        inputs_str = ", ".join(inputs)
        call_arg = f", {inputs_str}" if inputs_str else ""
        if outputs:
            status_vars = [f"_r{i+1}" for i in range(len(outputs))]
            status_str = ", ".join(status_vars)
            out_str = ", ".join(outputs)
            return (
                f"do\n"
                f"local ok, err\n"
                f"local _status, {status_str} = pcall({fn_name}{call_arg})\n"
                f"if _status then\n"
                f"    ok = true\n"
                f"    {out_str} = {status_str}\n"
                f"else\n"
                f"    ok = false\n"
                f"    err = _r1\n"
                f"end"
            )
        else:
            return f"do\nlocal ok, err = pcall({fn_name}{call_arg})"
    if o == "END_TRY_HOISTED":
        return "if not ok then\n    local _exc = type(err) == \"string\" and (err:match(\"^.-:%d+: (.*)$\") or err) or err\n    local _exc_matched = false"
    if o in ("TRY_BEGIN", "WITH_BEGIN"):
        scoped_vars = [str(a) for a in ins.args] if ins.args else []
        if scoped_vars:
            if len(scoped_vars) > 180:
                scoped_vars = scoped_vars[:180]
            return "do\nlocal ok, err = pcall(function()\n  local " + ", ".join(scoped_vars)
        return "do\nlocal ok, err = pcall(function()"
    if o == "WITH_END":
        mgr = ins.args[0]
        return f"""end)
if not ok then
  local _suppressed = _luthon_with_exit({mgr}, err)
  if not _suppressed then error(err, 0) end
else
  _luthon_with_exit({mgr}, nil)
end
end"""
    if o == "END_TRY":
        return "end)\nif not ok then\n    local _exc = type(err) == \"string\" and (err:match(\"^.-:%d+: (.*)$\") or err) or err\n    local _exc_matched = false"
    if o == "CATCH_BEGIN":
        if ins.args and ins.args[0]:
            return f"    if not _exc_matched and _luthon_exc_match(_exc, {ins.args[0]}) then\n        _exc_matched = true"
        return "    if not _exc_matched then\n        _exc_matched = true"
    if o == "END_CATCH":
        return "    end"
    if o == "END_ALL_CATCH":
        return "    if not _exc_matched then error(err, 0) end"
    if o == "TRY_ELSE":
        return "else\n    if not _luthon_has_ret then"
    if o == "END_TRY_ELSE":
        return "    end"
    if o == "TRY_CLOSE":
        return "end\nend"
    if o == "FINALLY_BEGIN":
        return "end)"
    if o == "FINALLY_END":
        return "if not ok then error(err, 0) end\nend"
    if o == "CELL_GET":
        return ins.result + " = " + ins.args[0] + ".value"
    if o == "CELL_SET":
        return ins.args[0] + ".value = " + ins.args[1]
    if o == "MAKE_CELL":
        return ins.result + " = {value = " + ins.args[0] + "}"
    if o == "MAKE_FUNCTION":
        return ins.result + " = " + ins.args[0]
    if o == "MAKE_LIST":
        if ins.args:
            # Normalize nil elements (e.g. an implicit-return call result) to
            # the None sentinel so Lua table holes cannot truncate lists.
            elems = [f"({a} == nil and _G._luthon_none or {a})" for a in ins.args]
            return ins.result + " = setmetatable({" + ", ".join(elems) + "}, _list_mt)"
        return ins.result + " = setmetatable({}, _list_mt)"
    if o == "MAKE_TABLE":
        return ins.result + " = {}"
    if o == "MAKE_DICT":
        pairs = []
        for kv in ins.args:
            if isinstance(kv, (list, tuple)) and len(kv) == 2:
                k_expr = f"({kv[0]} == nil and _G._luthon_none or {kv[0]})"
                v_expr = f"({kv[1]} == nil and _G._luthon_none or {kv[1]})"
                pairs.append("[" + k_expr + "] = " + v_expr)
            else:
                k_expr = f"({kv[1]} == nil and _G._luthon_none or {kv[1]})"
                v_expr = f"({kv[0]} == nil and _G._luthon_none or {kv[0]})"
                pairs.append("[" + k_expr + "] = " + v_expr)
        return ins.result + " = setmetatable({" + ", ".join(pairs) + "}, _dict_mt)"
    if o == "MAKE_TUPLE":
        if ins.args:
            elems = [f"({a} == nil and _G._luthon_none or {a})" for a in ins.args]
            return ins.result + " = setmetatable({" + ", ".join(elems) + "}, _tuple_mt)"
        return ins.result + " = setmetatable({}, _tuple_mt)"
    if o == "MAKE_2TUPLE":
        a, b = ins.args[0], ins.args[1]
        return f"_luthon_ret2[1] = {a}; _luthon_ret2[2] = {b}; {ins.result} = _luthon_ret2"
    if o == "MAKE_SET":
        return ins.result + " = setmetatable({}, _set_mt)"
    if o == "MAKE_BYTES":
        v = ins.args[0]
        res = ['"']
        for b in v:
            if b == 34:
                res.append('\\"')
            elif b == 92:
                res.append('\\\\')
            elif 32 <= b < 127:
                res.append(chr(b))
            else:
                res.append(f"\\{b:03d}")
        res.append('"')
        return ins.result + " = setmetatable({" + "".join(res) + "}, _bytes_mt)"
    if o == "SET_ADD":
        # Sets are key-style tables (member -> true), matching the set() builtin.
        return ins.args[0] + "[(" + ins.args[1] + " == nil and _G._luthon_none or " + ins.args[1] + ")] = true"
    if o == "DICT_SET":
        is_raw_key = len(ins.args) > 3 and ins.args[3] == "raw_key"
        k_expr = ins.args[1] if is_raw_key else f"({ins.args[1]} == nil and _G._luthon_none or {ins.args[1]})"
        v_expr = f"({ins.args[2]} == nil and _G._luthon_none or {ins.args[2]})"
        return f"{ins.args[0]}[{k_expr}] = {v_expr}"
    if o == "SELECT":
        return ins.result + " = (" + ins.args[0] + " and " + ins.args[1] + " or " + ins.args[2] + ")"
    if o == "DEFAULT_ARG":
        return f"if {ins.args[0]} == nil then {ins.args[0]} = {ins.args[1]} end"
    if o == "SUBSCR":
        return ins.result + " = __luthon_get(" + ins.args[0] + ", " + ins.args[1] + ")"
    if o == "SUBSCR_DIRECT":
        t = ins.args[0]
        idx = ins.args[1]
        return f"{ins.result} = _luthon_subscr_fast({t}, {idx})"
    if o in ("SUBSCR_FAST_INDEX", "SUBSCR_FAST_VAR_INDEX"):
        t = ins.args[0]
        idx = ins.args[1]
        try:
            k = int(idx) + 1
            return f"{ins.result} = {t}[{k}]"
        except (ValueError, TypeError):
            return f"{ins.result} = {t}[{idx} + 1]"
    if o == "PATH_EXISTS":
        return f"{ins.result} = _luthon_fast_path_exists({ins.args[0]})"
    if o == "PATH_ISDIR":
        return f"{ins.result} = _luthon_fast_path_isdir({ins.args[0]})"
    if o == "PATH_BASENAME":
        return f"{ins.result} = _luthon_fast_path_basename({ins.args[0]})"
    if o == "PATH_DIRNAME":
        return f"{ins.result} = _luthon_fast_path_dirname({ins.args[0]})"
    if o == "PATH_GETSIZE":
        return f"{ins.result} = _luthon_fast_path_getsize({ins.args[0]})"
    if o == "PATH_JOIN":
        if len(ins.args) == 2:
            return f"{ins.result} = _luthon_fast_path_join2({ins.args[0]}, {ins.args[1]})"
        return f"{ins.result} = os.path.join({', '.join(str(a) for a in ins.args)})"
    if o == "GET_ATTR":
        return ins.result + " = " + ins.args[0] + "." + ins.args[1]
    if o == "SET_ATTR":
        return ins.args[0] + "." + ins.args[1] + " = " + ins.args[2]
    if o == "MAKE_CLASS":
        return ins.result + " = " + ins.args[0]
    if o == "STORE_SUBSCR":
        return "__luthon_set(" + ins.args[0] + ", " + ins.args[1] + ", " + ins.args[2] + ")"
    if o == "STORE_SUBSCR_DIRECT":
        t = ins.args[0]
        idx = ins.args[1]
        val = ins.args[2]
        return f"if rawget({t}, '_buf') or rawget({t}, '_py') then {t}[{idx}] = {val} else {t}[{idx} + 1] = {val} end"
    if o == "STORE_SUBSCR_FAST_LIST":
        t = ins.args[0]
        idx = ins.args[1]
        val = ins.args[2]
        try:
            k = int(idx) + 1
            return f"{t}[{k}] = {val}"
        except (ValueError, TypeError):
            return f"{t}[{idx} + 1] = {val}"
    if o == "LIST_REPEAT":
        return ins.result + " = list_repeat(" + ins.args[0] + ", " + ins.args[1] + ")"
    if o == "LIST_APPEND":
        return ins.args[0] + "[#" + ins.args[0] + "+1] = (" + ins.args[1] + " == nil and _G._luthon_none or " + ins.args[1] + ")"
    if o == "LIST_EXTEND":
        obj, seq = ins.args[0], ins.args[1]
        return f"for _i = 1, #{seq} do {obj}[#{obj} + 1] = {seq}[_i] end"
    if o == "STORE_SUBSCR_FAST_KEY":
        t, k, val = ins.args[0], ins.args[1], ins.args[2]
        return f"{t}[{k}] = ({val} == nil and _G._luthon_none or {val})"
    if o == "SUBSCR_FAST_KEY":
        return ins.result + " = " + ins.args[0] + "[" + ins.args[1] + "]"
    if o == "STR_FIND":
        if len(ins.args) == 2:
            s, sub = ins.args[0], ins.args[1]
            return f"{ins.result} = ((string.find({s}, {sub}, 1, true) or 0) - 1)"
        elif len(ins.args) == 3:
            s, sub, f = ins.args[0], ins.args[1], ins.args[2]
            init = f"(({f} < 0 and (#{s} + {f} + 1) or ({f} + 1)))"
            return f"{ins.result} = ((string.find({s}, {sub}, {init}, true) or 0) - 1)"
        args = ", ".join(str(a) for a in ins.args)
        return f"{ins.result} = _luthon_fast_str_find({args})"
    if o == "STR_INDEX":
        if len(ins.args) == 2:
            s, sub = ins.args[0], ins.args[1]
            return f"{ins.result} = ((string.find({s}, {sub}, 1, true) or error(\"ValueError: substring not found\", 0)) - 1)"
        elif len(ins.args) == 3:
            s, sub, f = ins.args[0], ins.args[1], ins.args[2]
            init = f"(({f} < 0 and (#{s} + {f} + 1) or ({f} + 1)))"
            return f"{ins.result} = ((string.find({s}, {sub}, {init}, true) or error(\"ValueError: substring not found\", 0)) - 1)"
        args = ", ".join(str(a) for a in ins.args)
        return f"{ins.result} = _luthon_fast_str_index({args})"
    if o == "SLICE_STR":
        s, l, u = ins.args[0], ins.args[1], ins.args[2]
        l_expr = "1" if l in ("nil", None) else f"({l} + 1)"
        u_expr = "" if u in ("nil", None) else f", {u}"
        return f"{ins.result} = string.sub({s}, {l_expr}{u_expr})"
    if o == "STR_JOIN":
        sep, seq = ins.args[0], ins.args[1]
        # Only reached when the separator is a proven string constant;
        # bytes separators stay on _luthon_fast_join.
        return f"{ins.result} = table.concat({seq}, {sep})"
    if o == "DICT_COUNTER_INC":
        d_name, k_name, step_val = ins.args[0], ins.args[1], ins.args[2]
        return f"{d_name}[{k_name}] = ({d_name}[{k_name}] or 0) + {step_val}"
    if o == "NEXT":
        return ins.result + " = " + ins.args[0] + "()"
    if o == "IMPORT":
        if len(ins.args) > 2 and ins.args[2]:
            return ins.args[0] + " = _luthon_import(\"" + ins.args[1] + "\", \"" + ins.args[2] + "\")"
        return ins.args[0] + " = _luthon_import(\"" + ins.args[1] + "\")"
    if o == "IMPORT_FROM":
        return ins.args[0] + " = _luthon_import_from(\"" + ins.args[1] + "\", \"" + ins.args[2] + "\")"
    if o == "MOVE":
        return ins.result + " = " + str(ins.args[0])
    if o == "SIMD_BLOCK":
        op_type = ins.args[0]
        if op_type == "daxpy":
            n, alpha, x, y = ins.args[1], ins.args[2], ins.args[3], ins.args[4]
            elem_t = ins.args[5] if len(ins.args) > 5 else "double"
            x_buf = f"(rawget({x}, '_buf') and rawget({x}, '_buf') or {x})"
            y_buf = f"(rawget({y}, '_buf') and rawget({y}, '_buf') or {y})"
            if elem_t == "float":
                return f"_simd_lib.luthon_simd_saxpy({n}, {alpha}, {x_buf}, {y_buf})"
            return f"if (rawget({x}, 'typecode') == 'f' or rawget({y}, 'typecode') == 'f') then _simd_lib.luthon_simd_saxpy({n}, {alpha}, {x_buf}, {y_buf}) else _simd_lib.luthon_simd_daxpy({n}, {alpha}, {x_buf}, {y_buf}) end"
        elif op_type == "vec_add":
            n, a, b, c = ins.args[1], ins.args[2], ins.args[3], ins.args[4]
            elem_t = ins.args[5] if len(ins.args) > 5 else "double"
            a_buf = f"(rawget({a}, '_buf') and rawget({a}, '_buf') or {a})"
            b_buf = f"(rawget({b}, '_buf') and rawget({b}, '_buf') or {b})"
            c_buf = f"(rawget({c}, '_buf') and rawget({c}, '_buf') or {c})"
            if elem_t == "float":
                return f"_simd_lib.luthon_simd_add_f32({c_buf}, {a_buf}, {b_buf}, {n})"
            return f"if (rawget({a}, 'typecode') == 'f' or rawget({b}, 'typecode') == 'f' or rawget({c}, 'typecode') == 'f') then _simd_lib.luthon_simd_add_f32({c_buf}, {a_buf}, {b_buf}, {n}) else _simd_lib.luthon_simd_add_f64({c_buf}, {a_buf}, {b_buf}, {n}) end"
        elif op_type == "dot":
            n, a, b = ins.args[1], ins.args[2], ins.args[3]
            elem_t = ins.args[4] if len(ins.args) > 4 else "double"
            a_buf = f"(rawget({a}, '_buf') and rawget({a}, '_buf') or {a})"
            b_buf = f"(rawget({b}, '_buf') and rawget({b}, '_buf') or {b})"
            res = ins.result or "s"
            if elem_t == "float":
                return f"{res} = _simd_lib.luthon_simd_dot_f32({n}, {a_buf}, {b_buf})"
            return f"if (rawget({a}, 'typecode') == 'f' or rawget({b}, 'typecode') == 'f') then {res} = _simd_lib.luthon_simd_dot_f32({n}, {a_buf}, {b_buf}) else {res} = _simd_lib.luthon_simd_dot_f64({n}, {a_buf}, {b_buf}) end"
        elif op_type == "euclidean":
            n, a, b = ins.args[1], ins.args[2], ins.args[3]
            elem_t = ins.args[4] if len(ins.args) > 4 else "double"
            a_buf = f"(rawget({a}, '_buf') and rawget({a}, '_buf') or {a})"
            b_buf = f"(rawget({b}, '_buf') and rawget({b}, '_buf') or {b})"
            res = ins.result or "s"
            if elem_t == "float":
                return f"{res} = _simd_lib.luthon_simd_euclidean_f32({n}, {a_buf}, {b_buf})"
            return f"if (rawget({a}, 'typecode') == 'f' or rawget({b}, 'typecode') == 'f') then {res} = _simd_lib.luthon_simd_euclidean_f32({n}, {a_buf}, {b_buf}) else {res} = _simd_lib.luthon_simd_euclidean_f64({n}, {a_buf}, {b_buf}) end"
    if o == "VEC_LOAD":
        arr = ins.args[0]
        idx = ins.args[1]
        elem_t = ins.args[3] if len(ins.args) > 3 else "f64"
        fn_name = "luthon_simd_v4df_load" if elem_t == "f64" else "luthon_simd_v8sf_load"
        buf = f"(rawget({arr}, '_buf') and rawget({arr}, '_buf') or {arr})"
        return f"{ins.result} = _simd_lib.{fn_name}({buf}, {idx})"
    if o == "VEC_STORE":
        arr = ins.args[0]
        idx = ins.args[1]
        val = ins.args[2]
        elem_t = ins.args[4] if len(ins.args) > 4 else "f64"
        fn_name = "luthon_simd_v4df_store" if elem_t == "f64" else "luthon_simd_v8sf_store"
        buf = f"(rawget({arr}, '_buf') and rawget({arr}, '_buf') or {arr})"
        return f"_simd_lib.{fn_name}({buf}, {idx}, {val})"
    if o == "VEC_BROADCAST":
        val = ins.args[0]
        elem_t = ins.args[2] if len(ins.args) > 2 else "f64"
        fn_name = "luthon_simd_v4df_broadcast" if elem_t == "f64" else "luthon_simd_v8sf_broadcast"
        return f"{ins.result} = _simd_lib.{fn_name}({val})"
    if o == "VEC_ADD":
        elem_t = ins.args[3] if len(ins.args) > 3 else "f64"
        fn_name = "luthon_simd_v4df_add" if elem_t == "f64" else "luthon_simd_v8sf_add"
        return f"{ins.result} = _simd_lib.{fn_name}({ins.args[0]}, {ins.args[1]})"
    if o == "VEC_SUB":
        elem_t = ins.args[3] if len(ins.args) > 3 else "f64"
        fn_name = "luthon_simd_v4df_sub" if elem_t == "f64" else "luthon_simd_v8sf_sub"
        return f"{ins.result} = _simd_lib.{fn_name}({ins.args[0]}, {ins.args[1]})"
    if o == "VEC_MUL":
        elem_t = ins.args[3] if len(ins.args) > 3 else "f64"
        fn_name = "luthon_simd_v4df_mul" if elem_t == "f64" else "luthon_simd_v8sf_mul"
        return f"{ins.result} = _simd_lib.{fn_name}({ins.args[0]}, {ins.args[1]})"
    if o == "VEC_FMA":
        elem_t = ins.args[4] if len(ins.args) > 4 else "f64"
        fn_name = "luthon_simd_v4df_fma" if elem_t == "f64" else "luthon_simd_v8sf_fma"
        return f"{ins.result} = _simd_lib.{fn_name}({ins.args[0]}, {ins.args[1]}, {ins.args[2]})"
    if o == "VEC_REDUCE_SUM":
        elem_t = ins.args[2] if len(ins.args) > 2 else "f64"
        fn_name = "luthon_simd_v4df_reduce_sum" if elem_t == "f64" else "luthon_simd_v8sf_reduce_sum"
        return f"{ins.result} = _simd_lib.{fn_name}({ins.args[0]})"
    return "-- " + o


def _get_ins_reads(ins):
    op = ins.op
    if op in ("TRY_BEGIN", "END_TRY", "TRY_BEGIN_HOISTED", "END_TRY_HOISTED", "WITH_BEGIN", "WITH_END"):
        return []
    reads = []
    if op == "LOAD":
        if ins.args:
            reads.append(str(ins.args[0]))
    elif op == "STORE":
        if len(ins.args) > 1 and isinstance(ins.args[1], str):
            reads.append(ins.args[1])
    elif op in ("BINOP", "BINOP_DIRECT", "CMP", "CMP_DIRECT"):
        if len(ins.args) > 1 and isinstance(ins.args[1], str):
            reads.append(ins.args[1])
        if len(ins.args) > 2 and isinstance(ins.args[2], str):
            reads.append(ins.args[2])
    elif op == "UNOP":
        if len(ins.args) > 1 and isinstance(ins.args[1], str):
            reads.append(ins.args[1])
    elif op in ("SUBSCR", "SUBSCR_FAST_INDEX", "SUBSCR_FAST_VAR_INDEX", "SUBSCR_FAST_KEY"):
        if len(ins.args) > 0 and isinstance(ins.args[0], str):
            reads.append(ins.args[0])
        if len(ins.args) > 1 and isinstance(ins.args[1], str):
            reads.append(ins.args[1])
    elif op == "SUBSCR_STORE":
        for a in ins.args:
            if isinstance(a, str):
                reads.append(a)
    elif op in ("SLICE_STR", "STR_FIND", "STR_INDEX"):
        for a in ins.args:
            if isinstance(a, str):
                reads.append(a)
    elif op in ("BYTE_CMP", "BYTE_SUBSCR"):
        s = ins.args[1]
        lower = ins.args[2]
        if isinstance(s, str):
            reads.append(s)
        if isinstance(lower, str):
            reads.append(lower)
    elif op == "IS_INSTANCE":
        val = ins.args[0]
        if isinstance(val, str):
            reads.append(val)
    elif op == "STR_JOIN":
        sep = ins.args[0]
        seq = ins.args[1]
        if isinstance(sep, str):
            reads.append(sep)
        if isinstance(seq, str):
            reads.append(seq)
    elif op in ("LIST_APPEND", "LIST_EXTEND"):
        for a in ins.args:
            if isinstance(a, str):
                reads.append(a)
    elif op == "CALL":
        for a in ins.args:
            if isinstance(a, str):
                reads.append(a)
    elif op in ("MAKE_LIST", "MAKE_TUPLE", "MAKE_2TUPLE", "MAKE_SET", "MAKE_DICT"):
        for a in ins.args:
            if isinstance(a, str):
                reads.append(a)
    elif op == "CELL_GET":
        if ins.args:
            reads.append(str(ins.args[0]))
    elif op == "CELL_SET":
        if len(ins.args) > 1 and isinstance(ins.args[1], str):
            reads.append(ins.args[1])
    else:
        for a in ins.args:
            if isinstance(a, str) and (a.startswith("_") or a.isidentifier()):
                reads.append(a)
    return reads


def _get_ins_writes(ins):
    writes = []
    if ins.result:
        writes.append(ins.result)
    if ins.op == "STORE" and ins.args:
        writes.append(str(ins.args[0]))
    elif ins.op == "CELL_SET" and ins.args:
        writes.append(str(ins.args[0]))
    return writes


def generate(module, sourcemap=None):
    dispatch_byte_tables = getattr(module, "dispatch_byte_tables", set()) or set()
    out = [
        "local _bit_band, _bit_bor, _bit_bxor, _bit_lshift, _bit_rshift = bit.band, bit.bor, bit.bxor, bit.lshift, bit.rshift",
        "local _math_floor, _math_abs, _math_min, _math_max = math.floor, math.abs, math.min, math.max",
        "local _table_insert, _table_concat, _string_sub = table.insert, table.concat, string.sub",
        "local _simd_lib = _G._luthon_simd_lib",
        "if _simd_lib == nil then",
        "  local _ok_ffi, _ffi = pcall(require, 'ffi')",
        "  if _ok_ffi and _ffi then",
        "    pcall(function()",
        "      _ffi.cdef[[",
        "        typedef struct { double v[4]; } luthon_v4df;",
        "        typedef struct { float  v[8]; } luthon_v8sf;",
        "        int         luthon_simd_get_vector_width(void);",
        "        const char* luthon_simd_get_backend_name(void);",
        "        luthon_v4df luthon_simd_v4df_load(const double *ptr, int64_t offset);",
        "        void        luthon_simd_v4df_store(double *ptr, int64_t offset, luthon_v4df val);",
        "        luthon_v4df luthon_simd_v4df_broadcast(double scalar);",
        "        luthon_v4df luthon_simd_v4df_add(luthon_v4df a, luthon_v4df b);",
        "        luthon_v4df luthon_simd_v4df_sub(luthon_v4df a, luthon_v4df b);",
        "        luthon_v4df luthon_simd_v4df_mul(luthon_v4df a, luthon_v4df b);",
        "        luthon_v4df luthon_simd_v4df_fma(luthon_v4df a, luthon_v4df b, luthon_v4df c);",
        "        double      luthon_simd_v4df_reduce_sum(luthon_v4df a);",
        "        void   luthon_simd_saxpy(size_t n, float alpha, const float *x, float *y);",
        "        void   luthon_simd_daxpy(size_t n, double alpha, const double *x, double *y);",
        "        void   luthon_simd_add_f64(double *out, const double *a, const double *b, size_t n);",
        "        void   luthon_simd_add_f32(float *out, const float *a, const float *b, size_t n);",
        "        double luthon_simd_dot_f64(size_t n, const double *x, const double *y);",
        "        float  luthon_simd_dot_f32(size_t n, const float *x, const float *y);",
        "        double luthon_simd_euclidean_f64(size_t n, const double *x, const double *y);",
        "        float  luthon_simd_euclidean_f32(size_t n, const float *x, const float *y);",
        "        void   luthon_simd_poly_eval_f64(size_t n, const double *x, double *out, const double *coeffs, size_t deg);",
        "        void   luthon_simd_poly_eval_f32(size_t n, const float *x, float *out, const float *coeffs, size_t deg);",
        "        void   luthon_simd_sin_f64(double *out, const double *x, size_t n);",
        "        void   luthon_simd_cos_f64(double *out, const double *x, size_t n);",
        "        void   luthon_simd_exp_f64(double *out, const double *x, size_t n);",
        "        void   luthon_simd_sqrt_f64(double *out, const double *x, size_t n);",
        "      ]]",
        "    end)",
        "    local _candidates = {}",
        "    local _env_lib = os.getenv(\"LUTHON_LIB\")",
        "    if _env_lib and _env_lib ~= '' then table.insert(_candidates, _env_lib) end",
        "    if _G.__LUTHON_LIB__ and _G.__LUTHON_LIB__ ~= '' then table.insert(_candidates, _G.__LUTHON_LIB__) end",
        "    table.insert(_candidates, 'src/luthon/native/libluthon.so')",
        "    table.insert(_candidates, './src/luthon/native/libluthon.so')",
        "    table.insert(_candidates, './libluthon.so')",
        "    table.insert(_candidates, 'libluthon.so')",
        "    local _info = debug.getinfo(1, 'S')",
        "    if _info and _info.source and _info.source:sub(1, 1) == '@' then",
        "      local _src_path = _info.source:sub(2)",
        "      local _dir = _src_path:match('(.*/)') or ''",
        "      table.insert(_candidates, _dir .. '../native/libluthon.so')",
        "      table.insert(_candidates, _dir .. 'libluthon.so')",
        "    end",
        "    for _, _p in ipairs(_candidates) do",
        "      if _p and _p ~= '' then",
        "        local _ok_l, _lib = pcall(_ffi.load, _p)",
        "        if _ok_l and _lib then _simd_lib = _lib; _G._luthon_simd_lib = _lib; break end",
        "      end",
        "    end",
        "  end",
        "end",
        "if _simd_lib == nil then",
        "  _simd_lib = {",
        "    luthon_simd_v4df_load = function(ptr, off) return {v = {ptr[off], ptr[off+1], ptr[off+2], ptr[off+3]}} end,",
        "    luthon_simd_v4df_store = function(ptr, off, val) ptr[off] = val.v[1]; ptr[off+1] = val.v[2]; ptr[off+2] = val.v[3]; ptr[off+3] = val.v[4] end,",
        "    luthon_simd_v4df_broadcast = function(s) return {v = {s, s, s, s}} end,",
        "    luthon_simd_v4df_add = function(a, b) return {v = {a.v[1]+b.v[1], a.v[2]+b.v[2], a.v[3]+b.v[3], a.v[4]+b.v[4]}} end,",
        "    luthon_simd_v4df_sub = function(a, b) return {v = {a.v[1]-b.v[1], a.v[2]-b.v[2], a.v[3]-b.v[3], a.v[4]-b.v[4]}} end,",
        "    luthon_simd_v4df_mul = function(a, b) return {v = {a.v[1]*b.v[1], a.v[2]*b.v[2], a.v[3]*b.v[3], a.v[4]*b.v[4]}} end,",
        "    luthon_simd_v4df_fma = function(a, b, c) return {v = {a.v[1]*b.v[1]+c.v[1], a.v[2]*b.v[2]+c.v[2], a.v[3]*b.v[3]+c.v[3], a.v[4]*b.v[4]+c.v[4]}} end,",
        "    luthon_simd_v4df_reduce_sum = function(a) return a.v[1]+a.v[2]+a.v[3]+a.v[4] end,",
        "    luthon_simd_daxpy = function(n, alpha, x, y) for i=0, n-1 do y[i] = alpha*x[i] + y[i] end end,",
        "    luthon_simd_saxpy = function(n, alpha, x, y) for i=0, n-1 do y[i] = alpha*x[i] + y[i] end end,",
        "    luthon_simd_add_f64 = function(out, a, b, n) for i=0, n-1 do out[i] = a[i] + b[i] end end,",
        "    luthon_simd_add_f32 = function(out, a, b, n) for i=0, n-1 do out[i] = a[i] + b[i] end end,",
        "    luthon_simd_dot_f64 = function(n, x, y) local s=0 for i=0, n-1 do s = s + x[i]*y[i] end return s end,",
        "    luthon_simd_dot_f32 = function(n, x, y) local s=0 for i=0, n-1 do s = s + x[i]*y[i] end return s end,",
        "    luthon_simd_euclidean_f64 = function(n, x, y) local s=0 for i=0, n-1 do local d=x[i]-y[i] s = s + d*d end return math.sqrt(s) end,",
        "    luthon_simd_euclidean_f32 = function(n, x, y) local s=0 for i=0, n-1 do local d=x[i]-y[i] s = s + d*d end return math.sqrt(s) end,",
        "    luthon_simd_poly_eval_f64 = function(n, x, out, coeffs, deg)",
        "      for i=0, n-1 do",
        "        local xi = x[i]",
        "        local p = coeffs[deg]",
        "        for k=deg-1, 0, -1 do p = p * xi + coeffs[k] end",
        "        out[i] = p",
        "      end",
        "    end,",
        "    luthon_simd_sin_f64 = function(out, x, n) for i=0, n-1 do out[i] = math.sin(x[i]) end end,",
        "    luthon_simd_cos_f64 = function(out, x, n) for i=0, n-1 do out[i] = math.cos(x[i]) end end,",
        "    luthon_simd_exp_f64 = function(out, x, n) for i=0, n-1 do out[i] = math.exp(x[i]) end end,",
        "    luthon_simd_sqrt_f64 = function(out, x, n) for i=0, n-1 do out[i] = math.sqrt(x[i]) end end,",
        "  }",
        "end",
    ]
    for tbl in sorted(dispatch_byte_tables):
        out.append(f"local _{tbl}_bytes = {{}}")
    dispatch_2tuple_fns = getattr(module, "dispatch_2tuple_fns", set()) or set()
    if dispatch_2tuple_fns:
        out.append("local _luthon_ret2 = {nil, nil}")
    fn_map = {fn.name: fn for fn in module.functions}
    _fnames = {f.name for f in module.functions}
    # hoist class tables for dotted method names and MAKE_CLASS statements
    classes = set()
    all_upvalues = set()
    for fn in module.functions:
        if "." in fn.name:
            classes.add(fn.name.split(".", 1)[0])
        if not getattr(fn, "is_nested", False):
            for uv in getattr(fn, "upvalues", []) or []:
                all_upvalues.add(uv)
        for b in fn.blocks:
            for ins in b.instrs:
                if ins.op == "MAKE_CLASS" and ins.args:
                    classes.add(ins.args[0])
    for c in sorted(classes):
        out.append(c + " = " + c + " or {}")
    builtins = {"len","range","print","list","round","math","os","sys","json","random","re","str","int","float","abs","min","max","sum","sorted","reversed","enumerate","zip","map","filter","any","all","bool","datetime","collections","itertools","functools","pathlib","string","base64","io","struct","hashlib","typing","site","tempfile","open","dataclasses","subprocess","ast","array","matrix","ffi","bit","set","frozenset","table","dict","bytes","type","_luthon_type","callable","issubclass","_luthon_anchor","_luthon_release_anchor","_luthon_is_anchored","isinstance","super","getattr","hasattr","setattr","delattr","iter","tuple","globals","locals","__name__","_simd_lib","repr","_luthon_add"}
    # Hoist module-level and cross-function locals that are captured as upvalues
    hoisted_set = set()
    if all_upvalues:
        hoisted = [uv for uv in sorted(all_upvalues) if uv not in builtins and uv not in classes]
        if hoisted:
            out.append("local " + ", ".join(hoisted))
            hoisted_set = set(hoisted)

    def _emit_func_lines(fn, fn_map, classes, builtins, _fnames, hoisted_set, sourcemap=None, indent="", is_anon=False, anon_res=None, base_line_offset=0):
        lines = []
        if is_anon:
            lines.append(f"{indent}{anon_res} = function(" + ", ".join(fn.params) + ")")
        elif "." in fn.name:
            prefix, meth = fn.name.split(".", 1)
            if meth in ("and", "break", "do", "else", "elseif", "end", "false", "for", "function", "goto", "if", "in", "local", "nil", "not", "or", "repeat", "return", "then", "true", "until", "while"):
                lines.append(f"{indent}{prefix}[\"{meth}\"] = function(" + ", ".join(fn.params) + ")")
            else:
                lines.append(f"{indent}{prefix}.{meth} = function(" + ", ".join(fn.params) + ")")
        elif fn.name == "main" and getattr(fn, "is_entry_point", False):
            lines.append(f"{indent}local function _luthon_module_entry(" + ", ".join(fn.params) + ")")
        elif fn.name == "main":
            lines.append(f"{indent}local function {fn.name}(" + ", ".join(fn.params) + ")")
        else:
            lines.append(f"{indent}function {fn.name}(" + ", ".join(fn.params) + ")")
        if getattr(fn, "upvalues", None):
            lines.append(f"{indent}  -- upvalues: " + ", ".join(fn.upvalues))

        _classes = set(classes)
        uv_set = set(getattr(fn, "upvalues", []) or [])
        param_set = set(fn.params or [])
        if fn.name == "main":
            locs = []
        else:
            locs = [l for l in fn.locals if l not in builtins and l not in _fnames and l not in _classes and l not in uv_set and l not in hoisted_set and l not in param_set]

        # Find tmps that belong exclusively to a try or with block using LCA
        try_stack = []
        tmp_paths = {}
        outside_tmps = set()
        for b in fn.blocks:
            for ins in b.instrs:
                if ins.op in ("TRY_BEGIN", "WITH_BEGIN"):
                    try_stack.append(ins)
                elif ins.op in ("END_TRY", "FINALLY_BEGIN", "WITH_END"):
                    if try_stack:
                        try_stack.pop()
                else:
                    ins_tmps = set()
                    if ins.result and (ins.result.startswith("_t") or ins.result.startswith("_r")):
                        ins_tmps.add(ins.result)
                    if ins.op == "STORE" and isinstance(ins.args[0], str) and (ins.args[0].startswith("_t") or ins.args[0].startswith("_r")):
                        ins_tmps.add(ins.args[0])
                    for a in ins.args:
                        if isinstance(a, str) and (a.startswith("_t") or a.startswith("_r")):
                            ins_tmps.add(a)
                        elif isinstance(a, (list, tuple)):
                            for item in a:
                                if isinstance(item, str) and (item.startswith("_t") or item.startswith("_r")):
                                    ins_tmps.add(item)
                    if not try_stack:
                        outside_tmps.update(ins_tmps)
                    else:
                        path = list(try_stack)
                        for t in ins_tmps:
                            if t not in tmp_paths:
                                tmp_paths[t] = []
                            tmp_paths[t].append(path)

        block_locals = {}
        for t, paths in tmp_paths.items():
            if t in outside_tmps:
                continue
            lca = paths[0]
            for p in paths[1:]:
                new_lca = []
                for x, y in zip(lca, p):
                    if x is y:
                        new_lca.append(x)
                    else:
                        break
                lca = new_lca
                if not lca:
                    break
            if lca:
                target_ins = lca[-1]
                target_id = id(target_ins)
                if target_id not in block_locals:
                    block_locals[target_id] = []
                block_locals[target_id].append(t)
            else:
                outside_tmps.add(t)

        try_exclusive_all = set()
        for b in fn.blocks:
            for ins in b.instrs:
                if ins.op in ("TRY_BEGIN", "WITH_BEGIN"):
                    tmps_for_ins = sorted(block_locals.get(id(ins), []))[:180]
                    ins.args = tmps_for_ins
                    try_exclusive_all.update(tmps_for_ins)

        total_var_count = len(locs) + len(getattr(fn, "tmps", []))
        if total_var_count > 100:
            try:
                from .optimizer import allocate_registers_function
                allocate_registers_function(fn)
                locs = [l for l in fn.locals if l not in builtins and l not in _fnames and l not in _classes and l not in uv_set and l not in hoisted_set and l not in param_set]
            except Exception:
                pass

        tmps = [t for t in getattr(fn, "tmps", []) if t not in locs and t not in param_set and t not in _classes and t not in try_exclusive_all]
        allvars = locs + tmps
        if allvars:
            for chunk_start in range(0, len(allvars), 80):
                chunk = allvars[chunk_start:chunk_start + 80]
                lines.append(f"{indent}  local " + ", ".join(chunk))

        # Loop-level try...except closure hoisting (Phase 31/NYI JIT Unlock)
        loop_blocks = set()
        try:
            from .optimizer import compute_cfg
            succs, preds = compute_cfg(fn)
            label_to_idx = {b.label: i for i, b in enumerate(fn.blocks)}
            for u, targets in succs.items():
                for v in targets:
                    if v in label_to_idx and label_to_idx[v] <= label_to_idx[u]:
                        loop_blocks.add(v)
                        loop_blocks.add(u)
                        queue = [u]
                        while queue:
                            curr = queue.pop(0)
                            for p in preds.get(curr, set()):
                                if p != v and p not in loop_blocks:
                                    loop_blocks.add(p)
                                    queue.append(p)
        except Exception:
            pass

        hoisted_closures = []
        closure_counter = 0
        from .ir import Instr
        from .debug import get_active_diary
        diary = get_active_diary()

        inside_catch = False
        catch_reads = set()
        catch_writes = set()
        for b in fn.blocks:
            for c_ins in b.instrs:
                if c_ins.op == "CATCH_BEGIN":
                    inside_catch = True
                elif c_ins.op in ("END_ALL_CATCH", "TRY_ELSE", "TRY_CLOSE"):
                    inside_catch = False
                elif inside_catch:
                    for r in _get_ins_reads(c_ins):
                        if r not in catch_writes:
                            catch_reads.add(r)
                    for w in _get_ins_writes(c_ins):
                        catch_writes.add(w)

        for b in fn.blocks:
            new_instrs = []
            idx = 0
            while idx < len(b.instrs):
                ins = b.instrs[idx]
                if ins.op == "TRY_BEGIN":
                    end_idx = None
                    nested_depth = 0
                    for j in range(idx + 1, len(b.instrs)):
                        if b.instrs[j].op == "TRY_BEGIN":
                            nested_depth += 1
                        elif b.instrs[j].op == "END_TRY":
                            if nested_depth == 0:
                                end_idx = j
                                break
                            else:
                                nested_depth -= 1
                    if end_idx is not None:
                        body_instrs = b.instrs[idx + 1 : end_idx]
                        has_cf = any(
                            ins.op in ("JUMP", "BRANCH", "BRANCH_NONE", "BRANCH_TRUE", "BRANCH_FALSE", "TRY_BREAK", "TRY_CONTINUE", "RETURN")
                            for ins in body_instrs
                        )
                        if not has_cf:
                            body_ins_ids = {id(b.instrs[k]) for k in range(idx, end_idx + 1)}
                            outside_reads = set()
                            for ob in fn.blocks:
                                for o_ins in ob.instrs:
                                    if id(o_ins) not in body_ins_ids:
                                        outside_reads.update(_get_ins_reads(o_ins))

                            fn_scope_vars = set(getattr(fn, "params", [])) | set(getattr(fn, "locals", []))
                            written_set = set()
                            all_writes = []
                            inputs = []
                            for bins in body_instrs:
                                reads = _get_ins_reads(bins)
                                for r in reads:
                                    if r not in written_set:
                                        if (r in fn_scope_vars or r.startswith("_t") or r.startswith("_r")) and r not in inputs:
                                            inputs.append(r)
                                writes = _get_ins_writes(bins)
                                for w in writes:
                                    written_set.add(w)
                                    all_writes.append(w)

                            outputs = []
                            for w in all_writes:
                                if (w in fn_scope_vars or w in outside_reads) and w not in outputs:
                                    outputs.append(w)

                            if not any(w in catch_reads for w in outputs):
                                closure_counter += 1
                                safe_fn_name = fn.name.replace(".", "_").replace("<", "_").replace(">", "_")
                                closure_name = f"_try_closure_{safe_fn_name}_{closure_counter}"
                                scoped_vars = [w for w in all_writes if w not in inputs and w not in outputs]
                                scoped_unique = []
                                for s in scoped_vars:
                                    if s not in scoped_unique:
                                        scoped_unique.append(s)
                                hoisted_closures.append((closure_name, inputs, outputs, scoped_unique, body_instrs))
                                new_instrs.append(Instr(op="TRY_BEGIN_HOISTED", args=[closure_name, inputs, outputs]))
                                new_instrs.append(Instr(op="END_TRY_HOISTED", args=[]))
                                if diary:
                                    diary.record_decision(
                                        fn.name,
                                        "TRY_BLOCK",
                                        "pcall",
                                        "static_module_closure",
                                        is_native=True,
                                        reason="Pure try block without control flow hoisted to static function to eliminate inner anonymous closure (FNEW)",
                                        line=ins.src_line,
                                        col=ins.src_col,
                                    )
                                idx = end_idx + 1
                                continue
                            else:
                                if diary:
                                    diary.record_decision(
                                        fn.name,
                                        "TRY_BLOCK",
                                        "pcall",
                                        "anonymous_closure",
                                        is_native=False,
                                        reason="Try block writes variables read in catch handler; kept closure unhoisted",
                                        line=ins.src_line,
                                        col=ins.src_col,
                                    )
                        else:
                            if diary:
                                diary.record_decision(
                                    fn.name,
                                    "TRY_BLOCK",
                                    "pcall",
                                    "anonymous_closure",
                                    is_native=False,
                                    reason="Try block contains non-local control flow; kept anonymous closure",
                                    line=ins.src_line,
                                    col=ins.src_col,
                                    suggestion="Refactor non-local jumps out of try block to unlock closure hoisting",
                                )
                new_instrs.append(ins)
                idx += 1
            b.instrs = new_instrs

        pre_lines = []
        for c_name, c_inputs, c_outputs, c_scoped, c_instrs in hoisted_closures:
            inputs_str = ", ".join(c_inputs)
            pre_lines.append(f"{indent}function {c_name}({inputs_str})")
            local_decls = [v for v in c_scoped if v not in c_inputs]
            if c_outputs:
                for out_v in c_outputs:
                    if out_v not in c_inputs and out_v not in local_decls:
                        local_decls.append(out_v)
            if local_decls:
                if len(local_decls) > 180:
                    local_decls = local_decls[:180]
                pre_lines.append(f"{indent}  local " + ", ".join(local_decls))
            for b_ins in c_instrs:
                pre_lines.append(f"{indent}  " + _emit(b_ins))
            if c_outputs:
                pre_lines.append(f"{indent}  return " + ", ".join(c_outputs))
            pre_lines.append(f"{indent}end")

        for b in fn.blocks:
            lines.append(f"{indent}  ::{b.label}::")
            has_simd_block = any(ins.op == "SIMD_BLOCK" for ins in b.instrs)
            for ins in b.instrs:
                if has_simd_block and ins.op in ("VEC_LOAD", "VEC_STORE", "VEC_BROADCAST", "VEC_FMA", "VEC_ADD", "VEC_SUB", "VEC_MUL", "VEC_REDUCE_SUM"):
                    continue
                if ins.op == "MAKE_FUNCTION" and ins.args and ins.args[0] in fn_map and getattr(fn_map[ins.args[0]], "is_nested", False):
                    child_fn = fn_map[ins.args[0]]
                    child_lines = _emit_func_lines(
                        child_fn, fn_map, classes, builtins, _fnames, hoisted_set,
                        sourcemap=sourcemap, indent=indent + "  ", is_anon=True, anon_res=ins.result,
                        base_line_offset=base_line_offset + len(pre_lines) + len(lines)
                    )
                    lines.extend(child_lines)
                else:
                    if (getattr(fn, "is_entry_point", False) or fn.name == "main") and ins.op == "RETURN":
                        for tbl in sorted(dispatch_byte_tables):
                            lines.append(f"{indent}  for _k, _v in pairs({tbl} or {{}}) do if type(_k) == 'string' and #_k == 1 then _{tbl}_bytes[string.byte(_k)] = _v end end; _G._{tbl}_bytes = _{tbl}_bytes")
                    gen_line = base_line_offset + len(pre_lines) + len(lines) + 1
                    if sourcemap is not None and getattr(ins, "src_line", 0) > 0:
                        src_file = sourcemap.file or (sourcemap.sources[0] if sourcemap.sources else "")
                        sourcemap.add(
                            gen_line=gen_line,
                            gen_col=len(indent) + 2,
                            src_line=ins.src_line,
                            src_col=getattr(ins, "src_col", 0),
                            src_file=src_file,
                        )
                    lines.append(f"{indent}  " + _emit(ins))
        if getattr(fn, "is_entry_point", False) or fn.name == "main":
            for tbl in sorted(dispatch_byte_tables):
                lines.append(f"{indent}  for _k, _v in pairs({tbl} or {{}}) do if type(_k) == 'string' and #_k == 1 then _{tbl}_bytes[string.byte(_k)] = _v end end; _G._{tbl}_bytes = _{tbl}_bytes")
        lines.append(f"{indent}end")
        return pre_lines + lines

    for fn in module.functions:
        if getattr(fn, "is_nested", False):
            continue
        fn_lines = _emit_func_lines(
            fn, fn_map, classes, builtins, _fnames, hoisted_set,
            sourcemap=sourcemap, base_line_offset=len(out)
        )
        out.extend(fn_lines)
    # Fixed-layout C-struct compilation (Phase 18)
    struct_classes = set()
    for s_name, s_cdef, s_fields in getattr(module, "native_structs", []):
        struct_classes.add(s_name)
        out.append(f"ffi.cdef[[\n{s_cdef}\n]]")
        out.append(f"local {s_name}_mt = {{ __index = {s_name} }}")
        out.append(f"pcall(function() ffi.metatype('{s_name}_t', {s_name}_mt) end)")
        init_args = ", ".join(s_fields)
        init_assigns = " ".join([f"inst.{f} = {f} or 0;" for f in s_fields])
        out.append(f"setmetatable({s_name}, {{__call = function(cls, {init_args}) local inst = ffi.new('{s_name}_t'); {init_assigns} return inst end}})")

    for c in sorted(classes):
        if c in struct_classes:
            continue
        out.append(c + ".__index = " + c)
        out.append(c + ".__name__ = '" + c + "'")
        out.append(c + ".__name = '" + c + "'")

        # Statically decide whether this class's inheritance chain can carry
        # properties; only then does __newindex need to probe for descriptors.
        class_props = getattr(module, "class_props", None) or {}
        class_bases = getattr(module, "class_bases", None) or {}

        def _chain_has_props(name, _seen=None):
            if _seen is None:
                _seen = set()
            if name in _seen:
                return False
            _seen.add(name)
            if class_props.get(name):
                return True
            base = class_bases.get(name)
            if base is None:
                # no recorded base -> inherits object only
                return False
            if base == "":
                # dynamic/unknown base -> be conservative
                return True
            if base not in class_props and base not in class_bases and base != "object":
                # imported/prelude base we cannot inspect -> be conservative
                return True
            return _chain_has_props(base, _seen)

        if _chain_has_props(c):
            newindex_body = (
                "local sa = rawget(inst, '__setattr__'); "
                "if sa == nil then sa = _luthon_class_get(" + c + ", '__setattr__') end; "
                "if type(sa) == 'function' then sa(inst, k, v) "
                "else "
                "local prop = nil; "
                "prop = _luthon_class_get(" + c + ", k); "
                "if type(prop) == 'table' and type(prop.__set__) == 'function' then prop:__set__(inst, v) "
                "else rawset(inst, k, v) end "
                "end; "
            )
        else:
            newindex_body = (
                "local sa = rawget(inst, '__setattr__'); "
                "if sa == nil then sa = _luthon_class_get(" + c + ", '__setattr__') end; "
                "if type(sa) == 'function' then sa(inst, k, v) else rawset(inst, k, v) end; "
            )
        mt_setup = (
            c + ".__instance_mt = {__index = function(inst, k) "
            "if k == '__class__' then return rawget(inst, '__class__') end; "
            "local ga = rawget(inst, '__getattribute__'); "
            "if ga == nil then ga = _luthon_class_get(" + c + ", '__getattribute__') end; "
            "if type(ga) == 'function' then return ga(inst, k) end; "
            "local v = rawget(inst, k); if v ~= nil then return v end; "
            "local cv = rawget(" + c + ", k); "
            "if cv == nil then cv = _luthon_class_get(" + c + ", k) end; "
            "if type(cv) == 'function' then "
            "local bound = _luthon_bind_method and _luthon_bind_method(cv, inst) or nil; "
            "if bound == nil then bound = function(a, ...) if a == inst then return cv(...) else return cv(inst, ...) end end end; "
            "rawset(inst, k, bound); "
            "return bound end; "
            "if type(cv) == 'table' and type(cv.__get__) == 'function' then return cv:__get__(inst, " + c + ") end; "
            "if cv ~= nil then return cv end; "
            "local py = rawget(inst, '_py'); if py ~= nil then local ok, res = pcall(_luthon_py_get, py, k); if ok and res ~= nil then return res end end; "
            "local g = rawget(inst, '__getattr__'); "
            "if g == nil then g = _luthon_class_get(" + c + ", '__getattr__') end; "
            "if type(g) == 'function' then return g(inst, k) end; "
            "return nil end, "
            "__newindex = function(inst, k, v) "
            + newindex_body +
            "local py = rawget(inst, '_py'); if py ~= nil then pcall(_luthon_py_set, py, k, v) end end, "
            "__tostring = function(inst) "
            "local s = inst.__str__; if type(s) == 'function' then return s(inst) end; "
            "local r = inst.__repr__; if type(r) == 'function' then return r(inst) end; "
            "local cls = rawget(inst, '__class__'); "
            "local name = cls and (cls.__name__ or rawget(cls, '__name__')) or '" + c + "'; "
            "return '<' .. tostring(name) .. ' object>' end, "
            "__eq = function(a, b) "
            "local eq = type(a) == 'table' and a.__eq__; "
            "if type(eq) == 'function' then return eq(a, b) end; "
            "return rawequal(a, b) end}"
        )
        out.append(mt_setup)
        call_body = (
            "local self; "
            "if (rawget(" + c + ", '__new__') and not (type(" + c + ".__new__) == 'table' and rawget(" + c + ".__new__, '_py'))) or "
            "(" + c + ".__new__ and not (type(" + c + ".__new__) == 'table' and rawget(" + c + ".__new__, '_py')) and " + c + ".__new__ ~= (rawget(_G, 'object') and _G.object.__new__)) then "
            "self = " + c + ".__new__(" + c + ", ...) "
            "else "
            "self = setmetatable({__class__ = " + c + "}, " + c + ".__instance_mt) "
            "end; "
            "if type(self) == 'table' and " + c + ".__init__ then " + c + ".__init__(self, ...) end; "
            "return self"
        )
        cls_mt = "{__index = function(t, k) local b = rawget(t, '__base__'); return b and b[k] end, __call = function(cls, ...) " + call_body + " end}"
        out.append("setmetatable(" + c + ", " + cls_mt + ")")
    return "\n".join(out) + "\n"


def generate_with_sourcemap(module, filename=""):
    from .sourcemap import SourceMap
    sm = SourceMap(file=filename, sources=[filename] if filename else [])
    code = generate(module, sourcemap=sm)
    return code, sm
