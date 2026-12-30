import copy

from bounded_cache import BoundedDict


def test_drops_least_recently_used():
    d = BoundedDict(3)
    for k in "abc":
        d[k] = k
    assert d["a"] == "a"                 # a is now the most recent
    d["d"] = "d"
    assert list(d) == ["c", "a", "d"]
    assert "b" not in d and len(d) == 3
    assert d.get("zz") is None and d.get("c") == "c"
    d["e"] = 1
    assert "a" not in d                  # c was read by get, so a was the oldest


def test_dict_methods_still_work():
    d = BoundedDict(2)
    assert d.setdefault("x", []) == [] and d.setdefault("x", [1]) == []
    assert d.pop("x") == [] and d.pop("x", None) is None
    d.update({"a": 1, "b": 2, "c": 3})
    assert len(d) == 2 and "a" not in d
    assert copy.copy(d).maxsize == 2 and isinstance(d, dict)


def test_caches_are_bounded():
    import doc_module, ppt_module, ppt_wizard, mail_calendar
    for cache in (ppt_module._cache, ppt_wizard._flows, doc_module._cache, mail_calendar._email_body_cache):
        assert isinstance(cache, BoundedDict)
