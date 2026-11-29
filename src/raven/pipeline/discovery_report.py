"""Relatório Markdown da descoberta aberta."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from raven.pipeline.discovery import DiscoveryResult
    from raven.settings import AppConfig


def _compact(n: float | None) -> str:
    """999999 -> "1M"; 2400 -> "2.4K"; 503 -> "503" (arredonda antes de escolher a unidade)."""
    if n is None:
        return "—"
    units = ["", "K", "M", "B"]
    i, v = 0, float(n)
    while abs(v) >= 999.95 and i < len(units) - 1:
        v /= 1000
        i += 1
    text = f"{v:.1f}".rstrip("0").rstrip(".")
    return text + units[i]


def _scale(c: Any) -> str:
    """Escala por trás do breakout: views do vídeo e inscritos do canal, quando a fonte informa."""
    parts = []
    if c.views is not None:
        parts.append(f"{_compact(c.views)} views")
    if c.channel_subscribers is not None:
        parts.append(f"canal {_compact(c.channel_subscribers)}")
    if c.breakout:
        parts.append(f"{c.breakout:g}x")
    return " · ".join(parts)


def _cell(text: Any, limit: int = 90) -> str:
    return str(text if text is not None else "—").replace("|", "/").replace("\n", " ")[:limit]


def render_discovery_report(result: DiscoveryResult, cfg: AppConfig, costs: list[dict[str, Any]]) -> str:
    out: list[str] = []
    if result.simulated:
        out.append(
            "> ⚠️ **DESCOBERTA SIMULADA.** Dados e classificações sintéticos; nada aqui é evidência real.\n\n"
        )
    langs = result.request.languages
    out.append(f"# Descoberta aberta — `{result.run_id}`\n\n")
    out.append(
        f"Idiomas: {', '.join(langs)} · feeds: {', '.join(f'{s}:{k}' for s, k in result.request.feeds)}\n\n"
    )

    status = Counter(c.status for c in result.candidates)
    out.append("## Funil\n\n| Etapa | Vídeos |\n|---|---|\n")
    if result.shorts_skipped:
        out.append(
            f"| Descartados por duração (< {cfg.discovery.min_duration_seconds // 60} min, ex.: Shorts) | {result.shorts_skipped} |\n"
        )
    out.append(f"| Coletados (sem repetição por idioma) | {len(result.candidates)} |\n")
    out.append(f"| Não classificados (política da fonte ou falha) | {status.get('nao_classificado', 0)} |\n")
    out.append(f"| Excluídos por categoria | {status.get('excluido', 0)} |\n")
    out.append(f"| Mantidos | {status.get('mantido', 0)} |\n")
    out.append(f"| **Assuntos** (agrupados) | **{len(result.subjects)}** |\n\n")
    if result.categories_without_chart:
        out.append(
            "**Categorias sem lista em alta no YouTube** (não é erro; o YouTube não mantém lista para elas): "
            + ", ".join(result.categories_without_chart)
            + ".\n\n"
        )
    for source, bal in result.vendor_balances.items():
        before, after = bal.get("antes"), bal.get("depois")
        estimated = sum(
            float(row["units"])
            for row in costs
            if row["source_id"] == source and row.get("unit") == "credits"
        )
        if before is not None and after is not None:
            out.append(
                f"**Créditos do {source}:** saldo antes {before:g}, depois {after:g} → consumo real "
                f"**{before - after:g}** (estimado pelo custo documentado: {estimated:g}).\n\n"
            )
        else:
            out.append(
                f"**Créditos do {source}:** saldo não disponível (antes: {before}, depois: {after}).\n\n"
            )

    if result.excluded_counts:
        labels = {x.id: x.label for x in cfg.discovery.excluded_categories}
        out.append(
            "**Excluídos por categoria:** "
            + "; ".join(
                f"{labels.get(k, k)}: {v}"
                for k, v in sorted(result.excluded_counts.items(), key=lambda kv: -kv[1])
            )
            + "\n\n"
        )
    kids = sum(
        1
        for c in result.candidates
        if c.status == "mantido" and c.classification and c.classification.kids_content
    )
    if kids:
        out.append(
            f"**Conteúdo infantil (mantido, sinalizado):** {kids} vídeo(s). Vídeos feitos para crianças têm regras próprias no YouTube (anúncios não personalizados, comentários desativados).\n\n"
        )

    if result.niche_map:
        out.append(
            "## Mapa de nichos × idiomas\n\nVídeos mantidos por nicho e idioma do feed. Uma célula vazia indica que o nicho não apareceu nos feeds daquele idioma, o que **não** prova ausência de oferta.\n\n"
        )
        out.append("| Nicho | " + " | ".join(langs) + " | Total |\n|---|" + "---|" * (len(langs) + 1) + "\n")
        for niche, by_lang in result.niche_map.items():
            out.append(
                f"| {_cell(niche, 40)} | "
                + " | ".join(str(by_lang.get(lang, "")) for lang in langs)
                + f" | {sum(by_lang.values())} |\n"
            )
        out.append("\n")

    if result.subjects:
        out.append(
            "## Assuntos para revisão\n\nOrdem: nº de vídeos que sustentam o assunto e maior *breakout* informado pela fonte. **Não é um score.** "
            "O *breakout* compara o vídeo com a média do próprio canal (30x num canal de 500 views é pouco): veja as views ao lado.\n\n"
        )
        out.append(
            "| # | Assunto | Nicho | Visto em | Não visto em | Vídeos | Views máx. | Breakout máx. | Vida útil | Sinais |\n|---|---|---|---|---|---|---|---|---|---|\n"
        )
        for i, s in enumerate(result.subjects, 1):
            flags = [
                f
                for f, on in (
                    ("infantil", s.kids_content),
                    ("depende de material de terceiros", s.third_party_dependent),
                    ("versão original difícil", not s.original_feasible),
                )
                if on
            ]
            out.append(
                f"| {i} | {_cell(s.label, 70)} | {_cell(s.niche, 30)} | {', '.join(s.languages_seen)} | {', '.join(s.languages_not_seen) or '—'} | "
                f"{len(s.video_ids)} | {_compact(s.max_views)} | {f'{s.max_breakout:g}x' if s.max_breakout else '—'} | {s.lifespan} | {', '.join(flags) or '—'} |\n"
            )
        out.append("\n### Evidências por assunto\n\n")
        cands = {(c.video_id): c for c in result.candidates}
        for i, s in enumerate(result.subjects, 1):
            out.append(f"**{i}. {_cell(s.label, 120)}** ({s.niche})\n\n")
            for vid in s.video_ids[:8]:
                c = cands.get(vid)
                if c:
                    meta = " · ".join(
                        x for x in (_cell(c.channel, 40), c.language, ", ".join(c.feeds), _scale(c)) if x
                    )
                    title = f"[{_cell(c.title, 100)}]({c.url})" if c.url else _cell(c.title, 100)
                    out.append(f"- {title} — {meta}\n")
            out.append("\n")

    pending = [c for c in result.candidates if c.status == "nao_classificado"]
    if pending:
        policy_blocked = [c for c in pending if not c.llm_allowed]
        out.append("## Não classificados\n\n")
        if policy_blocked:
            sources = Counter(f.split(":")[0] for c in policy_blocked for f in c.feeds[:1])
            out.append(
                f"{len(policy_blocked)} vídeo(s) não foram enviados ao LLM porque a política da fonte não permite "
                f"(`llm_input` pendente): {', '.join(f'{k} ({v})' for k, v in sources.items())}. "
                "Estão listados abaixo para revisão manual; para classificá-los, é preciso liberar esse uso em "
                "`config/source_policies.yaml` com a justificativa registrada.\n\n"
            )
        for c in pending[:60]:
            meta = " · ".join(x for x in (_cell(c.channel, 40), c.language, _scale(c)) if x)
            title = f"[{_cell(c.title, 100)}]({c.url})" if c.url else _cell(c.title, 100)
            out.append(f"- {title} — {meta}\n")
        if len(pending) > 60:
            out.append(f"- … e mais {len(pending) - 60}\n")
        out.append("\n")

    if result.issues:
        out.append("## Falhas e bloqueios\n\n")
        out.extend(
            f"- [{i.stage}{'/' + i.source if i.source else ''}{'/' + i.market if i.market else ''}] {_cell(i.error, 300)}\n"
            for i in result.issues
        )
        out.append("\n")
    out.append("## Feeds consultados\n\n| Feed | Vídeos |\n|---|---|\n")
    out.extend(f"| {k} | {v} |\n" for k, v in result.feed_counts.items())
    out.append(
        "\n## Custos observados\n\n| Fonte | Operação | Chamadas | Unidades | US$ | Erros |\n|---|---|---|---|---|---|\n"
    )
    for row in costs:
        out.append(
            f"| {row['source_id']} | {row['operation']} | {row['calls']} | {row['units']} {row['unit']} | {float(row['usd'] or 0):.4f} | {row['errors']} |\n"
        )
    return "".join(out)
