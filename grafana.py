"""Grafana 대시보드 패널 값을 덱 칸으로 (모니터링 페이지).

config.json 의 grafana:
  url, user, password : Grafana 주소와 로그인 (로컬 docker 기본 admin/admin)
  vars                : 패널 쿼리 속 $변수 값 (예: {"project": "...", "datasource": "gcp-monitoring"})
  range               : 조회 범위 (기본 now-1h)
  open                : 칸을 눌렀을 때 열 대시보드 경로 (예: /d/sumthing-cloud-run/x)
  services            : 가운데 버튼으로 돌려 볼 서비스 [{"name": "백엔드", "svc": "backend-prod"}, ...]
                        칸 series 의 {svc} 가 지금 서비스로 바뀐다 ({svc} 없는 칸은 늘 같음, 예: DB)
  tiles               : 칸 목록 (최대 10). 각 칸
      label, dashboard(uid), panel(제목), series(시리즈 이름에 들어간 글자),
      agg(last|sum|max, 기본 last), scale(곱할 값), unit, pct(0~1 → %), warn(넘으면 빨강)

대시보드 JSON 의 패널 쿼리를 그대로 /api/ds/query 로 보내므로, 대시보드를 고치면 덱도 따라간다.
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass

from config import CFG

GF: dict = CFG.get("grafana") or {}
ON = bool(GF.get("tiles"))
SERVICES: list[dict] = GF.get("services") or [{"name": "", "svc": ""}]
URL = GF.get("url", "http://localhost:3001").rstrip("/")


@dataclass
class Tile:
    label: str
    value: float | None
    text: str
    warn: bool
    ratio: float | None


def _req(path: str, body: dict | None = None) -> dict:
    auth = base64.b64encode(f"{GF.get('user', 'admin')}:{GF.get('password', 'admin')}".encode()).decode()
    r = urllib.request.Request(URL + path, json.dumps(body).encode() if body else None,
                               {"Content-Type": "application/json", "Authorization": "Basic " + auth})
    with urllib.request.urlopen(r, timeout=20) as f:
        return json.load(f)


def _fill(obj):
    """쿼리 속 $var / ${var} 를 config vars 로 바꾼다."""
    s = json.dumps(obj)
    for k, v in (GF.get("vars") or {}).items():
        s = re.sub(r"\$\{" + k + r"\}|\$" + k + r"\b", v, s)
    return json.loads(s)


_dash: dict[str, dict] = {}  # ponytail: 대시보드 JSON 은 켜는 동안 한 번만 읽는다. 대시보드를 고치면 덱 재시작


def _series(dash_uid: str, panel_title: str) -> dict[str, list]:
    """패널의 모든 쿼리를 돌려 {시리즈 이름: 값 목록}."""
    if dash_uid not in _dash:
        _dash[dash_uid] = _req(f"/api/dashboards/uid/{dash_uid}")["dashboard"]
    panel = next(p for p in _dash[dash_uid]["panels"] if p.get("title") == panel_title)
    queries = [{**t, "refId": t.get("refId") or f"Q{i}", "maxDataPoints": 60} for i, t in enumerate(panel["targets"])]
    res = _req("/api/ds/query", _fill({"from": GF.get("range", "now-1h"), "to": "now", "queries": queries}))
    out = {}
    for r in res["results"].values():
        for fr in r.get("frames", []):
            f = fr["schema"]["fields"][1]
            out[f.get("config", {}).get("displayNameFromDS") or f.get("name", "")] = fr["data"]["values"][1]
    return out


def _value(vals: list, agg: str) -> float | None:
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return sum(vals) if agg == "sum" else max(vals) if agg == "max" else vals[-1]


def collect(service: int = 0) -> list[Tile] | None:
    """칸 값들 (service = SERVICES 순번). Grafana 에 닿지 않으면 None."""
    svc = SERVICES[service % len(SERVICES)]["svc"]
    cache: dict[tuple, dict] = {}
    tiles = []
    for spec in GF.get("tiles", [])[:10]:
        key = (spec["dashboard"], spec["panel"])
        try:
            if key not in cache:
                cache[key] = _series(*key)
        except OSError:
            return None
        except (KeyError, StopIteration, ValueError):
            cache[key] = {}
        series = spec["series"].replace("{svc}", svc)
        vals = next((v for n, v in cache[key].items() if series in n), [])
        agg = spec.get("agg", "last")
        v = _value(vals, agg)
        if v is None and agg == "sum" and key in cache and cache[key]:
            v = 0.0  # 패널은 읽었는데 그 시리즈가 없음 = 그 기간에 한 건도 없음 (5xx 등)
        if v is not None:
            v *= spec.get("scale", 1)
        pct = spec.get("pct")
        if v is None:
            text = "-"
        elif pct:
            text = f"{v * 100:.0f}%"
        else:
            text = (f"{v:.0f}" if abs(v) >= 10 or v == int(v) else f"{v:.1f}") + spec.get("unit", "")
        warn = v is not None and "warn" in spec and v >= spec["warn"]
        tiles.append(Tile(spec["label"], v, text, warn, min(max(v, 0), 1) if pct and v is not None else None))
    return tiles


def open_dashboard() -> None:
    subprocess.run(["open", URL + GF.get("open", "/")], capture_output=True, timeout=10)


if __name__ == "__main__":
    t0 = time.time()
    for t in collect() or []:
        print(t)
    print(f"{time.time() - t0:.1f}s")
