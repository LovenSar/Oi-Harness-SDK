"""知识源适配器：frontmatter、slug 与编号提取等纯解析工具。"""

from .parsing import (
    extract_taxonomy_refs,
    first_heading,
    slugify,
    split_frontmatter,
)

__all__ = [
    "extract_taxonomy_refs",
    "first_heading",
    "slugify",
    "split_frontmatter",
]
