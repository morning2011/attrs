# 模型别名变换兼容方案（model-alias-transformation.md）

> 适用对象：在 *attrs* 创建业务请求模型类时，通过字段变换（`field_transformer`）统一调整
> **属性存储命名**、同时必须保留调用方已约定的 **请求参数名称** 的请求模型插件。
>
> 本文所有机制结论均基于当前工作区的 *attrs* 源码（提交 `024bf01`，开发线含
> `Attribute.alias_is_default`，标注版本 26.1.0），并附有可运行的验证记录
> （见第 8 节）。文中引用的代码位置均相对于仓库根目录。

---

## 0. 一页结论

1. **一个字段有两个独立的名字**：
   - `Attribute.name`：类上的属性名 / 存储名（slot、`self.<name>`、`asdict()` 键、repr 等都用它）。
   - `Attribute.alias`：生成的 `__init__` 参数名，也就是调用方构造请求模型时使用的关键字
     （请求接口的实际参数名）。
2. **参数名的决定时点**：存量模型的参数名在**类被 attrs 装饰创建时**就已固化进生成的
   `__init__` 签名；插件启用后，变换管线在 `field_transformer` 入参上能同时看到
   “变换前参数名”（已解析的 `f.alias`）和来源标记，在变换输出上决定“变换后参数名”，
   随后由 `_make_init` 编译成不可再改的签名。
3. **区分三类约定的唯一可靠依据是“来源（provenance）”，不是两个名字的字符串是否相等**：
   - 原生依据：`Attribute.alias_is_default`——`True` 表示 `alias` 是 attrs 按
     `name.lstrip("_")` 自动派生的；`False` 表示 `alias` 是声明时显式给出的
     （包括“显式写了一个恰好等于默认值的名字”这种陷阱）。
   - 插件依据：插件自有声明工厂在 `metadata` 中加盖的来源戳 / 声明登记表，用于
     跨版本（旧版 attrs 没有 `alias_is_default`）、识别 `metadata` 里的外部线协议名、
     以及标记插件新增字段。
4. **改名策略**：
   - **默认命名**（`alias_is_default=True` 且无插件显式契约戳）：外部名是存储名约定的
     派生值，存储名按统一规则 `T` 变换时，外部名**按同一规则随动**。实现上只调用
     `f.evolve(name=new_name)`，attrs 会自动重算默认 alias。
   - **显式外部名称**（`alias_is_default=False`，或 metadata/登记表中的外部名）：这是
     已经公开的请求契约，存储名可以改，`alias` **必须保持原值**。实现上同样只调用
     `f.evolve(name=new_name)`——`Attribute.evolve` 对显式 alias 不会随 name 重算。
   - **插件新增业务字段**：在加入变换列表时就按目标命名一次性确定存储名与外部名，
     并打上 `plugin-added` 来源戳；首次发布后即按显式契约冻结，后续变换不得自动改其外部名。
5. **红线**：禁止用 `f.alias == f.name` 或 `f.alias == _default_init_alias_for(f.name)`
   之类的**字符串相等判断**来推断“这是默认命名”。仓库自带回归测试
   `tests/test_hooks.py::test_hook_explicit_alias_matching_default` 专门锁定了反例：
   `_private: int = attr.ib(alias="private")` 的 `alias` 与默认派生值**逐字符相同**，
   但 `alias_is_default is False`。按相等性改名必然误改已公开接口。

---

## 1. 场景与问题界定

请求模型插件以 attrs 类作为业务请求的载体（例如 `OrderRequest(**request_payload)`）。
插件准备做一次统一的属性命名治理（例如去掉历史前缀 `req_`、把遗留命名归一到目标
snake_case 规范），变换发生在 attrs 创建类的过程中。现有模型由三种来源构成：

| 人群 | 声明形态（示意） | 外部参数名的现状 |
|---|---|---|
| A. 默认命名模型 | `req_user_name: str` / `x = attr.ib()` | 未声明 alias，参数名由 attrs 从属性名派生（仅做前导下划线剥离） |
| B. 显式外部名称模型 | `req_user_name: str = field(alias="userName")` | 参数名是作者/调用方约定的独立名称（可能是 JSON 线协议名、驼峰名等） |
| C. 插件新增业务字段 |  transformer 中追加的 `trace_id` 等 | 旧模型中不存在，由插件在本次变换中创造 |

困难在于：**“存储名”和“外部参数名”在某些字段上当前恰好相同**，而且这种相同有多种成因
（默认派生本来就相等；显式声明时故意写成与默认相同的值；存储改名后两者才变得相等）。
如果插件用“名字看起来是不是同一个”来决定要不要同步改外部名，就会把 B 类已公开的请求
参数当成 A 类默认名一起改掉，导致线上请求 `TypeError: __init__() got an unexpected
keyword argument ...`，或请求绑定层静默丢字段。

本方案要回答：

- 变换期间可以依据什么信号区分 A / B / C；
- 参数名在变换管线的什么时点被决定；
- 存储名变换时，哪些外部名应随动、哪些必须冻结；
- 如何把这套策略落成可验证、可回滚的兼容方案。

---

## 2. 两个名字，以及参数名的决定时点

### 2.1 `name` 与 `alias` 的分工

attrs 的每个字段在类创建后由一个 `attrs.Attribute` 表示（`src/attr/_make.py:2462`）。
与命名相关的核心槽位（`src/attr/_make.py:2510-2529`）：

- `name: str` —— 字段在类体中的名字，即**存储名**：
  - slotted 类的 slot 名（`src/attr/_make.py:948-964`）；
  - 生成 `__init__` 函数体里的赋值目标 `self.<name> = <arg>`
    （`src/attr/_make.py:2236` 取 `attr_name = a.name`，后续 setter 全部用它）；
  - `attrs.asdict()` 的键与取值（`src/attr/_funcs.py:81,91`：
    `v = getattr(inst, a.name)`、`rv[a.name] = v`）；
  - repr、相等比较、`attrs.fields(cls)` 的键等。
- `alias: str` —— **`__init__` 参数名（外部/请求名）**：
  - 生成初始化脚本时 `arg_name = a.alias`（`src/attr/_make.py:2240-2242`），
    形参声明、默认值、函数体右侧引用都用 `arg_name`；
  - `attrs.evolve(inst, ...)` 以 `a.alias` 作为 kwargs 键、以 `a.name` 取旧值
    （`src/attr/_make.py:636-644`）；
  - 这正是调用方 `Model(...)` 与请求绑定层使用的名字，是公开接口的一部分。
- `alias_is_default: bool` —— **alias 的来源标记**（`src/attr/_make.py:2476-2477`、
  `2503` 标注 `.. versionadded:: 26.1.0`）：
  - `True`：alias 是 attrs 自动生成的，值为 `_default_init_alias_for(name)`；
  - `False`：alias 是用户显式提供的（或由 transformer 通过 `evolve(alias=...)`
    显式设置的）。

默认派生规则非常简单（`src/attr/_make.py:2451-2459`）：

```python
def _default_init_alias_for(name: str) -> str:
    # 仅做前导下划线剥离（注意：lstrip 会剥掉全部前导下划线）
    return name.lstrip("_")
```

也就是说，默认情况下 `req_user_name` → 参数 `req_user_name`；`_fd` → 参数 `fd`。
官方文档对这一约定及其意外（如 `_1` 派生出非法参数名 `1` 导致
`SyntaxError`）有完整说明（`docs/init.md:70-113`）。

### 2.2 类创建管线时间线：参数名在何时被决定

`@attrs.define` / `@attr.s` 装饰一个类时，`_ClassBuilder.__init__` 调用
`_transform_attrs`（`src/attr/_make.py:684-691`），字段命名按以下时点推进：

| 时点 | 代码位置 | 发生的事 | 此时 `name` / `alias` 的状态 |
|---|---|---|---|
| T0 类体执行 | 用户代码 | `req_x = attrs.field(alias=...)` 产生 `_CountingAttr` 占位符；类命名空间里的目标名就是 `name` | `name` 已由类体绑定确定；`_CountingAttr.alias` 为显式传入值或 `None` |
| T1 字段收集 | `_make.py:441-451` | `Attribute.from_counting_attr(...)` 把占位符转成不可变 `Attribute`；构造时 `alias_is_default = (ca.alias is None)`（`_make.py:2606-2626`、`2586-2589`） | `name` 已定；显式 alias 已定且标志为 `False`；未声明者 `alias=None`、标志 `True` |
| T2 继承收集 | `_make.py:320-351` | 沿 MRO 收集基类字段，对每个基类 `Attribute` 做 `evolve(inherited=True)` 复制 | 继承字段保留基类创建时的 name/alias/来源标志 |
| T3 **变换前默认 alias 解析** | `_make.py:468-475` | 对所有 `if not a.alias` 的字段写入 `alias = D(name)` 并置 `alias_is_default=True` | **transformer 入参上的 `f.alias` 就是“变换前参数名”**：默认字段是旧派生名，显式字段是约定名 |
| T4 **执行 field_transformer** | `_make.py:477-478` | `attrs = tuple(field_transformer(cls, attrs))`；插件在这里改名/加字段/删字段，只能通过 `Attribute.evolve` 返回新对象 | 插件据此产出“变换后”的 name/alias 与来源标志（见 2.3 的传播规则） |
| T5 顺序校验 | `_make.py:485-492` | 检查有默认值字段不得在无默认值字段之前等 | 不改变名字 |
| T6 **变换后补解析** | `_make.py:494-499` | 对 transformer 新加入且 `alias` 为空的字段，同样补 `D(name)` + `True` | 插件新增但未给 alias 的字段在此获得默认参数名 |
| T7 生成并编译 `__init__` | `_make.py:2232-2242` 及脚本编译 | 以 `a.alias` 为形参名、`a.name` 为赋值目标生成源码并 `exec`；slots 模式还会重建类（`_make.py:859-969`） | **变换后参数名在此固化为函数签名** |
| T8 类创建完成 | — | `inspect.signature(Model.__init__)` 可读取公开参数；`Attribute` 已冻结（`__setattr__` 抛 `FrozenInstanceError`，`_make.py:2591-2592`） | 运行期无法再改参数名；要改只能重新走类创建（新版本/新进程） |

**直接回答“参数名称在变换前后分别何时决定”：**

- **变换前**：对插件上线前已经发布的模型，参数名早在它们各自被 attrs 装饰的 T1–T3/T7
  就决定并固化了——显式声明取 `alias=` 的值，默认命名取当时 `name.lstrip("_")` 的派生值，
  最终写死在 `__init__` 签名里。这些旧签名就是调用方已经约定的请求接口清单。
- **变换中**：插件启用后，类在进程启动/导入时重新创建。transformer 在 T4 收到的字段
  已经带好“变换前参数名”（`f.alias`）和来源标志（`f.alias_is_default`）；插件通过
  `evolve` 决定每个字段的新 `name`/`alias`。`Attribute.evolve` 内置了符合本方案需要的
  传播规则（`src/attr/_make.py:2646-2658`）：

  ```python
  if "alias" in changes and "alias_is_default" not in changes:
      # 显式设置了 alias -> 来源变为“显式”
      _OBJ_SETATTR.__get__(new)("alias_is_default", False)
  elif (
      "name" in changes
      and "alias" not in changes
      and self.alias_is_default          # 旧 alias 是自动派生的
  ):
      # 只改 name 且旧 alias 是默认派生 -> 用新 name 重算默认 alias
      _OBJ_SETATTR.__get__(new)("alias", _default_init_alias_for(new.name))
  # 其余情况（典型：显式 alias + 只改 name）：alias 原样保留
  ```

- **变换后**：T6/T7 把输出字段的 alias 编译进 `__init__`，新签名成为新的公开请求接口；
  此后不存在运行时改名的合法通道。

> 注意 T3/T6 的判断是 `if not a.alias`，因此**空字符串 `alias=""` 也会被当作未提供**
> 而被默认值覆盖（已实测）。插件应把外部名非空、合法标识符作为自己的校验（见 4.6）。

### 2.3 对“变换前后”的两种理解

- 对**单个字段的一次 transformer 调用**：“变换前”= T4 入参的 `(name, alias,
  alias_is_default)`；“变换后”= transformer 返回、经 T6 补全后的字段。
- 对**整个插件治理项目**：“变换前”= 未启用插件时线上已发布类的签名（应先盘点成基线）；
  “变换后”= 启用插件后新建类的签名。兼容方案的目标是让 B/C 类的外部名在两种状态间
  保持字节级一致，A 类按约定规则平滑迁移。

---

## 3. 字段变换期间依据什么区分约定

### 3.1 第一判据：原生来源标记 `alias_is_default`

在 transformer 内，对任意 `attrs.Attribute`：

```python
if field.alias_is_default:
    # A 类：alias 由 name 经 lstrip("_") 派生，没有独立的外部约定
    ...
else:
    # B 类：alias 是声明时显式给出的公开参数名（哪怕它恰好等于默认值）
    ...
```

这正是 attrs 官方文档推荐的判别方式（`docs/extending.md:253-264`）：

```python
>>> def dataclass_names(cls, fields):
...     return [
...         field.evolve(alias=field.name)
...         if field.alias_is_default
...         else field
...         for field in fields
...     ]
```

该示例的策略与本方案同构：**只改写默认派生字段，显式 alias 原样保留**。

这个标志由 attrs 在字段构造时根据“是否传了 `alias=`”记录，而不是事后根据名字反推，
所以它能正确处理字符串相等的陷阱。仓库测试 `tests/test_hooks.py:345-360` 明确锁定：

```python
@attr.s(auto_attribs=True)
class C:
    _private: int = attr.ib(alias="private")   # alias == 默认派生值 "private"

f = attr.fields(C)._private
assert "private" == f.alias
assert f.alias_is_default is False             # 仍然是显式约定
```

### 3.2 为什么“名字相等”不能作为判据

`alias == D(name)` 为真至少有四种互不相干的成因，字符串比较无法区分：

| 情形 | 例子 | 真实约定 | 错误按相等处理的后果 |
|---|---|---|---|
| 1. 纯默认命名（本就相等） | `req_count: int`，`alias="req_count"` 是派生值 | A：随统一变换迁移 | （不改才正确；若插件的变换只改 name 而不动 alias 也会错配） |
| 2. 显式 alias 故意写成默认值 | `_req_internal = field(alias="req_internal")` | B：公开契约，冻结 | 变换后 storage 变为 `req_internal`/其他名，插件若“见相等就同步改 alias”，会改掉调用方正在用的 `req_internal` |
| 3. 显式外部名与旧存储名同形 | `req_count = field(alias="req_count")` | B：作者显式声明了一个与旧名相同的外部名 | T 把 storage 改成 `count` 后，朴素逻辑把 alias 也映射成 `count`，旧请求 `req_count=...` 全部失效 |
| 4. 存储改名后两者才变得相等 | `req_channel = field(alias="channel")`，T 把 `req_channel` → `channel` | B：外部名 `channel` 从一开始就是独立约定 | 后续流水线/二次变换若以“现在同名”为由把它当默认字段再改，会误伤 |

甚至 attrs 自己在反序列化**旧版本 pickle** 时，才用
`alias is None or alias == D(name)` 启发式补 `alias_is_default`
（`src/attr/_make.py:2676-2685`）——那是没有来源信息时的兼容兜底，
反过来证明：**相等性推断只能用于数据迁移的最后手段，不能用于变换期的接口决策。**

### 3.3 第二判据：插件自管的来源戳与声明入口

`alias_is_default` 覆盖了原生 `alias=` 通道，但插件场景还有三类信息它覆盖不到，
需要插件建立自己的 provenance 层：

1. **旧版 attrs**：`alias` 自 22.2.0 存在，但 `alias_is_default` 是 26.1.0 才加入。
   在旧版本上运行时，`Attribute` 没有该标志；若用相等性猜测，就会落入 3.2 的陷阱。
2. **非原生外部名通道**：很多请求模型插件/序列化层用 `metadata={"wire_name": ...}`、
   `metadata={"alias": ...}` 或自己的注册表保存线协议名（JSON 键、表单字段等）。
   这些名字不进入 `__init__` alias，但同样是调用方契约，且 `evolve(name=...)` 不会
   动 metadata——插件必须显式读取自己的键并冻结。
3. **插件新增/插件管理字段**：需要区分“插件本次新增”“插件上一轮按版本化规则生成的名字”
   与“业务作者声明的契约”，以便未来变换采用不同策略。

推荐做法是提供**插件自己的字段工厂** `request_field(...)`，在声明时同时做两件事：

- 把外部名写入 attrs 原生 `alias`（保证生成的 `__init__` 参数就是约定名，
  请求绑定与 `inspect.signature` 直接可见）；
- 在 `metadata[MARKER]` 中写入结构化来源戳（`origin`、`declared_by_plugin`、
  规则版本等）。`metadata` 会被 `Attribute` 浅拷贝保护为 `MappingProxyType`
  （`src/attr/_make.py:2573-2580`），`evolve` 默认保留，pickle 时按 dict 序列化
  （`src/attr/_make.py:2663-2670`），是可靠的随字段携带证据。

对于无法改造声明方式的存量模型（直接用 `attrs.field`），transformer 内退化为
`alias_is_default` 判据；若运行环境没有该标志，则在插件初始化时用 AST 扫描/声明包装
登记表建立一次性清单，或在迁移期先执行 4.4 的“回填显式 alias”。

### 3.4 分类决策表（变换期可观测信号 → 处理策略）

| # | 字段约定 | 变换时可观测的区分信号 | 存储名执行 T 后，外部参数名怎么办 |
|---|---|---|---|
| A | 默认命名 | 无插件来源戳且 `alias_is_default is True` | **随动**：`evolve(name=T(name))`，由 attrs 重算 `D(new_name)`；不手动传 alias |
| B1 | 显式外部名（与默认值不同形） | `alias_is_default is False`（原生 `alias=`） | **冻结 `alias` 原值**：只 `evolve(name=T(name))` |
| B2 | 显式外部名恰好等于默认派生值 | `alias_is_default is False` 但 `alias == D(name)` | **仍冻结**；这正是本方案要保护的陷阱 |
| B3 | metadata/登记表声明的外部线协议名 | `metadata[MARKER]["origin"]=="explicit-external"` 或插件注册表命中 | **冻结 marker 中的外部名与 metadata 键**；若该名同时应成为 `__init__` 参数，迁移时回填为 `alias` |
| C1 | 插件新增业务字段（本次） | transformer 内构造、`metadata[MARKER]["origin"]=="plugin-added"` | 加入时即用目标 `name` 与目标 `alias`（显式置 `alias_is_default=False`）；本次变换幂等放行 |
| C2 | 插件上轮生成、自管命名 | marker `origin=="plugin-managed"` + `rule_version` | 可按**新版本规则**迁移，但必须带版本号与迁移说明；发布后同样建议尽快转为显式契约 |
| D | `init=False` 字段 | `a.init is False` | 不进 `__init__`，没有请求参数名；只统一存储名（影响工厂/默认值/序列化） |
| E | 继承自基类的字段 | `a.inherited is True` | 原则上**不在子类 transformer 中改名**（见 6.1 的槽位风险）；由基类自己的插件装饰完成变换，子类侧保证幂等 |

---

## 4. 兼容方案设计与参考实现

### 4.1 集成点

插件以一个装饰器/配置入口把策略挂到 attrs 唯一受支持的字段变换扩展点上：

```python
@request_model
class OrderRequest:
    ...
```

等价于 `@attrs.define(field_transformer=make_request_transformer())`
（`attrs.define`/`attrs.frozen`/`attr.s` 均透传 `field_transformer`，
见 `src/attr/_next_gen.py:44,384` 与 `src/attr/_make.py:1375,1561`）。
不要试图在类创建后 monkey-patch `__init__` 或回写 `Attribute.name`：
`Attribute` 冻结、生成的初始化函数字节码已按旧参数名编译、slots 已按旧名建立，
事后修改没有合法通道。

### 4.2 参考实现（已在本仓库源码上运行验证，见第 8 节）

下面是可直接 adapted 到插件包的核心实现。`canonical_storage_name` 是唯一的
“统一存储命名规则 T”替换点；策略部分与具体 T 解耦。

```python
"""request_model_alias_compat.py — 命名变换兼容参考实现（attrs >= 26.1 开发线）。"""
from __future__ import annotations

import keyword
from typing import Any, Callable

import attrs

# metadata 中存放插件来源戳的键；选一个带项目前缀、不会与业务 metadata 冲突的名字。
MARKER = "request_model_plugin"

ORIGIN_DEFAULT = "default-derived"     # A: 从未声明独立外部名，alias 由 name 派生
ORIGIN_EXTERNAL = "explicit-external" # B: 显式约定的公开请求名，必须冻结
ORIGIN_ADDED = "plugin-added"         # C1: 插件本次新增的业务字段
ORIGIN_MANAGED = "plugin-managed"     # C2: 插件按版本化规则生成的名字


def canonical_storage_name(name: str) -> str:
    """插件统一的存储命名变换 T（示例：移除历史前缀 ``req_``）。

    落地时替换为项目真实规则（camelCase -> snake_case、去前缀、词法规范化等）。
    约束：
      1. 输入输出都必须是合法 Python 标识符（否则会在生成 __init__ 时 SyntaxError）；
      2. 必须幂等（对已是目标形态的名字不再变化），以便基类/子类、多个 transformer
         组合、重复应用时结果稳定；
      3. 这里只处理【存储名】，绝不根据它去改写外部参数名——外部名策略见 provenance。
    """
    if name.startswith("req_"):
        return name[len("req_"):]
    return name


def _marker(field: attrs.Attribute) -> dict[str, Any]:
    m = field.metadata.get(MARKER)
    return dict(m) if isinstance(m, dict) else {}


def provenance_of(field: attrs.Attribute) -> str:
    """区分约定的唯一依据：声明期留下的来源证据，而不是名字字符串相等。"""
    origin = _marker(field).get("origin")
    if origin in {ORIGIN_DEFAULT, ORIGIN_EXTERNAL, ORIGIN_ADDED, ORIGIN_MANAGED}:
        return origin
    # 非插件工厂声明的原生 attrs 字段：用 attrs 记录的 alias 来源标志。
    # 注意：绝不能用 alias == D(name) 反推（见报告 3.2 的陷阱）。
    return ORIGIN_DEFAULT if field.alias_is_default else ORIGIN_EXTERNAL


def request_field(*, external_name: str | None = None, **field_kw: Any):
    """业务模型声明字段时的插件专用工厂（替代 attrs.field）。

    - 不传 external_name：与 attrs.field 行为一致，外部参数名走默认派生，
      同时加盖 default-derived 来源戳。
    - 传 external_name：同时写入 attrs 原生 alias（决定生成 __init__ 的参数名，
      即调用方请求接口）和 metadata 来源戳（跨版本/跨工具链的持久证据），
      归类为 explicit-external，后续变换冻结。
    """
    metadata = dict(field_kw.pop("metadata", None) or {})
    mark = dict(metadata.get(MARKER) or {})
    if external_name is not None:
        field_kw["alias"] = external_name
        mark["origin"] = ORIGIN_EXTERNAL
    else:
        mark.setdefault("origin", ORIGIN_DEFAULT)
    mark["declared_by_plugin"] = True
    metadata[MARKER] = mark
    field_kw["metadata"] = metadata
    return attrs.field(**field_kw)


def add_business_fields(fields: tuple[attrs.Attribute, ...]) -> tuple[attrs.Attribute, ...]:
    """插件新增业务字段的统一入口：出生即确定目标存储名与外部名。"""
    if "trace_id" in {f.name for f in fields}:
        return fields
    return (
        *fields,
        attrs.Attribute(
            name="trace_id",                          # 目标存储名（T 之后的规范形态）
            default=attrs.Factory(lambda: "trace-00000000"),
            validator=None,
            repr=True, cmp=None, hash=None, init=True,
            metadata={MARKER: {"origin": ORIGIN_ADDED, "rule_version": 1}},
            type=str,
            converter=None,
            kw_only=True,                            # 新增字段建议 kw_only，避开 mandatory 顺序限制
            eq=True, eq_key=None,
            order=True, order_key=None,
            on_setattr=None,
            alias="traceId",                         # 新字段的对外请求名，创建时一次性固定
            alias_is_default=False,                  # 明确不是默认派生，后续变换不得自动改
            inherited=False,
        ),
    )


def validate_external_names(fields: tuple[attrs.Attribute, ...]) -> None:
    """类创建前的硬护栏：外部参数名必须合法且唯一，把生成期 SyntaxError/重复参数
    提前变成插件自己的、带字段名的清晰错误。"""
    seen: dict[str, str] = {}
    for f in fields:
        if f.init is False:
            continue
        alias = f.alias
        if not alias or not alias.isidentifier() or keyword.iskeyword(alias):
            raise ValueError(f"字段 {f.name!r} 的外部参数名 {alias!r} 不是合法 Python 参数名")
        if alias in seen:
            raise ValueError(
                f"外部参数名冲突：字段 {seen[alias]!r} 与 {f.name!r} 都映射到 {alias!r}"
            )
        seen[alias] = f.name


def make_request_transformer(
    *,
    transform_storage: Callable[[str], str] = canonical_storage_name,
    add_fields: bool = True,
) -> Callable[[type, list[attrs.Attribute]], list[attrs.Attribute]]:
    def request_model_transformer(cls, fields):
        result = tuple(fields)
        if add_fields:
            result = add_business_fields(result)

        transformed: list[attrs.Attribute] = []
        for f in result:
            origin = provenance_of(f)

            if origin == ORIGIN_ADDED:
                # C1：新增字段已按目标命名创建，幂等放行。
                transformed.append(f)
                continue

            new_name = transform_storage(f.name)
            if new_name == f.name:
                transformed.append(f)
                continue

            # 统一手法：只改 name、不碰 alias。
            #  - A 类（alias_is_default=True）：evolve 自动用新 name 重算默认 alias；
            #  - B 类（显式 alias，含“恰好相同”陷阱）：evolve 保留原 alias；
            #  - D 类 init=False：没有参数面，仅迁移存储名。
            transformed.append(f.evolve(name=new_name))

        validate_external_names(tuple(transformed))
        return transformed

    return request_model_transformer


def request_model(cls=None, **define_kwargs: Any):
    """类装饰器：``@request_model`` 或 ``@request_model(slots=False, ...)``。"""
    def decorate(c: type) -> type:
        return attrs.define(
            c,
            field_transformer=make_request_transformer(),
            **define_kwargs,
        )

    return decorate(cls) if cls is not None else decorate
```

使用方式与效果（验证脚本中的真实输出，节选）：

```python
@request_model
class OrderRequest:
    req_user_name: str                                   # A 默认
    req_channel: str = request_field(external_name="channel")   # B（改名后与存储同名）
    req_count: int = request_field(external_name="req_count")    # B 陷阱：显式==旧默认
    _req_internal: str = request_field(external_name="req_internal")  # B 陷阱：显式==D(name)
    req_age: int = 0                                     # A 默认（带默认值）
    # 插件自动追加 kw_only 的 trace_id -> alias "traceId"（C）

# 变换后的字段视图：
#   storage='user_name'      alias='user_name'      alias_is_default=True
#   storage='channel'        alias='channel'        alias_is_default=False
#   storage='count'          alias='req_count'      alias_is_default=False   # 接口名保住
#   storage='_req_internal'  alias='req_internal'   alias_is_default=False
#   storage='age'            alias='age'            alias_is_default=True
#   storage='trace_id'       alias='traceId'        alias_is_default=False   # 新增业务字段
#
# 签名：
#   (self, user_name: str, channel: str, req_count: int, req_internal: str,
#    age: int = 0, *, traceId: str = NOTHING) -> None
```

请求层按**已约定的外部名**绑定仍然成功：

```python
OrderRequest(user_name="bob", channel="app",
             req_count=7, req_internal="tok", traceId="trace-manual")
# OrderRequest(user_name='bob', channel='app', count=7,
#              _req_internal='tok', age=0, trace_id='trace-manual')
```

注意实例上存储属性已经是新名 `obj.count`（T 的效果），而请求关键字仍是 `req_count`
（契约的效果）——两个名字各司其职，正是本方案要达到的分离。

### 4.3 变换算法（决策流程）

对 transformer 收到的每个字段：

1. 读来源 `provenance_of(f)`：插件 marker 优先，否则用 `f.alias_is_default`。
2. 若 `origin == plugin-added`：原样返回（新增字段在构造时已完成命名决策）。
3. 计算 `new_name = T(f.name)`；若未变化，原样返回（幂等）。
4. 否则统一执行 `f.evolve(name=new_name)`，**绝不在同一步里无条件传 `alias=`**：
   - 依赖 `Attribute.evolve` 的内建规则完成“A 类 alias 随动 / B 类 alias 冻结”；
   - 若策略确实需要给某个 A 类字段设置插件自定义外部约定（不是 attrs 默认
     `lstrip` 规则），应显式 `f.evolve(alias=...)` 并同步写 marker，
     此时它立即升级为 B/C2 类，今后按契约保护。
5. 全部字段处理完后执行 `validate_external_names`（合法标识符、Python 关键字、
   alias 唯一性），把错误限制在类创建期并给出字段名。
6. 返回新元组；attrs 再做顺序校验与新字段 alias 补全，然后生成 `__init__`。

### 4.4 关键迁移动作：用“回填显式 alias”把当前公开名冻结

对于存量 A 类模型中**已经被外部调用方使用、不希望随本次命名治理迁移**的参数名，
最安全的迁移手法不是在 transformer 里搞特殊判断，而是在启用变换**之前/同时**，
把当前参数名显式声明为 alias：

```python
# 迁移前（现状签名：req_customer_id: int）
@attrs.define
class CustomerRequest:
    req_customer_id: int

# 迁移动作：显式回填“当前正在公开使用”的参数名，签名一字不变，
# 但 alias_is_default 变为 False、插件 marker 记为 explicit-external。
@request_model
class CustomerRequest:
    req_customer_id: int = request_field(external_name="req_customer_id")
```

回填后：

- 类的 `__init__` 签名与旧版**完全相同**（alias 字符串就是旧派生值），无行为变化；
- 但来源证据从“默认派生”变成“显式契约”，之后无论 T 把存储名改成 `customer_id`
  还是别的，transformer 都会冻结 `req_customer_id` 这个请求参数；
- 这一步可以配合第 7 节的签名快照门禁逐模型灰度：先只回填、不开 T（或 T 为恒等），
  发布一版验证签名快照零差异，再打开存储变换。

反过来，**不回填**的 A 类字段即表示团队认可“外部名随命名约定整体升级”，
变换后参数名按同一规则迁移（例如 `req_user_name` → `user_name`）。

### 4.5 插件新增业务字段的规则

- 新增字段一律在 transformer 内通过 `attrs.Attribute(...)`（或对现有字段
  `evolve` 克隆）加入；**存储名用 T 之后的目标规范名**，**外部名按该业务字段
  面向调用方的约定在创建时确定**（如需驼峰线协议名就直接给 `alias="traceId"`）。
- 显式传 `alias_is_default=False` 并写 `origin="plugin-added"` marker，
  防止本插件或后续流水线把它误判为默认派生。
- 新增的必填字段建议 `kw_only=True`（参考实现如此），避免触发 attrs
  “有默认值字段之后不允许无默认值字段”的顺序检查（`_make.py:485-492`），
  也不打乱既有位置参数顺序。
- 注意 transformer 收到的列表**已包含基类字段**（`base_attrs + own_attrs`，
  `_make.py:466`）；追加前按 `name` 去重，避免在子类中重复添加
  （参考实现的 `add_business_fields` 已处理；实测基类已加的 `trace_id`
  会作为继承字段出现在子类入参中且不会重复）。

### 4.6 护栏与兼容性门禁

1. **类创建期校验**：4.2 的 `validate_external_names` 拦截非法/关键字/重复 alias。
   重复 alias 若漏到生成阶段，会在编译生成的 `__init__` 时报
   `SyntaxError: duplicate argument`；非法名（如默认规则把 `_1` 变成 `1`）同理
   （已实测）。插件层提前报错可定位到具体字段。
2. **签名快照测试（核心门禁）**：对所有声明为 B 类（含回填契约）的模型，
   把“变换前线上版本”的 `inspect.signature(Model.__init__)` 参数名/默认值做成快照，
   在插件启用后的测试中断言契约参数集合逐字不变：

   ```python
   def test_public_request_params_frozen():
       expected = {"channel", "req_count", "req_internal", "req_customer_id", "traceId"}
       actual = set(inspect.signature(OrderRequest.__init__).parameters) - {"self"}
       assert expected <= actual
       # 陷阱字段的旧名必须仍在，且被改名的存储名不得冒充参数名
       assert "req_count" in actual and "count" not in actual
   ```

3. **真实请求报文回放**：收集线上/测试环境的真实 request payload（含 JSON 键），
   用 `Model(**payload)` 与插件的请求绑定层回放；B 类报文必须全部绑定成功且无
   `unexpected keyword argument`。
4. **来源分类审计脚本**：上线前遍历所有模型的 `attrs.fields(cls)`，输出
   `(cls, name, alias, alias_is_default, marker.origin)` 清单，人工复核
   “`alias == D(name)` 且 `alias_is_default=False`”的全部陷阱字段——它们是
   最容易被未来重构误伤的高风险点。
5. **CI 中跑 attrs 自身测试**：本仓库 `tests/test_hooks.py` 已覆盖上述全部
   evolve/alias 语义；插件升级 attrs 版本时应跑通该模块。

### 4.7 幂等、版本戳与多 transformer 组合

- `T` 必须幂等（目标形态检测），并在 marker 中记录 `rule_version` /
  `transformed` 版本，使同一插件在类创建管线中被组合多次、或 transformer 链
  中多个钩子都做命名处理时不会二次变换（例如前缀被剥两次）。
- 若插件与其他 transformer（自动加 converter、dataclass 兼容命名等）共存，
  顺序约定要写清：命名变换应**最先**执行（后续钩子基于最终 name/alias 工作），
  或在各自钩子中只依赖来源标志而非名字形态。attrs 支持返回新列表，
  多个 `field_transformer` 不能直接叠加到同一个装饰器参数上；应在插件内部
  组合成一个链函数。

---

## 5. 存储名改动时：外部名随动 / 冻结清单（明确回答）

设插件统一变换为 `T`（示例：`T("req_x")="x"`），`D(n)=n.lstrip("_")`。

| 字段现状（变换前） | 来源判定 | 变换后存储名 | 变换后参数名（alias） | 随动还是冻结 |
|---|---|---|---|---|
| `req_user_name: str`（默认） | A：flag=True，无戳 | `user_name` | `user_name`（evolve 重算 `D`） | **随动**，按同一命名约定迁移 |
| `_fd: int`（默认，下划线约定） | A：flag=True | 视 T；若 T 不动下划线则仍 `_fd` | `fd`（attrs 默认剥离） | 随动于 attrs 默认规则 + T |
| `req_channel = field(alias="channel")` | B：flag=False | `channel` | `channel`（不变） | **冻结**（值恰好与新存储名相同也不改来源判定） |
| `req_count = field(alias="req_count")` | B2 陷阱：flag=False，alias==旧 name | `count` | `req_count`（不变） | **冻结**；旧请求名继续可用 |
| `_req_internal = field(alias="req_internal")` | B2 陷阱：flag=False，alias==D(name) | `_req_internal`（T 不命中） | `req_internal`（不变） | **冻结** |
| `customer_id = field(alias="custId")` | B1：显式驼峰外部名 | 按 T（若 T 规范前缀则可能不变） | `custId`（不变） | **冻结**；线协议名与存储治理解耦 |
| 仅 `metadata={"wire_name": "userName"}` 的字段 | B3：插件 marker/注册表 | 按 T | metadata 键 `userName` 不变；若 init alias 是默认派生，需评估是否回填 alias | **外部线名冻结**；参数面按 4.4 决定 |
| 插件新增 `trace_id`（alias `traceId`） | C1：plugin-added | `trace_id`（出生即目标名） | `traceId`（出生即约定） | 本次无“旧名”；发布后按契约冻结 |
| 插件上轮生成、带 `rule_version` 的字段 | C2：plugin-managed | 按新版 T | 可按版本策略迁移，但需显式迁移与兼容期 | 有控制地随版本迁移，不做静默改写 |
| `x: int = field(init=False, factory=...)` | D：init=False | 按 T | 无参数名（工厂/默认值路径用 `a.name`） | 只迁存储名；注意持久化/序列化影响 |

一句话规则：**看来源，不看字面值**——凡是“调用方已经约定”的外部名
（原生显式 alias、插件/metadata 登记的外部名、已发布的插件新字段），存储改名时
alias 原封不动；只有“外部名纯粹是存储名按约定派生出来的”字段，alias 才随存储名
按同一规则更新。

### 5.1 已发布的默认名怎么办：诚实的兼容边界

严格说，A 类字段的旧默认参数名一旦随模型发布并被外部调用方使用，它也是事实上的
公开接口；`alias_is_default=True` 只说明**机制上**它与存储名同源，不代表业务上
可以无通知地破坏。因此完整兼容方案还包括发布策略：

- **内部模型 / 调用方与插件同仓同版本**：A 类随约定升级，配合调用方批量改名与
  签名快照即可；
- **跨团队/外部调用方**：对需要保留的 A 类旧名，使用 4.4 的回填手法把它升级为
  B 类冻结；或在**请求适配层**做键名映射（旧 payload 键 → 新参数名），
  让插件模型本身保持目标命名、兼容层承接旧协议；
- attrs 原生一个字段只对应一个 `__init__` 参数名，不支持一字段双 alias。
  若必须在同一构造入口同时接受新旧两个参数名，可选：请求适配层归一化（推荐）、
  自定义 `__attrs_pre_init__`/自定义 `__init__` 吸收额外关键字、或增加兼容别名
  字段（会带来存储/序列化冗余，需谨慎）。不要在 transformer 里把一个字段的
  alias 改成两个名字。

---

## 6. 边界情况与爆炸半径

### 6.1 继承与 slots：不要在子类 transformer 里改继承字段的名（已实测）

attrs 收集基类字段时会对每个基类 `Attribute` 做 `evolve(inherited=True)`
（`_make.py:320-351`）；slotted 建类时，子类 slot 名取**变换后**的全部字段名，
但 `base_names` 取的是**变换前收集到的基类字段名**（`_make.py:696-698`、
`946-948`）。实测若子类 transformer 把继承字段 `req_x` 改名为 `x`：

```text
Base slots: ('req_x', '__weakref__')
Sub  slots: ('x', 'y')
Sub(x=1, y=2)
hasattr(s, 'req_x') -> False
Base.doubled() 内 self.req_x * 2 -> AttributeError: 'Sub2' object has no attribute 'req_x'
```

即子类会为改名后的字段新建 slot，而基类 slot 留在基类上且永远不会被生成的
子类 `__init__` 赋值，基类方法/属性访问旧存储名即崩。

正确做法：

- 命名变换由**每个模型类自己的插件装饰器**完成——基类本身就被 `@request_model`
  装饰，创建时已把 `req_x` 改成目标名 `x`；子类经同一插件处理时看到的继承字段
  已是 `x`，T 幂等 no-op（第 4.2 参考实现的继承实测通过：
  `ChildReq(tenant="t1", plan="pro")` 正常）。
- 若存在不经插件装饰的基类、又必须在子类统一改名，应使用 `slots=False`
  （或在适配层处理），并对基类方法做回归测试；不要把这种方式作为常规路径。

### 6.2 改名 `name` 的其他连带影响

- **`attrs.asdict()` / 序列化**：键用 `a.name`（`_funcs.py:91`）。存储改名会改变
  asdict 输出键与 `getattr` 取值；若请求模型还有“响应序列化/快照”用途，
  序列化键清单也要纳入兼容评估（必要时用 `metadata` 中的外部名做序列化映射，
  或自定义 `asdict` 的 `dict_factory`/钩子）。
- **repr / 日志 / 相等**：repr 显示新存储名；eq 按值比较不受名字影响
  （但 `attrs.fields` 查找、`evolve` 按 alias 传参）。
- **pickle**：slotted 类的 pickle 基于 slot 名（`Attribute.__getstate__/__setstate__`
  与类的 `__getstate__`）。存储改名后，旧进程 dump 的实例在新类上反序列化可能
  错位；请求模型通常短生命周期、不跨版本 pickle，若有缓存/队列持久化需安排
  数据迁移或版本兼容。
- **`attrs.evolve`**：实例拷贝按 alias 收关键字（`_make.py:640-642`）。B 类
  旧约定名继续可用；A 类随迁移后的新 alias 变化。
- **类型检查器 / mypy 插件 / IDE 补全**：mypy 的 attrs 插件依据 `alias`
  生成 `__init__` 签名认知；改名后类型检查看到的参数名与运行时一致，
  但调用方代码库需要同步更新 A 类调用点（B 类不受影响）。
- **`metadata` 不可变且被共享浅拷贝**：不要把可变状态放进 marker；来源戳用
  纯数据 dict。

### 6.3 attrs 版本兼容

- `alias` 参数与 `Attribute.alias` 自 **22.2.0** 起可用（`_make.py:157,2502`）；
  `alias_is_default` 是本开发线标注的 **26.1.0** 新增（`_make.py:2503`）。
- 插件若要支持旧版 attrs：
  - 优先依赖 3.3 的插件 marker / 声明登记表作为主判据，`alias_is_default`
    作为“存在则用”的原生补充（`getattr(f, "alias_is_default", None)`）；
  - 绝不要在旧版上用字符串相等做自动分类——对 B2 陷阱字段必然误判；
  - 或在迁移期把 attrs 升到含该标志的版本（本仓库测试即按该语义编写）。
- 本方案代码在当前工作区源码上用 `PYTHONPATH=src` 与 `uv run --frozen`
  （本地 editable 构建）两种方式验证；系统 Python 自带的 attrs 23.2.0
  不含 `alias_is_default`，不能用于验证本判据。

### 6.4 其他边界

- **空 alias**：`alias=""` 会被 T3/T6 的 `if not a.alias` 覆盖为默认派生值
  （已实测）；插件校验应要求外部名非空。
- **Python 关键字 / 非法标识符**：如 `alias="class"`、默认派生 `_1 → "1"`，
  会在生成 `__init__` 时 `SyntaxError`；`validate_external_names` 提前拦截。
- **alias 重复**：两个字段映射同一参数名会导致生成函数重复形参；护栏报错。
- **顺序约束**：非 kw_only 字段中，有默认值的不能排在无默认值的之后；
  新增字段建议 `kw_only=True`。
- **字段被 transformer 删除**：删除字段即同时移除存储与参数面；若该字段曾公开，
  应走显式废弃流程而非静默删除。

---

## 7. 落地 Runbook（建议顺序）

1. **盘点基线**：对所有请求模型类运行审计脚本，导出
   `cls / name / alias / alias_is_default / metadata marker / inherited / init`
   清单；同时从代码仓库或请求网关收集真实 payload 的键名，形成“已公开请求参数”
   基线快照。
2. **建立插件声明入口**：发布 `request_field()`（4.2）与 `request_model`
   装饰器；新模型一律走该入口，来源戳与原生 alias 同时落盘。
3. **回填冻结契约（灰度第一步）**：对基线中确认必须保持的外部名（尤其是
   `alias == D(name)` 的陷阱字段、metadata 线协议名），用
   `request_field(external_name=<当前参数名>)` 显式声明；此步 T 为恒等，
   要求签名快照与线上零差异，先发一版。
4. **实现 T 与 transformer**：以 4.2 为骨架替换 `canonical_storage_name`
   为真实命名规则；加上 `validate_external_names`；确保 T 幂等并带版本戳。
5. **接入门禁**：签名快照测试 + 真实 payload 回放 + 陷阱字段清单复核，
   并入 CI；运行 `uv run pytest tests/test_hooks.py` 确认 attrs 行为基线。
6. **灰度开启变换**：先在内部模型/测试环境开启，核对变换后字段表与实例绑定；
   对 A 类随动字段，同步更新同仓调用方；对外部调用方依赖的旧 A 类名，
   用请求适配层映射或继续回填为 B 类。
7. **新增业务字段流程化**：所有插件新增字段经 `add_business_fields` 统一入口，
   出生即定目标名 + 外部名 + `plugin-added` 戳。
8. **后续治理**：需要再次调整命名时，只对 `default-derived` /
   `plugin-managed` 且版本允许的字段应用新 T；`explicit-external` 永远走
   “新契约 + 兼容期 + 显式迁移”流程，不做静默改写。

---

## 8. 验证记录（在本工作区实际执行）

- 参考实现完整脚本（分类、四类字段、陷阱对照、payload 绑定、`attrs.evolve`、
  继承幂等、冲突护栏）运行结果：**`ALL CHECKS PASSED`**。关键输出：

  ```text
  == OrderRequest (safe policy) ==
    storage='user_name'      alias='user_name'      alias_is_default=True  origin='default-derived'
    storage='channel'        alias='channel'        alias_is_default=False origin='explicit-external'
    storage='count'          alias='req_count'      alias_is_default=False origin='explicit-external'
    storage='_req_internal'  alias='req_internal'   alias_is_default=False origin='explicit-external'
    storage='age'            alias='age'            alias_is_default=True  origin='default-derived'
    storage='trace_id'       alias='traceId'        alias_is_default=False origin='plugin-added'
    signature: (self, user_name: str, channel: str, req_count: 'int', req_internal: 'str', age: 'int' = 0, *, traceId: str = NOTHING) -> None
    payload binding OK: OrderRequest(user_name='bob', channel='app', count=7, _req_internal='tok', age=0, trace_id='trace-manual')
    attrs.evolve(req_count=99) -> count = 99

  == Naive policy signature: (self, user_name: 'str', count: 'int') -> None
    naive call with agreed name req_count -> TypeError: ... __init__() got an unexpected keyword argument 'req_count'

  == ChildReq (inheritance, idempotent) ==
    storage='tenant'  alias='tenant'  alias_is_default=True  origin='default-derived'
    storage='trace_id' alias='traceId' alias_is_default=False origin='plugin-added'
    storage='plan'    alias='plan'    alias_is_default=True  origin='default-derived'
    child instance: ChildReq(tenant='t1', trace_id='trace-00000000', plan='pro')

  collision guard OK: 参数名冲突 'x': a vs b
  ```

  对照实验证明：采用“按字符串相等/无条件映射 alias”的朴素策略会把显式契约
  `req_count` 改成 `count`，并用旧约定名调用时抛出 `TypeError`；来源驱动策略
  则保持接口不变。

- 仓库原生回归测试（`uv run --frozen pytest`，使用本仓库源码 editable 构建）：
  - 定向 `-k "alias or evolve_name or new_field or explicit_alias or evolve_alias"`：
    **7 passed**；
  - 完整 `tests/test_hooks.py`：**20 passed**。
  - 其中 `test_hook_explicit_alias_matching_default` 等用例直接验证本方案依赖的
    来源语义。
- 边界实测：
  - `alias=""` 被默认解析覆盖（`alias='foo', alias_is_default=True`）；
  - 默认规则产出非法参数名（`_1` → `1`）时类创建抛 `SyntaxError`；
  - 子类 transformer 改名继承字段导致 slot 分裂、基类方法访问旧存储名
    `AttributeError`（见 6.1），而“基类与子类均经同一幂等插件装饰”的路径正常。

---

## 9. 关键代码位置索引（本仓库）

| 主题 | 位置 |
|---|---|
| 默认 alias 派生规则 `name.lstrip("_")` | `src/attr/_make.py:2451-2459` |
| `Attribute.alias` / `alias_is_default` 槽位与文档 | `src/attr/_make.py:2462-2506`（槽位 `2510-2529`） |
| `Attribute` 构造时来源标志赋值 | `src/attr/_make.py:2585-2589` |
| `from_counting_attr` 传入 `ca.alias, ca.alias is None` | `src/attr/_make.py:2594-2626` |
| `Attribute.evolve` 的 name/alias 传播规则 | `src/attr/_make.py:2629-2660` |
| 旧 pickle 无标志时的相等性启发式（仅兼容兜底） | `src/attr/_make.py:2672-2687` |
| 变换前默认 alias 解析 | `src/attr/_make.py:468-475` |
| `field_transformer` 调用点 | `src/attr/_make.py:477-478` |
| 变换后新字段补解析 | `src/attr/_make.py:494-499` |
| 继承字段收集（`evolve(inherited=True)`） | `src/attr/_make.py:320-351` |
| 生成 `__init__`：`arg_name = a.alias`、赋值用 `a.name` | `src/attr/_make.py:2232-2310` |
| `attrs.evolve` 按 alias 收参、按 name 取值 | `src/attr/_make.py:634-644` |
| slotted 类重建与 slot 名过滤（继承风险） | `src/attr/_make.py:859-969`（`base_names` 见 `696-698`） |
| `asdict` 以 `a.name` 为键 | `src/attr/_funcs.py:81-91` |
| `field`/`attrib` 的 `alias=` 入口 | `src/attr/_make.py:104-214`；`src/attr/_next_gen.py:449,586-623` |
| 官方 transformer + `alias_is_default` 示例 | `docs/extending.md:187-274`（判别用法 `253-264`） |
| alias 与私有名下划线约定文档 | `docs/init.md:70-113` |
| 来源标志与相等陷阱的回归测试 | `tests/test_hooks.py:238-380`（陷阱用例 `345-360`） |

---

## 附：给插件实现者的最短行动清单

1. 永远用 **provenance 标志/标记**分类，不要用名字相等分类。
2. 统一改名只写 `f.evolve(name=T(f.name))`；让 attrs 的内建规则决定默认 alias
   是否随动；显式 alias 自然冻结。
3. 业务作者的外部约定一律走 `request_field(external_name=...)`，同时落原生
   `alias` 和 metadata 来源戳。
4. 插件新增字段出生即定 `name` + `alias` + `plugin-added` 戳，建议 `kw_only`。
5. 上线前做签名快照 + 真实报文回放 + 陷阱字段审计；T 幂等、带版本。
6. 改名在模型自己的装饰层完成，不要在子类 transformer 里改继承字段名。
7. 对已公开但希望保留的默认名，先回填显式 alias 冻结，再开存储变换；
   跨团队旧名用请求适配层兼容，不做静默改写。
