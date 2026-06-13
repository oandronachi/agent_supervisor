"""URL slug helper, built on textkit.casing.to_snake_case (see docs/prd.md)."""
import re

from textkit.casing import to_snake_case


def slugify(text: str) -> str:
    """Lowercase, hyphen-separated, punctuation-free slug. "Hello, World!" -> "hello-world"."""
    cleaned = re.sub(r"[^\w\s-]", "", text)   # drop punctuation, keep word chars / spaces / hyphens
    return to_snake_case(cleaned).replace("_", "-")
