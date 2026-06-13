"""The acceptance suite for textkit. Seeded into the build repo by the runner and executed in a clean
checkout to validate each candidate. Plain pytest-style functions (also runnable by run_tests.py's
built-in fallback)."""
from textkit.casing import to_snake_case
from textkit.slugify import slugify


def test_camel_case():
    assert to_snake_case("CamelCase") == "camel_case"


def test_kebab_and_spaces():
    assert to_snake_case("kebab-case text") == "kebab_case_text"


def test_acronym_then_word():
    assert to_snake_case("HTTPServer") == "http_server"


def test_slugify_basic():
    assert slugify("Hello, World!") == "hello-world"


def test_slugify_reuses_snake_case():
    assert slugify("CamelCase Words") == "camel-case-words"
