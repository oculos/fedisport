"""The year-in-review picture: a 1200×630 PNG (the size link previews use) with the big
numbers, the sports and a bar for each month. A pure function of plain data, so it runs
in the CPU process pool like the activity picture."""

import io
from dataclasses import dataclass

from PIL import Image, ImageDraw

from fedisport.domain.card import INK, INK_2, LINE, PAPER, SS, CardSpec, _fit_text, _font

W, H = 1200, 630
ACCENT = "#0f6e63"  # the site's fjord green
ACCENT_SOFT = "#cfe5e0"


@dataclass
class YearCardSpec:
    year: int
    name: str  # "Ana Lima"
    byline: str  # "@ana@example.org"
    stats: list  # [(label, value, unit), ...], up to 4
    sports: list  # [(label, value), ...], up to 4: "Run", "812 km · 74 h"
    months: list  # 12 numbers (moving seconds), for the bars
    fonts_dir: str = ""


def render_year(spec: YearCardSpec) -> bytes:
    fonts = CardSpec([], [], "", "", "", [], {}, fonts_dir=spec.fonts_dir)
    img = Image.new("RGB", (W * SS, H * SS), PAPER)
    draw = ImageDraw.Draw(img)
    m = 56 * SS

    # the year, big, in a green band on the left
    band = 380 * SS
    draw.rectangle((0, 0, band, H * SS), fill=ACCENT)
    draw.text((m, 64 * SS), "YEAR IN REVIEW", font=_font(fonts, "Inter-SemiBold", 18),
              fill=ACCENT_SOFT)  # fmt: skip
    draw.text((m - 6 * SS, 88 * SS), str(spec.year),
              font=_font(fonts, "InterDisplay-SemiBold", 112), fill="#ffffff")  # fmt: skip
    name_f = _font(fonts, "InterDisplay-SemiBold", 30)
    draw.text((m, 250 * SS), _fit_text(draw, spec.name, name_f, band - 2 * m), font=name_f,
              fill="#ffffff")  # fmt: skip
    by_f = _font(fonts, "Inter-Regular", 17)
    draw.text((m, 292 * SS), _fit_text(draw, spec.byline, by_f, band - 2 * m), font=by_f,
              fill=ACCENT_SOFT)  # fmt: skip

    # months: one bar each, along the bottom of the band
    peak = max(spec.months or [0]) or 1
    bw, gap, base = 17 * SS, 5 * SS, (H - 70) * SS
    tall = 170 * SS
    for i, v in enumerate(spec.months[:12]):
        x = m + i * (bw + gap)
        h = max(SS * 3, round(tall * v / peak)) if v else SS * 2
        draw.rounded_rectangle((x, base - h, x + bw, base), radius=3 * SS,
                               fill="#ffffff" if v else "#3d8a80")  # fmt: skip
    small = _font(fonts, "Inter-Regular", 13)
    draw.text((m, base + 10 * SS), "Jan", font=small, fill=ACCENT_SOFT)
    draw.text((m + 11 * (bw + gap) + bw, base + 10 * SS), "Dec", font=small,
              fill=ACCENT_SOFT, anchor="ra")  # fmt: skip

    # the big numbers, two by two
    x0 = band + m
    label_f = _font(fonts, "Inter-SemiBold", 15)
    value_f = _font(fonts, "InterDisplay-SemiBold", 54)
    unit_f = _font(fonts, "Inter-Regular", 22)
    col = (W * SS - x0 - m) / 2
    for i, (label, value, unit) in enumerate(spec.stats[:4]):
        x = x0 + (i % 2) * col
        y = (56 + (i // 2) * 128) * SS
        draw.text((x, y), label.upper(), font=label_f, fill=INK_2)
        draw.text((x, y + 24 * SS), value, font=value_f, fill=INK)
        if unit:
            vw = draw.textlength(value, font=value_f)
            draw.text((x + vw + 8 * SS, y + 86 * SS), unit, font=unit_f, fill=INK_2,
                      anchor="ls")  # fmt: skip

    # the sports
    top = 330 * SS
    draw.line((x0, top, W * SS - m, top), fill=LINE, width=SS)
    sport_f = _font(fonts, "Inter-SemiBold", 21)
    line_f = _font(fonts, "Inter-Regular", 21)
    for i, (label, value) in enumerate(spec.sports[:4]):
        y = top + (26 + i * 50) * SS
        draw.text((x0, y), label, font=sport_f, fill=INK)
        draw.text((W * SS - m, y), value, font=line_f, fill=INK_2, anchor="ra")
        if i < min(len(spec.sports), 4) - 1:
            draw.line((x0, y + 38 * SS, W * SS - m, y + 38 * SS), fill=LINE, width=SS)

    out = io.BytesIO()
    small_img = img.resize((W, H), Image.LANCZOS)
    small_img.quantize(256, method=Image.Quantize.FASTOCTREE).save(out, "PNG", optimize=True)
    return out.getvalue()
