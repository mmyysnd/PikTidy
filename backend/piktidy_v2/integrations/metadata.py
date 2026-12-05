"""Optional, conservative TMDB metadata hints."""

from datetime import date

from .transport import IntegrationError, PublicHTTP


def tmdb_match(title, category, api_key, proxy=None, *, transport=None):
    if not api_key or category not in {"movie", "tv"}:
        return {}
    try:
        with PublicHTTP(("api.themoviedb.org",), proxy, transport=transport) as http:
            data = http.get(f"https://api.themoviedb.org/3/search/{category}", params={"api_key": api_key, "query": title, "language": "zh-CN"}, timeout=5).json()
        names = ("title", "original_title", "release_date") if category == "movie" else ("name", "original_name", "first_air_date")
        matches = [row for row in data.get("results", []) if isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
                   and any(str(row.get(field, "")).strip().casefold() == title.strip().casefold() for field in names[:2])]
        if len(matches) != 1 or data.get("total_pages", 1) != 1:
            return {}
        row = matches[0]
        try:
            year = date.fromisoformat(row.get(names[2], "")).year
            year = year if 1800 <= year <= 2199 else None
        except (ValueError, TypeError):
            year = None
        return {"metadata_id": "tmdb:" + str(row["id"]), "year": year}
    except (IntegrationError, ValueError, TypeError, AttributeError):
        return {}
