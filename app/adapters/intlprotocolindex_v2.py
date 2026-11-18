from __future__ import annotations

from app.adapters.intlprotocolindex_v1 import IntlprotocolindexV1Adapter


class IntlprotocolindexV2Adapter(IntlprotocolindexV1Adapter):
    """Protocol Index на новом формате страниц Cafe24.

    Отличие от первой версии — только стратегия разбора наличия: она
    читает остатки по правилам, которым Cafe24 стал следовать в ноябре
    2026 года.
    """

    adapter_key = "intlprotocolindex__v2"
    allowed_strategies = ("intl_protocol_index_cafe24_v2",)
