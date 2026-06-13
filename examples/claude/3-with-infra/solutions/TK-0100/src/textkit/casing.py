"""snake_case conversion (see docs/prd.md)."""
import re


def to_snake_case(text: str) -> str:
    """Convert CamelCase / kebab-case / space-separated text to snake_case.

    "CamelCase" -> "camel_case", "kebab-case text" -> "kebab_case_text", "HTTPServer" -> "http_server".
    """
    s = text.replace("-", " ")
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", s)      # camelCase boundary: aB -> a_B
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", s)    # acronym boundary: HTTPServer -> HTTP_Server
    s = re.sub(r"\s+", "_", s.strip())                 # spaces -> underscores
    s = re.sub(r"_+", "_", s)                          # collapse runs
    return s.strip("_").lower()
