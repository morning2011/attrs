# 请求转换器复用的上下文诊断

## 1. 背景与结论

业务侧希望让 attrs 字段的转换规则同时承担两件事：

1. **构造入口**：外部请求（按租户配置）把入参转换成内部存储值；
2. **修改入口**：对象构造完成后，对同一字段再次赋值时复用同一套规则。

模型中字段是**私有存储属性**（如 `_tenant_id`、`_amount`），外部请求通过另外的构造名（`alias`，如 `tenantId`、`amount`）传参。

**结论先行：可以复用，但 `attrs.Converter(..., takes_self=True)` 拿到的 `self` 在两个入口下处于完全不同的生命周期阶段。直接让同一条规则无条件读取 `self` 上的其他字段，会命中三类问题：**

- 构造期读到**尚未成立**的字段（`AttributeError`）；
- 修改期读到**属于旧请求状态**的值（陈旧上下文）；
- 转换失败时，异常里携带的是字段定义信息（存储名/`alias` 混杂），若不主动映射，业务报错会挂到错误的请求字段名下。

下面按 attrs 的真实执行模型逐条说明，并给出划清入口状态边界的接入建议。

---

## 2. attrs 两个入口的真实执行模型

### 2.1 构造入口：生成的 `__init__` 按声明顺序逐字段转换

attrs 在类创建时生成 `__init__`，对每个字段按**声明顺序**执行：default factory → converter，全部字段处理完后才统一跑 validators，最后才是 `__attrs_post_init__`（见 `docs/init.md` 的 "Order of Execution"，以及 `src/attr/_make.py:2232-2397` 的脚本生成逻辑）。

带 `takes_self=True` 的 converter，其调用形式由 `Converter._fmt_converter_call` 拼成（`src/attr/_make.py:3205-3220`）：

```python
__attr_converter__amount(value, self, attr_dict['_amount'])
```

这里的 `self` 是**正在构造中、尚未完成的实例**。官方对 `takes_self` 的措辞就是 "the **partially initialized** instance"（`src/attr/_make.py:3152-3155`）。实测：

```text
@attrs.define
class Req3:
    _amount    = field(alias="amount",   converter=Converter(conv, takes_self=True, ...))
    _tenant_id = field(alias="tenantId")

Req3(amount="1", tenantId=10)
-> AttributeError: 'Req3' object has no attribute '_tenant_id'
```

即使调用方把 `tenantId` 放在参数里，因为它在 `_amount` **之后声明**，转换 `_amount` 时该槽位还不存在。**入参是否齐全与 `self` 上字段是否已成立是两回事**，成立与否只取决于声明顺序。

### 2.2 修改入口：`__setattr__` 钩子在"完整旧实例"上跑

`attrs.define` 默认 `on_setattr = pipe(setters.convert, setters.validate)`（`src/attr/_make.py:57`），并为类生成 `__setattr__`（`src/attr/_make.py:1174-1222`）。其中 `setters.convert`（`src/attr/setters.py:59-76`）对带 `Converter` 的规则以 `(new_value, instance, attrib)` 调用——这里的 `instance` 是**已经完整构造、带着上一轮状态的实例**。

关键：`__setattr__` 的分发表 `sa_attrs` 以 **`Attribute.name`（存储名）** 为键（`_make.py:1179`、`1196`），**不识别 `alias`**。实测：

```text
r._amount = "5"     # OK，命中转换钩子
r.amount  = "5"     # AttributeError: 'Req2' object has no attribute 'amount'
```

也就是说，外部请求名 `amount` 只在 `__init__` 形参层面存在；构造后的修改通道里，`alias` 不是一个可赋值属性。**任何"修改请求"都必须先由接入层把外部字段名翻译成存储名，再赋值**，否则要么绕开钩子、要么直接报错。

### 2.3 第三条修改路径：`attrs.evolve` 是"重新构造"，不是"原地修改"

`attrs.evolve(inst, **changes)` 内部是 `cls(**changes)`（`src/attr/_make.py:634-644`）：它把旧实例各字段的当前值以 **`alias` 为键**补进 `changes`，然后 new 一个全新对象。实测 converter 读到的 `self`：

```text
R(amount="1")        -> current self.amount = '<UNSET>'
o.amount = "2"       -> current self.amount = 1        # 原地 setattr：看得到旧值
attrs.evolve(o, amount="3") -> current self.amount = '<UNSET>'  # 全新实例：看不到旧值
```

这带来一个容易踩的反直觉点：**同样是"修改"，原地 `setattr` 的 converter 能读到旧值，`evolve` 的 converter 读到的是一个空的新实例**。把"读取旧请求状态"写进共享规则，在两条修改路径上行为不一致。

> 附带确认：字段同时声明 `converter=` 与 `on_setattr=setters.convert` 时，构造期转换只执行一次（生成的 `__init__` 直接内联 converter 调用，不走 `__setattr__`），setattr 期再执行一次，不存在构造期双重转换。

---

## 3. 复用会读到的三类不可靠上下文

### 3.1 尚未成立的上下文（构造期 / evolve 期）

- 依赖**声明在后面**的字段：槽位未建立，`getattr` 直接 `AttributeError`（见 2.1 实测）。
- 依赖 `__attrs_post_init__` 才产出的派生字段：post-init 在所有 converter 之后运行（`_make.py:2396-2397`），构造期必然读不到。
- `init=False` 且靠 factory/post-init 填充的私有字段，同理在其他字段的 converter 里不可见。
- `evolve` 走全新实例（2.3），即使旧对象上这些字段都有值，新实例里后声明字段依旧未成立。

### 3.2 属于旧请求状态的上下文（原地 setattr 期）

- 原地赋值时 `self.<同一字段>` 仍是**上一轮的旧值**，新值要等 converter 返回后才落库（`setters.py:74` 先 `c(...)` 后由 `__setattr__` 写回）。若规则用"当前值 + 新入参"做增量计算，构造期读到的是缺失、setattr 期读到的是旧值，同一份规则两种语义。
- 跨字段依赖更危险：转换 `_b` 时读 `self._a`，若 `_a` 尚未在本次修改中被更新，读到的是旧请求残留；而构造期该值可能根本不存在。规则无法仅凭 `self` 判断自己处于哪一种生命周期。
- 租户配置若被缓存/缓存在实例上（如 `self._tenant_cfg`），原地修改一个字段时 converter 会沿用实例既有的租户上下文。这在"租户不可变"时是合理的，但在"允许切换租户"的请求里会用上一个租户的规则解释新租户的入参——**陈旧上下文导致跨租户错配**。

### 3.3 字段身份混淆：存储名 vs 构造名

- `Attribute.name` 是私有存储名（`_amount`），`Attribute.alias` 才是外部构造名（`amount`，默认别名由 `_default_init_alias_for` 做去前导下划线处理，`_make.py:2451-2459`）。
- converter 收到的 `field` 参数是 `Attribute` 对象；规则内若用 `field.name` 拼报错，抛出的会是 `_amount`，外部请求里根本没有这个字段。
- `__setattr__` 只认存储名（2.2），接入层若误把请求名直接 `setattr`，会在转换发生**之前**就抛 `AttributeError`，错误同样挂不到正确的请求字段上。

---

## 4. 转换失败的错误归属问题

attrs **不包装、不接管 converter 抛出的异常**。实测 `int("oops")` 的 `ValueError` 原样穿透生成的 `__init__`：

```text
ValueError: invalid literal for int() with base 10: 'oops'
  frame: __init__ <attrs generated methods __main__.Req>
  frame: conv_b  probe.py
```

attrs 侧没有等价于 validator 的 `(消息, Attribute, 值)` 三元组异常（对比 validator 的 `TypeError: ("'x' must be ...", Attribute(...), ...)`，见 `docs/examples.md:467`）。因此：

1. 转换失败默认**不带任何字段标识**，堆栈里只有 converter 自己的函数名；
2. 多字段批量绑定（如从 dict/JSON 一次性构造）时，无法从异常反推是哪个请求字段出错；
3. 若规则内部自己 `raise ValueError(field.name + ...)`，又会把私有存储名 `_amount` 暴露给外部，违背"报错归属到请求字段"的要求。

结论：**字段到请求名的错误映射必须由接入层显式建立，attrs 不会代劳。**

---

## 5. 接入建议：划清不同入口可依赖的实例状态

### 5.1 给共享规则定义明确的"状态契约"

把每条转换规则可依赖的输入收敛为三类，并在代码评审中按此约束：

| 数据来源 | 构造入口 `__init__` / `evolve` | 原地修改 `setattr` | 是否允许规则依赖 |
|---|---|---|---|
| `value`（入参） | 本次请求值 | 本次新值 | ✅ 唯一无条件可靠的输入 |
| `field`（`Attribute`） | 始终可用 | 始终可用 | ✅ 可用于读 `metadata`/`alias`，**不要用 `field.name` 对外报错** |
| `self` 上其他字段 | 仅**先声明**字段已成立；后声明/post-init 派生字段不可用 | 全字段可用，但可能是**旧请求状态** | ⚠️ 受限，见 5.2 |
| `self` 上同字段旧值 | 不存在（`AttributeError`/缺省） | 上一轮旧值 | ❌ 禁止用于决定新值的语义 |

配套约束：

- **纯值转换优先**：能做成单参数 `converter=f(value)`（或只用 `field.metadata` 里的静态配置）的规则，不声明 `takes_self`，从根上消除上下文问题。租户差异放进 `field.metadata`（按租户的规则表）而不是实例字段。
- 必须 `takes_self` 时，只允许读取**声明顺序严格在前**的字段，并把该顺序约束写进类定义注释；对可能缺失的字段一律 `getattr(inst, name, None)` 并显式处理 `None`，不要让 `AttributeError` 泄漏成业务错误。
- 需要"全字段就绪"的转换（跨字段校验/派生）放到 `__attrs_post_init__` 或 validator 阶段（validator 在全部字段赋值后运行，可安全读全实例），不要塞进 converter。

### 5.2 租户上下文：在入口处解析，不依赖实例旧状态

- 构造期：把租户配置作为**入参的一部分**显式传入（独立字段或 `Converter` 的闭包工厂），converter 通过 `field.metadata` 或工厂闭包拿规则，不读 `self._tenant_id`。
- 原地修改期：若租户在对象生命周期内不可变，读取 `self._tenant_id` 是安全的，但应在类文档中固化"租户不可变"这一不变量；若允许变更租户，**先整体重新构造（`evolve`/新建）而非逐字段 setattr**，避免新入参被旧租户规则解释。
- 不要让 converter 隐式读取全局/线程局部的"当前租户"——构造与修改可能发生在不同请求线程，隐式上下文是最难排查的陈旧状态来源。

### 5.3 三个入口各自的状态边界（建议固化为接入规范）

1. **构造入口（`__init__`，含 `evolve` 内部的重建）**
   - 可依赖：`value`、`field`、声明在前的字段；
   - 不可依赖：后声明字段、post-init 派生字段、同字段旧值（不存在）；
   - `evolve` 注意：`self` 是全新空实例，旧值只通过 `changes`（按 `alias` 键）进入，规则不要指望从 `self` 读旧状态。
2. **原地修改入口（`obj._storage = new`）**
   - 可依赖：`value`、`field`、完整实例；
   - 风险：实例字段可能是旧请求状态；同字段旧值仅供审计/对比，不参与新值计算；
   - 只能用**存储名**赋值；接入层负责 `alias → name` 翻译。
3. **批量绑定/反序列化入口（接入层自有代码）**
   - 负责请求字段名 ↔ `Attribute.alias` ↔ `Attribute.name` 的双向映射；
   - 逐字段捕获转换异常并归属到请求字段名（见 5.4），不要让裸 `ValueError` 穿透到协议层。

### 5.4 让转换失败始终归属到正确的请求字段

建议在接入层（而不是 converter 内部）统一包装，利用 `fields(cls)` 拿到的 `Attribute.alias` 做映射：

```python
import attrs

class FieldConversionError(ValueError):
    def __init__(self, request_field, value, cause):
        super().__init__(f"invalid value for {request_field!r}: {value!r} ({cause})")
        self.request_field = request_field
        self.value = value
        self.__cause__ = cause

def bind_request(cls, payload: dict):
    """payload 的键是外部请求字段名（= alias）。"""
    by_alias = {a.alias: a for a in attrs.fields(cls)}
    kwargs, errors = {}, []
    for req_field, value in payload.items():
        attr = by_alias.get(req_field)
        if attr is None:
            errors.append(f"unknown field {req_field!r}")
            continue
        try:
            # 构造入口：让生成的 __init__ 执行 converter；这里只做隔离转换以便定位字段
            kwargs[req_field] = _convert_one(attr, value)
        except Exception as e:  # converter 异常不被 attrs 包装，必须在此捕获
            errors.append(FieldConversionError(req_field, value, e))
    if errors:
        raise ValueError(errors)  # 或业务统一的请求校验异常
    return cls(**kwargs)

def _convert_one(attr, value):
    c = attr.converter
    if c is None:
        return value
    # 单参数规则可在实例外预转换；takes_self 规则留给 __init__，此处不预跑
    if isinstance(c, attrs.Converter) and (c.takes_self or c.takes_field):
        return value  # 由构造期在受控顺序内执行
    return c.converter(value) if isinstance(c, attrs.Converter) else c(value)

def apply_change(obj, req_field, value):
    """修改入口：请求名 -> 存储名，失败时归属回请求名。"""
    attr = next(a for a in attrs.fields(type(obj)) if a.alias == req_field)
    try:
        setattr(obj, attr.name, value)   # __setattr__ 只认存储名
    except Exception as e:
        raise FieldConversionError(req_field, value, e) from e
```

要点：

- 对外报错一律使用 `attr.alias`（请求字段名），**严禁把 `attr.name`（`_amount` 这类构造参数之外的存储名）写进业务异常**；
- 转换异常在接入层捕获并包成带请求字段名的业务异常，用 `raise ... from e` 保留根因；
- `takes_self` 规则不在实例外预跑（没有合法的 `self`），交给生成的 `__init__` 在声明顺序保护下执行，批量入口改为"先构造、再按异常字段定位"或逐字段隔离；
- 修改入口的赋值统一经过 `alias → name` 翻译函数，杜绝直接对 `alias` 名 `setattr` 导致的、发生在转换之前的 `AttributeError`。

---

## 6. 风险清单（速查）

| # | 风险 | 触发条件 | 后果 | 缓解 |
|---|---|---|---|---|
| 1 | 读到未成立字段 | converter（`takes_self`）读取后声明/post-init 字段 | `AttributeError`，构造失败 | 只读先声明字段；`getattr` 兜底；跨字段逻辑移到 post-init/validator |
| 2 | 读到旧请求状态 | 原地 setattr 时规则依赖实例上其他字段 | 旧租户/旧值解释新入参 | 租户不可变不变量；变更租户走重建；规则以 `value`+静态配置为主 |
| 3 | 同字段旧值语义不一致 | 规则用 `self.<同字段>` 参与计算 | 构造期缺失、setattr 期为旧值、evolve 期缺失 | 禁止旧值参与新值语义，仅可审计 |
| 4 | evolve 与 setattr 上下文不一致 | 同一修改语义两条路径 | 规则在新空实例/旧实例上行为分叉 | 明确 evolve=重建；共享规则不依赖实例旧状态 |
| 5 | 报错挂错字段 | converter 内用 `field.name` 对外报错 | 外部看到 `_amount` 等存储名 | 接入层按 `alias` 映射并包装业务异常 |
| 6 | alias 名直接 setattr | 修改入口未做名字翻译 | 转换前即 `AttributeError`，钩子被绕过 | 统一 `alias → Attribute.name` 翻译后再赋值 |
| 7 | 转换异常无字段标识 | 裸异常穿透 `__init__` | 批量绑定无法定位出错字段 | 接入层逐字段捕获，包装为带请求字段名的异常 |

---

## 7. 依据的 attrs 实现位置

- 转换器接收部分初始化实例的契约：`src/attr/_make.py:3142-3220`（`Converter`、`takes_self` 文档、`_fmt_converter_call`）
- 生成 `__init__` 的字段顺序与 converter 内联调用：`src/attr/_make.py:2232-2397`
- validator 在全部字段后运行、post-init 最后：`src/attr/_make.py:2386-2397`；执行顺序文档 `docs/init.md:509-524`
- `on_setattr` 默认 `pipe(convert, validate)`：`src/attr/_make.py:57`
- 生成的 `__setattr__` 以存储名为键：`src/attr/_make.py:1174-1222`
- setattr 期 converter 调用：`src/attr/setters.py:59-76`
- 私有字段默认别名去下划线：`src/attr/_make.py:2451-2459`
- `evolve` 按 alias 补全后整体重建：`src/attr/_make.py:589-644`
- 异常体系（无 converter 专用异常）：`src/attr/exceptions.py`
