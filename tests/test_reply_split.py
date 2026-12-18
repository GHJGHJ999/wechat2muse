"""`reply` cuts long text the way the official client does.

The official channel declares `textChunkLimit: 4000`: its host sends longer text
as several ordinary messages of at most 4000 characters (UTF-16 code units).
`reply` now does the same for a text bubble over the limit; `send` and
`proactive` are untouched. What these tests pin down:

* text that fits is never touched, not even trimmed;
* the limit is counted like JavaScript counts it (an emoji is two units);
* the cut goes where a reader would put it: a blank line, then a line break,
  then a sentence end, then a space, and only then through a word;
* nothing is lost or reordered, whitespace aside, and every piece obeys the
  limit, whatever the text looks like (randomised documents, fixed seeds);
* a fenced code block that has to be cut is closed and reopened with the same
  label, so each bubble renders on its own, and no cut can leave a piece that
  `send` would refuse (a body starting with `--`, e.g. a Markdown rule) or
  that Markdown would misread (a mid-line fence marker moved to a line start);
* in `reply` the pieces are ordinary bubbles: numbered keys, exactly-once
  retries, one refusal up front when the result cannot fit.
"""
import io
import json
import os
import random
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bridge_env import BridgeCase, ilink  # noqa: E402

LIMIT = 700           # the unit tests use a small limit: room 683, min fill 175
PARA = "甲乙丙丁戊己庚辛壬癸"


def fence_lines(piece):
    return [ln for ln in piece.split("\n") if ilink._FENCE_RE.match(ln)]


def variants(piece):
    """The piece as it is, and without a synthetic opener and/or closer line."""
    out = [piece]
    lines = piece.split("\n")
    first, last = (len(lines) > 1 and ilink._FENCE_RE.match(lines[0]),
                   len(lines) > 1 and ilink._FENCE_RE.match(lines[-1]))
    if first:
        out.append("\n".join(lines[1:]))
    if last:
        out.append("\n".join(lines[:-1]))
    if first and last and len(lines) > 2:
        out.append("\n".join(lines[1:-1]))
    return out


def line_start(text, i):
    """Is `i` the start of a line (indentation aside)?"""
    return not text[text.rfind("\n", 0, i) + 1:i].strip(" \t")


def faithful(text, pieces):
    """Every piece, less a synthetic opener/closer line, is the next stretch of
    the original; whitespace may differ only at the cuts, and the original
    closing marker LINE the previous piece replaced with its own may be missing
    (a ``` that merely ends a content line is text and may not be). Backtracks
    over which lines were synthetic (a closer can also be a prefix of the next
    real line)."""
    seen = set()

    def go(k, pos):
        if (k, pos) in seen:
            return False
        seen.add((k, pos))
        if k == len(pieces):
            return text[pos:].strip() == ""
        rest = text[pos:]
        stripped = rest.lstrip()
        lead = len(rest) - len(stripped)
        if k > 0:
            first = stripped.split("\n", 1)[0]
            if (ilink._FENCE_RE.match(first) and line_start(text, pos + lead)
                    and go(k, pos + lead + len(first))):
                return True
        for cand in variants(pieces[k]):
            core = cand.strip()
            if core and stripped.startswith(core):
                if go(k + 1, pos + lead + len(core)):
                    return True
        return False
    return go(0, 0)


def open_at_end(s):
    """Is a fenced block still open after the last line of `s`?"""
    start, end, _is_fence, inside = ilink._fence_map(s)[-1]
    last = ilink._FENCE_RE.match(s[start:end])
    if inside is None:
        return bool(last and not (last.group(1)[0] == "`" and "`" in last.group(2)))
    opener = ilink._FENCE_RE.match(inside)
    return not (last and last.group(1)[0] == opener.group(1)[0]
                and len(last.group(1)) >= len(opener.group(1))
                and not last.group(2).strip())


class Counting(unittest.TestCase):
    def test_units_as_javascript_counts_them(self):
        for text, units in (("", 0), ("abc", 3), ("你好", 2), ("😀", 2), ("a😀b", 4),
                            ("\uffff", 1), ("\U00010000", 2), ("é", 1), ("\n\t ", 3)):
            with self.subTest(text=text):
                self.assertEqual(ilink._utf16_units(text), units)

    def test_the_limit_defaults_to_the_official_4000(self):
        self.assertEqual(ilink.REPLY_TEXT_LIMIT, 4000)
        with mock.patch.dict(os.environ):
            os.environ.pop("ILINK_REPLY_TEXT_LIMIT", None)
            self.assertEqual(ilink._reply_text_limit(), 4000)

    def test_the_limit_can_be_set_within_bounds(self):
        for raw, want in (("1000", 1000), (" 1500 ", 1500), ("500", 500), ("20000", 20000),
                          ("499", 500), ("1", 500), ("-5", 500), ("0", 500),
                          ("20001", 20000), ("99999999", 20000)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"ILINK_REPLY_TEXT_LIMIT": raw}):
                self.assertEqual(ilink._reply_text_limit(), want)

    def test_a_limit_that_is_not_an_integer_is_ignored(self):
        for raw in ("", "  ", "abc", "4e3", "12.5", "0x10", "4 000", "--"):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"ILINK_REPLY_TEXT_LIMIT": raw}):
                self.assertEqual(ilink._reply_text_limit(), 4000)


class WhatFitsIsNotTouched(unittest.TestCase):
    def test_returned_as_it_is(self):
        for text in ("hello", "  padded \n\n", "\n\nleading", "x" * LIMIT, "字" * LIMIT,
                     "😀" * (LIMIT // 2), "", "--looks like a flag", "```\nopen"):
            with self.subTest(text=text[:20]):
                self.assertEqual(ilink._split_text(text, LIMIT), [text])

    def test_it_is_not_even_looked_at(self):
        # the common case (a short reply) must not pay for the analysis
        with mock.patch.object(ilink, "_fence_map", side_effect=AssertionError("analysed")):
            for text in ("short", "x" * LIMIT, "字" * LIMIT, "```\n" + "y" * (LIMIT - 4)):
                self.assertEqual(ilink._split_text(text, LIMIT), [text])

    def test_one_unit_over_is_cut(self):
        self.assertGreater(len(ilink._split_text("x" * (LIMIT + 1), LIMIT)), 1)
        self.assertGreater(len(ilink._split_text("😀" * (LIMIT // 2 + 1), LIMIT)), 1)

    def test_every_piece_obeys_the_limit_in_units(self):
        for text in ("😀" * 900, "字😀" * 600, "a😀" * 800):
            for piece in ilink._split_text(text, LIMIT):
                self.assertLessEqual(ilink._utf16_units(piece), LIMIT)


class WhereItCuts(unittest.TestCase):
    def cut(self, text):
        return ilink._split_text(text, LIMIT)

    def test_a_blank_line_beats_a_line_break_beats_a_space(self):
        text = "A" * 300 + "\n\n" + "B" * 100 + "\n" + "C" * 200 + " " + "D" * 300
        self.assertEqual(self.cut(text), ["A" * 300,
                                         "B" * 100 + "\n" + "C" * 200 + " " + "D" * 300])

    def test_a_line_break_beats_a_sentence_end(self):
        text = "A" * 200 + ". " + "B" * 200 + "\n" + "C" * 200 + ". " + "D" * 300
        self.assertEqual(self.cut(text), ["A" * 200 + ". " + "B" * 200,
                                         "C" * 200 + ". " + "D" * 300])

    def test_a_sentence_end_beats_a_space(self):
        text = "A" * 300 + ". " + "B" * 100 + " " + "C" * 100 + " " + "D" * 300
        self.assertEqual(self.cut(text), ["A" * 300 + ".",
                                         "B" * 100 + " " + "C" * 100 + " " + "D" * 300])

    def test_the_last_sentence_end_in_the_window_wins(self):
        text = "A" * 200 + ". " + "B" * 200 + ". " + "C" * 300
        self.assertEqual(self.cut(text), ["A" * 200 + ". " + "B" * 200 + ".", "C" * 300])

    def test_a_sentence_end_just_past_the_window_is_not_used(self):
        # the "。" is the 684th character: the piece may be 683 long, so it is a hard cut
        text = "甲" * 683 + "。" + "乙" * 300
        self.assertEqual(self.cut(text), ["甲" * 683, "。" + "乙" * 300])

    def test_a_blank_line_too_near_the_start_is_not_a_cut(self):
        text = "a" * 100 + "\n\n" + "x" * 1000
        self.assertEqual(self.cut(text), [text[:683], text[683:]])

    def test_the_last_piece_may_be_exactly_the_limit(self):
        self.assertEqual(self.cut("x" * (683 + LIMIT)), ["x" * 683, "x" * LIMIT])

    def test_the_edge_of_the_bmp_counts_once_when_cutting(self):
        pieces = self.cut("\uffff" * 2000)                 # one unit each, not two
        self.assertEqual([len(p) for p in pieces], [683, 683, 634])

    def test_runs_of_spaces_are_dropped_at_a_cut(self):
        pieces = self.cut("word  " * 200)
        self.assertTrue(all(not p.startswith(" ") for p in pieces))
        self.assertTrue(all(p == p.rstrip() for p in pieces[:-1]))
        self.assertEqual(set(" ".join(pieces).split()), {"word"})

    def test_cjk_and_closing_quotes_end_a_sentence(self):
        # CJK punctuation ends a sentence with or without a space after it
        for end in ("。", "！", "？", "；", "…", "。」", "！）", "？”", "！！？", "。」』"):
            for sep in ("", " "):
                with self.subTest(end=end, sep=sep):
                    text = "甲" * 300 + end + sep + "乙" * 500
                    self.assertEqual(self.cut(text), ["甲" * 300 + end, "乙" * 500])

    def test_ascii_punctuation_and_its_closing_quote_end_a_sentence(self):
        # ... ASCII punctuation (and the quote or bracket that closes it) needs the
        # space; later spaces in the window prove it beat the plain-space cut
        for end in (".", "?", "!", ";", "?!", "...", ".”", "!)", '."', ".'", "?」", ".)", '.")'):
            with self.subTest(end=end):
                text = "A" * 300 + end + " " + "B" * 100 + " " + "C" * 100 + " " + "D" * 300
                self.assertEqual(self.cut(text), ["A" * 300 + end,
                                                 "B" * 100 + " " + "C" * 100 + " " + "D" * 300])

    def test_an_ascii_dot_inside_a_number_or_name_is_not_a_sentence_end(self):
        for glue in ("3.14", "a.b", "v1.5.0", "e.g.x", "what?no", "ok;fine", "3.", "(x.)y"):
            with self.subTest(glue=glue):
                text = "v" * 400 + glue + "p" * 400
                self.assertEqual(self.cut(text), [text[:683], text[683:]])

    def test_the_closing_quote_stays_with_its_sentence(self):
        text = "甲" * 300 + "他说：“走吧。”" + "乙" * 500
        self.assertEqual(self.cut(text), ["甲" * 300 + "他说：“走吧。”", "乙" * 500])

    def test_a_space_beats_cutting_a_word(self):
        text = "word " * 200
        pieces = self.cut(text)
        self.assertEqual(pieces, ["word " * 135 + "word", "word " * 64])
        self.assertEqual(" ".join(pieces), text)
        for piece in pieces:
            self.assertEqual(set(piece.split()), {"word"})

    def test_a_tab_is_a_place_to_cut_too(self):
        text = "word\t" * 200
        pieces = self.cut(text)
        self.assertEqual(set(" ".join(pieces).split()), {"word"})
        self.assertTrue(all(piece.endswith("word") for piece in pieces[:-1]))

    def test_no_break_at_all_is_a_hard_cut_at_the_limit(self):
        pieces = self.cut("字" * 2000)
        self.assertEqual([len(p) for p in pieces], [683, 683, 634])
        self.assertEqual("".join(pieces), "字" * 2000)

    def test_a_break_must_leave_a_piece_a_quarter_of_the_limit_long(self):
        floor = LIMIT // 4
        # exactly at the floor: the break is used
        self.assertEqual(self.cut("a" * floor + "\n" + "x" * 1000),
                         ["a" * floor, "x" * 683, "x" * 317])
        # one short of it: the piece would be a sliver, so the text is cut hard
        # (at 683: the 174 a's, the line break and 508 x's)
        self.assertEqual(self.cut("a" * (floor - 1) + "\n" + "x" * 1000),
                         ["a" * (floor - 1) + "\n" + "x" * 508, "x" * 492])

    def test_the_last_break_that_fits_wins(self):
        text = ("p" * 200 + "\n\n") * 5
        pieces = self.cut(text)
        self.assertEqual(pieces[0], ("p" * 200 + "\n\n") * 2 + "p" * 200)

    def test_indentation_after_a_line_cut_is_kept(self):
        text = "A" * 400 + "\n" + "    indented " + "B" * 500
        self.assertEqual(self.cut(text), ["A" * 400, "    indented " + "B" * 500])
        # ... also in a piece that is not the last
        text = "A" * 400 + "\n" + "    indented " + "B" * 600 + "\n" + "C" * 600
        self.assertEqual(self.cut(text), ["A" * 400, "    indented " + "B" * 600, "C" * 600])

    def test_a_blank_line_may_hold_spaces_or_carriage_returns(self):
        text = "A" * 300 + "\n \t \n" + "B" * 100 + "\n" + "C" * 300
        self.assertEqual(self.cut(text), ["A" * 300, "B" * 100 + "\n" + "C" * 300])
        text = "A" * 300 + "\r\n\r\n" + "B" * 100 + "\r\n" + "C" * 300          # Windows line ends
        self.assertEqual(self.cut(text), ["A" * 300, "B" * 100 + "\r\n" + "C" * 300])

    def test_blank_lines_and_trailing_blanks_at_a_cut_are_dropped(self):
        self.assertEqual(self.cut("A" * 300 + "\n \t\n\n" + "B" * 600), ["A" * 300, "B" * 600])
        self.assertEqual(self.cut("A" * 300 + "   \n\n" + "B" * 600), ["A" * 300, "B" * 600])
        self.assertEqual(self.cut("A" * 300 + ".   " + "B" * 600), ["A" * 300 + ".", "B" * 600])

    def test_the_pieces_of_a_long_paragraph_list_stay_in_order(self):
        text = "\n".join(f"{i:04d} " + "z" * 40 for i in range(80))
        pieces = self.cut(text)
        self.assertGreater(len(pieces), 3)
        numbers = [int(n) for p in pieces for n in re.findall(r"^(\d{4}) ", p, re.M)]
        self.assertEqual(numbers, list(range(80)))
        for piece in pieces:           # cut between lines: every line whole
            for line in piece.split("\n"):
                self.assertEqual(len(line), 45)


class Fences(unittest.TestCase):
    def cut(self, text, limit=LIMIT):
        return ilink._split_text(text, limit)

    def test_the_map_follows_the_blocks(self):
        lines = ilink._fence_map("a\n```py\nb\n```\nc")
        self.assertEqual([(ln[2], ln[3]) for ln in lines],
                         [(False, None), (True, None), (False, "```py"),
                          (True, "```py"), (False, None)])

    def test_what_does_and_does_not_close_a_block(self):
        text = "```py\nx\n~~~\ny\n```js\nz\n``\n```"
        lines = ilink._fence_map(text)
        self.assertEqual([ln[3] for ln in lines], [None] + ["```py"] * 7)   # closed only by the last
        # which lines are marker lines at all: "``" is too short
        self.assertEqual([ln[2] for ln in lines],
                         [True, False, True, False, True, False, False, True])
        lines = ilink._fence_map("````\n```\nx\n````\nafter")
        self.assertEqual([ln[3] for ln in lines], [None, "````", "````", "````", None])

    def test_four_spaces_of_indentation_make_code_not_a_fence(self):
        lines = ilink._fence_map("    ```\nx\n   ```\ny\n```")
        self.assertEqual([ln[2] for ln in lines], [False, False, True, False, True])
        self.assertEqual([ln[3] for ln in lines], [None, None, None, "```", "```"])

    def up_to(self, opener, at=682):
        """`opener` and filler code lines, up to a line that starts at offset `at`:
        with a 683-character window the line break in front of it is the last one."""
        head = opener + "\n"
        lines, extra = divmod(at - len(head), 11)
        return head + "a" * (10 + extra) + "\n" + "abcdefghij\n" * (lines - 1)

    def test_a_marker_that_does_not_close_this_block_is_content(self):
        for opener, content, closer in (("```", "~~~", "```"), ("~~~", "```", "~~~"),
                                        ("````", "```", "````"), ("```", "``` js", "```"),
                                        ("```", "``", "```"), ("```", "    ```", "```"),
                                        ("~~~~", "~~~", "~~~~")):
            with self.subTest(opener=opener, content=content):
                text = (self.up_to(opener) + content + "\n" + "more code\n" * 60 + closer)
                pieces = self.cut(text)
                self.assertTrue(pieces[0].endswith("abcdefghij\n" + closer), pieces[0][-30:])
                self.assertTrue(pieces[1].startswith(opener + "\n" + content + "\nmore code\n"),
                                pieces[1][:40])
                self.assertTrue(faithful(text, pieces))
                for piece in pieces:
                    self.assertFalse(open_at_end(piece))

    def test_the_longest_marker_still_fits_with_its_closer(self):
        marker = "`" * 16
        text = marker + "\n" + "x" * 3000 + "\n" + marker
        pieces = self.cut(text)
        self.assertEqual(ilink._utf16_units(pieces[0]), LIMIT)       # 683 + "\n" + 16
        for piece in pieces:
            self.assertLessEqual(ilink._utf16_units(piece), LIMIT)
        self.assertTrue(faithful(text, pieces))

    def test_the_reopened_opener_counts_when_the_rest_is_checked(self):
        # after a hard cut the rest is 697..700 units: it fits the limit on its
        # own, but not behind the 4-unit "```\n" the next piece has to open with
        for n in range(1372, 1376):
            with self.subTest(n=n):
                text = "```\n" + "x" * n + "\n```"
                pieces = self.cut(text)
                self.assertGreater(len(pieces), 2)
                for piece in pieces:
                    self.assertLessEqual(ilink._utf16_units(piece), LIMIT)
                self.assertTrue(faithful(text, pieces))

    def test_a_long_label_leaves_less_room_for_each_later_piece(self):
        opener = "```" + "a" * 80                       # 83 + "\n": the biggest prefix
        text = opener + "\n" + "x" * 5000 + "\n```"
        pieces = self.cut(text)
        self.assertGreater(len(pieces), 7)
        for k, piece in enumerate(pieces):
            self.assertLessEqual(ilink._utf16_units(piece), LIMIT, k)
            if k:
                self.assertTrue(piece.startswith(opener + "\n"))
        self.assertTrue(faithful(text, pieces))

    def test_a_real_fence_line_may_start_a_piece(self):
        text = "A" * 400 + "\n\n```py\n" + "x = 1\n" * 150 + "```"
        pieces = self.cut(text)
        self.assertEqual(pieces[0], "A" * 400)
        self.assertTrue(pieces[1].startswith("```py\nx = 1\n"), pieces[1][:20])
        self.assertTrue(faithful(text, pieces))

    def test_blank_lines_after_a_dropped_closer_are_dropped_too(self):
        text = self.up_to("```") + "```\n \n\t\n\n" + "tail " + "t" * 900
        pieces = self.cut(text)
        self.assertTrue(pieces[0].endswith("abcdefghij\n```"))
        self.assertTrue(pieces[1].startswith("tail"), repr(pieces[1][:12]))

    def test_a_backtick_fence_cannot_have_a_backtick_in_its_info_string(self):
        self.assertEqual([ln[3] for ln in ilink._fence_map("```a`b\nx\ny")], [None] * 3)
        self.assertEqual([ln[3] for ln in ilink._fence_map("~~~a`b\nx")], [None, "~~~a`b"])

    def test_a_cut_block_is_closed_and_reopened_with_its_label(self):
        code = ("```python\n" + "\n".join(f"print({i:03d})" for i in range(200)) + "\n```")
        pieces = self.cut(code)
        self.assertGreater(len(pieces), 2)
        for k, piece in enumerate(pieces):
            self.assertTrue(piece.endswith("\n```"), piece[-20:])
            if k:
                self.assertTrue(piece.startswith("```python\n"), piece[:20])
            self.assertEqual(len(fence_lines(piece)), 2)
            self.assertLessEqual(ilink._utf16_units(piece), LIMIT)
        self.assertEqual(re.findall(r"print\(\d{3}\)", "".join(pieces)),
                         [f"print({i:03d})" for i in range(200)])
        self.assertTrue(faithful(code, pieces))

    def test_the_marker_is_the_one_that_opened_the_block(self):
        inner = "\n".join(["```", "inner line", "```"] * 80)
        for opener, closer in (("````md", "````"), ("~~~sh", "~~~"), ("``` js", "```"),
                               ("   ```yaml", "```"), ("~~~~~", "~~~~~")):
            with self.subTest(opener=opener):
                body = inner if opener.startswith("````") else "\n".join(
                    f"line {i}" for i in range(220))
                text = f"{opener}\n{body}\n{closer}"
                pieces = self.cut(text)
                self.assertGreater(len(pieces), 1)
                self.assertTrue(pieces[0].endswith("\n" + closer))
                self.assertTrue(pieces[1].startswith(opener.strip() + "\n"), pieces[1][:20])
                self.assertTrue(faithful(text, pieces))
                for piece in pieces:
                    self.assertFalse(open_at_end(piece))

    def test_text_around_a_block_is_not_inside_it(self):
        code = "```python\n" + "\n".join(f"v = {i}" for i in range(150)) + "\n```"
        text = "intro " * 60 + "\n\n" + code + "\n\n" + "outro " * 60
        pieces = self.cut(text)
        self.assertTrue(faithful(text, pieces))
        self.assertEqual(sum(len(fence_lines(p)) for p in pieces) % 2, 0)
        self.assertTrue(pieces[0].startswith("intro"))
        self.assertTrue(pieces[-1].rstrip().endswith("outro"))
        self.assertFalse(pieces[-1].startswith("```"))
        for piece in pieces:
            self.assertFalse(open_at_end(piece))

    def test_a_block_left_open_stays_open_at_the_end(self):
        text = "```\n" + "line\n" * 400
        pieces = self.cut(text)
        for piece in pieces[:-1]:
            self.assertTrue(piece.endswith("\n```"))
        self.assertTrue(pieces[-1].startswith("```\n"))
        self.assertFalse(pieces[-1].rstrip().endswith("```"))
        self.assertTrue(open_at_end(pieces[-1]))

    def test_no_empty_block_when_the_cut_falls_before_the_closing_marker(self):
        # The closing marker line starts at 4 + pad + 11 * lines. Once the last line
        # break inside the 683-character window is the one in front of it (or one
        # after it) the block ends with the first piece and "tail" opens the second;
        # past that the cut is inside the block and the second piece reopens it.
        for lines in (60, 61, 62):
            for pad in range(14):
                text = ("```\n" + "a" * (10 + pad) + "\n" + "abcdefghij\n" * (lines - 1)
                        + "```\n" + "tail " + "t" * 900)
                marker = 4 + pad + 11 * lines
                self.assertEqual(text[marker:marker + 4], "```\n")
                pieces = self.cut(text)
                for piece in pieces:
                    self.assertNotRegex(piece, r"^```\n```$")
                    self.assertFalse(open_at_end(piece))
                self.assertTrue(faithful(text, pieces), (lines, pad))
                want = "tail" if marker - 1 <= 683 else "```\n"
                self.assertTrue(pieces[1].startswith(want), (lines, pad, pieces[1][:12]))
                if want == "tail":
                    self.assertTrue(pieces[0].endswith("abcdefghij\n```"), (lines, pad))

    def test_the_plan_in_front_of_a_closing_marker_drops_it_and_reopens_nothing(self):
        text = "```\n" + "a" * 17 + "\n" + "abcdefghij\n" * 60 + "```\n" + "tail " + "t" * 900
        marker = text.index("\n```\ntail") + 1
        lines = ilink._fence_map(text)
        starts = [ln[0] for ln in lines]
        body_end, next_start, inside, reopen = ilink._plan_cut(
            text, lines, starts, 0, 683, LIMIT // 4)
        self.assertEqual((body_end, inside, reopen), (marker - 1, "```", None))
        self.assertEqual(text[next_start:next_start + 4], "tail")
        # the cut after the marker line needs no such care: the block has ended
        body_end, next_start, inside, reopen = ilink._plan_cut(
            text, lines, starts, 0, marker + 20, LIMIT // 4)
        self.assertEqual((body_end, inside, reopen), (marker + 3, None, None))

    def test_a_marker_that_only_ends_a_content_line_is_text_not_a_closer(self):
        # cut in front of that ``` (a space before it), the next piece would drop it
        # as if it closed the block, and the lines after it would fall out of the
        # block; it has to stay in the text, as the content it is
        text = "```\n" + "w " * 300 + "y" * 76 + " ```\n" + "tail line\n" * 100 + "```"
        pieces = self.cut(text)
        self.assertEqual(text.count("```"), 3)
        content = [ln for p in pieces for ln in p.split("\n") if ln.endswith(" ```")]
        self.assertEqual(len(content), 1, "the token that ends the content line is still there")
        self.assertTrue(pieces[1].startswith("```\n"))
        for piece in pieces:
            self.assertFalse(open_at_end(piece))

    def test_a_retried_cut_never_ends_inside_a_marker_line(self):
        # A line that looks like a fence but cannot open one (a backtick in a
        # backtick fence's info string). The natural cut after it would leave
        # "--flag" first in the next piece, so the cut is retried one character
        # earlier, which is inside that line: it moves to the line's start.
        marker = "```" + "a" * 40 + "`" + "a" * 39
        text = "x" * 100 + "\n" + marker + "\n--flag " + "y" * 700
        pieces = self.cut(text)
        self.assertEqual(pieces[0], "x" * 100)
        self.assertTrue(pieces[1].startswith(marker + "\n--flag "), pieces[1][:100])
        self.assertTrue(faithful(text, pieces))
        for piece in pieces:
            self.assertLessEqual(ilink._utf16_units(piece), LIMIT)

    def test_a_marker_line_is_never_split_whatever_the_window(self):
        marker = "```" + "a" * 80
        for pad in range(150, 700, 7):
            text = "x" * pad + "\n" + marker + "\n" + "code\n" * 300 + "```"
            pieces = self.cut(text)
            for piece in pieces:
                for line in piece.split("\n"):
                    if line.startswith("```a"):
                        self.assertEqual(line, marker, pad)
            self.assertTrue(faithful(text, pieces), pad)

    def test_triple_backticks_inside_a_line_are_not_a_fence(self):
        text = "use ``` to fence code, then go on. " * 120
        pieces = self.cut(text)
        self.assertGreater(len(pieces), 3)
        for piece in pieces:
            self.assertFalse(piece.endswith("\n```"))
            self.assertFalse(piece.startswith("```"))
        self.assertEqual(re.sub(r"\s+", "", "".join(pieces)), re.sub(r"\s+", "", text))

    def test_a_piece_does_not_begin_with_a_marker_the_line_only_carried(self):
        for marker in ("```", "~~~", "````", "  ```"):
            with self.subTest(marker=marker):
                text = "w " * 330 + marker + "z" * 400
                pieces = self.cut(text)
                self.assertEqual("".join(pieces).replace(" ", ""), text.replace(" ", ""))
                for piece in pieces:
                    self.assertFalse(piece.lstrip().startswith(marker.strip()), piece[:30])
                self.assertTrue(pieces[1].startswith("w"))

    def test_nor_does_a_reopened_block_start_with_a_closing_marker(self):
        # One long content line that ends in backticks. For pad 76..79 the last
        # place the window offers is the space in front of them: cutting there
        # would put a bare ``` first in the reopened block and end that block at
        # once, leaving the lines after it outside any block.
        for pad in range(60, 100):
            text = "```\n" + "w " * 300 + "y" * pad + " ```\n" + "tail line\n" * 100 + "```"
            pieces = self.cut(text)
            self.assertGreater(len(pieces), 1)
            for k, piece in enumerate(pieces[1:], 1):
                self.assertNotEqual(piece.split("\n")[1].strip(), "```", (pad, k))
                self.assertTrue(piece.startswith("```\n"), (pad, k))
            for piece in pieces:
                self.assertFalse(open_at_end(piece), pad)
            self.assertTrue(faithful(text, pieces), pad)


class CutsThatSendWouldRefuse(unittest.TestCase):
    """`send` refuses a body that starts with `--`; a cut must not make one."""

    def cut(self, text):
        return ilink._split_text(text, LIMIT)

    def test_a_cut_in_front_of_a_markdown_rule_moves(self):
        text = "A" * 300 + "\n\n---\n" + "B" * 600
        pieces = self.cut(text)
        self.assertEqual(pieces, ["A" * 299, "A\n\n---\n" + "B" * 600])

    def test_a_cut_in_front_of_a_double_dash_option_moves(self):
        text = "A" * 300 + "\n\n--flag " + "B" * 600
        pieces = self.cut(text)
        self.assertEqual(pieces, ["A" * 299, "A\n\n--flag " + "B" * 600])
        self.assertFalse(any(p.lstrip().startswith("--") for p in pieces))

    def test_a_single_dash_is_a_list_item_and_may_start_a_piece(self):
        text = "A" * 300 + "\n\n- item\n" + "B" * 600
        self.assertEqual(self.cut(text), ["A" * 300, "- item\n" + "B" * 600])

    def test_a_rule_that_ends_a_piece_is_fine(self):
        text = "A" * 300 + "\n\n---\n\n" + "B" * 600
        self.assertEqual(self.cut(text), ["A" * 300 + "\n\n---", "B" * 600])

    def test_the_text_may_still_begin_with_dashes_itself(self):
        text = "--- title\n" + "word " * 200
        self.assertTrue(self.cut(text)[0].startswith("---"))

    def test_a_text_that_is_all_dashes_still_ends(self):
        text = "-" * 6000
        pieces = self.cut(text)
        self.assertEqual("".join(pieces), text)
        self.assertTrue(all(ilink._utf16_units(p) <= LIMIT for p in pieces))

    def test_after_a_reopened_block_dashes_are_content(self):
        code = "```\n" + "\n".join("--flag " + "v" * 30 for _ in range(60)) + "\n```"
        pieces = self.cut(code)
        self.assertGreater(len(pieces), 1)
        for piece in pieces:
            self.assertTrue(piece.startswith("```\n"))
        self.assertTrue(faithful(code, pieces))
        # 38 characters a line: 17 whole lines fit the window, and the next piece
        # opens with its own ``` line, so "--flag" first after the cut is no problem
        self.assertEqual(pieces[0].count("--flag"), 17)


class GoodPieceStart(unittest.TestCase):
    """May a piece begin at `pos`? (the contract the cutting loop relies on)"""
    good = staticmethod(ilink._good_piece_start)

    def test_the_end_of_the_text_is_always_fine(self):
        self.assertTrue(self.good("abc", 3, None))
        self.assertTrue(self.good("abc", 3, "```"))
        self.assertTrue(self.good("", 0, None))

    def test_a_double_dash_start_is_not_fine_unless_it_is_block_content(self):
        for text in ("ab\n--x", "ab\n---", "ab\n  --x", "ab\n\n \n--x", "ab --x"):
            with self.subTest(text=text):
                self.assertFalse(self.good(text, 3, None))
                self.assertTrue(self.good(text, 3, "```"))
        self.assertFalse(self.good("ab --x", 3, None))

    def test_one_dash_or_dashes_further_in_are_fine(self):
        for text in ("ab\n- x", "ab\n-", "ab\nx --y", "ab\n —x"):
            with self.subTest(text=text):
                self.assertTrue(self.good(text, 3, None))

    def test_a_fence_marker_the_line_carried_along_is_not_fine(self):
        for text in ("ab ```x", "ab ~~~x", "ab   ```x", "ab   ~~~", "ab ````x"):
            pos = 2 if text.startswith("ab   ") else 3
            with self.subTest(text=text):
                self.assertFalse(self.good(text, pos, None))
                self.assertFalse(self.good(text, pos, "```"))

    def test_the_same_marker_at_a_line_start_is_fine(self):
        for text in ("ab\n```x", "ab\n~~~", "ab\n   ```py"):
            with self.subTest(text=text):
                self.assertTrue(self.good(text, 3, None))
                self.assertTrue(self.good(text, 3, "```"))

    def test_things_that_are_not_markers_are_fine_mid_line(self):
        for text in ("ab ``x", "ab ~~x", "ab    ```x", "ab `~`x", "ab x```"):
            pos = 2 if text.startswith("ab    ") else 3
            with self.subTest(text=text):
                self.assertTrue(self.good(text, pos, None))


class Randomised(unittest.TestCase):
    WORDS = ["alpha", "beta", "gamma", "delta", "x" * 40, "你好世界", "这是一个句子。", "Hello.",
             "world!", "😀", "e.g.", "3.14", "- item", "| a | b |", "。", "！", "short", "y" * 120,
             "https://example.com/a.b?c=d", "---", "--flag", "--", "-- note", "***",
             "```", "~~~", "`code`"]
    CODE = ["x = 1", "    indented()", "", "# c", "你好 = 2", "--flag", "---", "x ``` y", "```` z",
            "ends with ```", "ends with ~~~", "w " * 40 + "```", "~~~ not a closer here"]

    def paragraph(self, rng):
        words = [rng.choice(self.WORDS) for _ in range(rng.randint(1, 60))]
        seps = [rng.choice([" ", " ", " ", "", "\n", "  "]) for _ in words]
        return "".join(w + s for w, s in zip(words, seps)).strip("\n")

    def block(self, rng):
        opener = rng.choice(["```", "```python", "~~~", "````", "``` js"])
        marker = re.match(r"[`~]+", opener).group(0)
        lines = [rng.choice(self.CODE + ["z" * rng.randint(1, 200)])
                 for _ in range(rng.randint(1, 80))]
        closed = rng.random() < 0.85
        return opener + "\n" + "\n".join(lines) + ("\n" + marker if closed else "")

    def document(self, rng, size):
        blocks, n = [], 0
        while n < size:
            b = self.block(rng) if rng.random() < 0.3 else self.paragraph(rng)
            blocks.append(b)
            n += len(b)
        return rng.choice(["\n\n", "\n", "\n\n\n", "\n  \n"]).join(blocks)

    def check(self, limit, seed, count):
        rng = random.Random(seed)
        cut = 0
        for i in range(count):
            text = self.document(rng, rng.choice([limit + 50, limit * 2, limit * 5, limit * 20]))
            pieces = ilink._split_text(text, limit)
            cut += len(pieces) > 1
            label = (limit, seed, i)
            for piece in pieces:
                self.assertLessEqual(ilink._utf16_units(piece), limit, label)
                self.assertTrue(piece.strip(), label)
            for piece in pieces[1:]:
                self.assertFalse(piece.lstrip().startswith("--"), label)
                self.assertIsNone(re.match(r"[ \t\r]*\n", piece), label)   # no blank first line
            for piece in pieces[:-1]:
                self.assertEqual(piece, piece.rstrip(), label)             # no trailing blanks
            self.assertTrue(faithful(text, pieces), label)
            if len(pieces) > 1 and not open_at_end(text):
                for piece in pieces:
                    self.assertFalse(open_at_end(piece), label)
        self.assertGreater(cut, count // 2)      # the documents really were long

    def test_the_official_limit(self):
        self.check(4000, 101, 120)

    def test_a_small_limit_cuts_everything_into_many_pieces(self):
        self.check(500, 202, 160)

    def test_another_small_limit(self):
        self.check(600, 303, 160)

    def test_the_same_text_always_gives_the_same_pieces(self):
        rng = random.Random(7)
        text = self.document(rng, 9000)
        self.assertEqual(ilink._split_text(text, 600), ilink._split_text(text, 600))


class Pathological(unittest.TestCase):
    def test_only_blanks_around_a_word(self):
        self.assertEqual(ilink._split_text(" " * 100000 + "x", LIMIT), ["x"])
        self.assertEqual(ilink._split_text("\n" * 100000 + "x", LIMIT), ["x"])
        self.assertEqual(ilink._split_text("x" + " \t\n" * 30000, LIMIT), ["x"])

    def test_nothing_but_blanks_yields_nothing(self):
        self.assertEqual(ilink._split_text(" " * 5000, LIMIT), [])
        self.assertEqual(ilink._split_text("\n" * 5000, LIMIT), [])

    def test_a_wall_of_backticks_or_tildes(self):
        for ch in "`~":
            text = ch * 5000
            pieces = ilink._split_text(text, LIMIT)
            self.assertEqual("".join(pieces), text)
            self.assertTrue(all(ilink._utf16_units(p) <= LIMIT for p in pieces))

    def test_marker_lines_that_cannot_open_a_block_do_not(self):
        # 17 backticks: a 16-backtick marker with a backtick in its info string
        text = "`" * 17 + "\n" + "x\n" * 600
        self.assertEqual([ln[3] for ln in ilink._fence_map(text)][:3], [None] * 3)
        # an info string of 81 characters is too long to be a marker line at all
        info = "```" + "i" * 81 + "\n" + "x\n" * 600 + "```"
        lines = ilink._fence_map(info)
        self.assertFalse(lines[0][2])
        self.assertEqual([ln[3] for ln in lines][:3], [None] * 3)
        exact = "```" + "i" * 80 + "\n" + "x\n" * 5 + "```"
        self.assertTrue(ilink._fence_map(exact)[0][2])
        self.assertEqual(ilink._fence_map(exact)[1][3], "```" + "i" * 80)

    def test_a_cut_that_makes_no_progress_cannot_hang_the_loop(self):
        # `_plan_cut` is meant to always move forward; if a bug ever made it return
        # the start again, the loop must still end (it steps one character on)
        calls = []

        def stuck(text, lines, starts, start, end, min_fill):
            calls.append(start)
            if len(calls) > 20000:
                raise AssertionError("the loop did not advance")
            return start, start, None, None

        with mock.patch.object(ilink, "_plan_cut", stuck):
            pieces = ilink._split_text("x" * 2000, LIMIT)
        # one character a step until the rest (700 units) fits the limit
        self.assertEqual(calls, list(range(1300)))
        self.assertEqual(pieces, ["x" * LIMIT])

    def test_a_limit_below_the_minimum_is_refused(self):
        with self.assertRaises(ValueError):
            ilink._split_text("x" * 2000, ilink.REPLY_TEXT_LIMIT_MIN - 1)
        ilink._split_text("x" * 2000, ilink.REPLY_TEXT_LIMIT_MIN)

    def test_one_enormous_line(self):
        text = "字" * 200000
        pieces = ilink._split_text(text, 4000)
        self.assertEqual("".join(pieces), text)
        self.assertEqual(len(pieces), -(-200000 // 3983))

    def test_an_enormous_fence_that_never_closes(self):
        text = "```\n" + "row 1234567890\n" * 20000
        pieces = ilink._split_text(text, 4000)
        self.assertGreater(len(pieces), 70)
        self.assertTrue(all(ilink._utf16_units(p) <= 4000 for p in pieces))
        self.assertTrue(all(p.startswith("```\n") for p in pieces))
        self.assertTrue(all(p.endswith("\n```") for p in pieces[:-1]))
        self.assertTrue(open_at_end(pieces[-1]))          # left open, as it was
        self.assertEqual(sum(p.count("row 1234567890") for p in pieces), 20000)
        self.assertTrue(faithful(text, pieces))

    def test_astral_characters_around_the_cut(self):
        for pad in range(0, 8):
            text = "a" * (670 + pad) + "😀" * 40 + "b" * 200
            pieces = ilink._split_text(text, LIMIT)
            self.assertEqual("".join(pieces), text)
            self.assertTrue(all(ilink._utf16_units(p) <= LIMIT for p in pieces))


class OnlyTextBubbles(unittest.TestCase):
    def test_media_goes_through_and_cuts_are_counted(self):
        long_text = "word " * 300
        bubbles = [("text", "short"), ("image", "/x.png"), ("text", long_text),
                   ("file", "/f.pdf"), ("text", long_text)]
        out, cut = ilink._split_long_bubbles(bubbles, LIMIT)
        self.assertEqual(cut, 2)
        self.assertEqual([b for b in out if b[0] != "text"],
                         [("image", "/x.png"), ("file", "/f.pdf")])
        self.assertEqual(out[0], ("text", "short"))
        self.assertEqual(out[1], ("image", "/x.png"))
        self.assertTrue(all(ilink._utf16_units(v) <= LIMIT for k, v in out if k == "text"))

    def test_nothing_to_cut_returns_the_same_bubbles(self):
        bubbles = [("text", "a"), ("image", "/x.png"), ("text", " b \n")]
        self.assertEqual(ilink._split_long_bubbles(bubbles, LIMIT), (bubbles, 0))


class InReply(BridgeCase):
    def reply(self, *argv, stdin=""):
        old = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            rc, out, _ = self.run_cmd(ilink.main, ["ilink.py", "reply", *argv])
        finally:
            sys.stdin = old
        return rc, out

    def to_owner(self, *argv, stdin=""):
        return self.reply(self.OWNER, *argv, stdin=stdin)

    def sends(self):
        return self.calls_to("/sendmessage")

    def texts(self):
        return [c.body["msg"]["item_list"][0]["text_item"]["text"] for c in self.sends()]

    def ledger(self):
        rc, out, _ = self.run_cmd(ilink.cmd_ledger_dump)
        self.assertEqual(rc, 0)
        return json.loads(out)

    # -- delivery --------------------------------------------------------------
    def test_a_long_answer_goes_out_as_several_bubbles(self):
        p = PARA * 180                                          # 1800 characters
        rc, out = self.to_owner("--key", "L1", stdin=f"{p}\n\n{p}\n\n{p}\n")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), [p + "\n\n" + p, p])
        self.assertIn("REPLY_SPLIT:1 long text bubble(s) cut at 4000 characters; "
                      "2 bubble(s) in all", out)
        self.assertIn("REPLY_BUBBLE:1/2:SEND_OK", out)
        self.assertIn("REPLY_BUBBLE:2/2:SEND_OK", out)
        self.assertIn("REPLY_OK:2", out)
        self.assertEqual(sorted(self.ledger()), ["L1-1", "L1-2"])
        self.assertLess(out.index("REPLY_SPLIT"), out.index("REPLY_BUBBLE"))

    def test_text_that_fits_is_one_bubble_with_the_plain_key(self):
        rc, out = self.to_owner("--key", "L2", stdin="字" * 4000)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.texts(), ["字" * 4000])
        self.assertNotIn("REPLY_SPLIT", out)
        self.assertEqual(list(self.ledger()), ["L2"])

    def test_one_unit_over_the_limit_is_cut(self):
        rc, out = self.to_owner("--key", "L3", stdin="字" * 4001)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.texts()), 2)
        self.assertEqual("".join(self.texts()), "字" * 4001)
        self.assertIn("REPLY_SPLIT:1", out)

    def test_the_limit_counts_utf16_units(self):
        self.assertEqual(self.to_owner("--key", "L4a", stdin="😀" * 2000)[0], 0)
        self.assertEqual(len(self.texts()), 1)
        del self.calls[:]
        self.assertEqual(self.to_owner("--key", "L4b", stdin="😀" * 2001)[0], 0)
        self.assertEqual(len(self.texts()), 2)

    def test_every_bubble_on_the_wire_obeys_the_limit(self):
        text = "\n\n".join(PARA * 200 for _ in range(9))                 # 9 pieces of 2000
        rc, out = self.to_owner("--key", "L5", stdin=text)
        self.assertEqual(rc, 0, out)
        for sent in self.texts():
            self.assertLessEqual(ilink._utf16_units(sent), 4000)
        self.assertEqual(re.sub(r"\s+", "", "".join(self.texts())), re.sub(r"\s+", "", text))

    def test_the_limit_can_be_lowered_by_the_environment(self):
        text = PARA * 150                                         # 1500 characters
        self.assertEqual(self.to_owner("--key", "L6a", stdin=text)[0], 0)
        self.assertEqual(len(self.texts()), 1)
        del self.calls[:]
        with mock.patch.dict(os.environ, {"ILINK_REPLY_TEXT_LIMIT": "600"}):
            rc, out = self.to_owner("--key", "L6b", stdin=text)
        self.assertEqual(rc, 0, out)
        self.assertGreater(len(self.texts()), 2)
        self.assertIn("cut at 600 characters", out)
        for sent in self.texts():
            self.assertLessEqual(len(sent), 600)

    def test_a_garbled_limit_means_the_default(self):
        with mock.patch.dict(os.environ, {"ILINK_REPLY_TEXT_LIMIT": "lots"}):
            rc, out = self.to_owner("--key", "L7", stdin=PARA * 150)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.texts()), 1)

    def test_the_bubbles_you_wrote_are_numbered_with_the_pieces(self):
        long_text = "\n\n".join(PARA * 190 for _ in range(3))     # 5704 chars -> 2 pieces
        stdin = f"short\n<<<bubble>>>\n{long_text}\n<<<bubble>>>\ntail"
        rc, out = self.to_owner("--key", "L8", stdin=stdin)
        self.assertEqual(rc, 0, out)
        texts = self.texts()
        self.assertEqual((texts[0], texts[-1]), ("short", "tail"))
        self.assertEqual(len(texts), 4)
        for i in range(1, 5):
            self.assertIn(f"REPLY_BUBBLE:{i}/4:SEND_OK", out)
        self.assertEqual(sorted(self.ledger()), ["L8-1", "L8-2", "L8-3", "L8-4"])
        self.assertIn("REPLY_SPLIT:1 ", out)

    def test_json_bubbles_are_cut_too(self):
        rc, out = self.to_owner("--key", "L9", "--json",
                                stdin=json.dumps(["hi", {"text": PARA * 450}]))
        self.assertEqual(rc, 0, out)
        texts = self.texts()
        self.assertEqual(texts[0], "hi")
        self.assertEqual("".join(texts[1:]), PARA * 450)
        self.assertGreater(len(texts), 2)

    def test_a_cut_code_block_arrives_as_blocks(self):
        code = "```python\n" + "\n".join(f"print({i:04d})" for i in range(700)) + "\n```"
        rc, out = self.to_owner("--key", "L10", stdin="Here you go:\n\n" + code)
        self.assertEqual(rc, 0, out)
        texts = self.texts()
        self.assertGreater(len(texts), 1)
        for sent in texts:
            self.assertFalse(open_at_end(sent), sent[-30:])
        self.assertEqual(re.findall(r"print\(\d{4}\)", "".join(texts)),
                         [f"print({i:04d})" for i in range(700)])

    # -- exactly once ------------------------------------------------------------
    def test_replaying_a_cut_reply_sends_nothing_more(self):
        text = "\n\n".join(PARA * 300 for _ in range(3))        # 3 pieces of one paragraph
        self.assertEqual(self.to_owner("--key", "R1", stdin=text)[0], 0)
        before = len(self.sends())
        self.assertEqual(before, 3)
        rc, out = self.to_owner("--key", "R1", stdin=text)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.sends()), before)
        for i in (1, 2, 3):
            self.assertIn(f"REPLY_BUBBLE:{i}/3:SEND_ALREADY_SENT", out)

    def test_a_failure_part_way_resumes_with_the_remaining_pieces(self):
        text = "\n\n".join(PARA * 300 for _ in range(3))
        self.script = [{"code": 0, "message_id": "m-1"}, {"code": 5, "errmsg": "boom"}]
        rc, out = self.to_owner("--key", "R2", stdin=text)
        self.assertEqual(rc, 1, out)
        self.assertIn("REPLY_BUBBLE:2/3:SEND_FAILED", out)
        self.assertIn("REPLY_FAILED:2/3", out)
        self.assertEqual(len(self.sends()), 2)
        failed_client_id = self.sends()[1].body["msg"]["client_id"]
        rc, out = self.to_owner("--key", "R2", stdin=text)
        self.assertEqual(rc, 0, out)
        self.assertIn("REPLY_BUBBLE:1/3:SEND_ALREADY_SENT", out)
        self.assertEqual(len(self.sends()), 4)
        self.assertEqual(self.sends()[2].body["msg"]["client_id"], failed_client_id)

    def test_the_same_key_with_other_long_text_is_refused(self):
        a = "\n\n".join(PARA * 300 for _ in range(3))
        b = "\n\n".join(PARA[::-1] * 300 for _ in range(3))
        self.assertEqual(self.to_owner("--key", "R3", stdin=a)[0], 0)
        rc, out = self.to_owner("--key", "R3", stdin=b)
        self.assertEqual(rc, 1)
        self.assertIn("KEY_BINDING_MISMATCH", out)
        self.assertEqual(len(self.sends()), 3)

    # -- refusals ------------------------------------------------------------------
    def test_a_text_that_cannot_fit_is_refused_before_it_is_cut(self):
        # one character past ten full bubbles: the fewest it could be is 11
        with mock.patch.object(ilink, "_split_text", wraps=ilink._split_text) as split:
            rc, out = self.to_owner("--key", "X1", stdin="字" * (4000 * 10 + 1))
        self.assertEqual(rc, 2, out)
        self.assertIn("REPLY_TOO_MANY:at least 11 bubbles", out)
        self.assertIn("send the long part as a file", out)
        self.assertEqual(self.sends(), [])
        split.assert_not_called()

    def test_the_early_refusal_counts_in_utf16_units(self):
        # 20001 emoji are 40002 units: 11 bubbles at least, though only 20001 characters
        with mock.patch.object(ilink, "_split_text", wraps=ilink._split_text) as split:
            rc, out = self.to_owner("--key", "X1b", stdin="😀" * 20001)
        self.assertEqual(rc, 2, out)
        self.assertIn("REPLY_TOO_MANY:at least 11 bubbles", out)
        split.assert_not_called()

    def test_ten_bubbles_by_length_is_still_allowed(self):
        text = "字" * (3983 * 10)               # ten full pieces, no more
        rc, out = self.to_owner("--key", "X1c", stdin=text)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.sends()), 10)
        self.assertEqual("".join(self.texts()), text)

    def test_media_bubbles_count_towards_the_early_refusal(self):
        img = os.path.join(self._dir, "pic.png")
        with open(img, "wb") as f:
            f.write(b"x")
        text = "\n<<<bubble>>>\n".join(["字" * 4001] + [f"<<<image:{img}>>>"] * 9)
        rc, out = self.to_owner("--key", "X1d", stdin=text)
        self.assertEqual(rc, 2, out)                 # 2 + 9 = 11 bubbles at least
        self.assertIn("REPLY_TOO_MANY:at least 11 bubbles", out)

    def test_a_reply_that_only_fails_to_fit_once_cut_is_refused_whole(self):
        text = "\n\n".join(PARA * 250 for _ in range(12))        # paragraph-aligned: 12 pieces
        rc, out = self.to_owner("--key", "X2", stdin=text)
        self.assertEqual(rc, 2, out)
        self.assertIn("REPLY_TOO_MANY:12 bubbles", out)
        self.assertIn("long text was cut at 4000 characters", out)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.ledger(), {})

    def test_the_bubble_count_after_cutting_may_be_exactly_the_maximum(self):
        text = "\n\n".join(PARA * 250 for _ in range(ilink.REPLY_MAX_BUBBLES))
        rc, out = self.to_owner("--key", "X3", stdin=text)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.sends()), ilink.REPLY_MAX_BUBBLES)

    def test_the_old_message_is_unchanged_when_nothing_was_cut(self):
        stdin = "\n<<<bubble>>>\n".join(str(i) for i in range(ilink.REPLY_MAX_BUBBLES + 1))
        rc, out = self.to_owner("--key", "X4", stdin=stdin)
        self.assertEqual(rc, 2)
        self.assertIn("REPLY_TOO_MANY:11 bubbles (at most 10); merge some of them", out)

    def test_a_piece_that_send_would_refuse_refuses_the_reply_before_any_bubble_leaves(self):
        # Only the second piece starts with "--" and no cut can avoid it (the rest
        # of the text is dashes), so the whole reply is refused, nothing sent.
        rc, out = self.to_owner("--key", "X5", stdin="A\n\n" + "-" * 6000)
        self.assertEqual(rc, 1, out)
        self.assertIn("REPLY_REFUSED:SEND_TEXT_LOOKS_LIKE_FLAG:2/2", out)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.ledger(), {})

    def test_the_queue_guard_still_comes_first(self):
        self.write_pending([{"message_id": "n1"}])
        rc, out = self.to_owner("--key", "X6", stdin=PARA * 450)
        self.assertEqual(rc, 4, out)
        self.assertIn("REPLY_STALE", out)
        self.assertNotIn("REPLY_SPLIT", out)
        self.assertEqual(self.sends(), [])

    def write_pending(self, msgs):
        with open(self.state_path("ilink-pending.json"), "w", encoding="utf-8") as f:
            json.dump({"msgs": msgs}, f)


if __name__ == "__main__":
    unittest.main()
