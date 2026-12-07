# 批量提交接口的校验错误归属分析（attrs 现成校验组合）

> 范围：本仓库中的 `attrs.validators`（`deep_iterable` / `deep_mapping` / `and_` / `or_` / `not_` / `optional` 及单值校验器）与生成式 `__init__`、`on_setattr`、`attrs.validate()` 的执行路径。
> 结论基于源码阅读 + 在本仓库上以 `PYTHONPATH=src`、Python 3.12.3 运行的探针脚本（临时脚本置于 `/tmp`，未改动仓库）。
> 目标：判断现有组合能把错误定位到“整批/容器”还是“某个成员/键/值”的哪一层，以及失败时输入已经被消费到什么程度。

## 1. 结论速览

1. **现有校验组合只能稳定定位到“字段（Attribute）”这一级，成员级信息是“附带的”，且不保证存在。**
   - `deep_iterable` / `deep_mapping` 不会把成员下标、键、键/值角色传给子校验器，异常里也没有这些字段（`src/attr/validators.py:340-348`、`394-405`）。
   - 消息里只有属性名和出错值（例如 `'items' must be <class 'int'> (got '3' ...)`），**没有 `[0]`、`[1]` 之类的下标**。
   - 异常 `args` 的形状随所用子校验器而变：只有 `instance_of`、`matches_re`、`in_`、`optional`、`not_`、以及被它们包装的成员校验会带 `(msg, Attribute, expected, value)`；`lt/le/ge/gt/ne`、`min_len/max_len`、`is_callable`、`or_`、自定义校验器**不带完整的结构化字段**（见 §3 表）。
2. **“容器不合法”与“某个成员不合法”在异常类型上没有区分。**
   - 两者都可能是同一个 `TypeError`/`ValueError`，唯一可用的线索是 `args[3]` 是否**同一个对象**（identity）等于调用方传入的整个容器：容器校验失败时 `args[3] is 整个输入`；成员校验失败时 `args[3]` 是成员。该线索只在 `args` 带 value 的校验器上成立，且对生成器、嵌套容器、重复值都不可靠。
3. **只要发生成员错误，整批构造就已经失败**：attrs 没有“部分成功”语义。成员错误 ≠ 其他成员合法，也不等于其他成员没被检查（出错点之前的成员已被逐个校验）。
4. **失败不等于“输入从未被处理”。**
   - 生成的 `__init__` 先对**所有字段**赋值（并跑完所有 converter），再按字段定义顺序跑校验器（`src/attr/_make.py:2386-2394`）。校验失败时，converter 的副作用已发生、`__attrs_pre_init__` 已运行、`__attrs_post_init__` 未运行。
   - 成员迭代是“遇到第一个坏成员即停”：之前的成员已被读取，之后的成员未被读取；生成器因此可能被**部分消费且无法重放**。
   - 若业务采用“先构造/先落库，再 `attrs.validate()`”，失败时对象上的变更**不会被回滚**（`src/attr/_make.py:2004-2019`）。
5. **若要给调用方稳定的“整批 vs 成员 + 位置/键”归属，必须补充接口层**（自定义批校验器或结构化错误类型），不能只依赖现有组合；用 `or_` 会进一步丢失归属（它吞掉所有子异常后只抛一条无 `attr`/`value` 的 `ValueError`，`src/attr/validators.py:724-741`）。

## 2. 校验动作的真实执行顺序

生成式 `__init__`（`src/attr/_make.py:2187` 起，校验块在 `2386-2394`）的语义是：

```
__attrs_pre_init__()         # 若有（_make.py:2207）
赋值字段 1 .. N（含 converter） # 所有字段都先落到实例上
if run_validators:
    校验字段 1 .. N（按字段定义顺序，遇到异常即中断）  # _make.py:2225-2234, 2386-2394
__attrs_post_init__()        # 若有（_make.py:2397）
```

探针验证：
- 字段 `b` 的 converter 抛错会**先于**字段 `a` 的 validator 报出（赋值阶段全部先完成），错误是原始 `ValueError`，`args` 中没有 `Attribute`、没有字段归属。
- `__attrs_pre_init__` 在失败时已执行；`__attrs_post_init__` 在失败时未执行。
- 参数绑定错误（缺参/多参，例如 `__init__() got an unexpected keyword argument 'extra'`）发生在赋值与 converter 之前，这是少数“确实什么都没消费”的情形。

`on_setattr`（mutable 类默认 `setters.pipe(setters.convert, setters.validate)`，`src/attr/_make.py:57`）路径：
- converter 先跑，再校验，通过后才写入实例（`src/attr/_make.py:1213-1216`、`src/attr/setters.py:41-56`）。
- 失败时实例保留旧值（探针：`s.x` 仍为原值），但 converter 的副作用已经发生。

`attrs.validate(inst)`（`src/attr/_make.py:2004-2019`）：
- 对实例的**当前**值逐字段校验，失败时不会撤销此前对对象的修改（探针：批量字段被 append 了坏元素后再 `validate`，报错后坏元素仍在）。

此外校验器可被全局关闭（`set_disabled()` / `disabled()` 上下文，`src/attr/validators.py:43-90`，线程不安全）；关闭时非法批输入会被静默接受。若接口依赖“已校验”这一事实，应检查 `get_disabled()`。

## 3. 现有校验组合能提供的定位信息（按校验器）

| 校验器 | 失败异常的 `args` | 字段名 | 出错值 | 期望类型/约束 | 成员位置/键 | 备注 |
|---|---|---|---|---|---|---|
| `instance_of` (`validators.py:94-108`) | `(msg, Attribute, type, value)` | ✅ `args[1].name` | ✅ `args[3]` | ✅ `args[2]` | ❌ | 最完整 |
| `matches_re` (`131-147`) | `(msg, Attribute, pattern, value)` | ✅ | ✅ | ✅ | ❌ | |
| `in_` (`236-254`) | `(msg, Attribute, options, value)` | ✅ | ✅ | ✅ | ❌ | |
| `optional` (`201-212`) | 透明委托，形状同子校验器 | ✅* | ✅* | ✅* | ❌ | `*`取决于子校验器 |
| `not_` (`650-681`) | `(msg, Attribute, child, value, exc_types)` | ✅ | ✅ | —— | ❌ | 失败 = “子校验器没报错”，语义反转 |
| `lt/le/ge/gt/ne` (`461-536`) | `(msg,)` | ⚠️仅消息文本（`'x' must be < 3: 5`） | ⚠️仅文本 | ⚠️仅文本 | ❌ | 无结构化字段 |
| `min_len/max_len` (`554-609`) | `(msg,)` | ⚠️仅文本 | ⚠️仅文本 | ⚠️仅文本 | ❌ | 作容器约束时尤其弱 |
| `is_callable` (`295-330`) | `(msg, value)` | ⚠️仅文本 | ✅ `args[1]` | —— | ❌ | 无 `Attribute` |
| `and_` / 字段传 list (`_make.py:3369-3394`) | 原样透传第一个失败子校验器 | 取决于子校验器 | 取决于子校验器 | 取决于子校验器 | ❌ | **无法从异常判断是链中哪个子校验器失败** |
| `or_` (`724-741`) | `(msg,)`，`msg` 里只有各校验器 repr 和整个值 | ❌ | ⚠️仅 `repr(value)` | ❌ | ❌ | **吞掉所有 `Exception`**，无 `__context__`/`__cause__` |
| 自定义校验器 | 自定义 | 由实现决定 | 由实现决定 | 由实现决定 | ❌（签名无此参数） | 业务异常会原样穿透 |
| converter | 原始异常（如 `int('abc')` 的 `ValueError`） | ❌ | 由异常决定 | ❌ | ❌ | 赋值阶段，先于所有 validator |

关键点：校验器调用签名固定为 `(inst, attr, value)`，**没有下标/键/角色参数**；因此 `deep_iterable` / `deep_mapping` 即使想传位置也无渠道，现有异常也不可能携带位置。

### 3.1 `deep_iterable` 的粒度（`src/attr/validators.py:334-359`）

执行顺序（`__call__`, 340-348）：

1. 若有 `iterable_validator`，先对**整个容器**执行；
2. 否则/通过后，按迭代顺序对每个成员执行 `member_validator(inst, attr, member)`；
3. 任一成员失败立即抛出，后续成员不再检查。

由此：
- 若容器约束与成员约束同时不满足，**只会看到容器错误**（`tests/test_validators.py:567-577` 的 `test_fail_invalid_member_and_iterable` 也确认了这一点）。
- 成员错误消息只带属性名和坏成员值，形如 `'items' must be <class 'int'> (got '3' that is a <class 'str'>).`，**无法直接得到 `[2]` 这样的位置**。
- 用枚举/自定义成员校验器时，业务代码当然可以自己记录下标，但 `attrs` 不会把下标放进异常。

位置能否事后推断：
- 只能在原容器上做 **identity 扫描**（`args[3] is x`）。探针对 `[1,2,"x","x"]` 得到 `[2,3]`（重复/驻留值歧义），对不可哈希/相等重复值同样歧义；对生成器已无法扫描（已消费）。
- 对 `set`、`dict`（`deep_iterable` 迭代的是键）没有稳定“下标”语义；字符串会被按字符迭代（见 §4）。

### 3.2 `deep_mapping` 的粒度（`src/attr/validators.py:389-408`）

执行顺序（394-405）：`mapping_validator`（若有）→ 对每个键：`key_validator(key)` → `value_validator(value[key])`。

- 值校验失败时，异常里只有**值**（`args[3]`），**没有对应的键**，也没有“这是 key 还是 value 失败”的标志。
- 若键校验器和值校验器期望类型相同（例如都 `instance_of(str)`），探针显示两种失败的 `args[2]/args[3]` 形状完全一致，**无法区分角色**，只能去映射里扫描哪个键/值的 identity 匹配（同样有重复值歧义）。
- 键失败时，该键对应的值不会检查；前一个键的值失败时，后续键完全不处理。
- 未提供 `mapping_validator` 时，非映射输入（`None`、`list`、`str`）会在 `for key in value` / `value[key]` 处产生**原始 `TypeError`**（`'NoneType' object is not iterable`、`list indices must be integers or slices, not str`、`list index out of range`），既无字段归属也无“容器不合法”标识，容易被误判为内部 bug。

### 3.3 嵌套深校验

`deep_iterable(deep_iterable(...))` 只保留**最内层**的出错值（成员错误时 `args[3]` 是叶子值；内层容器错误时 `args[3]` 是内层容器对象）。外层下标无法从异常恢复；只能靠 identity 对每一层做猜测。层级越深，归属越不可靠。

## 4. 容器约束如何影响错误归属

1. **容器约束是第一道闸门。** `iterable_validator` / `mapping_validator` 失败时，成员迭代尚未开始（探针：容器失败时生成器一个元素都没被取）。这时可以较有把握地把它当作“整批/容器整体不合法”。
2. **不配置容器约束会改变语义，而不只是少一条检查：**
   - `deep_iterable(member_validator)` 收到 `str` 会按**字符**逐字校验（探针：`"aaa"` 通过 `matches_re("a+")`；`"abc"` 报出 `'b'` 不匹配）；收到 `dict` 会校验**键**；收到非可迭代对象抛无归属的 `'int' object is not iterable`。
   - `deep_mapping(value_validator=...)` 收到 `list` 会以整数下标语义“成功”或抛 `IndexError`（探针：`[0,0]`、`[1,1]` 被接受；`[1,2,3]` 中缺失键时可能 `IndexError`）。这会把“容器形状错误”伪装成“通过”或内部异常。
   - 带容器约束时，若容器约束本身是 `min_len`/`max_len`/`lt` 这类，失败异常只有一条文本消息，`args` 里没有 value，**程序化区分容器/成员更加困难**。
3. **只要容器约束缺失或过于宽松，成员错误与容器错误就会混在同一个异常形状里**；接口层必须自己补 `instance_of(list/dict)` 等容器校验器，并把容器级失败映射为“整批拒绝”。

## 5. 失败时“已消费输入 / 已发生动作”意味着什么

### 5.1 已发生的动作（按时间顺序）

| 阶段 | 失败前是否已发生 | 证据 |
|---|---|---|
| 参数绑定 | 否（缺参/多参直接失败） | 探针：多余关键字时 converter 未运行 |
| `__attrs_pre_init__` | 是 | 探针：校验失败时 pre log 已记录 |
| 所有字段赋值 | 是 | 生成代码先赋值后校验（`_make.py:2386-2394`） |
| 所有字段 converter | 是（按字段顺序） | 探针：后面的字段 b 的 converter 先于字段 a 的校验报错 |
| 前面字段的校验 | 是（全部通过） | 按定义顺序 |
| 出错字段：容器校验 | 是 | `deep_iterable` 第一步 |
| 出错字段：此前成员 | 是（逐个成员） | 迭代到失败成员为止 |
| 失败成员及其后成员 | 失败成员已被读取用于校验；其后未读取 | 生成器探针：坏成员后剩 `[3]` |
| 后续字段的校验 | 否 | 异常中断 |
| `__attrs_post_init__` | 否 | 探针 |
| 实例构造 | 失败（异常从 `__init__` 抛出，实例不会返回给调用方） | 生成式 `__init__` |

### 5.2 因此，各类失败对调用方语义不同

- **容器级失败**：容器形状/长度等不合法；成员未被迭代（但 converter 可能已经遍历/改写输入）。
- **成员级失败**：批中至少一个成员不合法；其之前的成员已被读取和校验，其后的成员**未检查**；整批仍被拒绝。不能据此断言其余成员合法，也不能重发原请求而不修正。
- **生成器输入**：成员级失败会留下**部分消费且不可重放**的生成器；容器级失败且配置了容器校验器时不消费成员；未配置容器校验器时可能先消费一段再失败。
- **converter 失败**：字段归属完全缺失；对批输入使用 `converter=list`/逐项转换时，转换过程可能已读入全部/部分输入后才失败。
- **`on_setattr` 失败**：实例保持旧值，但 converter 已执行；“写入失败”不等于“值未被处理”。
- **`attrs.validate` 失败**：对象上的既有修改不回滚。
- **`disabled()` / `set_disabled(True)`**：校验根本不发生，非法批会被接受，不能作为“已校验”的证据。

### 5.3 组合校验器的额外失真

- `or_`：把所有子校验器的异常（包括业务异常）都吞掉，只抛一条 `ValueError`；`args` 只有一条消息，没有 `Attribute`、value、`__context__`、`__cause__`。既无法知道哪个分支失败，也无法区分容器/成员。如果业务把它当作“批格式允许两种形态”的兜底，**任何成员的坏值都会退化为一条无定位信息的整体拒绝**；某些兜底分支还可能让本应拒绝的批被接受（探针：`or_(deep_iterable(...), instance_of(str))` 对坏成员批返回整体失败消息）。
- `not_`：按设计反转子校验器结果，会把“成员不合法”吞掉（探针：`not_(deep_iterable(instance_of(int)))` 接受 `["a","b"]`）；只用于确实要“必须不满足”的业务规则。
- `and_` / 字段传 list：顺序执行、原样透传第一个失败；异常不能告诉调用方是链中哪一条约束失败，除非约束自身的消息可读。
- 自定义业务校验器：异常会原样穿透（好），但签名没有下标/键，需要业务自己实现定位；自定义异常也不会带 `Attribute`，除非显式构造。

## 6. 哪些错误信息可以直接展示给调用方

**可直接展示（但仍需接口层筛选格式化）：**
- `exception.args[0]` 的短消息（例如 `'items' must be <class 'int'> (got '3' that is a <class 'str'>).`）：包含字段名、期望、实际值/类型，人类可读。
  - 注意**不要直接展示 `str(e)`**：带 `Attribute` 的异常 `str(e)` 是整个 tuple，探针中长度约 480 字符且包含内部 validator repr（`<deep_iterable validator for ...>`），既难读也泄露实现细节。
- 异常类型（`TypeError` / `ValueError` / `NotCallableError`）可作为粗分类。
- 当 `args[1]` 是 `Attribute` 时，`args[1].name` 是结构化的字段名；`args[2]` 是期望、`args[3]` 是出错值（成员失败时即坏成员）。
- 当 `args[3] is` 调用方传入的**整个容器对象**时，可较可靠地判定为容器级失败（仅对带 value 的校验器成立）。

**不能可靠提供、需要接口补充：**
- 成员下标 / 字典键 / “key 还是 value”角色。
- “整批不合法”与“某个成员不合法”的显式、结构化标志。
- 同一批中**所有**不合法成员：现有批校验器遇第一个错误即停，一次调用只能给出一个（且是迭代顺序上最早的）错误。
- `and_`/`or_` 链中具体失败的分支；`or_` 下甚至无法拿到出错值。
- converter 失败、非映射/非可迭代输入导致的原始 `TypeError`/`IndexError` 的字段归属。
- 批量输入被“消费到哪一位” / 输入是否被 converter 或迭代部分处理。
- “是否可以安全重发原请求”：这不是 attrs 能回答的问题，必须由服务端幂等键/事务边界决定；attrs 错误只能说明“这一次校验在哪个环节失败”。

## 7. 建议的接口层补充（满足调用方“整批 vs 成员 + 是否重发”的需求）

1. **不要直接用 `deep_iterable`/`deep_mapping` 的异常作为业务错误契约。** 在批字段外层包一个自定义校验器：自行 `enumerate`/遍历，捕获每个成员异常，统一抛结构化错误，例如：
   ```python
   class BatchItemError(Exception):
       def __init__(self, *, field, scope, position, key, role, offending, message, processed_prefix):
           ...
   ```
   `scope` ∈ {`container`, `member`, `field`}；`position`（iterable 下标）/`key`+`role`（mapping）；`processed_prefix` 记录失败前已处理的元素数（对“是否已消费输入”的说明）。
2. **始终显式提供容器校验器**（`iterable_validator=and_(instance_of(list), min_len(1), max_len(N))`；`mapping_validator=instance_of(dict)`），否则 `str`/`dict`/`list` 的误迭代与原始 `TypeError`/`IndexError` 会让“容器错误”失去归属。
3. **需要“列出所有坏成员”时，必须自定义聚合循环**；`deep_iterable` 单遍遇错即停，无法一次给出全集。若业务要求“整批校验完成后统一拒绝”，聚合器正合适。
4. **避免用 `or_` 做批格式判定**（吞异常、丢定位、可能接受本应拒绝的输入）；若确实需要“多种合法形状”，手写分支并保留各分支的错误。`not_` 只用于真正的否定规则。
5. **优先使用会携带 `Attribute`+value 的校验器**（`instance_of`、`matches_re`、`in_`）作为成员/容器约束；若必须用 `lt/ge/min_len/max_len`，在外层自定义校验器里补齐字段/值/位置信息。
6. **区分展示层与重发决策**：对外只展示 `args[0]` 或结构化字段；重发判断依据服务端幂等/事务，不要从 attrs 错误推断“原请求从未处理”。若业务采用“先构造后 `validate`”或 converter 有副作用，应确保批处理具备幂等键或“校验-落库”原子性。
7. **依赖校验生效时检查全局开关**：`get_disabled()` 为 `True` 或处于 `disabled()` 上下文时校验不会执行（且该开关非线程安全）。
8. **对生成器/迭代器入参先物化**（在接口边界 `list(...)` 并记录/失败时报告“已消费前缀”），避免成员级失败后调用方持有部分消费的流。

## 8. 一句话对应调用方的两个问题

- **“是整批不合法还是某个成员不合法？”** 现有组合只能给出：字段名 + 出错值 +（若校验器带 value）是否为容器本身；无法可靠给出下标/键/角色。需要接口层补充结构化错误。
- **“失败时原输入是否被处理过？”** 不能假设“从未处理”：赋值/converter/pre-init 可能已发生，成员可能已被部分消费，`validate` 路径的修改不会回滚；只有“参数绑定失败”可近似视为尚未处理。重发安全性必须由幂等设计保证，而不是由 attrs 错误推断。
