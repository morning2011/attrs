# response-filter-propagation：attrs 响应导出中字段/类型过滤规则的传播分析

> 任务背景：业务接口把 `attrs` 模型导出为响应。响应树是混合结构——既有 `@define`/`@attr.s` 业务对象（含嵌套、集合），也有第三方返回的普通字典（`dict`/`list`/JSON 风格叶子）。团队计划用「按字段名 + 按值类型」组合的过滤规则剔除内部信息，并在导出时调整部分值的表示（掩码、枚举/时间格式化、对象展平等）。
>
> 本文结论基于本仓库（python-attrs/attrs，分支 `task/280`，HEAD `024bf01`）的实际源码与一次可复现实验（Python 3.12，`PYTHONPATH=src` 直接导入本仓库 `src/attr`）。关键代码位置：
>
> - `src/attr/_funcs.py:26-149`：`asdict()` 主循环与递归分发
> - `src/attr/_funcs.py:152-227`：`_asdict_anything()`：集合/字典/任意值的递归
> - `src/attr/filters.py:21-72`：内置 `include()`/`exclude()`
> - `src/attr/_make.py:1924`：`fields()` —— 只枚举 attrs 声明字段

---

## 1. 结论摘要（给接口方）

**不能指望「字段名规则 + 值类型规则」这两类规则单独统一保护整棵响应。** 它们在 **attrs 业务对象子图**上是正确传播的：同一个 `filter(attribute, value)` 谓词会沿嵌套 attrs 对象、以及集合/字典中出现的 attrs 节点逐层生效；但规则的**唯一调用点是「遍历一个 attrs 类的声明字段」这一时刻**（`src/attr/_funcs.py:82`）。由此产生结构性盲区：

1. **第三方普通字典的键和值从不经过过滤谓词**。字典里与业务字段同名的键（如 `internal_trace`）、同语义的敏感值（如字符串 `"tok_..."`）不会命中任何「按字段」或「按值类型」规则——因为这些节点没有 `attrs.Attribute` 描述符，值的运行时类型也是 `str`/`dict` 而非内部业务类型。**相同信息放在业务对象里会被剔除，放在第三方字典里会原样出现在响应中。**
2. **类型规则只在 attrs 字段边界上被求值，且看到的是转换/初始化之后的运行时值**。写入声明字段的派生值（`__attrs_post_init__` 计算结果、`converter` 产物）在覆盖范围内；但 `@property`、`cached_property`、自定义 `to_dict()` 等**非声明字段的派生业务值根本不在 `fields()` 枚举内**，`asdict` 不会读取它们，规则自然也不覆盖；若导出层手工把这些属性投影进响应，它们是规则之外的新节点。
3. **过滤与值转换的先后会改变可见内容**。`asdict` 内置顺序是「先 `filter`，后 `value_serializer`」，但递归分发依据的是**转换后的值的类型**（`src/attr/_funcs.py:89`）。若值转换把嵌套业务对象展平成普通字典或字符串，该子树后续层级的字段过滤会被整体绕过；若转换发生在字段 `converter`（构造期）或导出后的独立阶段，类型规则可能在过滤执行前就已失去匹配目标。
4. 此外还有一批**规则管不到的信息边界**：非 attrs 第三方对象被原样透传（可能被 Web 框架的 `json.dumps(default=...)` 或响应模型再次序列化）、字典的键、`astuple` 对字典内嵌 attrs 不传 filter 的差异、内置 `attr.filters.exclude()` 按**精确类**而非 `isinstance` 匹配导致子类漏网、Web 框架/响应模型层的二次序列化、错误响应等。

**可行的统一做法是分层防御**（详见第 7 节）：入口把第三方字典归一化为显式 DTO/attrs 或做键级白名单；在原始对象图上执行字段+类型规则（类型信息最完整）；表示转换不得把敏感子树展平到规则之外，掩码类转换可作纵深防御；最后对**已经是纯数据的整棵响应树**跑一次路径感知的递归红线扫描（键名模式 + 值模式），兜底第三方字典与所有转换产物；接口边界再用显式响应模型（字段白名单）收口。

---

## 2. 规则在导出树中的真实传播模型

### 2.1 `asdict` 的遍历与规则调用点

`asdict(inst, filter=..., value_serializer=...)` 对顶层实例执行（`src/attr/_funcs.py:78-149`，以下为按源码结构整理的伪代码）：

```text
attrs = fields(inst.__class__)          # 只含 attrs 声明字段（含继承来的）
for a in attrs:
    v = getattr(inst, a.name)
    if filter is not None and not filter(a, v):   # ← 规则唯一的逐字段调用点 (:82)
        continue
    if value_serializer is not None:
        v = value_serializer(inst, a, v)          # ← 转换在过滤之后 (:85-86)
    if recurse is True:
        value_type = type(v)                       # ← 用【转换后】类型决定怎么走 (:89)
        if value_type in _ATOMIC_TYPES: ...        # 原子类型直接落盘
        elif has(value_type):  asdict(v, filter=filter, ...)   # 嵌套 attrs：同一 filter 下传
        elif issubclass(value_type, (tuple, list, set, frozenset)):  # 集合：逐元素递归
        elif issubclass(value_type, dict):          # 字典：逐键/值递归
        else: rv[a.name] = v                       # 其他对象：原样保留
```

`_asdict_anything()`（`src/attr/_funcs.py:152-227`）处理集合/字典内部的任意节点：

- 原子类型：直接保留；若有 `value_serializer`，以 `value_serializer(None, None, rv)` 调用（`:166-167`）——**没有字段上下文，也没有 filter 阶段**；
- 带 `__attrs_attrs__` 的对象：递归调用 `asdict(..., filter=filter, ...)`（`:168-177`）——**规则在该 attrs 对象的每个声明字段上重新生效**；
- 集合元素：递归处理每个元素（`:178-198`），元素本身不经过 filter；
- 字典：对**键和值分别**递归（`:199-221`），键/值条目本身不经过 filter；
- 其他类型（包括第三方普通类实例）：`rv = val` 原样返回，仅过一次 `value_serializer(None, None, rv)`（`:222-225`）。

### 2.2 一张表看清「规则在哪生效」

| 响应树中的节点形态 | `filter(Attribute, value)` 是否调用 | 递归后规则是否继续传播 | 实测/代码依据 |
|---|---|---|---|
| 顶层 attrs 实例的声明字段 | 每个字段调用 1 次 | —— | `_funcs.py:80-83` |
| 嵌套 attrs 对象（字段值） | 父字段处用「父 Attribute + 整个子对象」调用 1 次；进入子对象后对其每个字段再调用 | **是**，同一谓词透传 | `_funcs.py:92-100`、`168-177` |
| `list/tuple/set/frozenset` 的元素 | 容器字段处调用 1 次（值是整个容器）；**元素级不调用** | 元素若是 attrs，进入 `asdict` 后其字段被过滤 | `_funcs.py:101-113`、`178-198` |
| **第三方普通 `dict` 的键** | **从不调用**（键不是 Attribute） | 键若是 attrs 对象才会进入 asdict | `_funcs.py:122-144`、`199-221` |
| **第三方普通 `dict` 的值** | **条目级从不调用** | 值若是 attrs，其字段被过滤；值是 `str/dict/list` 等则完全在规则之外 | 同上；实测调用序列见 §3 |
| 原子类型叶子（`str/int/...`） | 否（只在其所属 attrs 字段边界处间接经过） | —— | `_ATOMIC_TYPES`，`_funcs.py:9-23` |
| 非 attrs 第三方对象 | 否 | 否——**原样透传** | `_funcs.py:145-146`、`222-225` |
| `@property` 等非字段派生值 | 否——`fields()` 不包含它们，`asdict` 不读取 | 否 | `_make.py:1924` |

过滤谓词的签名是 `(attribute: Attribute, value: Any) -> bool`，**没有当前路径、父键、来源（业务对象 vs 第三方字典）等上下文**。这意味着同一条规则无法表达「仅当位于 `third_party` 键之下时才剔除 `ssn`」这类按来源/路径区分的策略；它只能看到「当前这个 attrs 字段的名字与值」。

### 2.3 内置 `attr.filters` 的类型规则是「精确类匹配」

`attr.filters.include/exclude` 的实现把传入的类型收进 `frozenset`，判定式是（`src/attr/filters.py:38-43`、`65-70`）：

```python
value.__class__ in cls          # 注意：是 __class__ 精确成员判定，不是 isinstance
or attribute.name in names
or attribute in attrs
```

因此 `attr.filters.exclude(SecretToken)` **不会**剔除 `SecretToken` 的子类实例（实测见 §3.2）。团队若要按「内部敏感值基类/接口」做类型规则，应自定义谓词并用 `isinstance(value, InternalBase)`；另外 `exclude()`/`include()` 也不看注解 `attribute.type`，只看运行时 `value.__class__`。

---

## 3. 相同信息放在不同来源中，为何得到不同处理（实测）

### 3.1 实验模型

构造一棵与题目描述同构的响应对象树（完整可运行脚本的核心如下，所有输出均为实际运行结果）：

```python
from attrs import define, field, asdict
from attr.filters import exclude

@define
class SecretRef:                 # 内部敏感值类型（业务侧）
    value: str

@define
class SecretToken:
    token: str

@define
class AdminToken(SecretToken):   # 子类，用来检验精确类匹配
    pass

@define
class Profile:
    nickname: str
    ssn: SecretRef              # 同一信息（SSN）以业务类型承载

@define
class Item:
    sku: str
    cost_internal: int

@define
class AuditLog:
    event: str
    internal_detail: str

class VendorObject:              # 第三方 SDK 返回的非 attrs 对象
    def __init__(self):
        self.api_key = "vendor-object-secret-KEY"
        self.public_name = "pay-gw"

@define
class Order:
    order_id: int
    internal_trace: str          # 按字段名剔除
    auth: SecretToken            # 按值类型剔除
    admin_auth: AdminToken
    profile: Profile
    items: list
    audit: AuditLog
    third_party: dict            # 第三方返回的普通字典，内含“同样的信息”

order = Order(
    order_id=1001,
    internal_trace="TRACE-INTERNAL-77",
    auth=SecretToken("tok_live_secret_AAA"),
    admin_auth=AdminToken("tok_admin_BBB"),
    profile=Profile("Ada", SecretRef("123-45-6789")),
    items=[Item("SKU-1", 999), Item("SKU-2", 1234)],
    audit=AuditLog("login", "detail: ip=10.0.0.1 secret=audit-x"),
    third_party={
        "vendor": "pay-gw",
        "internal_trace": "TRACE-FROM-VENDOR-88",   # 与被剔除字段同名
        "auth": "tok_vendor_CCC",                   # 同语义密钥，但只是 str
        "ssn": "987-65-4321",                       # 同语义 SSN，字符串
        "profile": {"nickname": "Grace", "ssn": "555-66-7788"},
        "debug": {"internal_detail": "vendor internal log line"},
        "events": [{"internal_trace": "inside-list-dict-000"}],
        "biz_profile": Profile("Hana", SecretRef("111-22-3333")),  # 字典里嵌业务对象
        "vendor_obj": VendorObject(),
    },
)

INTERNAL_NAMES = {"internal_trace", "internal_note", "ssn",
                  "cost_internal", "internal_detail", "auth"}
INTERNAL_TYPES = (SecretRef, SecretToken)

def combined_rule(attribute, value):          # 团队拟用的“字段 OR 类型”组合
    if attribute is not None and attribute.name in INTERNAL_NAMES:
        return False
    if isinstance(value, INTERNAL_TYPES):     # 自定义规则用 isinstance，覆盖子类
        return False
    return True

out = asdict(order, filter=combined_rule)
```

### 3.2 实测结果 A：业务对象子图被正确清洗

`asdict(order, filter=combined_rule)` 的输出中，以下内部信息全部消失：

- `internal_trace`（字段名命中）；
- `auth`（字段名 + `SecretToken` 类型双重命中）、`admin_auth`（`isinstance` 命中父类，**子类也被剔除**）；
- `profile.ssn`（字段名 + `SecretRef` 命中），只保留 `{"nickname": "Ada"}`；
- `items[*].cost_internal` 全部剔除，只剩 `[{"sku": "SKU-1"}, {"sku": "SKU-2"}]`；
- `audit.internal_detail` 剔除，只剩 `{"event": "login"}`。

作为对照，若改用内置 `exclude(SecretToken)`：

```text
'auth' (exact SecretToken) dropped: True
'admin_auth' (AdminToken subclass) kept: {'token': 'tok_admin_BBB'}
```

精确类匹配使子类 `AdminToken` 漏网——这是直接复用 `attr.filters` 时的一个具体陷阱。

### 3.3 实测结果 B：同一信息在第三方字典中全部泄漏

过滤后的 `out["third_party"]` 实际内容（节选）：

```json
{
  "vendor": "pay-gw",
  "internal_trace": "TRACE-FROM-VENDOR-88",
  "auth": "tok_vendor_CCC",
  "ssn": "987-65-4321",
  "profile": {"nickname": "Grace", "ssn": "555-66-7788"},
  "debug": {"internal_detail": "vendor internal log line"},
  "events": [{"internal_trace": "inside-list-dict-000"}],
  "biz_profile": {"nickname": "Hana"},
  "vendor_obj": "<__main__.VendorObject object at 0x...>"
}
```

即：

| 同一信息 | 业务对象来源的处理 | 第三方字典来源的处理 | 差异根因 |
|---|---|---|---|
| 内部追踪号 | `Order.internal_trace` 字段名命中 → 删除 | `third_party["internal_trace"]` 键无 `Attribute`，filter 从未被调用 → **保留** | 字段规则绑定 attrs 字段元数据，不识别裸字典键 |
| 密钥/令牌 | `Order.auth: SecretToken` 运行时类型命中 → 删除 | `third_party["auth"]` 是 `str`，类型规则不匹配；键名规则同样不作用于字典条目 → **保留** | 类型规则按运行时类判定，第三方载荷已是 JSON 原生类型 |
| SSN | `Profile.ssn: SecretRef` 被删 | `third_party["profile"]["ssn"]` 是字符串 → **保留**（含嵌套 dict、list 内 dict 各一处） | 递归只遍历容器结构，不对条目执行谓词 |
| 内部日志明细 | `AuditLog.internal_detail` 被删 | `third_party["debug"]["internal_detail"]` 原样保留 | 同上 |
| 字典中内嵌的 attrs 对象 | —— | `third_party["biz_profile"]` 的 `ssn` 被删，只剩 `{"nickname": "Hana"}` | 递归遇到 attrs 节点会重新 `asdict` 并透传同一 filter（`_funcs.py:168-177`） |
| 第三方非 attrs 对象 | —— | `VendorObject` 被原样透传为对象引用；`json.dumps(out)` 直接 `TypeError: Object of type VendorObject is not JSON serializable` | 未知类型走 `else: rv = val`（`_funcs.py:222-225`） |

最后一行尤其需要接口方注意：**裸对象本身不会进 JSON，但 Web 框架通常自带 `default` 序列化器**。实测 `json.dumps(out, default=vars)` 会把 `VendorObject.__dict__` 整体放出：

```json
... "vendor_obj": {"api_key": "vendor-object-secret-KEY", "public_name": "pay-gw"} ...
```

即过滤规则既没有剔除它，框架的「兜底序列化」反而把它的内部属性公开了。若框架用 `str(o)` 兜底，则可能输出 `VendorObject(...)` 的 `repr`（若类定义了 `__repr__` 包含敏感字段，同样泄漏）。

### 3.4 实测的 filter 调用序列（传播边界的直接证据）

在谓词中记录每次调用的 `(attribute.name, type(value).__name__)`，完整序列为：

```text
('order_id', 'int')
('internal_trace', 'str')
('auth', 'SecretToken')
('admin_auth', 'AdminToken')
('profile', 'Profile')          # 父字段边界：值是整个子对象
('nickname', 'str')              # ↓ 进入 Profile 后逐字段
('ssn', 'SecretRef')
('items', 'list')                # 容器字段边界
('sku', 'str') / ('cost_internal', 'int')   # 两个 Item 各一轮
('sku', 'str') / ('cost_internal', 'int')
('audit', 'AuditLog')
('event', 'str') / ('internal_detail', 'str')
('third_party', 'dict')          # 字典字段边界：值是整个第三方 dict
('nickname', 'str') / ('ssn', 'SecretRef')   # 仅来自字典内嵌的 biz_profile
```

序列里**没有任何一次调用对应 `third_party` 字典内部的键或条目**（`internal_trace`、`auth`、`ssn`、`debug`、`events` 均未触发）；字典内嵌的 `biz_profile` 之所以被过滤，是因为递归把它识别为 attrs 类后进入了新一轮字段遍历。

**这解释了「相同信息、不同来源、不同处理」的根本原因：规则的作用域是 attrs 声明字段图，而不是响应树的所有节点。** 一个节点能否被规则评估，取决于导出遍历器在到达它时是否持有一个 `Attribute` 描述符（或是否把它识别为 attrs 对象），而不取决于信息本身的语义敏感性。第三方字典是「无 schema 区域」：字段名规则在这里退化为无人执行的约定，类型规则面对的是 JSON 原生类型。

---

## 4. 类型规则是否包括派生业务值？

要分四种「派生」来源讨论。结论是：**凡是最终存放在 attrs 声明字段里、能被 `getattr` 读到的值，类型规则都按其运行时类型覆盖；但不是声明字段的派生访问器，规则完全不覆盖。**

### 4.1 构造期 `converter` 的产物：覆盖，但规则看到的是转换后的类型

attrs 字段的 `converter` 在生成的 `__init__` 中、即对象构造时执行；`asdict` 读到的是转换并存储后的值。实测两种相反情形：

```python
@define
class Wrapped:
    key: str = field(converter=lambda v: SecretToken(v) if isinstance(v, str) else v)

@define
class Unwrapped:
    credential: SecretToken = field(
        converter=lambda v: v.token if isinstance(v, SecretToken) else v)

Wrapped("tok_from_plain_string")
# 存储类型 = SecretToken → 类型规则命中 → asdict(filter) 结果为 {}（整个字段被删）

Unwrapped(SecretToken("tok_raw_at_construction"))
# 存储值 = 'tok_raw_at_construction'（str）→ isinstance(..., SecretToken) 为假
# → asdict(filter) 结果为 {'credential': 'tok_raw_at_construction'}  ← 泄漏
```

含义：如果团队「调整值表示」的手段之一是字段 `converter`（例如把内部值对象解包成裸字符串、或把字符串包装成值对象），那么**导出期类型规则的匹配目标已经被 converter 改变**。converter 用掩码（如 `converter=mask_token`）相当于在源头做了脱敏（纵深防御，方向正确）；converter 解包/还原内部结构则会让类型规则失明，只剩字段名规则兜底。

### 4.2 `__attrs_post_init__` 计算并写回声明字段的值：覆盖

`init=False` 的声明字段仍在 `fields()` 中，`__attrs_post_init__` 里通过 `object.__setattr__`（frozen/slots 类）或普通赋值写入的派生值，会被 `asdict` 正常读取并经过 filter。实测：

```python
@define
class Account:
    user_id: int
    role: str = "admin"
    computed_field: str = field(init=False)
    derived_secret: SecretRef = field(init=False, default=None)

    def __attrs_post_init__(self):
        object.__setattr__(self, "computed_field", f"derived-{self.role}")
        object.__setattr__(self, "derived_secret", SecretRef(f"secret-for-{self.role}"))

fields(Account) 的名字 = ['user_id', 'role', 'computed_field', 'derived_secret']
asdict(Account(7), filter=combined_rule)
# = {'user_id': 7, 'role': 'admin', 'computed_field': 'derived-admin'}
#  derived_secret 是运行时 SecretRef → 类型规则命中并剔除；
#  computed_field 是普通 str 且名字不在黑名单 → 保留（符合规则预期）
```

所以「派生业务值」只要落进声明字段，类型规则**包括**它，且判定基于运行时类型而非注解。若派生值是内部类型（如上例 `SecretRef`），类型规则同样能拦住。

### 4.3 `@property` / `cached_property` / 自定义序列化方法：不覆盖

Python 属性和方法不是 `Attribute`，`fields()` 不枚举它们，`asdict` 从不调用它们。实测在同一个 `Account` 上增加：

```python
@property
def display_name(self):
    return f"user-{self.user_id}-{self.role}"

@property
def internal_blob(self):
    return f"role={self.role}; secret={self.derived_secret.value}"
```

`asdict(Account(7), filter=combined_rule)` 的键只有 `user_id/role/computed_field`（`derived_secret` 已被删），**两个 property 都不会出现**——这本身是安全的（不导出）。但接口方通常会在自己的响应组装层显式追加派生展示值，例如：

```python
naive = asdict(acc)
naive["display_name"] = acc.display_name
naive["internal_blob"] = acc.internal_blob   # 派生业务值被手工投影
```

实测结果包含：

```json
{ ..., "display_name": "user-7-admin",
      "internal_blob": "role=admin; secret=secret-for-admin" }
```

`internal_blob` 把已被类型规则删除的 `derived_secret` 又通过 property 读了出来——**过滤发生在投影之前，规则对投影产物一无所知**。这类「派生业务值」必须在投影之后再过一次规则（或让 property 自身脱敏，或在最终树扫描时按值模式拦截）。`functools.cached_property`、自定义 `to_dict()/serialize()/to_response()`、`__getattr__` 动态属性、非 slots 类 `__dict__` 里的额外实例属性都属于同一类边界。

### 4.4 声明注解 `attribute.type`：自定义规则可用，但有坑

组合规则的第一个参数是完整的 `Attribute`，团队可以读 `attribute.type` 做声明层面的判定（例如按注解是否为 `SecretStr`/`InternalRef` 决策）。但：

- 未调用 `attrs.resolve_types()` 时，`from __future__ import annotations` 或字符串前向引用会使 `attribute.type` 是字符串而非类型对象；
- `typing.Optional[X]`、泛型别名、`Annotated[...]` 需要解包；
- 它反映的是**声明**，不是**实际存储值**（converter/post_init 可能已改变运行时类型）。

因此稳妥做法是：**类型规则以运行时值（`isinstance`）为准，`attribute.name`/`attribute.metadata`/`attribute.type` 作为字段维度的补充**。若团队在字段 `metadata={"sensitivity": "internal"}` 上标注策略，自定义 filter 可以读取 `attribute.metadata`，且该谓词会随 `asdict` 递归传播到所有层级的 attrs 字段——但同样到不了第三方字典条目。

---

## 5. 过滤与值转换的先后如何影响最终可见内容

### 5.1 `asdict` 内置的固定顺序：过滤 → 转换 → 按转换后类型递归

`asdict` 的文档明确写明 `value_serializer` 「is run *after* the optional *filter* has been applied」（`src/attr/_funcs.py:59-63`），代码顺序也是先 `filter`（`:82`）后 `value_serializer`（`:85-86`）。这带来三个确定性后果：

1. **当前字段的规则判定基于转换前的原始存储值**。字段名、原始运行时业务类型（`SecretToken`、`AuditLog` 等）在过滤时刻完整可见，类型规则此时最有效。
2. **被过滤丢弃的字段不会执行 serializer**（`continue` 在 `:83`），不存在「先转换出敏感内容再过滤」的内置路径。
3. **但递归分发用的是 serializer 返回值的类型**（`:89` `value_type = type(v)`），且 **serializer 的输出不再经过 filter**。转换可以改变子树的结构形态，从而决定后续层级的过滤是否还有机会执行。

### 5.2 关键绕过：转换把敏感子树「变形」到过滤传播范围之外

实测让 `value_serializer` 把嵌套业务对象 `AuditLog` 展平成普通字典：

```python
def reshape_serializer(inst, a, v):
    if isinstance(v, AuditLog):
        return {"event": v.event, "internal_detail": v.internal_detail}
    return v

asdict(order, filter=combined_rule, value_serializer=reshape_serializer)
# out["audit"] = {"event": "login",
#                 "internal_detail": "detail: ip=10.0.0.1 secret=audit-x"}   ← 泄漏

asdict(order, filter=combined_rule)          # 不做展平转换
# out["audit"] = {"event": "login"}          ← 嵌套 filter 正常删除 internal_detail
```

机制：父字段 `audit` 的 filter 先执行——`AuditLog` 不在类型黑名单、字段名 `audit` 不在字段黑名单，放行；serializer 把它换成 `dict`；随后 `:122` 的字典分支只对键值调用 `_asdict_anything`，**不会再对 `AuditLog` 的声明字段执行 filter**。同理，serializer 若把内部对象 `str()`/`repr()`/`json.dumps()` 成一个字符串（例如为了「调整表示」输出审计文本），递归走原子类型分支，字符串里拼接的全部内部字段对规则而言都变成了一个「公开字段的 str 值」，类型规则再也无法识别。

serializer 在字典/集合叶子上的调用形态也值得记录：实测调用序列中，字典键和值的叶子转换以 `value_serializer(None, None, value)` 调用（`src/attr/_funcs.py:167、225`），**拿不到当前字段名或路径**。因此不要指望在 serializer 里按字段名做精细策略；它适合做无上下文的类型化表示转换（`datetime → isoformat`、枚举 → value、敏感类型 → 掩码）。

### 5.3 三种管线顺序的内容矩阵

团队的「值转换」可能位于三个位置，顺序不同，规则有效性完全不同：

| 管线形态 | 过滤时看到的值 | 字段名规则 | 值类型规则 | 主要风险 |
|---|---|---|---|---|
| **A. 转换在构造期 `converter`，导出时 filter** | converter 产物（§4.1 实测） | 有效（字段名不变） | **可能失效**：内部类型被解包为 `str/dict` 后 `isinstance` 不匹配；若 converter 做了掩码则反而安全 | converter 还原/展平敏感类型 → 类型规则失明，只剩名字黑名单 |
| **B. `asdict(filter=...)` 先过滤，导出后再做表示调整**（团队自有第二阶段） | 原始模型值 | 有效 | 有效（类型信息完整） | 后转换若**新增/拼接/重命名/展平**节点（如追加 property 派生串、`repr` 内部对象、改键名），新节点不再受规则约束；转换本身不脱敏时，存活内容按预期输出 |
| **C. 先全量导出/转换为纯数据树，再统一过滤** | 已是 `dict/list/str/int` | 退化为按键名匹配，可能被别名/重命名绕过 | **基本失效**：业务类型已不存在；只能靠键名模式和值正则 | 业务对象与第三方字典被拉平成同构纯数据后，两类规则的原始设计前提消失；若过滤是 `(Attribute, value)` 形态甚至无法直接复用 |
| **D. （attrs 内置）filter → `value_serializer`，但 serializer 展平子树** | 当前字段为原值；嵌套层级可能被变形跳过 | 当前层有效 | 当前层有效；**被展平子树的深层字段规则被绕过**（§5.2 实测） | 「转换」恰好发生在递归之前，等于在传播链路上开了缺口 |

一个安全的顺序原则是：**在类型与字段元数据最完整的阶段做判定（对象图上的 filter），把表示转换限制为「不增加信息、不改变节点边界」的映射（原子值格式化/掩码）；任何会把对象变成 dict/str、会拼接派生内容、会改名的转换，都必须在转换函数内部完成脱敏，并在转换之后对结果树复跑一次红线扫描。**

### 5.4 兜底扫描在最终树上的实测效果

在**完全不过滤**的 `asdict(order)` 结果上，对最终纯数据树执行一次路径感知递归清洗（键名模式 + 值正则 + 对象 `__dict__` 兜底）：

```python
KEY_PATTERNS = ("internal", "secret", "token", "ssn", "credential",
                "trace", "debug", "password", "api_key")
VALUE_PATTERNS = [
    (re.compile(r"tok_[a-z]+_[A-Z]+"), "<redacted-token>"),
    (re.compile(r"\d{3}-\d{2}-\d{4}"), "<redacted-ssn>"),
    (re.compile(r"TRACE-[A-Z]+-\d+"), "<redacted-trace>"),
    (re.compile(r"vendor-object-secret-[A-Z]+"), "<redacted>"),
    (re.compile(r"secret=audit-x"), "secret=<redacted>"),
]
# 递归 dict / list / tuple / set / str；未知对象转 vars() 后递归
```

清洗后对序列化 JSON 逐一检查敏感标记：`TRACE-INTERNAL`、`TRACE-FROM-VENDOR`、`tok_live`、`tok_admin`、`tok_vendor`、三个 SSN、`vendor-object-secret`、`internal log line`、`audit-x` **全部不存在**（11/11 标记 `present: False`），包括所有第三方字典条目、嵌套列表字典和透传对象。这说明「最终整树扫描」能 uniform 覆盖两类来源——但它是**模式/黑名单兜底**，需要持续维护模式，不能替代入口 schema 收口。

---

## 6. 仍需另外处理的信息边界（接口方行动清单）

以下边界均**不在**「字段名 + 值类型」组合规则（以 `asdict(filter=...)` 为载体）的可靠保护范围内，需要接口方明确另行建设：

| # | 信息边界 | 为什么现有规则覆盖不到 | 需要的额外处理 |
|---|---|---|---|
| 1 | **第三方普通字典的任意键值**（含深层嵌套 dict/list、字典的**键**、集合元素） | filter 只在 attrs 字段边界调用；裸 dict 条目无 `Attribute`（§3.3） | 入口归一化为显式 DTO/attrs 并按字段白名单映射；或在最终纯数据树做路径感知键名/值模式扫描；对 `third_party` 这类「透传字段」单独评审 schema |
| 2 | **第三方返回的非 attrs 对象**（SDK 模型、dataclass、Pydantic 模型、自定义类） | `asdict` 对未知类型原样透传（`_funcs.py:222-225`）；若它是 dataclass/Pydantic，`has()` 也不认（只认 `__attrs_attrs__`） | 导出前显式转换为响应 DTO；或提供 `value_serializer`/框架 `default` 统一序列化并在其中脱敏；禁止框架用 `vars()`/`str()` 兜底后不经扫描直接输出 |
| 3 | **派生业务值**：`@property`、`cached_property`、`to_dict()/serialize()`、`__getattr__`、`__dict__` 动态属性 | 不在 `fields()` 内，`asdict` 不读取（§4.3） | 响应模型显式声明要输出的派生字段；投影后再过同一规则/最终扫描；敏感 property 内部直接返回掩码值 |
| 4 | **字段 `converter` / `__attrs_post_init__` 改变类型或解包敏感对象** | 过滤看到的是转换后运行时值（§4.1） | 审查 converter 方向：敏感类型→裸值的解包必须配套字段名规则或掩码；在 converter 阶段即做脱敏（纵深防御） |
| 5 | **`value_serializer` 展平/字符串化子树、追加派生内容、重命名键** | 转换先于递归分发，变形子树绕过深层 filter；serializer 输出不再过滤（§5.2） | 约束 serializer 只做原子值表示转换；展平逻辑内置脱敏；转换后复跑整树扫描 |
| 6 | **内置 `attr.filters.exclude/include` 的精确类匹配** | `value.__class__ in types` 不识别子类（§2.3、§3.2） | 自定义谓词使用 `isinstance`；或把所有内部敏感基类/具体类都列入 |
| 7 | **`astuple` 导出路径中字典内嵌的 attrs** | 实测 `astuple` 的 dict 分支调用嵌套 `astuple` 时**未透传 filter**（`_funcs.py:323-341`）：`astuple(Box({"k": Secret("tok-in-dict")}), filter=f)` 中 `Secret.token` 的 filter 从未调用，token 出现在结果里 | 响应若走 tuple/位置式格式，需单独验证并修补/改用 `asdict`；为该路径写泄漏回归测试 |
| 8 | **Web 框架/响应序列化层的二次处理**（FastAPI/Pydantic `response_model`、DRF、`json.dumps(default=...)`、中间件日志等） | `asdict` 产出的 dict 可能被框架再次校验/序列化；若直接返回 attrs 对象，框架可能走自己的反射 | 接口边界使用显式响应模型（字段白名单 + 类型），不要把 attrs 实例或含未知对象的 dict 直接交给框架；确认错误处理路径同样经过清洗 |
| 9 | **错误响应、异常对象、traceback、请求/响应日志、调试字段** | 通常不在主响应模型遍历内；异常的 `__dict__`/`args`/`traceback` 可能含内部信息 | 统一异常→对外错误 DTO（只含错误码/安全消息）；日志与响应出口分离；错误响应也走同一扫描 |
| 10 | **字段别名 `alias` 与响应键映射** | `asdict` 的输出键是 `Attribute.name`（声明名），不是 `alias`（`docs/names.md`）；响应映射层可能改名 | 字段名黑名单要覆盖「响应中实际出现的键」（别名、映射后名称）；以最终 JSON 键为准维护规则 |
| 11 | **规则是黑名单/枚举式的固有缺口** | 名字列表/类型列表永远滞后于新内部字段、第三方新键名、新内部类型 | 接口边界优先**白名单**（响应 DTO 只声明允许输出的字段）；黑名单规则作为纵深防御；把「同一信息双来源」做成 CI 泄漏测试 |
| 12 | **路径上下文缺失与递归终止** | filter 拿不到路径/来源（§2.2）；自引用/循环结构可能导致递归异常（非泄密，但影响导出稳定性） | 需要按来源/路径差异化策略时，用自定义递归 walker（携带 path）而非仅靠 `asdict(filter=)`；对循环引用设防护 |

---

## 7. 建议的目标架构（让规则真正「统一」）

推荐四层，每层职责单一、互为兜底：

```text
第三方响应 ──► [L0 入口归一化] 第三方 dict/对象 → 显式 attrs/DTO（白名单映射 + 键级清洗）
业务 attrs 模型 ──► [L1 对象图过滤] asdict(filter=组合谓词)
                   · 字段维度：attribute.name / metadata / 解析后的 type
                   · 值维度：isinstance(运行时值, 内部类型基类)
                   · 同一谓词随 asdict 递归传播到所有嵌套 attrs
                 ──► [L2 表示转换] value_serializer / 响应映射
                   · 只做：datetime→isoformat、enum→value、敏感值→掩码
                   · 禁止：把敏感子树 repr/展平成无规则结构（如必须，转换内脱敏）
                 ──► [L3 最终纯树红线扫描] 路径感知递归 walker
                   · 键名模式（含第三方键、别名、嵌套键、dict 键）
                   · 值模式（token/SSN/手机号等正则、内部类型残留）
                   · 未知对象 → 拒绝或显式 DTO 转换，不允许 vars()/str() 裸兜底
                 ──► [L4 接口响应模型] 框架 response_model / 显式序列化 schema 白名单
```

L1 解决「业务对象子图」的精确治理（类型信息完整、可利用 metadata）；L0 消灭「第三方无 schema 区域」这一最大盲区；L3 是不依赖来源的统一兜底，保证无论节点来自哪条路径、经历过什么转换，最终字节级内容都过同一套红线；L4 把「能输出什么」从黑名单变为白名单。

最小可用的 L3 骨架（已在实验中验证思路）：

```python
import re
KEY_PATTERNS = ("internal", "secret", "token", "ssn", "credential",
                "trace", "debug", "password", "api_key")
VALUE_RULES = [(re.compile(r"tok_[A-Za-z0-9_]+"), "<redacted>"),
               (re.compile(r"\d{3}-\d{2}-\d{4}"), "<redacted-ssn>")]

def redact_tree(node, path="root"):
    if isinstance(node, dict):
        return {
            k: ("<redacted>" if any(p in str(k).lower() for p in KEY_PATTERNS)
                else redact_tree(v, f"{path}.{k}"))
            for k, v in node.items()
        }
    if isinstance(node, (list, tuple, set, frozenset)):
        return [redact_tree(v, f"{path}[]") for v in node]
    if isinstance(node, str):
        for rx, repl in VALUE_RULES:
            node = rx.sub(repl, node)
        return node
    if node is None or isinstance(node, (int, float, bool)):
        return node
    # 不应在 L3 遇到未知对象；遇到说明 L0/L2 有缺口，按策略拒绝或转 DTO
    raise TypeError(f"unserializable node at {path}: {type(node)!r}")
```

配套测试建议（防回归，且直接对应本分析的四个问题）：

1. **双来源同信息夹具**：同一敏感信息分别放在业务字段（内部类型）和第三方 dict 键/值（字符串）中，断言最终 JSON 中两种形态都不存在；
2. **派生值夹具**：`post_init` 写回字段、`property`、`cached_property`、自定义 `to_dict()` 各一个，断言导出路径的实际输出；
3. **顺序夹具**：分别覆盖 converter 转换、`value_serializer` 展平、导出后转换三种位置，断言过滤/转换顺序下的可见内容符合安全预期；
4. **子类夹具**：用内部敏感基类的子类验证类型规则使用 `isinstance`；
5. **边界夹具**：非 attrs 第三方对象、dict 键为敏感字符串、`astuple` 路径、框架 `default` 序列化；
6. 可直接运行仓库现有测试确认基线：`python3 -m pytest tests/test_filters.py tests/test_funcs.py -q`（本分析的行为实验使用 `PYTHONPATH=src` 导入本仓库代码完成）。

---

## 8. 一句话回答题目中的四个问题

- **规则能否统一保护整棵响应？** 不能。它能沿 attrs 对象图递归传播并正确处理所有声明字段，但对第三方普通字典条目/键、非 attrs 对象、非字段派生值以及被转换变形的子树没有调用点；必须叠加入口 schema 归一化与最终纯树递归扫描，再由响应模型白名单收口。
- **相同信息为何不同来源不同处理？** 因为规则绑定的是 `attrs.Attribute` 字段边界与运行时值类型：业务对象中的信息携带字段名和内部类型，命中规则；第三方字典中的同一信息只是无描述符的键和 JSON 原生字符串，规则遍历不到、类型也不匹配。传播是按「节点结构类型」而非「信息语义/来源」发生的。
- **类型规则是否包括派生业务值？** 存放在声明字段中的派生值（converter 产物、`__attrs_post_init__` 写回值）按运行时类型被覆盖；`@property`/`cached_property`/自定义序列化方法等非字段派生值不在 `fields()` 遍历内，规则不覆盖，需在投影后单独过规则或脱敏。内置 `attr.filters` 的类型匹配还是精确类匹配，不识别子类，自定义规则应使用 `isinstance`。
- **过滤与值转换的先后如何影响可见内容？** `asdict` 保证字段级「先过滤后 serializer」，但递归按转换后类型分发：转换把敏感子树展平为 dict/str 会绕过深层过滤；构造期 converter 或导出后转换若先于/外于过滤执行，会改变类型匹配目标或引入未经规则评估的新节点。最安全的顺序是「原始对象图上先过滤 → 只做不增信息的表示转换（含掩码）→ 最终纯树复扫 → 响应模型白名单」。

**接口方需要另外处理的边界**即第 6 节清单：第三方字典/对象的入口归一化与最终扫描、派生属性投影、converter/serializer 的脱敏约束、子类匹配、`astuple` 差异、Web 框架二次序列化、错误响应、别名键名与黑名单滞后问题。
