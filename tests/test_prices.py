from distillation_kol.analytics.prices import level_bounds, resolve_symbol


def test_resolve_symbol_tickers_and_groups():
    assert resolve_symbol("NVDA") == "NVDA"
    assert resolve_symbol("SPCX") == "SPCX"          # SpaceX (normalized upstream)
    assert resolve_symbol("标普500") == "SPY"         # broad-market group -> ETF
    assert resolve_symbol("纳斯达克") == "QQQ"
    assert resolve_symbol("半导体") == "SOXX"


def test_resolve_symbol_unresolvable():
    assert resolve_symbol("四大科技") is None
    assert resolve_symbol("大盘") is None
    assert resolve_symbol("这是一句话不是代码") is None
    assert resolve_symbol("") is None


def test_level_bounds():
    assert level_bounds("206-216") == (206.0, 216.0)
    assert level_bounds("268到300") == (268.0, 300.0)
    assert level_bounds("175") == (175.0, 175.0)
    assert level_bounds("47.50") == (47.5, 47.5)
    assert level_bounds("no numbers") is None
