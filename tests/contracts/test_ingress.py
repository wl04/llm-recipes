import pytest

from llm_recipes.domain.contracts import Problem
from llm_recipes.domain.json_input import document, fields, positive_integer


@pytest.mark.parametrize(
    "raw",
    [b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}', b"[]", b"\xff", b"[" * 5000],
)
def test_document_rejects_unsafe_json_at_boundary(raw: bytes) -> None:
    with pytest.raises(Problem):
        document(raw)


def test_document_rejects_large_input_before_decoding() -> None:
    with pytest.raises(Problem):
        document(b'{"a":1}', limit=5)


@pytest.mark.parametrize("size", [True, "1", 0, -1, 2.5])
def test_integer_refuses_coercion_in_nested_shards(size: object) -> None:
    with pytest.raises(Problem, match=r"files\[1\].size"):
        positive_integer(size, "files[1].size")


def test_fields_omits_secrets_from_unexpected_key_errors() -> None:
    with pytest.raises(Problem) as failure:
        fields({"secret": "password"}, {"path"}, "files[0]")

    assert "secret" not in str(failure.value)
    assert "password" not in str(failure.value)
