"""The read-modify-write payload rule shared by the data and native backends.

``field.write(v)``, ``reg.modify(**fields)`` and ``reg.modify(value, mask)``
read the register once and write it once. Whichever backend runs them, the
value written is::

    keep    = ~(mask | side_effect_mask)
    payload = (current & keep) | (neutral_ones & ~mask) | (value & mask)

That is:

* bits named by the caller (``mask``) take the caller's value;
* software-writable fields with an ``onwrite`` side effect that the caller did
  not name are written with the value that leaves them alone (1 for
  ``wzs``/``wzc``/``wzt``, 0 otherwise), never with what was read back --
  writing a pending ``woclr`` flag back as 1 would clear it;
* every other bit is written back as read: untouched plain fields, read-only
  fields and bits that no field describes.

The data backend evaluates :func:`rmw_payload` in
``datadriven/runtime.py``. The native backend evaluates the same expression in
the generated ``RegisterBase::modify`` using the masks that
:func:`side_effect_masks` computes for each register type at export time.
"""

from __future__ import annotations

from collections.abc import Iterable

#: ``onwrite`` policies whose no-op write value is 1 (write ones to leave alone).
NEUTRAL_ONE: frozenset[str] = frozenset({"wzs", "wzc", "wzt"})
#: ``onwrite`` policies with no no-op write value: every write acts on the field.
NO_NEUTRAL: frozenset[str] = frozenset({"wclr", "wset", "wuser"})


def side_effect_masks(fields: Iterable[tuple[int, int, str | None]]) -> tuple[int, int]:
    """Return ``(side_effect_mask, neutral_ones)`` for one register.

    ``fields`` yields ``(lsb, width, onwrite)`` for each software-writable
    field; ``onwrite`` is the SystemRDL policy name or ``None`` for a plain
    field. Fields software cannot write must be left out: writing them has no
    effect, so they are written back as read like any other bit.
    """
    side_effect_mask = neutral_ones = 0
    for lsb, width, on_write in fields:
        if on_write is None:
            continue
        mask = ((1 << width) - 1) << lsb
        side_effect_mask |= mask
        if on_write in NEUTRAL_ONE:
            neutral_ones |= mask
    return side_effect_mask, neutral_ones


def rmw_payload(current: int, value: int, mask: int, side_effect_mask: int, neutral_ones: int) -> int:
    """Return the value a read-modify-write puts on the bus (see module docstring)."""
    return (current & ~(mask | side_effect_mask)) | (neutral_ones & ~mask) | (value & mask)
