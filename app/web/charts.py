"""内联 SVG 折线图。不引图表库 —— 页面自包含，也没有 CDN 依赖。

遵循的绘制规范：线宽 2px、标记点直径 ≥8px、网格线弱化、
每条线在图例里直接标出末值（不是每个点都标数字）。
颜色用模式对应的 CSS 变量，深浅主题自动跟随。
"""

from __future__ import annotations

from html import escape

MODE_LABEL = {"arcade": "街机", "historical": "历史", "simulation": "全真"}

WIDTH = 900
HEIGHT = 132
PAD_L, PAD_R, PAD_T, PAD_B = 38, 12, 12, 20


def winrate_trend(series: dict[str, list[dict]],
                  chart_label: str = "各模式胜率随时间变化") -> dict | None:
    """把 queries.history() 的输出画成胜率趋势。

    只有 ≥2 个快照才画 —— 一个点连不成线，画出来是误导。
    """
    usable = {
        mode: [p for p in points if p.get("winrate") is not None]
        for mode, points in series.items()
    }
    usable = {m: p for m, p in usable.items() if len(p) >= 2}
    if not usable:
        return None

    stamps = sorted({p["stamp"] for points in usable.values() for p in points})
    if len(stamps) < 2:
        return None
    index = {stamp: i for i, stamp in enumerate(stamps)}

    values = [p["winrate"] for points in usable.values() for p in points]
    lo, hi = min(values), max(values)
    if hi - lo < 1:            # 值几乎不变时给个最小跨度，避免线贴边
        lo, hi = lo - 1, hi + 1
    span = hi - lo

    def x(i: int) -> float:
        if len(stamps) == 1:
            return PAD_L
        return PAD_L + i * (WIDTH - PAD_L - PAD_R) / (len(stamps) - 1)

    def y(v: float) -> float:
        return PAD_T + (hi - v) * (HEIGHT - PAD_T - PAD_B) / span

    parts = [
        f'<svg class="spark" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'preserveAspectRatio="none" role="img" aria-label="{escape(chart_label)}">'
    ]

    # 弱化的水平网格 + 轴标签
    for frac in (0.0, 0.5, 1.0):
        value = lo + span * frac
        yy = y(value)
        parts.append(f'<line class="grid-line" x1="{PAD_L}" y1="{yy:.1f}" '
                     f'x2="{WIDTH - PAD_R}" y2="{yy:.1f}" />')
        parts.append(f'<text class="axis-text" x="4" y="{yy + 3:.1f}">{value:.0f}%</text>')

    legend = []
    for mode, points in usable.items():
        points = sorted(points, key=lambda p: p["stamp"])
        color = f"var(--mode-{mode})"
        path = " ".join(
            ("M" if i == 0 else "L") + f"{x(index[p['stamp']]):.1f},{y(p['winrate']):.1f}"
            for i, p in enumerate(points)
        )
        parts.append(f'<path d="{path}" stroke="{color}" />')
        last = points[-1]
        parts.append(
            f'<circle cx="{x(index[last["stamp"]]):.1f}" cy="{y(last["winrate"]):.1f}" '
            f'fill="{color}" stroke="var(--surface-1)" stroke-width="2" />'
        )
        first = points[0]
        delta = round(last["winrate"] - first["winrate"], 2)
        legend.append({
            "mode": mode,
            "label": MODE_LABEL.get(mode, mode),
            "last": last["winrate"],
            # 没变化就不显示 —— 一个孤零零的 "0.0" 只会让人以为是别的指标
            "delta": delta if delta else None,
        })

    parts.append(f'<text class="axis-text" x="{PAD_L}" y="{HEIGHT - 5}">'
                 f'{escape(stamps[0][:10])}</text>')
    parts.append(f'<text class="axis-text" x="{WIDTH - PAD_R}" y="{HEIGHT - 5}" '
                 f'text-anchor="end">{escape(stamps[-1][:10])}</text>')
    parts.append("</svg>")

    legend.sort(key=lambda s: list(MODE_LABEL).index(s["mode"])
                if s["mode"] in MODE_LABEL else 99)
    return {"svg": "".join(parts), "series": legend, "points": len(stamps)}
