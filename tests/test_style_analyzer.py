"""Tests for emoji detection in the style analyzer."""

import importlib.util
from pathlib import Path

import pytest

_ANALYZER_PATH = Path(__file__).resolve().parents[1] / "tool_modules" / "aa_style" / "src" / "analyzer.py"
_spec = importlib.util.spec_from_file_location("aa_style_analyzer", _ANALYZER_PATH)
assert _spec is not None and _spec.loader is not None
_analyzer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_analyzer)
StyleAnalyzer = _analyzer.StyleAnalyzer

# Inclusive edges of each range in StyleAnalyzer.EMOJI_PATTERN.
EMOJI_RANGES = (
    (0x2600, 0x26FF),  # misc symbols
    (0x2700, 0x27BF),  # dingbats
    (0x1F1E0, 0x1F1FF),  # flags
    (0x1F300, 0x1F5FF),  # symbols & pictographs
    (0x1F600, 0x1F64F),  # emoticons
    (0x1F680, 0x1F6FF),  # transport & map
    (0x1F900, 0x1FAFF),  # supplemental symbols, chess, extended-A
)


def _outside_ranges(code_point: int) -> bool:
    return not any(start <= code_point <= end for start, end in EMOJI_RANGES)


class TestEmojiPattern:
    """EMOJI_PATTERN matches emoji, dingbats, and symbols only."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("hello 😀", ["😀"]),
            ("ship it 🚀", ["🚀"]),
            ("yes 👍", ["👍"]),
            ("sunny ☀", ["☀"]),
            ("done ✅", ["✅"]),
            ("flag 🏁", ["🏁"]),
            ("hmm 🤔", ["🤔"]),
            ("dance 🩰", ["🩰"]),
            ("mix 😀☀🚀", ["😀", "☀", "🚀"]),
        ],
    )
    def test_representative_emoji_match(self, text, expected):
        """Representative emoji and symbols are detected one character at a time."""
        assert StyleAnalyzer.EMOJI_PATTERN.findall(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "Hello, world!",
            "plain ASCII 123",
            "café naïve résumé",
            "Ñandú pingüino",
            "A-Za-z0-9",
            "",
        ],
    )
    def test_ascii_and_latin_do_not_match(self, text):
        """Ordinary ASCII and Latin text is not treated as emoji."""
        assert StyleAnalyzer.EMOJI_PATTERN.findall(text) == []

    @pytest.mark.parametrize(("start", "end"), EMOJI_RANGES)
    def test_range_edges_match(self, start, end):
        """Both endpoints of every range match, and the open ends do not."""
        pattern = StyleAnalyzer.EMOJI_PATTERN
        assert pattern.findall(chr(start)) == [chr(start)]
        assert pattern.findall(chr(end)) == [chr(end)]
        if _outside_ranges(start - 1):
            assert pattern.findall(chr(start - 1)) == []
        if end < 0x10FFFF and _outside_ranges(end + 1):
            assert pattern.findall(chr(end + 1)) == []

    def test_merged_dingbat_overlap_still_matches(self):
        """U+2702 and U+27B0 stay matched after the overlapping spans were merged."""
        found = StyleAnalyzer.EMOJI_PATTERN.findall("\u2702\u27b0")
        assert found == ["\u2702", "\u27b0"]

    def test_accidental_characters_do_not_match(self):
        """U+FFFD and other text swallowed by the old span are not emoji."""
        accidental = "\ufffd\u200d\u4e00\u24c2"
        assert StyleAnalyzer.EMOJI_PATTERN.findall(accidental) == []


class TestAnalyzeEmoji:
    """_analyze_emoji uses EMOJI_PATTERN when building a style profile."""

    def test_representative_emoji_is_counted(self):
        """A message with an emoji contributes to frequency, favorites, and tone."""
        profile = StyleAnalyzer().analyze_texts(["nice work 😀", "plain latin text café"])

        emoji = profile["emoji"]
        assert emoji["total_emoji_count"] == 1
        assert emoji["unique_emojis"] == 1
        assert emoji["frequency"] == 0.5
        assert emoji["favorites"] == ["😀"]
        assert emoji["contextual_patterns"]["positive"] == ["😀"]

    def test_ascii_and_latin_have_no_emoji(self):
        """ASCII and Latin messages do not increment emoji counts."""
        profile = StyleAnalyzer().analyze_texts(["Hello, café — naïve résumé."])

        emoji = profile["emoji"]
        assert emoji["total_emoji_count"] == 0
        assert emoji["unique_emojis"] == 0
        assert emoji["frequency"] == 0
        assert emoji["favorites"] == []

    def test_replacement_character_is_not_an_emoji(self):
        """The replacement character is not counted as an emoji."""
        profile = StyleAnalyzer().analyze_texts(["broken \ufffd text"])

        assert profile["emoji"]["total_emoji_count"] == 0
        assert "\ufffd" not in profile["vocabulary"]["top_words"]

    def test_range_edges_are_counted(self):
        """Each range endpoint is reported by emoji analysis."""
        edges = "".join(chr(code) for bounds in EMOJI_RANGES for code in bounds)
        profile = StyleAnalyzer().analyze_texts([edges])

        assert profile["emoji"]["total_emoji_count"] == len(EMOJI_RANGES) * 2
        assert profile["emoji"]["unique_emojis"] == len(EMOJI_RANGES) * 2
        assert set(profile["emoji"]["favorites"]).issubset(set(edges))
