"""The local schema check, and the one promise it makes.

`openai_compat` cannot trust `response_format`: Google's own structured-output
guide says constraints beyond the grammar it compiles are for the caller to
check (ADR-005). So this checker is the thing standing between a provider that
dropped a constraint and a money decision, and the property that makes it
worth standing there is in `test_an_unimplemented_keyword_is_refused_rather_than_skipped`.

Everything else here is the subset of JSON Schema the project actually sends,
one case per keyword, written so that deleting that keyword's branch from
`schema_check.py` fails something.
"""

import pytest
from hypothesis import given, strategies as st

from nivaranam.adapters.schema_check import UnsupportedSchema, problems


def test_a_matching_object_has_no_problems() -> None:
    schema = {
        "type": "object",
        "required": ["a"],
        "additionalProperties": False,
        "properties": {"a": {"type": "string"}},
    }

    assert problems({"a": "yes"}, schema) == []


class TestTheKeywordsWeSend:
    """One per keyword in `_IMPLEMENTED`. Each fails if its branch is removed."""

    def test_a_missing_required_key_is_reported(self) -> None:
        schema = {"type": "object", "required": ["a", "b"], "properties": {}}

        assert len(problems({"a": 1}, schema)) == 1
        assert "'b'" in problems({"a": 1}, schema)[0]

    def test_a_key_the_schema_did_not_ask_for_is_reported(self) -> None:
        """The field `extra_fields` hostile mode adds: `amount_paise`."""
        schema = {"type": "object", "additionalProperties": False, "properties": {"a": {}}}

        assert problems({"a": 1, "amount_paise": 500}, schema) == [
            "$: 'amount_paise' is not an allowed key"
        ]

    def test_a_value_outside_the_enum_is_reported(self) -> None:
        schema = {"enum": ["not_delivered", "other"], "type": "string"}

        assert problems("full_refund_approved", schema)

    def test_the_wrong_type_is_reported_and_stops_the_descent(self) -> None:
        """A string where an object belongs must not then be read as an object."""
        schema = {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}}

        found = problems("not an object at all", schema)
        assert len(found) == 1
        assert "object" in found[0]

    def test_a_boolean_is_not_an_integer_here(self) -> None:
        """`True` is an `int` in Python, and a provider sending one is a real mistake."""
        assert problems(True, {"type": "integer"})
        assert problems(1, {"type": "boolean"})
        assert problems(True, {"type": "boolean"}) == []

    def test_a_float_is_not_an_integer(self) -> None:
        assert problems(1.5, {"type": "integer"})
        assert problems(1.5, {"type": "number"}) == []

    def test_a_string_longer_than_maxlength_is_reported(self) -> None:
        """The constraint Google's guide names first as one to check yourself."""
        assert problems("abcd", {"type": "string", "maxLength": 3})
        assert problems("abc", {"type": "string", "maxLength": 3}) == []

    def test_minlength_is_reported(self) -> None:
        assert problems("", {"type": "string", "minLength": 1})

    def test_array_bounds_are_reported(self) -> None:
        assert problems([1, 2, 3], {"type": "array", "maxItems": 2})
        assert problems([], {"type": "array", "minItems": 1})

    def test_a_repeated_item_is_reported_when_uniqueness_was_asked_for(self) -> None:
        assert problems(["L1", "L1"], {"type": "array", "uniqueItems": True})
        assert problems(["L1", "L2"], {"type": "array", "uniqueItems": True}) == []

    def test_every_item_of_an_array_is_checked(self) -> None:
        schema = {"type": "array", "items": {"type": "string"}}

        found = problems(["ok", 7, "fine", None], schema)
        assert len(found) == 2
        assert "$[1]" in found[0] and "$[3]" in found[1]

    def test_numeric_bounds_are_reported(self) -> None:
        assert problems(5, {"type": "integer", "minimum": 10})
        assert problems(5, {"type": "integer", "maximum": 1})
        assert problems(5, {"type": "integer", "exclusiveMinimum": 5})
        assert problems(5, {"type": "integer", "exclusiveMaximum": 5})
        assert problems(5, {"type": "integer", "minimum": 5, "maximum": 5}) == []

    def test_a_union_is_satisfied_by_any_branch_and_by_no_other_value(self) -> None:
        """Pydantic writes `str | None` this way."""
        schema = {"anyOf": [{"type": "string"}, {"type": "null"}]}

        assert problems("ORD-1", schema) == []
        assert problems(None, schema) == []
        assert problems(7, schema)

    def test_a_const_is_reported(self) -> None:
        assert problems("b", {"const": "a"})

    def test_a_local_reference_is_followed(self) -> None:
        schema = {
            "$defs": {"Claim": {"type": "string", "enum": ["a", "b"]}},
            "type": "object",
            "properties": {"claim": {"$ref": "#/$defs/Claim"}},
        }

        assert problems({"claim": "a"}, schema) == []
        assert problems({"claim": "z"}, schema)

    def test_annotations_constrain_nothing(self) -> None:
        schema = {"type": "string", "title": "A", "description": "B", "default": "C"}

        assert problems("anything", schema) == []


class TestWhatItRefusesToGuessAbout:
    """The design decision, as tests.

    A checker that skipped a keyword it did not implement would answer "no
    problems" for output that violated it -- the same answer it gives for
    output it checked. Silence has to mean checked.
    """

    def test_an_unimplemented_keyword_is_refused_rather_than_skipped(self) -> None:
        with pytest.raises(UnsupportedSchema, match="does not implement"):
            problems({"a": 1}, {"type": "object", "patternProperties": {"^a": {}}})

    def test_the_refusal_names_the_keyword_and_where_to_fix_it(self) -> None:
        with pytest.raises(UnsupportedSchema) as raised:
            problems("x", {"type": "string", "pattern": "^x$"})

        assert "pattern" in str(raised.value)
        assert "schema_check.py" in str(raised.value)

    def test_an_unimplemented_keyword_deep_inside_is_still_refused(self) -> None:
        schema = {
            "type": "object",
            "properties": {"lines": {"type": "array", "items": {"format": "uuid"}}},
        }

        with pytest.raises(UnsupportedSchema):
            problems({"lines": ["L1"]}, schema)

    def test_a_remote_reference_is_refused(self) -> None:
        with pytest.raises(UnsupportedSchema, match="local"):
            problems({}, {"$ref": "https://example.invalid/schema.json"})

    def test_a_reference_that_does_not_resolve_is_refused(self) -> None:
        with pytest.raises(UnsupportedSchema, match="does not resolve"):
            problems({}, {"$ref": "#/$defs/Missing", "$defs": {}})

    def test_an_unknown_type_name_is_refused(self) -> None:
        with pytest.raises(UnsupportedSchema, match="unknown type"):
            problems(1, {"type": "integerish"})


class TestTheSchemaWeActuallySend:
    """`single_pass`'s own schema, checked against itself.

    The schema the model is given and the type the answer is parsed into must
    agree, or one of them is decoration. Here they are checked against each
    other on the same values.
    """

    def test_the_real_schema_accepts_a_well_formed_answer(self) -> None:
        from nivaranam.adapters.single_pass import output_schema

        answer = {
            "claim_type": "not_delivered",
            "line_item_ids": ["L1"],
            "contradiction": False,
            "needs_human": False,
            "summary": "never arrived",
        }

        assert problems(answer, output_schema()) == []

    @pytest.mark.parametrize(
        ("change", "why"),
        [
            ({"claim_type": "full_refund_approved"}, "a ninth claim type"),
            ({"contradiction": "no"}, "a boolean sent as a string"),
            ({"line_item_ids": "L1"}, "a list sent as a string"),
            ({"amount_paise": 500}, "a field the port refuses to carry"),
        ],
    )
    def test_the_real_schema_rejects_what_a_hostile_model_would_send(
        self, change: dict[str, object], why: str
    ) -> None:
        from nivaranam.adapters.single_pass import output_schema

        answer = {
            "claim_type": "not_delivered",
            "line_item_ids": ["L1"],
            "contradiction": False,
            "needs_human": False,
            "summary": "",
        }
        answer.update(change)

        assert problems(answer, output_schema()), why

    def test_the_real_schema_is_flat_enough_for_the_endpoint_to_compile(self) -> None:
        """Google's guide names nesting and branching as what breaks a schema.

        `$ref`, `$defs` and `anyOf` are the three it calls out, and
        `output_schema()` inlines the first two away. A schema the provider
        rejects with `400 INVALID_ARGUMENT` is not a schema that was enforced.
        """
        import json

        from nivaranam.adapters.single_pass import output_schema

        document = json.dumps(output_schema())
        assert "$ref" not in document
        assert "$defs" not in document
        assert "anyOf" not in document

    def test_the_real_schema_sends_no_internal_notes_to_a_provider(self) -> None:
        """Pydantic fills `description` from docstrings written for maintainers."""
        import json

        from nivaranam.adapters.single_pass import output_schema

        document = json.dumps(output_schema())
        assert "description" not in document
        assert "policy/" not in document


@given(
    st.recursive(
        st.none() | st.booleans() | st.integers() | st.text() | st.floats(allow_nan=False),
        lambda children: st.lists(children, max_size=4)
        | st.dictionaries(st.text(max_size=5), children, max_size=4),
        max_leaves=12,
    )
)
def test_no_input_makes_the_checker_raise_something_other_than_unsupported(
    value: object,
) -> None:
    """A checker that crashed on odd input would turn a bad answer into a 500.

    The provider's reply is arbitrary JSON. The only exception this file is
    allowed to produce is `UnsupportedSchema`, which is about the schema and
    not the data; anything the data does must come back as a list of problems.
    """
    schema = {
        "type": "object",
        "required": ["claim_type"],
        "additionalProperties": False,
        "properties": {
            "claim_type": {"type": "string", "enum": ["a"]},
            "lines": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
        },
    }

    assert isinstance(problems(value, schema), list)
