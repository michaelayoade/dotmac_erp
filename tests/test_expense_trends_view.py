"""Category chart grouping, pagination and stable report URLs."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

from app.services.expense.trends_view import build_trends_category_view


def category_report(count=53):
    rows = [
        {
            "category_id": UUID(int=i + 1),
            "category_name": f"Category {i + 1:02}",
            "category_code": f"CAT-{i + 1:02}",
            "item_count": i + 1,
            "claimed_amount": Decimal(count - i) * 100,
        }
        for i in range(count)
    ]
    total = sum((row["claimed_amount"] for row in rows), Decimal("0"))
    for row in rows:
        row["percentage"] = (
            row["claimed_amount"] / total * 100 if total else Decimal("0")
        )
    return {
        "start_date": date(2026, 1, 20),
        "end_date": date(2026, 2, 10),
        "categories": rows,
        "total_claimed": total,
    }


@pytest.mark.parametrize(
    "limit,individual_count", [("10", 10), ("20", 20), ("all", 53)]
)
def test_chart_accounts_for_every_category_without_mutating_report(
    limit, individual_count
):
    report = category_report()
    original = deepcopy(report)
    view = build_trends_category_view(report, {"category_limit": limit})

    individual = [bar for bar in view["bars"] if not bar["is_other"]]
    assert len(individual) == individual_count
    assert sum(bar["claimed_amount"] for bar in view["bars"]) == report["total_claimed"]
    assert sum(bar["percentage"] for bar in view["bars"]) == pytest.approx(
        Decimal("100")
    )
    assert max(bar["width_pct"] for bar in view["bars"]) == 100
    if limit != "all":
        other = view["bars"][-1]
        assert other["is_other"]
        assert other["category_name"] == f"Other · {53 - individual_count} categories"
    assert report == original


def test_other_drilldown_and_pagination_keep_period_and_scope():
    report = category_report()
    initial = build_trends_category_view(report, {})
    assert initial["expanded"] is False
    query = {
        key: values[0]
        for key, values in parse_qs(urlsplit(initial["other_url"]).query).items()
    }
    assert query["start_date"] == "2026-01-20"
    assert query["end_date"] == "2026-02-10"
    other = build_trends_category_view(report, query)
    assert other["expanded"] is True
    assert other["row_count"] == 43
    assert other["rows"][0]["category_name"] == "Category 11"
    next_query = {
        key: values[0]
        for key, values in parse_qs(urlsplit(other["next_url"]).query).items()
    }
    assert next_query["category_scope"] == "other"
    assert next_query["category_page"] == "2"
    next_page = build_trends_category_view(report, next_query)
    assert next_page["rows"][0]["category_name"] == "Category 21"
    assert (next_page["first_row"], next_page["last_row"]) == (11, 20)


def test_search_sort_and_paging_do_not_change_chart_or_percentages():
    report = category_report()
    # Reverse the name order so name and amount sorting differ.
    for index, row in enumerate(report["categories"]):
        row["category_name"] = f"Category {53 - index:02}"
    view = build_trends_category_view(
        report,
        {
            "category_search": "CATEGORY 0",
            "category_sort": "name",
            "category_page": "2",
        },
    )
    assert view["row_count"] == 9
    assert view["page"] == 1
    assert view["rows"][0]["category_name"] == "Category 01"
    assert view["rows"][0]["percentage"] == report["categories"][-1]["percentage"]
    assert len(view["bars"]) == 11
    assert view["bars"][0]["category_name"] == "Category 53"
    assert sum(bar["claimed_amount"] for bar in view["bars"]) == report["total_claimed"]


@pytest.mark.parametrize("page", ["bad", "0", "-2", "999999"])
def test_invalid_controls_are_normalized(page):
    view = build_trends_category_view(
        category_report(3),
        {
            "category_limit": "9999",
            "category_scope": "other",
            "category_sort": "invalid",
            "category_page": page,
        },
    )
    assert view["limit"] == "10"
    assert view["scope"] == "all"
    assert view["sort"] == "amount"
    assert view["page"] == 1
    assert len(view["bars"]) == 3


def test_empty_and_zero_amount_reports():
    empty = build_trends_category_view(category_report(0), {})
    assert empty["bars"] == empty["rows"] == []
    assert empty["first_row"] == empty["last_row"] == 0
    report = category_report(1)
    report["categories"][0].update(claimed_amount=Decimal("0"), percentage=Decimal("0"))
    zero = build_trends_category_view(report, {})
    assert zero["bars"][0]["width_pct"] == 0


def test_search_is_encoded_in_links():
    search = 'Meals & <script>"'
    view = build_trends_category_view(category_report(), {"category_search": search})
    parsed = parse_qs(urlsplit(view["next_url"]).query)
    assert parsed["category_search"] == [search]
    assert "<script>" not in view["next_url"]


def test_tied_amounts_have_stable_name_order():
    report = category_report(3)
    for row in report["categories"]:
        row["claimed_amount"] = Decimal("100")
    report["categories"].reverse()
    view = build_trends_category_view(report, {})
    assert [row["category_name"] for row in view["rows"]] == [
        "Category 01",
        "Category 02",
        "Category 03",
    ]
