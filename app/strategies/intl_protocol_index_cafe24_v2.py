from __future__ import annotations

import re

from bs4 import BeautifulSoup

from app.strategies.intl_protocol_index_cafe24 import IntlProtocolIndexCafe24Strategy


class IntlProtocolIndexCafe24V2Strategy(IntlProtocolIndexCafe24Strategy):
    """Protocol Index на новом формате страниц Cafe24.

    Cafe24 публикует числовой остаток варианта в поле stock_number только
    тогда, когда остаток обнулился. У вариантов, которые в наличии, поля
    нет вовсе. Прежняя стратегия читала отсутствующее поле как ноль и
    объявляла весь товар распроданным.

    Теперь отсутствие поля означает «данных о нулевом остатке нет», а не
    «остаток нулевой». Признаками недоступности служат:
      - is_selling = F — вариант выключен в админке;
      - is_auto_soldout = T — товар снят автоматически, остаток кончился;
      - stock_number = 0 при складском учёте — остаток обнулился;
      - признаки разметки: disabled у option и текстовые маркеры распродажи.

    Поле use_soldout означает не «распродано», а режим показа «sold out»
    вместо остатка, поэтому признаком недоступности оно не является.
    """

    name = "intl_protocol_index_cafe24_v2"

    _SOLD_OUT_ICON_PATTERN = re.compile(r"var\s+is_soldout_icon\s*=\s*'(?P<value>[A-Za-z])';")

    @classmethod
    def _variant_available_from_stock(cls, *, option_title: str, stock_map: dict[str, dict]) -> bool | None:
        """Наличие варианта по данным Cafe24.

        None — данных нет, наличие определяется разметкой страницы.
        """
        item = stock_map.get(str(option_title).strip())
        if not isinstance(item, dict):
            return None

        if cls._flag(item, "is_selling") == "F":
            return False
        if cls._flag(item, "is_auto_soldout") == "T":
            return False

        stock_number = cls._stock_number(item)
        if stock_number is None:
            # Cafe24 отдаёт остаток только когда он обнулился, поэтому
            # отсутствие поля — это не ноль.
            return True
        if not item.get("use_stock"):
            return True
        return stock_number > 0

    @classmethod
    def _stock_number(cls, item: dict) -> int | None:
        raw = item.get("stock_number")
        if raw is None:
            return None
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _flag(item: dict, name: str) -> str:
        return str(item.get(name) or "").strip().upper()

    @classmethod
    def _is_globally_sold_out(cls, soup: BeautifulSoup) -> bool:
        """Товар распродан целиком.

        Cafe24 помечает такую страницу фразой «item is out of stock»
        и иконкой распродажи is_soldout_icon.
        """
        text = soup.get_text(" ", strip=True).lower()
        if "item is out of stock" in text:
            return True
        match = cls._SOLD_OUT_ICON_PATTERN.search(str(soup))
        return bool(match and match.group("value").upper() == "T")
