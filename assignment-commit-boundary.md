# 赋值提交边界分析：attrs 赋值异常能否被统一解释为"订单更新未生效"

- 分析对象：本工作区中的 attrs 源码（git HEAD `024bf01`，分支 `task/260`；CHANGELOG 最新发布为 26.1.0，源码已含将在 26.2.0 发布的**生成器 `on_setattr` 钩子**，见 `src/attr/_make.py:161-163` 与 `changelog.d/1592.change.md`）
- 场景：订单聚合对象使用 attrs，在**重新赋值**时通过 `on_setattr` 钩子完成转换（converter）、校验（validator）和审计（audit）；业务层计划捕获赋值抛出的任何异常，统一解释为"本次更新未生效"，然后重试原操作，并以"有没有报错"决定是否重复记账。
- 结论性质：代码语义分析 + 仓库自带测试佐证 + 针对本仓库源码的可运行场景验证（Python 3.12，`PYTHONPATH=src`）。

---

## 0. 结论先行（TL;DR）

1. **"赋值抛异常 ⇒ 新值没有成为对象状态 ⇒ 可以安全重试"这个解释只在一个很窄的契约下成立**：赋值使用的是**普通（非生成器）钩子**，异常确实从钩子链中、在 attrs 的唯一状态写入点 `object.__setattr__` **之前**抛出。此时被赋值的那一个字段保留旧值——这一点由生成代码和仓库测试明确保证（`tests/test_setattr.py:133-145`、`262-280`），slots 与 `__dict__` 两种布局都成立（已实测）。

2. **但异常对象本身不携带"提交是否发生"的信息**。attrs 生成的 `__setattr__` 不包装异常、不附加任何提交状态标记（实测原始异常类型原样传播，`__cause__` 为 `None`）。在本版本新增的**生成器钩子**形式下，代码可以在 `yield`（即提交点）**之后**执行审计：此时审计抛异常，`__setattr__` 同样把异常抛给调用方，但**新值已经是对象状态**（仓库测试 `test_generator_post_yield_exception`，`tests/test_setattr.py:282-301`，断言异常后 `c.x == "new"`）。因此同一种异常（例如 `ConnectionError`）既可能对应"旧值保留"，也可能对应"新值已提交、后置审计失败"，调用方无法仅凭异常区分。

3. **对象状态与外部审计动作不存在共同的回滚边界**。attrs 的提交点只覆盖进程内单个属性的一次 `object.__setattr__`；审计写入（审计库、消息、记账系统）是独立的外部边界。审计放在钩子链中的位置不同，时序完全不同：普通管道里审计在提交**前**执行（可能"先写外部记录、后抛异常"），生成器 post-yield 审计在提交**后**执行。两种摆放都无法保证"异常时对象状态和审计一起回到原点"。实测复现了两类重复审计：普通审计钩子写成功后抛响应丢失异常、生成器后置审计失败后重试，盲重试都产生了第二条审计记录。

4. **一个业务操作通常包含多次赋值**（如先改 `status` 再改 `amount`），而 attrs 对每个字段各自生成一次独立提交。第二步失败时第一步已经落为对象状态（实测混合状态），对"原操作"整体重试会重复执行已成功步骤上的外部动作。

5. **接入建议的核心**：把 attrs 赋值钩子收缩为**纯转换 + 纯校验**（其失败语义才可依赖）；把审计与记账移到赋值边界之外，放进服务层与订单状态**同一个持久化事务 / 事务性 outbox**，并用**稳定幂等键**去重；赋值失败后不要靠异常推断，而要**读回订单真实状态并按幂等键查询审计/记账记录**，由一个结构化结果对象（`applied / rejected / unknown` + 观测快照 + 外部记录状态）驱动后续动作。这样调用方判断的是"失败后的真实订单状态"，而不是"有没有报错"。

**裁决：业务层拟议的统一解释在当前"转换+校验+审计都挂在赋值钩子上、且用异常有无决定重试与记账"的设计下不可靠，不能作为重复记账的安全判据。** 它可以作为纯内存校验阶段的局部语义，但不能上升为整个更新操作（含外部审计/记账）的提交-回滚承诺。

---

## 1. 现有钩子形式：本仓库里"重新赋值"到底挂了什么

### 1.1 两套装饰器的默认行为不同（直接影响订单类怎么写）

| 定义方式 | 类级 `on_setattr` 默认 | 重新赋值时是否自动跑 converter/validator | 代码位置 |
|---|---|---|---|
| 经典 `@attr.s` / `attr.ib()` | `None` | **否**。字段上的 `converter`/`validator` 默认只在生成的 `__init__` 中运行；要在重新赋值时执行必须显式配置 `on_setattr` | `src/attr/_make.py:118`、`src/attr/_next_gen.py` 之外的 `attrs()` 签名默认 `on_setattr=None`（`src/attr/_make.py:1374`）；文档明示 `docs/examples.md:470-472,494-496` |
| 新一代 `@attr.define` / `@attr.mutable` | `_DEFAULT_ON_SETATTR = setters.pipe(setters.convert, setters.validate)` | **是**，默认每次赋值都先转换再校验 | `src/attr/_make.py:57`；`src/attr/_next_gen.py:399-401` |
| `@attr.frozen` | `on_setattr=None`，并把 `__setattr__` 换成 `_frozen_setattrs`，任何赋值（除异常类的 traceback 等内部字段外）无条件抛 `FrozenInstanceError` | 不适用 | `src/attr/_make.py:561-575`；`src/attr/_next_gen.py:431` |

注意一个容易误判的细节：`@define` 的默认管道是**类级钩子**，它内部通过 `setters.convert` / `setters.validate` 去读取每个字段自己的 `converter` / `validator`（`src/attr/setters.py:41-76`）。如果一个 `@define` 类没有任何字段带 converter/validator，`_ClassBuilder` 会把这个默认钩子降为 `None`，干脆不生成 `__setattr__`（`src/attr/_make.py:731-756`）。订单类既然要做转换校验，钩子一定会生成。

冻结类与 `on_setattr` 不能组合：类级 `frozen=True` 加 `on_setattr` 会在**类创建时**抛 `ValueError`（`tests/test_setattr.py:383-407`，`src/attr/_next_gen.py:405-412`）；但可变类可以给单个字段挂 `setters.frozen`，使该字段赋值抛 `FrozenAttributeError` 而其他字段正常（`tests/test_setattr.py:96-115`）。另外，用户自定义 `__setattr__` 与 `on_setattr` 互斥，否则建类时报 `Can't combine custom __setattr__ with on_setattr hooks.`（`src/attr/_make.py:1188-1191`）。

### 1.2 三种可挂载的钩子形态

1. **普通可调用对象**：签名 `hook(instance, attribute, new_value) -> value`，返回值作为最终写入值。可挂在类级（`@attr.s(on_setattr=...)` / `@define(on_setattr=...)`）或字段级（`attr.ib(on_setattr=...)` / `attr.field(on_setattr=...)`）。传入 list/tuple 会在类/字段创建时自动包成 `setters.pipe(*...)`（`src/attr/_make.py:188-189` 与 `1475-1476`）。
2. **管道 `setters.pipe(*setters)`**：按顺序调用，前一个的返回值作为后一个的输入，**最终返回最后一个钩子的返回值**（`src/attr/setters.py:11-29`）。内置环节包括 `setters.convert`（跑字段 converter）、`setters.validate`（跑字段 validator）、`setters.frozen`（直接抛错）、`setters.NO_OP`（对某字段关闭类级钩子的哨兵，`src/attr/setters.py:32-38,82`）。
3. **生成器函数钩子（本快照新增，26.2.0 未发布特性）**：钩子是 generator function；第一次 `next()` 执行到 `yield`，**yield 的值被用作待写入值**；attrs 完成写入后再次 `next()` 恢复执行 yield 之后的代码。文档示例明确把它定位为"需要在设置属性**之前和之后**运行自定义代码"的机制（`docs/examples.md:501-521`；变更说明 `changelog.d/1592.change.md`）。生成器被要求只 yield 一次，第二次 yield 会触发 `RuntimeError("Generator on_setattr hook yielded more than once.")` 并关闭生成器（`src/attr/_make.py:1206-1213`；`tests/test_setattr.py:303-331`）。

还有两个与本分析相关的事实：

- **钩子不在 `__init__` 期间运行**。无论普通还是生成器钩子，构造函数走的是生成的 `__init__`（其中仍执行字段自己的 converter/validator），`on_setattr` 只服务于构造之后的赋值（`tests/test_setattr.py:26-49,194-212`；`docs/examples.md:515` 注释 `# doesn't run on __init__`）。所以"重新赋值时做审计"意味着审计逻辑只会在后续 `order.amount = ...` 时触发，建单时的审计要另走初始化路径。
- 钩子表按字段名索引；对**没有有效钩子**的名字（含 `NO_OP` 字段和 attrs 不管的普通属性），赋值直接走 `object.__setattr__`，不执行任何用户代码（`src/attr/_make.py:1196-1200`）。

---

## 2. 新值何时成为对象状态：唯一的提交点

`add_setattr()` 生成并挂到类上的 `__setattr__` 是整个问题的核心（`src/attr/_make.py:1194-1218`，注释与行号对应本快照）：

```python
def __setattr__(self, name, val):
    try:
        a, hook, is_gen = sa_attrs[name]
    except KeyError:
        _OBJ_SETATTR(self, name, val)          # (A) 无钩子字段：直接写
        return

    if is_gen():
        gen = hook(self, a, val)
        nval = next(gen)                        # (B1) 生成器 yield 前阶段
        _OBJ_SETATTR(self, name, nval)          # (C) ★提交点：新值此刻成为对象状态
        try:
            next(gen)                           # (B2) 生成器 yield 后阶段（提交后）
        except StopIteration:
            return
        gen.close()
        msg = "Generator on_setattr hook yielded more than once."
        raise RuntimeError(msg)

    nval = hook(self, a, val)                   # (B0) 普通钩子：全部用户逻辑
    _OBJ_SETATTR(self, name, nval)              # (C) ★提交点：唯一的状态写入
    return
```

其中 `_OBJ_SETATTR = object.__setattr__`（`src/attr/_make.py:39`）。

由此得到时序事实：

**普通钩子 / pipe 形式**

```
调用方 order.amount = v
   │
   ├─ 按名查钩子表
   ├─ 顺序执行整条 pipe（convert → validate → audit …）   ← 所有用户代码、所有外部副作用都在这里
   │      任一环抛异常 → 异常直接穿出 __setattr__，下面的提交点不会执行
   ├─ hook 返回 nval
   └─ object.__setattr__(self, "amount", nval)           ← 新值唯一成为对象状态的时刻
   │
   └─ 返回调用方（赋值语句正常结束）
```

**生成器钩子形式**

```
调用方 order.amount = v
   ├─ gen = hook(...)
   ├─ next(gen)：执行 yield 之前的代码（转换/校验/准备审计载荷…），得到 yielded 值
   │      此处抛异常 → 提交点未到达
   ├─ object.__setattr__(self, "amount", yielded)        ← ★提交点
   └─ next(gen)：恢复执行 yield 之后的代码（典型位置：写审计/发事件）
          此处抛异常 → 异常穿出，但新值已经在对象上
          正常 StopIteration → 赋值语句才正常返回
```

三点必须强调：

1. **提交点是一次 C 层的 `object.__setattr__`**：对 slots 类写槽位描述符、对非 slots 类写 `__dict__`，过程中不调用任何 Python 用户代码，也没有 attrs 层面的 try/except 或补偿。对 attrs 已登记的字段，这次写入在实践中不会失败（字段名与布局在建类时确定）。
2. **`__setattr__` 不包装钩子异常**。整个函数里唯一的 `try` 只包住钩子表字典查找（`KeyError` 分流）和生成器后置 `next()` 的 `StopIteration` 判定。钩子抛出的任何异常（`ValueError`、`TypeError`、`ConnectionError`、自定义异常……）都以原始类型、原始 traceback 传播，attrs 不添加"是否已提交"的信息。实测一个直接 `raise RuntimeError("raw")` 的字段钩子，调用方拿到的就是同一个 `RuntimeError`，`__cause__ is None`，异常对象上没有任何 attrs 标记。
3. **这个"提交"只是进程内单个对象单个字段的内存状态提交**。它既不是订单持久化（数据库 UPDATE）的提交，也不是审计库/记账系统的事务提交。把它称作"更新生效"的唯一判据，本身就是边界混淆。

仓库测试把上述时序写成了可执行契约：

- 校验失败后旧值不动：`tests/test_setattr.py:133-145`（`va.y = 42` 抛 `TypeError` 后断言 `va.y == "foobarqux"`；正则失败同理）。
- 生成器 yield 前异常 → 值未设置：`test_generator_pre_yield_exception`，`tests/test_setattr.py:262-280`。
- 生成器 yield 后异常 → 值已设置且异常照常传播：`test_generator_post_yield_exception`，`tests/test_setattr.py:282-301`，docstring 原文即 *"If a generator raises after yielding, the value is already set and the exception propagates."*
- 多次 yield → 报 `RuntimeError`，但**第一个 yield 的值已经写入**且 `finally` 清理执行：`tests/test_setattr.py:303-331`（断言 `c.x == "first"`）。

---

## 3. 异常能否表示"旧值仍被保留"：分情形判定

把所有可能的异常来源按"相对提交点 (C) 的位置"分类，结论如下：

| # | 赋值时发生的情况 | 异常抛出点 | 提交点 (C) 是否执行 | 失败后该字段的真实值 | 外部审计/记账可能已发生？ |
|---|---|---|---|---|---|
| 1 | 未配钩子的字段，或 `NO_OP` 字段 | 无用户钩子；仅底层写入 | 执行（且基本不会失败） | 新值 | 与 attrs 无关 |
| 2 | 普通 pipe 中转换/校验抛异常（如非法金额） | (B0)，C 之前 | 否 | **旧值保留** | 取决于审计在 pipe 中的位置；若审计排在失败环节之后则未执行 |
| 3 | 普通 pipe 中审计钩子抛异常 | (B0)，C 之前 | 否 | **旧值保留** | **可能已发生**：审计钩子内部可以先完成外部写、再因响应丢失/后处理失败而抛错；pipe 中更早环节的副作用也已发生 |
| 4 | pipe 中审计排在校验**之前**，后续校验失败 | (B0)，C 之前 | 否 | **旧值保留** | **已发生**：审计可能已记录了那个被拒绝的新值 |
| 5 | 生成器钩子 yield 前抛异常（含转换/校验） | (B1)，C 之前 | 否 | **旧值保留** | yield 前代码若做了 I/O 则可能已发生（但常规写法不应如此） |
| 6 | 生成器钩子 yield 后（提交后）审计抛异常 | (B2)，C 之后 | **是** | **新值已成为对象状态** | **很可能已发生或结果未知**（异常常来自外部调用的超时/响应丢失） |
| 7 | 生成器 yield 两次触发 `RuntimeError` | C 之后的自检 | **是**（第一个 yielded 值） | **第一个新值已写入** | 取决于 post-yield 段是否已产生副作用 |
| 8 | 字段挂 `setters.frozen`，或类是 `@attr.frozen` | 钩子直接 `raise FrozenAttributeError` / `_frozen_setattrs` 直接抛 | 否 | **旧值保留** | 无（钩子本身不做外部动作） |
| 9 | `object.__setattr__` 自身抛异常 | C 内部 | 写入尝试失败 | 取决于底层；对 attrs 登记字段实践中不发生 | 无 |

由此回答题面的三个子问题：

**Q1：新值何时成为对象状态？**
在普通钩子链全部成功返回之后、由 `object.__setattr__` 一次性写入之时；在生成器钩子中则是第一次 `next()` 拿到 yield 值之后、恢复 post-yield 代码之前。钩子的返回/yield 值是"候选新值"，提交点之前对象状态不变。

**Q2：赋值异常能否表示旧值仍被保留？**
只能表示"**异常从生成的 `__setattr__` 逃逸出来**"这一事实。对于表中 #2、#5、#8 这类"异常确定发生在提交点之前"的情形，旧值确实保留——这是 attrs 给出的可靠单字段保证。但：

- 调用方在 `except` 里**没有任何信息**能区分 #2/#3/#4（提交前）与 #6/#7（提交后），因为异常不被包装、不带提交标记，而钩子可以抛出任意异常类型；
- 即使确认是提交前异常，保证范围也仅限**这一个字段的内存值**：钩子链中前序环节对其他字段、全局注册表、缓存以及**外部系统**的修改不在回滚范围内；
- 一个业务操作对订单的多次赋值是**多个独立提交点**。实测（脚本场景 S4）：

  ```
  操作：o4.status = "confirmed"   # 赋值 1，提交成功
        o4.amount = "-1"          # 赋值 2，pipe 校验抛 ValueError
  结果：o4.status == 'confirmed'  # 第一步已生效
        o4.amount == Decimal('100')  # 第二步旧值保留
  ```

  业务层所谓"原操作"通常是一个包含多字段 + 外部记账的用例，而不是一次 `__setattr__`。一次异常只能定位到"某次字段赋值"，不能定位到"整个用例全部未生效"。

**Q3：对象状态与外部审计动作能否一起恢复？**
不能，attrs 不提供、也不可能提供这种能力。详见下一节。

---

## 4. 对象状态与外部审计动作为什么不能一起恢复

### 4.1 两个独立边界，没有事务协调

- 边界 L（本地对象）：`object.__setattr__` 改进程内属性；失败语义如上。
- 边界 X（外部副作用）：审计表插入、审计消息投递、记账分录、事件通知等，由外部系统自己的事务/网络语义决定。

attrs 的钩子只是普通 Python 函数调用，既不参与外部数据库事务，也没有两阶段提交、补偿或回滚协议。把审计放进 `on_setattr`，等于让一个**内存赋值机制**承担了它没有能力保证的**分布式一致性**。

### 4.2 审计在钩子中的三种摆法，故障语义各不相同

**摆法 A：普通 pipe 末位，`pipe(convert, validate, audit)`（最常见的"转换校验审计一体化"写法）**

实测场景 S2（审计桩先落一条审计记录，再抛 `ConnectionError("audit endpoint acknowledged but response lost")`，模拟审计端已写入但响应丢失）：

```
赋值抛出：ConnectionError: audit endpoint acknowledged but response lost
o2.amount（对象状态）：Decimal('100.00')        # 旧值保留（提交点未到）
审计存储 records：[{'command_id': 'cmd-2', ..., 'old': '100.00', 'new': '200'}]  # 审计已落地
```

也就是说，业务层最想要的命题——"报错 ⇒ 更新没生效 ⇒ 重试"——在**对象字段**上成立，在**审计事实上**不成立：审计已经记录了这次 100→200 的变更。此时按原操作重试，pipe 会再跑一遍审计，实测审计表出现**两条相同 command_id 的记录**。若审计同时驱动记账，就是重复记账。

反过来，若审计钩子完全成功、随后的提交点（`object.__setattr__`）理论上不会失败，但进程在"审计返回后、提交写入前"这个极小窗口崩溃，会留下"审计有记录、对象/库未变"的不一致；若审计内部用的是与订单无关的独立事务，这种窗口无法由 attrs 消除。

**摆法 B：审计在 pipe 中但顺序不在最后（或审计自身后还有校验）**

实测错序管道 `pipe(audit_hook, must_be_positive)`，赋值 `amount = -1`：

```
抛出：ValueError: non-positive: -1
o.amount：100                                  # 旧值保留
外部审计 sink：[{'audit_for_new': -1}]          # 审计已记录被拒绝的值
```

`pipe` 只负责把返回值串起来，**不提供阶段间回滚**。因此"审计"在链中的位置就是它相对于提交点的时序位置；任何排在它后面的环节失败，都会造成"外部已记录、本地未提交"。即使把审计放在末位，摆法 A 的"审计部分失败/结果未知"问题依然存在。

**摆法 C：生成器钩子，审计放在 yield 之后（本版本专门支持的"提交后自定义代码"）**

实测场景 S3（生成器内先转换校验、`yield normalized` 触发提交，post-yield 调审计且审计写后抛连接异常）：

```
赋值抛出：ConnectionError: audit endpoint acknowledged but response lost
o3.amount（对象状态）：Decimal('200')           # ★新值已经是对象状态
审计存储 records：[{'command_id': 'cmd-3', ..., 'new': '200'}]
盲重试后：审计记录变为 2 条
```

仓库测试 `test_generator_post_yield_exception` 锁定的正是这一语义：异常时新值已设置。业务层的统一解释在这种摆法下**方向性错误**——异常表示的是"提交后的审计动作失败或结果未知"，而不是"更新未生效"。如果业务层据此重试整个原操作，会在已是新值的对象上再走一遍转换/校验/审计，制造重复审计与重复记账；即使重试时改成"先把对象恢复旧值"，也无法撤销已经落地的外部审计。

**摆法对照小结**

| 审计摆放 | 审计执行相对提交点 | 赋值抛异常时对象状态 | 审计状态的可能性 | 统一"异常=未生效"是否安全 |
|---|---|---|---|---|
| 不放进钩子，由服务层在赋值后做（推荐） | 赋值边界之外 | 钩子异常时旧值；赋值成功后为新值 | 由服务层事务/幂等控制 | 语义清晰，可配合读回判断 |
| 普通 pipe 末位 | 提交**前** | 通常旧值 | 未执行 / 已执行但调用方收到错误（结果未知） | 仅在审计严格全有或全无且可幂等时近似成立 |
| 普通 pipe 中前部 | 提交前 | 旧值 | 可能已记录被后续环节拒绝的值 | 不安全 |
| 生成器 post-yield | 提交**后** | **新值** | 已执行 / 结果未知 | **完全不成立** |

### 4.3 "报错"还可能来自赋值之外的环节

业务用例的代码往往是 `order.amount = v` 与 `bookkeeping.post(...)`、持久化 `repo.save(order)` 写在同一个 try 里。这时捕获到的异常可能来自记账或数据库，而 attrs 赋值本身早已成功、对象已是新值。把 try 块内**任何**异常都记在"赋值未生效"账上，会把三类完全不同的状态混为一谈：

- 钩子拒绝（确定性、输入非法）；
- 赋值成功但后续持久化/记账失败（本地新值、外部未知）；
- 外部调用超时但对方已提交（结果未知，最危险）。

---

## 5. 对拟议策略的可靠性裁决与失败模式清单

**裁决：不可靠（作为业务层通用规则）。** 拟议策略等价于以下隐含断言链：

```
捕获到赋值异常
  ⇒ 断言 a：attrs 没有提交新值（旧值保留）
  ⇒ 断言 b：本次操作的所有外部动作（审计/记账）都没有发生或已回滚
  ⇒ 断言 c：重试原操作不会产生重复效果
  ⇒ 断言 d：可以仅凭"有无异常"决定是否记账
```

其中：

- 断言 a 仅在"普通钩子 + 异常发生在提交前"时成立，且调用方无法从异常识别这一前提；生成器 post-yield、try 块内其他语句的异常直接推翻它。
- 断言 b 在任何把 I/O 放进钩子或与赋值同 try 的设计下都不成立：attrs 没有跨边界回滚，外部动作可能已部分或全部落地（S2/S3/错序实测）。
- 断言 c 只有在原操作对所有副作用**幂等**时才成立；审计/记账若以"每次调用新增一条"实现，重试必然重复（实测两条记录）。
- 断言 d 把"异常可见性"当成了"业务事实"。分布式调用中失败的语义通常是**结果未知**而非"未发生"；attrs 这一层又恰好不提供提交状态标记，使得这个推断没有任何代码依据。

该策略的具体失败模式：

1. **F1 提交后审计失败被误判为未生效**（生成器 post-yield）：新值已在对象上，重试重复审计/记账（S3）。
2. **F2 提交前审计"写成功但响应失败"被误判为未生效**：字段旧值与审计已存在并存，重试重复（S2）。
3. **F3 管道顺序错误**：审计先于校验，审计落了被拒值（错序实测）。
4. **F4 多字段部分提交**：前一个字段/步骤已生效，后一个失败，整体重试重复前置副作用（S4）。
5. **F5 确定性拒绝被当瞬时故障重试**：非法金额每次都会被同一个校验拒绝，自动重试只是放大日志/告警，且可能掩盖真正的输入问题；重试循环还可能把 `ValueError` 这类业务拒绝与基础设施故障混在一起。
6. **F6 过宽的异常捕获**：`except Exception` 会把钩子中的编程错误（`AttributeError`、`TypeError` 来自错误实现）也当作可重试更新，重试无法修复代码缺陷。
7. **F7 并发覆盖**：同一订单对象被多个请求/线程共享时，钩子链执行期间没有锁，两次赋值的"转换-校验-写入"交错，最后写入者获胜；基于内存对象的"旧值"判断在并发下本身就不可靠，需要持久层版本号兜底。

**该策略唯一安全的窄契约**是同时满足：

- 订单赋值只挂**纯函数**钩子（`setters.convert` + `setters.validate`，或等价的无 I/O 自定义钩子），审计/记账不在 `on_setattr` 内；
- 一次业务命令对订单的状态修改在持久层用单个事务完成（多字段一起 UPDATE），审计与记账在同一事务或可靠 outbox 中；
- 重试携带稳定幂等键，外部系统按幂等键去重；
- 失败后以读回的真实状态/外部记录查询作为决策依据。

满足这些条件时，"赋值抛异常"确实可以解释为"**该字段的内存新值未写入**"，但这已经是第 7 节的推荐架构，而不是"统一解释 + 盲目重试"。

---

## 6. 接入建议：让调用方判断失败后的真实订单状态

目标：调用方在失败后能回答三个问题——**订单现在是什么状态？审计/记账到底有没有发生？我下一步该补什么动作？**——而不是面对一个异常二选一（重试 / 不记账）。

### 6.1 原则一：把 attrs 赋值钩子收缩为纯转换与纯校验

订单类的 `on_setattr` 只保留无 I/O、无外部副作用的环节。两种等价写法：

```python
from decimal import Decimal
import attr
from attr import setters

@attr.define                       # 本版本默认就是 pipe(convert, validate)
class Order:
    order_id: str
    amount: Decimal = attr.field(
        converter=lambda v: v if isinstance(v, Decimal) else Decimal(str(v)),
        validator=attr.validators.instance_of(Decimal),  # 或自定义正数校验
    )
    status: str = "created"
    version: int = 1
```

经典 `@attr.s` 则显式声明，语义相同：

```python
@attr.s
class Order:
    order_id = attr.ib()
    amount = attr.ib(
        converter=to_decimal,
        validator=positive_decimal,
        on_setattr=setters.pipe(setters.convert, setters.validate),
    )
    status = attr.ib(default="created")
```

这样一旦赋值抛异常，调用方可以依赖 attrs 的提交边界得出**强结论**：异常来自纯钩子阶段、提交点未执行，`order.amount` 仍是赋值前的值（slots/dict 均已实测）。审计事件不再由钩子直接写出；钩子至多可以把"归一化后的值/校验结果"暴露给服务层（它本来就是赋值成功后的 `order.amount`）。

> 若团队因既有设计暂时必须把审计留在钩子里：普通钩子只能放在 pipe **最末位**，审计调用必须携带 `command_id` 且自身幂等，并在文档中注明"此异常不保证审计未发生"；若使用生成器钩子做提交后审计，必须把 post-yield 异常归类为"状态已提交、外部结果未知"，走对账而不是重试状态迁移。长期仍应迁移到 6.2。

### 6.2 原则二：状态、审计、记账在同一个持久化边界内提交（事务 + Outbox）

attrs 赋值只负责内存规则；真正的"订单更新生效"应以数据库事务为准。推荐服务层结构：

```
命令(command_id, order_id, new_amount)
  │
  1. 仓储加载订单（带 version）
  2. order.apply_amount(new_amount)     # 内部一次/多次纯 attrs 赋值；失败 = 内存未变，直接返回拒绝
  3. 单个 DB 事务：
       UPDATE orders SET amount=:new, version=version+1
         WHERE order_id=:id AND version=:v;        # 乐观锁，影响行数 0 → 并发冲突，重读
       INSERT INTO audit_log(command_id, order_id, field, old, new, ...)
       INSERT INTO booking_entries(command_id, order_id, amount, ...)  -- 或写 outbox 表
  4. 事务提交后，由 outbox relay 把审计/记账事件投递到外部系统（带 command_id 幂等）
```

这样：

- 订单状态与审计/记账记录在**同一数据库事务**里一起提交或一起回滚，不存在"对象新值 + 审计丢失"或"审计已写 + 订单回滚"的本地不一致；
- 外部审计/记账系统的投递失败由 outbox 重放保证至少一次，消费端用 `command_id` 去重，重复投递不会重复记账；
- attrs 赋值异常发生在事务开始前（步骤 2），语义干净：订单未被修改、没有任何持久化动作。

### 6.3 原则三：用结构化结果对象替代"异常有无"

服务层不要把异常直接抛给业务编排层让它猜测，而是捕获**分类后的**异常并**读回真实状态**，返回显式结果。下面的模式已在随报告保留的验证脚本 `scratch_verify_boundary.py` 场景 S5 中跑通（运行：`PYTHONPATH=src python3 scratch_verify_boundary.py`；关键输出见第 7 节）：

```python
from dataclasses import dataclass
from typing import Literal

@dataclass
class UpdateResult:
    outcome: Literal["rejected", "committed", "unknown_external"]
    order_id: str
    observed_amount: str          # 失败后从对象/仓储读回的真实值
    expected_old_amount: str
    version: int | None
    audit_recorded: bool | None   # 按 command_id 查审计表：True/False/None(查询失败)
    booking_recorded: bool | None
    retry_safe: bool              # 综合判定：是否可以原样重试
    error_kind: str | None

def update_order(cmd: UpdateCommand) -> UpdateResult:
    order = repo.load(cmd.order_id)
    before = str(order.amount)
    try:
        order.amount = cmd.new_amount          # 纯钩子边界：抛错 => 单字段未写入
    except (ValueError, TypeError) as e:       # 确定性拒绝：不重试同一输入
        return UpdateResult(
            outcome="rejected", order_id=cmd.order_id,
            observed_amount=str(order.amount), expected_old_amount=before,
            version=order.version,
            audit_recorded=False, booking_recorded=False,
            retry_safe=False, error_kind=type(e).__name__,
        )

    try:
        with db.transaction():
            repo.save_with_version(order, cmd.version)   # 乐观锁
            audit.insert(command_id=cmd.command_id, ...)
            ledger.insert(command_id=cmd.command_id, ...)
    except TransientDbError:
        # 事务可能已提交也可能回滚：以读回 + 按 command_id 查询为准
        fresh = repo.load(cmd.order_id)
        audit_ok = audit.exists(cmd.command_id)
        book_ok = ledger.exists(cmd.command_id)
        return UpdateResult(
            outcome="unknown_external", order_id=cmd.order_id,
            observed_amount=str(fresh.amount),
            expected_old_amount=before, version=fresh.version,
            audit_recorded=audit_ok, booking_recorded=book_ok,
            retry_safe=not (audit_ok or book_ok),   # 已有外部记录则不盲目重发
            error_kind="TransientDbError",
        )

    return UpdateResult(outcome="committed", ..., observed_amount=str(order.amount),
                        audit_recorded=True, booking_recorded=True, retry_safe=False)
```

调用方（记账编排/重试器）只根据 `UpdateResult` 决策：

| 读回/查询确认的事实 | `outcome` | 调用方动作 |
|---|---|---|
| 纯钩子拒绝；对象值=旧值；审计/记账无记录 | `rejected` | **不重试同一载荷**；把校验错误返回给上游；若输入可修正，用**新命令**（新 command_id）提交 |
| 事务提交成功 | `committed` | 正常流程；记账若走 outbox，等待 relay 即可 |
| 赋值成功但持久化/外部结果未知；重拉订单为旧版本且查不到 command_id 记录 | `unknown_external` 且 `retry_safe=True` | 可用**同一 command_id** 重试（乐观锁 + 唯一约束兜底） |
| 结果未知，但按 command_id 查到审计/记账已存在 | `unknown_external` 且 `retry_safe=False` | **不重复记账**；走对账/查询确认，必要时补偿或冲正 |
| 异常来自生成器 post-yield 审计（若保留了该形式）且读回为新值 | 视为 `committed` + 外部待确认 | 按"更新已生效"处理，只补外部投递/对账，**不重新执行状态迁移** |
| 乐观锁版本冲突 | 重读最新订单后由调用方决定是否基于新状态发起新命令 | 不覆盖式重试 |

### 6.4 原则四：幂等键贯穿"重试原操作"

- 每个业务命令在入口生成稳定 `command_id`（或由上游请求 ID 派生），**同一次逻辑操作的所有自动重试复用同一个 ID**；用户修改了内容则是新命令、新 ID。
- 审计表、记账表对 `command_id`（必要时加步骤名）建唯一约束；外部记账接口支持幂等键。
- 这样即使第一次尝试在外部系统已生效而调用方收到异常（F2/F6 类超时歧义），重试也会被存储层去重，**"是否重复记账"由数据约束保证，而不是由异常有无推断**。这正是题面要求的"让调用方能判断失败后的真实订单状态"的落地方式：状态查询 + 幂等记录查询给出事实，异常只用于分类。

### 6.5 原则五：多字段修改收敛为聚合内方法 + 快照（仅用于进程内恢复）

把一个用例涉及的多个字段赋值收进 `Order` 的一个领域方法（如 `order.change(amount=..., status=...)`），使业务步骤与字段边界一一对应；持久化用一次带版本号的 UPDATE。若确需在进程内做失败回滚，可在操作前保存快照：

```python
import copy
snapshot = copy.deepcopy(attrs.asdict(order))   # 或 copy.copy + 手动深拷可变字段
try:
    order.change(...)
except Exception:
    for k, v in snapshot.items():
        object.__setattr__(order, k, v)         # 绕过钩子恢复内存旧值
    raise
```

但必须明确：**快照恢复只能回滚内存对象，回滚不了已经发出的审计/记账**，所以它是辅助手段，不能替代 6.2 的事务/outbox 与 6.4 的幂等。并发场景下内存快照也挡不住其他请求的修改，最终一致性由 `version` 乐观锁和持久层事务裁决。

### 6.6 重试策略本身的约束

- 只对**瞬时基础设施故障**（连接、超时、死锁、临时不可用）做有上限、带退避的重试；对钩子抛出的确定性 `ValueError`/`TypeError`/校验异常不重试同一输入。
- 捕获范围按异常类型分类（自定义 `OrderValidationError`、`ExternalAuditError` 等），不要 `except Exception: retry()` 一刀切；让钩子抛出的异常携带可分类的错误码。
- 重试前优先做一次状态读回（订单 + command_id 外部记录），把"未知结果"变成"已知事实"，再按 6.3 决策表行动。

---

## 7. 验证记录（本报告结论的可复现证据）

1. **上游测试（仓库源码）**：`PYTHONPATH=src python3 -m pytest tests/test_setattr.py --noconftest -k "generator or validator or pipe or frozen_attribute or change"` → **17 passed**；整文件 `--noconftest` → **32 passed, 1 xfailed**，另有 7 个 error 仅因系统 Python 环境缺少 `hypothesis`，导致 `tests/conftest.py` 无法加载、其中的 `slots` fixture 不可用（与赋值语义无关）。其中直接支撑本报告的用例：`test_validator`、`test_frozen_attribute`、`test_generator_pre_yield_exception`、`test_generator_post_yield_exception`、`test_generator_yields_multiple_times`、`test_pipe`。
2. **源码级场景验证**：随报告保留的 `scratch_verify_boundary.py` 用仓库源码（系统自带 attrs 23.2.0 不含生成器钩子，故必须 `PYTHONPATH=src` 指向本工作区 `src/`）构造订单 + 审计桩 + 记账桩，运行 `PYTHONPATH=src python3 scratch_verify_boundary.py` 即可复现；实测结果与第 2–4 节时序完全一致，关键输出摘录：

   - S1 普通 `pipe(convert, validate, audit)`，非法金额：`ValueError: amount must be positive, got -5`；`o1.amount == Decimal('100.00')`；审计记录 `[]`。
   - S2 普通审计钩子"先写后抛"：`ConnectionError`；`o2.amount == Decimal('100.00')`；审计表已有 `new='200'` 记录；**盲重试后审计表出现 2 条同 command_id 记录**。
   - S3 生成器 post-yield 审计失败：`ConnectionError`；`o3.amount == Decimal('200')`（新值已提交）；审计表已有记录；盲重试后 **2 条记录**。
   - S4 两步赋值：第二步抛 `ValueError: amount must be positive, got -1`；`o4.status == 'confirmed'`、`o4.amount == Decimal('100')`（混合状态）。
   - 错序 pipe `pipe(audit, validate)`：校验抛错时对象仍为 100，但审计 sink 已收到 `{'audit_for_new': -1}`。
   - `@attr.s(slots=True)` 下校验失败：`TypeError` 后金额保持 100，实例无 `__dict__`（槽位布局同样保证旧值保留）。
   - `@attr.define` 默认钩子：`C("100")` 构造后 `amount==100`，`c.amount="200"` 转为 200；`c.amount="bad"` 时转换抛 `ValueError`（`int()` 失败），金额保持 200；`__setattr__` 为 `DefOrder.__setattr__`（attrs 生成）。
   - 异常传播不包装：自定义钩子抛 `RuntimeError("raw")`，调用方收到同类型异常、`__cause__ is None`、无 attrs 提交标记。
   - 推荐模式（纯钩子 + 服务层幂等记账）：同一 `command_id` 首次调用返回 `committed` 且记账 1 条；同 ID 重试返回 `duplicate_booking_suppressed=True` 且记账仍为 1 条；非法 `-9` 返回 `rejected`、`observed_amount='250'`（上一已提交值）、`audit_written=False`、`booked=False`。

---

## 8. 关键代码位置索引

| 主题 | 位置 |
|---|---|
| 提交点常量 `_OBJ_SETATTR = object.__setattr__` | `src/attr/_make.py:39` |
| `@define` 默认赋值钩子 `pipe(convert, validate)` | `src/attr/_make.py:57`；`src/attr/_next_gen.py:399-401,430-431` |
| 生成的 `__setattr__`（普通/生成器两条提交路径） | `src/attr/_make.py:1194-1218`（提交点 `1205`、`1216`） |
| 无钩子字段直写分流 | `src/attr/_make.py:1196-1200` |
| 生成器多次 yield 报错与关闭 | `src/attr/_make.py:1206-1213` |
| 冻结类 `__setattr__` 无条件抛 `FrozenInstanceError` | `src/attr/_make.py:561-575` |
| 默认钩子在无 converter/validator 时降级为 None | `src/attr/_make.py:731-756` |
| 自定义 `__setattr__` 与 `on_setattr` 互斥 | `src/attr/_make.py:1188-1191` |
| list/tuple 自动包 pipe（字段级/类级） | `src/attr/_make.py:188-189`、`1475-1476` |
| `pipe` / `validate` / `convert` / `frozen` / `NO_OP` | `src/attr/setters.py:11-29,32-38,41-56,59-76,82` |
| 生成器钩子特性说明（26.2.0） | `src/attr/_make.py:161-163`；`changelog.d/1592.change.md`；`docs/examples.md:501-521` |
| 经典 `attr.s` 与 `define` 默认行为差异文档 | `docs/examples.md:470-472,494-496` |
| 异常后旧值保留 / 提交后异常新值保留的测试契约 | `tests/test_setattr.py:96-115,121-149,262-301,303-331` |
| frozen + on_setattr 建类期拒绝 | `tests/test_setattr.py:383-412` |

---

## 9. 最终建议（一句话版）

**不要把"赋值抛出异常"当作"订单更新未生效"的事实判断，更不要据此决定是否重复记账。** 在当前 attrs 钩子机制下，异常只在"普通纯钩子、提交点之前"这一窄范围内等价于单字段旧值保留；一旦审计进入钩子链（尤其使用本版本的生成器 post-yield 形式）或业务操作包含多次赋值与外部动作，异常与真实提交状态之间就没有可靠对应，且对象状态与审计无法一起回滚。正确做法是：**钩子只做转换校验；状态、审计、记账进入同一事务/Outbox；命令带稳定幂等键；失败后读回订单与外部记录，用结构化结果驱动重试与对账**——让调用方依据可观测的真实状态决策，而不是依据有没有报错。
