from io import BytesIO

import pytest

from dataforge_workbench.subtitles.errors import SubtitleFailure
from dataforge_workbench.subtitles.parser import iter_decoded_lines, parse_selected

VI = "Tiếng Việt có dấu đầy đủ"
ASS_HEADER = "[Events]\nFormat: Start, End, Text\n"


def _parse(kind, text):
    stream = BytesIO(text.encode("utf-8"))
    return list(parse_selected(iter_decoded_lines(stream), kind))


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(("kind", "text"), [
    ("srt", f"007\n00:00:01,230 --> 00:00:02,500\n<i>{VI}</i>\n<b>Hai</b>"),
    ("webvtt", f"WEBVTT\n\nintro\n00:01.230 --> 00:02.500\n<i>{VI}</i>\n<b>Hai</b>"),
    ("ass", ASS_HEADER + r"Dialogue: 0:00:01.23,0:00:02.50,{\i1}" + VI + r"{\i0}\NHai"),
])
def test_bom_multiline_formatting_and_eof(kind, text, newline):
    cue, = _parse(kind, "\ufeff" + text.replace("\n", newline))
    assert (cue.start_ms, cue.end_ms) == (1230, 2500)
    assert cue.content == VI + "\nHai"


def test_srt_source_order_is_independent_of_missing_or_repeated_numbers():
    cues = _parse("srt", "007\n00:00:00,000 --> 00:00:01,000\nA\n\n"
                         "00:00:01,000 --> 00:00:02,000\nB\n\n"
                         "007\n00:00:02,000 --> 00:00:03,000\nC")
    assert [(c.source_cue_ordinal, c.cue_identifier, c.content) for c in cues] == [
        (0, "007", "A"), (1, None, "B"), (2, "007", "C"),
    ]


@pytest.mark.parametrize(("kind", "template", "start"), [
    ("srt", "{} --> 00:00:02,000\nA", "00:00:01,000"),
    ("webvtt", "WEBVTT\n\n{} --> 00:02.000\nA", "00:01.000"),
    ("ass", ASS_HEADER + "Dialogue: {},0:00:02.00,A", "0:00:01.00"),
])
@pytest.mark.parametrize(("invalid", "code"), [
    ("negative", "DF260"), ("seconds", "DF260"), ("malformed", "DF260"), ("reversed", "DF261"),
])
def test_invalid_timestamps(kind, template, start, invalid, code):
    timestamp = {
        "negative": "-" + start, "seconds": start.replace(":01", ":60"),
        "malformed": start[:-1], "reversed": start.replace(":01", ":03"),
    }[invalid]
    with pytest.raises(SubtitleFailure) as error:
        _parse(kind, template.format(timestamp))
    assert error.value.code == code
