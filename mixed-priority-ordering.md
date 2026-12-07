# 混合优先级排序诊断：attrs 自定义字段比较能提供什么保证

> 场景：任务服务迁移优先级表示期间，队列里同时存在旧的裸数值（`int`）与新的业务优先级对象（如 `BusinessPriority` 枚举）。
> 要求：兼容值可稳定排序；不兼容值必须明确拒绝；**不能把“无法比较”当成“同一优先级”静默处理。**
>
> 本报告基于本仓库源码（`src/attr/_make.py`、`src/attr/_cmp.py`）与 CPython 3.12 实测。所有关键结论均由探针脚本
> `/tmp/attrs268_scratch/probe.py` 复现（以 `python3 -I` 运行，`sys.path` 显式指向本仓库 `src/`）。
> 自定义字段比较能力自 attrs 21.1.0 起提供（见 `CHANGELOG.md` 中 “It's now possible to customize the behavior of `eq` and `order` by passing in a callable”）。

---

## 1. 结论速览

attrs 对自定义字段比较给出的是一套**分层、可组合但不兜底**的保证：

| 维度 | attrs 保证的 | attrs 不保证、需要接入方负责的 |
| --- | --- | --- |
| 字段相等 | 把 callable 当 key 函数调用，以 `key(a) == key(b)` 裁决（`_make.py:1758-1765`） | key 内部如何识别兼容/不兼容值；key 不抛异常时 attrs 不会替你拒绝 |
| 字段排序 | 同一 key 默认镜像到 order，结果放进元组做字典序比较（`_make.py:1779-1832`） | key 输出域是否构成全序；元组比较依赖 key 结果自身支持 `<` |
| 不可比较 | key 主动 `raise TypeError` 时，异常原样穿透到 `==`、`<`、`sorted()`、`heapq`、`hash()` | 捕获异常返回哨兵值、返回 `NotImplemented` 都会被静默吞掉 |
| 类型边界 | 整个对象比较前先做 `other.__class__ is self.__class__` 守卫 | 字段内部的混类型（`int` 与枚举并存）是否可接受，完全由 key 决定 |
| 关系补齐 | 类级四个排序方法一次生成、彼此一致；`cmp_using` 用 `functools.total_ordering` 补齐 | 补齐只做布尔代数推导，**不会把不可比较变成可比较**；自相矛盾的 `lt` 会产生自相矛盾的 `ge` |
| 哈希 | `__hash__` 对同一字段复用同一个 eq key（`_make.py:1685-1691`） | 你需要保证 key 输出可哈希、且相等关系与哈希一致 |
| 稳定性 | 不主动重排相等元素；`sorted()`（Timsort）保持入队顺序 | `heapq` 不保证相等元素的相对次序；同 rank 的新旧表示谁先出队不可依赖 |

**一句话**：只要 key 函数做到“兼容值映射到同一个全序域、不兼容值抛 `TypeError`”，attrs 生成的对象级比较就能把这条纪律无损传递到相等、排序和哈希；但 attrs 没有任何机制阻止 key 自己把错误吞成“相等”，接入条件见第 7 节。

---

## 2. 场景建模与两种接入形态

迁移期队列中单个字段可能持有三种值：

```python
class BusinessPriority(enum.IntEnum):
    LOW = 1
    HIGH = 2

def priority_key(value):
    if isinstance(value, BusinessPriority):
        return int(value)                       # 新对象 → 统一 rank 域
    if isinstance(value, int) and not isinstance(value, bool):
        return value                            # 旧数值 → 同域
    raise TypeError(f"incomparable priority representation: {value!r}")

@attrs.define(order=True)
class Request:
    priority: object = attrs.field(eq=priority_key)
```

attrs 支持两种自定义形态，语义不同，不能混用理解：

1. **key 函数形态**（`field(eq=callable)` / `field(order=callable)`）。
   `_determine_attrib_eq_order` 中的 `decide_callable_or_boolean`（`_make.py:1293-1301`）把 callable 拆成布尔开关 `eq=True` 加 `eq_key`；`order` 缺省时镜像同一个 callable（`_make.py:1315-1316`）。
   key 是普通函数，**它的返回值只是普通 Python 对象**——不存在“返回 `NotImplemented` 让框架走反射”的通道（见 4.3）。
2. **比较器包装形态**（`attrs.cmp_using(eq=..., lt=...)`，`_cmp.py:13-109`）。
   它生成一个带 `__eq__/__lt__/...` 的包装类，支持 `require_same_type` 守卫和 `NotImplemented` 传播，适合 NumPy 数组这类“值本身的比较语义不正常”的字段（见 5.3）。
   迁移场景里优先级是标量 rank，**推荐形态 1**：一个全序 key 同时定义相等与排序，避免两条规则漂移。

实测确认形态 1 的预期行为：

```
HIGH == 2     -> True       # rank 相同即相等
HIGH <  2     -> False
2    <  HIGH  -> False      # 同 rank 双向都不小于
sorted 结果   -> [1, LOW(1), HIGH(2), 2]   # rank 分组，组内保持入队顺序
```

---

## 3. 字段层比较：key 函数到底给出了什么保证

### 3.1 相等裁决：一次调用、一个键、布尔结果

生成的 `__eq__` 对每个参与字段（`a.eq` 为真的字段）输出如下形式（源码 `_make.py:1742-1776`）：

```python
def __eq__(self, other):
    if other.__class__ is not self.__class__:
        return NotImplemented
    return (_priority_key(self.priority) == _priority_key(other.priority))
```

含义：

- key 对左右各调用一次，**字段是否相等完全由两个 key 结果的 `==` 决定**。兼容值若映射到同一 rank（`int(BusinessPriority.HIGH) == 2`），对象即判等——这正是迁移期“新旧表示同权”所需要的语义。
- key 抛出的异常不被捕获。实测 `Request(1) == Request("P1")` 与反向调用都直接得到 `TypeError: incomparable priority representation: 'P1'`，不会回落到 `False`。这是“明确拒绝”能成立的根本机制。
- 多字段时生成的是 `and` 链，**短路求值**：靠前字段不等时，后续 key 根本不执行（实测见 4.4）。

### 3.2 排序裁决：同一个键，进入元组字典序

`order` 缺省镜像 `eq`，因此默认 `order_key is eq_key`。类级排序方法把每个参与字段过一遍 key 组成元组，再交给 Python 元组比较（`_make.py:1785-1832`）：

```python
def attrs_to_tuple(obj):
    return tuple(key(value) if key else value
                 for value, key in ((getattr(obj, a.name), a.order_key) for a in attrs))

def __lt__(self, other):
    if other.__class__ is self.__class__:
        return attrs_to_tuple(self) < attrs_to_tuple(other)
    return NotImplemented
```

由此得到三条直接保证：

1. **相等与排序共用同一映射**：同 rank 的两个请求在 `__eq__` 判等、在 `__lt__` 双向为 `False`，不会出现“相等但又能分出大小”的矛盾。
2. key 的输出域只要本身是全序（这里是 `int`），字段就自动获得传递、三歧（trichotomy）性质——attrs 不实现比较算法，全序性质继承自 key 结果类型。
3. key 抛 `TypeError` 时，`sorted()`、`heapq.heapify()`、`min()/max()` 等一切只依赖 `__lt__` 的调用点同样失败，错误信号无法被排序过程局部吞掉。

### 3.3 排序路径的一个关键差异：key 是预先求值的，不短路

注意 `attrs_to_tuple` 是生成器**先构造完整元组**，然后才开始元组间比较。因此排序路径上 key 的调用时机与相等路径不同——即使靠前字段已经能决定大小，**所有 order key 仍会被先求值一遍**。实测：

```
Sharded(0, "P1") < Sharded(1, 1)   # shard 不同，本可在第一字段分胜负
-> TypeError: incomparable priority representation: 'P1'
   双方 key 都已被求值 -> ['P1']
```

这对迁移场景反而是有利的 fail-fast：**排序会触达每一个参与元素的优先级 key，非法表示在第一次比较时就暴露**，不会因为其他字段抢先决定了顺序而长期潜伏。代价是每次比较都会付出全部 key 的调用成本。

对照之下，相等路径短路：

```
Sharded(0, "P1") == Sharded(1, "P1") -> False；key 调用次数: 0
```

因此不能依赖 `==` 来完成全量合法性巡检——见第 7 节接入条件 7。

### 3.4 key 表达“拒绝”的三种写法，只有一种有效

实测三种常见写法，只有抛异常满足需求：

| key 的行为 | 相等结果 | 排序结果 | 评价 |
| --- | --- | --- | --- |
| `raise TypeError(...)` | 异常穿透，明确拒绝 | 异常穿透，`sorted` 直接失败 | **唯一正确** |
| 捕获异常返回哨兵（如未知类型统一返回 `0`） | 非法值与 rank 0 判等 | 静默排到最前 | 错误被隐藏成普通并列，见 6.2 |
| `return NotImplemented` | `NotImplemented == NotImplemented` 为 `True`，全部判等 | 单例间所有排序均为 `False`，塌缩成退化全序 | 同样静默，且更隐蔽，见 6.3 |

第三行是反直觉的重点：在 key 形态里 `NotImplemented` 没有任何特殊地位。它不会被转成 dunder 的 `NotImplemented` 返回值，只是一个普通单例对象；`NotImplementedType` 的单例与自身相等、互相比较全为 `False`。实测：

```
NI(1) == NI(2) -> True
NI(1) <  NI(2) -> False
NI(1) >  NI(2) -> False      # 所有元素“相等”，排序完全失去区分度
```

---

## 4. 从字段比较贯通到整个业务对象

### 4.1 类守卫：双向裁决的第一道闸门

所有生成方法在比较字段之前先做精确类型检查：

- `__eq__`：`other.__class__ is not self.__class__` 时返回 `NotImplemented`（`_make.py:1750-1751`）；
- 四个排序方法：异类返回 `NotImplemented`（`_make.py:1800-1803` 等）。

返回 `NotImplemented` 不等于返回 `False`，它触发 Python 的**双向裁决（reflected operation）**：解释器转而尝试右操作数的反射方法；两边都让球后，按运算类型走不同终局：

- `==`：回落为对象同一性判定 `self is other`，通常表现为 `False`。实测 `Request(1) == object()` 为 `False`；即使两个不同 attrs 类字段语义完全相同，`Request(1) == Other(1)` 仍为 `False`。
- `<` 等排序：没有“同一性回落”，直接抛 `TypeError: '<' not supported between instances of ...`。实测 `Request(1) < Other(1)` 与 `Request(1) < object()` 均如此。

这保证了迁移期不会出现跨类的意外相等；但也意味着**新旧两种请求类型不能靠 attrs 自动互比**，统一成同一个 attrs 类（或让旧类型在入队前适配成新类）是前提。

### 4.2 多字段对象：字典序、短路与 eager 求值的组合效果

当 `Request` 还有 `shard` 等前置字段时，对象比较是字段的字典序：

- 相等：逐字段 `and`，首字段不等即短路返回（实测非法优先级 key 一次都不被调用）；
- 排序：先对双方求完整 key 元组再字典序比较，任何一个元素的 key 抛错都会使整次比较失败（实测即使 shard 已能分胜负仍抛错）。

实践推论：**排序提供的是“比较时全覆盖”的巡检，相等提供的是“短路加速”**。要保证队列里不存在非法表示，应在入队边界（validator / converter）拦截，而不是指望下游比较偶然发现。

### 4.3 `cmp_using` 形态下的双向裁决

`cmp_using` 生成的包装类里，每个运算符方法先过 `_requirements`（默认含 `_check_same_type`，即 `other.value.__class__ is self.value.__class__`，`_cmp.py:149-160`），不满足则返回 `NotImplemented`；用户函数显式返回 `NotImplemented` 时也原样上抛（`_cmp.py:131-139`）。

实测行为与 key 形态形成对照：

```
Cmp(1) < Cmp(2.0)  -> TypeError        # require_same_type=True（默认），排序拒绝跨类型
Cmp(1) == Cmp(2.0) -> False            # 同样的 NotImplemented，相等回落 False
require_same_type=False 时 CmpAny(1) < CmpAny(2.0) -> True
```

注意这里的 `NotImplemented` 是**包装类 dunder 的返回值**，走的是真正的反射协议；与 3.4 中“key 函数返回 `NotImplemented` 单例”是两套完全不同的机制。迁移场景若改用 `cmp_using`，必须想清楚 `require_same_type`：

- 默认 `True` 时，旧 `int` 与新枚举**不能直接互比**（类型不同即被守卫拦下），需要先把两侧值归一成同一 Python 类型再比较；
- 设为 `False` 则把跨类型裁决权完全交给用户函数，函数自身必须承担 3.4 的拒绝纪律。

### 4.4 哈希：同一条 key 贯穿，相等即可换哈希

生成 `__hash__` 时，参与字段为 `hash is True` 或 `hash is None and eq is True` 的字段；对带 `eq_key` 的字段，哈希的是 **key 调用结果**而非原值（`_make.py:1647-1648, 1685-1691`）。实测：

```
hash(HashableRequest(LOW)) == hash(HashableRequest(1)) -> True
hash(HashableRequest("P1")) -> TypeError: incomparable priority representation: 'P1'
```

即“相等对象必有相等哈希”在自定义 key 下仍然成立，且非法值在哈希时同样被拒绝——把请求放进 dict / set 也不会绕过类型纪律。前提是 key 的输出可哈希（rank 为 `int` 天然满足）。

### 4.5 一个容易踩的开关：`@define` 默认不生成排序

`attrs.define` 的 `order` 默认为 `False`（与老牌 `attr.s` 默认 `order=True` 不同，`docs/comparison.md:68-71` 专门警告）。此时类上没有 attrs 自己的排序方法，`__lt__` 解析到 `object.__lt__`（实测 `EqOnly.__lt__ is object.__lt__` 为真），任何排序尝试都抛 `TypeError`。队列要排序，类装饰器必须显式 `@attrs.define(order=True)`（或用 `@attr.s` / `field(cmp=...)` 同时开启 eq 与 order）。

---

## 5. 自动补齐排序关系：`total_ordering` 到底补了什么

### 5.1 类级：attrs 不用 total_ordering，四个方法直接生成

attrs 类的 `__lt__/__le__/__gt__/__ge__` 是四个独立函数，全部基于同一对元组的对应元组运算（`_make.py:1796-1832`）。因此不存在“由 `<` 反推 `>=`”的布尔近似——只要 key 输出域是全序，四个关系天然一致且严格满足 `a <= b  ⇔  not (a > b)` 等恒等式。

### 5.2 字段级：`cmp_using` 才是 total_ordering 的用武之地

当只给 `cmp_using` 提供 1–3 个排序函数时，它用 `functools.total_ordering` 补齐其余方法（`_cmp.py:100-107`）；只给排序函数不给 `eq` 会在类创建时立即 `ValueError`。补齐是纯布尔推导，CPython 中的推导形如：

- `a <= b` ⇔ `a < b or a == b`
- `a >= b` ⇔ `not (a < b)`
- `a >  b` ⇔ `not (a <= b)`

实测补齐本身工作正常：`Cmp(2) >= Cmp(1)` 由 `__lt__` 与 `__eq__` 正确推出 `True`。

### 5.3 补齐不制造可比较性：反例会产生自相矛盾的关系

`total_ordering` 隐含一个假设：底层 `__lt__` 与 `__eq__` 描述的是**全序**。如果用户函数对“无法比较”的一对值返回 `False` 而不是抛错/返回 `NotImplemented`，补齐会把这个 `False` 误读成“不小于”，制造出矛盾关系。实测：

```python
Weird = attrs.cmp_using(eq=lambda a, b: a == b, lt=lambda a, b: False)
w1, w2 = Weird(1), Weird(2)
w1 != w2   -> True     # 相等关系承认二者不同
w1 <= w2   -> False    # False or (== False)
w1 >= w2   -> True     # not(w1 < w2) —— 被“补”出来的结论
w2 >= w1   -> True     # 反向也成立：两个不同元素互为“大于等于”
```

这正是团队要避免的故障模式的库级翻版：**把不可比较表达成布尔 `False`，自动补齐就会把它改写成确定但矛盾的排序结论**。正确做法是让用户函数对不可比较的输入抛 `TypeError`（或返回 `NotImplemented` 走反射，最终同样以 `TypeError` 终止排序）。

### 5.4 与 Timsort 稳定性的衔接

`sorted()`/`list.sort()` 使用 Timsort，仅消费 `__lt__` 且对相等元素保持原始相对次序。实测混合队列中 rank 1 的组保持 `[int 1, LOW]`、rank 2 的组保持 `[HIGH, int 2]` 的入队顺序。需要区分两层含义：

- **稳定的是“同 rank 元素的入队次序”**，这是可依赖的；
- 同 rank 的新旧两种表示在业务上被定义为**同一优先级**，它们之间没有也不应有额外次序——若队列需要严格的新旧 FIFO，应增加入队序号作为次级排序字段（元组字典序天然支持）。

另注意 `heapq` 只保证堆序、**不保证相等元素的相对次序**（实测同 rank 弹出序与入队序不同），不能把 sorted 的稳定性外推到堆。

---

## 6. 会把迁移错误隐藏成普通排序结果的三种反模式

### 6.1 吞异常返回哨兵值

```python
def sloppy_key(value):
    try:
        return priority_key(value)
    except TypeError:
        return 0                       # 所有未知表示塌缩到 rank 0
```

实测：`SloppyRequest("P1") == SloppyRequest(2)` 为 `False`（0 ≠ 2），但两个 `"P1"` 彼此判等并被 `sorted` 静默排到队首，`heapq.heappop` 直接把非法字符串作为最高优先级弹出。类型迁移错误在系统表面完全不可见，且污染调度决策——这是最危险的一种。

### 6.2 key 返回 `NotImplemented`

如 3.4 实测，key 形态没有反射通道，返回单例会让全部实例在相等上塌缩为 `True`、在排序上全部互不小于，队列退化为插入序且无任何告警。

### 6.3 用布尔 `False` 表达“不可比较”

在 `cmp_using` 的 `lt`（或任何自定义比较方法）里对不可比较输入返回 `False`，经 `total_ordering` 补齐后产生 5.3 的矛盾关系；在 key 形态里等价于把不兼容值映射到某个可比较 rank，同样静默。

三种反模式的共同病灶：**让“我不知道怎么比”流出了一个合法的比较结果**。attrs 的生成代码忠实地消费这个结果，不会二次质疑。

---

## 7. 接入条件：让类型迁移错误无法伪装成排序结果

以下条件全部满足时，attrs 的自定义字段比较才能承担混合优先级队列的裁决职责。

1. **拒绝只能用异常表达。** key 函数对不兼容输入必须 `raise TypeError`（或在 `cmp_using` 函数中返回 `NotImplemented` 并接受反射终局的 `TypeError`）。禁止捕获后返回哨兵、默认 rank 或 `NotImplemented` 单例。错误信息应带上原始值与类型，便于定位迁移漏网数据。
2. **兼容值必须映射到单一全序域，且映射是确定性纯函数。** 旧 `int` 与新枚举统一归约为 `int` rank；同一输入多次调用结果一致、无副作用、无 I/O，否则排序的传递性与稳定性都会失真。
3. **显式处理边界类型。** 注意 `bool` 是 `int` 子类（`isinstance(True, int)` 为真），若布尔值不是合法优先级，key 必须像示例一样显式排除 `bool`；`IntEnum` 成员与 `int` 的互判规则要在 key 内统一，不要留给 Python 默认比较。
4. **保持 eq key 与 order key 同源。** 用 `field(eq=key)` 让 order 缺省镜像，或用 `field(cmp=key)` 同时指定；只有在确有独立业务理由时才分开传 `eq=` 与 `order=`，并自行证明两个映射的 tie 规则一致（`eq` 判等 ⇔ order 三歧中的相等分支）。
5. **保证哈希一致。** 需要入 set / dict / 缓存时，key 输出必须可哈希；不要把该字段标 `hash=False`，否则相等对象哈希不同，容器语义破坏。`@frozen` + 默认 hash 或 `unsafe_hash=True` 均会自动复用 eq key（实测哈希与拒绝行为均正确）。
6. **类级显式开启排序并守住类型边界。** 使用 `@attrs.define(order=True)`；新旧请求若为不同类，attrs 的类守卫会让跨类排序抛 `TypeError`、跨类相等回落 `False`——因此要在入队前把旧表示适配进同一个类，而不是依赖跨类比较。
7. **在入队边界做主动校验，不依赖比较时偶然发现。** 相等路径短路（4.2），长期不被相等比较触及的非法值可能潜伏；应在字段上挂 `attrs.validators` 或在 converter / 入队函数中调用一次 key（或等价的显式类型检查），让非法表示在进入队列时即失败。排序路径的 eager 求值（3.3）作为第二道防线保留。
8. **需要严格 FIFO 时显式建模。** 同 rank 的新旧表示被定义为同优先级，`sorted` 只保证入队序稳定、`heapq` 连这一点也不保证；需要可依赖的先后次序时增加单调入队序号字段，构成 `(priority_rank, seq)` 元组键。
9. **若选用 `cmp_using`，明确 `require_same_type` 的取舍。** 默认 `True` 会拒绝 `int` 与枚举的直接互比，需先归一化值类型；设为 `False` 则拒绝纪律全部由用户函数承担，且不可比较输入必须抛异常或返回 `NotImplemented`，不能返回布尔 `False`（5.3）。

---

## 附录 A：关键源码索引

| 机制 | 位置 |
| --- | --- |
| callable 拆分为 `eq` 布尔位 + `eq_key`，order 缺省镜像 | `src/attr/_make.py:1284-1324` |
| `__eq__` 脚本生成（类守卫、key 调用、`and` 短路链） | `src/attr/_make.py:1742-1776` |
| 排序四方法与 `attrs_to_tuple`（eager key、元组字典序、类守卫） | `src/attr/_make.py:1779-1832` |
| `__hash__` 复用 eq key | `src/attr/_make.py:1644-1713` |
| `cmp_using`、同类型守卫、运算符包装、`total_ordering` 补齐 | `src/attr/_cmp.py:13-160` |
| `field` 的 eq/order 参数语义与版本说明 | `src/attr/_make.py:110-167` |
| 官方文档：自定义比较与 define 的 order 默认值警告 | `docs/comparison.md` |
| 能力引入版本（21.1.0） | `CHANGELOG.md`（callable eq/order 条目） |

## 附录 B：复现方式

```bash
# 探针脚本位于仓库外的独立目录，隔离模式运行，路径显式传入
python3 -I /tmp/attrs268_scratch/probe.py
```

探针覆盖 11 组实测：生成方法源码形态、兼容值稳定混排与 heapq 行为、不兼容值四入口拒绝、哨兵反模式、`NotImplemented` 单例塌缩、跨类双向裁决两条终局、排序 eager 求值 vs 相等短路、`cmp_using` 守卫与反射、`total_ordering` 矛盾推导、哈希一致性、eq/order 独立开关。
