# SPDX-License-Identifier: MIT

"""
Weak-reference tracking guards for the slotted-inheritance request model.

The server work unit tracks in-flight request objects through a weak
reference table (a ``weakref.WeakValueDictionary`` or a dict of
``weakref.ref`` objects with removal callbacks), so that finished requests
can be collected instead of being retained by the registry.  The request
models are being evolved from plain attrs classes to a slotted attrs
inheritance hierarchy in order to reduce the per-request storage cost.

This module pins down the contract that the evolution must preserve:

* The existing weak-reference tracking stays usable for the instances the
  migration actually produces.  Capability is judged by creating real weak
  references and by driving the table implementations -- never by reading
  the leaf class's ``__slots__`` names.
* Completed requests are released: their weak references die, the tracking
  tables become empty and ``weakref.finalize`` callbacks run after a GC
  pass.
* The decorator's *declared* ``weakref_slot`` option
  (``attrs.inspect(cls).has_weakref_slot``) is distinct from the *actual*
  weak-reference capability of an instance.  Capability is a property of
  the slot layout of the whole MRO: a child whose own ``__slots__`` does not
  mention ``__weakref__`` -- and whose declared option is ``False`` --
  can still be weakly referenceable through a slot inherited from a base.
"""

import gc
import weakref

import pytest

import attr
import attrs

from attr._compat import PYPY


def _force_gc():
    """
    Run garbage collection twice.

    Weakref removal callbacks and finalizers are driven by deallocation
    and GC; the second pass makes the release assertions independent of
    collection scheduling.
    """
    gc.collect()
    gc.collect()


class WeakValueRequestTable:
    """
    Production-style tracker: ``request_id`` -> request, held through a
    `weakref.WeakValueDictionary` so the registry itself never keeps a
    finished request alive.
    """

    def __init__(self):
        self._requests = weakref.WeakValueDictionary()

    def track(self, request):
        self._requests[request.request_id] = request

    def get(self, request_id):
        return self._requests.get(request_id)

    def __len__(self):
        return len(self._requests)

    def __contains__(self, request_id):
        return request_id in self._requests


class WeakRefCallbackTable:
    """
    Second common tracker shape: a plain dict mapping request ids to
    ``weakref.ref`` objects, with a callback that removes the entry once
    the request is collected.

    The callback closes over the id only, so it cannot keep the request
    alive through a closure.
    """

    def __init__(self):
        self._refs = {}
        self.removed_ids = []

    def track(self, request):
        request_id = request.request_id

        def _remove(_ref, *, rid=request_id):
            self._refs.pop(rid, None)
            self.removed_ids.append(rid)

        self._refs[request_id] = weakref.ref(request, _remove)

    def get_ref(self, request_id):
        return self._refs.get(request_id)

    def __len__(self):
        return len(self._refs)


# The evolved request model: a slotted inheritance hierarchy.  `define`
# defaults to slots=True and weakref_slot=True; the root therefore owns
# the `__weakref__` slot while the leaves only declare their own fields
# and reuse the inherited slot.


@attrs.define(slots=True)
class Request:
    """Shared root of the tracked request hierarchy."""

    request_id: str


@attrs.define(slots=True)
class HttpRequest(Request):
    method: str = "GET"
    path: str = "/"


@attrs.define(slots=True)
class JobRequest(Request):
    job_name: str = "default-job"


@attrs.frozen(slots=True)
class FrozenRequest:
    """Hashable slotted request used with a WeakKeyDictionary."""

    request_id: str
    tag: str = "default-tag"


@pytest.mark.parametrize("request_cls", [Request, HttpRequest, JobRequest])
def test_slotted_inheritance_instances_are_weakly_referenceable(
    request_cls,
):
    """
    Every level of the evolved hierarchy supports weak references and has
    the slotted layout (no per-instance ``__dict__``) that motivates the
    migration.
    """
    request = request_cls("req-1")

    assert not hasattr(request, "__dict__")

    ref = weakref.ref(request)
    assert ref() is request

    # The root provides the `__weakref__` slot.  A leaf's own `__slots__`
    # only lists the fields it declares itself; the inherited
    # `__weakref__` is absent from that tuple without being missing from
    # the instance layout.
    assert "__weakref__" in Request.__slots__
    if request_cls is not Request:
        assert "__weakref__" not in request_cls.__slots__


@pytest.mark.parametrize("request_cls", [Request, HttpRequest, JobRequest])
def test_weak_value_table_releases_completed_request(request_cls):
    """
    After a request completes and the work unit drops its strong handle,
    the weak table must not retain it: the weak reference dies, the
    finalizer runs and the table entry disappears.
    """
    table = WeakValueRequestTable()
    request = request_cls("req-1")
    request_id = request.request_id

    finalized_ids = []
    finalizer = weakref.finalize(request, finalized_ids.append, request_id)
    watch = weakref.ref(request)

    table.track(request)
    assert table.get(request_id) is request
    assert request_id in table
    assert len(table) == 1

    # Request completion: the work unit releases its last strong ref.
    del request
    _force_gc()

    assert watch() is None
    assert not finalizer.alive
    assert finalized_ids == [request_id]
    assert request_id not in table
    assert len(table) == 0


def test_callback_table_releases_completed_request():
    """
    The `weakref.ref` + removal-callback variant of the tracking table
    cleans its own entry when the request is collected.
    """
    table = WeakRefCallbackTable()
    request = HttpRequest("req-cb", method="POST", path="/submit")
    watch = weakref.ref(request)

    table.track(request)
    tracked_ref = table.get_ref("req-cb")
    assert tracked_ref is not None
    assert tracked_ref() is request
    assert len(table) == 1

    del request
    _force_gc()

    assert watch() is None
    assert table.get_ref("req-cb") is None
    assert len(table) == 0
    assert table.removed_ids == ["req-cb"]


def test_work_unit_in_flight_handle_is_the_only_strong_reference():
    """
    End-to-end lifecycle of the server work unit: an in-flight mapping
    holds the strong request while it is processed and the weak table only
    observes it.  Completion clears the in-flight entry, after which the
    request is released even though the table still knows its id.
    """
    table = WeakValueRequestTable()
    in_flight = {}

    request = JobRequest("req-job", job_name="reindex")
    in_flight[request.request_id] = request
    table.track(request)

    watch = weakref.ref(request)
    finalized_ids = []
    weakref.finalize(request, finalized_ids.append, request.request_id)

    assert table.get("req-job") is request

    # The work unit finishes the request and clears its in-flight state.
    del in_flight["req-job"]
    del request
    _force_gc()

    assert watch() is None
    assert finalized_ids == ["req-job"]
    assert table.get("req-job") is None
    assert len(table) == 0


def test_batch_of_completed_requests_is_fully_released():
    """
    Release holds for a whole batch of requests across the hierarchy: no
    weak reference survives and every finalizer fires.
    """
    table = WeakValueRequestTable()
    finalized_ids = []
    requests = [
        HttpRequest(f"req-{index}", path=f"/p/{index}") for index in range(32)
    ]
    watches = [weakref.ref(request) for request in requests]

    for request in requests:
        table.track(request)
        weakref.finalize(request, finalized_ids.append, request.request_id)

    assert len(table) == len(requests)

    # The batch completes.  `request` is the loop variable and would
    # otherwise keep the last request alive, so drop it explicitly,
    # mirroring the work unit dropping its last handle.
    del request
    del requests
    _force_gc()

    assert all(watch() is None for watch in watches)
    assert len(table) == 0
    # Compare as a set: finalizer callbacks run in deallocation order, not
    # request-id order (and ids are strings, so sorting would be lexical).
    assert len(finalized_ids) == 32
    assert set(finalized_ids) == {f"req-{index}" for index in range(32)}


def test_weak_key_dictionary_releases_frozen_slotted_request():
    """
    A WeakKeyDictionary is another possible tracking table; it requires
    hashable requests, which the frozen slotted model provides.  Its keys
    must be released just like WeakValueDictionary values.
    """
    table = weakref.WeakKeyDictionary()
    request = FrozenRequest("req-key", tag="primary")
    watch = weakref.ref(request)

    table[request] = "work-unit-state"
    assert len(table) == 1

    del request
    _force_gc()

    assert watch() is None
    assert len(table) == 0


# --- Compatibility matrix for the inheritance change ---------------------
#
# Each builder returns the leaf request class produced by one possible
# slotted-inheritance shape.  `cpython_weakrefable` is the actual
# capability on CPython; on PyPy every slotted class is naturally weak
# referenceable, so the "cannot create weak reference" expectations are
# relaxed there (matching the documented `weakref_slot` semantics).


def _build_define_default_hierarchy():
    @attrs.define
    class RequestBase:
        request_id: str

    @attrs.define
    class RequestLeaf(RequestBase):
        detail: str = ""

    return RequestLeaf


def _build_attrs_weakref_true_everywhere():
    @attr.s(slots=True, weakref_slot=True)
    class RequestBase:
        request_id = attr.ib()

    @attr.s(slots=True, weakref_slot=True)
    class RequestLeaf(RequestBase):
        detail = attr.ib(default="")

    return RequestLeaf


def _build_base_weakref_off_child_on():
    @attr.s(slots=True, weakref_slot=False)
    class RequestBase:
        request_id = attr.ib()

    @attr.s(slots=True, weakref_slot=True)
    class RequestLeaf(RequestBase):
        detail = attr.ib(default="")

    return RequestLeaf


def _build_base_weakref_on_child_off():
    @attr.s(slots=True, weakref_slot=True)
    class RequestBase:
        request_id = attr.ib()

    @attr.s(slots=True, weakref_slot=False)
    class RequestLeaf(RequestBase):
        detail = attr.ib(default="")

    return RequestLeaf


def _build_plain_dict_base_child_weakref_off():
    class PlainDictBase:
        """A plain non-slotted base: instances have ``__dict__`` and the
        interpreter lays out the implicit ``__weakref__`` slot."""

    @attr.s(slots=True, weakref_slot=False)
    class RequestLeaf(PlainDictBase):
        request_id = attr.ib()
        detail = attr.ib(default="")

    return RequestLeaf


def _build_non_slotted_attrs_hierarchy():
    @attr.s
    class RequestBase:
        request_id = attr.ib()

    @attr.s
    class RequestLeaf(RequestBase):
        detail = attr.ib(default="")

    return RequestLeaf


def _build_slotted_leaf_without_weakref_provider():
    @attr.s(slots=True, weakref_slot=False)
    class UntrackableRequest:
        request_id = attr.ib()

    return UntrackableRequest


def _build_plain_slotted_base_without_weakref():
    class PlainSlottedBase:
        __slots__ = ("base_id",)

        def __init__(self, base_id):
            self.base_id = base_id

    @attr.s(slots=True, weakref_slot=False)
    class UntrackableLeaf(PlainSlottedBase):
        request_id = attr.ib()

    return UntrackableLeaf


SLOT_INHERITANCE_SHAPES = [
    (
        "define-default",
        _build_define_default_hierarchy,
        True,
    ),
    (
        "attr-s-weakref-true-everywhere",
        _build_attrs_weakref_true_everywhere,
        True,
    ),
    (
        "base-weakref-off-child-on",
        _build_base_weakref_off_child_on,
        True,
    ),
    (
        "base-weakref-on-child-off-inherits",
        _build_base_weakref_on_child_off,
        True,
    ),
    (
        "plain-dict-base-child-weakref-off",
        _build_plain_dict_base_child_weakref_off,
        True,
    ),
    (
        "non-slotted-attrs-hierarchy",
        _build_non_slotted_attrs_hierarchy,
        True,
    ),
    (
        "slotted-leaf-weakref-off-no-provider",
        _build_slotted_leaf_without_weakref_provider,
        False,
    ),
    (
        "plain-slotted-base-without-weakref",
        _build_plain_slotted_base_without_weakref,
        False,
    ),
]


@pytest.mark.parametrize(
    ("shape_id", "build_shape", "cpython_weakrefable"),
    SLOT_INHERITANCE_SHAPES,
    ids=[shape[0] for shape in SLOT_INHERITANCE_SHAPES],
)
def test_tracking_verdict_for_each_slot_inheritance_shape(
    shape_id, build_shape, cpython_weakrefable
):
    """
    For every possible inheritance shape the migration might produce,
    determine from the instance's actual weak-reference behaviour whether
    the existing weak-table tracking can be used, and -- when it can --
    verify release after completion.  Shapes without any weakref slot in
    the MRO make registration raise TypeError, which is the explicit
    compatibility failure the evolution must avoid.
    """
    request_cls = build_shape()
    declared_option = attrs.inspect(request_cls).has_weakref_slot
    leaf_slots = tuple(getattr(request_cls, "__slots__", ()))

    request = request_cls("request-1")

    try:
        ref = weakref.ref(request)
    except TypeError:
        actually_weakrefable = False
    else:
        actually_weakrefable = ref() is request

    expected_weakrefable = cpython_weakrefable or PYPY
    assert actually_weakrefable is expected_weakrefable, (
        f"{shape_id}: actual instance weak-reference capability "
        f"{actually_weakrefable} disagrees with expected "
        f"{expected_weakrefable}; declared has_weakref_slot="
        f"{declared_option}, leaf __slots__={leaf_slots}"
    )

    table = WeakValueRequestTable()

    if actually_weakrefable:
        finalized_ids = []
        finalizer = weakref.finalize(request, finalized_ids.append, shape_id)
        watch = weakref.ref(request)

        table.track(request)
        assert table.get("request-1") is request

        del request
        _force_gc()

        assert watch() is None
        assert not finalizer.alive
        assert finalized_ids == [shape_id]
        assert len(table) == 0
    else:
        # The existing tracking approach cannot be used with this shape:
        # creating the table entry fails before the table can retain the
        # request.
        with pytest.raises(TypeError):
            table.track(request)
        assert len(table) == 0


def test_declared_option_false_is_not_evidence_of_missing_capability():
    """
    The sharp form of the declaration/capability distinction: the child is
    declared with ``weakref_slot=False`` and its own ``__slots__`` omit
    ``__weakref__``, but the slotted base already provides that slot, so
    instances remain weakly referenceable and the existing table releases
    them.  Judging from the declared option or the leaf slot list alone
    would wrongly reject this migration shape.
    """

    @attr.s(slots=True, weakref_slot=True)
    class WeakRefBase:
        request_id = attr.ib()

    @attr.s(slots=True, weakref_slot=False)
    class InheritedWeakRefChild(WeakRefBase):
        detail = attr.ib(default="")

    # The model's declared options ...
    assert attrs.inspect(InheritedWeakRefChild).has_weakref_slot is False
    assert "__weakref__" not in InheritedWeakRefChild.__slots__
    # ... while the inherited slot supplies the real capability.
    assert "__weakref__" in WeakRefBase.__slots__

    request = InheritedWeakRefChild("req-inherit", detail="payload")
    ref = weakref.ref(request)
    assert ref() is request

    table = WeakValueRequestTable()
    table.track(request)
    watch = weakref.ref(request)

    del request
    _force_gc()

    assert watch() is None
    assert len(table) == 0


@pytest.mark.skipif(
    PYPY,
    reason="On PyPy every slotted class is naturally weak-referenceable",
)
def test_weakref_slot_disabled_without_provider_breaks_tracking():
    """
    Contrast with the inherited case: a leaf declared with
    ``weakref_slot=False`` whose MRO contains no ``__weakref__`` provider is
    not weakly referenceable on CPython, so both ``weakref.ref`` and the
    weak table's registration raise ``TypeError``.  The migration must keep
    a weakref-providing level in the hierarchy.
    """

    @attr.s(slots=True, weakref_slot=False)
    class UntrackableRequest:
        request_id = attr.ib()

    request = UntrackableRequest("req-dead")

    with pytest.raises(TypeError):
        weakref.ref(request)

    table = WeakValueRequestTable()
    with pytest.raises(TypeError):
        table.track(request)


def test_weakref_capability_alone_does_not_release_a_strong_table():
    """
    A weak-referenceable model does not prove that a particular tracking
    table releases completed requests: a table storing strong references
    retains the request regardless of the ``__weakref__`` slot or the
    declared option.  Release is a property of the tracking implementation
    plus GC and must be exercised end to end -- slot-name inspection alone
    can never establish that the table will not keep finished requests.
    """
    strong_table = {}
    request = HttpRequest("req-strong")
    watch = weakref.ref(request)
    strong_table[request.request_id] = request  # strong reference

    del request
    _force_gc()

    # The strong table keeps the completed request alive ...
    assert watch() is not None
    assert strong_table["req-strong"] is not None

    # ... while the same model tracked by the weak table is released.
    weak_table = WeakValueRequestTable()
    completed = HttpRequest("req-weak")
    weak_watch = weakref.ref(completed)
    weak_table.track(completed)

    del completed
    _force_gc()

    assert weak_watch() is None
    assert len(weak_table) == 0

    # Drop the control's strong table so its request does not outlive the
    # test frame's other state.
    del strong_table
