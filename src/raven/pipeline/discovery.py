"""Descoberta aberta: o que está em alta, por idioma e mercado, sem nichos pré-definidos.

feeds (outliers e em alta do vidIQ; lista oficial em alta do YouTube)
→ classificação por LLM (assunto, nicho, formato, sinais) → exclusão pelas categorias configuradas
→ agrupamento em assuntos (embeddings) → mapa nicho × idioma → fila de revisão.

Regras:
- Só vai ao LLM/embeddings o que a política da fonte permite (`llm_input`). O resto aparece no
  relatório como "não classificado (política)", sem ser descartado em silêncio.
- Quem exclui é o código, a partir de `discovery.excluded_categories`; o LLM apenas rotula.
- Conteúdo infantil e dependência de material de terceiros são SINAIS exibidos, não filtros.
- A ordem da fila é conveniência de revisão (nº de vídeos, maior breakout informado pela fonte),
  não um score: nenhuma métrica nova é calculada a partir de dados da fonte.
- Ausência de um assunto num feed não prova ausência de oferta naquele idioma (feeds são listas
  de topo); a investigação confirma.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from typing import Any

from pydantic import BaseModel, Field

from raven.connectors.base import Capability, Connector
from raven.context import current_run_id
from raven.domain import Use, VideoRef, stable_id
from raven.llm import prompts
from raven.llm.client import LLMClient
from raven.llm.safety import external_block
from raven.llm.schemas import ClassificationBatch, ClassifiedVideo
from raven.pipeline.evidence import EvidenceStore
from raven.pipeline.investigate import RECOVERABLE, Issue, ModelCall
from raven.pipeline.matching import cosine
from raven.policy import PolicyRegistry
from raven.settings import AppConfig
from raven.storage.ledger import Ledger
from raven.storage.runstore import RunStore, expiry, new_run_id

log = logging.getLogger(__name__)

NONE = "nenhuma"
DEFAULT_FEEDS = [("vidiq", "outliers"), ("vidiq", "trending"), ("youtube_data", "popular")]
SIMULATED_FEEDS = [("sim_outliers", "outliers"), ("sim_outliers", "trending"), ("sim_search", "popular")]


class DiscoveryRequest(BaseModel):
    languages: list[str]
    feeds: list[tuple[str, str]] = Field(default_factory=lambda: list(DEFAULT_FEEDS))
    allow_simulated: bool = False


class Candidate(BaseModel):
    video_id: str
    title: str
    channel: str | None = None
    url: str | None = None
    published_at: str | None = None
    language: str
    markets: list[str] = Field(default_factory=list)
    feeds: list[str] = Field(default_factory=list)  # "fonte:tipo:idioma|mercado[:categoria]"
    breakout: float | None = None  # informado pela fonte (exibição)
    views: float | None = None  # exibição: escala real por trás do breakout
    channel_subscribers: float | None = None
    evidence_id: str
    llm_allowed: bool
    status: str = "nao_classificado"  # mantido | excluido | nao_classificado
    classification: ClassifiedVideo | None = None


class DiscoveredSubject(BaseModel):
    id: str
    label: str
    topic_en: str
    niche: str
    video_ids: list[str]
    origin_language: str  # idioma com mais vídeos sustentando o assunto
    languages_seen: list[str]
    languages_not_seen: list[str]
    markets_seen: list[str]
    max_breakout: float | None
    max_views: float | None = None
    formats: list[str]
    lifespan: str
    kids_content: bool
    third_party_dependent: bool
    original_feasible: bool
    evidence_ids: list[str]


class DiscoveryResult(BaseModel):
    run_id: str
    request: DiscoveryRequest
    candidates: list[Candidate] = Field(default_factory=list)
    subjects: list[DiscoveredSubject] = Field(default_factory=list)
    niche_map: dict[str, dict[str, int]] = Field(default_factory=dict)  # nicho -> idioma -> vídeos
    excluded_counts: dict[str, int] = Field(default_factory=dict)
    shorts_skipped: int = 0
    categories_without_chart: list[str] = Field(default_factory=list)
    vendor_balances: dict[str, dict[str, float | None]] = Field(
        default_factory=dict
    )  # saldo real antes/depois
    feed_counts: dict[str, int] = Field(default_factory=dict)
    issues: list[Issue] = Field(default_factory=list)
    model_calls: list[ModelCall] = Field(default_factory=list)
    simulated: bool = False


def _breakout(v: VideoRef) -> float | None:
    vm = v.vendor_metrics
    for value in (
        (vm.get("outlier") or {}).get("outlierMultiplier"),
        vm.get("breakoutScore"),
        vm.get("outlierScore"),
    ):
        if isinstance(value, int | float):
            return float(value)
    return None


_ISO_DURATION = re.compile(r"^P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def duration_seconds(value: object) -> int | None:
    """'PT12M3S' (YouTube) ou '12:03' / '1:04:56' (vidIQ) -> segundos; None se desconhecido."""
    if not isinstance(value, str) or not value:
        return None
    m = _ISO_DURATION.match(value)
    if m and any(m.groups()):
        d, h, mi, s = (int(x) if x else 0 for x in m.groups())
        return ((d * 24 + h) * 60 + mi) * 60 + s
    if re.fullmatch(r"\d{1,2}(?::\d{2}){1,2}", value):
        total = 0
        for part in value.split(":"):
            total = total * 60 + int(part)
        return total
    return None


def _num(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def cluster(vectors: list[list[float]], threshold: float) -> list[list[int]]:
    """Agrupamento guloso: cada item entra no grupo de centroide mais similar (≥ limiar) ou abre um
    grupo novo. Os itens devem vir em ordem de prioridade (o primeiro vira o representante)."""
    groups: list[list[int]] = []
    centroids: list[list[float]] = []
    for i, vec in enumerate(vectors):
        best, best_sim = -1, threshold
        for g, c in enumerate(centroids):
            sim = cosine(vec, c)
            if sim >= best_sim:
                best, best_sim = g, sim
        if best < 0:
            groups.append([i])
            centroids.append(list(vec))
        else:
            groups[best].append(i)
            n = len(groups[best])
            centroids[best] = [(c * (n - 1) + x) / n for c, x in zip(centroids[best], vec, strict=True)]
    return groups


class Discoverer:
    def __init__(
        self,
        cfg: AppConfig,
        policies: PolicyRegistry,
        connectors: dict[str, Connector],
        llm: LLMClient,
        store: RunStore,
        ledger: Ledger,
    ) -> None:
        self.cfg = cfg
        self.policies = policies
        self.connectors = connectors
        self.llm = llm
        self.store = store
        self.ledger = ledger

    async def run(self, req: DiscoveryRequest) -> DiscoveryResult:
        run_id = new_run_id("disc")
        token = current_run_id.set(run_id)
        ev = EvidenceStore(self.policies, allow_simulated=req.allow_simulated)
        result = DiscoveryResult(run_id=run_id, request=req)
        descriptions: dict[str, str] = {}
        try:
            await self._balances(req, result, "antes")
            await self._collect(req, result, ev, descriptions)
            await self._balances(req, result, "depois")
            await self._classify(result, descriptions)
            self._exclude(result)
            await self._group(req, result)
        finally:
            current_run_id.reset(token)
            result.simulated = self.llm.simulated or any(e.provenance.simulated for e in ev.all())
            self._persist(result, ev)
        return result

    async def _balances(self, req: DiscoveryRequest, result: DiscoveryResult, moment: str) -> None:
        """Saldo real das fontes que o informam sem custo (vidIQ), para medir o consumo verdadeiro."""
        for source in sorted({s for s, _ in req.feeds}):
            conn = self.connectors.get(source)
            reader = getattr(conn, "real_balance", None)
            if reader is None:
                continue
            try:
                value = await reader(max_age_s=0)
            except RECOVERABLE as exc:
                result.issues.append(Issue(stage="saldo", source=source, error=str(exc)))
                value = None
            result.vendor_balances.setdefault(source, {})[moment] = value

    # ---- 1. coleta ---------------------------------------------------------------------------

    def _feed_targets(self, source: str, kind: str, language: str) -> list[tuple[str | None, str | None]]:
        """(idioma, mercado) por chamada. Lista em alta do YouTube é por país; os demais, por idioma."""
        if kind == "popular":
            return [
                (language, m.code) for m in self.cfg.markets if m.languages and m.languages[0] == language
            ]
        return [(language, None)]

    async def _collect(
        self, req: DiscoveryRequest, result: DiscoveryResult, ev: EvidenceStore, descriptions: dict[str, str]
    ) -> None:
        dc = self.cfg.discovery
        by_lang: dict[str, dict[str, Candidate]] = defaultdict(dict)
        for language in req.languages:
            for source, kind in req.feeds:
                conn = self.connectors.get(source)
                if (
                    conn is None
                    or not conn.supports(Capability.DISCOVERY_FEED)
                    or kind not in conn.info.feed_kinds
                ):
                    result.issues.append(
                        Issue(stage="descoberta", source=source, error=f"feed {kind} indisponível")
                    )
                    continue
                for lang, market in self._feed_targets(source, kind, language):
                    try:
                        categories = await conn.feed_categories(kind, market)
                    except RECOVERABLE as exc:
                        result.issues.append(
                            Issue(
                                stage="descoberta", market=market, source=source, error=f"categorias: {exc}"
                            )
                        )
                        categories = [("", "geral")]
                    for cid, ctitle in categories:
                        if cid and cid in dc.youtube_skip_categories:
                            continue  # equivalem às categorias excluídas (Música, Games)
                        tag = f"{source}:{kind}:{market or lang}" + (f":{ctitle}" if cid else "")
                        try:
                            res = await conn.discovery_feed(
                                kind,
                                language=lang,
                                region=market,
                                limit=dc.feeds.get(kind, 30),
                                category=cid or None,
                            )
                        except RECOVERABLE as exc:
                            result.issues.append(
                                Issue(stage="descoberta", market=market, source=source, error=f"{tag}: {exc}")
                            )
                            continue
                        result.feed_counts[tag] = len(res.videos)
                        if (
                            cid
                            and not res.videos
                            and res.raw_excerpt
                            and res.raw_excerpt.startswith("sem lista")
                        ):
                            result.categories_without_chart.append(f"{market}: {ctitle}")
                            continue
                        if not res.videos and res.raw_excerpt and not cid:
                            result.issues.append(
                                Issue(
                                    stage="descoberta",
                                    market=market,
                                    source=source,
                                    error=f"feed vazio: {res.raw_excerpt[:300]}",
                                )
                            )
                        kept = [v for v in res.videos if not self._too_short(v)]
                        result.shorts_skipped += len(res.videos) - len(kept)
                        self._absorb(kept, tag, language, market, by_lang[language], ev, descriptions)
        result.candidates = [c for bucket in by_lang.values() for c in bucket.values()]

    def _too_short(self, v: VideoRef) -> bool:
        limit = self.cfg.discovery.min_duration_seconds
        if not limit:
            return False
        seconds = duration_seconds(v.vendor_metrics.get("duration"))
        return seconds is not None and seconds < limit

    def _absorb(
        self,
        videos: list[VideoRef],
        tag: str,
        language: str,
        market: str | None,
        bucket: dict[str, Candidate],
        ev: EvidenceStore,
        descriptions: dict[str, str],
    ) -> None:
        """Incorpora vídeos de um feed, sem repetição por idioma e respeitando o limite por idioma."""
        for v in videos:
            cand = bucket.get(v.platform_id)
            if cand is None:
                if len(bucket) >= self.cfg.discovery.max_candidates_per_language:
                    continue
                e = ev.add_video(
                    v, market=market, language=language, extra={"role": "descoberta", "feed": tag}
                )
                cand = Candidate(
                    video_id=v.platform_id,
                    title=v.title,
                    channel=v.channel_title,
                    url=e.url,
                    published_at=v.published_at.isoformat() if v.published_at else None,
                    language=language,
                    breakout=_breakout(v),
                    views=_num(v.statistics.get("view_count")),
                    channel_subscribers=_num(v.statistics.get("channel_subscribers")),
                    evidence_id=e.id,
                    llm_allowed=ev.allows(e, Use.LLM_INPUT),
                )
                bucket[v.platform_id] = cand
                descriptions[f"{v.platform_id}|{language}"] = (v.description or "")[:300]
            cand.feeds.append(tag)
            if market and market not in cand.markets:
                cand.markets.append(market)
            b = _breakout(v)
            if b is not None and (cand.breakout is None or b > cand.breakout):
                cand.breakout = b

    # ---- 2. classificação --------------------------------------------------------------------

    async def _classify(self, result: DiscoveryResult, descriptions: dict[str, str]) -> None:
        dc = self.cfg.discovery
        todo = [c for c in result.candidates if c.llm_allowed]
        excluded = [{"id": x.id, "label": x.label} for x in dc.excluded_categories]
        niches: list[str] = [n.label for n in self.cfg.niches]
        by_id = {c.video_id + "|" + c.language: c for c in todo}
        for start in range(0, len(todo), dc.classification_batch):
            batch = todo[start : start + dc.classification_batch]
            payload = [
                {
                    "candidate_id": f"{c.video_id}|{c.language}",
                    "title": c.title,
                    "channel": c.channel,
                    "language": c.language,
                    "description": descriptions.get(f"{c.video_id}|{c.language}", ""),
                }
                for c in batch
            ]
            try:
                res = await self.llm.structured(
                    task="classification",
                    instructions=prompts.DISCOVERY_CLASSIFY.instructions,
                    user_input=external_block("categorias_excluidas", excluded)
                    + "\n"
                    + external_block("nichos_conhecidos", sorted(set(niches)))
                    + "\n"
                    + external_block("videos", payload),
                    output_model=ClassificationBatch,
                    prompt_version=prompts.DISCOVERY_CLASSIFY.version,
                )
            except RECOVERABLE as exc:
                result.issues.append(Issue(stage="classificacao", error=str(exc)))
                continue
            result.model_calls.append(
                ModelCall(
                    task=res.task,
                    model=res.model,
                    prompt_version=res.prompt_version,
                    cached=res.cached,
                    input_tokens=res.input_tokens,
                    cached_tokens=res.cached_tokens,
                    output_tokens=res.output_tokens,
                    usd=res.usd,
                    latency_ms=res.latency_ms,
                    simulated=res.simulated,
                )
            )
            for item in res.output.items:
                cand = by_id.get(item.candidate_id)
                if cand is None:
                    continue
                cand.classification = item
                niches.append(item.niche)

    # ---- 3. exclusão -------------------------------------------------------------------------

    def _exclude(self, result: DiscoveryResult) -> None:
        valid = {x.id for x in self.cfg.discovery.excluded_categories}
        counts: Counter[str] = Counter()
        for c in result.candidates:
            if c.classification is None:
                c.status = "nao_classificado"
                continue
            cat = c.classification.excluded_category
            if cat in valid:
                c.status = "excluido"
                counts[cat] += 1
            else:
                if cat != NONE:
                    result.issues.append(
                        Issue(stage="classificacao", error=f"categoria desconhecida ignorada: {cat!r}")
                    )
                c.status = "mantido"
        result.excluded_counts = dict(counts)

    # ---- 4. agrupamento e mapa ---------------------------------------------------------------

    async def _group(self, req: DiscoveryRequest, result: DiscoveryResult) -> None:
        kept = [c for c in result.candidates if c.status == "mantido" and c.classification]
        if not kept:
            return
        kept.sort(key=lambda c: (c.breakout is None, -(c.breakout or 0)))
        try:
            vectors = await self.llm.embed([c.classification.topic_en for c in kept if c.classification])
        except RECOVERABLE as exc:
            result.issues.append(Issue(stage="agrupamento", source="openai", error=str(exc)))
            return
        niche_map: dict[str, Counter[str]] = defaultdict(Counter)
        subjects: list[DiscoveredSubject] = []
        for group in cluster(vectors, self.cfg.discovery.cluster_similarity):
            members = [kept[i] for i in group]
            cls = [m.classification for m in members if m.classification]
            lead = cls[0]
            niche = Counter(x.niche.strip().lower() for x in cls).most_common(1)[0][0]
            langs = sorted({m.language for m in members})
            lang_counts = Counter(m.language for m in members)
            origin = max(langs, key=lambda lang: (lang_counts[lang], -langs.index(lang)))
            for m in members:
                niche_map[niche][m.language] += 1
            breakouts = [m.breakout for m in members if m.breakout is not None]
            views = [m.views for m in members if m.views is not None]
            subjects.append(
                DiscoveredSubject(
                    id=f"d-{stable_id(lead.topic_en.lower())}",
                    label=lead.topic_pt,
                    topic_en=lead.topic_en,
                    niche=niche,
                    video_ids=[m.video_id for m in members],
                    origin_language=origin,
                    languages_seen=langs,
                    languages_not_seen=[lang for lang in req.languages if lang not in langs],
                    markets_seen=sorted({mk for m in members for mk in m.markets}),
                    max_breakout=max(breakouts) if breakouts else None,
                    max_views=max(views) if views else None,
                    formats=sorted({x.format for x in cls}),
                    lifespan=Counter(x.lifespan for x in cls).most_common(1)[0][0],
                    kids_content=any(x.kids_content for x in cls),
                    third_party_dependent=sum(x.depends_on_third_party_material for x in cls) > len(cls) / 2,
                    original_feasible=any(x.original_version_feasible for x in cls),
                    evidence_ids=[m.evidence_id for m in members],
                )
            )
        subjects.sort(key=lambda s: (-len(s.video_ids), -(s.max_breakout or 0)))
        result.subjects = subjects
        result.niche_map = {
            n: dict(c) for n, c in sorted(niche_map.items(), key=lambda kv: -sum(kv[1].values()))
        }

    # ---- persistência ------------------------------------------------------------------------

    def _persist(self, result: DiscoveryResult, ev: EvidenceStore) -> None:
        from raven.pipeline.discovery_report import render_discovery_report

        rid = result.run_id
        sources = sorted({e.provenance.source_id for e in ev.all()} - {"internal"})
        self.store.write_json(
            rid,
            "manifest.json",
            {
                "run_id": rid,
                "kind": "discovery",
                "simulated": result.simulated,
                "request": result.request.model_dump(mode="json"),
                "sources": sources,
                "subjects": len(result.subjects),
                "candidates": len(result.candidates),
                "expires_at": expiry([self.policies.get(s).retention_days for s in sources]),
                "prompt_versions": {prompts.DISCOVERY_CLASSIFY.name: prompts.DISCOVERY_CLASSIFY.version},
                "issues": len(result.issues),
            },
        )
        for c in result.candidates:
            self.store.append_jsonl(rid, "candidates.jsonl", c)
        for e in ev.all():
            self.store.append_jsonl(rid, "evidence.jsonl", e)
        for m in result.model_calls:
            self.store.append_jsonl(rid, "llm_calls.jsonl", m)
        for i in result.issues:
            self.store.append_jsonl(rid, "issues.jsonl", i)
        self.store.write_json(rid, "subjects.json", [s.model_dump(mode="json") for s in result.subjects])
        costs = self.ledger.run_summary(rid)
        self.store.write_json(rid, "costs.json", costs)
        self.store.write_text(rid, "report.md", render_discovery_report(result, self.cfg, costs))


def subject_investigation_targets(subject: dict[str, Any] | DiscoveredSubject, cfg: AppConfig) -> list[str]:
    """Mercados a investigar: um por idioma em que o assunto NÃO apareceu (hipótese de lacuna).
    Se apareceu em todos, um por idioma exceto o de origem (concorrência em todos os mercados).
    Nunca devolve vazio enquanto houver mais de um mercado configurado."""
    s = subject if isinstance(subject, DiscoveredSubject) else DiscoveredSubject.model_validate(subject)
    first_market: dict[str, str] = {}
    for m in cfg.markets:
        if m.languages and m.languages[0] not in first_market:
            first_market[m.languages[0]] = m.code
    targets = [first_market[lang] for lang in s.languages_not_seen if lang in first_market]
    if not targets:
        targets = [code for lang, code in first_market.items() if lang != s.origin_language]
    if not targets:
        targets = [m.code for m in cfg.markets][1:]
    return targets
