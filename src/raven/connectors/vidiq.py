"""vidIQ via MCP remoto (https://mcp.vidiq.com/mcp).

Fatos observados em 29/11/2026 (teste autenticado + catálogo tools/list, 88 ferramentas):
- Chave somente-leitura com `Authorization: Bearer` funciona a partir de um backend.
- `vidiq_outliers`: filtro `language` (título; en, es, ko, de, hi, ar, th, pl, it, ja, fr, tr, ru,
  pt, uk). Buscas fora do inglês cobrem só os últimos 6 meses. `channelCountry` é o país-sede do
  canal, NÃO o mercado/público — por isso não é usado como filtro de mercado.
- `vidiq_youtube_search`: busca geral no YouTube com `regionCode`, sem filtro de idioma.
- Pesquisas custam 5 créditos por chamada (descrição de cada ferramenta).

O mapeamento capacidade -> ferramenta fica em `config/raven.yaml` (sources.vidiq.tool_map).
O formato de resposta de `vidiq_outliers` não tem schema publicado: a leitura é tolerante e
uma resposta ilegível vira erro explícito (BadResponse), nunca "zero resultados".
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, ClassVar

from raven.connectors.base import (
    AuthError,
    BadResponse,
    CallCost,
    Capability,
    CapabilityNotSupported,
    Connector,
    ConnectorError,
    ConnectorInfo,
    ConnectorStatus,
    HealthReport,
    NotConfigured,
    QuotaExceeded,
    VideoSearchRequest,
    VideoSearchResult,
)
from raven.context import current_run_id
from raven.domain import Provenance, VideoRef
from raven.storage.ledger import Ledger, start_of_utc_day

SOURCE_ID = "vidiq"
DEFAULT_MCP_URL = "https://mcp.vidiq.com/mcp"
RESEARCH_CREDITS = 5


def _field(obj: Any, *names: str, default: Any = None) -> Any:
    """Lê o primeiro atributo existente (SDK MCP v2 usa snake_case; v1 usava camelCase)."""
    for n in names:
        value = getattr(obj, n, None)
        if value is not None:
            return value
    return default


def root_cause(exc: BaseException) -> str:
    """Desembrulha ExceptionGroup (anyio) até a causa real, para mensagens úteis."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"


def _walk_dicts(obj: Any) -> Iterator[dict[str, Any]]:
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_dicts(v)


def extract_videos(payload: Any) -> list[dict[str, Any]]:
    """Normalização tolerante: procura objetos com id de vídeo e título em qualquer nível.

    Ignora canais e playlists (`kind` diferente de "video"), presentes em vidiq_youtube_search."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for d in _walk_dicts(payload):
        if d.get("kind") not in (None, "video"):
            continue
        vid = d.get("videoId") or d.get("video_id") or d.get("youtubeId")
        if not vid and isinstance(d.get("id"), str) and len(d["id"]) == 11:
            vid = d["id"]
        title = d.get("title") or d.get("videoTitle")
        if isinstance(vid, str) and isinstance(title, str) and vid not in seen:
            seen.add(vid)
            found.append({**d, "_video_id": vid, "_title": title})
    return found


class VidIQConnector(Connector):
    info = ConnectorInfo(
        source_id=SOURCE_ID,
        name="vidIQ (MCP)",
        connector_version="0.1.0",
        api_version="mcp",
        status=ConnectorStatus.REAL,
        capabilities=[Capability.OUTLIER_SEARCH, Capability.VIDEO_SEARCH, Capability.DISCOVERY_FEED],
        feed_kinds=["outliers", "trending"],
        supports_language_filter=True,  # vidiq_outliers.language
        supports_region_filter=True,  # vidiq_youtube_search.regionCode
        data_classes=["outliers", "youtube_search"],
        cost_unit="credits",
        docs=["https://vidiq.com/mcp/", "https://support.vidiq.com/en/articles/15082430-vidiq-mcp"],
        limitations=[
            "Somente MCP (sem REST); chave somente-leitura funciona a partir do servidor",
            "Outliers fora do inglês cobrem só os últimos 6 meses",
            "Outliers filtram idioma do título, não mercado; busca geral filtra região, não idioma",
            "5 créditos por chamada de pesquisa; créditos compartilhados com o app",
            "Plano Free: 150 créditos/mês (~30 pesquisas); MAX: 6.000",
        ],
    )

    def __init__(
        self,
        api_key: str | None,
        ledger: Ledger,
        *,
        mcp_url: str = DEFAULT_MCP_URL,
        tool_map: dict[str, dict[str, Any]] | None = None,
        credits_per_day: int = 150,
        usd_per_credit: float = 49 / 6000,  # MAX mensal (estimativa contábil)
    ) -> None:
        self._key = api_key
        self.ledger = ledger
        self.mcp_url = mcp_url
        # Ex.: {"outlier_search": {"tool": "vidiq_outliers", "args": {"keyword": "{query}"}}}
        self.tool_map = tool_map or {}
        self.credits_per_day = credits_per_day
        self.usd_per_credit = usd_per_credit
        self._balance_cache: tuple[float, float | None] | None = None

    async def _session_call(
        self, method: str, name: str | None = None, args: dict[str, Any] | None = None
    ) -> Any:
        if not self._key:
            raise NotConfigured(SOURCE_ID, "RAVEN_VIDIQ_API_KEY ausente")
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        client = create_mcp_http_client(headers={"Authorization": f"Bearer {self._key}"})
        http_errors: list[int] = []

        async def _record_status(response: Any) -> None:
            if response.status_code >= 400:
                http_errors.append(response.status_code)

        client.event_hooks["response"].append(_record_status)  # o SDK descarta o status HTTP
        try:
            async with (
                client,
                streamable_http_client(self.mcp_url, http_client=client) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                tools = await self._all_tools(session)  # também habilita cabeçalhos x-mcp-header
                if method == "list_tools":
                    return tools
                return await session.call_tool(name or "", args or {})
        except ConnectorError:
            raise
        except Exception as exc:
            text = root_cause(exc)
            if http_errors:
                text = f"HTTP {http_errors[-1]} do servidor MCP ({text})"
            if any(code in (401, 403) for code in http_errors) or any(
                k in text for k in ("nauthorized", "orbidden")
            ):
                raise AuthError(
                    SOURCE_ID, f"{text[:300]} — chave recusada ou formato de cabeçalho diferente"
                ) from exc
            raise ConnectorError(SOURCE_ID, f"falha MCP: {text[:300]}") from exc

    @staticmethod
    async def _all_tools(session: Any, max_pages: int = 20) -> list[Any]:
        from mcp_types import PaginatedRequestParams

        tools: list[Any] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params = PaginatedRequestParams(cursor=cursor) if cursor else None
            page = await session.list_tools(params=params)
            tools.extend(page.tools)
            cursor = _field(page, "next_cursor", "nextCursor")
            if not cursor:
                break
        return tools

    async def list_tools(self) -> list[dict[str, Any]]:
        tools = await self._session_call("list_tools")
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": _field(t, "input_schema", "inputSchema"),
                "output_schema": _field(t, "output_schema", "outputSchema"),
            }
            for t in tools
        ]

    async def check(self, live: bool = False) -> HealthReport:
        if not self._key:
            return HealthReport(source_id=SOURCE_ID, configured=False, detail="chave ausente")
        if not live:
            return HealthReport(
                source_id=SOURCE_ID, configured=True, detail="tool_map vazio" if not self.tool_map else ""
            )
        try:
            tools = await self.list_tools()
        except ConnectorError as exc:
            return HealthReport(source_id=SOURCE_ID, configured=True, authenticated=False, detail=str(exc))
        observed: dict[str, Any] = {"tools": len(tools)}
        if any(t["name"] == "vidiq_balance" for t in tools):
            observed.update(await self.balance())
        return HealthReport(
            source_id=SOURCE_ID,
            configured=True,
            authenticated=True,
            detail="tools/list e saldo responderam (sem custo)",
            observed=observed,
        )

    async def real_balance(self, max_age_s: float = 60.0) -> float | None:
        """Saldo real de créditos (vidiq_balance, 0 créditos), com cache curto. None se indisponível."""
        now = time.monotonic()
        if self._balance_cache and now - self._balance_cache[0] <= max_age_s:
            return self._balance_cache[1]
        info = await self.balance()
        total = info.get("totalCredits")
        value = float(total) if isinstance(total, int | float) else None
        self._balance_cache = (now, value)
        return value

    async def _ensure_credits(self, credits: int) -> None:
        """Duas travas: (1) orçamento diário do operador, estimado pelo ledger; (2) saldo REAL no
        vidIQ, que prevalece sobre estimativas (o custo documentado pode divergir do cobrado)."""
        used = self.ledger.units_since(SOURCE_ID, start_of_utc_day())
        if used + credits > self.credits_per_day:
            raise QuotaExceeded(
                SOURCE_ID,
                f"orçamento diário do RAVEN atingido ({used:.0f}/{self.credits_per_day} créditos "
                "estimados hoje; ajuste sources.vidiq.credits_per_day)",
            )
        real = await self.real_balance()
        if real is not None and real < credits:
            raise QuotaExceeded(
                SOURCE_ID, f"saldo insuficiente no vidIQ ({real:.0f} créditos; custo {credits})"
            )
        if self._balance_cache and real is not None:
            self._balance_cache = (
                self._balance_cache[0],
                real - credits,
            )  # desconto otimista até a próxima leitura

    async def balance(self) -> dict[str, Any]:
        """Saldo de créditos via vidiq_balance (0 créditos). Falha aqui não invalida o teste."""
        try:
            res = await self._session_call("call_tool", "vidiq_balance", {})
        except ConnectorError as exc:
            return {"saldo": f"indisponível ({str(exc)[:120]})"}
        data = _field(res, "structured_content", "structuredContent")
        if not isinstance(data, dict):
            try:
                data = json.loads(_content_text(res))
            except ValueError:
                return {"saldo": "formato não reconhecido"}
        keys = (
            "totalCredits",
            "renewableCredits",
            "maxRenewableCredits",
            "renewableResetsAt",
            "addOnCredits",
            "type",
        )
        return {k: data[k] for k in keys if isinstance(data, dict) and k in data}

    def _build_args(self, spec: dict[str, Any], req: VideoSearchRequest) -> tuple[dict[str, Any], list[str]]:
        """Preenche os argumentos da ferramenta a partir do pedido; devolve (args, filtros ignorados)."""
        languages = spec.get("languages")
        language_ok = bool(req.language) and (not languages or req.language in languages)
        values: dict[str, Any] = {
            "query": req.query,
            "limit": min(req.max_results, int(spec.get("max_limit", req.max_results))),
            "language": req.language if language_ok else None,
            "region": req.region.upper() if req.region else None,
            "published_after": req.published_after.strftime("%Y-%m-%dT%H:%M:%SZ")
            if req.published_after
            else None,
        }
        args: dict[str, Any] = {}
        used: set[str] = set()
        for k, template in (spec.get("args") or {}).items():
            if isinstance(template, str) and template.startswith("{") and template.endswith("}"):
                name = template[1:-1]
                v = values.get(name)
                if v not in ("", None):
                    args[k] = v
                    used.add(name)
            else:
                args[k] = template  # constante (ex.: type=["video"])
        requested = {
            "language": req.language,
            "region": req.region,
            "published_after": req.published_after,
        }
        ignored = [f for f, v in requested.items() if v and f not in used]
        return args, ignored

    async def _call_mapped(self, capability: Capability | str, req: VideoSearchRequest) -> VideoSearchResult:
        key = capability.value if isinstance(capability, Capability) else capability
        spec = self.tool_map.get(key)
        if not spec:
            raise CapabilityNotSupported(
                SOURCE_ID, f"tool_map.{key} não configurado (veja o catálogo em Fontes)"
            )
        credits = int(spec.get("credits", RESEARCH_CREDITS))
        await self._ensure_credits(credits)
        args, ignored = self._build_args(spec, req)
        t0 = time.perf_counter()
        ok = False
        try:
            res = await self._session_call("call_tool", spec["tool"], args)
            ok = not _field(res, "is_error", "isError", default=False)
        finally:
            self.ledger.record(
                source_id=SOURCE_ID,
                operation=f"mcp.{spec['tool']}",
                units=credits,  # custo informado na descrição da ferramenta
                unit="credits",
                usd=credits * self.usd_per_credit,
                run_id=current_run_id.get(),
                ok=ok,
            )
        if not ok:
            raise ConnectorError(
                SOURCE_ID, f"ferramenta {spec['tool']} retornou erro: {_content_text(res)[:300]}"
            )
        data_class = str(spec.get("data_class", "outliers"))
        found = videos_from_response(res)
        videos = [_to_video(d, spec["tool"], data_class) for d in found][: req.max_results]
        return VideoSearchResult(
            request=req,
            videos=videos,
            cost=CallCost(units=credits, unit="credits", usd=credits * self.usd_per_credit),
            latency_ms=(time.perf_counter() - t0) * 1000,
            applied_filters={k: v for k, v in args.items() if k != "keyword" and k != "query"},
            ignored_filters=ignored,
            raw_excerpt=None if videos else raw_excerpt(res),
        )

    async def diagnose(self, req: VideoSearchRequest) -> dict[str, Any]:
        """Uma chamada real de busca de outliers (custa créditos) devolvendo a resposta bruta."""
        spec = self.tool_map.get(Capability.OUTLIER_SEARCH.value)
        if not spec:
            raise CapabilityNotSupported(SOURCE_ID, "tool_map.outlier_search não configurado")
        args, _ignored = self._build_args(spec, req)
        credits = int(spec.get("credits", RESEARCH_CREDITS))
        ok = False
        try:
            res = await self._session_call("call_tool", spec["tool"], args)
            ok = not _field(res, "is_error", "isError", default=False)
        finally:
            self.ledger.record(
                source_id=SOURCE_ID,
                operation=f"mcp.{spec['tool']}.diagnostico",
                units=credits,
                unit="credits",
                usd=credits * self.usd_per_credit,
                run_id=current_run_id.get(),
                ok=ok,
            )
        parsed: str
        try:
            parsed = f"{len(videos_from_response(res))} vídeo(s) reconhecido(s)"
        except BadResponse as exc:
            parsed = str(exc)
        return {
            "tool": spec["tool"],
            "args": args,
            "is_error": not ok,
            "parsed": parsed,
            "raw": raw_excerpt(res, 20000),
        }

    async def search_outliers(self, req: VideoSearchRequest) -> VideoSearchResult:
        return await self._call_mapped(Capability.OUTLIER_SEARCH, req)

    FEEDS: ClassVar[dict[str, str]] = {"outliers": "outlier_feed", "trending": "trending_feed"}

    async def discovery_feed(
        self, kind: str, *, language: str | None, region: str | None, limit: int, category: str | None = None
    ) -> VideoSearchResult:
        key = self.FEEDS.get(kind)
        if key is None:
            raise CapabilityNotSupported(SOURCE_ID, f"feed desconhecido: {kind}")
        spec = self.tool_map.get(key) or {}
        langs = spec.get("languages")
        if language and langs and language not in langs:
            raise CapabilityNotSupported(SOURCE_ID, f"{spec.get('tool')} não aceita o idioma {language}")
        return await self._call_mapped(
            key, VideoSearchRequest(query="", language=language, region=region, max_results=limit)
        )

    async def search_videos(self, req: VideoSearchRequest) -> VideoSearchResult:
        cap = (
            Capability.VIDEO_SEARCH
            if Capability.VIDEO_SEARCH.value in self.tool_map
            else Capability.OUTLIER_SEARCH
        )
        return await self._call_mapped(cap, req)


def _content_text(res: Any) -> str:
    return "".join(getattr(c, "text", "") or "" for c in (getattr(res, "content", None) or []))


# ---- respostas em Markdown (formato real de vidiq_outliers, observado em 29/11/2026) ----------
#
# Found 20 breakout long-form videos for "...".
# ### 1. Título
# - **Channel:** Nome · 503 subscribers · US · channelId `UC...`
# - **Performance:** 2.4K views · 2.5x breakout · 0.9 views/hour · 0.9% engagement
# - **Details:** published 2026-07-15 (4 months ago) · 12:29 · AI-labeled
# - **Video:** videoId `UKFpEuHac9Y` · thumbnail https://...

_BLOCK = re.compile(r"^#{2,4}\s*\d+\.\s*(?P<title>.+?)\s*$", re.M)
_FIELD = re.compile(r"^\s*[-*]\s*\*\*(?P<key>[^*:]+):?\*\*:?\s*(?P<value>.*)$", re.M)
_VIDEO_ID = re.compile(r"videoId\s*`?(?P<id>[A-Za-z0-9_-]{11})`?")
_CHANNEL_ID = re.compile(r"channelId\s*`?(?P<id>UC[A-Za-z0-9_-]{22})`?")
_DECLARED = re.compile(r"Found\s+(?P<n>\d+)\b", re.I)
_NUM = r"(?P<num>[\d.,]+)\s*(?P<suf>[KMB])?"


def _compact_number(num: str, suffix: str | None) -> float | None:
    try:
        value = float(num.replace(",", ""))
    except ValueError:
        return None
    return value * {"K": 1e3, "M": 1e6, "B": 1e9}.get((suffix or "").upper(), 1)


def _metric(text: str, pattern: str) -> float | None:
    m = re.search(_NUM + pattern, text, re.I)
    return _compact_number(m.group("num"), m.group("suf")) if m else None


def parse_markdown_videos(text: str) -> list[dict[str, Any]]:
    """Converte a lista em Markdown do vidIQ em registros; blocos incompletos são ignorados."""
    starts = list(_BLOCK.finditer(text))
    out: list[dict[str, Any]] = []
    for i, m in enumerate(starts):
        block = text[m.end() : starts[i + 1].start() if i + 1 < len(starts) else len(text)]
        vid = _VIDEO_ID.search(block)
        if not vid:
            continue  # bloco truncado ou sem id: não inventa
        fields = {f.group("key").strip().lower(): f.group("value") for f in _FIELD.finditer(block)}
        rec: dict[str, Any] = {"videoId": vid.group("id"), "title": m.group("title")}
        channel = fields.get("channel", "")
        if channel:
            parts = [p.strip() for p in channel.split("·")]
            rec["channelTitle"] = parts[0] or None
            rec["subscriberCount"] = _metric(channel, r"\s*subscribers")
            country = next((p for p in parts[1:] if re.fullmatch(r"[A-Z]{2}", p)), None)
            rec["channelCountry"] = country
            cid = _CHANNEL_ID.search(channel)
            rec["channelId"] = cid.group("id") if cid else None
        perf = fields.get("performance", "")
        if perf:
            rec["viewCount"] = _metric(perf, r"\s*views\b(?!/)")
            rec["breakoutScore"] = _metric(perf, r"x\s*breakout")
            rec["vph"] = _metric(perf, r"\s*views/hour")
            eng = _metric(perf, r"%\s*engagement")
            rec["engagementRate"] = eng / 100 if eng is not None else None
        details = fields.get("details", "")
        if details:
            d = re.search(r"published\s+(\d{4}-\d{2}-\d{2})", details)
            rec["publishedAt"] = f"{d.group(1)}T00:00:00Z" if d else None
            dur = re.search(r"·\s*(\d{1,2}(?::\d{2}){1,2})", details)
            rec["duration"] = dur.group(1) if dur else None
            rec["aiLabeled"] = "AI-labeled" in details
        out.append({k: v for k, v in rec.items() if v is not None})
    return out


def declared_count(text: str) -> int | None:
    m = _DECLARED.search(text)
    return int(m.group("n")) if m else None


def _strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def raw_excerpt(res: Any, limit: int = 4000) -> str:
    """Trecho da resposta bruta (estruturada + texto) para diagnóstico de formato."""
    parts: dict[str, Any] = {}
    structured = _field(res, "structured_content", "structuredContent")
    if structured is not None:
        parts["structured_content"] = structured
    text = _content_text(res)
    if text:
        parts["text"] = text
    return json.dumps(parts, ensure_ascii=False, default=str)[:limit]


def _expand_json_strings(obj: Any, depth: int = 0) -> Any:
    """Abre JSON embutido em strings (ex.: {"result": "{...}"}), comum em servidores MCP."""
    if depth > 4:
        return obj
    if isinstance(obj, str):
        t = obj.strip()
        if t[:1] in "{[":
            try:
                return _expand_json_strings(json.loads(t), depth + 1)
            except ValueError:
                return obj
        return obj
    if isinstance(obj, dict):
        return {k: _expand_json_strings(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_json_strings(v, depth + 1) for v in obj]
    return obj


def _has_records(obj: Any) -> bool:
    """Há registros quando alguma lista contém objetos (ex.: {"items": [{...}]}).
    Objetos soltos, como {"meta": {"page": 1}}, não contam."""
    if isinstance(obj, list):
        return any(isinstance(x, dict) for x in obj) or any(_has_records(x) for x in obj)
    if isinstance(obj, dict):
        return any(_has_records(v) for v in obj.values())
    return False


def videos_from_response(res: Any) -> list[dict[str, Any]]:
    """Extrai vídeos da resposta. Nunca devolve vazio em silêncio quando há registros: um formato
    não reconhecido viraria um falso "zero resultados" nas métricas do benchmark."""
    candidates: list[Any] = []
    structured = _field(res, "structured_content", "structuredContent")
    if structured is not None:
        candidates.append(_expand_json_strings(structured))
    text = _content_text(res).strip()
    text_error: str | None = None
    if text:
        try:
            candidates.append(_expand_json_strings(json.loads(text)))
        except ValueError:
            text_error = f"resposta não é JSON (início: {text[:200]!r})"
    if not candidates and not text:
        raise BadResponse(SOURCE_ID, "resposta sem conteúdo")
    for payload in candidates:
        found = extract_videos(payload)
        if found:
            return found
    # Markdown dentro de strings (formato real de vidiq_outliers: {"answer": "### 1. ..."}).
    texts = [t for p in candidates for t in _strings(p)] + ([text] if text_error else [])
    for t in texts:
        records = parse_markdown_videos(t)
        if records:
            return extract_videos(records)
    declared = max((declared_count(t) or 0 for t in texts), default=0)
    mentions_videos = any("videoid" in t.lower() for t in texts)
    if declared > 0 or mentions_videos or any(_has_records(p) for p in candidates):
        raise BadResponse(SOURCE_ID, f"formato de resposta não reconhecido: {raw_excerpt(res, 600)}")
    if text_error and not structured:
        raise BadResponse(SOURCE_ID, text_error)
    return []  # vazio de verdade


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _to_video(d: dict[str, Any], tool: str, data_class: str) -> VideoRef:
    metric_keys = ("outlierScore", "breakoutScore", "score", "vph", "engagementRate", "aiLabeled", "duration")
    return VideoRef(
        platform_id=d["_video_id"],
        title=d["_title"],
        channel_id=d.get("channelId"),
        channel_title=d.get("channelTitle") or d.get("channel_name"),
        description=(d.get("description") or None) if isinstance(d.get("description"), str) else None,
        published_at=_parse_dt(d.get("publishedAt") or d.get("videoPublishedAt")),
        language_hint=d.get("videoTitleLanguage") or d.get("language"),
        statistics={
            "view_count": d.get("viewCount") if d.get("viewCount") is not None else d.get("views"),
            "channel_subscribers": d.get("subscriberCount"),
        },
        vendor_metrics={k: d[k] for k in metric_keys if d.get(k) is not None},
        provenance=Provenance(source_id=SOURCE_ID, data_class=data_class, endpoint=f"mcp:{tool}"),
        metrics_data_class=data_class,
    )
