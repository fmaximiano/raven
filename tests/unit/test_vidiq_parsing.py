"""Leitura de respostas do vidIQ: nunca transformar "não entendi" em "zero resultados"."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from raven.connectors.base import BadResponse
from raven.connectors.vidiq import raw_excerpt, videos_from_response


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
