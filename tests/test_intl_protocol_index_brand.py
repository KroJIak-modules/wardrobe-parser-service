from app.strategies.intl_protocol_index_cafe24 import IntlProtocolIndexCafe24Strategy


def _strategy_with_page(monkeypatch, html: str) -> IntlProtocolIndexCafe24Strategy:
    class Response:
        text = html

        def raise_for_status(self) -> None:
            return None

    monkeypatch.setattr(
        'app.strategies.intl_protocol_index_cafe24.requests.get',
        lambda *_args, **_kwargs: Response(),
    )
    return IntlProtocolIndexCafe24Strategy()


def test_cafe24_brand_defaults_to_protocol_index(monkeypatch) -> None:
    strategy = _strategy_with_page(monkeypatch, '<meta property="og:title" content="Layered Thermal Jersey" />')

    mapped = strategy._fetch_one(
        'https://protocolindex.cafe24.com/shop2/product/layered-thermal-jersey-black/32/',
        10,
        None,
    )

    assert mapped['designer'] == 'PROTOCOL INDEX'


def test_cafe24_brand_comes_from_source_config(monkeypatch) -> None:
    strategy = _strategy_with_page(monkeypatch, '<meta property="og:title" content="Layered Thermal Jersey" />')

    mapped = strategy._fetch_one(
        'https://protocolindex.cafe24.com/shop2/product/layered-thermal-jersey-black/32/',
        10,
        None,
        'PROTOCOL INDEX',
    )

    assert mapped['designer'] == 'PROTOCOL INDEX'


def test_cafe24_brand_is_resolved_from_source_config() -> None:
    assert IntlProtocolIndexCafe24Strategy._resolve_brand({}) == 'PROTOCOL INDEX'
    assert IntlProtocolIndexCafe24Strategy._resolve_brand({'brand': '  '}) == 'PROTOCOL INDEX'
    assert IntlProtocolIndexCafe24Strategy._resolve_brand({'brand': 'PROTOCOL INDEX'}) == 'PROTOCOL INDEX'
    assert IntlProtocolIndexCafe24Strategy._resolve_brand({'brand': 'Other Brand'}) == 'Other Brand'
