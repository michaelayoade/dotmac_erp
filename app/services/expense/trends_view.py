"""Presentation of the existing category report on the expense trends page."""

from collections.abc import Mapping
from decimal import Decimal
from urllib.parse import urlencode


def build_trends_category_view(report: dict, params: Mapping[str, str]) -> dict:
    """Group chart bars and page rows without changing reporting calculations."""
    limit = params.get("category_limit", "10")
    if limit not in {"10", "20", "all"}:
        limit = "10"
    search = params.get("category_search", "").strip()
    sort = "name" if params.get("category_sort") == "name" else "amount"
    categories = sorted(
        report["categories"],
        key=lambda row: (
            -row["claimed_amount"],
            row["category_name"].casefold(),
            str(row["category_id"]),
        ),
    )
    cutoff = len(categories) if limit == "all" else int(limit)
    remaining = categories[cutoff:]
    scope = "other" if params.get("category_scope") == "other" and remaining else "all"
    expanded = (
        params.get("category_details") == "open"
        or scope == "other"
        or bool(search)
        or sort == "name"
    )
    query = {
        "start_date": report["start_date"].isoformat(),
        "end_date": report["end_date"].isoformat(),
        "category_limit": limit,
        "category_search": search,
        "category_sort": sort,
        "category_scope": scope,
        "category_details": "open" if expanded else "closed",
    }

    def view_url(**changes: str | int) -> str:
        return "/expense/reports/trends?" + urlencode(query | changes)

    bars = [dict(row, is_other=False) for row in categories[:cutoff]]
    if remaining:
        bars.append(
            {
                "category_name": f"Other · {len(remaining)} categories",
                "claimed_amount": sum(
                    (row["claimed_amount"] for row in remaining), Decimal("0")
                ),
                "percentage": sum(
                    (row["percentage"] for row in remaining), Decimal("0")
                ),
                "is_other": True,
            }
        )
    maximum = max((row["claimed_amount"] for row in bars), default=Decimal("0"))
    for bar in bars:
        bar["width_pct"] = (
            max(Decimal("0"), bar["claimed_amount"] / maximum * 100)
            if maximum > 0
            else Decimal("0")
        )

    rows = [
        row
        for row in (remaining if scope == "other" else categories)
        if search.casefold() in row["category_name"].casefold()
    ]
    if sort == "name":
        rows.sort(
            key=lambda row: (row["category_name"].casefold(), str(row["category_id"]))
        )
    page_size = 10
    total_pages = max(1, (len(rows) + page_size - 1) // page_size)
    try:
        page = min(total_pages, max(1, int(params.get("category_page", "1"))))
    except ValueError:
        page = 1
    offset = (page - 1) * page_size
    return {
        "limit": limit,
        "search": search,
        "sort": sort,
        "scope": scope,
        "expanded": expanded or page > 1,
        "bars": bars,
        "category_count": len(categories),
        "remaining_count": len(remaining),
        "rows": rows[offset : offset + page_size],
        "row_count": len(rows),
        "first_row": offset + 1 if rows else 0,
        "last_row": min(offset + page_size, len(rows)),
        "page": page,
        "total_pages": total_pages,
        "previous_url": view_url(category_page=page - 1, category_details="open"),
        "next_url": view_url(category_page=page + 1, category_details="open"),
        "other_url": view_url(
            category_scope="other", category_search="", category_details="open"
        ),
        "reset_url": view_url(
            category_scope="all", category_search="", category_details="open"
        ),
        "limit_options": [
            {
                "value": value,
                "label": f"All ({len(categories)})"
                if value == "all"
                else f"Top {value}",
                "url": view_url(category_limit=value, category_scope="all"),
            }
            for value in ("10", "20", "all")
        ],
    }
