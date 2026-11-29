"""Conector do vidIQ contra um servidor MCP REAL (SDK v2) rodando localmente via HTTP.

As ferramentas falsas têm os mesmos nomes, parâmetros e formatos de saída das ferramentas reais
(catálogo tools/list do vidIQ de 29/11/2026). Valida o caminho completo do cliente: autenticação
por cabeçalho, initialize, tools/list com paginação, tools/call, leitura de conteúdo estruturado
e de texto JSON, e erro explícito quando a resposta não é JSON.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
import yaml
from mcp.server.mcpserver import MCPServer
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from raven.connectors.base import BadResponse, VideoSearchRequest
from raven.connectors.vidiq import VidIQConnector
from raven.settings import PROJECT_ROOT

GOOD_KEY = "chave-valida"
FIXTURES = Path(__file__).parent.parent / "fixtures"
CALLS: list[tuple[str, dict]] = []
QUALITY: list[dict] = []


def _server_app():  # type: ignore[no-untyped-def]
    mcp = MCPServer("vidiq-falso")

    # Sem output_schema no vidIQ real: devolve texto JSON (conteúdo não estruturado).
    @mcp.tool(structured_output=False)
    def vidiq_outliers(
        keyword: str = "",
        language: str | None = None,
        limit: int = 20,
        contentType: str | None = None,
        minViews: int | None = None,
        minSubscribers: int | None = None,
        minEngagementRate: float | None = None,
    ) -> str:
        QUALITY.append(
            {
                "contentType": contentType,
                "minViews": minViews,
                "minSubscribers": minSubscribers,
                "minEngagementRate": minEngagementRate,
            }
        )
        """Find viral, breakout, and overperforming YouTube videos."""
        CALLS.append(("vidiq_outliers", {"keyword": keyword, "language": language, "limit": limit}))
        if keyword.startswith("md:"):  # formato real observado em 29/11/2026
            return json.dumps(
                {"answer": (FIXTURES / "vidiq_outliers_markdown.txt").read_text(encoding="utf-8")}
            )
        videos = [
            {
                "videoId": "abcdefghijk",
                "title": f"{keyword} explicado",
                "viewCount": 1000,
                "outlierScore": 7.5,
                "channelTitle": "Canal A",
                "publishedAt": "2026-06-01T00:00:00Z",
            },
            {
                "videoId": "bcdefghijkl",
                "title": f"{keyword} em 10 minutos",
                "viewCount": 500,
                "outlierScore": 2.1,
            },
        ]
        return json.dumps({"videos": videos[:limit]})

    @mcp.tool()
    def vidiq_youtube_search(
        query: str, type: list[str] | None = None, regionCode: str | None = None, limit: int = 10
    ) -> dict:
        """Search all of YouTube for videos, channels, or playlists."""
        CALLS.append(
            ("vidiq_youtube_search", {"query": query, "type": type, "regionCode": regionCode, "limit": limit})
        )
        return {
            "results": [
                {"kind": "channel", "id": "UCxxxxxxxxxxxxxxxxxxxxxx", "title": "Canal sobre " + query},
                {
                    "kind": "video",
                    "id": "cdefghijklm",
                    "title": query + " documentário",
                    "viewCount": 42,
                    "channelTitle": "Canal B",
                    "publishedAt": "2025-01-02T00:00:00Z",
                    "outlierScore": 1.2,
                },
            ]
        }

    @mcp.tool()
    def vidiq_trending_videos(
        videoFormat: str,
        videoTitleLanguage: str | None = None,
        limit: int = 10,
        viewCountMin: int | None = None,
        subscriberCountMin: int | None = None,
    ) -> dict:
        QUALITY.append({"viewCountMin": viewCountMin, "subscriberCountMin": subscriberCountMin})
        """Find YouTube videos gaining views rapidly."""
        CALLS.append(
            (
                "vidiq_trending_videos",
                {"videoFormat": videoFormat, "videoTitleLanguage": videoTitleLanguage, "limit": limit},
            )
        )
        return {
            "videos": [
                {
                    "videoId": "trendvideo1",
                    "videoTitle": "Tendência",
                    "videoTitleLanguage": videoTitleLanguage,
                    "videoPublishedAt": "2026-11-20T10:00:00Z",
                    "channelId": "UCtttttttttttttttttttttt",
                    "channelTitle": "Canal T",
                    "viewCount": 12345,
                    "vph": 900.5,
                    "videoTags": [],
                }
            ]
        }

    @mcp.tool()
    def vidiq_balance() -> dict:
        """Check the user's current vidIQ credits balance."""
        return {
            "type": "limited",
            "totalCredits": 10,
            "renewableCredits": 10,
            "maxRenewableCredits": 150,
            "renewableResetsAt": "2026-12-15T00:00:00Z",
            "addOnCredits": 0,
        }

    @mcp.tool(structured_output=False)
    def vidiq_texto(keyword: str = "") -> str:
        """Ferramenta que responde em Markdown (para testar resposta ilegível)."""
        return "## Resultados\n1. Vídeo bom"

    app = mcp.streamable_http_app()

    async def auth(request, call_next):  # type: ignore[no-untyped-def]
        if request.headers.get("authorization") != f"Bearer {GOOD_KEY}":
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=auth)
    return app


@pytest.fixture(scope="module")
def mcp_url() -> Iterator[str]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(_server_app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "servidor MCP local não subiu"
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    CALLS.clear()
    QUALITY.clear()


def _configured_tool_map() -> dict:
    """Usa o mapeamento REAL de config/raven.yaml — o teste falha se a configuração divergir."""
    cfg = yaml.safe_load(Path(PROJECT_ROOT / "config" / "raven.yaml").read_text(encoding="utf-8"))
    return cfg["sources"]["vidiq"]["tool_map"]


async def test_check_lists_tools_with_v2_fields(mcp_url, ledger):
    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url)
    report = await conn.check(live=True)
    assert report.authenticated is True, report.detail
    assert report.observed["tools"] == 5
    assert report.observed["totalCredits"] == 10 and report.observed["renewableResetsAt"].startswith(
        "2026-12-15"
    )
    tools = {t["name"]: t for t in await conn.list_tools()}
    assert tools["vidiq_outliers"]["input_schema"]["properties"]["keyword"]["type"] == "string"


async def test_wrong_key_is_reported_clearly(mcp_url, ledger):
    report = await VidIQConnector("errada", ledger, mcp_url=mcp_url).check(live=True)
    assert report.authenticated is False
    assert "TaskGroup" not in report.detail
    assert "401" in report.detail


async def test_outliers_with_configured_map(mcp_url, ledger):
    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map())
    res = await conn.search_outliers(
        VideoSearchRequest(query="軍艦島 歴史", language="ja", region="JP", max_results=5)
    )
    assert CALLS[-1] == ("vidiq_outliers", {"keyword": "軍艦島 歴史", "language": "ja", "limit": 5})
    assert [v.platform_id for v in res.videos] == ["abcdefghijk", "bcdefghijkl"]
    v = res.videos[0]
    assert v.vendor_metrics == {"outlierScore": 7.5} and v.statistics["view_count"] == 1000
    assert v.published_at is not None and v.provenance.data_class == "outliers"
    assert res.ignored_filters == ["region"]  # país não é enviado a outliers (channelCountry ≠ mercado)
    assert res.cost.units == 5


async def test_unsupported_language_is_not_sent(mcp_url, ledger):
    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map())
    res = await conn.search_outliers(VideoSearchRequest(query="x", language="sv", max_results=3))
    assert "language" not in CALLS[-1][1] or CALLS[-1][1]["language"] is None
    assert res.ignored_filters == ["language"]


async def test_youtube_search_filters_videos_and_uses_region(mcp_url, ledger):
    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map())
    res = await conn.search_videos(
        VideoSearchRequest(query="Hashima", language="pt", region="br", max_results=80)
    )
    name, args = CALLS[-1]
    assert name == "vidiq_youtube_search"
    assert args["regionCode"] == "BR" and args["type"] == ["video"] and args["limit"] == 50  # max_limit
    assert [v.platform_id for v in res.videos] == ["cdefghijklm"]  # canal descartado
    assert res.videos[0].provenance.data_class == "youtube_search"
    assert res.ignored_filters == ["language"]


async def test_non_json_response_is_an_error_not_zero_results(mcp_url, ledger):
    conn = VidIQConnector(
        GOOD_KEY,
        ledger,
        mcp_url=mcp_url,
        tool_map={"outlier_search": {"tool": "vidiq_texto", "args": {"keyword": "{query}"}}},
    )
    with pytest.raises(BadResponse, match="não é JSON"):
        await conn.search_outliers(VideoSearchRequest(query="x"))


async def test_outliers_real_markdown_answer_format(mcp_url, ledger):
    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map())
    res = await conn.search_outliers(VideoSearchRequest(query="md:ponte", language="pt", max_results=20))
    assert [v.platform_id for v in res.videos] == ["AAAAAAAAAA1", "BBBBBBBBB-2", "CCCCCCCCC_3"]
    v = res.videos[1]
    assert v.vendor_metrics["breakoutScore"] == 317 and v.vendor_metrics["aiLabeled"] is True
    assert v.statistics["view_count"] == 411_400 and v.channel_id == "UCbbbbbbbbbbbbbbbbbbbbbb"
    assert res.raw_excerpt is None  # houve resultados: sem trecho de diagnóstico


async def test_discovery_feeds_use_configured_map(mcp_url, ledger):
    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map())
    out = await conn.discovery_feed("outliers", language="ja", region=None, limit=40)
    assert CALLS[-1] == (
        "vidiq_outliers",
        {"keyword": "", "language": "ja", "limit": 40},
    )  # sem palavra-chave
    assert out.videos  # servidor de teste devolve a lista padrão
    # filtros de qualidade do config real chegam à ferramenta
    assert QUALITY[-1] == {
        "contentType": "long",
        "minViews": 20000,
        "minSubscribers": 5000,
        "minEngagementRate": 0.02,
    }
    trend = await conn.discovery_feed("trending", language="pt", region=None, limit=80)
    name, args = CALLS[-1]
    assert name == "vidiq_trending_videos" and args == {
        "videoFormat": "long",
        "videoTitleLanguage": "pt",
        "limit": 50,
    }
    assert QUALITY[-1] == {"viewCountMin": 20000, "subscriberCountMin": 5000}
    v = trend.videos[0]
    assert v.platform_id == "trendvideo1" and v.title == "Tendência" and v.language_hint == "pt"
    assert v.vendor_metrics["vph"] == 900.5 and v.published_at is not None


async def test_discovery_feed_rejects_unsupported_language(mcp_url, ledger):
    from raven.connectors.base import CapabilityNotSupported

    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map())
    with pytest.raises(CapabilityNotSupported, match="sv"):
        await conn.discovery_feed("outliers", language="sv", region=None, limit=10)
    assert not CALLS  # nenhum crédito gasto


async def test_real_balance_blocks_before_spending(mcp_url, ledger):
    """O servidor de teste informa saldo 10: duas buscas (5 cada) passam, a terceira é barrada."""
    from raven.connectors.base import QuotaExceeded

    conn = VidIQConnector(GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map())
    assert await conn.real_balance() == 10
    await conn.search_outliers(VideoSearchRequest(query="a", language="en"))
    await conn.search_outliers(VideoSearchRequest(query="b", language="en"))
    with pytest.raises(QuotaExceeded, match="saldo insuficiente"):
        await conn.search_outliers(VideoSearchRequest(query="c", language="en"))
    assert len([c for c in CALLS if c[0] == "vidiq_outliers"]) == 2  # a terceira não chegou ao vidIQ


async def test_daily_budget_cap_message(mcp_url, ledger):
    from raven.connectors.base import QuotaExceeded

    conn = VidIQConnector(
        GOOD_KEY, ledger, mcp_url=mcp_url, tool_map=_configured_tool_map(), credits_per_day=4
    )
    with pytest.raises(QuotaExceeded, match="orçamento diário do RAVEN"):
        await conn.search_outliers(VideoSearchRequest(query="a", language="en"))
    assert not CALLS
