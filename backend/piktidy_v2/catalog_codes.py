"""Catalogue spelling used for search, separate from internal dedup keys."""
from __future__ import annotations

import re
import unicodedata

from .domain import code_key


_TOKEN = re.compile(r"(?<![A-Z0-9])(?:FC2[ _‐‑‒–—−-]+PPV[ _‐‑‒–—−-]*\d{1,12}|[A-Z]{2,12}[ _‐‑‒–—−-]*\d{1,12})(?![A-Z0-9])", re.I)


def code_search_terms(code, originals=()):
    """Prefer the exact code spelling; add separatorless and observed spelling variants."""
    canonical = unicodedata.normalize("NFKC", str(code or "")).strip()
    if not canonical:
        return []
    key = code_key(canonical)
    terms = [canonical]
    compact = re.sub(r"[\s._‐‑‒–—−-]+", "", canonical)
    if compact and compact != canonical:
        terms.append(compact)
    for value in originals:
        if not isinstance(value, str):
            continue
        for match in _TOKEN.finditer(unicodedata.normalize("NFKC", value)):
            token = re.sub(r"[\s._‐‑‒–—−-]+", "-", match[0].strip())
            if code_key(token) == key:
                terms.append(token)
                variant = token.replace("-", "")
                if variant != token:
                    terms.append(variant)
    return list(dict.fromkeys(terms))
