"""Leitura de respostas do vidIQ: nunca transformar "não entendi" em "zero resultados"."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from raven.connectors.base import BadResponse
from raven.connectors.vidiq import declared_count, parse_markdown_videos, raw_excerpt, videos_from_response


def res(structured=None, text: str | None = None) -> SimpleNamespace:
    content = [SimpleNamespace(type="text", text=text)] if text is not None else []
    return SimpleNamespace(structured_content=structured, content=content, is_error=False)


VIDEO = {"videoId": "abcdefghijk", "title": "Hashima explicado", "breakoutScore": 9.1}


def test_structured_list_of_videos():
    assert [v["_video_id"] for v in videos_from_response(res({"videos": [VIDEO]}))] == ["abcdefghijk"]


def test_result_envelope_with_json_string_is_opened():
    # Servidores MCP costumam embrulhar a saída em {"result": "<json>"}.
    found = videos_from_response(res({"result": json.dumps({"outliers": [VIDEO]})}))
    assert found and found[0]["_title"] == "Hashima explicado"


def test_text_json_used_when_structured_has_no_videos():
    found = videos_from_response(res({"summary": "20 vídeos"}, text=json.dumps({"videos": [VIDEO]})))
    assert [v["_video_id"] for v in found] == ["abcdefghijk"]


def test_unknown_record_format_is_an_error_with_excerpt():
    unknown = {"items": [{"yt": "abcdefghijk", "headline": "Hashima", "score": 3}]}
    with pytest.raises(BadResponse, match="não reconhecido") as exc:
        videos_from_response(res(unknown))
    assert "headline" in str(exc.value)  # trecho da resposta vai junto, para ajustar o leitor


def test_genuinely_empty_response_with_metadata_is_not_an_error():
    assert videos_from_response(res({"meta": {"page": 1, "limit": 20}, "videos": []})) == []


def test_markdown_text_is_an_error():
    with pytest.raises(BadResponse, match="não é JSON"):
        videos_from_response(res(None, text="## Resultados\n1. Vídeo"))


def test_raw_excerpt_contains_both_parts_and_is_bounded():
    out = raw_excerpt(res({"a": "x" * 10_000}, text="texto"), limit=500)
    assert len(out) == 500 and out.startswith('{"structured_content"')


FIXTURE = (Path(__file__).parent.parent / "fixtures" / "vidiq_outliers_markdown.txt").read_text(
    encoding="utf-8"
)


def test_markdown_parser_reads_real_format():
    recs = parse_markdown_videos(FIXTURE)
    assert [r["videoId"] for r in recs] == ["AAAAAAAAAA1", "BBBBBBBBB-2", "CCCCCCCCC_3"]  # bloco 4 truncado
    a, b, c = recs
    assert a["title"] == "Como uma ponte suspensa sobreviveu a um terremoto"
    assert a["channelTitle"] == "Canal Fictício A" and a["channelCountry"] == "US"
    assert a["channelId"] == "UCaaaaaaaaaaaaaaaaaaaaaa" and a["subscriberCount"] == 503
    assert a["viewCount"] == 2400 and a["breakoutScore"] == 2.5 and a["vph"] == 0.9
    assert a["engagementRate"] == pytest.approx(0.009) and a["publishedAt"] == "2026-07-15T00:00:00Z"
    assert a["duration"] == "12:29" and a["aiLabeled"] is False
    assert b["subscriberCount"] == 1_300_000 and b["viewCount"] == pytest.approx(411_400)
    assert "channelCountry" not in b  # país ausente não é inventado
    assert b["breakoutScore"] == 317 and b["aiLabeled"] is True and b["duration"] == "1:04:56"
    assert c["title"] == "Vídeo · com · separadores no título" and c["vph"] == 0
    assert declared_count(FIXTURE) == 4


def test_answer_envelope_with_markdown_becomes_videos():
    found = videos_from_response(res({"answer": FIXTURE}))
    assert [v["_video_id"] for v in found] == ["AAAAAAAAAA1", "BBBBBBBBB-2", "CCCCCCCCC_3"]


def test_declared_results_but_unparseable_is_an_error():
    weird = 'Found 20 breakout long-form videos for "x".\n\n1) Algo — videoId: XYZ'
    with pytest.raises(BadResponse, match="não reconhecido"):
        videos_from_response(res({"answer": weird}))


def test_declared_zero_is_genuinely_empty():
    assert videos_from_response(res({"answer": 'Found 0 breakout long-form videos for "x".'})) == []


def test_markdown_in_plain_text_content():
    found = videos_from_response(res(None, text=FIXTURE))
    assert len(found) == 3
