from __future__ import annotations

import json

from bs4 import BeautifulSoup

from app.strategies.intl_protocol_index_cafe24 import IntlProtocolIndexCafe24Strategy
from app.strategies.intl_protocol_index_cafe24_v2 import IntlProtocolIndexCafe24V2Strategy


def _option_record(
    *,
    option_value: str,
    is_selling: str = "T",
    is_auto_soldout: str = "F",
    use_stock: bool = True,
    use_soldout: str = "T",
    stock_number: int | None = None,
) -> dict:
    record = {
        "stock_price": "0.00",
        "use_stock": use_stock,
        "use_soldout": use_soldout,
        "is_display": "T",
        "is_selling": is_selling,
        "option_price": 320,
        "option_name": "Size",
        "option_value": option_value,
        "use_stock_original": "T",
        "use_soldout_original": "T",
        "is_auto_soldout": is_auto_soldout,
        "is_mandatory": "T",
    }
    if stock_number is not None:
        record["stock_number"] = stock_number
    return record


def _page(
    *,
    records: dict[str, dict] | None = None,
    options: list[tuple[str, bool]] | None = None,
    sold_out_icon: str = "F",
) -> str:
    stock_js = ""
    if records is not None:
        stock_js = f"var option_stock_data = '{json.dumps(records)}';"
    option_html = ""
    for value, disabled in options or []:
        attr = " disabled" if disabled else ""
        option_html += f'<option value="{value}"{attr}>{value}</option>'
    return (
        "<html><body><script>"
        f"var is_soldout_icon = '{sold_out_icon}';"
        f"{stock_js}"
        "</script>"
        f'<select name="option">{option_html}</select>'
        "</body></html>"
    )


def _variants(html: str, price: float | None = 320.0) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    return IntlProtocolIndexCafe24V2Strategy._extract_variants(soup, price)


def test_new_format_without_stock_number_keeps_variants_available() -> None:
    """Cafe24 не публикует остаток, когда вариант в наличии.

    Отсутствующее поле не должно читаться как нулевой остаток.
    """
    html = _page(
        records={
            "P00000FO000A": _option_record(option_value="1"),
            "P00000FO000B": _option_record(option_value="2"),
        },
        options=[("1", False), ("2", False)],
    )

    variants = _variants(html)

    assert [variant["title"] for variant in variants] == ["1", "2"]
    assert all(variant["available"] for variant in variants)


def test_zero_stock_number_marks_variant_unavailable() -> None:
    """Нулевой остаток Cafe24 публикует явно — такой вариант недоступен."""
    html = _page(
        records={
            "P00000FO000A": _option_record(option_value="1", stock_number=0),
            "P00000FO000B": _option_record(option_value="2"),
        },
        options=[("1", False), ("2", False)],
    )

    variants = _variants(html)

    assert variants[0]["available"] is False
    assert variants[1]["available"] is True


def test_auto_sold_out_variant_is_unavailable() -> None:
    """Автоматическое снятие товара — прямой признак распродажи."""
    html = _page(
        records={
            "P00000FO000A": _option_record(option_value="1", is_auto_soldout="T"),
            "P00000FO000B": _option_record(option_value="2"),
        },
        options=[("1", False), ("2", False)],
    )

    variants = _variants(html)

    assert variants[0]["available"] is False
    assert variants[1]["available"] is True


def test_switched_off_variant_is_unavailable() -> None:
    """Вариант, выключенный в админке, не продаётся."""
    html = _page(
        records={
            "P00000FO000A": _option_record(option_value="1", is_selling="F"),
            "P00000FO000B": _option_record(option_value="2"),
        },
        options=[("1", False), ("2", False)],
    )

    variants = _variants(html)

    assert variants[0]["available"] is False
    assert variants[1]["available"] is True


def test_disabled_option_is_unavailable() -> None:
    """Признак распродажи в самой разметке тоже учитывается."""
    html = _page(
        records={"P00000FO000A": _option_record(option_value="1")},
        options=[("1", True)],
    )

    variants = _variants(html)

    assert variants[0]["available"] is False


def test_sold_out_icon_marks_whole_product_unavailable() -> None:
    """Иконка распродажи на странице закрывает весь товар."""
    html = _page(
        records={
            "P00000FO000A": _option_record(option_value="1"),
            "P00000FO000B": _option_record(option_value="2"),
        },
        options=[("1", False), ("2", False)],
        sold_out_icon="T",
    )

    variants = _variants(html)

    assert all(variant["available"] is False for variant in variants)


def test_product_without_options_follows_global_sold_out() -> None:
    """Товар без опций: наличие задаёт сама страница."""
    available_page = _page(records=None, options=[])
    sold_out_page = _page(records=None, options=[], sold_out_icon="T")

    assert _variants(available_page)[0]["available"] is True
    assert _variants(sold_out_page)[0]["available"] is False


def test_first_version_treated_missing_stock_as_sold_out() -> None:
    """Первая версия читает отсутствующий остаток как ноль.

    Это и было причиной массовой распродажи: стратегия новой версии
    обязана вести себя иначе на тех же данных.
    """
    html = _page(
        records={"P00000FO000A": _option_record(option_value="1")},
        options=[("1", False)],
    )
    soup = BeautifulSoup(html, "html.parser")

    legacy = IntlProtocolIndexCafe24Strategy._extract_variants(soup, 320.0)
    current = IntlProtocolIndexCafe24V2Strategy._extract_variants(soup, 320.0)

    assert legacy[0]["available"] is False
    assert current[0]["available"] is True
