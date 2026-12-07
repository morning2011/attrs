"""
Empirical verification for assignment-commit-boundary.md.

Runs against the checkout's own attrs source (PYTHONPATH=src):
    PYTHONPATH=src python3 scratch_verify_boundary.py

All scenarios are designed around an Order aggregate whose `amount`
reassignment is wired through attrs on_setattr hooks doing conversion,
validation and an external audit action.
"""

from __future__ import annotations

from decimal import Decimal

import attr
from attr import setters


# ---------------------------------------------------------------------------
# Stand-ins for external systems: an audit ledger and a booking/accounting
# service.  Every call records what happened so we can inspect side effects
# after an exception.
# ---------------------------------------------------------------------------


class AuditLog:
    """In-memory stand-in for the external audit store."""

    def __init__(self, fail_after_write: bool = False):
        self.records: list[dict] = []
        self.fail_after_write = fail_after_write

    def append(self, command_id: str, order_id: str, field: str, old, new):
        # The "external write" lands first ...
        self.records.append(
            {
                "command_id": command_id,
                "order_id": order_id,
                "field": field,
                "old": old,
                "new": new,
            }
        )
        # ... then the caller sees a transport/processing failure even though
        # the audit row is durably (in our model: visibly) stored.
        if self.fail_after_write:
            raise ConnectionError("audit endpoint acknowledged but response lost")
        return True


class BookingLedger:
    """Stand-in for the accounting/booking system (duplicate-posting risk)."""

    def __init__(self):
        self.postings: list[dict] = []

    def post(self, command_id: str, order_id: str, amount):
        self.postings.append(
            {"command_id": command_id, "order_id": order_id, "amount": str(amount)}
        )


AUDIT_PLAIN = AuditLog()
AUDIT_PLAIN_FAILS = AuditLog(fail_after_write=True)
AUDIT_GEN = AuditLog(fail_after_write=True)
LEDGER = BookingLedger()


def convert_amount(v) -> Decimal:
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def validate_positive(instance, attrib, value):
    if value <= 0:
        raise ValueError(f"{attrib.name} must be positive, got {value}")


def make_plain_audit(audit: AuditLog):
    """Plain callable hook: audit runs inside the hook chain, BEFORE commit."""

    def audit_hook(instance, attrib, new_value):
        audit.append(
            command_id=getattr(instance, "_current_command", "?"),
            order_id=instance.order_id,
            field=attrib.name,
            old=getattr(instance, attrib.name),
            new=new_value,
        )
        return new_value

    return audit_hook


def make_generator_audit(audit: AuditLog):
    """Generator hook: convert+validate pre-yield; commit happens at yield;
    audit runs post-yield, i.e. AFTER the new value is object state."""

    def audit_generator(instance, attrib, value):
        normalized = convert_amount(value)
        validate_positive(instance, attrib, normalized)
        yield normalized  # attrs commits via object.__setattr__ right after next()
        audit.append(
            command_id=getattr(instance, "_current_command", "?"),
            order_id=instance.order_id,
            field=attrib.name,
            old=instance._audit_old,
            new=normalized,
        )

    return audit_generator


@attr.s
class OrderPlain:
    order_id = attr.ib()
    amount = attr.ib(
        converter=convert_amount,
        validator=validate_positive,
        on_setattr=setters.pipe(
            setters.convert,
            setters.validate,
            make_plain_audit(AUDIT_PLAIN),
        ),
    )
    status = attr.ib(default="created")
    _current_command = attr.ib(default=None, init=False)


@attr.s
class OrderPlainAuditFails:
    order_id = attr.ib()
    amount = attr.ib(
        converter=convert_amount,
        validator=validate_positive,
        on_setattr=setters.pipe(
            setters.convert,
            setters.validate,
            make_plain_audit(AUDIT_PLAIN_FAILS),
        ),
    )
    _current_command = attr.ib(default="cmd-2", init=False)


@attr.s
class OrderGenerator:
    order_id = attr.ib()
    amount = attr.ib(on_setattr=make_generator_audit(AUDIT_GEN))
    status = attr.ib(default="created")
    _current_command = attr.ib(default=None, init=False)
    _audit_old = attr.ib(default=None, init=False)


@attr.s
class OrderMulti:
    order_id = attr.ib()
    status = attr.ib()
    amount = attr.ib(
        converter=convert_amount,
        on_setattr=setters.pipe(setters.convert, validate_positive),
    )


@attr.s
class OrderSafe:
    order_id = attr.ib()
    amount = attr.ib(
        converter=convert_amount,
        validator=validate_positive,
        on_setattr=setters.pipe(setters.convert, setters.validate),
    )
    version = attr.ib(default=1)
    status = attr.ib(default="created")


def section(title: str):
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def show(label, value):
    print(f"  {label}: {value!r}")


# ---------------------------------------------------------------------------
# Scenario 1: plain hook chain, validation rejects -> commit never reached
# ---------------------------------------------------------------------------
section("S1 plain pipe [convert, validate, audit] - validation failure")
o1 = OrderPlain(order_id="O-1", amount=Decimal("100.00"))
o1._current_command = "cmd-1"
print("  before:", o1.amount, "audit rows:", len(AUDIT_PLAIN.records))
try:
    o1.amount = "-5"
except Exception as e:
    print(f"  assignment raised {type(e).__name__}: {e}")
show("o1.amount after", o1.amount)
show("audit rows after", AUDIT_PLAIN.records)
print("  => exception reliably means THIS field kept its old value; no audit")

# ---------------------------------------------------------------------------
# Scenario 2: plain hook chain, audit side effect lands then audit raises
# (e.g. response lost). Commit of `amount` is skipped -> old value retained,
# but the external audit record already exists.
# ---------------------------------------------------------------------------
section("S2 plain pipe - audit hook writes externally THEN raises")
o2 = OrderPlainAuditFails(order_id="O-2", amount=Decimal("100.00"))
try:
    o2.amount = "200"
except Exception as e:
    print(f"  assignment raised {type(e).__name__}: {e}")
show("o2.amount after (object state)", o2.amount)
show("audit store records", AUDIT_PLAIN_FAILS.records)
print("  => old field value retained, BUT external audit already written")
print("  => blanket retry of the operation appends a SECOND audit row")

try:
    o2.amount = "200"
except Exception as e:
    print(f"  retry raised {type(e).__name__}: {e}")
show("audit records after blind retry", AUDIT_PLAIN_FAILS.records)

# ---------------------------------------------------------------------------
# Scenario 3: generator hook, post-yield audit fails AFTER commit
# ---------------------------------------------------------------------------
section("S3 generator hook - post-yield audit fails after commit")
o3 = OrderGenerator(order_id="O-3", amount=Decimal("100.00"))
o3._current_command = "cmd-3"
o3._audit_old = o3.amount
try:
    o3.amount = "200"
except Exception as e:
    print(f"  assignment raised {type(e).__name__}: {e}")
show("o3.amount after (object state)", o3.amount)
show("audit store records", AUDIT_GEN.records)
print("  => exception propagated, yet NEW value is already object state")
print("  => 'raised == update not applied' is FALSE here")

o3._audit_old = Decimal("100.00")  # caller-side snapshot of presumed old
try:
    o3.amount = "200"
except Exception as e:
    print(f"  retry raised {type(e).__name__}: {e}")
show("audit records after blind retry", AUDIT_GEN.records)
print("  => duplicate audit side effects; state was never rolled back")

# ---------------------------------------------------------------------------
# Scenario 4: one business operation = several assignments -> no atomicity
# ---------------------------------------------------------------------------
section("S4 multi-field operation - first assignment commits, second fails")
o4 = OrderMulti(order_id="O-4", status="created", amount=Decimal("100"))


def change_order(op):
    """The 'original operation' the business layer wants to retry."""
    o4.status = "confirmed"  # assignment 1: commits
    o4.amount = op["amount"]  # assignment 2: may raise


try:
    change_order({"amount": "-1"})
except Exception as e:
    print(f"  operation raised {type(e).__name__}: {e}")
show("o4.status", o4.status)
show("o4.amount", o4.amount)
print("  => mixed state: status change committed, amount rejected")
print("  => retrying the whole operation re-assigns status; any side effects")
print("     attached to the status step would repeat")

# ---------------------------------------------------------------------------
# Scenario 5: recommended pattern - pure hooks + idempotent service boundary
# ---------------------------------------------------------------------------
section("S5 recommended: pure convert/validate hooks; service owns audit+booking")


def service_update(order: OrderSafe, command_id: str, new_amount: str):
    """
    Structured outcome: callers learn the REAL state instead of inferring
    from whether an exception escaped.  External effects are idempotent on
    command_id and happen only after the in-memory assignment succeeded.
    """
    snapshot_before = order.amount
    try:
        order.amount = new_amount  # pure hook boundary: raise => no write
    except (ValueError, TypeError) as e:
        return {
            "applied": False,
            "reason": "rejected_by_hook",
            "order_amount": order.amount,
            "unchanged_from": snapshot_before,
            "audit_written": False,
            "booked": False,
            "error": f"{type(e).__name__}: {e}",
        }

    already_posted = any(p["command_id"] == command_id for p in LEDGER.postings)
    if not already_posted:
        LEDGER.post(command_id, order.order_id, order.amount)
    return {
        "applied": True,
        "reason": "committed",
        "order_amount": order.amount,
        "booked": True,
        "duplicate_booking_suppressed": already_posted,
    }


o5 = OrderSafe(order_id="O-5", amount=Decimal("100"))
r1 = service_update(o5, "cmd-5a", "250")
print("  first call:", r1)
r2 = service_update(o5, "cmd-5a", "250")  # retry with same command id
print("  retry same command:", r2)
show(
    "ledger postings for cmd-5a",
    [p for p in LEDGER.postings if p["command_id"] == "cmd-5a"],
)

r3 = service_update(o5, "cmd-5b", "-9")
print("  invalid call:", r3)
show("o5.amount after rejected call", o5.amount)
show("ledger total postings", len(LEDGER.postings))

print("\nDONE")
