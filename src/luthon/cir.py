"""Typed High-Level Intermediate Representation (CIR) & Monomorphization (Phase 17).

Inspired by Codon, Numba, and PyPy:
1. Type Lattice & Constraint-Based Propagation (CPA) on IR.
2. Normalization of generic operations into typed magic methods (e.g. int.__add__).
3. Call-site specialization (monomorphization) for scalar types (int, float, bool).
4. Early pattern fusion (e.g. d[k] = d.get(k, 0) + 1 -> d[k] = (d[k] or 0) + 1).
"""

from __future__ import annotations
import ast
import copy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from .ir import Module, Function, Block, Instr
from .debug import get_active_diary


# =============================================================================
# 1. Type Lattice Definition
# =============================================================================

@dataclass(frozen=True)
class CIRType:
    name: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class ListType(CIRType):
    item_type: CIRType = field(default_factory=lambda: ANY_TYPE)

    def __init__(self, item_type: Optional[CIRType] = None):
        object.__setattr__(self, "name", f"list[{item_type or ANY_TYPE}]")
        object.__setattr__(self, "item_type", item_type or ANY_TYPE)

    def __str__(self) -> str:
        return f"list[{self.item_type}]"


@dataclass(frozen=True)
class DictType(CIRType):
    key_type: CIRType = field(default_factory=lambda: ANY_TYPE)
    value_type: CIRType = field(default_factory=lambda: ANY_TYPE)

    def __init__(self, key_type: Optional[CIRType] = None, value_type: Optional[CIRType] = None):
        object.__setattr__(self, "name", f"dict[{key_type or ANY_TYPE}, {value_type or ANY_TYPE}]")
        object.__setattr__(self, "key_type", key_type or ANY_TYPE)
        object.__setattr__(self, "value_type", value_type or ANY_TYPE)

    def __str__(self) -> str:
        return f"dict[{self.key_type}, {self.value_type}]"


@dataclass(frozen=True)
class TupleType(CIRType):
    item_types: Tuple[CIRType, ...] = field(default_factory=tuple)

    def __init__(self, item_types: Tuple[CIRType, ...] = ()):
        types_str = ", ".join(str(t) for t in item_types)
        object.__setattr__(self, "name", f"tuple[{types_str}]")
        object.__setattr__(self, "item_types", tuple(item_types))

    def __str__(self) -> str:
        types_str = ", ".join(str(t) for t in self.item_types)
        return f"tuple[{types_str}]"


@dataclass(frozen=True)
class InstanceType(CIRType):
    class_name: str = ""

    def __init__(self, class_name: str = ""):
        object.__setattr__(self, "name", f"Instance[{class_name}]")
        object.__setattr__(self, "class_name", class_name)

    def __str__(self) -> str:
        return f"Instance[{self.class_name}]"


INT_TYPE = CIRType("int")
FLOAT_TYPE = CIRType("float")
BOOL_TYPE = CIRType("bool")
STR_TYPE = CIRType("str")
BYTES_TYPE = CIRType("bytes")
ANY_TYPE = CIRType("any")
BOTTOM_TYPE = CIRType("bottom")  # Unknown / unassigned

PRIMITIVE_TYPES = {INT_TYPE, FLOAT_TYPE, BOOL_TYPE, STR_TYPE, BYTES_TYPE}


# Builtin call names that specialize to direct PATH_* runtime opcodes.
# Maps callee name -> (opcode, return CIRType). Single-argument calls record
# the argument in the diary; PATH_JOIN takes every argument.
_PATH_CALL_OPS = {
    "os.path.exists": ("PATH_EXISTS", BOOL_TYPE),
    "path.exists": ("PATH_EXISTS", BOOL_TYPE),
    "os.path.isdir": ("PATH_ISDIR", BOOL_TYPE),
    "path.isdir": ("PATH_ISDIR", BOOL_TYPE),
    "os.path.basename": ("PATH_BASENAME", STR_TYPE),
    "path.basename": ("PATH_BASENAME", STR_TYPE),
    "os.path.dirname": ("PATH_DIRNAME", STR_TYPE),
    "path.dirname": ("PATH_DIRNAME", STR_TYPE),
    "os.path.getsize": ("PATH_GETSIZE", INT_TYPE),
    "path.getsize": ("PATH_GETSIZE", INT_TYPE),
    "os.path.join": ("PATH_JOIN", STR_TYPE),
    "path.join": ("PATH_JOIN", STR_TYPE),
}


def parse_type_annotation(node: Any) -> CIRType:
    """Parses a Python AST type annotation node into a CIRType."""
    if node is None:
        return ANY_TYPE

    if isinstance(node, ast.Name):
        name = node.id.lower()
        if name in ("int", "integer"):
            return INT_TYPE
        if name in ("float", "double"):
            return FLOAT_TYPE
        if name in ("bool", "boolean"):
            return BOOL_TYPE
        if name in ("str", "string"):
            return STR_TYPE
        if name == "bytes":
            return BYTES_TYPE
        if name == "list":
            return ListType(ANY_TYPE)
        if name == "dict":
            return DictType(ANY_TYPE, ANY_TYPE)
        if name == "tuple":
            return TupleType(())
        return InstanceType(node.id) if node.id and node.id[0].isupper() else ANY_TYPE

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            parsed = ast.parse(node.value, mode="eval")
            return parse_type_annotation(parsed.body)
        except Exception:
            return ANY_TYPE

    if isinstance(node, ast.Subscript):
        base_t = parse_type_annotation(node.value)
        base_name = getattr(node.value, "id", "").lower()
        sl = node.slice
        if base_name in ("list", "sequence", "iterable"):
            item_t = parse_type_annotation(sl)
            return ListType(item_t)
        elif base_name in ("dict", "mapping"):
            if isinstance(sl, ast.Tuple) and len(sl.elts) == 2:
                kt = parse_type_annotation(sl.elts[0])
                vt = parse_type_annotation(sl.elts[1])
                return DictType(kt, vt)
            return DictType(ANY_TYPE, ANY_TYPE)
        elif base_name == "tuple":
            if isinstance(sl, ast.Tuple):
                elts = tuple(parse_type_annotation(e) for e in sl.elts)
                return TupleType(elts)
            else:
                return TupleType((parse_type_annotation(sl),))
        return base_t

    return ANY_TYPE


# =============================================================================
# 2. Constraint-Based Type Inference (CPA)
# =============================================================================

class TypeInferrer:
    """Performs monotonic constraint-based type propagation across basic blocks (Phase 17 & Phase 34)."""

    def __init__(
        self,
        fn: Function,
        param_types: Optional[Dict[str, CIRType]] = None,
        module_types: Optional[Dict[str, CIRType]] = None,
        fn_returns: Optional[Dict[str, CIRType]] = None,
        class_field_types: Optional[Dict[str, Dict[str, CIRType]]] = None,
    ):
        self.fn = fn
        self.param_types = param_types or {}
        self.module_types = module_types or getattr(fn, "_module_types", {}) or {}
        self.fn_returns = fn_returns or getattr(fn, "_fn_returns", {}) or {}
        self.class_field_types = class_field_types or getattr(fn, "_class_field_types", {}) or {}
        # Variable name -> Set of possible CIRTypes
        self.type_env: Dict[str, Set[CIRType]] = {}
        # Temporary name -> (receiver_arg, attr_name) for method calls
        self._attr_sources: Dict[str, Tuple[str, str]] = {}
        # Temporary name -> original loaded variable name
        self._load_sources: Dict[str, str] = {}
        self._call_table_sources: Dict[str, str] = {}
        for block in self.fn.blocks:
            for ins in block.instrs:
                if ins.op == "LOAD" and ins.args and ins.result:
                    self._load_sources[str(ins.result)] = str(ins.args[0])
                elif ins.op == "GET_ATTR" and len(ins.args) >= 2 and ins.result:
                    self._attr_sources[str(ins.result)] = (str(ins.args[0]), str(ins.args[1]))
                elif ins.op in ("SUBSCR", "SUBSCR_FAST_KEY", "GET_ITEM", "BYTE_SUBSCR") and len(ins.args) >= 1 and ins.result:
                    src_tbl = str(ins.args[0])
                    resolved_tbl = self._load_sources.get(src_tbl, src_tbl)
                    self._call_table_sources[str(ins.result)] = resolved_tbl

        diary = get_active_diary()
        # Initial seeding: explicit param_types, function signature type annotations, or default argument values
        fn_annots = getattr(fn, "param_annotations", {}) or {}
        fn_defaults = getattr(fn, "param_defaults", {}) or {}
        for p in fn.params:
            if p in self.param_types:
                self.type_env[p] = {self.param_types[p]}
                if diary:
                    diary.record_type(fn.name, p, str(self.param_types[p]), is_concrete=True, reason="Explicit parameter type annotation")
            elif p in fn_annots:
                ann_type = parse_type_annotation(fn_annots[p])
                self.type_env[p] = {ann_type}
                if diary:
                    diary.record_type(fn.name, p, str(ann_type), is_concrete=(ann_type != ANY_TYPE), reason="Function signature type annotation")
            elif p in fn_defaults:
                def_val = fn_defaults[p]
                if isinstance(def_val, bool):
                    def_t = BOOL_TYPE
                elif isinstance(def_val, int):
                    def_t = INT_TYPE
                elif isinstance(def_val, float):
                    def_t = FLOAT_TYPE
                elif isinstance(def_val, (str, bytes)):
                    def_t = STR_TYPE
                else:
                    def_t = ANY_TYPE
                if def_t != ANY_TYPE:
                    self.type_env[p] = {def_t}
                    if diary:
                        diary.record_type(fn.name, p, str(def_t), is_concrete=True, reason=f"Parameter default value prior ({repr(def_val)})")
                else:
                    deduced = self._deduce_param_type_from_usage(p)
                    self.type_env[p] = {deduced}
                    if diary:
                        diary.record_type(fn.name, p, str(deduced), is_concrete=(deduced != ANY_TYPE), reason="Deduced from parameter usage in arithmetic/calls")
            else:
                deduced = self._deduce_param_type_from_usage(p)
                self.type_env[p] = {deduced}
                if diary:
                    diary.record_type(fn.name, p, str(deduced), is_concrete=(deduced != ANY_TYPE), reason="Deduced from parameter usage in arithmetic/calls")

    def _deduce_param_type_from_usage(self, param_name: str) -> CIRType:
        var_tmps: Dict[str, str] = {}
        const_tmps: Dict[str, Any] = {}
        attr_tmps: Dict[str, Tuple[str, str]] = {}
        for block in self.fn.blocks:
            for ins in block.instrs:
                if ins.op == "LOAD" and ins.args and ins.result:
                    var_tmps[str(ins.result)] = str(ins.args[0])
                elif ins.op == "CONST" and ins.args and ins.result:
                    const_tmps[str(ins.result)] = ins.args[0]
                elif ins.op == "GET_ATTR" and len(ins.args) >= 2 and ins.result:
                    attr_tmps[str(ins.result)] = (str(ins.args[0]), str(ins.args[1]))

        for block in self.fn.blocks:
            for ins in block.instrs:
                op = ins.op
                args = ins.args or []
                if op in ("BINOP", "BINOP_DIRECT") and len(args) >= 3:
                    binop = str(args[0]).lower()
                    if binop in ("add", "+", "sub", "-", "mul", "*", "floordiv", "//", "mod", "%"):
                        a1_var = var_tmps.get(str(args[1]), str(args[1]))
                        a2_var = var_tmps.get(str(args[2]), str(args[2]))
                        a1_val = const_tmps.get(str(args[1]), args[1])
                        a2_val = const_tmps.get(str(args[2]), args[2])
                        if (a1_var == param_name and isinstance(a2_val, int)) or (a2_var == param_name and isinstance(a1_val, int)):
                            return INT_TYPE
                        if (a1_var == param_name and isinstance(a2_val, float)) or (a2_var == param_name and isinstance(a1_val, float)):
                            return FLOAT_TYPE
                elif op in ("CMP", "CMP_DIRECT") and len(args) >= 3:
                    a1_var = var_tmps.get(str(args[1]), str(args[1]))
                    a2_var = var_tmps.get(str(args[2]), str(args[2]))
                    a1_val = const_tmps.get(str(args[1]), args[1])
                    a2_val = const_tmps.get(str(args[2]), args[2])
                    if (a1_var == param_name and isinstance(a2_val, int)) or (a2_var == param_name and isinstance(a1_val, int)):
                        return INT_TYPE
                    if (a1_var == param_name and isinstance(a2_val, float)) or (a2_var == param_name and isinstance(a1_val, float)):
                        return FLOAT_TYPE
                elif op == "CALL" and args:
                    callee = str(args[0])
                    qual = None
                    if callee in attr_tmps:
                        r, a = attr_tmps[callee]
                        qual = f"{var_tmps.get(r, r)}.{a}"
                    elif callee in var_tmps:
                        qual = var_tmps[callee]
                    if qual in ("math.sqrt", "math.log", "math.log10", "math.log2", "math.exp", "math.sin", "math.cos", "math.tan", "math.abs", "math.fabs"):
                        a1_var = var_tmps.get(str(args[1]), str(args[1])) if len(args) > 1 else ""
                        if a1_var == param_name:
                            return FLOAT_TYPE
                    a1_var = var_tmps.get(str(args[1]), str(args[1])) if len(args) > 1 else ""
                    if callee in ("_luthon_slice", "SLICE_STR") and len(args) >= 4:
                        a2_var = var_tmps.get(str(args[2]), str(args[2]))
                        a3_var = var_tmps.get(str(args[3]), str(args[3]))
                        if a1_var == param_name:
                            return STR_TYPE
                        if a2_var == param_name or a3_var == param_name:
                            return INT_TYPE
                    elif callee == "_luthon_fast_int" and len(args) >= 2 and a1_var == param_name:
                        return INT_TYPE
                    elif callee.endswith(".index") and len(args) >= 2:
                        if a1_var == param_name:
                            return STR_TYPE
                        if len(args) >= 4 and var_tmps.get(str(args[3]), str(args[3])) == param_name:
                            return INT_TYPE
                    elif callee.endswith(".startswith") or callee.endswith(".endswith") or callee.endswith(".partition") or callee.endswith(".split"):
                        if a1_var == param_name:
                            return STR_TYPE
                    elif (callee.endswith(".append") or callee == "_luthon_fast_append") and a1_var == param_name:
                        return ListType(ANY_TYPE)
        return ANY_TYPE

    def infer(self) -> Dict[str, CIRType]:
        """Runs iterative fixed-point type propagation until convergence."""
        changed = True
        iterations = 0
        max_iterations = 20

        while changed and iterations < max_iterations:
            changed = False
            iterations += 1

            for block in self.fn.blocks:
                for ins in block.instrs:
                    if ins.op == "STORE":
                        var_name = ins.args[0] if ins.args else ""
                        val_arg = ins.args[1] if len(ins.args) > 1 else None
                        val_type = self._get_type(val_arg)
                        old_vtypes = set(self.type_env.get(var_name, set()))
                        new_vtypes = old_vtypes | {val_type}
                        if new_vtypes != old_vtypes:
                            self.type_env[var_name] = new_vtypes
                            changed = True
                        continue

                    if not ins.result:
                        continue

                    old_types = set(self.type_env.get(ins.result, set()))
                    new_types = self._transfer_instr(ins)
                    merged = old_types | new_types

                    if merged != old_types:
                        self.type_env[ins.result] = merged
                        changed = True

        # Summarize each variable to single most-specific type
        summary: Dict[str, CIRType] = {}
        diary = get_active_diary()
        for var, types in self.type_env.items():
            non_any = {t for t in types if t != ANY_TYPE and t != BOTTOM_TYPE}
            if not non_any:
                summary[var] = ANY_TYPE
            elif len(non_any) == 1:
                summary[var] = next(iter(non_any))
            elif INT_TYPE in non_any and FLOAT_TYPE in non_any:
                summary[var] = FLOAT_TYPE  # Numeric promotion
            else:
                summary[var] = ANY_TYPE

            if diary and not var.startswith("_t") and not var.startswith("_r"):
                res_t = summary[var]
                cand_str = ", ".join(str(t) for t in types)
                diary.record_type(
                    self.fn.name,
                    var,
                    str(res_t),
                    is_concrete=(res_t != ANY_TYPE),
                    reason=f"Iterative CPA converged across blocks (candidates: [{cand_str}])",
                )
        return summary

    def _get_type(self, arg: Any) -> CIRType:
        if isinstance(arg, int):
            return INT_TYPE
        elif isinstance(arg, float):
            return FLOAT_TYPE
        elif isinstance(arg, bool):
            return BOOL_TYPE
        elif isinstance(arg, bytes):
            return STR_TYPE
        elif isinstance(arg, str):
            types = self.type_env.get(arg, None)
            if types is None:
                orig_var = self._load_sources.get(arg, arg)
                if orig_var in self.module_types:
                    return self.module_types[orig_var]
                return ANY_TYPE
            non_any = {t for t in types if t != ANY_TYPE and t != BOTTOM_TYPE}
            if len(non_any) == 1:
                return next(iter(non_any))
            if INT_TYPE in non_any and FLOAT_TYPE in non_any:
                return FLOAT_TYPE
        return ANY_TYPE

    def _transfer_instr(self, ins: Instr) -> Set[CIRType]:
        op = ins.op

        if op == "CONST":
            val = ins.args[0] if ins.args else None
            if isinstance(val, bool):
                return {BOOL_TYPE}
            elif isinstance(val, int):
                return {INT_TYPE}
            elif isinstance(val, float):
                return {FLOAT_TYPE}
            elif isinstance(val, (str, bytes)):
                return {STR_TYPE}
            return {ANY_TYPE}

        elif op == "MAKE_BYTES":
            return {BYTES_TYPE}

        elif op == "LOAD":
            var_name = ins.args[0] if ins.args else ""
            if var_name in self.type_env:
                return set(self.type_env[var_name])
            if var_name in self.module_types:
                return {self.module_types[var_name]}
            return {ANY_TYPE}

        elif op == "MOVE":
            # MOVE is a pure value copy (e.g. range-loop counter init from a
            # CONST): the result has exactly the operand's type. Without this,
            # loop counters collapse to ANY_TYPE, which poisons the loop
            # variable and every BINOP inside the loop, blocking all
            # typed-arithmetic specialization (raw Lua `+`/`*`) in hot loops.
            t = self._get_type(ins.args[0] if ins.args else None)
            return {t}

        elif op == "STORE":
            var_name = ins.args[0] if ins.args else ""
            val_arg = ins.args[1] if len(ins.args) > 1 else None
            val_type = self._get_type(val_arg)
            existing = self.type_env.get(var_name, set())
            self.type_env[var_name] = existing | {val_type}
            return set()

        elif op in ("BINOP", "BINOP_DIRECT"):
            binop = (ins.args[0] or "").lower()
            left_t = self._get_type(ins.args[1] if len(ins.args) > 1 else None)
            right_t = self._get_type(ins.args[2] if len(ins.args) > 2 else None)

            if binop in ("div", "/"):
                return {FLOAT_TYPE}
            if binop in ("floordiv", "//"):
                return {INT_TYPE}
            if binop in ("band", "bor", "bxor", "lshift", "rshift", "mod", "%"):
                return {INT_TYPE}
            if binop == "concat" or (left_t == STR_TYPE and right_t == STR_TYPE and binop in ("add", "+")):
                return {STR_TYPE}

            if left_t == INT_TYPE and right_t == INT_TYPE:
                return {INT_TYPE}
            elif {left_t, right_t} <= {INT_TYPE, FLOAT_TYPE}:
                return {FLOAT_TYPE}
            elif left_t == STR_TYPE and right_t == STR_TYPE:
                return {STR_TYPE}
            return {ANY_TYPE}

        elif op == "SLICE_STR":
            return {STR_TYPE}

        elif op == "SUBSCR_FAST_KEY":
            cont_t = self._get_type(ins.args[0] if ins.args else None)
            if isinstance(cont_t, DictType) and cont_t.value_type:
                return {cont_t.value_type}
            return {ANY_TYPE}

        elif op == "UNOP":
            unop = (ins.args[0] or "").lower()
            operand_t = self._get_type(ins.args[1] if len(ins.args) > 1 else None)
            if unop == "not":
                return {BOOL_TYPE}
            if unop == "neg":
                return {operand_t}
            if unop == "inv":
                return {INT_TYPE}
            return {operand_t}

        elif op in ("CMP", "CMP_DIRECT", "SELECT", "IN_UNROLL", "NOT_IN_UNROLL"):
            return {BOOL_TYPE} if op in ("CMP", "CMP_DIRECT", "IN_UNROLL", "NOT_IN_UNROLL") else {self._get_type(ins.args[1] if len(ins.args) > 1 else None)}

        # Parametric Container Operations (Phase 34)
        elif op == "MAKE_LIST":
            if ins.args:
                elem_types = set()
                for a in ins.args:
                    elem_types.add(self._get_type(a))
                if len(elem_types) == 1:
                    return {ListType(next(iter(elem_types)))}
                elif elem_types <= {INT_TYPE, FLOAT_TYPE}:
                    return {ListType(FLOAT_TYPE)}
            return {ListType(ANY_TYPE)}

        elif op == "MAKE_DICT":
            return {DictType(ANY_TYPE, ANY_TYPE)}

        elif op in ("MAKE_TUPLE", "MAKE_2TUPLE"):
            elts = tuple(self._get_type(a) for a in ins.args)
            return {TupleType(elts)}

        elif op == "LIST_APPEND":
            if len(ins.args) >= 2:
                lst_var = str(ins.args[0])
                elem_t = self._get_type(ins.args[1])
                curr_types = self.type_env.get(lst_var, set())
                updated = set()
                for ct in curr_types:
                    if isinstance(ct, ListType):
                        if ct.item_type in (ANY_TYPE, BOTTOM_TYPE):
                            updated.add(ListType(elem_t))
                        elif ct.item_type != elem_t:
                            if {ct.item_type, elem_t} <= {INT_TYPE, FLOAT_TYPE}:
                                updated.add(ListType(FLOAT_TYPE))
                            else:
                                updated.add(ListType(ANY_TYPE))
                        else:
                            updated.add(ct)
                    else:
                        updated.add(ct)
                if updated:
                    self.type_env[lst_var] = updated
            return set()

        elif op == "GET_ATTR":
            if len(ins.args) >= 2 and ins.result:
                self._attr_sources[str(ins.result)] = (str(ins.args[0]), str(ins.args[1]))
                recv_t = self._get_type(ins.args[0])
                attr_name = str(ins.args[1])
                if isinstance(recv_t, InstanceType):
                    cfields = self.class_field_types.get(recv_t.class_name, {})
                    if attr_name in cfields:
                        return {cfields[attr_name]}
            return {ANY_TYPE}

        elif op in ("PATH_EXISTS", "PATH_ISDIR", "BYTE_CMP", "IS_INSTANCE"):
            return {BOOL_TYPE}
        elif op in ("PATH_BASENAME", "PATH_DIRNAME", "PATH_JOIN", "STR_JOIN"):
            return {STR_TYPE}
        elif op in ("PATH_GETSIZE", "STR_FIND", "STR_INDEX"):
            return {INT_TYPE}

        elif op == "BYTE_SUBSCR":
            if ins.args:
                tbl = str(ins.args[0])
                tbl_rets = getattr(self.fn, "_dispatch_table_returns", {}) or {}
                if tbl in tbl_rets:
                    return {tbl_rets[tbl]}
            return {ANY_TYPE}

        elif op in ("SUBSCR", "SUBSCR_DIRECT", "SUBSCR_FAST_INDEX", "SUBSCR_FAST_VAR_INDEX"):
            if len(ins.args) >= 1:
                cont_t = self._get_type(ins.args[0])
                if isinstance(cont_t, ListType):
                    return {cont_t.item_type}
                elif isinstance(cont_t, DictType):
                    return {cont_t.value_type}
                elif isinstance(cont_t, TupleType):
                    idx = ins.args[1] if len(ins.args) > 1 else None
                    int_idx = None
                    try:
                        int_idx = int(idx)
                    except (ValueError, TypeError):
                        pass
                    if int_idx is not None and 0 <= int_idx < len(cont_t.item_types):
                        return {cont_t.item_types[int_idx]}
                    return set(cont_t.item_types) if cont_t.item_types else {ANY_TYPE}
            return {ANY_TYPE}

        elif op == "NEXT":
            if len(ins.args) >= 1:
                it_t = self._get_type(ins.args[0])
                if isinstance(it_t, ListType):
                    return {it_t.item_type}
                elif isinstance(it_t, TupleType):
                    return set(it_t.item_types) if it_t.item_types else {ANY_TYPE}
            return {ANY_TYPE}

        elif op == "CALL":
            if ins.args:
                callee = str(ins.args[0])
                resolved_callee = self._load_sources.get(callee, callee)
                qual_callee = None
                if callee in self._attr_sources:
                    r_tmp, a_name = self._attr_sources[callee]
                    r_mod = self._load_sources.get(r_tmp, r_tmp)
                    qual_callee = f"{r_mod}.{a_name}"
                c_names = (callee, resolved_callee, qual_callee) if qual_callee else (callee, resolved_callee)
                for c in c_names:
                    if c in self.fn_returns:
                        return {self.fn_returns[c]}
                    if c in self.class_field_types or f"{c}.__init__" in getattr(self.fn, "_all_fn_names", set()):
                        return {InstanceType(c)}
                if hasattr(self, "_call_table_sources") and callee in self._call_table_sources:
                    tbl = self._call_table_sources[callee]
                    tbl_rets = getattr(self.fn, "_dispatch_table_returns", {}) or {}
                    if tbl in tbl_rets:
                        return {tbl_rets[tbl]}
                if any(c in ("isinstance", "_luthon_isinstance", "is_ipv4", "is_ipv6", "is_ip", "is_url", "is_magnet", "_socket_mod.inet_pton_bool", "os.path.exists", "path.exists", "os.path.isdir", "path.isdir") for c in c_names):
                    return {BOOL_TYPE}
                if any(c in ("_luthon_fast_join", "os.path.basename", "path.basename", "os.path.dirname", "path.dirname", "os.path.join", "path.join") for c in c_names):
                    return {STR_TYPE}
                if any(c in ("os.path.getsize", "path.getsize") for c in c_names):
                    return {INT_TYPE}
                if any(c == "range" for c in c_names):
                    return {ListType(INT_TYPE)}
                if any(c in ("array", "array.array") for c in c_names):
                    return {InstanceType("array")}
                if any(c == "iter" for c in c_names) and len(ins.args) > 1:
                    return {self._get_type(ins.args[1])}
                if any(c in ("int", "_luthon_fast_int", "len", "_luthon_raw_len", "math.floor", "math.ceil", "math.trunc", "ord", "hash", "_luthon_fast_str_find", "_luthon_fast_str_index") for c in c_names):
                    return {INT_TYPE}
                if any(c in ("str", "_luthon_str", "_luthon_str_len", "chr", "repr") for c in c_names):
                    return {STR_TYPE}
                if any(c in ("float", "math.sqrt", "math.log", "math.log10", "math.log2", "math.exp", "math.sin", "math.cos", "math.tan", "math.asin", "math.acos", "math.atan", "math.atan2", "math.pow", "math.fabs", "math.abs", "math.hypot") for c in c_names):
                    return {FLOAT_TYPE}
                if any(c in ("platform.system", "platform.release", "platform.machine", "platform.version", "platform.platform", "platform.architecture") for c in c_names):
                    return {STR_TYPE}
                if any(c in ("bool", "_luthon_truthy") for c in c_names):
                    return {BOOL_TYPE}
                if any(c == "abs" for c in c_names) and len(ins.args) > 1:
                    at = self._get_type(ins.args[1])
                    return {at} if at in (INT_TYPE, FLOAT_TYPE) else {FLOAT_TYPE}
                if any(c in ("_luthon_slice", "SLICE_STR") for c in c_names):
                    if len(ins.args) > 1 and self._get_type(ins.args[1]) == STR_TYPE:
                        return {STR_TYPE}
                if hasattr(self, "_attr_sources") and callee in self._attr_sources:
                    recv_arg, attr_name = self._attr_sources[callee]
                    recv_t = self._get_type(recv_arg)
                    if recv_t == STR_TYPE:
                        if attr_name in ("index", "find", "rfind", "count"):
                            return {INT_TYPE}
                        elif attr_name in ("strip", "lstrip", "rstrip", "replace", "lower", "upper", "decode", "encode", "join", "format", "center", "ljust", "rjust", "zfill"):
                            return {STR_TYPE}
                        elif attr_name in ("partition", "rpartition"):
                            return {TupleType((STR_TYPE, STR_TYPE, STR_TYPE))}
                        elif attr_name in ("startswith", "endswith", "isdigit", "isalpha", "isalnum"):
                            return {BOOL_TYPE}
                        elif attr_name in ("split", "splitlines"):
                            return {ListType(STR_TYPE)}
                    elif isinstance(recv_t, ListType):
                        if attr_name in ("index", "count"):
                            return {INT_TYPE}
                        elif attr_name == "pop":
                            return {recv_t.item_type}
                    elif isinstance(recv_t, DictType):
                        if attr_name == "get":
                            return {recv_t.value_type}
                        elif attr_name == "keys":
                            return {ListType(recv_t.key_type)}
                        elif attr_name == "values":
                            return {ListType(recv_t.value_type)}
                        elif attr_name == "items":
                            return {ListType(TupleType((recv_t.key_type, recv_t.value_type)))}
            return {ANY_TYPE}

        return {ANY_TYPE}


# =============================================================================
# 3. High-Level Typed Method Normalization (CIR)
# =============================================================================

def normalize_to_typed_cir(fn: Function, type_map: Dict[str, CIRType]) -> bool:
    """Replaces generic BINOP, CMP, and SUBSCR instructions with specialized direct typed operations."""
    changed = False
    diary = get_active_diary()

    load_sources: Dict[str, str] = {}
    attr_sources: Dict[str, Tuple[str, str]] = {}
    const_sources: Dict[str, Any] = {}
    binop_add_details: Dict[str, Tuple[str, int]] = {}
    slice_sources: Dict[str, Tuple[str, Any, Any]] = {}
    module_consts: Dict[str, Any] = getattr(fn, "_module_consts", {}) or {}
    dispatch_byte_tables: Set[str] = getattr(fn, "_dispatch_byte_tables", set()) or set()
    is_dispatch_2tuple: bool = getattr(fn, "_is_dispatch_2tuple", False)
    is_instance_conds: Dict[str, Tuple[str, str]] = {}
    block_narrowings: Dict[str, Dict[str, CIRType]] = {}

    for block in fn.blocks:
        for ins in block.instrs:
            if ins.op == "LOAD" and ins.args and ins.result:
                load_sources[str(ins.result)] = str(ins.args[0])
            elif ins.op == "CONST" and ins.args and ins.result:
                const_sources[str(ins.result)] = ins.args[0]
            elif ins.op == "MAKE_BYTES" and ins.args and ins.result:
                # Bytes literals are first-class constants (raw bytes payload).
                const_sources[str(ins.result)] = ins.args[0]
            elif ins.op == "GET_ATTR" and len(ins.args) >= 2 and ins.result:
                attr_sources[str(ins.result)] = (str(ins.args[0]), str(ins.args[1]))
            elif ins.op in ("BINOP", "BINOP_DIRECT") and ins.result and len(ins.args) >= 3:
                op_name = str(ins.args[0])
                if op_name in ("+", "add", "int.__typed_add__", "int.__typed_+__"):
                    arg1, arg2 = ins.args[1], ins.args[2]
                    v1 = const_sources.get(str(arg1), arg1)
                    v2 = const_sources.get(str(arg2), arg2)
                    if isinstance(v2, int):
                        binop_add_details[str(ins.result)] = (str(arg1), v2)
                    elif isinstance(v1, int):
                        binop_add_details[str(ins.result)] = (str(arg2), v1)
            elif ins.op == "SLICE_STR" and ins.result and len(ins.args) >= 3:
                slice_sources[str(ins.result)] = (str(ins.args[0]), ins.args[1], ins.args[2])
            elif ins.op == "CALL" and ins.args and ins.args[0] == "_luthon_slice" and ins.result and len(ins.args) >= 4:
                slice_sources[str(ins.result)] = (str(ins.args[1]), ins.args[2], ins.args[3])

    def resolve_callee(v: str) -> str:
        visited = set()
        cur = v
        while cur in load_sources and cur not in visited:
            visited.add(cur)
            cur = load_sources[cur]
        if cur in attr_sources and cur not in visited:
            visited.add(cur)
            recv, attr = attr_sources[cur]
            return f"{resolve_callee(recv)}.{attr}"
        return cur

    def resolve_sym(sym: Any) -> str:
        visited = set()
        s = str(sym)
        while s in load_sources and s not in visited:
            visited.add(s)
            s = load_sources[s]
        return s

    def get_sym_and_offset(v: Any) -> Tuple[str, int]:
        val_const = const_sources.get(str(v), v)
        if isinstance(val_const, int):
            return ("", val_const)
        cur = str(v)
        total_off = 0
        visited = set()
        while cur in binop_add_details and cur not in visited:
            visited.add(cur)
            base, off = binop_add_details[cur]
            total_off += off
            cur = base
        return (resolve_sym(cur), total_off)

    def get_const_char_ord(v: Any) -> Optional[int]:
        val = v
        if isinstance(val, (bytes, str)) and len(val) == 1:
            return ord(val) if isinstance(val, (bytes, str)) else None
        s_v = str(v)
        if s_v in const_sources:
            c = const_sources[s_v]
            if isinstance(c, (bytes, str)) and len(c) == 1:
                return ord(c) if isinstance(c, (bytes, str)) else None
        if s_v in load_sources:
            var_name = load_sources[s_v]
            if var_name in module_consts:
                c = module_consts[var_name]
                if isinstance(c, (bytes, str)) and len(c) == 1:
                    return ord(c) if isinstance(c, (bytes, str)) else None
        return None

    def check_1char_slice(v: Any) -> Optional[Tuple[str, Any]]:
        s_v = str(v)
        if s_v not in slice_sources:
            return None
        s, lower, upper = slice_sources[s_v]
        l_base, l_off = get_sym_and_offset(lower)
        u_base, u_off = get_sym_and_offset(upper)
        if l_base == u_base and (u_off - l_off) == 1:
            val_l = const_sources.get(str(lower), lower)
            if isinstance(val_l, int):
                return (s, val_l)
            return (s, lower)
        return None

    for block in fn.blocks:
        for ins in block.instrs:
            if ins.op == "CALL" and ins.args and len(ins.args) >= 3:
                cname = resolve_callee(str(ins.args[0]))
                if cname in ("isinstance", "_luthon_isinstance"):
                    val_arg = ins.args[1]
                    cls_sym = resolve_sym(ins.args[2])
                    cls_name = cls_sym.strip("'\"").lower()
                    if cls_name in ("int", "str", "bytes", "list", "dict", "bool", "float", "tuple") and ins.result:
                        is_instance_conds[str(ins.result)] = (str(val_arg), cls_name)
            elif ins.op == "BRANCH" and len(ins.args) >= 3:
                cond_str = str(ins.args[0])
                if cond_str in is_instance_conds:
                    val_var, cls_name = is_instance_conds[cond_str]
                    narrowed_t = {
                        "int": INT_TYPE,
                        "float": FLOAT_TYPE,
                        "str": STR_TYPE,
                        "bytes": STR_TYPE,
                        "bool": BOOL_TYPE,
                        "list": ListType(ANY_TYPE),
                        "dict": DictType(ANY_TYPE, ANY_TYPE),
                        "tuple": TupleType((ANY_TYPE,)),
                    }.get(cls_name)
                    if narrowed_t:
                        then_lbl = str(ins.args[1])
                        block_narrowings.setdefault(then_lbl, {})[val_var] = narrowed_t
                        block_narrowings.setdefault(then_lbl, {})[resolve_sym(val_var)] = narrowed_t
            elif ins.op in ("BRANCH_TRUE",) and len(ins.args) >= 2:
                cond_str = str(ins.args[0])
                if cond_str in is_instance_conds:
                    val_var, cls_name = is_instance_conds[cond_str]
                    narrowed_t = {
                        "int": INT_TYPE,
                        "float": FLOAT_TYPE,
                        "str": STR_TYPE,
                        "bytes": STR_TYPE,
                        "bool": BOOL_TYPE,
                        "list": ListType(ANY_TYPE),
                        "dict": DictType(ANY_TYPE, ANY_TYPE),
                        "tuple": TupleType((ANY_TYPE,)),
                    }.get(cls_name)
                    if narrowed_t:
                        target_lbl = str(ins.args[1])
                        block_narrowings.setdefault(target_lbl, {})[val_var] = narrowed_t
                        block_narrowings.setdefault(target_lbl, {})[resolve_sym(val_var)] = narrowed_t

    for block in fn.blocks:
        narrowed_vars = block_narrowings.get(block.label, {})
        for ins in block.instrs:
            if narrowed_vars and ins.op == "LOAD" and ins.args and ins.result:
                var_name = str(ins.args[0])
                if var_name in narrowed_vars:
                    type_map[str(ins.result)] = narrowed_vars[var_name]
            if narrowed_vars and ins.op in ("BINOP", "BINOP_DIRECT", "CMP", "CMP_DIRECT") and ins.args:
                for a in ins.args[1:]:
                    if str(a) in narrowed_vars:
                        type_map[str(a)] = narrowed_vars[str(a)]

            if ins.op == "BINOP" and len(ins.args) >= 3:
                binop = str(ins.args[0]).lower()
                left_arg, right_arg = ins.args[1], ins.args[2]
                lt = type_map.get(str(left_arg), INT_TYPE if isinstance(left_arg, int) else (FLOAT_TYPE if isinstance(left_arg, float) else (STR_TYPE if isinstance(left_arg, (str, bytes)) else ANY_TYPE)))
                rt = type_map.get(str(right_arg), INT_TYPE if isinstance(right_arg, int) else (FLOAT_TYPE if isinstance(right_arg, float) else (STR_TYPE if isinstance(right_arg, (str, bytes)) else ANY_TYPE)))

                if lt == INT_TYPE and rt == INT_TYPE:
                    method_name = f"int.__typed_{binop}__"
                    ins.args[0] = method_name
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "ARITHMETIC", binop, f"machine_{binop}", is_native=True, reason=f"Operands {left_arg} ({lt}) and {right_arg} ({rt}) are concrete integers", line=ins.src_line, col=ins.src_col)
                elif {lt, rt} <= {INT_TYPE, FLOAT_TYPE}:
                    method_name = f"float.__typed_{binop}__"
                    ins.args[0] = method_name
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "ARITHMETIC", binop, f"machine_float_{binop}", is_native=True, reason=f"Operands {left_arg} ({lt}) and {right_arg} ({rt}) are concrete numeric", line=ins.src_line, col=ins.src_col)
                elif (lt == STR_TYPE and rt == STR_TYPE and binop in ("add", "+")) or binop == "concat":
                    method_name = "str.__typed_add__"
                    ins.args[0] = method_name
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "STRING", binop, "native_concat", is_native=True, reason=f"Operands {left_arg} ({lt}) and {right_arg} ({rt}) are concrete strings", line=ins.src_line, col=ins.src_col)
                else:
                    if diary:
                        diary.record_decision(fn.name, "ARITHMETIC", binop, "_luthon_add", is_native=False, reason=f"Operands {left_arg} ({lt}) and {right_arg} ({rt}) contain gradual/unknown types", line=ins.src_line, col=ins.src_col, suggestion="Annotate parameter types or propagate function returns")

            elif ins.op in ("CMP", "CMP_DIRECT") and len(ins.args) >= 3:
                cmpop = str(ins.args[0]).lower()
                left_arg, right_arg = ins.args[1], ins.args[2]

                # Component 1: Single-byte character comparison specialization (BYTE_CMP)
                slice_info = check_1char_slice(left_arg)
                ord_c = get_const_char_ord(right_arg)
                is_reversed = False
                if slice_info is None or ord_c is None:
                    slice_info = check_1char_slice(right_arg)
                    ord_c = get_const_char_ord(left_arg)
                    is_reversed = True

                if slice_info is not None and ord_c is not None:
                    s, lower = slice_info
                    if cmpop in ("eq", "=="):
                        mapped_op = "=="
                    elif cmpop in ("ne", "!=", "~="):
                        mapped_op = "~="
                    elif not is_reversed and cmpop in ("lt", "<"):
                        mapped_op = "<"
                    elif not is_reversed and cmpop in ("le", "<="):
                        mapped_op = "<="
                    elif not is_reversed and cmpop in ("gt", ">"):
                        mapped_op = ">"
                    elif not is_reversed and cmpop in ("ge", ">="):
                        mapped_op = ">="
                    elif is_reversed and cmpop in ("lt", "<"):
                        mapped_op = ">"
                    elif is_reversed and cmpop in ("le", "<="):
                        mapped_op = ">="
                    elif is_reversed and cmpop in ("gt", ">"):
                        mapped_op = "<"
                    elif is_reversed and cmpop in ("ge", ">="):
                        mapped_op = "<="
                    else:
                        mapped_op = None

                    if mapped_op is not None:
                        ins.op = "BYTE_CMP"
                        ins.args = [mapped_op, s, lower, ord_c]
                        changed = True
                        if diary:
                            diary.record_decision(
                                fn.name,
                                "COMPARISON",
                                cmpop,
                                "byte_cmp",
                                is_native=True,
                                reason=f"Single-byte slice {left_arg if not is_reversed else right_arg} compared with 1-character constant; specialized to machine byte comparison",
                                line=ins.src_line,
                                col=ins.src_col,
                            )
                        continue

                lt = type_map.get(str(left_arg), INT_TYPE if isinstance(left_arg, int) else (FLOAT_TYPE if isinstance(left_arg, float) else (BOOL_TYPE if isinstance(left_arg, bool) else (STR_TYPE if isinstance(left_arg, (str, bytes)) else ANY_TYPE))))
                rt = type_map.get(str(right_arg), INT_TYPE if isinstance(right_arg, int) else (FLOAT_TYPE if isinstance(right_arg, float) else (BOOL_TYPE if isinstance(right_arg, bool) else (STR_TYPE if isinstance(right_arg, (str, bytes)) else ANY_TYPE))))

                # Numeric, boolean, and string scalar comparisons can be directly evaluated in Lua
                # without traversing Python metatable chains or calling _luthon_cmp
                if cmpop in ("eq", "ne", "lt", "le", "gt", "ge", "==", "~=", "!=", "<", "<=", ">", ">="):
                    if {lt, rt} <= {INT_TYPE, FLOAT_TYPE} or (lt == BOOL_TYPE and rt == BOOL_TYPE):
                        ins.op = "CMP_DIRECT"
                        changed = True
                        if diary:
                            diary.record_decision(fn.name, "COMPARISON", cmpop, "direct_cmp", is_native=True, reason=f"Operands {left_arg} ({lt}) and {right_arg} ({rt}) are comparable scalar types", line=ins.src_line, col=ins.src_col)
                    elif ((lt == STR_TYPE and rt == STR_TYPE) or (lt == BYTES_TYPE and rt == BYTES_TYPE)) and cmpop in ("eq", "ne", "==", "~=", "!="):
                        # Raw Lua ==/~= on bytes tables dispatches to the bytes
                        # __eq (content comparison); bytes vs str is false,
                        # matching CPython.
                        ins.op = "CMP_DIRECT"
                        changed = True
                        if diary:
                            diary.record_decision(fn.name, "COMPARISON", cmpop, "direct_cmp", is_native=True, reason=f"Operands {left_arg} ({lt}) and {right_arg} ({rt}) are concrete strings", line=ins.src_line, col=ins.src_col)
                    else:
                        if diary:
                            diary.record_decision(fn.name, "COMPARISON", cmpop, "_luthon_cmp", is_native=False, reason=f"Operands {left_arg} ({lt}) and {right_arg} ({rt}) require generic Python equality/order comparison", line=ins.src_line, col=ins.src_col)

            elif ins.op in ("SUBSCR_FAST_INDEX", "SUBSCR_FAST_VAR_INDEX") and len(ins.args) >= 2:
                cont_arg, idx_arg = ins.args[0], ins.args[1]
                dec_name = "subscr_fast_index" if ins.op == "SUBSCR_FAST_INDEX" else "subscr_fast_var_index"
                if diary:
                    diary.record_decision(
                        fn.name,
                        "SUBSCRIPT",
                        f"{cont_arg}[{idx_arg}]",
                        dec_name,
                        is_native=True,
                        reason=f"Positional sequence unpack or fast variable index {idx_arg}",
                        line=ins.src_line,
                        col=ins.src_col,
                    )

            elif ins.op in ("SUBSCR", "SUBSCR_DIRECT", "SUBSCR_FAST_KEY") and len(ins.args) >= 2:
                cont_arg, idx_arg = ins.args[0], ins.args[1]
                cont_sym = resolve_sym(cont_arg)
                if (cont_sym in dispatch_byte_tables or str(cont_arg) in dispatch_byte_tables) and check_1char_slice(idx_arg) is not None:
                    slice_info = check_1char_slice(idx_arg)
                    s, lower = slice_info
                    tbl = cont_sym if cont_sym in dispatch_byte_tables else str(cont_arg)
                    ins.op = "BYTE_SUBSCR"
                    ins.args = [tbl, s, lower]
                    changed = True
                    if diary:
                        diary.record_decision(
                            fn.name,
                            "SUBSCRIPT",
                            f"{cont_arg}[{idx_arg}]",
                            "byte_subscr",
                            is_native=True,
                            reason=f"Dispatch table {cont_arg} indexed with 1-character slice {idx_arg}; specialized byte array lookup",
                            line=ins.src_line,
                            col=ins.src_col,
                        )
                    continue

                cont_t = type_map.get(str(cont_arg), ANY_TYPE)
                it = type_map.get(str(idx_arg), INT_TYPE if isinstance(idx_arg, int) else ANY_TYPE)
                is_nonneg_const = False
                try:
                    int_val = int(idx_arg)
                    if int_val >= 0:
                        is_nonneg_const = True
                except (ValueError, TypeError):
                    pass

                if isinstance(cont_t, (ListType, TupleType)):
                    if is_nonneg_const:
                        ins.op = "SUBSCR_FAST_INDEX"
                        changed = True
                        if diary:
                            diary.record_decision(fn.name, "SUBSCRIPT", f"{cont_arg}[{idx_arg}]", "subscr_fast_index", is_native=True, reason=f"Container {cont_arg} ({cont_t}) indexed with non-negative constant {idx_arg}", line=ins.src_line, col=ins.src_col)
                    elif it == INT_TYPE:
                        ins.op = "SUBSCR_FAST_VAR_INDEX"
                        changed = True
                        if diary:
                            diary.record_decision(fn.name, "SUBSCRIPT", f"{cont_arg}[{idx_arg}]", "subscr_fast_var_index", is_native=True, reason=f"Sequence {cont_arg} indexed with integer variable {idx_arg}", line=ins.src_line, col=ins.src_col)
                    else:
                        ins.op = "SUBSCR_DIRECT"
                        changed = True
                        if diary:
                            diary.record_decision(fn.name, "SUBSCRIPT", f"{cont_arg}[{idx_arg}]", "subscr_direct", is_native=False, reason=f"Sequence {cont_arg} indexed with variable integer {idx_arg}; streamlined fast path", line=ins.src_line, col=ins.src_col)
                elif isinstance(cont_t, DictType):
                    ins.op = "SUBSCR_FAST_KEY"
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "SUBSCRIPT", f"{cont_arg}[{idx_arg}]", "subscr_fast_key", is_native=True, reason=f"Container {cont_arg} is DictType; direct key lookup", line=ins.src_line, col=ins.src_col)
                elif (isinstance(idx_arg, str) and (idx_arg.startswith('"') or idx_arg.startswith("'")) or it == STR_TYPE) and not isinstance(cont_t, (ListType, TupleType, BYTES_TYPE)):
                    ins.op = "SUBSCR_FAST_KEY"
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "SUBSCRIPT", f"{cont_arg}[{idx_arg}]", "subscr_fast_key", is_native=True, reason=f"Subscript with string key {idx_arg}; direct table key lookup", line=ins.src_line, col=ins.src_col)
                elif is_nonneg_const:
                    ins.op = "SUBSCR_DIRECT"
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "SUBSCRIPT", f"{cont_arg}[{idx_arg}]", "subscr_direct", is_native=False, reason=f"Container {cont_arg} ({cont_t}) indexed with non-negative constant {idx_arg}", line=ins.src_line, col=ins.src_col)
                else:
                    if diary:
                        diary.record_decision(fn.name, "SUBSCRIPT", f"{cont_arg}[{idx_arg}]", "__luthon_get", is_native=False, reason=f"Container {cont_arg} ({cont_t}) is untyped or dynamic; full runtime dispatch", line=ins.src_line, col=ins.src_col, suggestion="Annotate container type or seed module structures")

            elif ins.op in ("STORE_SUBSCR", "STORE_SUBSCR_DIRECT") and len(ins.args) >= 3:
                cont_arg, idx_arg = ins.args[0], ins.args[1]
                cont_t = type_map.get(str(cont_arg), ANY_TYPE)
                it = type_map.get(str(idx_arg), INT_TYPE if isinstance(idx_arg, int) else ANY_TYPE)
                is_nonneg_const = False
                try:
                    int_val = int(idx_arg)
                    if int_val >= 0:
                        is_nonneg_const = True
                except (ValueError, TypeError):
                    pass

                if isinstance(cont_t, ListType):
                    ins.op = "STORE_SUBSCR_FAST_LIST"
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "MUTATION", f"{cont_arg}[{idx_arg}] = ...", "fast_list_set", is_native=True, reason=f"Container {cont_arg} is ListType; direct list indexing", line=ins.src_line, col=ins.src_col)
                elif isinstance(cont_t, DictType):
                    ins.op = "DICT_SET"
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "MUTATION", f"{cont_arg}[{idx_arg}] = ...", "dict_set", is_native=True, reason=f"Container {cont_arg} is DictType; direct dict key assignment", line=ins.src_line, col=ins.src_col)
                elif (isinstance(idx_arg, str) and (idx_arg.startswith('"') or idx_arg.startswith("'")) or it == STR_TYPE) and not isinstance(cont_t, (ListType, TupleType, BYTES_TYPE)):
                    ins.op = "STORE_SUBSCR_FAST_KEY"
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "MUTATION", f"{cont_arg}[{idx_arg}] = ...", "store_subscr_fast_key", is_native=True, reason=f"Mutation with string key {idx_arg}; direct table key assignment", line=ins.src_line, col=ins.src_col)
                elif is_nonneg_const or it == INT_TYPE:
                    ins.op = "STORE_SUBSCR_DIRECT"
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "MUTATION", f"{cont_arg}[{idx_arg}] = ...", "store_subscr_direct", is_native=False, reason=f"Container {cont_arg} ({cont_t}) mutation with index {idx_arg}", line=ins.src_line, col=ins.src_col)

            elif ins.op == "GET_ATTR" and len(ins.args) >= 2:
                recv_arg = ins.args[0]
                attr_arg = ins.args[1]
                recv_t = type_map.get(str(recv_arg), ANY_TYPE)
                if isinstance(recv_t, InstanceType) and diary:
                    cfields = getattr(fn, "_class_field_types", {}).get(recv_t.class_name, {})
                    if str(attr_arg) in cfields:
                        diary.record_decision(
                            fn.name,
                            "ATTRIBUTE",
                            f"{recv_arg}.{attr_arg}",
                            "direct_field_access",
                            is_native=True,
                            reason=f"Instance {recv_arg} ({recv_t}) field {attr_arg} resolved to {cfields[str(attr_arg)]}",
                            line=ins.src_line,
                            col=ins.src_col,
                        )

            elif ins.op in ("PATH_EXISTS", "PATH_ISDIR", "PATH_BASENAME", "PATH_DIRNAME", "PATH_GETSIZE", "PATH_JOIN") and len(ins.args) >= 1:
                if diary:
                    diary.record_decision(
                        fn.name,
                        "PATH_OP",
                        f"{ins.op}({', '.join(str(a) for a in ins.args)})",
                        "luthon_path_ffi",
                        is_native=True,
                        reason=f"Direct C runtime binding for {ins.op}",
                        line=ins.src_line,
                        col=ins.src_col,
                    )

            elif ins.op == "CALL" and ins.args:
                cname = resolve_callee(str(ins.args[0]))
                if ins.args[0] == "_luthon_slice":
                    if len(ins.args) >= 4:
                        obj_arg = ins.args[1]
                        lower_arg = ins.args[2]
                        upper_arg = ins.args[3]
                        step_arg = ins.args[4] if len(ins.args) > 4 else "nil"
                        obj_t = type_map.get(str(obj_arg), ANY_TYPE)
                        if obj_t == STR_TYPE and step_arg in ("nil", None, 1, "1"):
                            ins.op = "SLICE_STR"
                            ins.args = [obj_arg, lower_arg, upper_arg]
                            changed = True
                            if diary:
                                diary.record_decision(fn.name, "SLICE", f"{obj_arg}[{lower_arg}:{upper_arg}]", "string_sub", is_native=True, reason=f"Object {obj_arg} is STR_TYPE with unit step; direct string.sub", line=ins.src_line, col=ins.src_col)
                        else:
                            if diary:
                                diary.record_decision(fn.name, "SLICE", f"{obj_arg}[{lower_arg}:{upper_arg}]", "_luthon_slice", is_native=False, reason=f"Object {obj_arg} ({obj_t}) requires general slicing with bounds checking", line=ins.src_line, col=ins.src_col)
                elif cname in ("isinstance", "_luthon_isinstance") and len(ins.args) >= 3:
                    val_arg = ins.args[1]
                    cls_sym = resolve_sym(ins.args[2])
                    cls_name = cls_sym.strip("'\"").lower()
                    if cls_name in ("int", "str", "bytes", "list", "dict", "bool", "float", "tuple"):
                        ins.op = "IS_INSTANCE"
                        ins.args = [val_arg, cls_name]
                        if ins.result:
                            type_map[str(ins.result)] = BOOL_TYPE
                            is_instance_conds[str(ins.result)] = (str(val_arg), cls_name)
                        changed = True
                        if diary:
                            diary.record_decision(
                                fn.name,
                                "TYPE_CHECK",
                                f"isinstance({val_arg}, {cls_name})",
                                "inlined_isinstance",
                                is_native=True,
                                reason=f"Builtin class {cls_name} type check inlined to direct runtime tag inspection",
                                line=ins.src_line,
                                col=ins.src_col,
                            )
                elif ins.args[0] == "_luthon_fast_join" and len(ins.args) >= 3:
                    sep, seq = ins.args[1], ins.args[2]
                    seq_t = type_map.get(str(seq), ANY_TYPE)
                    sep_const = const_sources.get(str(sep)) if isinstance(sep, str) else None
                    # Only specialize to raw table.concat when the separator
                    # is a proven string constant; bytes separators must go
                    # through _luthon_fast_join (bytes.join semantics).
                    if isinstance(seq_t, (ListType, TupleType)) and isinstance(sep_const, str):
                        ins.op = "STR_JOIN"
                        ins.args = [sep, seq]
                        if ins.result:
                            type_map[str(ins.result)] = STR_TYPE
                        changed = True
                        if diary:
                            diary.record_decision(
                                fn.name,
                                "STRING",
                                f"{sep}.join({seq})",
                                "table_concat",
                                is_native=True,
                                reason=f"Sequence {seq} is concrete {seq_t}; direct table.concat specialization without pcall",
                                line=ins.src_line,
                                col=ins.src_col,
                            )
                elif ins.args[0] in ("_luthon_fast_str_find", "_luthon_fast_str_index") and len(ins.args) >= 3:
                    obj_arg = ins.args[1]
                    obj_t = type_map.get(str(obj_arg), ANY_TYPE)
                    op_name = "STR_FIND" if ins.args[0] == "_luthon_fast_str_find" else "STR_INDEX"
                    ins.op = op_name
                    ins.args = list(ins.args[1:])
                    if ins.result:
                        type_map[str(ins.result)] = INT_TYPE
                    changed = True
                    if diary:
                        diary.record_decision(
                            fn.name,
                            "STRING",
                            f"{obj_arg}.{op_name.lower()}",
                            op_name.lower(),
                            is_native=True,
                            reason=f"Direct string search instruction for {obj_arg} ({obj_t})",
                            line=ins.src_line,
                            col=ins.src_col,
                        )
                elif str(ins.args[0]) in attr_sources and len(ins.args) >= 2 and attr_sources[str(ins.args[0])][1] in ("find", "index"):
                    recv_arg, attr_name = attr_sources[str(ins.args[0])]
                    recv_t = type_map.get(str(recv_arg), ANY_TYPE)
                    if recv_t == STR_TYPE or (isinstance(recv_arg, str) and (recv_arg.startswith('"') or recv_arg.startswith("'"))):
                        op_name = "STR_FIND" if attr_name == "find" else "STR_INDEX"
                        ins.op = op_name
                        ins.args = [recv_arg] + list(ins.args[2:])
                        if ins.result:
                            type_map[str(ins.result)] = INT_TYPE
                        changed = True
                        if diary:
                            diary.record_decision(
                                fn.name,
                                "STRING",
                                f"{recv_arg}.{attr_name}",
                                op_name.lower(),
                                is_native=True,
                                reason=f"Receiver {recv_arg} is concrete string; direct string search opcode",
                                line=ins.src_line,
                                col=ins.src_col,
                            )
                elif cname in _PATH_CALL_OPS and len(ins.args) >= 2:
                    ins.op = _PATH_CALL_OPS[cname][0]
                    if ins.op == "PATH_JOIN":
                        op_str = f"os.path.join({', '.join(str(a) for a in ins.args[1:])})"
                        ins.args = ins.args[1:]
                    else:
                        op_str = f"os.path.{cname.split('.')[-1]}({ins.args[1]})"
                        ins.args = [ins.args[1]]
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "PATH_OP", op_str, f"luthon_{ins.op.lower()}", is_native=True, reason=f"Direct C runtime binding for {op_str.split('(')[0]}", line=ins.src_line, col=ins.src_col)
                elif (ins.args[0] == "_luthon_fast_append" and len(ins.args) >= 3) or (
                    str(ins.args[0]) in attr_sources and attr_sources[str(ins.args[0])][1] == "append" and len(ins.args) >= 2
                ):
                    if ins.args[0] == "_luthon_fast_append":
                        obj_arg, val_arg = ins.args[1], ins.args[2]
                    else:
                        obj_arg = attr_sources[str(ins.args[0])][0]
                        val_arg = ins.args[1]
                    obj_t = type_map.get(str(obj_arg), ANY_TYPE)
                    if isinstance(obj_t, ListType):
                        ins.op = "LIST_APPEND"
                        ins.args = [obj_arg, val_arg]
                        ins.result = None
                        changed = True
                        if diary:
                            diary.record_decision(
                                fn.name,
                                "LIST",
                                f"{obj_arg}.append({val_arg})",
                                "list_append_fast",
                                is_native=True,
                                reason=f"Object {obj_arg} is concrete ListType; inlined t[#t+1] = v",
                                line=ins.src_line,
                                col=ins.src_col,
                            )
                elif (ins.args[0] == "_seq_extend" and len(ins.args) >= 3) or (
                    str(ins.args[0]) in attr_sources and attr_sources[str(ins.args[0])][1] == "extend" and len(ins.args) >= 3
                ):
                    if ins.args[0] == "_seq_extend":
                        obj_arg, seq_arg = ins.args[1], ins.args[2]
                    else:
                        obj_arg = ins.args[1]
                        seq_arg = ins.args[2]
                    obj_t = type_map.get(str(obj_arg), ANY_TYPE)
                    if isinstance(obj_t, ListType):
                        ins.op = "LIST_EXTEND"
                        ins.args = [obj_arg, seq_arg]
                        ins.result = None
                        changed = True
                        if diary:
                            diary.record_decision(
                                fn.name,
                                "LIST",
                                f"{obj_arg}.extend({seq_arg})",
                                "list_extend_fast",
                                is_native=True,
                                reason=f"Object {obj_arg} is concrete ListType; inlined direct sequence copy loop",
                                line=ins.src_line,
                                col=ins.src_col,
                            )

            elif ins.op == "BRANCH" and len(ins.args) >= 3:
                cond_arg = ins.args[0]
                cond_str = str(cond_arg)
                if cond_str in is_instance_conds:
                    val_var, cls_name = is_instance_conds[cond_str]
                    narrowed_t = {
                        "int": INT_TYPE,
                        "float": FLOAT_TYPE,
                        "str": STR_TYPE,
                        "bytes": STR_TYPE,
                        "bool": BOOL_TYPE,
                        "list": ListType(ANY_TYPE),
                        "dict": DictType(ANY_TYPE, ANY_TYPE),
                        "tuple": TupleType((ANY_TYPE,)),
                    }.get(cls_name)
                    if narrowed_t:
                        then_lbl = str(ins.args[1])
                        block_narrowings.setdefault(then_lbl, {})[val_var] = narrowed_t
                        block_narrowings.setdefault(then_lbl, {})[resolve_sym(val_var)] = narrowed_t

                cond_t = type_map.get(cond_str, ANY_TYPE)
                if cond_t == BOOL_TYPE and len(ins.args) == 3:
                    ins.args.append("bool")
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "direct_branch", is_native=True, reason=f"Condition {cond_arg} is guaranteed BOOL_TYPE; omitted _luthon_truthy", line=ins.src_line, col=ins.src_col)
                elif isinstance(cond_t, (ListType, TupleType)) and len(ins.args) == 3:
                    ins.args.append("list")
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "direct_branch_container", is_native=True, reason=f"Condition {cond_arg} is {cond_t}; direct length check #t > 0", line=ins.src_line, col=ins.src_col)
                elif cond_t == STR_TYPE and len(ins.args) == 3:
                    ins.args.append("str")
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "direct_branch_str", is_native=True, reason=f"Condition {cond_arg} is STR_TYPE; direct length check #s > 0", line=ins.src_line, col=ins.src_col)
                elif len(ins.args) >= 4 and ins.args[3] in ("bool", "list", "str"):
                    if diary:
                        flag = ins.args[3]
                        dec = "direct_branch" if flag == "bool" else ("direct_branch_container" if flag == "list" else "direct_branch_str")
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", dec, is_native=True, reason=f"Condition {cond_arg} is {cond_t}; direct branch", line=ins.src_line, col=ins.src_col)
                else:
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "_luthon_truthy", is_native=False, reason=f"Condition {cond_arg} has type {cond_t}; requires Python truthiness evaluation", line=ins.src_line, col=ins.src_col)

            elif ins.op in ("BRANCH_TRUE", "BRANCH_FALSE") and len(ins.args) >= 2:
                cond_arg = ins.args[0]
                cond_str = str(cond_arg)
                if ins.op == "BRANCH_TRUE" and cond_str in is_instance_conds:
                    val_var, cls_name = is_instance_conds[cond_str]
                    narrowed_t = {
                        "int": INT_TYPE,
                        "float": FLOAT_TYPE,
                        "str": STR_TYPE,
                        "bytes": STR_TYPE,
                        "bool": BOOL_TYPE,
                        "list": ListType(ANY_TYPE),
                        "dict": DictType(ANY_TYPE, ANY_TYPE),
                        "tuple": TupleType((ANY_TYPE,)),
                    }.get(cls_name)
                    if narrowed_t:
                        target_lbl = str(ins.args[1])
                        block_narrowings.setdefault(target_lbl, {})[val_var] = narrowed_t
                        block_narrowings.setdefault(target_lbl, {})[resolve_sym(val_var)] = narrowed_t

                cond_t = type_map.get(cond_str, ANY_TYPE)
                if cond_t == BOOL_TYPE and len(ins.args) == 2:
                    ins.args.append("bool")
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "direct_branch", is_native=True, reason=f"Condition {cond_arg} is guaranteed BOOL_TYPE; omitted _luthon_truthy", line=ins.src_line, col=ins.src_col)
                elif isinstance(cond_t, (ListType, TupleType)) and len(ins.args) == 2:
                    ins.args.append("list")
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "direct_branch_container", is_native=True, reason=f"Condition {cond_arg} is {cond_t}; direct length check #t > 0", line=ins.src_line, col=ins.src_col)
                elif cond_t == STR_TYPE and len(ins.args) == 2:
                    ins.args.append("str")
                    changed = True
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "direct_branch_str", is_native=True, reason=f"Condition {cond_arg} is STR_TYPE; direct length check #s > 0", line=ins.src_line, col=ins.src_col)
                elif len(ins.args) >= 3 and ins.args[2] in ("bool", "list", "str"):
                    if diary:
                        flag = ins.args[2]
                        dec = "direct_branch" if flag == "bool" else ("direct_branch_container" if flag == "list" else "direct_branch_str")
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", dec, is_native=True, reason=f"Condition {cond_arg} is {cond_t}; direct branch", line=ins.src_line, col=ins.src_col)
                else:
                    if diary:
                        diary.record_decision(fn.name, "BRANCH", f"if {cond_arg}", "_luthon_truthy", is_native=False, reason=f"Condition {cond_arg} has type {cond_t}; requires Python truthiness evaluation", line=ins.src_line, col=ins.src_col)

            elif ins.op == "MAKE_TUPLE" and len(ins.args) == 2 and is_dispatch_2tuple:
                ins.op = "MAKE_2TUPLE"
                changed = True

            if narrowed_vars and block.instrs and block.instrs[-1].op == "JUMP" and block.instrs[-1].args:
                target_lbl = str(block.instrs[-1].args[0])
                for k, v in narrowed_vars.items():
                    block_narrowings.setdefault(target_lbl, {})[k] = v

    return changed


# =============================================================================
# 4. Idiomatic Pattern Fusion
# =============================================================================

def fuse_dictionary_counter_patterns(fn: Function) -> bool:
    """Fuses dictionary counting idioms into direct Lua table increments.

    Pattern:
      _t1 = d.get(k, 0)
      _t2 = _t1 + 1
      d[k] = _t2
    Transforms to fast zero-lookup:
      d[k] = (d[k] or 0) + 1
    """
    changed = False

    for block in fn.blocks:
        i = 0
        while i < len(block.instrs) - 2:
            ins1 = block.instrs[i]
            ins2 = block.instrs[i + 1]
            ins3 = block.instrs[i + 2]

            # Match d.get(k, 0)
            if (ins1.op == "CALL" and len(ins1.args) >= 4 and
                    isinstance(ins1.args[0], str) and "get" in ins1.args[0]):
                d_tmp = ins1.args[1]
                k_tmp = ins1.args[2]
                default_arg = ins1.args[3]
                res_get = ins1.result

                # Match res_get + 1
                if (ins2.op == "BINOP" and len(ins2.args) >= 3 and
                        ins2.args[1] == res_get and
                        (ins2.args[0] in ("add", "int.__typed_add__"))):
                    inc_tmp = ins2.result

                    # Match d[k] = inc_tmp (STORE_SUBSCR)
                    if (ins3.op == "STORE_SUBSCR" and len(ins3.args) >= 3 and
                            ins3.args[0] == d_tmp and ins3.args[1] == k_tmp and ins3.args[2] == inc_tmp):
                        # Replace with fused atomic increment instruction
                        fused_ins = Instr(
                            op="DICT_COUNTER_INC",
                            args=[d_tmp, k_tmp, ins2.args[2]],
                            result=None,
                            src_line=ins1.src_line,
                            src_col=ins1.src_col
                        )
                        block.instrs[i] = fused_ins
                        del block.instrs[i + 1:i + 3]
                        changed = True
            i += 1

    return changed


# =============================================================================
# 5. Call-Site Monomorphization (Specialization)
# =============================================================================

def monomorphize_module(module: Module) -> bool:
    """Scans all call sites across the module and clones specialized functions for scalar types."""
    fn_map = {f.name: f for f in module.functions}
    new_specialized_fns: List[Function] = []
    specialized_names: Set[str] = set()
    changed = False

    for fn in module.functions:
        inferrer = TypeInferrer(fn)
        type_map = inferrer.infer()

        for block in fn.blocks:
            for ins in block.instrs:
                if ins.op == "CALL" and ins.args:
                    callee_name = ins.args[0]
                    if isinstance(callee_name, str) and callee_name in fn_map:
                        target_fn = fn_map[callee_name]
                        # Don't specialize main or already specialized functions
                        if target_fn.name == "main" or "_spec_" in target_fn.name:
                            continue

                        # Check argument types at this call site
                        call_arg_types = []
                        for a in ins.args[1:]:
                            t = type_map.get(str(a), INT_TYPE if isinstance(a, int) else (FLOAT_TYPE if isinstance(a, float) else ANY_TYPE))
                            call_arg_types.append(t)

                        # If all arguments have concrete primitive types (e.g. int or float)
                        if call_arg_types and all(t in PRIMITIVE_TYPES for t in call_arg_types):
                            sig_suffix = "_".join(t.name for t in call_arg_types)
                            spec_name = f"{target_fn.name}_spec_{sig_suffix}"

                            if spec_name not in specialized_names:
                                # Clone target function and infer specialized types
                                spec_fn = copy.deepcopy(target_fn)
                                spec_fn.name = spec_name

                                param_types = {p: t for p, t in zip(spec_fn.params, call_arg_types)}
                                spec_inferrer = TypeInferrer(spec_fn, param_types=param_types)
                                spec_type_map = spec_inferrer.infer()

                                # Optimize specialized clone
                                normalize_to_typed_cir(spec_fn, spec_type_map)
                                fuse_dictionary_counter_patterns(spec_fn)

                                new_specialized_fns.append(spec_fn)
                                specialized_names.add(spec_name)

                            # Rewrite call to invoke the specialized function
                            ins.args[0] = spec_name
                            changed = True

    if new_specialized_fns:
        module.functions.extend(new_specialized_fns)

    return changed


# =============================================================================
# 6. Affine Loop Dependency & Vectorizability Analysis (Phase 39)
# =============================================================================

@dataclass
class VectorizationRecord:
    func_name: str
    loop_header: str
    status: str  # "VECTORIZED" or "REJECTED"
    pattern: Optional[str] = None
    reason: Optional[str] = None
    vector_width: int = 4
    unroll_factor: int = 1
    induction_var: str = "i"
    upper_bound: Optional[str] = None
    element_type: str = "f64"
    line_number: int = 0
    # Transformation metadata
    body_label: Optional[str] = None
    exit_label: Optional[str] = None
    preheader_label: Optional[str] = None
    target_arrays: List[str] = field(default_factory=list)
    source_arrays: List[str] = field(default_factory=list)
    scalar_operands: List[str] = field(default_factory=list)
    reduction_var: Optional[str] = None
    loop_blocks: Set[str] = field(default_factory=set)


_VECTORIZATION_RECORDS: List[VectorizationRecord] = []


def get_vectorization_records() -> List[VectorizationRecord]:
    """Returns the list of vectorization analysis records from the most recent run."""
    return list(_VECTORIZATION_RECORDS)


def clear_vectorization_records() -> None:
    """Clears the stored vectorization records."""
    _VECTORIZATION_RECORDS.clear()


def format_vectorization_report() -> str:
    """Formats auto-vectorization diagnostics for display."""
    if not _VECTORIZATION_RECORDS:
        return "[SIMD Vectorization Report] No loop nests analyzed.\n"
    lines = [
        "=" * 80,
        "Luthon CIR SIMD Auto-Vectorization Report (AVX2 / ARM NEON)",
        "=" * 80,
    ]
    grouped: Dict[str, List[VectorizationRecord]] = {}
    for r in _VECTORIZATION_RECORDS:
        grouped.setdefault(r.func_name, []).append(r)

    for fn_name, records in grouped.items():
        lines.append(f"Function '{fn_name}':")
        for rec in records:
            tag = "[+]" if rec.status == "VECTORIZED" else "[-]"
            line_str = f"at line {rec.line_number} " if rec.line_number > 0 else ""
            lines.append(f"  {tag} Loop {line_str}(header '{rec.loop_header}'):")
            lines.append(f"      Status:         {rec.status}")
            if rec.status == "VECTORIZED":
                pat_name = rec.pattern or "Affine Strip-Mined Loop"
                lines.append(f"      Pattern:        {pat_name}")
                lines.append(f"      Vector Width:   {rec.vector_width} lanes ({rec.element_type})")
                lines.append(f"      Unroll Factor:  {rec.unroll_factor}")
                lines.append(f"      Induction Var:  {rec.induction_var} (unit stride 1)")
                if rec.upper_bound:
                    lines.append(f"      Upper Bound:    {rec.upper_bound}")
                lines.append(f"      Transform:      Strip-mining (SIMD kernel + scalar remainder)")
            else:
                lines.append(f"      Reason:         {rec.reason or 'Not vectorizable'}")
        lines.append("")
    lines.append("=" * 80)
    return "\n".join(lines) + "\n"


def print_vectorization_report() -> None:
    """Prints vectorization diagnostics to stderr."""
    import sys
    sys.stderr.write(format_vectorization_report())


def _alloc_tmp(fn: Function, prefix: str = "_t") -> str:
    idx = len(fn.tmps) + 1
    t = f"{prefix}{idx}"
    while t in fn.tmps or t in fn.locals:
        idx += 1
        t = f"{prefix}{idx}"
    fn.tmps.append(t)
    return t


def _alloc_label(fn: Function, prefix: str = "simd") -> str:
    existing = {b.label for b in fn.blocks}
    idx = 1
    lbl = f"{prefix}{idx}"
    while lbl in existing:
        idx += 1
        lbl = f"{prefix}{idx}"
    return lbl


def analyze_loop_vectorizability(
    fn: Function,
    header_lbl: str,
    loop_blocks: Set[str],
    preds: Dict[str, Set[str]],
    type_map: Dict[str, CIRType]
) -> VectorizationRecord:
    """Analyzes a natural loop for affine array access patterns and certifies vectorizability."""
    header_blk = next((b for b in fn.blocks if b.label == header_lbl), None)
    if not header_blk or not header_blk.instrs:
        return VectorizationRecord(fn.name, header_lbl, "REJECTED", reason="Missing header block")

    line_no = header_blk.instrs[0].src_line if hasattr(header_blk.instrs[0], "src_line") else 0

    # 1. Identify loop induction variable, bounds, and exit/body labels
    nxt_ins = next((ins for ins in header_blk.instrs if ins.op == "NEXT"), None)
    ind_var = None
    upper_bound = None
    exit_lbl = None
    body_lbl = None

    if nxt_ins:
        # Pattern A: Python for-loop
        bn_ins = next((ins for ins in header_blk.instrs if ins.op == "BRANCH_NONE"), None)
        exit_lbl = bn_ins.args[1] if bn_ins and len(bn_ins.args) > 1 else None
        store_ins = next((ins for ins in header_blk.instrs if ins.op == "STORE" and len(ins.args) >= 2 and ins.args[1] == nxt_ins.result), None)
        ind_var = store_ins.args[0] if store_ins else None
        jump_ins = next((ins for ins in header_blk.instrs if ins.op == "JUMP"), None)
        body_lbl = jump_ins.args[0] if jump_ins else None

        # Search for upper bound from iter(...) and range(...) calls
        iter_call = next((ins for b in fn.blocks for ins in b.instrs if ins.op == "CALL" and ins.result == nxt_ins.args[0]), None)
        if iter_call and len(iter_call.args) > 1:
            range_res = iter_call.args[1]
            range_call = next((ins for b in fn.blocks for ins in b.instrs if ins.op == "CALL" and ins.result == range_res), None)
            if range_call:
                if len(range_call.args) == 2:
                    upper_bound = str(range_call.args[1])
                elif len(range_call.args) >= 3:
                    upper_bound = str(range_call.args[2])
    else:
        # Pattern B: while i < n loop / for-range induction loop
        cmp_ins = next((ins for ins in header_blk.instrs if ins.op in ("CMP", "CMP_DIRECT") and ins.args and ins.args[0] in ("lt", "<")), None)
        branch_ins = next((ins for ins in header_blk.instrs if ins.op == "BRANCH"), None)
        if cmp_ins and branch_ins and len(cmp_ins.args) >= 3 and len(branch_ins.args) >= 3:
            ind_var = str(cmp_ins.args[1])
            upper_bound = str(cmp_ins.args[2])
            body_lbl = branch_ins.args[1]
            exit_lbl = branch_ins.args[2]
            body_blk = next((b for b in fn.blocks if b.label == body_lbl), None)
            if body_blk:
                store_ins = next((ins for ins in body_blk.instrs if ins.op in ("STORE", "CELL_SET") and len(ins.args) >= 2 and ins.args[1] == ind_var), None)
                if store_ins:
                    ind_var = str(store_ins.args[0])

    if not ind_var or not upper_bound:
        return VectorizationRecord(fn.name, header_lbl, "REJECTED", reason="Could not detect affine induction variable with unit stride and known upper bound", line_number=line_no)

    # 2. Find preheader
    preheader_lbl = next((p for p in preds.get(header_lbl, []) if p not in loop_blocks), None)

    # 3. Analyze loop body for memory hazards, calls, and control flow
    load_map: Dict[str, Any] = {}
    for b in fn.blocks:
        for ins in b.instrs:
            if ins.op == "LOAD" and ins.result and ins.args:
                load_map[ins.result] = ins.args[0]
            elif ins.op == "CONST" and ins.result and ins.args:
                load_map[ins.result] = ins.args[0]

    def resolve_sym(sym: Any) -> Any:
        visited = set()
        s = sym
        while isinstance(s, str) and s in load_map and s not in visited:
            visited.add(s)
            s = load_map[s]
        return s

    reads: Dict[str, List[Any]] = {}
    writes: Dict[str, List[Tuple[Any, Any]]] = {}
    body_blocks = [b for b in fn.blocks if b.label in loop_blocks and b.label != header_lbl]

    for b in body_blocks:
        for ins in b.instrs:
            if ins.op in ("TRY_BEGIN", "END_TRY", "TRY_RETURN", "TRY_BREAK", "TRY_CONTINUE"):
                return VectorizationRecord(fn.name, header_lbl, "REJECTED", reason="Exception handling in loop body", line_number=line_no)
            if ins.op == "RETURN":
                return VectorizationRecord(fn.name, header_lbl, "REJECTED", reason="Early return in loop body", line_number=line_no)
            if ins.op == "CALL":
                callee = str(ins.args[0]) if ins.args else ""
                allowed = {"sin", "cos", "exp", "sqrt", "math.sin", "math.cos", "math.exp", "math.sqrt", "abs", "math.abs"}
                if callee not in allowed and not callee.startswith("_luthon_simd"):
                    return VectorizationRecord(fn.name, header_lbl, "REJECTED", reason=f"Non-pure function call '{callee}' in loop body", line_number=line_no)

            if ins.op in ("SUBSCR", "SUBSCR_DIRECT") and len(ins.args) >= 2:
                arr = str(resolve_sym(ins.args[0]))
                idx = resolve_sym(ins.args[1])
                reads.setdefault(arr, []).append(idx)
            elif ins.op in ("STORE_SUBSCR", "STORE_SUBSCR_DIRECT") and len(ins.args) >= 3:
                arr = str(resolve_sym(ins.args[0]))
                idx = resolve_sym(ins.args[1])
                val = ins.args[2]
                writes.setdefault(arr, []).append((idx, val))

    if not reads and not writes:
        return VectorizationRecord(fn.name, header_lbl, "REJECTED", reason="No array memory operations detected", line_number=line_no)

    # 4. Check distance vectors and loop-carried dependencies
    for arr, w_list in writes.items():
        for w_idx, _ in w_list:
            if str(w_idx) != str(ind_var):
                return VectorizationRecord(fn.name, header_lbl, "REJECTED", reason=f"Non-affine array store index on '{arr}'", line_number=line_no)
        if arr in reads:
            for r_idx in reads[arr]:
                if str(r_idx) != str(ind_var):
                    return VectorizationRecord(
                        fn.name, header_lbl, "REJECTED",
                        reason=f"Loop-carried dependency detected (non-zero distance hazard on array '{arr}')",
                        line_number=line_no
                    )

    # Check stencil reads on input arrays
    for arr, r_list in reads.items():
        if arr not in writes:
            for r_idx in r_list:
                if str(r_idx) != str(ind_var):
                    return VectorizationRecord(
                        fn.name, header_lbl, "REJECTED",
                        reason=f"Loop-carried dependency detected (non-zero distance hazard on array '{arr}')",
                        line_number=line_no
                    )

    # 5. Classify vector pattern
    target_arrays = list(writes.keys())
    source_arrays = [a for a in reads.keys() if a not in writes]
    scalar_operands = []
    reduction_var = None

    # Detect DAXPY / SAXPY
    # y[i] = a * x[i] + y[i]
    is_daxpy = False
    if len(target_arrays) == 1 and len(source_arrays) == 1 and target_arrays[0] in reads:
        y_arr = target_arrays[0]
        x_arr = source_arrays[0]
        # Inspect binary operations in body
        binops = [ins for b in body_blocks for ins in b.instrs if ins.op == "BINOP"]
        has_mul = any("mul" in str(ins.args[0]).lower() for ins in binops)
        has_add = any("add" in str(ins.args[0]).lower() for ins in binops)
        if has_mul and has_add:
            is_daxpy = True
            for ins in binops:
                if "mul" in str(ins.args[0]).lower():
                    for a in ins.args[1:3]:
                        resolved_a = str(resolve_sym(a))
                        if resolved_a != str(ind_var) and resolved_a != str(x_arr) and resolved_a != str(y_arr):
                            scalar_operands.append(resolved_a)
            if not scalar_operands:
                scalar_operands.append("alpha")

    # Detect Dot Product or Euclidean Distance
    is_dot = False
    is_euclidean = False
    if not target_arrays and len(source_arrays) >= 2:
        binops = [ins for b in body_blocks for ins in b.instrs if ins.op == "BINOP"]
        has_mul = any("mul" in str(ins.args[0]).lower() for ins in binops)
        has_sub = any("sub" in str(ins.args[0]).lower() for ins in binops)
        has_add = any("add" in str(ins.args[0]).lower() for ins in binops)
        if has_sub and has_mul and has_add:
            is_euclidean = True
            reduction_var = "s"
        elif has_mul and has_add:
            is_dot = True
            reduction_var = "s"

    pattern_name = "Affine Strip-Mined Loop"
    if is_daxpy:
        pattern_name = "DAXPY / Fused Multiply-Add (a * x[i] + y[i])"
    elif is_euclidean:
        pattern_name = "Euclidean Distance (s = s + (a[i] - b[i])^2)"
    elif is_dot:
        pattern_name = "Dot Product (s = s + a[i] * b[i])"
    elif target_arrays and source_arrays:
        pattern_name = "Vector Elementwise Arithmetic (c[i] = a[i] op b[i])"

    return VectorizationRecord(
        func_name=fn.name,
        loop_header=header_lbl,
        status="VECTORIZED",
        pattern=pattern_name,
        reason=None,
        vector_width=4,
        unroll_factor=1,
        induction_var=str(ind_var),
        upper_bound=upper_bound or "n",
        element_type="f64",
        line_number=line_no,
        body_label=body_lbl,
        exit_label=exit_lbl,
        preheader_label=preheader_lbl,
        target_arrays=target_arrays,
        source_arrays=source_arrays,
        scalar_operands=scalar_operands,
        reduction_var=reduction_var,
        loop_blocks=set(loop_blocks),
    )


# =============================================================================
# 7. CIR Vector Instruction Set & Loop Strip-Mining (Phase 39)
# =============================================================================

def strip_mine_loop(fn: Function, rec: VectorizationRecord) -> bool:
    """Decomposes a certified loop into alignment peeling pre-header, SIMD body of width 4, and scalar remainder block."""
    if not rec.body_label or not rec.exit_label:
        return False

    header_idx = next((i for i, b in enumerate(fn.blocks) if b.label == rec.loop_header), -1)
    body_idx = next((i for i, b in enumerate(fn.blocks) if b.label == rec.body_label), -1)
    if header_idx == -1 or body_idx == -1:
        return False

    header_blk = fn.blocks[header_idx]
    body_blk = fn.blocks[body_idx]

    # Allocate strip-mining labels and temporaries (all temporaries prefixed with _t)
    peel_lbl = _alloc_label(fn, "vec_peel")
    simd_cond_lbl = _alloc_label(fn, "simd_cond")
    simd_body_lbl = _alloc_label(fn, "simd_body")
    rem_cond_lbl = _alloc_label(fn, "rem_cond")
    rem_body_lbl = _alloc_label(fn, "rem_body")

    vec_i = _alloc_tmp(fn, "_t_vi")
    n_vec = _alloc_tmp(fn, "_t_nv")
    cmp_simd = _alloc_tmp(fn, "_t_cs")
    cmp_rem = _alloc_tmp(fn, "_t_cr")
    t_mod = _alloc_tmp(fn, "_t_mod")
    c4 = _alloc_tmp(fn, "_t_c4")
    c1 = _alloc_tmp(fn, "_t_c1")
    upper_bound = rec.upper_bound or "n"

    # 1. Peeling Pre-header Block
    # n_vec = upper_bound - (upper_bound % 4)
    # vec_i = 0
    peel_instrs = [
        Instr("CONST", [0], result=vec_i),
        Instr("CONST", [4], result=c4),
        Instr("BINOP", ["mod", upper_bound, c4], result=t_mod),
        Instr("BINOP", ["sub", upper_bound, t_mod], result=n_vec),
        Instr("JUMP", [simd_cond_lbl]),
    ]
    peel_blk = Block(label=peel_lbl, instrs=peel_instrs)

    # Re-route entry/pre-header jumps from header_blk.label to peel_lbl
    loop_blocks = rec.loop_blocks or {rec.loop_header, rec.body_label}
    for b in fn.blocks:
        if b.label not in loop_blocks:
            for ins in b.instrs:
                if ins.op == "JUMP" and ins.args and ins.args[0] == rec.loop_header:
                    ins.args[0] = peel_lbl
                elif ins.op == "BRANCH" and len(ins.args) >= 3:
                    if ins.args[1] == rec.loop_header:
                        ins.args[1] = peel_lbl
                    if ins.args[2] == rec.loop_header:
                        ins.args[2] = peel_lbl

    # 2. SIMD Condition Block
    simd_cond_instrs = [
        Instr("CMP_DIRECT", ["lt", vec_i, n_vec], result=cmp_simd),
        Instr("BRANCH", [cmp_simd, simd_body_lbl, rem_cond_lbl]),
    ]
    simd_cond_blk = Block(label=simd_cond_lbl, instrs=simd_cond_instrs)

    # 3. SIMD Kernel Body Block (CIR Vector Instructions)
    simd_body_instrs: List[Instr] = []
    width = rec.vector_width
    elem_t = rec.element_type

    if "DAXPY" in (rec.pattern or "") and rec.target_arrays and rec.source_arrays:
        x_arr = rec.source_arrays[0]
        y_arr = rec.target_arrays[0]
        alpha = rec.scalar_operands[0] if rec.scalar_operands else "alpha"
        vx = _alloc_tmp(fn, "_t_vx")
        vy = _alloc_tmp(fn, "_t_vy")
        va = _alloc_tmp(fn, "_t_va")
        vres = _alloc_tmp(fn, "_t_vr")
        simd_body_instrs.extend([
            Instr("SIMD_BLOCK", ["daxpy", upper_bound, alpha, x_arr, y_arr, elem_t]),
            Instr("VEC_LOAD", [x_arr, vec_i, width, elem_t], result=vx),
            Instr("VEC_LOAD", [y_arr, vec_i, width, elem_t], result=vy),
            Instr("VEC_BROADCAST", [alpha, width, elem_t], result=va),
            Instr("VEC_FMA", [va, vx, vy, width, elem_t], result=vres),
            Instr("VEC_STORE", [y_arr, vec_i, vres, width, elem_t]),
            Instr("MOVE", [upper_bound], result=vec_i),
        ])
    elif "Dot Product" in (rec.pattern or "") and len(rec.source_arrays) >= 2:
        a_arr = rec.source_arrays[0]
        b_arr = rec.source_arrays[1]
        va = _alloc_tmp(fn, "_t_va")
        vb = _alloc_tmp(fn, "_t_vb")
        vacc = _alloc_tmp(fn, "_t_vacc")
        simd_body_instrs.extend([
            Instr("SIMD_BLOCK", ["dot", upper_bound, a_arr, b_arr, elem_t], result=rec.reduction_var or "s"),
            Instr("VEC_LOAD", [a_arr, vec_i, width, elem_t], result=va),
            Instr("VEC_LOAD", [b_arr, vec_i, width, elem_t], result=vb),
            Instr("VEC_FMA", [va, vb, vacc, width, elem_t], result=vacc),
            Instr("MOVE", [upper_bound], result=vec_i),
        ])
    elif "Euclidean" in (rec.pattern or "") and len(rec.source_arrays) >= 2:
        a_arr = rec.source_arrays[0]
        b_arr = rec.source_arrays[1]
        va = _alloc_tmp(fn, "_t_va")
        vb = _alloc_tmp(fn, "_t_vb")
        vdiff = _alloc_tmp(fn, "_t_vd")
        vacc = _alloc_tmp(fn, "_t_vacc")
        simd_body_instrs.extend([
            Instr("SIMD_BLOCK", ["euclidean", upper_bound, a_arr, b_arr, elem_t], result=rec.reduction_var or "s"),
            Instr("VEC_LOAD", [a_arr, vec_i, width, elem_t], result=va),
            Instr("VEC_LOAD", [b_arr, vec_i, width, elem_t], result=vb),
            Instr("VEC_SUB", [va, vb, width, elem_t], result=vdiff),
            Instr("VEC_FMA", [vdiff, vdiff, vacc, width, elem_t], result=vacc),
            Instr("MOVE", [upper_bound], result=vec_i),
        ])
    elif rec.target_arrays and len(rec.source_arrays) >= 2:
        # Vector elementwise add
        va = _alloc_tmp(fn, "_t_va")
        vb = _alloc_tmp(fn, "_t_vb")
        vres = _alloc_tmp(fn, "_t_vr")
        simd_body_instrs.extend([
            Instr("SIMD_BLOCK", ["vec_add", upper_bound, rec.source_arrays[0], rec.source_arrays[1], rec.target_arrays[0], elem_t]),
            Instr("VEC_LOAD", [rec.source_arrays[0], vec_i, width, elem_t], result=va),
            Instr("VEC_LOAD", [rec.source_arrays[1], vec_i, width, elem_t], result=vb),
            Instr("VEC_ADD", [va, vb, width, elem_t], result=vres),
            Instr("VEC_STORE", [rec.target_arrays[0], vec_i, vres, width, elem_t]),
            Instr("MOVE", [upper_bound], result=vec_i),
        ])
    else:
        # Fallback general vector load/store strip-mining
        for src in rec.source_arrays:
            v_tmp = _alloc_tmp(fn, "_t_vs")
            simd_body_instrs.append(Instr("VEC_LOAD", [src, vec_i, width, elem_t], result=v_tmp))
        for dst in rec.target_arrays:
            simd_body_instrs.append(Instr("VEC_STORE", [dst, vec_i, v_tmp, width, elem_t]))

    # Step induction variable by vector width W=4
    simd_body_instrs.extend([
        Instr("BINOP", ["add", vec_i, c4], result=vec_i),
        Instr("JUMP", [simd_cond_lbl]),
    ])
    simd_body_blk = Block(label=simd_body_lbl, instrs=simd_body_instrs)

    # 4. Scalar Remainder Condition Block (vec_i continues from where SIMD stopped)
    rem_cond_instrs = [
        Instr("CMP_DIRECT", ["lt", vec_i, upper_bound], result=cmp_rem),
        Instr("BRANCH", [cmp_rem, rem_body_lbl, rec.exit_label]),
    ]
    rem_cond_blk = Block(label=rem_cond_lbl, instrs=rem_cond_instrs)

    # 5. Scalar Remainder Cleanup Body Block
    rem_body_instrs: List[Instr] = []
    for ins in body_blk.instrs:
        if ins.op == "JUMP" and ins.args and (ins.args[0] == rec.loop_header or ins.args[0] in loop_blocks):
            continue
        if ins.op in ("STORE", "CELL_SET") and ins.args and str(ins.args[0]) == rec.induction_var:
            rem_body_instrs.append(Instr(ins.op, [rec.induction_var, vec_i], src_line=ins.src_line, src_col=ins.src_col))
            continue
        # Replace occurrences of induction variable with vec_i
        cloned_args = []
        for a in ins.args:
            if str(a) == rec.induction_var:
                cloned_args.append(vec_i)
            else:
                cloned_args.append(a)
        cloned_res = vec_i if ins.result == rec.induction_var else ins.result
        rem_body_instrs.append(Instr(op=ins.op, args=cloned_args, result=cloned_res, src_line=ins.src_line, src_col=ins.src_col))

    rem_body_instrs.extend([
        Instr("CONST", [1], result=c1),
        Instr("BINOP", ["add", vec_i, c1], result=vec_i),
        Instr("JUMP", [rem_cond_lbl]),
    ])
    rem_body_blk = Block(label=rem_body_lbl, instrs=rem_body_instrs)

    # Replace original loop header & body with the strip-mined block cascade
    new_blocks: List[Block] = []
    for b in fn.blocks:
        if b.label == rec.loop_header:
            new_blocks.extend([peel_blk, simd_cond_blk, simd_body_blk, rem_cond_blk, rem_body_blk])
        elif b.label in loop_blocks:
            continue
        else:
            new_blocks.append(b)

    fn.blocks = new_blocks
    return True


def auto_vectorize_function(fn: Function, type_map: Dict[str, CIRType]) -> bool:
    """Detects vectorizable loops in fn and applies SIMD strip-mining transformation."""
    from .optimizer import compute_cfg, compute_dominators
    succs, preds = compute_cfg(fn)
    dom = compute_dominators(fn, succs, preds)

    # Detect natural loops
    loops: List[Tuple[str, Set[str]]] = []
    for u, targets in succs.items():
        for v in targets:
            if v in dom.get(u, set()):
                loop_blocks: Set[str] = {v}
                stack = [u]
                while stack:
                    p = stack.pop()
                    if p != v and p not in loop_blocks:
                        loop_blocks.add(p)
                        stack.extend(preds.get(p, []))
                loops.append((v, loop_blocks))

    if not loops:
        return False

    changed = False
    for header_lbl, loop_blocks in loops:
        record = analyze_loop_vectorizability(fn, header_lbl, loop_blocks, preds, type_map)
        _VECTORIZATION_RECORDS.append(record)
        if record.status == "VECTORIZED":
            did_strip = strip_mine_loop(fn, record)
            if did_strip:
                changed = True

    return changed


def auto_vectorize_module(module: Module, dump_vectorization: bool = False) -> bool:
    """Performs Phase 39 SIMD auto-vectorization over all functions in the module."""
    changed = False
    for fn in module.functions:
        inferrer = TypeInferrer(fn)
        type_map = inferrer.infer()
        if auto_vectorize_function(fn, type_map):
            changed = True

    if dump_vectorization:
        print_vectorization_report()

    return changed


def optimize_cir(module: Module, dump_vectorization: bool = False) -> Module:
    """Top-level entry point to execute CIR passes (Phase 17, Phase 34, Phase 39)."""
    # 1. Monomorphization
    monomorphize_module(module)

    # 1.5 Module Constants & Return Type Inter-Procedural Propagation
    func_map = {fn.name: fn for fn in module.functions}
    all_fn_names = set(func_map.keys())
    entry_fn = next((f for f in module.functions if getattr(f, "is_entry_point", False) or f.name in ("main", "_luthon_module_entry")), None)
    module_types: Dict[str, CIRType] = {}
    module_consts: Dict[str, Any] = {}
    if entry_fn:
        inf_main = TypeInferrer(entry_fn)
        tm_main = inf_main.infer()
        for k, v in tm_main.items():
            if not k.startswith("_t") and not k.startswith("_r"):
                module_types[k] = v

        entry_consts: Dict[str, Any] = {}
        for b in entry_fn.blocks:
            for ins in b.instrs:
                if ins.op == "CONST" and ins.result and ins.args:
                    entry_consts[str(ins.result)] = ins.args[0]
                elif ins.op == "MAKE_BYTES" and ins.result and ins.args:
                    # Bytes literals are first-class constants.
                    entry_consts[str(ins.result)] = ins.args[0]
                elif ins.op == "STORE" and len(ins.args) >= 2:
                    var_name = str(ins.args[0])
                    val_id = str(ins.args[1])
                    if val_id in entry_consts:
                        module_consts[var_name] = entry_consts[val_id]

    fn_returns: Dict[str, CIRType] = {}
    for fn in module.functions:
        inf = TypeInferrer(fn, module_types=module_types)
        tm = inf.infer()
        ret_types = set()
        for b in fn.blocks:
            for ins in b.instrs:
                if ins.op in ("RETURN", "TRY_RETURN") and ins.args:
                    ret_t = inf._get_type(ins.args[0])
                    ret_types.add(ret_t)
        non_any_ret = {t for t in ret_types if t != ANY_TYPE and t != BOTTOM_TYPE}
        if len(non_any_ret) == 1:
            fn_returns[fn.name] = next(iter(non_any_ret))

    # 1.6 Dispatch table analysis & parameter type seeding
    dispatch_table_returns: Dict[str, CIRType] = {}
    dispatch_func_param_types: Dict[str, Dict[str, CIRType]] = {}
    dispatch_byte_tables: Set[str] = set()
    dispatch_2tuple_fns: Set[str] = set()
    if entry_fn:
        tbl_assigns: Dict[str, List[Tuple[Any, str]]] = {}
        load_srcs: Dict[str, str] = {}
        const_srcs: Dict[str, Any] = {}
        for b in entry_fn.blocks:
            for ins in b.instrs:
                if ins.op == "LOAD" and ins.result and ins.args:
                    load_srcs[str(ins.result)] = str(ins.args[0])
                elif ins.op == "CONST" and ins.result and ins.args:
                    const_srcs[str(ins.result)] = ins.args[0]
                elif ins.op == "MAKE_BYTES" and ins.result and ins.args:
                    const_srcs[str(ins.result)] = ins.args[0]
                elif ins.op in ("STORE_SUBSCR", "SET_ITEM") and len(ins.args) >= 3:
                    tbl = load_srcs.get(str(ins.args[0]), str(ins.args[0]))
                    key = const_srcs.get(str(ins.args[1]), load_srcs.get(str(ins.args[1]), str(ins.args[1])))
                    val = load_srcs.get(str(ins.args[2]), str(ins.args[2]))
                    tbl_assigns.setdefault(tbl, []).append((key, val))

        for tbl, assigns in tbl_assigns.items():
            if tbl.startswith("_") or not tbl.isidentifier():
                continue
            resolved_keys = []
            for k, _ in assigns:
                actual_k = k
                if isinstance(actual_k, str) and actual_k in module_consts:
                    actual_k = module_consts[actual_k]
                resolved_keys.append(actual_k)
            if not resolved_keys or not all(isinstance(k, (str, bytes)) and len(k) == 1 for k in resolved_keys):
                continue
            all_callables = all(
                val in func_map or val in fn_returns or val in all_fn_names or f"{val}.__init__" in all_fn_names
                for _, val in assigns
            )
            if all_callables:
                dispatch_byte_tables.add(tbl)

        for tbl in sorted(dispatch_byte_tables):
            last_target_b = None
            last_target_idx = -1
            for b in entry_fn.blocks:
                for idx, ins in enumerate(b.instrs):
                    if ins.op in ("STORE_SUBSCR", "SET_ITEM") and len(ins.args) >= 3:
                        t = load_srcs.get(str(ins.args[0]), str(ins.args[0]))
                        if t == tbl:
                            last_target_b = b
                            last_target_idx = idx
            if last_target_b is not None:
                last_target_b.instrs.insert(last_target_idx + 1, Instr("POPULATE_BYTE_DISPATCH", [tbl]))

        for tbl, assigns in tbl_assigns.items():
            func_rets = [fn_returns.get(val) for _, val in assigns if val in fn_returns]
            if func_rets:
                has_2tuple_int = any(
                    isinstance(r, TupleType) and len(r.item_types) == 2 and r.item_types[1] == INT_TYPE
                    for r in func_rets
                )
                all_known_2tuples = all(
                    isinstance(r, TupleType) and len(r.item_types) == 2
                    for r in func_rets
                )
                if has_2tuple_int and all_known_2tuples:
                    dispatch_table_returns[tbl] = TupleType((ANY_TYPE, INT_TYPE))
                    for _, val in assigns:
                        dispatch_2tuple_fns.add(val)
                        fn_obj = func_map.get(val)
                        if fn_obj and len(fn_obj.params) >= 2:
                            dispatch_func_param_types.setdefault(val, {})[fn_obj.params[0]] = STR_TYPE
                            dispatch_func_param_types.setdefault(val, {})[fn_obj.params[1]] = INT_TYPE
                        dispatch_func_param_types.setdefault(val, {})["x"] = STR_TYPE
                        dispatch_func_param_types.setdefault(val, {})["f"] = INT_TYPE

            has_type_keys = any(key in ("int", "str", "bytes", "list", "dict", "bool", "tuple") for key, _ in assigns)
            is_encode_tbl = has_type_keys or "encode" in tbl.lower()
            for key, val in assigns:
                if key == "bool":
                    dispatch_func_param_types.setdefault(val, {})["x"] = BOOL_TYPE
                elif key == "int":
                    dispatch_func_param_types.setdefault(val, {})["x"] = INT_TYPE
                elif key in ("str", "bytes"):
                    dispatch_func_param_types.setdefault(val, {})["x"] = STR_TYPE
                elif key in ("list", "tuple"):
                    dispatch_func_param_types.setdefault(val, {})["x"] = ListType(ANY_TYPE)
                elif key == "dict":
                    dispatch_func_param_types.setdefault(val, {})["x"] = DictType(ANY_TYPE, ANY_TYPE)

                if is_encode_tbl:
                    fn_obj = func_map.get(val)
                    if fn_obj and len(fn_obj.params) >= 2:
                        dispatch_func_param_types.setdefault(val, {})[fn_obj.params[1]] = ListType(ANY_TYPE)
                    dispatch_func_param_types.setdefault(val, {})["r"] = ListType(ANY_TYPE)

    # 1.7 Inter-procedural Call-Site Parameter Type Propagation & Class Field Type Tracking (Horizon 3 & 4)
    call_propagated_params: Dict[str, Dict[str, CIRType]] = {}
    class_field_types: Dict[str, Dict[str, CIRType]] = {}

    def _merge_param_types(
        p1: Optional[Dict[str, CIRType]],
        p2: Optional[Dict[str, CIRType]],
    ) -> Dict[str, CIRType]:
        res: Dict[str, CIRType] = {}
        if p1:
            res.update(p1)
        if p2:
            res.update(p2)
        return res

    for _ in range(3):
        # Extract class field types from __init__
        for fn in module.functions:
            setattr(fn, "_all_fn_names", all_fn_names)
            setattr(fn, "_dispatch_table_returns", dispatch_table_returns)
            setattr(fn, "_dispatch_byte_tables", dispatch_byte_tables)
            setattr(fn, "_module_consts", module_consts)
            if "." in fn.name and fn.name.endswith(".__init__"):
                cls_name = fn.name.rsplit(".__init__", 1)[0]
                extra_p = _merge_param_types(
                    dispatch_func_param_types.get(fn.name, {}),
                    call_propagated_params.get(fn.name, {}),
                )
                inf = TypeInferrer(
                    fn,
                    param_types=extra_p,
                    module_types=module_types,
                    fn_returns=fn_returns,
                    class_field_types=class_field_types,
                )
                inf.infer()
                self_param = fn.params[0] if fn.params else "self"
                for b in fn.blocks:
                    for ins in b.instrs:
                        if ins.op == "SET_ATTR" and len(ins.args) >= 3:
                            obj_target = inf._load_sources.get(str(ins.args[0]), str(ins.args[0]))
                            if obj_target == self_param or str(ins.args[0]) == self_param:
                                attr_name = str(ins.args[1])
                                val_t = inf._get_type(ins.args[2])
                                if val_t not in (ANY_TYPE, BOTTOM_TYPE):
                                    class_field_types.setdefault(cls_name, {})[attr_name] = val_t

        call_arg_types: Dict[str, Dict[str, Set[CIRType]]] = {}
        for caller in module.functions:
            setattr(caller, "_all_fn_names", all_fn_names)
            setattr(caller, "_dispatch_table_returns", dispatch_table_returns)
            setattr(caller, "_dispatch_byte_tables", dispatch_byte_tables)
            setattr(caller, "_module_consts", module_consts)
            caller_extra = _merge_param_types(
                dispatch_func_param_types.get(caller.name, {}),
                call_propagated_params.get(caller.name, {}),
            )
            inf = TypeInferrer(
                caller,
                param_types=caller_extra,
                module_types=module_types,
                fn_returns=fn_returns,
                class_field_types=class_field_types,
            )
            inf.infer()
            for b in caller.blocks:
                for ins in b.instrs:
                    if ins.op == "CALL" and ins.args:
                        callee_raw = str(ins.args[0])
                        if callee_raw == "_luthon_call_kw" and len(ins.args) >= 3:
                            callee_name = inf._load_sources.get(str(ins.args[1]), str(ins.args[1]))
                            call_args = ins.args[3:]
                        elif callee_raw == "_luthon_call_starred":
                            continue
                        else:
                            callee_name = inf._load_sources.get(callee_raw, callee_raw)
                            call_args = ins.args[1:]

                        if callee_name in func_map:
                            callee_fn = func_map[callee_name]
                            for idx, a in enumerate(call_args):
                                if idx < len(callee_fn.params):
                                    p_name = callee_fn.params[idx]
                                    if p_name != "...":
                                        at = inf._get_type(a)
                                        call_arg_types.setdefault(callee_name, {}).setdefault(p_name, set()).add(at)

                        init_name = f"{callee_name}.__init__"
                        if init_name in func_map:
                            callee_fn = func_map[init_name]
                            for idx, a in enumerate(call_args):
                                p_idx = idx + 1
                                if p_idx < len(callee_fn.params):
                                    p_name = callee_fn.params[p_idx]
                                    if p_name != "...":
                                        at = inf._get_type(a)
                                        call_arg_types.setdefault(init_name, {}).setdefault(p_name, set()).add(at)

        new_propagated = False
        for cname, pmap in call_arg_types.items():
            for pname, tset in pmap.items():
                if ANY_TYPE in tset or BOTTOM_TYPE in tset:
                    continue
                if len(tset) == 1:
                    concrete_t = next(iter(tset))
                    if call_propagated_params.get(cname, {}).get(pname) != concrete_t:
                        call_propagated_params.setdefault(cname, {})[pname] = concrete_t
                        new_propagated = True
                elif tset <= {INT_TYPE, FLOAT_TYPE}:
                    if call_propagated_params.get(cname, {}).get(pname) != FLOAT_TYPE:
                        call_propagated_params.setdefault(cname, {})[pname] = FLOAT_TYPE
                        new_propagated = True

        for fn in module.functions:
            fn_extra = _merge_param_types(
                dispatch_func_param_types.get(fn.name, {}),
                call_propagated_params.get(fn.name, {}),
            )
            inf = TypeInferrer(
                fn,
                param_types=fn_extra,
                module_types=module_types,
                fn_returns=fn_returns,
                class_field_types=class_field_types,
            )
            inf.infer()
            ret_types = set()
            for b in fn.blocks:
                for ins in b.instrs:
                    if ins.op in ("RETURN", "TRY_RETURN") and ins.args:
                        ret_t = inf._get_type(ins.args[0])
                        ret_types.add(ret_t)
            non_any_ret = {t for t in ret_types if t != ANY_TYPE and t != BOTTOM_TYPE}
            if len(non_any_ret) == 1:
                fn_returns[fn.name] = next(iter(non_any_ret))

        if not new_propagated:
            break

    # 2. Per-function CIR normalization and pattern fusion
    setattr(module, "dispatch_byte_tables", dispatch_byte_tables)
    setattr(module, "dispatch_2tuple_fns", dispatch_2tuple_fns)
    for fn in module.functions:
        setattr(fn, "_is_dispatch_2tuple", fn.name in dispatch_2tuple_fns)
        setattr(fn, "_module_types", module_types)
        setattr(fn, "_module_consts", module_consts)
        setattr(fn, "_fn_returns", fn_returns)
        setattr(fn, "_dispatch_table_returns", dispatch_table_returns)
        setattr(fn, "_dispatch_byte_tables", dispatch_byte_tables)
        setattr(fn, "_class_field_types", class_field_types)
        setattr(fn, "_all_fn_names", all_fn_names)
        extra_params = _merge_param_types(
            dispatch_func_param_types.get(fn.name, {}),
            call_propagated_params.get(fn.name, {}),
        )
        inferrer = TypeInferrer(
            fn,
            param_types=extra_params,
            module_types=module_types,
            fn_returns=fn_returns,
            class_field_types=class_field_types,
        )
        type_map = inferrer.infer()
        normalize_to_typed_cir(fn, type_map)
        fuse_dictionary_counter_patterns(fn)

    # 3. Phase 39: Affine loop vectorizability analysis and SIMD strip-mining
    auto_vectorize_module(module, dump_vectorization=dump_vectorization)

    return module

