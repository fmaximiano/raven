"""Descoberta aberta: funil, política, agrupamento, falhas isoladas e alvos de investigação."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
import respx

from raven.connectors.base import (
    CallCost,
    Capability,
    Connector,
    ConnectorInfo,
    ConnectorStatus,
    HealthReport,
    UpstreamError,
    VideoSearchRequest,
    VideoSearchResult,
)
from raven.connectors.registry import build_connectors
from raven.connectors.youtube_data import YouTubeDataConnector
from raven.domain import Provenance, VideoRef
from raven.llm.client import FakeLLM
from raven.llm.fake_handlers import heuristic_handler
from raven.pipeline.discovery import (
    SIMULATED_FEEDS,
    DiscoveredSubject,
    Discoverer,
    DiscoveryRequest,
    cluster,
    subject_investigation_targets,
)
from raven.settings import Secrets

YT = "https://www.googleapis.com/youtube/v3"


async def test_simulated_discovery_funnel(cfg, policies, ledger, store):
    conns = build_connectors(cfg, Secrets(_env_file=None), ledger, simulate=True)
    res = await Discoverer(cfg, policies, conns, FakeLLM(heuristic_handler), store, ledger).run(
        DiscoveryRequest(languages=["en", "pt", "ja"], feeds=SIMULATED_FEEDS, allow_simulated=True)
    )
    assert res.simulated
    statuses = {c.status for c in res.candidates}
    assert statuses == {"mantido", "excluido"}
    assert set(res.excluded_counts) == {"music", "gaming", "celebrity_gossip"}
    labels = [s.label for s in res.subjects]
    assert "desenho infantil de dinossauros" in labels  # infantil não é excluído
    kids = next(s for s in res.subjects if "infantil" in s.label)
    assert kids.kids_content is True
    assert not any("musical" in s.label or "gameplay" in s.label for s in res.subjects)
    # mesmo assunto em três idiomas vira UM assunto
    ponte = next(s for s in res.subjects if s.label.startswith("ponte suspensa"))
    assert ponte.languages_seen == ["en", "ja", "pt"] and ponte.languages_not_seen == []
    run = store.root / res.run_id
    for f in (
        "manifest.json",
        "candidates.jsonl",
        "subjects.json",
        "report.md",
        "evidence.jsonl",
        "costs.json",
    ):
        assert (run / f).exists(), f
    report = (run / "report.md").read_text(encoding="utf-8")
    assert "DESCOBERTA SIMULADA" in report and "Não é um score" in report and "Mapa de nichos" in report
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["kind"] == "discovery" and manifest["subjects"] == len(res.subjects)


class FakeVidIQ(Connector):
    """Fornecedor real (não simulado) com política pendente para llm_input."""

    info = ConnectorInfo(
        source_id="vidiq",
        name="vidIQ (teste)",
        connector_version="t",
        api_version="t",
        status=ConnectorStatus.REAL,
        capabilities=[Capability.DISCOVERY_FEED],
        feed_kinds=["outliers"],
        supports_language_filter=True,
        supports_region_filter=False,
        data_classes=["outliers"],
        cost_unit="credits",
    )

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def check(self, live: bool = False) -> HealthReport:
        return HealthReport(source_id="vidiq", configured=True)

    async def discovery_feed(self, kind, *, language, region, limit, category=None):  # type: ignore[no-untyped-def]
        if self.fail:
            raise UpstreamError("vidiq", "falha simulada no fornecedor")
        v = VideoRef(
            platform_id="VIDIQ000001",
            title="Título secreto do vidIQ",
            channel_title="Canal X",
            vendor_metrics={"breakoutScore": 42.0},
            provenance=Provenance(source_id="vidiq", data_class="outliers"),
        )
        return VideoSearchResult(
            request=VideoSearchRequest(query="", language=language),
            videos=[v],
            cost=CallCost(units=5, unit="credits"),
            latency_ms=1,
        )


def _mock_popular() -> None:
    respx.get(f"{YT}/videoCategories").respond(
        json={
            "items": [
                {"id": "10", "snippet": {"title": "Música", "assignable": True}},
                {"id": "27", "snippet": {"title": "Educação", "assignable": True}},
                {"id": "30", "snippet": {"title": "Filmes", "assignable": False}},
            ]
        }
    )
    respx.get(f"{YT}/videos").respond(
        json={
            "etag": "e",
            "items": [
                {
                    "id": "POPULAR0001",
                    "snippet": {
                        "title": "How the Roman aqueducts worked",
                        "channelTitle": "Canal Y",
                        "publishedAt": "2026-11-01T00:00:00Z",
                        "defaultAudioLanguage": "en",
                    },
                    "statistics": {"viewCount": "999999"},
                    "contentDetails": {"duration": "PT12M"},
                },
            ],
        }
    )


def _pending_vidiq_policy(tmp_path):
    """Política com llm_input do vidIQ pendente (estado anterior à decisão do operador)."""
    from raven.policy import PolicyRegistry
    from raven.settings import PROJECT_ROOT

    raw = (PROJECT_ROOT / "config" / "source_policies.yaml").read_text(encoding="utf-8")
    raw = raw.replace(
        "outliers:       {display: allow, llm_input: allow",
        "outliers:       {display: allow, llm_input: pending",
    )
    p = tmp_path / "pending.yaml"
    p.write_text(raw, encoding="utf-8")
    return PolicyRegistry.load(p)


@respx.mock
async def test_pending_policy_keeps_vendor_titles_out_of_llm(cfg, ledger, store, tmp_path):
    _mock_popular()
    llm = FakeLLM(heuristic_handler)
    conns = {"vidiq": FakeVidIQ(), "youtube_data": YouTubeDataConnector("K", ledger, min_interval_s=0)}
    res = await Discoverer(cfg, _pending_vidiq_policy(tmp_path), conns, llm, store, ledger).run(
        DiscoveryRequest(languages=["en"], feeds=[("vidiq", "outliers"), ("youtube_data", "popular")])
    )
    sent = " ".join(u for _, u in llm.calls)
    assert "Título secreto do vidIQ" not in sent  # política: llm_input pendente
    assert "Roman aqueducts" in sent and "999999" not in sent  # metadados sim; estatísticas não
    by_id = {c.video_id: c for c in res.candidates}
    assert by_id["VIDIQ000001"].status == "nao_classificado" and by_id["VIDIQ000001"].llm_allowed is False
    assert by_id["POPULAR0001"].status == "mantido"
    report = (store.root / res.run_id / "report.md").read_text(encoding="utf-8")
    assert "Não classificados" in report and "llm_input" in report and "Título secreto do vidIQ" in report


@respx.mock
async def test_operator_policy_classifies_vidiq_and_youtube_by_category(cfg, policies, ledger, store):
    _mock_popular()
    llm = FakeLLM(heuristic_handler)
    conns = {"vidiq": FakeVidIQ(), "youtube_data": YouTubeDataConnector("K", ledger, min_interval_s=0)}
    res = await Discoverer(cfg, policies, conns, llm, store, ledger).run(
        DiscoveryRequest(languages=["en"], feeds=[("vidiq", "outliers"), ("youtube_data", "popular")])
    )
    sent = " ".join(u for _, u in llm.calls)
    assert "Título secreto do vidIQ" in sent  # liberado por decisão do operador (29/11/2026)
    assert "999999" not in sent  # estatísticas do YouTube continuam fora do LLM
    by_id = {c.video_id: c for c in res.candidates}
    assert by_id["VIDIQ000001"].status == "mantido"
    # YouTube: categorias por país; Música (10) pulada e "Filmes" (não atribuível) ignorada
    video_calls = [c.request.url.params for c in respx.calls if c.request.url.path.endswith("/videos")]
    assert {p.get("videoCategoryId") for p in video_calls} == {"27"}
    assert {p["regionCode"] for p in video_calls} == {"US", "GB"}  # mercados de língua inglesa
    assert by_id["POPULAR0001"].markets == ["US", "GB"]
    assert any(tag.endswith(":Educação") for tag in by_id["POPULAR0001"].feeds)
    assert by_id["POPULAR0001"].views == 999999  # exibição (escala), não vai ao LLM
    report = (store.root / res.run_id / "report.md").read_text(encoding="utf-8")
    assert "1M views" in report and "42x" in report


@respx.mock
async def test_feed_failure_is_isolated(cfg, policies, ledger, store):
    _mock_popular()
    conns = {
        "vidiq": FakeVidIQ(fail=True),
        "youtube_data": YouTubeDataConnector("K", ledger, min_interval_s=0),
    }
    res = await Discoverer(cfg, policies, conns, FakeLLM(heuristic_handler), store, ledger).run(
        DiscoveryRequest(languages=["en"], feeds=[("vidiq", "outliers"), ("youtube_data", "popular")])
    )
    assert any(i.source == "vidiq" and "falha simulada" in i.error for i in res.issues)
    assert [c.video_id for c in res.candidates] == ["POPULAR0001"]


def test_cluster_threshold():
    a, b, c = [1.0, 0.0], [0.99, 0.14], [0.0, 1.0]
    assert cluster([a, b, c], threshold=0.95) == [[0, 1], [2]]
    assert cluster([a, b, c], threshold=0.999) == [[0], [1], [2]]


def test_investigation_targets_follow_gap_hypothesis(cfg):
    base = dict(
        id="d",
        label="x",
        topic_en="x",
        niche="n",
        video_ids=["v"],
        max_breakout=None,
        formats=[],
        lifespan="perene",
        kids_content=False,
        third_party_dependent=False,
        original_feasible=True,
        evidence_ids=[],
    )
    seen_ja = DiscoveredSubject(
        **base,
        origin_language="ja",
        languages_seen=["ja"],
        languages_not_seen=["en", "pt"],
        markets_seen=["JP"],
    )
    assert subject_investigation_targets(seen_ja, cfg) == ["US", "BR"]
    everywhere = DiscoveredSubject(
        **base,
        origin_language="en",
        languages_seen=["en", "pt"],
        languages_not_seen=[],
        markets_seen=["US", "BR"],
    )
    # visto em todos os idiomas: um mercado por idioma, exceto o de origem (o de mais vídeos: ja)
    seen_all = DiscoveredSubject(
        **base,
        origin_language="ja",
        languages_seen=["de", "en", "es", "fr", "ja", "pt"],
        languages_not_seen=[],
        markets_seen=[m.code for m in cfg.markets],
    )
    assert subject_investigation_targets(seen_all.model_dump(), cfg) == ["US", "BR", "MX", "DE", "FR"]
    assert subject_investigation_targets(everywhere, cfg)  # nunca vazio


@respx.mock
async def test_youtube_most_popular_contract(ledger):
    _mock_popular()
    res = await YouTubeDataConnector("K", ledger, min_interval_s=0).discovery_feed(
        "popular", language="en", region="us", limit=80
    )
    params = respx.calls[0].request.url.params
    assert params["chart"] == "mostPopular" and params["regionCode"] == "US" and params["maxResults"] == "50"
    v = res.videos[0]
    assert v.platform_id == "POPULAR0001" and v.provenance.data_class == "metadata"
    assert v.published_at == datetime(2026, 11, 1, tzinfo=UTC) and res.cost.units == 1
    assert res.ignored_filters == ["language"]


async def test_youtube_popular_requires_region(ledger):
    from raven.connectors.base import CapabilityNotSupported

    with pytest.raises(CapabilityNotSupported):
        await YouTubeDataConnector("K", ledger).discovery_feed(
            "popular", language="en", region=None, limit=10
        )


def test_duration_parsing():
    from raven.pipeline.discovery import duration_seconds

    assert duration_seconds("PT45S") == 45
    assert duration_seconds("PT12M3S") == 723
    assert duration_seconds("PT1H2M") == 3720
    assert duration_seconds("P1DT1S") == 86401
    assert duration_seconds("12:29") == 749
    assert duration_seconds("1:04:56") == 3896
    assert duration_seconds(None) is None and duration_seconds("abc") is None


@respx.mock
async def test_category_without_chart_and_shorts_are_handled(cfg, policies, ledger, store):
    respx.get(f"{YT}/videoCategories").respond(
        json={
            "items": [
                {"id": "27", "snippet": {"title": "Educação", "assignable": True}},
                {"id": "28", "snippet": {"title": "Ciência e tecnologia", "assignable": True}},
            ]
        }
    )

    def videos(request):  # type: ignore[no-untyped-def]
        import httpx

        if request.url.params.get("videoCategoryId") == "27":
            return httpx.Response(
                404,
                json={
                    "error": {
                        "message": "Requested entity was not found.",
                        "errors": [{"reason": "notFound"}],
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "LONGVIDEO01",
                        "snippet": {"title": "Why garbage trucks have two steering wheels"},
                        "statistics": {"viewCount": "6700000"},
                        "contentDetails": {"duration": "PT9M10S"},
                    },
                    {
                        "id": "SHORTVIDEO1",
                        "snippet": {"title": "dog in pillow fort"},
                        "statistics": {"viewCount": "27900000"},
                        "contentDetails": {"duration": "PT38S"},
                    },
                ]
            },
        )

    respx.get(f"{YT}/videos").mock(side_effect=videos)
    conns = {"youtube_data": YouTubeDataConnector("K", ledger, min_interval_s=0)}
    res = await Discoverer(cfg, policies, conns, FakeLLM(heuristic_handler), store, ledger).run(
        DiscoveryRequest(languages=["ja"], feeds=[("youtube_data", "popular")])
    )
    assert [c.video_id for c in res.candidates] == ["LONGVIDEO01"]  # Short descartado
    assert res.shorts_skipped == 1
    assert res.categories_without_chart == ["JP: Educação"]
    assert not res.issues  # categoria sem lista não é falha
    report = (store.root / res.run_id / "report.md").read_text(encoding="utf-8")
    assert "Descartados por duração" in report and "Categorias sem lista em alta" in report


class BalancedVidIQ(FakeVidIQ):
    def __init__(self) -> None:
        super().__init__()
        self.balance_value = 140.0

    async def real_balance(self, max_age_s: float = 60.0) -> float | None:
        return self.balance_value

    async def discovery_feed(self, kind, *, language, region, limit, category=None):  # type: ignore[no-untyped-def]
        self.balance_value -= 3  # o fornecedor cobrou menos do que o documentado (5)
        return await super().discovery_feed(kind, language=language, region=region, limit=limit)


async def test_report_shows_real_vs_estimated_vendor_consumption(cfg, policies, ledger, store):
    res = await Discoverer(
        cfg, policies, {"vidiq": BalancedVidIQ()}, FakeLLM(heuristic_handler), store, ledger
    ).run(DiscoveryRequest(languages=["en", "ja"], feeds=[("vidiq", "outliers")]))
    assert res.vendor_balances["vidiq"] == {"antes": 140.0, "depois": 134.0}
    report = (store.root / res.run_id / "report.md").read_text(encoding="utf-8")
    assert "consumo real **6**" in report
