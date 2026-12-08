"""Integration test for per-field RDL ``encode`` -> IntEnum (sketch §8.1).

Exports a small RDL with an ``encode`` UDP, builds the C++ extension,
then asserts that:

* The generated module exposes the per-field IntEnum class.
* ``field.read()`` returns a value whose ``.decoded()`` is the enum member.
* ``field.choices`` lists the enum members.
* ``field.write(EnumMember)`` round-trips correctly.

Skips only if cmake / pybind11 isn't available; a failed build fails.
"""

from __future__ import annotations

import pytest

from tests._generated_build import build_generated_module

pytestmark = pytest.mark.integration

# RDL with a top-level enum referenced via ``encode = baud_e;`` (the
# syntax systemrdl actually parses — the inline ``encode = name { ... };``
# form in the API sketch is illustrative, not literal).
ENCODE_RDL = """
enum baud_e {
    BAUD_9600 = 3'd0;
    BAUD_115200 = 3'd1;
    BAUD_AUTO = 3'd2;
};

addrmap encode_soc {
    name = "RDL encode integration test";
    reg {
        field {
            sw = rw; hw = r;
            encode = baud_e;
        } baud_rate[2:0] = 0;
    } config @ 0x0;
};
"""


@pytest.fixture(scope="module")
def soc_module(tmp_path_factory):
    return build_generated_module(tmp_path_factory.mktemp("encode"), ENCODE_RDL, "encode_soc")


class TestFieldEncodeIntegration:
    """End-to-end checks for the RDL ``encode`` -> IntEnum pipeline."""

    def test_encode_class_is_exported(self, soc_module):
        """The generated module exposes the per-field IntEnum class."""
        # Naming follows: <register-pybind-name>__<field>_e
        encode_cls_name = "encode_soc__config__baud_rate_e"
        assert hasattr(soc_module, encode_cls_name), (
            f"Expected exported IntEnum {encode_cls_name!r}; "
            f"got: {[n for n in dir(soc_module) if n.endswith('_e')]}"
        )
        enum_cls = getattr(soc_module, encode_cls_name)

        from enum import IntEnum

        assert issubclass(enum_cls, IntEnum)
        names = [m.name for m in enum_cls]
        assert "BAUD_9600" in names
        assert "BAUD_115200" in names
        assert "BAUD_AUTO" in names
        # Member values must match the RDL definition.
        assert int(enum_cls.BAUD_9600) == 0
        assert int(enum_cls.BAUD_115200) == 1
        assert int(enum_cls.BAUD_AUTO) == 2

    def test_field_read_returns_decodable_value(self, soc_module):
        """``field.read()`` produces a FieldValue whose ``.decoded()`` is the enum."""
        soc = soc_module.create()
        soc.attach_master(soc_module.MockMaster())

        enum_cls = soc_module.encode_soc__config__baud_rate_e

        # Write the raw int 1 (= BAUD_115200) and read it back.
        soc.config.baud_rate.write(1)
        result = soc.config.baud_rate.read()

        # Integer behavior preserved.
        assert int(result) == 1
        # FieldValue carries the encode class and ``.decoded()`` returns the
        # enum member. Compare by value/name rather than identity because
        # the exporter writes the runtime module to both ``out/__init__.py``
        # and ``out/encode_soc/__init__.py`` — the import via the package
        # path and any direct ``getattr`` on the module can resolve to
        # distinct class instances even though they describe the same enum.
        decoded = result.decoded()
        assert int(decoded) == int(enum_cls.BAUD_115200)
        assert decoded.name == "BAUD_115200"

    def test_field_write_accepts_enum_member(self, soc_module):
        """Writing an IntEnum member is equivalent to writing its int value."""
        soc = soc_module.create()
        soc.attach_master(soc_module.MockMaster())

        enum_cls = soc_module.encode_soc__config__baud_rate_e

        # Write through the enum member; read back as raw int to verify.
        soc.config.baud_rate.write(enum_cls.BAUD_AUTO)
        assert int(soc.config.baud_rate.read(raw=True)) == 2
        # Round-trip through the typed path too. ``==`` (not ``is``) because
        # the duplicated runtime module (see test above) can yield distinct
        # IntEnum class instances pointing at the same RDL enum.
        decoded = soc.config.baud_rate.read().decoded()
        assert int(decoded) == int(enum_cls.BAUD_AUTO)
        assert decoded.name == "BAUD_AUTO"

    def test_field_choices_lists_enum_members(self, soc_module):
        """``field.choices`` lists the IntEnum members for IDE completion."""
        soc = soc_module.create()
        soc.attach_master(soc_module.MockMaster())

        enum_cls = soc_module.encode_soc__config__baud_rate_e
        choices = soc.config.baud_rate.choices

        assert isinstance(choices, list)
        # Compare by (name, value) tuples rather than identity, because
        # ``soc_module.encode_soc__config__baud_rate_e`` and the class
        # attached to ``choices`` may come from sibling module copies.
        assert [(m.name, int(m)) for m in choices] == [(m.name, int(m)) for m in enum_cls]
        assert len(choices) == 3


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
