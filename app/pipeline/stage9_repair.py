"""Autonomous Stage 9 self-healing for FinalValidationEngine failures.

When one or more stories in the 15-story payload fail a deterministic
FinalValidationEngine check (e.g., Gemini headline rewrite dropping a number
or introducing a Check 6/11/12/19 mismatch, or a single candidate slipping past
Stage 7/8 and failing Check 1/2/4/5/7/8/9/10/13/14-19), this module repairs the
headline in place or swaps only the failing slot with the best unused eligible
reserve candidate from the same section, then re-validates.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from app.ai.headline_synthesis import _clean_headline_text
from app.ai.models import BriefingEditorialPayload, EditorialStorySelection
from app.ai.summary_grounding import build_descriptive_investment_summary, sanitize_briefing_summary
from app.deduplication.fingerprint import is_event_historical_repeat
from app.filtering.rules import DateFilterRule, StoryTypeFilterRule, URLFilterRule
from app.logging_config import get_logger
from app.models.article import Article
from app.models.enums import NewsCategory, VerificationTier
from app.models.event import Event
from app.validation.engine import FinalValidationEngine
from app.validation.models import BriefingValidationReport

logger = get_logger("pipeline.stage9_repair")

HEADLINE_REVERTABLE_CHECKS: Set[int] = {6, 11, 12, 19}
STORY_SWAPPABLE_CHECKS: Set[int] = {1, 2, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19}


def _section_list_for_story(
    payload: BriefingEditorialPayload,
    story: EditorialStorySelection,
) -> Tuple[Optional[List[EditorialStorySelection]], Optional[NewsCategory]]:
    sec = (story.section or "").lower()
    if sec == "domestic":
        return payload.domestic_stories, NewsCategory.DOMESTIC
    if sec == "india":
        return payload.india_stories, NewsCategory.INDIA
    if sec == "international":
        return payload.international_stories, NewsCategory.INTERNATIONAL
    return None, None


def _collect_section_replacements(
    ctx: Any,
    section_cat: NewsCategory,
    excluded_ids: Set[str],
    history_store: Any,
    target_date: date,
    run_reference_time: Optional[datetime],
    excluded_companies: Optional[Set[str]] = None,
) -> List[Tuple[Event, Article]]:
    """Collect and rank unused eligible replacement candidates for a section."""
    articles_lookup: Dict[str, Article] = getattr(ctx, "articles_lookup", None) or {}
    dedup_rejected: Set[str] = getattr(ctx, "dedup_rejected_event_ids", None) or set()

    raw_pool: List[Event] = []
    seen_ids: Set[str] = set()
    pools = [
        getattr(ctx, "verified_events", None) or [],
        getattr(ctx, "high_confidence_single_candidates", None) or [],
    ]
    if section_cat == NewsCategory.DOMESTIC:
        pools.append(getattr(ctx, "single_source_events", None) or [])

    for pool in pools:
        for ev in pool:
            if not isinstance(ev, Event):
                continue
            if ev.id in excluded_ids or ev.id in dedup_rejected or ev.id in seen_ids:
                continue
            if ev.event_category != section_cat:
                continue
            seen_ids.add(ev.id)
            raw_pool.append(ev)

    url_rule = URLFilterRule()
    date_rule = DateFilterRule()
    st_rule = StoryTypeFilterRule()

    candidates: List[Tuple[int, float, Event, Article]] = []
    for ev in raw_pool:
        art = articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
        if not art:
            continue
        if not url_rule.evaluate(art).is_accepted:
            continue

        horizon = float((ev.metadata or {}).get("fallback_horizon_hours", 24.0))
        if not date_rule.evaluate(art, now_utc=run_reference_time, max_age_hours=horizon).is_accepted:
            continue

        if history_store is not None:
            is_rep, _ = is_event_historical_repeat(
                event=ev,
                history_store=history_store,
                target_date=target_date,
                lookback_days=3,
                headline=art.title,
            )
            if is_rep:
                continue

        if section_cat == NewsCategory.DOMESTIC:
            from app.verification.domestic_trending import DomesticTrendingEvaluator

            dom_eval = DomesticTrendingEvaluator()
            is_noise, _ = dom_eval.is_domestic_noise(art.title, art.content_text)
            if is_noise:
                continue
            is_elig, _, _ = dom_eval.evaluate(ev, art, now_utc=run_reference_time, max_age_hours=horizon)
            if not is_elig:
                continue
        else:
            if not st_rule.evaluate(art).is_accepted:
                continue
            if excluded_companies:
                from app.deduplication.fingerprint import normalize_entity_name
                from app.models.entity_sanitizer import sanitize_company_entities

                ev_comps = sanitize_company_entities(
                    getattr(ev, "companies_involved", []) or [],
                    publisher=art.source_name,
                )
                norm_ev_comps = {
                    normalize_entity_name(c)
                    for c in ev_comps
                    if normalize_entity_name(c) not in ("unspecified_entity", "")
                }
                if norm_ev_comps and (norm_ev_comps & excluded_companies):
                    continue
            from app.verification.international import is_geopolitical_market_impact_eligible

            clean_title = _clean_headline_text(art.title) or art.title
            if not is_geopolitical_market_impact_eligible(clean_title)[0]:
                continue
            if section_cat == NewsCategory.INDIA:
                from app.classification.region_classifier import verify_india_business_nexus

                if not verify_india_business_nexus(ev, art)[0]:
                    continue

        tier_rank = 0 if ev.verification_tier == VerificationTier.TWO_SOURCE_VERIFIED else 1
        pub_ts = art.published_at.timestamp() if getattr(art, "published_at", None) else 0.0
        candidates.append((tier_rank, -pub_ts, ev, art))

    candidates.sort(key=lambda x: (x[0], x[1]))
    return [(ev, art) for _, _, ev, art in candidates]


def _repair_all_summaries(
    payload: BriefingEditorialPayload,
    event_by_id: Dict[str, Event],
    articles_lookup: Dict[str, Article],
) -> None:
    for st in (
        (payload.domestic_stories or [])
        + (payload.india_stories or [])
        + (payload.international_stories or [])
    ):
        ev = event_by_id.get(st.event_id)
        art = articles_lookup.get(ev.article_ids[0]) if (ev and ev.article_ids) else None
        st.summary = sanitize_briefing_summary(
            build_descriptive_investment_summary(st.headline, event=ev, article=art),
            headline=st.headline,
            event=ev,
            article=art,
        )


def attempt_stage9_self_heal(
    validator: FinalValidationEngine,
    validation_report: BriefingValidationReport,
    payload: BriefingEditorialPayload,
    event_by_id: Dict[str, Event],
    ctx: Any,
    history_store: Any,
    run_reference_time: Optional[datetime],
    log_exec: Callable[[str], None],
    max_attempts: int = 6,
) -> BriefingValidationReport:
    """Iteratively self-heal Stage 9 validation failures without weakening any check."""
    if validation_report.is_valid:
        return validation_report

    articles_lookup: Dict[str, Article] = getattr(ctx, "articles_lookup", None) or {}
    target_date: date = getattr(ctx, "target_date", None) or date.today()
    reverted_headline_ids: Set[str] = set()
    quarantined_ids: Set[str] = set()
    summary_repaired = False

    for attempt in range(1, max_attempts + 1):
        if validation_report.is_valid:
            break

        cid = validation_report.failed_check_id
        failed_story = validation_report.failed_story
        repaired_this_step = False

        # 1. Check 20 summary/format repair
        c20_failed = any(not r.passed and r.check_id == 20 for r in validation_report.check_results)
        if c20_failed and not summary_repaired:
            log_exec(
                f"[STAGE9_AUTONOMOUS_REPAIR] Attempt {attempt}: repairing summaries for Check 20 format compliance..."
            )
            _repair_all_summaries(payload, event_by_id, articles_lookup)
            summary_repaired = True
            repaired_this_step = True

        # 2. Headline grounding / number / geopolitical-rewrite repair (Checks 6, 11, 12, 19)
        elif (
            failed_story is not None
            and cid in HEADLINE_REVERTABLE_CHECKS
            and failed_story.event_id not in reverted_headline_ids
        ):
            ev = event_by_id.get(failed_story.event_id)
            art = articles_lookup.get(ev.article_ids[0]) if (ev and ev.article_ids) else None
            if art and art.title:
                grounded_hl = _clean_headline_text(art.title) or art.title
                if grounded_hl and grounded_hl != failed_story.headline:
                    log_exec(
                        f"[STAGE9_AUTONOMOUS_REPAIR] Attempt {attempt}: reverting Check #{cid} headline "
                        f"'{failed_story.headline}' -> '{grounded_hl}'"
                    )
                    failed_story.headline = grounded_hl
                    failed_story.summary = sanitize_briefing_summary(
                        build_descriptive_investment_summary(grounded_hl, event=ev, article=art),
                        headline=grounded_hl,
                        event=ev,
                        article=art,
                    )
                    reverted_headline_ids.add(failed_story.event_id)
                    repaired_this_step = True

        # 3. Single-story replacement from unused section reserve pool (Checks 1,2,4-19)
        if not repaired_this_step and failed_story is not None and cid in STORY_SWAPPABLE_CHECKS:
            section_list, section_cat = _section_list_for_story(payload, failed_story)
            if section_list is not None and section_cat is not None:
                quarantined_ids.add(failed_story.event_id)
                current_ids = {
                    s.event_id
                    for s in (
                        (payload.domestic_stories or [])
                        + (payload.india_stories or [])
                        + (payload.international_stories or [])
                    )
                }
                excluded_companies: Set[str] = set()
                if section_cat in (NewsCategory.INDIA, NewsCategory.INTERNATIONAL):
                    from app.deduplication.fingerprint import normalize_entity_name
                    from app.models.entity_sanitizer import sanitize_company_entities

                    for existing_story in section_list:
                        if existing_story.event_id == failed_story.event_id:
                            continue
                        ex_ev = event_by_id.get(existing_story.event_id)
                        if not ex_ev:
                            continue
                        for comp in sanitize_company_entities(
                            getattr(ex_ev, "companies_involved", []) or [],
                            publisher=existing_story.source,
                        ):
                            norm_c = normalize_entity_name(comp)
                            if norm_c not in ("unspecified_entity", ""):
                                excluded_companies.add(norm_c)

                replacements = _collect_section_replacements(
                    ctx=ctx,
                    section_cat=section_cat,
                    excluded_ids=current_ids | quarantined_ids,
                    history_store=history_store,
                    target_date=target_date,
                    run_reference_time=run_reference_time,
                    excluded_companies=excluded_companies,
                )
                if replacements:
                    rep_ev, rep_art = replacements[0]
                    rep_hl = _clean_headline_text(rep_art.title) or rep_art.title
                    rep_summary = sanitize_briefing_summary(
                        build_descriptive_investment_summary(rep_hl, event=rep_ev, article=rep_art),
                        headline=rep_hl,
                        event=rep_ev,
                        article=rep_art,
                    )
                    replacement_story = EditorialStorySelection(
                        section=failed_story.section,
                        event_id=rep_ev.id,
                        headline=rep_hl,
                        summary=rep_summary,
                        source=rep_art.source_name,
                        url=rep_art.url,
                    )
                    slot_idx = next(
                        (i for i, s in enumerate(section_list) if s.event_id == failed_story.event_id),
                        None,
                    )
                    if slot_idx is not None:
                        log_exec(
                            f"[STAGE9_AUTONOMOUS_REPAIR] Attempt {attempt}: swapping Check #{cid} failing "
                            f"{failed_story.section} story '{failed_story.headline}' -> '{rep_hl}'"
                        )
                        section_list[slot_idx] = replacement_story
                        event_by_id[rep_ev.id] = rep_ev
                        repaired_this_step = True

        if not repaired_this_step:
            break

        validation_report = validator.validate_briefing(
            payload=payload,
            events_lookup=event_by_id,
            articles_lookup=articles_lookup,
            target_date=target_date,
            strict_5_per_section=True,
            quality_ladder_mode=True,
            run_reference_time=run_reference_time,
        )
        log_exec(
            f"[STAGE9_AUTONOMOUS_REPAIR] Post-attempt {attempt}: "
            f"passed={validation_report.passed_checks}/20 is_valid={validation_report.is_valid}"
        )

    return validation_report
