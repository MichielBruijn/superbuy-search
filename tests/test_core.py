"""Draaien: uv run python tests/test_core.py"""

import json

from superbuy_search.core import SearchError, parse_closed


def res(plats):
    return {"ok": True, "body": json.dumps({"data": {"productSearchPlatform": {"platformList": plats}}})}


assert parse_closed(res([{"value": "TB", "isOpen": 1}, {"value": "XY", "isOpen": 0}, {"value": "JD", "isOpen": 0}])) == {"xianyu"}
assert parse_closed(res([{"value": "XY", "isOpen": 1}])) == set()
for bad in ({"ok": False, "error": "x"}, {"ok": True, "body": "<html>"}, {"ok": True, "body": '{"data": null}'}):
    try:
        parse_closed(bad)
    except SearchError:
        continue
    raise AssertionError(bad)
print("ok")
