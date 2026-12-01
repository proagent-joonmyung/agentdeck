"""Grafana 대시보드 패널 값을 덱 칸으로 (모니터링 페이지).

config.json 의 grafana:
  url                 : 덱이 데이터를 읽을 Grafana 주소 (Cloudflare Access 뒤라면 Tailscale 주소)
  token               : Grafana 서비스 계정 토큰 (Viewer 면 충분). 없으면 user/password (기본 admin/admin)
  open_url            : 칸을 눌렀을 때 브라우저로 열 주소 (없으면 url). open 경로가 뒤에 붙는다
  vars                : 패널 쿼리 속 $변수 값 (예: {"project": "...", "datasource": "gcp-monitoring"})
  range               : 조회 범위 (기본 now-1h)
  open                : 칸을 눌렀을 때 열 대시보드 경로 (예: /d/sumthing-cloud-run/x)
  services            : 가운데 버튼으로 돌려 볼 서비스 [{"name": "백엔드", "svc": "backend-prod"}, ...]
                        칸 series 의 {svc} 가 지금 서비스로 바뀐다 ({svc} 없는 칸은 늘 같음, 예: DB)
  accent, icon, font  : 꾸미기 — 강조색, 넓은 칸 앱 아이콘 PNG, 서체 폴더 (굵게 *-Bold.otf / 보통 *-Medium.otf)
                        아이콘·서체는 공개 저장소에 올리지 않게 assets/local/ (gitignore) 에 둔다
  tiles               : 칸 목록 (최대 10). 각 칸
      label, dashboard(uid), panel(제목), series(시리즈 이름에 들어간 글자),
      agg(last|sum|max, 기본 last), scale(곱할 값), unit, pct(0~1 → %), warn(넘으면 빨강)

대시보드 JSON 의 패널 쿼리를 그대로 /api/ds/query 로 보내므로, 대시보드를 고치면 덱도 따라간다.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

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
    pct: bool = False
    hist: list[float] = field(default_factory=list)  # 조회 범위의 값 (선그래프)


def _req(path: str, body: dict | None = None) -> dict:
    if GF.get("token"):
        auth = "Bearer " + GF["token"]
    else:
        auth = "Basic " + base64.b64encode(f"{GF.get('user', 'admin')}:{GF.get('password', 'admin')}".encode()).decode()
    r = urllib.request.Request(URL + path, json.dumps(body).encode() if body else None,
                               {"Content-Type": "application/json", "Authorization": auth})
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
        hist = [x * spec.get("scale", 1) for x in vals if x is not None]
        tiles.append(Tile(spec["label"], v, text, warn, min(max(v, 0), 1) if pct and v is not None else None,
                          bool(pct), hist))
    return tiles


# ---- 그리기 ----
ROOT = os.path.dirname(os.path.abspath(__file__))
ACCENT = GF.get("accent", "#F46800")
BG, BG_WARN, MUTED, OK, BAD = "#141414", "#2a1311", "#8c8c8c", "#2fbf3a", "#ff5a4e"


def _font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    from d200 import FONT_PATH

    d = GF.get("font")
    if d:
        path = os.path.join(ROOT, d)
        for f in sorted(os.listdir(path)) if os.path.isdir(path) else []:
            if f.endswith(f"-{weight}.otf") or f.endswith(f"-{weight}.ttf"):
                return ImageFont.truetype(os.path.join(path, f), size)
    return ImageFont.truetype(FONT_PATH, size, index=6 if weight == "Bold" else 2)


def _rgb(h: str) -> tuple[int, int, int]:
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def _png(img: Image.Image, size: tuple[int, int]) -> bytes:
    buf = io.BytesIO()
    img.resize(size, Image.LANCZOS).save(buf, "PNG")
    return buf.getvalue()


def _split(text: str) -> tuple[str, str]:
    """'589ms' → ('589', 'ms'): 숫자는 크게, 단위는 작게."""
    m = re.match(r"^([-+]?[\d.,]+)(.*)$", text)
    return (m.group(1), m.group(2)) if m else (text, "")


def render_tile(g: Tile, size: int = 196) -> bytes:
    S = 2  # 2배로 그려 줄여 선·글자 가장자리를 매끄럽게
    W = size * S
    bg = BG_WARN if g.warn else BG
    line = BAD if g.warn else ACCENT
    img = Image.new("RGB", (W, W), bg)
    d = ImageDraw.Draw(img)
    pad = 16 * S
    d.text((pad, pad), g.label, font=_font("Medium", 19 * S), fill=BAD if g.warn else MUTED, anchor="la")
    num, unit = _split(g.text)
    nf = _font("Bold", (52 if len(num) <= 4 else 40) * S)
    d.text((pad, 92 * S), num, font=nf, fill="#ffffff", anchor="ls")
    if unit:
        x = pad + d.textlength(num, font=nf) + 4 * S
        d.text((x, 92 * S), unit, font=_font("Medium", 20 * S), fill=MUTED, anchor="ls")

    top, bot, x0, x1 = 112 * S, 176 * S, pad, W - pad
    h = g.hist[-60:]
    if len(h) >= 2:
        lo, hi = (0.0, 1.0) if g.pct else (0.0, max(h) * 1.15 or 1.0)
        pts = [(x0 + (x1 - x0) * i / (len(h) - 1), bot - (bot - top) * (min(max(v, lo), hi) - lo) / (hi - lo))
               for i, v in enumerate(h)]
        # 선 아래를 위에서 아래로 옅어지게 채운다
        mask = Image.new("L", (W, W), 0)
        ImageDraw.Draw(mask).polygon([(x0, bot), *pts, (x1, bot)], fill=255)
        grad = Image.new("L", (1, W), 0)
        for y in range(top, bot):
            grad.putpixel((0, y), int(90 * (1 - (y - top) / (bot - top))))
        alpha = Image.composite(grad.resize((W, W)), Image.new("L", (W, W), 0), mask)
        img.paste(Image.new("RGB", (W, W), line), (0, 0), alpha)
        d = ImageDraw.Draw(img)
        d.line(pts, fill=line, width=3 * S, joint="curve")
        ex, ey = pts[-1]
        d.ellipse((ex - 5 * S, ey - 5 * S, ex + 5 * S, ey + 5 * S), fill=line, outline=bg, width=2 * S)
    else:
        d.line([(x0, bot), (x1, bot)], fill="#2a2a2a", width=2 * S)
    return _png(img, (size, size))


def render_wide(tiles: list[Tile] | None, service: str, size: tuple[int, int]) -> bytes:
    from i18n import t

    S = 2
    W, H = size[0] * S, size[1] * S
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    icon_px = 132 * S
    ix, iy = 24 * S, (H - icon_px) // 2
    icon = GF.get("icon")
    if icon and os.path.exists(os.path.join(ROOT, icon)):
        ic = Image.open(os.path.join(ROOT, icon)).convert("RGBA").resize((icon_px, icon_px), Image.LANCZOS)
        m = Image.new("L", (icon_px, icon_px), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, icon_px - 1, icon_px - 1), radius=30 * S, fill=255)
        img.paste(ic, (ix, iy), Image.composite(ic.getchannel("A"), m, m))
        d.rounded_rectangle((ix, iy, ix + icon_px - 1, iy + icon_px - 1), radius=30 * S, outline="#2e2e2e", width=2 * S)
    else:
        d.rounded_rectangle((ix, iy, ix + icon_px, iy + icon_px), radius=30 * S, fill=ACCENT)

    x = ix + icon_px + 22 * S
    name = GF.get("name", "Grafana")
    d.text((x, 44 * S), name, font=_font("Bold", 30 * S), fill="#ffffff", anchor="ls")
    if service:
        d.text((x + d.textlength(name, font=_font("Bold", 30 * S)) + 10 * S, 44 * S), service,
               font=_font("Medium", 22 * S), fill=ACCENT, anchor="ls")
    bad = [g.label for g in tiles or [] if g.warn]
    if tiles is None:
        col, head, sub = MUTED, t("연결 안 됨", "Offline"), "Grafana"
    elif bad:
        col, head, sub = BAD, t("경고", "Alert") + f" {len(bad)}", ", ".join(bad)
    else:
        col, head, sub = OK, t("정상", "All good"), " · ".join(f"{g.label} {g.text}" for g in tiles[:2])
    d.ellipse((x, 78 * S, x + 18 * S, 96 * S), fill=col)
    d.text((x + 28 * S, 87 * S), head, font=_font("Bold", 34 * S), fill=col, anchor="lm")
    f = _font("Medium", 18 * S)
    while d.textlength(sub, font=f) > W - x - 20 * S and len(sub) > 4:
        sub = sub[:-2]
    d.text((x, 132 * S), sub, font=f, fill="#d0d0d0", anchor="ls")
    d.text((x, 166 * S), f"{datetime.now():%H:%M} · " + t("누르면 대시보드", "press to open"),
           font=_font("Medium", 16 * S), fill=MUTED, anchor="ls")
    return _png(img, size)


def open_dashboard() -> None:
    subprocess.run(["open", GF.get("open_url", URL).rstrip("/") + GF.get("open", "/")], capture_output=True, timeout=10)


if __name__ == "__main__":
    t0 = time.time()
    for t in collect() or []:
        print(t)
    print(f"{time.time() - t0:.1f}s")
