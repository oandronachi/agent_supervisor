# textkit — product spec

`textkit` is a tiny, dependency-free text-utilities library. Two public functions, exposed at the
package top level (`textkit/__init__.py`).

## to_snake_case(text: str) -> str

Convert CamelCase, kebab-case, and space-separated words to `snake_case`:

- insert an underscore before each interior uppercase letter, then lowercase everything;
- replace spaces and hyphens with single underscores;
- collapse runs of underscores and strip any leading/trailing underscore.

Examples: `"CamelCase" -> "camel_case"`, `"kebab-case text" -> "kebab_case_text"`,
`"HTTPServer" -> "http_server"`.

## slugify(text: str) -> str

Produce a URL slug: lowercase, words separated by single hyphens, punctuation removed. Build on
`to_snake_case` (convert, then swap underscores for hyphens). Example: `"Hello, World!" -> "hello-world"`.

## Packaging

`textkit/__init__.py` re-exports `to_snake_case` (from `casing`) and `slugify` (from `slugify`) so
callers can `from textkit import to_snake_case, slugify`.
