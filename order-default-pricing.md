# 订单请求的 attrs 默认定价：依赖实例默认值能否保证金额与最终数量一致

- 任务：`0248-attrs-1`（morning2011 批次，分支 `task/248`）
- 仓库快照：工作区 `/srv/fb2/morning2011/0248-attrs-1-9d1623ea`（**attrs 库本身**），HEAD `024bf0140284fa1c8134d3b0e2d950438c54ee4a`（2026-12-04，*Minor dev cleanups (#1676)*）
- 运行环境：Python 3.12.3 / Linux；探针 `order-pricing-analysis/probe_order_pricing.py` 以 `python3 -I` 运行，在脚本内把本仓库 `src/` 插到 `sys.path[0]`；探针启动打印的 `attr.__file__` 证实导入的是快照源码（`.../0248-attrs-1-9d1623ea/src/attr/__init__.py`），而非系统已装的 attrs 23.2.0（`/usr/lib/python3/dist-packages`）
- 验证方式：源码静态追踪（下文行号均对应当前工作区 `src/attr/_make.py`、`src/attr/_next_gen.py`、`src/attr/setters.py`、`docs/init.md`）＋ 8 组可复现探针（全部断言通过；完整输出见 `order-pricing-analysis/probe-output.txt`，朴素类与推荐请求类的生成 `__init__` 见 `order-pricing-analysis/generated-init.txt`）
- 日期：2026-12-07
- 建模说明：本工作区是 attrs 源码仓库，并不存在真实的"订单接口"代码。下文的订单模型是严格按题述四个要素重建的代表性实现——**用 attrs 构造订单请求对象；未显式指定价格时按数量×折扣（再乘定价依赖提供的基准价）计算金额；调用方显式指定的价格仍挂原校验规则；数量字段带类型转换；构造结束前的 `__attrs_post_init__` 执行业务修正**。所有关于"默认值在什么时点求值、validator 与 post_init 谁先谁后、失败时已发生什么"的结论，都是 attrs 快照的确定语义，并由探针实测佐证。

---

## 0. 结论速览（TL;DR）

1. **不能。** 在题述形态下（数量经 converter 转换、`__attrs_post_init__` 在构造末尾修改数量做业务修正、金额却由一个读取兄弟字段/依赖实例的默认 `Factory`  eager 算出），依赖实例的默认值**不足以**保证金额始终与"最终参与计算的数量"一致。默认金额在 attrs 初始化的**字段循环阶段**就被冻结，读到的是"已转换、未修正"的数量和"当时新建的默认依赖"；业务修正发生在**全部 validator 之后的 `__attrs_post_init__`**，晚于所有默认工厂，且默认值机制没有任何失效/重算通知。探针 S1 实测：数量 `"3.4"` 经转换为 `Decimal('3.4')`，默认金额按 3.4×10 算出 `34.00`；post_init 按"向上取整且不低于起订量 5"修正为 `Decimal('5')` 后，金额仍是 `34.00`，而按最终数量应为 `50.00`（`probe-output.txt` S1）。显式价格路径同样失配（S2a：`2.4`×`12.50` 冻结为 `30.00`，修正后数量 5 对应 `62.50`）。

2. **两个生效时点必须分开看：**
   - **自动计算（eager 默认金额）**：在生成 `__init__` 的字段循环中、处理 `amount` 字段的那一刻生效（本模型里 `_setattr('amount', __attr_factory_amount(self))` 位于生成代码第 12 行）。此时同名字段若声明在前，已经过 converter；但**所有 validator 尚未运行、`__attrs_post_init__` 尚未执行**。
   - **显式价格及其原校验**：调用方传参后在字段循环中完成赋值（含该字段自己的 converter）；原 validator 在**全部字段赋值完毕后的统一校验阶段**按声明顺序执行（生成代码第 13–15 行），**早于** post_init（第 16 行）。validator 是否执行与值来自调用方还是默认值无关——所以"加了自动算金额"不会绕过显式价格的原规则；S2b 实测非法单价 `-1.00` 在阶段 2 抛出 `ValueError`，而金额工厂此前已经执行过。

3. **构造失败对已发生计算的含义：** 构造抛异常意味着 `__init__` 没有返回实例、调用方的变量绑定不发生（S2b 中 `bad` 为 `UNBOUND`），API 层可据此返回 4xx；但 attrs **没有事务/回滚边界**——失败前已经执行的默认工厂、依赖构造、converter、金额计算以及其中的任何副作用（日志、指标、对外报价调用、预占库存/券、幂等记录）都不会撤销。纯内存的中间金额随被丢弃的对象回收；若异常前有代码把 `self` 发布到注册表/缓存/事件总线或被 validator、converter 闭包捕获，**半成品对象会逃逸**（S2c：post_init 先把 self 放入 `REGISTRY` 再抛错，注册表中留下 `amount=30.00, quantity=3` 的对象）。

4. **依赖该放默认值还是独立结算阶段，判据是"无 I/O、无外部可变状态、输入在该时点已定、结果在请求生命周期内不变"**：
   - **适合放进默认值/`Factory`**：币种、舍入模式、分位等常量；纯函数策略（舍入、折扣公式、数量归一化）；随代码发布的不可变标准价目表（仅作兜底，且允许显式覆盖）；每请求独占、无外部状态的工作对象（累加器）。注意**普通实例默认值（`book: PriceBook = PriceBook()`）是类级共享对象**，跨请求污染（S3 实测 `a.book is b.book == True`）；要每实例新鲜必须用 `Factory`，但 `Factory` 只解决"共享"，不解决"时点过早"。
   - **需要另一个明确结算阶段**：实时价目/库存/优惠券/风控/税务/汇率/支付等远程或共享依赖；按客户、合同、会话、时间解析的定价依赖；有副作用或需要幂等/重试/降级的操作；跨字段汇总与最终不变量校验。推荐结构是 **`OrderRequest`（输入 DTO＋类型转换＋输入级原校验＋只做确定性本地修正的 post_init）→ `settle_order(request, pricing)`（依赖显式注入、用最终数量算金额、校验不变量、产出 frozen `OrderQuote`）**（探针 S7 全链路验证：自动/显式两条路径金额分别为 `50.00`/`62.50`，换合同价目表同一请求得 `40.00`，定价依赖超时时请求仍有效、换备用依赖重试得 `100.00`，Quote 不可变）。

---

## 1. 分析对象：题述订单模型与探针

### 1.1 代表性实现（即被批判的"朴素写法"）

探针中的 `NaiveOrderRequest` 把题述所有要素压进一个 attrs 类：

```python
CENT = Decimal("0.01")

def to_decimal(v):                       # 数量的类型转换：str/int/Decimal -> Decimal
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v).strip())

def correct_quantity(q):                 # 构造结束前的业务修正：按件向上取整，且 >= 5
    q = Decimal(q).to_integral_value(rounding=ROUND_CEILING)
    return Decimal("5") if q < Decimal("5") else q

def validate_unit_price(inst, attribute, value):   # 调用方显式价格的“原校验规则”
    if value is None:                                # None = 未指定 -> 自动计算
        return
    if not isinstance(value, Decimal):
        raise TypeError(...)
    if value <= 0: raise ValueError(f"{attribute.name} 必须为正数，收到 {value}")
    if value.as_tuple().exponent < -2:
        raise ValueError(f"{attribute.name} 最多保留两位小数，收到 {value}")
    if value > Decimal("100000"): raise ValueError(...)

@define
class DefaultPriceBook:                  # “依赖实例的默认值”：纯本地标准价目表
    list_price: Decimal = Decimal("10.00")

@define
class NaiveOrderRequest:
    product_id: str
    quantity: Decimal = field(converter=to_decimal)          # 数量经过类型转换
    discount: Decimal = field(default=Decimal("0"), converter=to_decimal,
                              validator=validate_discount)
    price_book: DefaultPriceBook = field(default=Factory(_default_price_book))  # 依赖默认实例
    unit_price: Decimal | None = field(default=None, validator=validate_unit_price)  # 显式价格
    amount: Decimal = field(init=False,
                            default=Factory(_naive_amount, takes_self=True))       # 自动金额

    def __attrs_post_init__(self):      # 构造结束前的业务修正
        self.quantity = correct_quantity(self.quantity)
        # 注意：这里没有重算 self.amount
```

其中自动金额工厂的公式为 `amount = quantity × (unit_price if 显式 else price_book.list_price) × (1 − discount)`，两位小数四舍五入。这个写法非常"自然"：金额确实依赖数量，于是用 `Factory(takes_self=True)` 从半成品实例上读兄弟字段——而它恰好踩中 attrs 初始化时序的全部边界。

### 1.2 探针矩阵

| 探针 | 验证命题 | 关键断言/输出 |
|---|---|---|
| S1 | eager 默认金额 vs post_init 数量修正 | `amount=34.00`，最终数量 5 应得 `50.00`，断言复现失配 |
| S2 | 显式价格路径、校验失败的副作用、半成品逃逸 | 2a `30.00 vs 62.50`；2b `ValueError`、`bad UNBOUND`、计算日志已留痕、post_init 轨迹 0 条；2c 注册表逃逸对象 |
| S3 | 普通实例默认值共享 vs `Factory` 每实例新建 | 普通默认 `is True`（跨实例污染）；`Factory` `is False` |
| S4 | `takes_self` 工厂的可见性受声明顺序约束 | `amount` 声明在 `quantity` 前 → `AttributeError` |
| S5 | 模式 A：post_init 末尾重算可闭环 | 自动 `50.00`、显式 `62.50`，一致性 validator 通过 |
| S6 | `@define` 与 `@attr.s` 下 post_init 赋值的钩子差异 | 调用计数 `{conv:2,val:2,amt:2}` vs `{1,1,1}` |
| S7 | 模式 B：显式结算阶段＋依赖注入＋失败隔离 | 四条结算结果与重试、frozen 均符合预期 |
| S8 | 导出两个类的生成 `__init__` 源码 | `generated-init.txt` |

复现：

```bash
cd /srv/fb2/morning2011/0248-attrs-1-9d1623ea/order-pricing-analysis
python3 -I probe_order_pricing.py        # 末尾应打印“全部探针断言通过。”
```

---

## 2. attrs 构造时序的源码级事实

### 2.1 生成的 `__init__` 就是时序的权威表达

attrs 在类创建时把字段循环编译成一个普通 `__init__` 函数（`_make.py:2187-2448` 的 `_attrs_to_init_script`）。S8 用 `inspect.getsource` 导出的朴素类初始化器（`generated-init.txt:2-16`）为：

```python
def __init__(self, product_id, quantity,
             discount=attr_dict['discount'].default,
             price_book=NOTHING,
             unit_price=attr_dict['unit_price'].default):
    _setattr = _cached_setattr_get(self)          # = object.__setattr__.__get__(self)
    _setattr('product_id', product_id)
    _setattr('quantity', __attr_converter_quantity(quantity))      # 数量类型转换在此
    _setattr('discount', __attr_converter_discount(discount))
    if price_book is not NOTHING:                  # Factory 字段：调用方未传才造默认
        _setattr('price_book', price_book)
    else:
        _setattr('price_book', __attr_factory_price_book())
    _setattr('unit_price', unit_price)             # 显式价格赋值（无 converter）
    _setattr('amount', __attr_factory_amount(self))# ← 自动金额在此冻结（takes_self 传 self）
    if _config._run_validators is True:            # ← 阶段2：所有 validator 统一执行
        __attr_validator_discount(self, __attr_discount, self.discount)
        __attr_validator_unit_price(self, __attr_unit_price, self.unit_price)
    self.__attrs_post_init__()                     # ← 阶段3：业务修正在此
```

这与官方文档 `docs/init.md:509-524` 的 "Order of Execution" 完全一致：

1. `__attrs_pre_init__`（若有）；
2. 对每个属性**按声明顺序**：先 default factory，再 converter；
3. **所有** validators；
4. `__attrs_post_init__`（若有）。

文档同时点明（`docs/init.md:416-417`）：`__attrs_post_init__` 在 attrs 完成实例初始化之后运行，**正是用于"从其他属性派生某个属性，或对整个实例做校验"**。题述的"构造结束前执行业务修正"在 attrs 语义里就是这个最后钩子——它在结构上晚于一切默认工厂和一切字段校验。

### 2.2 五个阶段与关键机制

| 阶段 | 位置（本快照） | 发生什么 | 对本订单场景的意义 |
|---|---|---|---|
| 0. pre-init | `_make.py:2207` | 调用 `__attrs_pre_init__` | 本模型未用 |
| 1a. 字段循环 | `_make.py:2232` 起 `for a in attrs` | 按声明顺序处理每个字段 | **金额默认值的求值窗口** |
| 1b. 普通默认值 | `_make.py:2296-2314` | 参数默认写成 `arg=attr_dict[name].default`，函数体无条件赋值（有 converter 则内联转换） | 普通实例默认值就是类定义时那个对象本身，所有调用共享（§3.3） |
| 1c. Factory | `_make.py:2316-2359` | 签名默认 `NOTHING`；函数体 `if arg is not NOTHING: <用实参> else: <factory(maybe_self)>` | `Factory` 每次构造调用；`takes_self=True` 时传入**半初始化 self**（`_make.py:2245`；`Factory` 文档 `_make.py:3092-3098`） |
| 1d. converter/赋值 | `_make.py:2304-2312`、`2367-2375`；`_setattr` 在 `_make.py:2099-2113` | converter 在生成脚本里内联调用；初始化赋值用缓存的 `object.__setattr__`，**旁路类级 `__setattr__`/`on_setattr` 钩子** | 数量转换在金额工厂之前（因 `quantity` 声明在前）；但初始化期 `on_setattr` 管道不参与 |
| 2. 全量校验 | `_make.py:2386-2394` | `if _config._run_validators is True:` 后按字段顺序逐个 `validator(self, attr, self.name)` | 显式价格原规则在此生效；此时看到的是**转换后、修正前**的值 |
| 3. post-init | `_make.py:2396-2397` | `self.__attrs_post_init__()` | 业务修正改写 `quantity`/`discount`/依赖；**此后没有任何自动重算** |
| 4. 收尾 | `_make.py:2399-2412` | `cache_hash` 哈希缓存置 None 等 | 注释明确：post_init 中访问 hash 会崩，故缓存在 post_init 之后才初始化 |

两个容易被忽视、但直接影响结论的机制：

**(a) `@define` 给可变类挂了默认的 `on_setattr=pipe(convert, validate)`。** `_next_gen.py:400-401`：`if frozen is False and on_setattr is None: on_setattr = _DEFAULT_ON_SETATTR`（`_DEFAULT_ON_SETATTR` 即 `setters.pipe(setters.convert, setters.validate)`，`_make.py:57`）。因此在 `__attrs_post_init__` 里写 `self.quantity = corrected` 时，赋值会走类自己的 `__setattr__`（生成于 `_make.py:1194-1218`），管道依次执行该字段的 converter 与 validator（`setters.py:11-29, 41-76`）。而老式 `@attr.s` 的 `on_setattr` 默认 `None`，post_init 里的赋值就是普通属性赋值，**不会**重跑转换/校验。S6 用计数探针把差异钉死：

```
[define] 调用计数: {'q_conv': 2, 'q_val': 2, 'amt_val': 2}   # init 内联1次 + post_init 赋值钩子1次
[attr.s] 调用计数: {'q_conv': 1, 'q_val': 1, 'amt_val': 1}   # 只有 init 内联 + 阶段2 各一次
```

注意即便在 `@define` 下，**生成 `__init__` 内部的字段赋值仍刻意旁路这个钩子**（用 `_cached_setattr_get(self)` 即 `object.__setattr__`），所以初始化阶段每个 converter 只内联跑一次、validator 由阶段 2 统一跑一次；钩子只作用于 post_init 及构造之后的赋值。

**(b) validator 对默认值一视同仁。** 阶段 2 遍历的是"所有带 validator 的字段"，不区分值来自调用方还是默认工厂/默认值（`_make.py:2233-2234` 收集、`2389-2392` 调用）。独立的 `attr.validate(inst)`（`_make.py:2004-2019`）也是同一套语义，可在结算后手动再跑。

---

## 3. 核心问题：依赖实例的默认值能否保证金额与最终数量一致？

### 3.1 一致性条件与失配窗口

记：

- `Q0` = 字段循环中 `quantity` 经 converter 后的取值（探针中 `"3.4"` → `Decimal('3.4')`）；
- `Q*` = `__attrs_post_init__` 业务修正后、真正参与业务的最终数量（`3.4` → 向上取整再触底起订量 → `Decimal('5')`）；
- `D0` = 金额默认工厂执行时拿到的定价依赖实例及其状态（默认 `DefaultPriceBook(list_price=10.00)`）；
- `A0` = 默认金额工厂在阶段 1 冻结的结果：`f(Q0, D0, discount)` = `34.00`；
- `A*` = 与最终状态一致的金额：`f(Q*, D*, discount*)` = `50.00`。

默认值机制对 `A0` 只做**一次性求值并存储**，之后 `Q`、`discount`、依赖 `D` 的任何变化都不会通知 `amount` 字段（attrs 字段之间没有响应式依赖、没有失效回调）。因此"金额始终与最终数量一致"成立当且仅当额外满足：

```
Q* = Q0  且  D* = D0  且 discount 未被修正   （或修正对公式结果恒等）
```

题述明确存在"数量类型转换 ＋ 构造末业务修正"，即 `Q*` 按设计就可能≠`Q0`；于是该条件不成立，**默认值在一般情况下不能提供一致性保证**。这不是某个写法的 bug，而是初始化时序的结构性结果：派生值的求值点（阶段 1）严格早于它所依赖的最终状态的确定点（阶段 3）。

时间轴：

```
调用 OrderRequest(quantity="3.4", ...)
  │
  ├─ 阶段1  quantity converter: "3.4" -> Decimal('3.4')          Q0 确定
  │         price_book = Factory() -> DefaultPriceBook(10.00)     D0 确定
  │         amount = Factory(takes_self): 读 Q0,D0 -> 34.00     A0 冻结 ← 自动计算生效点
  │
  ├─ 阶段2  discount / unit_price 原 validator 执行（显式价在此被约束）
  │
  └─ 阶段3  post_init: quantity = correct(3.4) = 5             Q* 确定
            （amount 无人重算；若 @define，quantity 赋值会重跑其 converter/validator）
  │
  ▼
构造返回：req.quantity == 5（最终数量） 但 req.amount == 34.00（来自 Q0）  ✗ 失配
```

### 3.2 实测失配（S1/S2a）

S1 自动价路径（`probe-output.txt:6-21`）：

```
[post_init] 数量修正 3.4 -> 5
[金额计算] Factory(takes_self=True) 执行：quantity=3.4(Decimal), discount=0, 取价=默认价目表(10.00)
最终对象: NaiveOrderRequest(..., quantity=Decimal('5'), ..., amount=Decimal('34.00'))
存储的 amount            = 34.00
按最终 quantity=5 重算应为 = 50.00
一致？ False  ->  STALE 失配（默认值不能保证一致性）
```

S2a 证明**显式价格也救不了这个时序问题**——原校验规则管的是价格本身，不管"金额在数量修正后是否重算"：

```
[金额计算] ... quantity=2.4 ... 取价=显式单价(12.50)
[post_init] 数量修正 2.4 -> 5
存储 amount=30.00；最终数量=5 下应为 62.50；一致？False
```

反之，把计算挪到修正之后（S5）或挪到构造后的结算阶段（S7），同一组输入立即闭环：

| 路径 | 输入 | 计算时点 | 最终 quantity | amount | 与重算一致 |
|---|---|---|---|---|---|
| S1 朴素默认工厂（自动价） | `q="3.4"` | 阶段 1 | 5 | `34.00` | ✗（应 50.00） |
| S2a 朴素默认工厂（显式价） | `q="2.4", price=12.50` | 阶段 1 | 5 | `30.00` | ✗（应 62.50） |
| S5 post_init 末尾重算（自动/显式） | 同上两组 | 阶段 3 末尾 | 5 | `50.00` / `62.50` | ✓ |
| S7 独立 settle（自动/显式/换依赖） | 同上 | 构造后 | 5 | `50.00` / `62.50` / `40.00` | ✓ |

### 3.3 "依赖实例的默认值"的三种具体形态逐一判定

题面特别问"**依赖实例的默认值**"，这在 attrs 里有三种不同写法，风险各不相同：

| # | 写法 | 每实例是否独立 | 能否保证金额↔最终数量一致 | 实证 |
|---|---|---|---|---|
| A | 金额自身是 `Factory(takes_self=True)`，直接读 `self.quantity`/依赖 | 金额每实例算 | **否**：求值于阶段 1，早于 post_init 修正；且可见的是部分初始化 self（见 D） | S1/S2 |
| B | 依赖字段给**普通实例默认值**：`price_book: PriceBook = PriceBook()` | **否——所有实例共享同一个默认对象**（它在类定义时求值，成为 `__init__` 签名默认 `attr_dict[name].default`） | 否，且有跨请求污染：一处修正/缓存写入，所有后续订单可见 | S3：`a.book is b.book -> True`；`a.book.list_price=99` 后 `b.book.list_price == 99` |
| C | 依赖字段给 `Factory(PriceBook)` | 是，每次构造新建 | **仍否**：新鲜只解决共享；依赖仍是阶段 1 产物。若最终定价依赖要按客户/合同/会话/修正结果选择或在 post_init 中替换，金额用的是 `D0` 而非 `D*`；金额同样已冻结 | S3：`c.book is d.book -> False`；失配时序同 S1 |
| D | 金额做成 `@property` 实时派生（不存字段） | — | **是（对纯公式）**：每次访问都读最终字段；但它不是 attrs 字段，不进生成 init/`fields()`/常规校验与序列化，依赖必须在对象上始终可达 | 未纳入探针主矩阵 |
| E | 修正逻辑放进 quantity 的 **converter**（转换即归一化），post_init 不再改数量 | — | **是（仅对该形态）**：converter 在阶段 1 内联执行且 `quantity` 声明在 `amount` 之前，工厂读到的就是最终数量。但题述修正明确在"构造结束前"（post_init），不属于此形态 | 由生成代码顺序 `generated-init.txt:5,12` 佐证 |
| F | post_init 末尾重算（模式 A）或独立结算阶段（模式 B） | — | **是**：计算时点晚于全部修正 | S5/S7 |

另有一个顺序耦合陷阱（S4）：`Factory(takes_self=True)` 收到的是**半初始化实例**，只能读到在该字段之前已赋值的槽位/属性（`Factory` 文档原文即 "Pass the partially initialized instance"，`_make.py:3096-3098`）。把 `amount` 声明在 `quantity` 之前时，`@define` 的 slotted 类访问未赋值槽位直接抛错：

```
amount 声明在 quantity 之前 -> 构造直接失败:
AttributeError: 'AmountFirst' object has no attribute 'quantity'
```

也就是说，即便不考虑 post_init，eager 派生默认值还要求你把字段顺序排成"被依赖者在前"，且这种隐式顺序依赖没有任何类型或声明层面的保障；继承场景下字段顺序还会混入基类字段，更脆弱。

**小结：依赖实例的默认值（无论普通实例还是 Factory）只决定"用哪个依赖对象、何时构造它"，完全不构成"金额随最终数量更新"的保证。** 一致性只能由"计算时点晚于状态定稿"或"实时派生"来保证，而不能由默认值本身保证。

---

## 4. 自动计算与显式价格各自在什么时点生效

### 4.1 时点对照表

| 行为 | 生效时点（本快照） | 当时可见的状态 | 失败表现 |
|---|---|---|---|
| 数量类型转换 | 阶段 1，处理 `quantity` 字段时内联调用 converter（`generated-init.txt:5`） | 原始入参；converter 可返回任意值（文档要求 converter 自行处理非法值，`docs/init.md:524`） | converter 抛异常 → 构造中断，后续字段/校验/post_init 均不执行 |
| 默认依赖实例构造 | 阶段 1，处理 `price_book` 且调用方未传时调用其 Factory（`generated-init.txt:7-10`） | 无（无 `takes_self` 时不接收 self） | Factory 抛异常 → 构造中断 |
| **自动金额（eager 默认工厂）** | 阶段 1，处理 `amount`（`init=False` 的 Factory 无条件调用；`init=True` 的 Factory 在未传参时调用）（`generated-init.txt:12`） | 仅声明顺序在前且已赋值的字段：本模型中是**转换后、修正前**的 `quantity=Q0`、`discount`、`D0` | 工厂抛异常 → 构造中断；若工厂有副作用，已发生 |
| **显式价格赋值** | 阶段 1，处理 `unit_price` 且调用方传参时（`generated-init.txt:11`） | 入参原值（本字段若有 converter 则先转换） | converter 失败 → 构造中断 |
| **显式价格原校验规则** | 阶段 2，全部字段赋值后按字段顺序执行（`generated-init.txt:13-15`；`_make.py:2386-2394`） | 所有字段的转换后值，但**post_init 修正尚未发生** | validator 抛 `ValueError`/`TypeError` 等 → 构造失败，post_init 不执行（S2b 实测 TRACE=0） |
| 折扣等其他字段校验 | 同阶段 2，按声明顺序（本模型 discount 在 unit_price 前） | 同上 | 同上 |
| **业务修正** | 阶段 3，`__attrs_post_init__`（`generated-init.txt:16`） | 全部字段与校验已完成；可任意改写 | 修正函数抛错 → 构造失败，但主体已在内存中建成（S2c） |
| `@define` 下修正赋值的钩子 | 阶段 3 内每次 `self.x = ...` | 赋值管道对**该字段**重跑 converter＋validator（S6 计数 2/2/2） | 重跑的校验失败会从 post_init 抛出 |
| 推荐的自动金额（模式 A） | 阶段 3 末尾，修正全部完成后 | `Q*`、最终 discount、当前依赖 | 重算/一致性断言失败 → 构造失败（对象不返回） |
| 推荐的自动金额（模式 B） | 构造返回之后的 `settle_order(request, pricing)` | `Q*` 与显式注入的 `D*`；Request 已成功且不可变输入 | 依赖/结算失败 → Request 仍在，可换依赖重试（S7） |

### 4.2 显式价格的原规则为什么仍然被约束（以及边界）

题述要求"调用方明确指定的价格仍由原校验规则约束"。在 attrs 机制下这一点由两件事保证，与自动计算如何实现无关：

1. **validator 挂在 `unit_price` 字段上，阶段 2 无条件执行。** 自动金额只是另一个字段的默认工厂，既不会替换 `unit_price` 的 validator，也不会关闭校验（除非全局 `attr.set_run_validators(False)`，`_make.py:2013` 与生成代码的 `_config._run_validators` 闸门；正常接口不会这么做）。S2b 中 `-1.00` 正是在阶段 2 被原规则拒绝：

   ```
   构造抛出 ValueError: unit_price 必须为正数，收到 -1.00
   ...
   [金额计算] ... 取价=显式单价(-1.00)     # 计算先发生
   [原价格校验] unit_price=Decimal('-1.00') 进入校验
   post_init 轨迹条数 = 0
   ```

   S7 的推荐 `OrderRequest`（根本没有 amount 字段）同样在构造期拒绝 `Decimal("0.011")`（超过两位小数）。

2. **"未指定"需要一个无歧义的缺省信号。** 本模型用 `unit_price: Decimal | None = field(default=None, validator=...)`，validator 开头 `if value is None: return`。要注意 `default=None` 时调用方显式传 `None` 与省略不可区分——在"`None` 即走自动价"的语义下这正是期望行为；若业务上必须区分"没传"和"显式传 null"，应使用 attrs 的 `NOTHING` 哨兵（`_make.py:60-80`，生成签名里 `price_book=NOTHING` 那种）或在 API 层用独立的"价格来源"枚举。另外，**带 validator 的默认字段也会在每次构造时对默认值跑校验**，所以默认值本身必须合法（例如折扣默认 `Decimal("0")` 能通过 `[0,1]` 规则）。

需要清醒看到的边界：阶段 2 的校验发生在 post_init 修正**之前**。如果"原校验规则"只是价格自身的规则（正数、精度、上限——如题述"价格仍由原校验规则约束"的通常含义），它在显式路径上时点正确、效力完整；但如果原规则里包含**跨字段断言**（例如"单价 × 数量 ≤ 某额度"、"显式价不得高于按最终数量适用的阶梯价"），它看到的是修正前的 `Q0`，可能误判或漏判。这类与最终数量/最终依赖相关的不变量应当放到结算阶段（模式 B）或 post_init 末尾重算后用 `attr.validate(self)`/显式一致性函数再验一次。

### 4.3 一个常见变体的坑：在 post_init 里"给价格字段补默认价"

有人会把自动计算写成：

```python
def __attrs_post_init__(self):
    self.quantity = correct_quantity(self.quantity)
    if self.unit_price is None:
        self.unit_price = self.price_book.list_price   # 把“自动价”写回价格字段
    self.amount = ...
```

在 `@define` 下，这次赋值会触发 `unit_price` 的 `on_setattr=pipe(convert, validate)`（S6 已证 post_init 赋值重跑钩子），于是**系统自动填入的目录价也会被"调用方显式价格的原规则"检验一遍**。多数情况下（正数、两位小数）恰好通过，但这把两条语义不同的路径（caller-specified vs system-derived）混进了同一个字段和同一套规则；若原规则含有只应约束调用方输入的条款（例如"不得低于某审批底价且需要审批单号"），自动价会被误伤。在 `@attr.s`（`on_setattr=None`）下则相反：赋值不触发任何重校验，自动价是否合规无人检查。**这正是建议把"有效价格来源"放在结算产物里（`OrderQuote.unit_price_effective` + `price_source: explicit|catalog`，S7）而不是回写请求字段的原因。**

---

## 5. 构造失败对"已发生计算"意味着什么

### 5.1 失败边界与调用方可见性

`SomeOrderRequest(...)` 是一次普通函数调用；生成 `__init__` 中任何一步抛异常，调用栈展开，**没有实例返回**，赋值语句 `req = SomeOrderRequest(...)` 不会完成绑定。S2b 用 `failed_binding` 探针确认局部变量保持 `UNBOUND`。在 Web 接口里，这通常被异常处理层翻译成 400/422，请求不会进入后续下单流程。

但"对象没了"不等于"计算没发生过"。attrs 的初始化不是事务：它不会回滚已经执行的工厂、converter、validator，也不会回滚这些调用内部产生的外部效果。S2b 在捕获 `ValueError` 后打印的留痕证明，价格校验失败时：

- `_default_price_book()` 已执行（`DEP_LOG` 1 条）——默认依赖实例已构造；
- `_naive_amount(self)` 已执行（`CALC_LOG` 1 条）——金额已用 `Q0` 算过；
- 原价格 validator 已进入并抛错；
- post_init 完全没跑（`TRACE` 0 条）。

若把金额工厂换成真实的"调用定价服务取报价"或"生成幂等键/预占库存"，这些副作用在构造失败后依然存在，可能造成：报价记录/指标脏数据、幂等键被消耗、库存或优惠券被预占但没有订单。**因此默认工厂里只应放无副作用的纯构造；任何 I/O 型计算都应后移到显式结算阶段**，在那里可以围绕失败做重试、降级、补偿和幂等设计。

### 5.2 三种失败位置的语义差异

| 失败位置 | 构造进行到哪 | post_init 修正 | 已发生的计算 | 调用方拿到对象？ |
|---|---|---|---|---|
| 阶段 1：某字段 converter / Factory 抛错（S4 的 AttributeError 属此类） | 该字段及之前 | 否 | 声明序在前者的转换与默认计算；eager amount 若在失败字段之后则未执行 | 否 |
| 阶段 2：validator 抛错（S2b 非法价格） | 全部字段已赋值 | **否** | 所有默认工厂（含 eager amount）与全部 converter 都已执行 | 否（正常路径） |
| 阶段 3：`__attrs_post_init__` 抛错（S2c） | 构造主体完成 | **部分执行**——异常语句之前的修正（如数量已改写）已落在 `self` 上 | 全部 eager 计算＋已完成的修正步骤 | 否（正常路径），但见逃逸 |

### 5.3 半成品对象逃逸

"构造失败后外部完全看不到实例"只在没有人接触过 `self` 时成立。以下路径都可能让半成品逃逸（S2c 实测了第一种）：

- **post_init 主动发布**：把 `self` 放进类级注册表、缓存、事件总线、消息队列或监控上下文，然后后续修正抛错。S2c 中 `EscapingOrder.__attrs_post_init__` 先 `REGISTRY.append(self)` 再 `raise RuntimeError`，异常被捕获后 `REGISTRY[0]` 仍可读取：`EscapingOrder(product_id='SKU-9', quantity=Decimal('3'), amount=Decimal('30.00'))`。
- **validator/converter 闭包捕获**：validator 签名是 `(inst, attribute, value)`，可以把 `inst` 存入外部容器；converter 虽只收值，但闭包同样可能间接持有。
- **`on_setattr` 钩子、`__attrs_pre_init__`、自定义 `__init__` 中的 `self.__attrs_init__(...)`** 等扩展点。
- 多线程/异步场景下工厂或钩子把 `self` 交出去后，另一线程可能在构造未完成时观察到不一致状态。

逃逸出去的对象恰恰可能带着"用旧数量算出的金额"这类内部不一致（在朴素设计里它本来就不一致，只是成功路径上才被发现）。这进一步支持把派生金额移出构造期：构造期对象应只含输入，保证即使被逃逸也不携带易腐的派生结论。

### 5.4 与"结算阶段失败"的边界对比（S7）

模式 B 把失败分成两个清晰的边界：

- **`OrderRequest(...)` 构造失败**：输入不合法（类型转换失败、显式价格违反原规则、折扣越界、数量非正）——没有请求对象，接口返回 4xx，不触发任何定价依赖。
- **`settle_order(req, pricing)` 失败**：请求已成功构造且有效（S7 中 `FlakyPriceBook` 超时后 `retry_req` 仍完整可用：`OrderRequest(product_id='SKU-X', quantity=Decimal('10'), ...)`），失败来自依赖解析或结算不变量；调用方可以换备用价目表重试（探针中 backup 表结算得 `100.00`）、走降级价、或把请求放入待处理队列。结算产出是 frozen `OrderQuote`（赋值 `q1.amount=...` 抛 `FrozenInstanceError`），一旦产出即可安全传递。

---

## 6. 哪些业务依赖适合放进默认值，哪些需要独立结算阶段

### 6.1 分类判据

一个业务依赖能否成为 attrs 字段的默认值（普通值或 `Factory`），依次问四个问题：

1. **是否纯本地、无 I/O？** 涉及网络、数据库、缓存、消息、远程服务的，否。
2. **是否无外部可变状态、且不产生副作用？** 会读写共享状态、预占资源、发消息、写审计的，否。
3. **它的有效取值在字段默认值求值时点（阶段 1）是否已经确定？** 若要按客户等级、合同、会话、时间、修正结果或另一个依赖的返回才能选择，否。
4. **它参与的派生值是否需要晚于 post_init 修正才能定稿？** 若是，依赖本身可以是默认策略，但**金额计算**必须后移。

### 6.2 分类表

| 业务依赖/要素 | 例子 | 适合默认值？ | 推荐归属 |
|---|---|---|---|
| 不可变常量与配置 | 币种 `CNY`、金额分位 `0.01`、`ROUND_HALF_UP`、默认折扣 `0`、税率常量 | ✅ 普通默认值即可（不可变，共享无害） | 字段默认值/模块常量 |
| 纯函数策略 | 数量取整/包装归整、折扣公式、金额分摊、舍入规则 | ✅ 适合 `Factory` 或直接以函数对象/无状态策略实例作默认；可被显式参数覆盖 | 字段默认值或结算时注入 |
| 随代码发布的静态规则表 | 标准价目表、默认运费表、内置阶梯折扣 | ✅ 可作 `Factory` 默认兜底（每请求新实例、无状态）；但要允许组合根显式注入业务价目表 | 默认值＋结算参数覆盖 |
| 每请求独占的工作对象 | 明细累加器、计算上下文、本次请求的优惠券收集器 | ✅ 必须 `Factory`（普通实例默认会共享，S3） | 字段 `Factory` |
| 类型转换/归一化器 | `to_decimal`、字符串去空白、枚举解析 | ✅ 作为 `converter=` | 字段 converter |
| 确定性本地业务修正 | 起订量触底、按包装/件向上取整、数量整数化 | ⚠️ 可留在 `__attrs_post_init__`（attrs 设计用途之一，`docs/init.md:416`），但只改输入字段；**修正后必须重算派生金额或交给结算** | post_init 规范化步骤 |
| 定价/价目服务 | 按商品+客户+合同取价的远程 PriceService | ❌ 有 I/O、结果随环境变化、可能失败 | `settle(req, pricing)` 参数注入（端口/适配器） |
| 库存/可售校验 | 库存查询、锁库存 | ❌ I/O＋副作用（预占） | 结算/下单阶段，带幂等与补偿 |
| 优惠券/促销/风控 | 券核销、满减计算、反欺诈 | ❌ 共享状态＋副作用＋可能拒绝 | 结算阶段（促销解析）或独立营销服务 |
| 税务/汇率/支付 | 含税计算、汇率转换、支付通道 | ❌ 外部依赖、时效敏感、失败需重试 | 结算/支付阶段 |
| 跨字段汇总与最终不变量 | `amount == qty_final × price_effective × (1−discount)`、税额合计、分摊平衡 | ❌ 其输入在 post_init 后才定稿 | 结算函数内校验，产出 frozen Quote/Order |
| 需要重试/降级/缓存/审计的编排 | 多依赖串联、报价快照落库 | ❌ 超出构造职责 | 明确的应用服务/结算用例 |

一句话：**默认值适合"确定性的纯策略与不可变兜底"；凡是"解析"（resolve）和"结算"（settle）性质的依赖——需要从外部世界或修正后的上下文取得结果、可能失败、可能有副作用——都应属于构造之后的明确阶段。** attrs 官方文档对"依赖其他属性的属性"给出的第三个、也是更推荐的方案，正是类方法工厂/Builder（`docs/init.md:407`："usually best to use a `classmethod` factory or to apply the builder pattern"；`docs/init.md:558-568` 的 `APIClient.from_token` 示例），与本文结论同向。

### 6.3 推荐目标结构（模式 B，探针 S7 的定稿形态）

```python
from decimal import Decimal, ROUND_HALF_UP
from attrs import define, field, Factory, frozen

CENT = Decimal("0.01")
def money(x): return Decimal(x).quantize(CENT, rounding=ROUND_HALF_UP)
def to_decimal(v): return v if isinstance(v, Decimal) else Decimal(str(v).strip())
def correct_quantity(q):                       # 确定性本地修正，只规范化输入
    q = Decimal(q).to_integral_value(rounding=ROUND_CEILING)
    return max(q, Decimal("5"))

def validate_unit_price(inst, attr, value):    # 原有价格校验规则，原样保留
    if value is None: return                  # None = 调用方未指定价格
    if not isinstance(value, Decimal): raise TypeError(...)
    if value <= 0: raise ValueError(...)
    if value.as_tuple().exponent < -2: raise ValueError(...)
    if value > Decimal("100000"): raise ValueError(...)

def validate_discount(inst, attr, value):     # 折扣范围的输入级规则
    if not (Decimal("0") <= value <= Decimal("1")):
        raise ValueError(f"discount 必须在 [0, 1]，收到 {value}")

@define
class OrderRequest:                            # 构造期：输入 + 转换 + 输入级校验 + 本地修正
    product_id: str
    quantity: Decimal = field(converter=to_decimal)
    discount: Decimal = field(default=Decimal("0"), converter=to_decimal,
                             validator=validate_discount)
    unit_price: Decimal | None = field(default=None, validator=validate_unit_price)

    def __attrs_post_init__(self):
        self.quantity = correct_quantity(self.quantity)

@frozen
class OrderQuote:                             # 结算产物：不可变、可安全传递/落库
    product_id: str
    quantity_final: Decimal
    discount: Decimal
    unit_price_effective: Decimal
    amount: Decimal
    price_source: str                         # "explicit" | "catalog"
    pricing_dependency: str

def settle_order(req: OrderRequest, pricing) -> OrderQuote:
    """明确的结算阶段：定价依赖由组合根注入；金额只在这里、依据最终数量产生。"""
    if req.unit_price is not None:
        unit, source = req.unit_price, "explicit"   # 原规则已在构造期 validator 执行
    else:
        unit, source = pricing.unit_price(req.product_id), "catalog"
    amount = money(req.quantity * unit * (Decimal(1) - req.discount))
    if amount < 0:
        raise ValueError(f"结算金额为负: {amount}")
    return OrderQuote(req.product_id, req.quantity, req.discount,
                      unit, amount, source, getattr(pricing, "name", type(pricing).__name__))
```

应用层用法：

```python
req = OrderRequest(product_id="SKU-1", quantity="3.4")          # qty 被修正为 5
quote = settle_order(req, PriceServiceAdapter(...))              # 真实依赖在此时注入/调用
# 显式价：OrderRequest(..., unit_price=Decimal("12.50")) -> source="explicit"
# 测试：settle_order(req, FakePriceBook({"SKU-1": Decimal("10")}))
```

这一划分同时满足题述全部要求并消除失配：

- 自动计算时点晚于数量转换与业务修正，`amount` 由 `quantity_final` 参与，一致性由计算顺序＋结算不变量保证；
- 显式价格的原 validator 仍在 `OrderRequest` 构造期阶段 2 对显式传值强制执行（S7 实测 `0.011` 被拒）；
- 数量转换仍是字段 converter，修正仍在构造末 post_init；
- 定价依赖不再是字段默认值，而是结算参数——可注入 fake、可按环境/合同切换（S7 同一 `req` 用 default/contract 两本价目表分别得 `50.00`/`40.00`）、失败可重试（S7 flaky→backup 得 `100.00`）；
- 构造期保持无 I/O、无副作用，"构造失败"与"结算失败"两个边界的处理策略互不污染。

### 6.4 若坚持把金额留在构造内（模式 A）的条件与注意事项

S5 证明可行：把 `amount` 设为 `init=False` 字段（可带一致性 validator），在 `__attrs_post_init__` **最末尾**、所有修正完成后赋值。落地时必须注意：

1. **重算必须是 post_init 的最后一步**，且其后不得再有任何修改 `quantity`/`discount`/定价依赖的逻辑；若修正可能来自多个步骤，建议先抽成 `_normalize()` 全部跑完再算。
2. **校验时点差异**：阶段 2 的统一 validator 跑在 post_init 之前，此时 `amount` 还是默认值（本方案用 `default=None`，一致性 validator 对 `None` 放行）；在 `@define` 下，post_init 中 `self.amount = ...` 会经 `on_setattr` 管道触发 amount 的 validator，从而以最终状态完成一致性校验（S5 调用记录：阶段 2 的 `None` 跳过一次＋赋值钩子以 `50.00` 校验通过一次）。在 `@attr.s`（`on_setattr=None`）下赋值不触发 validator，必须在 post_init 末尾显式调用 `attr.validate(self)` 或直接调用一致性函数（S6 的 `attr.s` 计数证明 amount 一致性规则对最终值从未执行）。
3. **frozen 类不能在 post_init 普通赋值**（`docs/init.md:478-504` 与探针外的 attrs 行为），需 `object.__setattr__(self, "amount", ...)`，或更彻底地改用模式 B。
4. **依赖仍是字段默认值**：模式 A 只解决"数量定稿后算金额"，不解决"定价依赖应按上下文解析/可能失败/有副作用"的问题；这类依赖仍应参数化注入。
5. 可测性与可复用性弱于模式 B：构造即结算，无法对同一请求换定价策略重试，也无法在不构造完整订单的情况下测试定价规则。

---

## 7. 给该订单接口的落地清单

1. **删除/改造"读取兄弟字段的 eager 金额默认工厂"**：金额不再作为带 `takes_self` 的默认 `Factory` 冻结；改为 `@property`（纯派生）或 `init=False` 字段由 post_init 末尾/结算阶段赋值。
2. **价格缺省用 `None`（或 `NOTHING`）表达**，原价格 validator 原样保留在 `unit_price` 上并对 `None` 放行；不要把系统自动价回写 `unit_price` 字段（避免与显式价规则混淆，见 §4.3）。
3. **固定"先转换、再修正、后计算"的顺序**：数量 converter 负责类型转换；post_init 只做确定性修正且全部前置；金额计算永远读修正后的 `self.quantity`。新增任何修正规则时，用表驱动测试断言 `amount == f(quantity_final, price_effective, discount)`，覆盖"转换后为小数/整数、低于起订量、包装取整、折扣修正"等组合（S1/S2 的反例应成为回归用例）。
4. **定价类依赖从字段默认值移到结算阶段**：定义定价端口（`unit_price(product_id) -> Decimal`），由 Web 层组合根注入真实适配器；测试用内存 Fake。纯本地、无状态的舍入/折扣策略可以保留为默认。
5. **默认值审查**：任何可变默认必须用 `Factory`（S3 的共享污染）；任何 `Factory` 内不得有 I/O 或副作用（§5）。
6. **区分两类失败的错误处理**：构造期 `ValidationError`/converter 异常 → 4xx 且无副作用依赖；结算期依赖异常 → 可重试/降级/入队，结算副作用纳入幂等与补偿。
7. **需要最终跨字段不变量时**，放在结算函数或结算产物的 validator 中（此时所有输入已定稿）；不要依赖阶段 2 的字段 validator 覆盖 post_init 修正后的状态——除非类是 `@define` 且通过赋值钩子触发，或显式 `attr.validate(req)`。

---

## 8. 证据索引与复现

| 文档论断 | 探针位置 | 原始输出 |
|---|---|---|
| 默认金额在修正前冻结、`34.00 ≠ 50.00` | `probe_order_pricing.py::s1_stale_default_amount` | `probe-output.txt:3-21` |
| 显式价同样失配 `30.00 ≠ 62.50`；校验失败时计算已留痕、post_init 未跑 | `s2_explicit_price_and_failure`（2a/2b） | `probe-output.txt:23-43` |
| post_init 抛错后半成品经注册表逃逸 | `s2_explicit_price_and_failure`（2c） | `probe-output.txt:45-50` |
| 普通实例默认共享、`Factory` 独立 | `s3_default_dependency_sharing` | `probe-output.txt:52-60` |
| `takes_self` 工厂的声明顺序耦合 | `s4_factory_declaration_order` | `probe-output.txt:62-67` |
| post_init 末尾重算闭环＋一致性 validator 两次调用 | `s5_recompute_in_postinit` | `probe-output.txt:69-83` |
| `@define` vs `@attr.s` 钩子计数 `2/2/2` vs `1/1/1` | `s6_on_setattr_rerun` | `probe-output.txt:84-96` |
| 结算分离、依赖注入、失败隔离重试、frozen Quote | `s7_explicit_settlement_phase` | `probe-output.txt:98-112` |
| 生成 `__init__` 时序原文 | `s8_dump_generated_init` | `generated-init.txt`、`probe-output.txt:114-133` |

复现命令：

```bash
cd /srv/fb2/morning2011/0248-attrs-1-9d1623ea/order-pricing-analysis
python3 -I probe_order_pricing.py | tee probe-output.txt
```

源码锚点（均对应当前工作区）：初始化脚本生成 `src/attr/_make.py:2187-2448`（字段循环 `2232`、Factory 分支 `2316-2359`、validator 阶段 `2386-2394`、post_init 调用 `2396-2397`）；`Factory`/`takes_self` 语义 `src/attr/_make.py:3084-3107`；`attr.validate` `src/attr/_make.py:2004-2019`；`@define` 默认 `on_setattr` `src/attr/_next_gen.py:31,43,400-401`；赋值钩子 `src/attr/_make.py:1194-1218` 与 `src/attr/setters.py:11-76`；官方时序与派生属性建议 `docs/init.md:405-417,509-524,527-568`。

> 备注：本环境未安装 `hypothesis`，仓库 `tests/conftest.py` 无法在不补依赖的情况下加载，故未运行 attrs 自带测试套件；上述时序结论由快照源码逐行追踪与针对该语义的独立探针实证共同支撑，探针不依赖 hypothesis，仅依赖工作区 `src/` 下的 attrs 本身与标准库。
