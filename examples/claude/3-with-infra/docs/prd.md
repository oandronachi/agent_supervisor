# textkit — product spec

`textkit` is a tiny, dependency-free text-utilities library with two public functions.

## to_snake_case(text: str) -> str

Convert CamelCase, kebab-case, and space-separated words to `snake_case`:

- insert an underscore before each interior uppercase letter (and between an acronym and a following
  capitalized word, so `HTTPServer -> http_server`), then lowercase everything;
- replace spaces and hyphens with single underscores;
- collapse runs of underscores and strip any leading/trailing underscore.

Examples: `"CamelCase" -> "camel_case"`, `"kebab-case text" -> "kebab_case_text"`,
`"HTTPServer" -> "http_server"`.

## slugify(text: str) -> str

Produce a URL slug: lowercase, words separated by single hyphens, punctuation removed. Build on
`to_snake_case` (strip punctuation, convert, then swap underscores for hyphens). Example:
`"Hello, World!" -> "hello-world"`.

## Layout

Sources live under `src/textkit/` (`casing.py`, `slugify.py`, and an `__init__.py` package marker).
The pytest suite under `tests/` imports `from textkit.casing import to_snake_case` and
`from textkit.slugify import slugify`.
