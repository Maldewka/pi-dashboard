"""Seasonal themes: date mapping, config merge, bundled fonts, WCAG contrast."""

from __future__ import annotations

import json
import re
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import contrast  # noqa: E402
import seasonal  # noqa: E402
import server  # noqa: E402

FONTS = ROOT / "static" / "fonts"


def auto() -> dict:
    return seasonal.seasonal_settings({})


class HolidayMathTests(unittest.TestCase):
    def test_easter_known_dates(self):
        expected = {
            2024: date(2024, 3, 31),
            2025: date(2025, 4, 20),
            2026: date(2026, 4, 5),
            2027: date(2027, 3, 28),
            2030: date(2030, 4, 21),
            2038: date(2038, 4, 25),  # latest possible
            2285: date(2285, 3, 22),  # earliest possible
        }
        for year, day in expected.items():
            self.assertEqual(seasonal.easter_sunday(year), day, year)

    def test_thanksgiving_known_dates(self):
        expected = {
            2024: date(2024, 11, 28),
            2025: date(2025, 11, 27),
            2026: date(2026, 11, 26),
            2027: date(2027, 11, 25),
        }
        for year, day in expected.items():
            self.assertEqual(seasonal.thanksgiving_day(year), day, year)
            self.assertEqual(day.weekday(), 3)


class DateMappingTests(unittest.TestCase):
    CASES = [
        (date(2026, 12, 8), "christmas"),
        (date(2026, 12, 1), "christmas"),
        (date(2026, 12, 26), "christmas"),
        (date(2026, 12, 27), "winter"),
        (date(2026, 12, 31), "winter"),
        (date(2027, 1, 1), "winter"),
        (date(2027, 1, 31), "winter"),
        (date(2028, 2, 29), "winter"),   # leap day
        (date(2026, 2, 1), "valentines"),
        (date(2026, 2, 14), "valentines"),
        (date(2026, 2, 15), "winter"),
        (date(2026, 3, 1), "spring"),
        (date(2026, 3, 9), "spring"),
        (date(2026, 3, 10), "stpatricks"),
        (date(2026, 3, 17), "stpatricks"),
        (date(2026, 3, 18), "spring"),
        (date(2026, 3, 28), "spring"),   # day before Palm Sunday 2026
        (date(2026, 3, 29), "easter"),   # Palm Sunday
        (date(2026, 4, 5), "easter"),
        (date(2026, 4, 6), "easter"),    # Easter Monday
        (date(2026, 4, 7), "spring"),
        (date(2026, 5, 31), "spring"),
        (date(2026, 6, 1), "summer"),
        (date(2026, 6, 30), "summer"),
        (date(2026, 7, 1), "july4"),
        (date(2026, 7, 4), "july4"),
        (date(2026, 7, 7), "july4"),
        (date(2026, 7, 8), "summer"),
        (date(2026, 8, 31), "summer"),
        (date(2026, 9, 1), "fall"),
        (date(2026, 9, 30), "fall"),
        (date(2026, 10, 1), "halloween"),
        (date(2026, 10, 31), "halloween"),
        (date(2026, 11, 1), "fall"),
        (date(2026, 11, 22), "fall"),    # Sunday before Thanksgiving week 2026
        (date(2026, 11, 23), "thanksgiving"),  # Monday of Thanksgiving week
        (date(2026, 11, 26), "thanksgiving"),
        (date(2026, 11, 29), "thanksgiving"),  # Sunday after
        (date(2026, 11, 30), "fall"),
    ]

    def test_auto_mapping(self):
        st = auto()
        for day, expected in self.CASES:
            self.assertEqual(seasonal.resolve_theme(st, day), expected, day.isoformat())

    def test_every_day_has_a_theme(self):
        st = auto()
        d = date(2024, 1, 1)
        while d < date(2032, 1, 1):
            self.assertIn(seasonal.resolve_theme(st, d), seasonal.THEMES, d.isoformat())
            d = date.fromordinal(d.toordinal() + 1)

    def test_off_and_fixed_modes(self):
        self.assertEqual(seasonal.resolve_theme(seasonal.seasonal_settings({"seasonal": {"mode": "off"}}), date(2026, 12, 8)), "default")
        self.assertEqual(seasonal.resolve_theme(seasonal.seasonal_settings({"seasonal": {"mode": "halloween"}}), date(2026, 12, 8)), "halloween")
        # junk falls back to auto
        self.assertEqual(seasonal.seasonal_settings({"seasonal": {"mode": "bogus"}})["mode"], "auto")

    def test_editable_ranges(self):
        st = seasonal.seasonal_settings({"seasonal": {"ranges": {
            "christmas": {"start": "12-10", "end": "1-6"},
            "thanksgiving": {"before": 0, "after": 0},
            "halloween": {"start": "garbage", "end": "10-31"},
        }}})
        self.assertEqual(seasonal.resolve_theme(st, date(2026, 12, 8)), "winter")
        self.assertEqual(seasonal.resolve_theme(st, date(2027, 1, 6)), "christmas")
        self.assertEqual(seasonal.resolve_theme(st, date(2026, 11, 26)), "thanksgiving")
        self.assertEqual(seasonal.resolve_theme(st, date(2026, 11, 25)), "fall")
        self.assertEqual(st["ranges"]["halloween"]["start"], "10-01")  # invalid ignored

    def test_timezone_decides_today(self):
        # 2026-12-01 03:00 UTC is still Nov 30 in Chicago
        now = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)
        self.assertEqual(seasonal.public_state({}, "America/Chicago", now)["active"], "fall")
        self.assertEqual(seasonal.public_state({}, "UTC", now)["active"], "christmas")


class ConfigMergeTests(unittest.TestCase):
    def test_defaults_for_old_configs(self):
        old = {"layout": {"theme": "chalkboard", "font": "Architects Daughter"}}
        merged = server.deep_merge(server.default_config(), old)
        s = merged["layout"]["seasonal"]
        self.assertEqual(s["mode"], "auto")
        self.assertEqual(s["font"], "theme")
        self.assertTrue(s["decorations"])
        self.assertTrue(s["animations"])
        self.assertEqual(merged["layout"]["theme"], "chalkboard")

    def test_partial_seasonal_merges(self):
        merged = server.deep_merge(server.default_config(), {"layout": {"seasonal": {"mode": "off"}}})
        s = merged["layout"]["seasonal"]
        self.assertEqual(s["mode"], "off")
        self.assertIn("christmas", s["ranges"])

    def test_public_config_includes_seasonal(self):
        self.assertIn("seasonal", server.default_config()["layout"])


class FontTests(unittest.TestCase):
    def test_bundled_fonts_and_licenses(self):
        for family, filename in seasonal.DISPLAY_FONTS.items():
            path = FONTS / filename
            self.assertTrue(path.is_file(), filename)
            self.assertEqual(path.read_bytes()[:4], b"wOF2", filename)
        for name in ("Nunito-SemiBold.woff2", "Nunito-Bold.woff2"):
            self.assertTrue((FONTS / name).is_file(), name)
        licenses = {
            "OFL-Bungee.txt": "SIL OPEN FONT LICENSE",
            "OFL-Cinzel.txt": "SIL OPEN FONT LICENSE",
            "OFL-Nunito.txt": "SIL OPEN FONT LICENSE",
            "OFL-Satisfy.txt": "Apache License",
            "OFL-MountainsOfChristmas.txt": "Apache License",
        }
        for name, marker in licenses.items():
            text = (FONTS / name).read_text(encoding="utf-8", errors="replace")
            self.assertIn(marker, text, name)

    def test_no_hard_to_read_fonts(self):
        names = [p.name.lower() for p in FONTS.iterdir()]
        self.assertFalse(any("creepster" in n for n in names))
        self.assertNotIn("Creepster", seasonal.DISPLAY_FONTS)

    def test_body_font_is_readable_everywhere_but_clock(self):
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")
        # display font only on the big clock and big temperature
        import re
        for m in re.finditer(r"([^{}]+)\{[^}]*font-family:\s*var\(--display-font\)", css):
            selector = m.group(1)
            for part in selector.split(","):
                self.assertTrue(any(k in part for k in ("#time", "#ampm", "#wx-temp")), part)


class ContrastTests(unittest.TestCase):
    """WCAG AA: >= 4.5:1 for normal text, >= 3:1 for large text (clock)."""

    NORMAL = 4.5
    LARGE = 3.0

    def test_reference_values(self):
        self.assertAlmostEqual(contrast.contrast_ratio("#000000", "#ffffff"), 21.0, places=2)
        self.assertAlmostEqual(contrast.contrast_ratio("#777777", "#ffffff"), 4.48, places=2)

    def test_every_theme_palette(self):
        failures = []
        report = []
        for theme, pal in seasonal.palettes().items():
            for bg_key in ("bg", "bg2"):
                bg = pal[bg_key]
                for fg_key, minimum in (("text", self.NORMAL), ("muted", self.NORMAL), ("accent", self.NORMAL),
                                        ("up", self.NORMAL), ("down", self.NORMAL)):
                    ratio = contrast.contrast_ratio(pal[fg_key], bg)
                    report.append((theme, f"{fg_key}/{bg_key}", ratio))
                    if ratio < minimum:
                        failures.append(f"{theme}: {fg_key} on {bg_key} = {ratio:.2f} < {minimum}")
            chip = contrast.contrast_ratio("#ffffff", pal["chip"])
            report.append((theme, "chip text #fff/chip", chip))
            if chip < self.NORMAL:
                failures.append(f"{theme}: white chip text on chip = {chip:.2f}")
            # palettes are dark: background luminance must be low so light text is the right choice
            lum = contrast.relative_luminance(contrast.parse_color(pal["bg"]))
            self.assertLess(lum, 0.1, f"{theme} background is not dark")
        if failures:
            self.fail("\n".join(failures))

    def test_glass_scrim_over_white_photo(self):
        """Glass layout: text sits over the photo. Model a pure-white photo."""
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")
        import re
        block = re.search(r"body\.theme-glass #vignette \{(.*?)\}", css, re.S).group(1)
        alphas = [float(a) for a in re.findall(r"rgba\(0,0,0,([0-9.]+)\)", block)]
        self.assertTrue(alphas)
        # left edge horizontal gradient first stop, top vertical gradient first stop
        h_left = alphas[0]
        h_block, v_block = block.split("linear-gradient(180deg", 1)
        h_left = float(re.findall(r"rgba\(0,0,0,([0-9.]+)\)", h_block)[0])
        v_alpha = float(re.findall(r"rgba\(0,0,0,([0-9.]+)\)", v_block)[0])
        white = (255, 255, 255, 1.0)
        clock_bg = contrast.over((0, 0, 0, v_alpha), contrast.over((0, 0, 0, h_left), white))
        muted = re.search(r"body\.theme-glass \{[^}]*--muted:\s*([^;]+);", css).group(1).strip()
        self.assertGreaterEqual(contrast.contrast_ratio("#eef3f8", clock_bg), self.LARGE, "glass clock")
        self.assertGreaterEqual(contrast.contrast_ratio(muted, clock_bg), self.NORMAL, "glass date/ampm")
        # panels: glass background over the scrim
        glass = contrast.parse_color(re.search(r"--glass:\s*([^;]+);", css).group(1).strip())
        panel_bg = contrast.over(glass, clock_bg)
        self.assertGreaterEqual(contrast.contrast_ratio(muted, panel_bg), self.NORMAL, "glass panel muted")

    def test_calendar_chip_text_choice(self):
        """Per-calendar colours: choosing black or white text always reaches 4.5:1."""
        import itertools
        worst = 99
        for r, g, b in itertools.product(range(0, 256, 15), repeat=3):
            bg = (r, g, b, 1.0)
            best = max(contrast.contrast_ratio((255, 255, 255, 1), bg), contrast.contrast_ratio((0, 0, 0, 1), bg))
            worst = min(worst, best)
        self.assertGreaterEqual(worst, 4.5)

    def test_christmas_bells_are_top_background_and_share_the_row(self):
        """Bells sit in the top background, behind content, and flex so neither end is clipped."""
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")
        self.assertIn('class="region top-bg"', html)
        self.assertIn('class="bell"', html)
        block = re.search(r"#season-decor \.top-bg \.bell \{(.*?)\}", css, re.S).group(1)
        self.assertIn("flex: 1 1 0", block)
        self.assertIn("min-width: 0", block)
        top = re.search(r"#season-decor \.top-bg \{(.*?)\}", css, re.S).group(1)
        self.assertIn("pointer-events: none", top)

    def test_text_over_christmas_bells_meets_contrast(self):
        """Subtle gold bells (opacity 0.17) behind the weekday header must keep text >= 4.5:1."""
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")
        block = re.search(r"#season-decor \.top-bg \.bell \{(.*?)\}", css, re.S).group(1)
        opacity = float(re.search(r"opacity:\s*([0-9.]+)", block).group(1))
        self.assertLessEqual(opacity, 0.22)
        bell = contrast.parse_color("#f2cf7a")
        pal = seasonal.palette("christmas")
        for bg_key in ("bg", "bg2"):
            blended = contrast.over((*bell[:3], opacity), contrast.parse_color(pal[bg_key]))
            for fg_key in ("text", "muted"):
                ratio = contrast.contrast_ratio(pal[fg_key], blended)
                self.assertGreaterEqual(ratio, self.NORMAL, f"{fg_key} over bells on {bg_key} = {ratio:.2f}")

    def test_july4_bursts_stay_in_the_visible_bottom_strip(self):
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")
        block = re.search(
            r"#season-decor \.band \.burst\.b1,\s*#season-decor \.band \.burst\.b2,\s*#season-decor \.band \.burst\.b3 \{(.*?)\}",
            css, re.S).group(1)
        self.assertNotIn("-1", block)
        self.assertRegex(block, r"bottom:\s*0\.3vh")
        self.assertRegex(block, r"height:\s*4\.4vh")


    def test_halloween_pumpkins_are_top_background_and_share_the_row(self):
        """Pumpkins sit in the top background like the bells, and the clipped corner pumpkin is gone."""
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")
        bats = re.search(r"bats:\s*(.+),", html).group(1)
        self.assertIn('class="region top-bg"', bats)
        self.assertIn('class="pumpkin-top"', bats)
        self.assertNotIn("corner br pumpkin", bats)
        block = re.search(r"#season-decor \.top-bg \.pumpkin-top \{(.*?)\}", css, re.S).group(1)
        self.assertIn("flex: 1 1 0", block)
        self.assertIn("min-width: 0", block)

    def test_text_over_halloween_pumpkins_meets_contrast(self):
        """Faint orange pumpkins behind the weekday header must keep text >= 4.5:1."""
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")
        block = re.search(r"#season-decor \.top-bg \.pumpkin-top \{(.*?)\}", css, re.S).group(1)
        opacity = float(re.search(r"opacity:\s*([0-9.]+)", block).group(1))
        self.assertLessEqual(opacity, 0.38)
        pumpkin = contrast.parse_color("#ff9d3d")
        pal = seasonal.palette("halloween")
        for bg_key in ("bg", "bg2"):
            blended = contrast.over((*pumpkin[:3], opacity), contrast.parse_color(pal[bg_key]))
            for fg_key in ("text", "muted"):
                ratio = contrast.contrast_ratio(pal[fg_key], blended)
                self.assertGreaterEqual(ratio, self.NORMAL, f"{fg_key} over pumpkins on {bg_key} = {ratio:.2f}")

    def _rule(self, css, selector):
        m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
        self.assertIsNotNone(m, selector)
        return m.group(1)

    def test_ticker_symbol_price_and_move_have_distinct_colors(self):
        css = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        html = css
        sym = re.search(r"color:\s*(#[0-9a-fA-F]{6})", self._rule(css, "body.theme-chalkboard .quote-line .sym")).group(1).lower()
        px = re.search(r"color:\s*(#[0-9a-fA-F]{6})", self._rule(css, "body.theme-chalkboard .quote-line .px")).group(1).lower()
        up = re.search(r"color:\s*(#[0-9a-fA-F]{6})", self._rule(css, "body.theme-chalkboard .quote-line.up .chg")).group(1).lower()
        down = re.search(r"color:\s*(#[0-9a-fA-F]{6})", self._rule(css, "body.theme-chalkboard .quote-line.down .chg")).group(1).lower()
        flat = re.search(r"color:\s*(#[0-9a-fA-F]{6})", self._rule(css, "body.theme-chalkboard .quote-line.flat .chg")).group(1).lower()
        na = re.search(r"color:\s*(#[0-9a-fA-F]{6})", self._rule(css, "body.theme-chalkboard .quote-line .px.na")).group(1).lower()
        self.assertEqual(len({sym, px, up, down}), 4, (sym, px, up, down))
        self.assertNotIn("var(--muted)", self._rule(css, "body.theme-chalkboard .quote-line .sym"))
        gap = re.search(r"gap:\s*([0-9.]+)px", self._rule(css, "body.theme-chalkboard .quote-line")).group(1)
        self.assertGreater(float(gap), 8)
        self.assertLessEqual(float(gap), 14)
        self.assertIn('class="px${q.ok === false ? " na" : ""}"', html)
        pals = seasonal.palettes()
        self.assertGreaterEqual(len(pals), 12)
        for name, col in (("symbol", sym), ("price", px), ("up", up), ("down", down), ("flat", flat), ("unavailable", na)):
            for theme, pal in pals.items():
                for bg_key in ("bg", "bg2"):
                    ratio = contrast.contrast_ratio(col, pal[bg_key])
                    self.assertGreaterEqual(ratio, self.NORMAL, f"{name} {col} on {theme} {bg_key} = {ratio:.2f}")
            # default theme can also show the chalkboard photo; its brightest pixels are about #384766
            ratio = contrast.contrast_ratio(col, "#384766")
            self.assertGreaterEqual(ratio, self.NORMAL, f"{name} {col} on bright chalkboard = {ratio:.2f}")

    def test_chalkboard_clock_is_scaled_with_room_above_and_below(self):
        """v1.5.5: the chalkboard clock is smaller and has space above it and before the Quotes row."""
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")

        def px_max(text, selector):
            block = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", text).group(1)
            m = re.search(r"font-size:\s*clamp\(\s*[0-9.]+px\s*,\s*[0-9.]+vw\s*,\s*([0-9.]+)px\s*\)", block)
            self.assertIsNotNone(m, selector)
            return float(m.group(1))

        self.assertLess(px_max(html, "body.theme-chalkboard #time"), 118)
        self.assertLess(px_max(html, "body.theme-chalkboard #ampm"), 62)
        self.assertLess(
            px_max(css, "body.theme-chalkboard.seasonal.seasonal-themefont.display-script #time"),
            132,
        )
        pad = re.search(r"body\.theme-chalkboard #clock-block\s*\{([^}]*)\}", html).group(1)
        self.assertRegex(pad, r"padding-top:\s*[1-9]")
        gap = re.search(r"body\.theme-chalkboard #stocks-under-clock\s*\{([^}]*)\}", html).group(1)
        self.assertRegex(gap, r"margin-top:\s*[1-9]")
        # Glass layout keeps its own clock size.
        self.assertIn("body.theme-glass #time { font-size: clamp(72px, 9vw, 148px);", html)
        self.assertEqual(px_max(css, "body.seasonal.seasonal-themefont.display-script #time"), 132)


    def test_chalkboard_clock_is_left_aligned_and_vertically_centered(self):
        """v1.5.6: the chalkboard clock stays left-aligned and moves up so it sits
        vertically centered between the top edge and the Quotes row."""
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "static" / "seasonal.css").read_text(encoding="utf-8")

        text = re.sub(r"/\*.*?\*/", "", html + css, flags=re.S)
        rules = re.findall(r"([^{}]*#time-row[^{}]*)\{([^}]*)\}", text)
        moved = [(sel.strip(), body) for sel, body in rules if "transform" in body]
        # Exactly one rule moves the time row, and only in the chalkboard layout.
        self.assertEqual(len(moved), 1, moved)
        sel, body = moved[0]
        self.assertEqual(sel, "body.theme-chalkboard #time-row")
        m = re.search(r"transform:\s*translateY\(\s*(-?[0-9.]+)px\s*\)", body)
        self.assertIsNotNone(m, body)
        shift = float(m.group(1))
        self.assertLess(shift, 0, "clock moves up, toward the middle of its space")
        self.assertGreater(shift, -24, "clock stays clear of the top edge")
        # No horizontal move: the clock stays left-aligned.
        self.assertNotRegex(body, r"translate(X|3d)?\(")
        self.assertNotRegex(body, r"translate\(\s*-?[0-9.]+[a-z%]*\s*,")
        # A transform does not reflow, so the Quotes row and widgets below stay put;
        # margins or positioning on the time row would move them.
        self.assertNotRegex(body, r"(margin|position|top)\s*:")
        row = re.search(r"#time-row\s*\{([^}]*)\}", html).group(1)
        self.assertNotIn("justify-content", row)
        # Glass layout is untouched by the chalkboard clock position.
        self.assertNotRegex(text, r"theme-glass[^{}]*#time-row[^{}]*\{[^}]*transform")


if __name__ == "__main__":
    unittest.main()
