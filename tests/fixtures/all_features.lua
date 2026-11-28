-- Luthon runtime helpers
local bit = require('bit')
if not _G._luthon_none then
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
all = all or function(t) for _,v in ipairs(t) do if not v then return false end end return true end

local os = require('os')
local sqrt = require('math').sqrt
x = 5
x = x + 3
function f(a, b)
    if b == nil then b = 2 end
    if _luthon_truthy(a > b) then
        return a
    elseif _luthon_cmp('==', a, b) then
        return 0
    else
        return b
    end
end
local A = {}
    A.__index = A
    setmetatable(A, {__call = function(cls, ...) return cls.new(...) end})
    function A.new(...)
        local self = setmetatable({}, A)
        if self.init then self:init(...) end
        return self
    end
    function A:__init__(v)
        self.v = v
    end
    function A:get()
        return self.v
    end
a = A(10)
print(a:get())
y = (function() local r={}; for _,i in ipairs({1, 2, 3}) do if i > 1 then r[#r+1]=(i * 2) end end return r end)()
d = (function() local r={}; for _,k in ipairs({1, 2, 3}) do if true then r[k]=(k * k) end end return r end)()
s = (function() local r={}; for _,i in ipairs({1, 2, 3}) do if true then r[i]=true end end return r end)()
t = {1, 2, 3}
do
    local __tmp = (function() local r={}; local i=0; for idx=0,2,1 do i=i+1; r[i]=t[idx] end return r end)()
    u = __tmp[1]
    v = __tmp[2]
end
z = (false and x or 7)
local __ok, __err = pcall(function()
    error(ValueError('boom'))
end)
if not __ok then
    if tostring(__err):find('ValueError') then
        local e = __err
        print(e)
    end
end
print('done')
assert(_luthon_cmp('==', 1, 1), 'ok')
fh = {['__enter__'] = function(self) return _G._luthon_none end, ['__exit__'] = function(self) return _G._luthon_none end}
local __ctx0 = fh
if __ctx0.__enter__ then __ctx0:__enter__() end
do
    -- pass
end
if __ctx0.__exit__ then __ctx0:__exit__() end
lambda_fn = function(x) return (x + 1) end
print(lambda_fn(5))
for _, i in ipairs({1, 2, 3}) do
    if _luthon_truthy(_luthon_cmp('==', i, 2)) then
        -- continue (not native in Lua; use goto)
        goto __continue
    end
    if _luthon_truthy(_luthon_cmp('==', i, 3)) then
        break
    end
    ::__continue::
end
-- for-else (approximated)
print('no break')
while _luthon_truthy(false) do
    -- pass
end
print(sqrt(16))
print(os.path.join('a', 'b'))
