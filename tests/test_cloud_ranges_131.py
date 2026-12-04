"""复核 1.3.1：云控能下发的数值不能超出本地读设置时的范围，否则每次启动被改回去还记警告。"""

from lolhex import cloudsettings
from lolhex.config import _RANGES

PROBES = [-1, 0, 0.05, 0.1, 0.5, 1, 3, 10, 50, 60, 90, 100, 120, 600, 720, 800, 900, 1000, 3600,
          5000, 7200, 10000, 86400, 100000, 200000]


def test_cloud_values_fit_local_ranges():
    bad = []
    for name, (lo, hi) in _RANGES.items():
        check = cloudsettings.SPEC.get(name)
        if check is None:
            continue
        for v in PROBES:
            for x in (v, int(v)) if float(v).is_integer() else (v,):
                if check(x) is not None and not lo <= x <= hi:
                    bad.append((name, x))
    assert bad == []
