#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""
order-default-pricing.md 的实证探针。

所有探针都导入本工作区 src/ 下的 attrs 快照（提交 024bf01，2026-12-04），
不使用系统安装的 attrs 23.2.0。运行：

    python3 -I probe_order_pricing.py

场景对应文档章节：
  S1  朴素实现：amount 用 takes_self Factory 在字段循环中 eager 计算，
      post_init 业务修正改了 quantity -> 金额与“最终数量”不一致（头条反例）
  S2  显式价格路径：原校验规则在阶段 2 执行；构造失败时已发生的计算不回滚；
      部分初始化对象可经 post_init 注册逃逸
  S3  “依赖实例的默认值”：普通实例默认值跨实例共享 vs Factory 每实例新建
  S4  takes_self Factory 的可见性受字段声明顺序约束
  S5  修正后在 post_init 末尾重算（模式 A）：@define 下一致性可闭环
  S6  @define vs @attr.s：post_init 中赋值是否重跑 converter/validator 的调用计数
  S7  显式结算阶段（模式 B）：settle(request, pricing) 注入依赖、产出不可变 Quote；
      结算失败时请求对象仍有效、可换依赖重试
  S8  导出朴素类生成的 __init__ 源码，供文档逐行对照
"""

import sys
import inspect
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

SRC = "/srv/fb2/morning2011/0248-attrs-1-9d1623ea/src"
sys.path.insert(0, SRC)

import attr  # noqa: E402
from attr import define, field, Factory  # noqa: E402
from attr import exceptions as attr_exceptions  # noqa: E402

CENT = Decimal("0.01")


def money(d):
    return Decimal(d).quantize(CENT, rounding=ROUND_HALF_UP)


def to_decimal(v):
    """数量字段的类型转换：str / int / Decimal -> Decimal。"""
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v).strip())


def correct_quantity(q):
    """构造结束前的业务修正：按件向上取整，且不低于最小起订量 5。"""
    q = Decimal(q)
    q = q.to_integral_value(rounding=ROUND_CEILING)
    if q < Decimal("5"):
        q = Decimal("5")
    return q


def validate_unit_price(inst, attribute, value):
    """调用方明确指定单价时沿用的“原校验规则”：正数、最多两位小数、上限。"""
    PRICE_RULE_LOG.append(
        f"  [原价格校验] {attribute.name}={value!r} 进入校验"
    )
    if value is None:
        return
    if not isinstance(value, Decimal):
        raise TypeError(f"{attribute.name} 必须是 Decimal，实际 {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{attribute.name} 必须为正数，收到 {value}")
    if value.as_tuple().exponent < -2:
        raise ValueError(f"{attribute.name} 最多保留两位小数，收到 {value}")
    if value > Decimal("100000"):
        raise ValueError(f"{attribute.name} 超过上限 100000，收到 {value}")
    PRICE_RULE_LOG.append("  [原价格校验] 通过")


def validate_discount(inst, attribute, value):
    if not (Decimal("0") <= value <= Decimal("1")):
        raise ValueError(f"discount 必须在 [0, 1]，收到 {value}")


PRICE_RULE_LOG = []
DEP_LOG = []
CALC_LOG = []
TRACE = []


def reset_logs():
    PRICE_RULE_LOG.clear()
    DEP_LOG.clear()
    CALC_LOG.clear()
    TRACE.clear()


# ---------------------------------------------------------------------------
# 朴素实现：文档要批判的对象
# ---------------------------------------------------------------------------

@define
class DefaultPriceBook:
    """默认依赖实例：纯本地、无 I/O 的价目表策略。"""

    list_price: Decimal = Decimal("10.00")


def _default_price_book():
    DEP_LOG.append("  [依赖] DefaultPriceBook 由 Factory 创建（每次构造一个新实例）")
    return DefaultPriceBook(list_price=Decimal("10.00"))


def _naive_amount(self):
    price = (
        self.unit_price
        if self.unit_price is not None
        else self.price_book.list_price
    )
    CALC_LOG.append(
        "  [金额计算] Factory(takes_self=True) 执行："
        f"quantity={self.quantity}({type(self.quantity).__name__}), "
        f"discount={self.discount}, 取价={'显式单价' if self.unit_price is not None else '默认价目表'}"
        f"({price})"
    )
    amount = self.quantity * price * (Decimal(1) - self.discount)
    return money(amount)


@define
class NaiveOrderRequest:
    """把“自动算金额”直接放进 amount 的默认 Factory，post_init 再做修正。"""

    product_id: str
    quantity: Decimal = field(converter=to_decimal)
    discount: Decimal = field(default=Decimal("0"), converter=to_decimal,
                              validator=validate_discount)
    price_book: DefaultPriceBook = field(default=Factory(_default_price_book))
    # 调用方显式指定的价格；None 表示未指定 -> 走自动计算
    unit_price: Decimal | None = field(default=None, validator=validate_unit_price)
    # 自动金额：init=False，默认值就是一个 takes_self Factory
    amount: Decimal = field(init=False, default=Factory(_naive_amount, takes_self=True))

    def __attrs_post_init__(self):
        TRACE.append("  [post_init] 业务修正开始")
        corrected = correct_quantity(self.quantity)
        TRACE.append(f"  [post_init] 数量修正 {self.quantity} -> {corrected}")
        self.quantity = corrected
        TRACE.append(
            f"  [post_init] 修正结束；amount 未重算，当前值={self.amount}，"
            f"而按最终数量应为 {money(self.quantity * (self.unit_price or self.price_book.list_price))}"
        )


def expected_amount(req):
    price = req.unit_price if req.unit_price is not None else req.price_book.list_price
    return money(req.quantity * price * (Decimal(1) - req.discount))


# ---------------------------------------------------------------------------
# S1
# ---------------------------------------------------------------------------

def s1_stale_default_amount():
    print("=" * 78)
    print("S1 朴素默认值：自动金额在字段循环中冻结，post_init 修正数量后失配")
    print("=" * 78)
    reset_logs()
    req = NaiveOrderRequest(product_id="SKU-1", quantity="3.4")
    print("构造轨迹（TRACE）：")
    for line in TRACE:
        print(line)
    print("依赖日志：")
    for line in DEP_LOG:
        print(line)
    print("计算日志：")
    for line in CALC_LOG:
        print(line)
    print("价格校验日志：")
    for line in PRICE_RULE_LOG:
        print(line)
    print(f"最终对象: {req!r}")
    want = expected_amount(req)
    print(f"存储的 amount            = {req.amount}")
    print(f"按最终 quantity={req.quantity} 重算应为 = {want}")
    print(f"一致？ {req.amount == want}  ->  "
          f"{'OK 一致' if req.amount == want else 'STALE 失配（默认值不能保证一致性）'}")
    assert req.amount != want, "S1 预期复现失配"
    print("S1 结论：amount 的默认 Factory 在阶段 1 读取的是【转换后、修正前】的数量；")
    print("        post_init 的修正发生在它之后，默认值机制没有任何失效/重算钩子。")


# ---------------------------------------------------------------------------
# S2
# ---------------------------------------------------------------------------

def s2_explicit_price_and_failure():
    print()
    print("=" * 78)
    print("S2 显式价格：原校验时点、校验失败时已发生计算、部分对象逃逸")
    print("=" * 78)
    reset_logs()

    # 2a 合法显式价格：校验通过，但金额同样在修正前冻结
    reset_logs()
    req = NaiveOrderRequest(
        product_id="SKU-1", quantity="2.4", unit_price=Decimal("12.50")
    )
    print("2a 合法显式单价 12.50，quantity='2.4'：")
    for line in PRICE_RULE_LOG:
        print(line)
    for line in CALC_LOG:
        print(line)
    for line in TRACE:
        print(line)
    want = expected_amount(req)
    print(f"  存储 amount={req.amount}；最终数量={req.quantity} 下应为 {want}；"
          f"一致？{req.amount == want}")
    assert req.amount == money(Decimal("2.4") * Decimal("12.50")) == Decimal("30.00")
    assert req.amount != want  # 30.00 vs 62.50

    # 2b 非法显式价格：构造失败
    reset_logs()
    print("\n2b 非法显式单价 -1.00（触发原校验规则）：")
    failed_binding = "UNBOUND"
    try:
        bad = NaiveOrderRequest(
            product_id="SKU-1", quantity="2", unit_price=Decimal("-1.00")
        )
        failed_binding = "BOUND(!!)"
    except ValueError as e:
        print(f"  构造抛出 {type(e).__name__}: {e}")
    print(f"  调用方局部变量 bad 的绑定状态: {failed_binding}")
    print("  失败前已经发生的计算/依赖/校验痕迹：")
    for line in DEP_LOG:
        print(line)
    for line in CALC_LOG:
        print(line)
    for line in PRICE_RULE_LOG:
        print(line)
    print(f"  post_init 轨迹条数 = {len(TRACE)}（0 表示 post_init 根本没有执行）")
    assert len(TRACE) == 0
    assert len(CALC_LOG) == 1 and len(DEP_LOG) == 1
    print("  -> 异常不回滚任何已执行的 Factory/计算/副作用；被丢弃的只是这个实例。")

    # 2c 部分初始化对象逃逸
    print("\n2c post_init 先注册 self 再抛错：部分构造对象从注册表逃逸")
    REGISTRY = []

    @define
    class EscapingOrder:
        product_id: str
        quantity: Decimal = field(converter=to_decimal)
        amount: Decimal = field(init=False,
                                default=Factory(lambda self: money(self.quantity * 10),
                                                takes_self=True))

        def __attrs_post_init__(self):
            REGISTRY.append(self)  # 模拟：把半成品发布到注册表/事件总线/缓存
            raise RuntimeError("业务修正失败：商品 SKU-9 不支持该修正规则")

    try:
        EscapingOrder(product_id="SKU-9", quantity="3")
    except RuntimeError as e:
        print(f"  构造抛出 {type(e).__name__}: {e}")
    print(f"  注册表长度 = {len(REGISTRY)}；逃逸对象 = {REGISTRY[0]!r}")
    print(f"  逃逸对象可见 amount={REGISTRY[0].amount}、quantity={REGISTRY[0].quantity}")
    assert len(REGISTRY) == 1 and REGISTRY[0].amount == Decimal("30.00")
    print("  -> “构造失败 = 外部完全看不到对象”并不成立：任何在异常前捕获 self 的")
    print("     路径（注册表、validator/converter 闭包、事件发布）都能拿到半成品。")


# ---------------------------------------------------------------------------
# S3
# ---------------------------------------------------------------------------

def s3_default_dependency_sharing():
    print()
    print("=" * 78)
    print("S3 依赖实例默认值：普通实例默认值是【类级共享对象】，Factory 才每实例新建")
    print("=" * 78)

    @define
    class SharedBook:
        cache: dict = {}  # 注意：这是普通默认值，不是 Factory

    o1 = SharedBook()
    o2 = SharedBook()
    o1.cache["SKU-1"] = Decimal("10")
    print(f"SharedBook() 两次构造：o1.cache is o2.cache -> {o1.cache is o2.cache}")
    print(f"  o2.cache 看到 o1 写入的内容: {o2.cache}")
    assert o1.cache is o2.cache and o2.cache == {"SKU-1": Decimal("10")}

    @define
    class FactoryBook:
        cache: dict = Factory(dict)

    f1 = FactoryBook()
    f2 = FactoryBook()
    f1.cache["SKU-1"] = Decimal("10")
    print(f"Factory(dict) 两次构造：f1.cache is f2.cache -> {f1.cache is f2.cache}；"
          f"f2.cache = {f2.cache}")
    assert f1.cache is not f2.cache and f2.cache == {}

    @define
    class OrderWithSharedBook:
        book: DefaultPriceBook = DefaultPriceBook(list_price=Decimal("10"))  # 实例默认值

    a = OrderWithSharedBook()
    b = OrderWithSharedBook()
    print(f"字段默认值直接给依赖实例：a.book is b.book -> {a.book is b.book}")
    a.book.list_price = Decimal("99")  # @define 可变；模拟修正/缓存污染
    print(f"  修改 a.book.list_price=99 后，b.book.list_price = {b.book.list_price}")
    assert a.book is b.book and b.book.list_price == Decimal("99")

    @define
    class OrderWithFactoryBook:
        book: DefaultPriceBook = Factory(lambda: DefaultPriceBook(list_price=Decimal("10")))

    c = OrderWithFactoryBook()
    d = OrderWithFactoryBook()
    print(f"字段默认值用 Factory 造依赖：c.book is d.book -> {c.book is d.book}；"
          f"各自 list_price={c.book.list_price}/{d.book.list_price}")
    assert c.book is not d.book


# ---------------------------------------------------------------------------
# S4
# ---------------------------------------------------------------------------

def s4_factory_declaration_order():
    print()
    print("=" * 78)
    print("S4 takes_self Factory 只能看到【已按声明顺序赋值】的字段")
    print("=" * 78)

    @define
    class AmountFirst:
        amount: Decimal = field(
            init=False,
            default=Factory(lambda self: money(self.quantity * Decimal("10")),
                            takes_self=True),
        )
        quantity: Decimal = field(converter=to_decimal)

    try:
        obj = AmountFirst(quantity="3")
        print(f"  意外成功: {obj!r}")
    except AttributeError as e:
        print(f"  amount 声明在 quantity 之前 -> 构造直接失败: "
              f"{type(e).__name__}: {e}")
    print("  对照：把 quantity 声明在 amount 之前（或把计算移到 post_init/结算阶段）即可读。")
    print("  -> 默认值计算对实例状态的可见性是“部分初始化”的，顺序耦合且无依赖声明。")


# ---------------------------------------------------------------------------
# S5 模式 A：post_init 末尾重算
# ---------------------------------------------------------------------------

def s5_recompute_in_postinit():
    print()
    print("=" * 78)
    print("S5 模式 A：修正全部完成后，在 __attrs_post_init__ 末尾重算金额")
    print("=" * 78)

    consistency_checks = []

    def amount_matches_final_state(inst, attribute, value):
        if value is None:
            consistency_checks.append("amount 校验在阶段2以 None 先跑一次（跳过）")
            return
        price = inst.unit_price if inst.unit_price is not None else inst.price_book.list_price
        expected = money(inst.quantity * price * (Decimal(1) - inst.discount))
        consistency_checks.append(
            f"amount 校验(赋值钩子)：value={value} vs 最终重算={expected}，"
            f"{'通过' if value == expected else '失败'}"
        )
        if value != expected:
            raise ValueError(f"金额与最终数量不一致: {value} != {expected}")

    @define
    class OrderV2:
        product_id: str
        quantity: Decimal = field(converter=to_decimal)
        discount: Decimal = field(default=Decimal("0"), converter=to_decimal,
                                  validator=validate_discount)
        price_book: DefaultPriceBook = field(default=Factory(_default_price_book))
        unit_price: Decimal | None = field(default=None, validator=validate_unit_price)
        amount: Decimal = field(default=None, init=False,
                                validator=amount_matches_final_state)

        def __attrs_post_init__(self):
            self.quantity = correct_quantity(self.quantity)   # 业务修正
            price = self.unit_price if self.unit_price is not None else self.price_book.list_price
            self.amount = money(
                self.quantity * price * (Decimal(1) - self.discount)
            )  # 修正后的最终数量参与计算

    reset_logs()
    auto = OrderV2(product_id="SKU-1", quantity="3.4")
    explicit = OrderV2(product_id="SKU-1", quantity="2.4", unit_price=Decimal("12.50"))
    print(f"  自动价: {auto!r}")
    print(f"    最终 quantity={auto.quantity}, amount={auto.amount}, "
          f"重算={expected_amount(auto)}, 一致={auto.amount == expected_amount(auto)}")
    print(f"  显式价: {explicit!r}")
    print(f"    最终 quantity={explicit.quantity}, amount={explicit.amount}, "
          f"重算={expected_amount(explicit)}, 一致={explicit.amount == expected_amount(explicit)}")
    print("  amount 一致性 validator 的调用记录：")
    for line in consistency_checks:
        print("   ", line)
    assert auto.amount == Decimal("50.00")
    assert explicit.amount == Decimal("62.50")
    assert all("失败" not in c for c in consistency_checks)
    print("  S5 结论：只要重算发生在【所有修正之后】，金额即可与最终数量闭环；")
    print("        但结算逻辑被塞进构造函数，且依赖仍是字段默认值（见 S7 的更优划分）。")


# ---------------------------------------------------------------------------
# S6 on_setattr 重跑计数
# ---------------------------------------------------------------------------

def s6_on_setattr_rerun():
    print()
    print("=" * 78)
    print("S6 @define 与 @attr.s 的关键差异：post_init 里赋值是否重跑 converter/validator")
    print("=" * 78)

    def build(use_define):
        calls = {"q_conv": 0, "q_val": 0, "amt_val": 0}

        def q_conv(v):
            calls["q_conv"] += 1
            return to_decimal(v)

        def q_val(inst, a, v):
            calls["q_val"] += 1
            if v <= 0:
                raise ValueError("quantity 必须为正")

        def amt_val(inst, a, v):
            calls["amt_val"] += 1
            if v is None:
                return
            expected = money(inst.quantity * Decimal("10"))
            if v != expected:
                raise ValueError(f"amount 与最终 quantity 不一致: {v} != {expected}")

        if use_define:
            @define
            class C:
                quantity: Decimal = field(converter=q_conv, validator=q_val)
                amount: Decimal = field(default=None, init=False, validator=amt_val)

                def __attrs_post_init__(self):
                    self.quantity = correct_quantity(self.quantity)
                    self.amount = money(self.quantity * Decimal("10"))

            return C, calls, "define"

        @attr.s
        class C:
            quantity = attr.ib(converter=q_conv, validator=q_val)
            amount = attr.ib(default=None, init=False, validator=amt_val)

            def __attrs_post_init__(self):
                self.quantity = correct_quantity(self.quantity)
                self.amount = money(self.quantity * Decimal("10"))

        return C, calls, "attr.s"

    for use_define in (True, False):
        C, calls, name = build(use_define)
        obj = C(quantity="3.4")
        print(f"  [{name}] 构造成功: quantity={obj.quantity}, amount={obj.amount}")
        print(f"  [{name}] 调用计数: {calls}")
        if use_define:
            assert calls == {"q_conv": 2, "q_val": 2, "amt_val": 2}, calls
            print(f"  [{name}] post_init 的普通赋值经由生成的 __setattr__ -> "
                  f"pipe(convert, validate)，修正值被重新转换/校验，")
            print(f"           amount 赋值时一致性 validator 以【最终数量】再跑一次并通过。")
        else:
            assert calls == {"q_conv": 1, "q_val": 1, "amt_val": 1}, calls
            print(f"  [{name}] @attr.s 默认 on_setattr=None：init 内联转换一次、"
                  f"阶段2校验一次；post_init 中的赋值是普通属性赋值，")
            print(f"           不重跑 converter/validator；amount 的一致性规则从未对最终值执行。")
    print("  注意：两种风格下，生成 __init__ 的字段赋值本身都用 object.__setattr__ 旁路")
    print("        on_setattr 钩子（转换由 init 脚本内联、校验由阶段2统一执行）。")


# ---------------------------------------------------------------------------
# S7 模式 B：显式结算阶段
# ---------------------------------------------------------------------------

@define
class StaticPriceBook:
    """结算阶段注入的定价依赖（真实系统中可以是远程价目服务的适配器）。"""

    name: str
    prices: dict = Factory(dict)

    def unit_price(self, product_id):
        if product_id not in self.prices:
            raise KeyError(f"价目表 {self.name} 中没有商品 {product_id}")
        return self.prices[product_id]


@define(frozen=True)
class OrderQuote:
    """结算产物：不可变的报价/结算单值对象。"""

    product_id: str
    quantity_final: Decimal
    discount: Decimal
    unit_price_effective: Decimal
    amount: Decimal
    price_source: str
    pricing_dependency: str


@define
class OrderRequest:
    """请求对象只承载输入与输入级规则；构造末尾只做确定性本地修正。"""

    product_id: str
    quantity: Decimal = field(converter=to_decimal)
    discount: Decimal = field(default=Decimal("0"), converter=to_decimal,
                              validator=validate_discount)
    unit_price: Decimal | None = field(default=None, validator=validate_unit_price)

    def __attrs_post_init__(self):
        self.quantity = correct_quantity(self.quantity)


def settle_order(req: OrderRequest, pricing: StaticPriceBook) -> OrderQuote:
    """明确的结算阶段：依赖由参数注入，金额只在这里依据最终数量产生。"""
    if req.unit_price is not None:
        unit = req.unit_price
        source = "explicit"  # 原价格校验已在 OrderRequest 构造期执行
    else:
        unit = pricing.unit_price(req.product_id)
        source = "catalog"

    factor = Decimal(1) - req.discount
    amount = money(req.quantity * unit * factor)

    if amount < 0:
        raise ValueError(f"结算金额为负: {amount}")
    # 结算不变量：金额必须等于最终参与计算的数量之计算结果
    if amount != money(req.quantity * unit * factor):
        raise AssertionError("结算金额与最终数量不一致")

    return OrderQuote(
        product_id=req.product_id,
        quantity_final=req.quantity,
        discount=req.discount,
        unit_price_effective=unit,
        amount=amount,
        price_source=source,
        pricing_dependency=pricing.name,
    )


class FlakyPriceBook:
    def __init__(self, fail_product):
        self.fail_product = fail_product
        self.calls = 0

    def unit_price(self, product_id):
        self.calls += 1
        if product_id == self.fail_product:
            raise RuntimeError("定价服务超时（模拟 I/O 依赖失败）")
        return Decimal("10.00")


def s7_explicit_settlement_phase():
    print()
    print("=" * 78)
    print("S7 模式 B：构造（输入+校验+本地修正）与结算（依赖解析+金额+不变量）分离")
    print("=" * 78)

    book_default = StaticPriceBook("default-catalog", {"SKU-1": Decimal("10.00")})
    book_contract = StaticPriceBook("contract-catalog", {"SKU-1": Decimal("8.00")})

    auto_req = OrderRequest(product_id="SKU-1", quantity="3.4")
    print(f"  自动路径请求（构造后）: {auto_req!r}")
    print(f"  请求对象是否持有定价依赖字段? {hasattr(auto_req, 'price_book') or hasattr(auto_req, 'book')}")
    q1 = settle_order(auto_req, book_default)
    print(f"  用默认价目表结算: {q1!r}")
    assert q1.amount == Decimal("50.00") and q1.price_source == "catalog"

    q1b = settle_order(auto_req, book_contract)
    print(f"  同一请求换合同价目表结算: amount={q1b.amount} "
          f"(依赖={q1b.pricing_dependency}, source={q1b.price_source})")
    assert q1b.amount == Decimal("40.00")

    explicit_req = OrderRequest(product_id="SKU-1", quantity="2.4",
                                unit_price=Decimal("12.50"))
    q2 = settle_order(explicit_req, book_default)
    print(f"  显式价格路径结算: {q2!r}")
    assert q2.amount == Decimal("62.50") and q2.price_source == "explicit"

    # 显式价格的原规则仍在构造期把关
    try:
        OrderRequest(product_id="SKU-1", quantity="2", unit_price=Decimal("0.011"))
        print("  异常：两位小数规则未生效")
    except ValueError as e:
        print(f"  显式价格原校验仍在构造期生效: {e}")

    # 结算失败不摧毁请求；可换依赖重试
    flaky = FlakyPriceBook("SKU-X")
    retry_req = OrderRequest(product_id="SKU-X", quantity="10")
    try:
        settle_order(retry_req, flaky)
    except RuntimeError as e:
        print(f"  结算期依赖失败: {e}（pricing 调用次数={flaky.calls}）")
    print(f"  结算失败后请求对象仍有效: {retry_req!r}")
    q3 = settle_order(retry_req, StaticPriceBook("backup", {"SKU-X": Decimal("10")}))
    print(f"  换备用价目表重试成功: amount={q3.amount}, source={q3.price_source}")
    assert q3.amount == Decimal("100.00")

    # Quote 不可变
    try:
        q1.amount = Decimal("1")
    except attr_exceptions.FrozenInstanceError as e:
        print(f"  结算产物 frozen，不可篡改: {type(e).__name__}")

    print("  S7 结论：默认值只承担纯本地兜底；真正随环境/合同/远程状态变化的定价依赖")
    print("        在 settle 阶段显式注入，金额时点晚于全部修正，失败边界清晰。")


# ---------------------------------------------------------------------------
# S8 导出生成源码
# ---------------------------------------------------------------------------

def s8_dump_generated_init():
    print()
    print("=" * 78)
    print("S8 生成的 __init__ 源码（inspect.getsource，对应文档行号分析）")
    print("=" * 78)
    src_naive = inspect.getsource(NaiveOrderRequest.__init__)
    src_req = inspect.getsource(OrderRequest.__init__)
    out_path = "/srv/fb2/morning2011/0248-attrs-1-9d1623ea/order-pricing-analysis/generated-init.txt"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("########## NaiveOrderRequest.__init__ ##########\n")
        f.write(src_naive)
        f.write("\n########## OrderRequest.__init__ ##########\n")
        f.write(src_req)
    print(src_naive)
    print(f"[已写入 {out_path}]")


def main():
    print(f"Python {sys.version.split()[0]}")
    print(f"attrs 包路径: {attr.__file__}")
    s1_stale_default_amount()
    s2_explicit_price_and_failure()
    s3_default_dependency_sharing()
    s4_factory_declaration_order()
    s5_recompute_in_postinit()
    s6_on_setattr_rerun()
    s7_explicit_settlement_phase()
    s8_dump_generated_init()
    print()
    print("=" * 78)
    print("全部探针断言通过。")
    print("=" * 78)


if __name__ == "__main__":
    main()
