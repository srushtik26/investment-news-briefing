"""
High-Level Pipeline Runner and Orchestrator.
Connects all system stages from discovery to formatting.
"""

import json
import logging
import os
import time
from datetime import datetime, date, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Set, Tuple

from config import get_settings
from app.logging_config import setup_logging, get_logger
from app.models import Article, Event, NewsCategory
from app.models.enums import VerificationTier
from app.discovery import NewsDiscoveryService
from app.discovery.rss_provider import GoogleNewsRSSDiscoveryProvider
from app.extraction import ArticleExtractor
from app.filtering.engine import HardFilterEngine, DomesticHardFilterEngine
from app.classification import AIArticleClassifier, GeminiRateLimitError
from app.classification.region_classifier import EventRegionClassifier
from app.verification import (
    TwoSourceVerifier,
    ActiveCorroborator,
    reset_corroboration_counter,
    reset_serpapi_counter,
    get_corroboration_count,
    increment_corroboration_count,
    MAX_CORROBORATION_SEARCHES_PER_RUN,
    DOMESTIC_RESERVED_RSS_SEARCHES,
    PORTFOLIO_RESERVED_RSS_SEARCHES,
)
from app.deduplication import DeduplicationEngine, HistoryStore
from app.deduplication.fingerprint import generate_event_fingerprint, is_event_historical_repeat
from app.deduplication.clusterer import EventClusterer
from app.ranking import CandidatePoolRanker, ArticlePreRanker
from app.ranking.scorer import InvestmentRelevanceScorer
from app.ai import (
    GeminiEditorialEngine,
    BriefingEditorialPayload,
    GeminiUsageLogger,
    RATE_LIMITED_PREFIX,
    EditorialResult,
    EditorialStorySelection,
)
from app.ai.editor import generate_deterministic_summary
from app.ai.headline_synthesis import (
    synthesize_investment_headline,
    is_approved_institutional_headline,
    generate_grounded_fallback_headline,
)
from app.ai.summary_grounding import validate_summary_grounding, is_summary_substantially_identical_to_headline
from app.validation import FinalValidationEngine
from app.validation.shared import (
    calculate_semantic_token_overlap,
    build_headline_grounding_source,
)
from app.formatting.formatter import BriefingFormatter
from app.verification.domestic_trending import DomesticTrendingEvaluator
from app.verification.single_source import SingleSourceEvaluator, is_multi_event_roundup
from app.utils.performance_metrics import PipelineMetrics

from app.pipeline.context import PipelineContext
from app.pipeline.candidate_processing import (
    _extract_candidates,
    populate_event_companies,
)
from app.pipeline.discovery_stage import discover_initial_reserves
from app.pipeline.fallback_manager import run_expansion_and_fallbacks
from app.pipeline.weekend_recovery import (
    is_weekend_or_monday,
    save_partial_weekend_state,
    restore_partial_weekend_state,
    cleanup_partial_weekend_state,
    get_initial_discovery_lookback_days,
)
from app.pipeline.enrichment import run_second_source_enrichment
from app.pipeline.selection import (
    get_final_selectable_unique_events,
    is_domestic_diversity_satisfied,
    count_unique_section_events,
    count_quality_eligible_domestic,
    get_unique_candidate_events,
    run_deduplication,
    run_post_dedup_refill,
    run_ranking_and_selection,
)
from app.pipeline.reporting import (
    print_candidate_audit,
    print_final_story_audit,
    save_json_artifact,
)
from app.pipeline.story_context import StoryContext, build_story_context
from app.pipeline.story_prep import prepare_final_story, replace_failed_story

logger = get_logger("pipeline.runner")


def run_pipeline(
    max_india: Optional[int] = None,
    max_international: Optional[int] = None,
    run_reference_time: Optional[datetime] = None,
    validation_run: bool = False,
    target_date: Optional[date] = None,
    data_dir: Optional[Path] = None,
) -> int:
    """Run the automated investment news briefing pipeline end-to-end."""
    settings = get_settings()
    data_dir = data_dir or Path("data")
    logs_dir = Path("logs")
    data_dir.mkdir(parents=True, exist_ok=True)
    no_news_marker = data_dir / "no_news_found.txt"
    no_news_marker.unlink(missing_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(log_level=settings.LOG_LEVEL, log_file=logs_dir / "app.log")

    run_reference_time = run_reference_time or datetime.now(timezone.utc)
    from config import get_target_date_ist, is_testing_or_dry_run
    target_date = target_date or get_target_date_ist(run_reference_time)
    target_briefing_date = target_date
    date_str = target_date.strftime("%Y-%m-%d")

    execution_log_lines: List[str] = []

    def log_exec(msg: str) -> None:
        logger.info(msg)
        execution_log_lines.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

    log_exec("=" * 60)
    mode_str = " [VALIDATION MODE]" if validation_run else ""
    log_exec(f"PIPELINE RUN: {date_str} (Reference Time: {run_reference_time.isoformat()}){mode_str}")
    log_exec("=" * 60)

    from config import is_testing_or_dry_run
    is_dry_run_mode = validation_run or is_testing_or_dry_run()

    max_domestic = getattr(settings, "MAX_DISCOVERY_DOMESTIC", 40)
    if not is_dry_run_mode:
        max_india = max(max_india or 0, settings.MAX_DISCOVERY_INDIA)
        max_international = max(max_international or 0, settings.MAX_DISCOVERY_INTL)
        max_domestic = max(max_domestic, 40)
    else:
        max_india = max_india or settings.MAX_DISCOVERY_INDIA
        max_international = max_international or settings.MAX_DISCOVERY_INTL

    # Initialize performance metrics
    metrics = PipelineMetrics.reset()
    metrics.start_timer("total_seconds")

    reset_corroboration_counter()
    reset_serpapi_counter()
    GeminiUsageLogger.reset()

    if is_dry_run_mode:
        log_exec("DRY_RUN_HISTORY_MODE=isolated")
        logger.info("DRY_RUN_HISTORY_MODE=isolated")
        history_store = HistoryStore(is_isolated=True)
    else:
        history_store = HistoryStore(is_isolated=False)

    discovery_service = NewsDiscoveryService(
        provider=GoogleNewsRSSDiscoveryProvider()
    )
    extractor = ArticleExtractor()
    extractor.reset_run_health()

    business_filter_engine = HardFilterEngine()
    domestic_filter_engine = DomesticHardFilterEngine()
    classifier = AIArticleClassifier()
    reg_clf = EventRegionClassifier()
    verifier = TwoSourceVerifier()
    active_corroborator = ActiveCorroborator(extractor=extractor)
    single_source_evaluator = SingleSourceEvaluator()
    domestic_evaluator = DomesticTrendingEvaluator()
    dedup_engine = DeduplicationEngine(history_store=history_store)
    ranker = CandidatePoolRanker()
    scorer = InvestmentRelevanceScorer()
    editorial_engine = GeminiEditorialEngine()
    validator = FinalValidationEngine(history_store=history_store)
    formatter = BriefingFormatter()

    ctx = PipelineContext(
        run_reference_time=run_reference_time,
        target_date=target_date,
        data_dir=data_dir,
        logs_dir=logs_dir,
        settings=settings,
        max_india=max_india,
        max_international=max_international,
        validation_run=validation_run,
        log_exec=log_exec,
        discovery_service=discovery_service,
        extractor=extractor,
        business_filter_engine=business_filter_engine,
        domestic_filter_engine=domestic_filter_engine,
        classifier=classifier,
        reg_clf=reg_clf,
        verifier=verifier,
        active_corroborator=active_corroborator,
        single_source_evaluator=single_source_evaluator,
        domestic_evaluator=domestic_evaluator,
        history_store=history_store,
        dedup_engine=dedup_engine,
        ranker=ranker,
        scorer=scorer,
        editorial_engine=editorial_engine,
        validator=validator,
        formatter=formatter,
        metrics=metrics,
    )

    # =========================================================================
    # STAGE 1 + 2: Discovery Reserve Pool & Extraction
    # =========================================================================
    is_weekend_resumed = restore_partial_weekend_state(ctx, data_dir)
    if is_weekend_resumed:
        log_exec('[WEEKEND_RECOVERY_RESUMED] Resumed from partial weekend state. Skipping baseline extraction & clustering.')
        if not ctx.india_reserve_pool or not ctx.intl_reserve_pool or not ctx.domestic_reserve_pool:
            discover_initial_reserves(ctx, max_domestic, max_india, max_international)
    else:
        log_exec("=" * 60)
        log_exec("STAGE 1+2: Discovery Reserve Pool → Resolution → Extraction")
        log_exec("=" * 60)
    
        pass1_candidates, initial_dom, initial_india, initial_intl = discover_initial_reserves(
            ctx, max_domestic, max_india, max_international
        )

        is_weekend_or_mon = getattr(ctx, "is_weekend", False) or (target_date is not None and target_date.weekday() == 0)
        initial_filter_lookback_hours = 96.0 if is_weekend_or_mon else float(get_initial_discovery_lookback_days(target_date) * 24.0)
    
        metrics.start_timer("extraction_seconds")
        log_exec(f"[Pass 1] Processing {initial_dom} Domestic + {initial_india} India + {initial_intl} International candidates from reserve...")
        extract_res = _extract_candidates(
            pass1_candidates, extractor, ctx.seen_urls, log_exec, max_age_hours=initial_filter_lookback_hours
        )
        if extract_res is None:
            log_exec("[EXTRACTION_EMPTY_RESULT] Extraction returned None; treating it as an empty result set.")
            extract_res = ([], [], 0, 0, 0, 0, 0, 0)
        if len(extract_res) == 8:
            batch_arts, batch_recs, gc, ro, fo, pur, dup, sps = extract_res
        else:
            batch_arts, batch_recs, gc, ro, fo, pur, dup = extract_res[:7]
            sps = 0
        metrics.stop_timer("extraction_seconds")
    
        ctx.all_extracted.extend(batch_arts)
        ctx.all_records.extend(batch_recs)
        ctx.articles_lookup = {a.id: a for a in ctx.all_extracted}
        processed_pass1 = len(batch_arts)
        duplicate_seen_candidates = dup
        total_pre_url_rejects = pur
        total_source_policy_skips = sps
        total_resolved = ro
        total_fallback = fo
    
        reserve_remaining = (
            (len(ctx.domestic_reserve_pool) - initial_dom) +
            (len(ctx.india_reserve_pool) - initial_india) +
            (len(ctx.intl_reserve_pool) - initial_intl)
        )
        log_exec(f"Pass 1 extracted: {len(batch_arts)} articles (Reserve remaining: {reserve_remaining})")
        log_exec(f"Pass 1: {len(batch_arts)} articles extracted from {initial_dom + initial_india + initial_intl} candidates.")
        log_exec(f"  SOURCE_POLICY_SKIPS={total_source_policy_skips}  PRE_URL_REJECTS={total_pre_url_rejects}  DUPLICATES_SKIPPED={duplicate_seen_candidates}")

    
        # =========================================================================
        # STAGE 3: Hard Filtering
        # =========================================================================
        metrics.start_timer("filtering_seconds")
        log_exec("=" * 60)
        log_exec("STAGE 3: Filtering — deterministic filter engine (Domestic + Business)")
        log_exec("=" * 60)
    
        domestic_raw = [a for a in ctx.all_extracted if a.category == NewsCategory.DOMESTIC]
        business_raw = [a for a in ctx.all_extracted if a.category != NewsCategory.DOMESTIC]
    
        dom_accepted, dom_rejections = domestic_filter_engine.filter_candidates(
            domestic_raw,
            now_utc=run_reference_time,
            max_age_hours=initial_filter_lookback_hours,
        )
        biz_accepted, biz_rejections = business_filter_engine.filter_candidates(
            business_raw,
            now_utc=run_reference_time,
            max_age_hours=initial_filter_lookback_hours,
        )
    
        accepted_articles = dom_accepted + biz_accepted
        rejections = dom_rejections + biz_rejections
        ctx.rejections = rejections
    
        date_deferred_urls = {
            rejection.article_url
            for rejection in rejections
            if rejection.rule_failed == "DATE"
        }
        ctx.date_deferred_articles = [
            article for article in ctx.all_extracted
            if article.url in date_deferred_urls and article.published_at and getattr(article, "date_verified", True)
        ]
    
        dom_accepted_list = [a for a in accepted_articles if a.category == NewsCategory.DOMESTIC]
        india_accepted    = [a for a in accepted_articles if a.category == NewsCategory.INDIA]
        intl_accepted     = [a for a in accepted_articles if a.category == NewsCategory.INTERNATIONAL]
    
        log_exec(f"Stage 3 Summary:")
        log_exec(f"  Accepted:  {len(accepted_articles)} ({len(dom_accepted_list)} Domestic, {len(india_accepted)} India, {len(intl_accepted)} Intl)")
        log_exec(f"  Rejected:  {len(rejections)}")
    
        rejection_by_rule: Dict[str, int] = {}
        for r in rejections:
            rule = r.rule_failed or "UNKNOWN"
            rejection_by_rule[rule] = rejection_by_rule.get(rule, 0) + 1
    
        save_json_artifact(
            data_dir / "rejected_candidates.json",
            [{"url": r.article_url, "title": r.article_title, "rule_failed": r.rule_failed, "reason": r.rejection_reason}
             for r in rejections]
        )
        metrics.stop_timer("filtering_seconds")
    
        # =========================================================================
        # STAGE 4: Gemini AI Classification (Pre-ranked)
        # =========================================================================
        log_exec("=" * 60)
        log_exec("STAGE 4: Gemini AI Classification — business event classification")
        log_exec("=" * 60)
    
        pre_ranker = ArticlePreRanker()
        gemini_candidates = pre_ranker.select_top_balanced_candidates(
            accepted_articles,
            max_total=settings.MAX_GEMINI_CLASSIFICATIONS,
        )
        gemini_urls = {art.url for art in gemini_candidates}
        remaining_accepted = [art for art in accepted_articles if art.url not in gemini_urls]
        ordered_accepted_articles = gemini_candidates + remaining_accepted
    
        classified_articles: List[Article] = []
        class_map: Dict[str, Any] = {}
        live_class_count = offline_class_count = rate_limited_count = 0
    
        for idx, art in enumerate(ordered_accepted_articles, 1):
            log_exec(f"[{idx}/{len(ordered_accepted_articles)}] Classifying: '{art.title[:50]}' ({art.source_name})")
            try:
                res = classifier.classify(art)
                if res.attempts > 0:
                    live_class_count += 1
                else:
                    offline_class_count += 1
            except Exception as e:
                log_exec(f"  -> ERROR during classification: {e}")
                continue
    
            if res and res.success and res.classification:
                c = res.classification
                class_map[art.id] = c
                art.metadata = art.metadata or {}
                art.metadata["classification"] = c.model_dump()
                is_dom_candidate = (art.category == NewsCategory.DOMESTIC)
                if is_dom_candidate or (c.is_hard_business_event and c.is_investment_relevant):
                    classified_articles.append(art)
                    mode_str = "Live Gemini" if res.attempts > 0 else "Offline Heuristic"
                    log_exec(f"  -> ACCEPTED ({mode_str}): {c.event_type.value} | Companies: {c.company_names}")
                else:
                    log_exec(f"  -> REJECTED BY AI: Event={c.event_type.value}, HardEvent={c.is_hard_business_event}, InvRel={c.is_investment_relevant}")
            else:
                err = res.error_message if res else "Unknown error"
                log_exec(f"  -> CLASSIFICATION FAILED: {err}")
        ctx.class_map = class_map
    
        dom_class = [a for a in classified_articles if a.category == NewsCategory.DOMESTIC]
        india_class = [a for a in classified_articles if a.category == NewsCategory.INDIA]
        intl_class = [a for a in classified_articles if a.category == NewsCategory.INTERNATIONAL]
    
        log_exec(f"Stage 4 Summary:")
        log_exec(f"  Live Gemini:      {live_class_count}")
        log_exec(f"  Offline fallback: {offline_class_count}")
        log_exec(f"  Hard events:      {len(classified_articles)} ({len(dom_class)} Domestic, {len(india_class)} India, {len(intl_class)} Intl)")
        log_exec(f"  GEMINI_CALLS_USED={live_class_count}  GEMINI_CALLS_SKIPPED={offline_class_count}  GEMINI_OFFLINE_MODE={classifier._force_offline_mode or live_class_count == 0}")
    
        # Cluster articles into events
        clusterer = EventClusterer()
        raw_events = clusterer.cluster_articles_into_events(classified_articles)
        log_exec(f"Clustered {len(classified_articles)} articles into {len(raw_events)} distinct events.")
    
        for event in raw_events:
            companies: Set[str] = set()
            facts: Set[str] = set(event.financial_figures)
            event_types: List[str] = []
            for aid in event.article_ids:
                if aid in class_map:
                    c = class_map[aid]
                    if c.company_names:
                        companies.update(c.company_names)
                    if c.financial_numbers:
                        facts.update(c.financial_numbers)
                    if c.percentages:
                        facts.update(c.percentages)
                    if getattr(c, "event_types", None):
                        event_types.extend(c.event_types)
            event.companies_involved = sorted(list(companies))
            event.financial_figures = sorted(list(facts))[:5]
            if event_types:
                if event.metadata is None:
                    event.metadata = {}
                event.metadata["event_type"] = event_types[0]
            primary_art = ctx.articles_lookup.get(event.article_ids[0])
            if primary_art:
                event.event_category = reg_clf.classify_event(event, [primary_art])
    
        # =========================================================================
        # STAGE 5: Two-Source Verification + Active Corroboration
        # =========================================================================
        metrics.start_timer("verification_seconds")
        verified_events: List[Event] = []
        single_source_events: List[Event] = []
        high_confidence_single_candidates: List[Event] = []
        rejected_events_list: List[Dict] = []
        corroboration_searches = 0
        second_sources_found = 0
        organic_second_sources_found = 0
    
        articles_lookup = {a.id: a for a in ctx.all_extracted}
        ctx.articles_lookup = articles_lookup
    
        for event in raw_events:
            ev_arts = [articles_lookup[aid] for aid in event.article_ids if aid in articles_lookup]
            if not ev_arts:
                continue
            v_res = verifier.verify_event(event, ev_arts, now_utc=run_reference_time, max_age_hours=24.0)
            if v_res.is_verified:
                event.event_category = reg_clf.classify_event(event, ev_arts)
                verified_events.append(event)
                organic_second_sources_found += 1
                log_exec(f"  -> ORGANIC TWO-SOURCE VERIFIED: {event.canonical_title} ({len(event.article_ids)} sources)")
            else:
                single_source_events.append(event)
                event.event_category = reg_clf.classify_event(event, ev_arts)
    
        # Active corroboration loop on single source events with Domestic reservation policy
        dom_count = count_quality_eligible_domestic(
            verified_events=verified_events,
            high_confidence_single_candidates=high_confidence_single_candidates,
            single_source_events=single_source_events,
            articles_lookup=articles_lookup,
            domestic_evaluator=domestic_evaluator,
            verifier=verifier,
            run_reference_time=run_reference_time,
        )
        for event in single_source_events:
            dom_reserve = DOMESTIC_RESERVED_RSS_SEARCHES if dom_count < 5 else 0
            pf_reserve = PORTFOLIO_RESERVED_RSS_SEARCHES if not getattr(ctx, "portfolio_discovery_executed", False) else 0
            reserve = dom_reserve + pf_reserve
            if get_corroboration_count() >= (MAX_CORROBORATION_SEARCHES_PER_RUN - reserve):
                log_exec(f"  -> [CORROBORATION_BUDGET] Reserving {dom_reserve} for Domestic and {pf_reserve} for Portfolio. Stopping Stage 5 corroboration.")
                break
            primary_art = articles_lookup.get(event.article_ids[0])
            if not primary_art:
                continue
            # Gate: skip corroboration if this event's section already has ≥5 quality candidates
            ev_cat = event.event_category
            if ev_cat == NewsCategory.INDIA:
                india_qual = sum(
                    1 for e in verified_events + high_confidence_single_candidates
                    if e.event_category == NewsCategory.INDIA
                )
                if india_qual >= 5:
                    log_exec(f"  -> [CORROBORATION_SKIPPED_SECTION_FULL] India already has {india_qual} qualified candidates; skipping corroboration for '{event.canonical_title[:45]}'")
                    continue
            elif ev_cat == NewsCategory.INTERNATIONAL:
                intl_qual = sum(
                    1 for e in verified_events + high_confidence_single_candidates
                    if e.event_category == NewsCategory.INTERNATIONAL
                )
                if intl_qual >= 5:
                    log_exec(f"  -> [CORROBORATION_SKIPPED_SECTION_FULL] International already has {intl_qual} qualified candidates; skipping corroboration for '{event.canonical_title[:45]}'")
                    continue
            corrob_res = active_corroborator.corroborate(event=event, primary_article=primary_art)
            corroboration_searches += 1
            increment_corroboration_count(1)
            if corrob_res.success and corrob_res.corroborating_article:
                sec_art = corrob_res.corroborating_article
                articles_lookup[sec_art.id] = sec_art
                event.article_ids.append(sec_art.id)
                ev_arts = [primary_art, sec_art]
                v_res = verifier.verify_event(event, ev_arts, now_utc=run_reference_time, max_age_hours=24.0)
                if v_res.is_verified:
                    event.event_category = reg_clf.classify_event(event, ev_arts)
                    verified_events.append(event)
                    second_sources_found += 1
                    dom_count = count_quality_eligible_domestic(
                        verified_events=verified_events,
                        high_confidence_single_candidates=high_confidence_single_candidates,
                        single_source_events=single_source_events,
                        articles_lookup=articles_lookup,
                        domestic_evaluator=domestic_evaluator,
                        verifier=verifier,
                        run_reference_time=run_reference_time,
                    )
    
        # Single-Source Quality Gate Evaluation
        for event in single_source_events:
            if event in verified_events:
                continue
            primary_art = articles_lookup.get(event.article_ids[0])
            if not primary_art:
                continue
            if is_multi_event_roundup(event.canonical_title):
                rejected_events_list.append({"title": event.canonical_title, "reason": "ROUNDUP_SUMMARY"})
                continue
            event.event_category = reg_clf.classify_event(event, [primary_art])
            if event.event_category == NewsCategory.DOMESTIC:
                is_elig, conf, rsn = domestic_evaluator.evaluate(event, primary_art, now_utc=run_reference_time, max_age_hours=24.0)
            else:
                is_elig, conf, rsn = single_source_evaluator.evaluate_event(event, primary_art, now_utc=run_reference_time, max_age_hours=24.0)
    
            if is_elig:
                event.verification_tier = VerificationTier.HIGH_CONFIDENCE_SINGLE_SOURCE
                event.verification_confidence = conf
                event.single_source_confidence_score = conf
                event.primary_publisher = primary_art.source_name
                event.primary_url = primary_art.url
                event.secondary_publisher = None
                event.secondary_url = None
                event.verification_reason = rsn
                high_confidence_single_candidates.append(event)
            else:
                rejected_events_list.append({"title": event.canonical_title, "reason": rsn})
    
        ctx.verified_events = verified_events
        ctx.high_confidence_single_candidates = high_confidence_single_candidates
        ctx.single_source_events = single_source_events
        ctx.rejected_events_list = rejected_events_list
        ctx.organic_second_sources_found = organic_second_sources_found
        ctx.second_sources_found = second_sources_found
        ctx.corroboration_searches = corroboration_searches
    
        save_json_artifact(data_dir / "verified_events.json", [e.model_dump() for e in verified_events])
        save_json_artifact(data_dir / "rejected_events.json", rejected_events_list)
        log_exec(f"  Stage 5 Summary: organic_2src={organic_second_sources_found}  corroborated={second_sources_found}  searches={corroboration_searches}")
        from app.verification.serpapi_corroborator import get_serpapi_count
        log_exec(f"  SERPAPI_CALLS_USED={get_serpapi_count()}")
        metrics.stop_timer("verification_seconds")
    
    # =========================================================================
    # DISCOVERY EXPANSION & QUALITY FALLBACK LADDER
    # =========================================================================
    pipeline_status = run_expansion_and_fallbacks(
        ctx=ctx,
        get_final_selectable_unique_events_fn=lambda cat=None: get_final_selectable_unique_events(ctx, category=cat),
        is_domestic_diversity_satisfied_fn=lambda evs: is_domestic_diversity_satisfied(evs, ctx),
        count_unique_section_events_fn=lambda cat: count_unique_section_events(cat, ctx),
        get_unique_candidate_events_fn=lambda: get_unique_candidate_events(ctx),
    )

    # =========================================================================
    # SECOND-SOURCE ENRICHMENT PHASE (Free Google News RSS)
    # =========================================================================
    run_second_source_enrichment(ctx)

    # =========================================================================
    # STAGE 6: Deduplication & History
    # =========================================================================
    accepted_stories, event_by_id = run_deduplication(ctx)

    # =========================================================================
    # POST-DEDUP REFILL (if any section < 5 after history dedup)
    # =========================================================================
    accepted_stories, event_by_id = run_post_dedup_refill(ctx, accepted_stories, event_by_id)
    # STAGE 7: Ranking & Selection
    # =========================================================================
    candidate_pool, domestic_pool, india_pool, intl_pool, sufficient, pipeline_status = run_ranking_and_selection(
        ctx, accepted_stories, event_by_id
    )

    # Ensure event_by_id indexes every known event across all pools & candidates
    for ev in (
        (ctx.verified_events or [])
        + (ctx.high_confidence_single_candidates or [])
        + (ctx.single_source_events or [])
        + (getattr(ctx, "india_reserve_pool", []) or [])
        + (getattr(ctx, "intl_reserve_pool", []) or [])
        + [c.event if hasattr(c, "event") else c for c in (getattr(ctx, "portfolio_discovered_candidates", []) or [])]
        + [s.event for s in (getattr(candidate_pool, "domestic_candidates", []) or [])]
        + [s.event for s in (getattr(candidate_pool, "india_candidates", []) or [])]
        + [s.event for s in (getattr(candidate_pool, "international_candidates", []) or [])]
    ):
        if isinstance(ev, Event) and ev.id:
            event_by_id[ev.id] = ev

    # Candidate audit manifest
    print_candidate_audit(domestic_pool, india_pool, intl_pool, ctx.articles_lookup)

    if not sufficient:
        log_exec(f"  -> STAGE 8 SKIPPED: Insufficient stories (Dom={len(domestic_pool)}, India={len(india_pool)}, Intl={len(intl_pool)}).")
        if is_weekend_or_monday(ctx):
            save_partial_weekend_state(ctx, len(domestic_pool), len(india_pool), len(intl_pool), data_dir)
        selection_payload = BriefingEditorialPayload(domestic_stories=[], india_stories=[], international_stories=[])
        validation_report = None
        briefing_text = ""
    else:
        # =========================================================================
        # STAGE 8: Gemini Editorial
        # =========================================================================
        metrics.start_timer("editorial_seconds")
        log_exec("=" * 60)
        log_exec("STAGE 8: Gemini Editorial — final editorial curation across 3 sections")
        log_exec("=" * 60)

        budget = getattr(ctx, "budget", None)
        editorial_res = None
        if budget and budget.offline_mode:
            log_exec("  -> [BUDGET_OFFLINE] Gemini is in offline mode (quota exhausted/disabled) — bypassing Gemini call.")
            editorial_res = EditorialResult(success=False, error_message="Gemini in offline mode", attempts=0)
        else:
            editorial_engine = GeminiEditorialEngine()
            time.sleep(2)
            try:
                editorial_res = editorial_engine.select_and_synthesize_briefing(candidate_pool, ctx.articles_lookup)
                if budget:
                    budget.record_gemini_call(tokens=getattr(editorial_res, "tokens_used", 0) or 0)
            except Exception as e:
                log_exec(f"  -> ERROR during editorial call: {e}")
                if "429" in str(e) or "ResourceExhausted" in str(e) or "quota" in str(e).lower():
                    if budget:
                        budget.record_gemini_429()
                editorial_res = EditorialResult(success=False, error_message=str(e), attempts=1)

        # Prepare deterministic Top 5 Domestic stories using unified story prep
        dom_stories_selected = []
        for s in candidate_pool.domestic_candidates[:5]:
            ev = s.event
            art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
            sc = build_story_context(ev, art, ctx=ctx)
            dom_stories_selected.append(prepare_final_story(sc, ctx=ctx))

        selection_payload = None
        if editorial_res and editorial_res.success and editorial_res.selection:
            selection_payload = editorial_res.selection
            if not getattr(selection_payload, "domestic_stories", None) or len(selection_payload.domestic_stories) < 5:
                selection_payload.domestic_stories = dom_stories_selected

            from app.models.entity_sanitizer import sanitize_company_entities
            from app.deduplication.fingerprint import normalize_entity_name

            # Backfill India stories if Gemini returned fewer than 5
            if not getattr(selection_payload, "india_stories", None) or len(selection_payload.india_stories) < 5:
                current_india = list(selection_payload.india_stories or [])
                seen_india_comps = set()
                used_india_ev_ids = set()
                for st in current_india:
                    used_india_ev_ids.add(st.event_id)
                    ev_obj = event_by_id.get(st.event_id) if event_by_id else None
                    raw_c = ev_obj.companies_involved if ev_obj and ev_obj.companies_involved else []
                    clean_c = sanitize_company_entities(raw_c, publisher=st.source)
                    for c in clean_c:
                        n = normalize_entity_name(c)
                        if n not in ("unspecified_entity", ""):
                            seen_india_comps.add(n)

                all_india_cands = (
                    [s.event for s in candidate_pool.india_candidates]
                    + (getattr(ctx, "india_reserve_pool", []) or [])
                    + [e for e in (ctx.verified_events or []) if getattr(e, "event_category", None) == NewsCategory.INDIA]
                    + [e for e in (ctx.high_confidence_single_candidates or []) if getattr(e, "event_category", None) == NewsCategory.INDIA]
                    + [c.event if hasattr(c, "event") else c for c in (getattr(ctx, "portfolio_discovered_candidates", []) or [])]
                )
                for ev in all_india_cands:
                    if len(current_india) >= 5:
                        break
                    if not isinstance(ev, Event) or ev.id in used_india_ev_ids:
                        continue
                    if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                        continue
                    if history_store:
                        cand_rep, _ = is_event_historical_repeat(
                            event=ev,
                            history_store=history_store,
                            target_date=target_briefing_date,
                            lookback_days=3,
                            headline=ev.canonical_title,
                        )
                        if cand_rep:
                            if hasattr(ctx, "dedup_rejected_event_ids"):
                                ctx.dedup_rejected_event_ids.add(ev.id)
                            continue
                    art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                    raw_comps = getattr(ev, "companies_involved", []) or []
                    clean_comps = sanitize_company_entities(raw_comps, publisher=art.source_name if art else None)
                    is_dup = False
                    for c in clean_comps:
                        n = normalize_entity_name(c)
                        if n in seen_india_comps and n not in ("unspecified_entity", ""):
                            is_dup = True
                            break
                    if is_dup:
                        continue
                    for c in clean_comps:
                        n = normalize_entity_name(c)
                        if n not in ("unspecified_entity", ""):
                            seen_india_comps.add(n)
                    used_india_ev_ids.add(ev.id)
                    sc = build_story_context(ev, art, ctx=ctx)
                    current_india.append(prepare_final_story(sc, ctx=ctx))
                    log_exec(f"[STAGE8_EDITORIAL_BACKFILL] Backfilled India story to reach 5: '{ev.canonical_title}'")
                selection_payload.india_stories = current_india

                # Secondary pass: fill remaining slots if distinct companies were insufficient to reach 5
                if len(current_india) < 5:
                    for ev in all_india_cands:
                        if len(current_india) >= 5:
                            break
                        if not isinstance(ev, Event) or ev.id in used_india_ev_ids:
                            continue
                        if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                            continue
                        if history_store:
                            cand_rep, _ = is_event_historical_repeat(
                                event=ev,
                                history_store=history_store,
                                target_date=target_briefing_date,
                                lookback_days=3,
                                headline=ev.canonical_title,
                            )
                            if cand_rep:
                                if hasattr(ctx, "dedup_rejected_event_ids"):
                                    ctx.dedup_rejected_event_ids.add(ev.id)
                                continue
                        art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                        used_india_ev_ids.add(ev.id)
                        sc = build_story_context(ev, art, ctx=ctx)
                        current_india.append(prepare_final_story(sc, ctx=ctx))
                        log_exec(f"[STAGE8_EDITORIAL_BACKFILL] Secondary backfilled India story to reach 5: '{ev.canonical_title}'")
                    selection_payload.india_stories = current_india

            # Backfill International stories if Gemini returned fewer than 5
            if not getattr(selection_payload, "international_stories", None) or len(selection_payload.international_stories) < 5:
                current_intl = list(selection_payload.international_stories or [])
                seen_intl_comps = set()
                used_intl_ev_ids = set()
                for st in current_intl:
                    used_intl_ev_ids.add(st.event_id)
                    ev_obj = event_by_id.get(st.event_id) if event_by_id else None
                    raw_c = ev_obj.companies_involved if ev_obj and ev_obj.companies_involved else []
                    clean_c = sanitize_company_entities(raw_c, publisher=st.source)
                    for c in clean_c:
                        n = normalize_entity_name(c)
                        if n not in ("unspecified_entity", ""):
                            seen_intl_comps.add(n)

                all_intl_cands = (
                    [s.event for s in candidate_pool.international_candidates]
                    + (getattr(ctx, "intl_reserve_pool", []) or [])
                    + [e for e in (ctx.verified_events or []) if getattr(e, "event_category", None) == NewsCategory.INTERNATIONAL]
                    + [e for e in (ctx.high_confidence_single_candidates or []) if getattr(e, "event_category", None) == NewsCategory.INTERNATIONAL]
                )
                for ev in all_intl_cands:
                    if len(current_intl) >= 5:
                        break
                    if not isinstance(ev, Event) or ev.id in used_intl_ev_ids:
                        continue
                    if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                        continue
                    if history_store:
                        cand_rep, _ = is_event_historical_repeat(
                            event=ev,
                            history_store=history_store,
                            target_date=target_briefing_date,
                            lookback_days=3,
                            headline=ev.canonical_title,
                        )
                        if cand_rep:
                            if hasattr(ctx, "dedup_rejected_event_ids"):
                                ctx.dedup_rejected_event_ids.add(ev.id)
                            continue
                    art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                    raw_comps = getattr(ev, "companies_involved", []) or []
                    clean_comps = sanitize_company_entities(raw_comps, publisher=art.source_name if art else None)
                    is_dup = False
                    for c in clean_comps:
                        n = normalize_entity_name(c)
                        if n in seen_intl_comps and n not in ("unspecified_entity", ""):
                            is_dup = True
                            break
                    if is_dup:
                        continue
                    for c in clean_comps:
                        n = normalize_entity_name(c)
                        if n not in ("unspecified_entity", ""):
                            seen_intl_comps.add(n)
                    used_intl_ev_ids.add(ev.id)
                    sc = build_story_context(ev, art, ctx=ctx)
                    current_intl.append(prepare_final_story(sc, ctx=ctx))
                    log_exec(f"[STAGE8_EDITORIAL_BACKFILL] Backfilled International story to reach 5: '{ev.canonical_title}'")

                # Secondary pass: fill remaining slots if distinct companies were insufficient to reach 5
                if len(current_intl) < 5:
                    for ev in all_intl_cands:
                        if len(current_intl) >= 5:
                            break
                        if not isinstance(ev, Event) or ev.id in used_intl_ev_ids:
                            continue
                        if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                            continue
                        if history_store:
                            cand_rep, _ = is_event_historical_repeat(
                                event=ev,
                                history_store=history_store,
                                target_date=target_briefing_date,
                                lookback_days=3,
                                headline=ev.canonical_title,
                            )
                            if cand_rep:
                                if hasattr(ctx, "dedup_rejected_event_ids"):
                                    ctx.dedup_rejected_event_ids.add(ev.id)
                                continue
                        art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                        used_intl_ev_ids.add(ev.id)
                        sc = build_story_context(ev, art, ctx=ctx)
                        current_intl.append(prepare_final_story(sc, ctx=ctx))
                        log_exec(f"[STAGE8_EDITORIAL_BACKFILL] Secondary backfilled International story to reach 5: '{ev.canonical_title}'")
                selection_payload.international_stories = current_intl

            # Fallback if any section is still short of 5
            if len(selection_payload.india_stories) < 5 or len(selection_payload.international_stories) < 5 or len(selection_payload.domestic_stories) < 5:
                log_exec(f"Stage 8 Gemini payload incomplete after backfill (Dom={len(selection_payload.domestic_stories)}, India={len(selection_payload.india_stories)}, Intl={len(selection_payload.international_stories)}) — activating full deterministic fallback.")
                selection_payload = None
            else:
                log_exec(f"Stage 8 Summary:")
                log_exec(f"  Gemini selected/backfilled: {len(selection_payload.domestic_stories)} Domestic + {len(selection_payload.india_stories)} India + {len(selection_payload.international_stories)} International")

        if selection_payload is None:
            err = editorial_res.error_message if editorial_res else "Incomplete payload after Stage 8 editorial backfill"
            log_exec(f"Stage 8 Gemini unavailable/rate-limited/incomplete ({err}) — using deterministic editorial fallback.")
            from app.models.entity_sanitizer import sanitize_company_entities
            from app.deduplication.fingerprint import normalize_entity_name

            india_stories_selected = []
            seen_india_comps_fb: Set[str] = set()
            used_india_ev_ids: Set[str] = set()

            all_india_cands = (
                [s.event for s in candidate_pool.india_candidates]
                + (getattr(ctx, "india_reserve_pool", []) or [])
                + [e for e in (ctx.verified_events or []) if getattr(e, "event_category", None) == NewsCategory.INDIA]
                + [e for e in (ctx.high_confidence_single_candidates or []) if getattr(e, "event_category", None) == NewsCategory.INDIA]
                + [c.event if hasattr(c, "event") else c for c in (getattr(ctx, "portfolio_discovered_candidates", []) or [])]
            )
            for ev in all_india_cands:
                if len(india_stories_selected) >= 5:
                    break
                if not isinstance(ev, Event) or ev.id in used_india_ev_ids:
                    continue
                if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                    continue
                if history_store:
                    cand_rep, _ = is_event_historical_repeat(
                        event=ev,
                        history_store=history_store,
                        target_date=target_briefing_date,
                        lookback_days=3,
                        headline=ev.canonical_title,
                    )
                    if cand_rep:
                        if hasattr(ctx, "dedup_rejected_event_ids"):
                            ctx.dedup_rejected_event_ids.add(ev.id)
                        continue
                art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                raw_comps = getattr(ev, "companies_involved", []) or []
                clean_comps = sanitize_company_entities(raw_comps, publisher=art.source_name if art else None)
                is_dup = False
                for c in clean_comps:
                    n = normalize_entity_name(c)
                    if n in seen_india_comps_fb and n != "unspecified_entity":
                        is_dup = True
                        break
                if is_dup:
                    continue
                for c in clean_comps:
                    n = normalize_entity_name(c)
                    if n != "unspecified_entity":
                        seen_india_comps_fb.add(n)
                used_india_ev_ids.add(ev.id)
                sc = build_story_context(ev, art, ctx=ctx)
                india_stories_selected.append(prepare_final_story(sc, ctx=ctx))

            # Secondary pass if distinct companies were insufficient to reach 5
            if len(india_stories_selected) < 5:
                for ev in all_india_cands:
                    if len(india_stories_selected) >= 5:
                        break
                    if not isinstance(ev, Event) or ev.id in used_india_ev_ids:
                        continue
                    if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                        continue
                    if history_store:
                        cand_rep, _ = is_event_historical_repeat(
                            event=ev,
                            history_store=history_store,
                            target_date=target_briefing_date,
                            lookback_days=3,
                            headline=ev.canonical_title,
                        )
                        if cand_rep:
                            if hasattr(ctx, "dedup_rejected_event_ids"):
                                ctx.dedup_rejected_event_ids.add(ev.id)
                            continue
                    art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                    used_india_ev_ids.add(ev.id)
                    sc = build_story_context(ev, art, ctx=ctx)
                    india_stories_selected.append(prepare_final_story(sc, ctx=ctx))

            intl_stories_selected = []
            seen_intl_comps_fb: Set[str] = set()
            used_intl_ev_ids: Set[str] = set()

            all_intl_cands = (
                [s.event for s in candidate_pool.international_candidates]
                + (getattr(ctx, "intl_reserve_pool", []) or [])
                + [e for e in (ctx.verified_events or []) if getattr(e, "event_category", None) == NewsCategory.INTERNATIONAL]
                + [e for e in (ctx.high_confidence_single_candidates or []) if getattr(e, "event_category", None) == NewsCategory.INTERNATIONAL]
            )
            for ev in all_intl_cands:
                if len(intl_stories_selected) >= 5:
                    break
                if not isinstance(ev, Event) or ev.id in used_intl_ev_ids:
                    continue
                if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                    continue
                if history_store:
                    cand_rep, _ = is_event_historical_repeat(
                        event=ev,
                        history_store=history_store,
                        target_date=target_briefing_date,
                        lookback_days=3,
                        headline=ev.canonical_title,
                    )
                    if cand_rep:
                        if hasattr(ctx, "dedup_rejected_event_ids"):
                            ctx.dedup_rejected_event_ids.add(ev.id)
                        continue
                art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                raw_comps = getattr(ev, "companies_involved", []) or []
                clean_comps = sanitize_company_entities(raw_comps, publisher=art.source_name if art else None)
                is_dup = False
                for c in clean_comps:
                    n = normalize_entity_name(c)
                    if n in seen_intl_comps_fb and n != "unspecified_entity":
                        is_dup = True
                        break
                if is_dup:
                    continue
                for c in clean_comps:
                    n = normalize_entity_name(c)
                    if n != "unspecified_entity":
                        seen_intl_comps_fb.add(n)
                used_intl_ev_ids.add(ev.id)
                sc = build_story_context(ev, art, ctx=ctx)
                intl_stories_selected.append(prepare_final_story(sc, ctx=ctx))

            # Secondary pass if distinct companies were insufficient to reach 5
            if len(intl_stories_selected) < 5:
                for ev in all_intl_cands:
                    if len(intl_stories_selected) >= 5:
                        break
                    if not isinstance(ev, Event) or ev.id in used_intl_ev_ids:
                        continue
                    if hasattr(ctx, "dedup_rejected_event_ids") and ev.id in ctx.dedup_rejected_event_ids:
                        continue
                    if history_store:
                        cand_rep, _ = is_event_historical_repeat(
                            event=ev,
                            history_store=history_store,
                            target_date=target_briefing_date,
                            lookback_days=3,
                            headline=ev.canonical_title,
                        )
                        if cand_rep:
                            if hasattr(ctx, "dedup_rejected_event_ids"):
                                ctx.dedup_rejected_event_ids.add(ev.id)
                            continue
                    art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                    used_intl_ev_ids.add(ev.id)
                    sc = build_story_context(ev, art, ctx=ctx)
                    intl_stories_selected.append(prepare_final_story(sc, ctx=ctx))

            selection_payload = BriefingEditorialPayload(
                domestic_stories=dom_stories_selected,
                india_stories=india_stories_selected,
                international_stories=intl_stories_selected,
            )


        # Re-ensure event_by_id indexes every known event across all pools & candidates
        for ev in (
            (ctx.verified_events or [])
            + (ctx.high_confidence_single_candidates or [])
            + (ctx.single_source_events or [])
            + (getattr(ctx, "india_reserve_pool", []) or [])
            + (getattr(ctx, "intl_reserve_pool", []) or [])
            + [c.event if hasattr(c, "event") else c for c in (getattr(ctx, "portfolio_discovered_candidates", []) or [])]
            + [s.event for s in (getattr(candidate_pool, "domestic_candidates", []) or [])]
            + [s.event for s in (getattr(candidate_pool, "india_candidates", []) or [])]
            + [s.event for s in (getattr(candidate_pool, "international_candidates", []) or [])]
        ):
            if isinstance(ev, Event) and ev.id:
                event_by_id[ev.id] = ev

        # Upstream grounding resolution: ensure every story has a valid event in event_by_id
        for sec_name, story_list in [
            ("domestic", selection_payload.domestic_stories),
            ("india", selection_payload.india_stories),
            ("international", selection_payload.international_stories),
        ]:
            for story in story_list:
                if not story.event_id or story.event_id not in event_by_id:
                    matched_ev = None
                    if story.url:
                        for art in ctx.articles_lookup.values():
                            if art.url == story.url or (art.url and (story.url in art.url or art.url in story.url)):
                                for ev in event_by_id.values():
                                    if ev.article_ids and art.id in ev.article_ids:
                                        matched_ev = ev
                                        break
                                if matched_ev:
                                    break
                    if not matched_ev and story.headline:
                        hl_low = story.headline.lower()
                        for ev in event_by_id.values():
                            ct_low = (ev.canonical_title or "").lower()
                            if ct_low and (ct_low == hl_low or ct_low in hl_low or hl_low in ct_low):
                                matched_ev = ev
                                break
                    if matched_ev:
                        story.event_id = matched_ev.id
                        event_by_id[matched_ev.id] = matched_ev

        # Geopolitical India check: replace unquantified geopolitical story with qualified India reserve
        from app.verification.international import is_geopolitical_market_impact_eligible
        from app.classification.region_classifier import verify_india_business_nexus
        from app.verification.materiality import evaluate_investment_materiality

        final_india_curated = []
        cur_india_ids = {s.event_id for s in selection_payload.india_stories}
        for story in selection_payload.india_stories:
            is_geo_ok, geo_reason = is_geopolitical_market_impact_eligible(story.headline)
            if is_geo_ok:
                final_india_curated.append(story)
                continue

            log_exec(f"[STAGE8_GEOPOLITICAL_GUARD] India story '{story.headline}' lacks quantified market impact. Replacing with qualified India reserve...")
            replacement_story = None
            reserves_to_try = (
                (getattr(ctx, "india_reserve_pool", []) or [])
                + [s.event for s in (getattr(candidate_pool, "india_candidates", []) or [])]
                + (ctx.verified_events or [])
            )
            for res_ev in reserves_to_try:
                if not isinstance(res_ev, Event) or res_ev.id in cur_india_ids or res_ev.event_category != NewsCategory.INDIA:
                    continue
                if hasattr(ctx, "dedup_rejected_event_ids") and res_ev.id in ctx.dedup_rejected_event_ids:
                    continue
                if history_store:
                    is_rep, _ = is_event_historical_repeat(
                        event=res_ev,
                        history_store=history_store,
                        target_date=target_briefing_date,
                        lookback_days=3,
                        headline=res_ev.canonical_title,
                    )
                    if is_rep:
                        if hasattr(ctx, "dedup_rejected_event_ids"):
                            ctx.dedup_rejected_event_ids.add(res_ev.id)
                        continue
                res_art = ctx.articles_lookup.get(res_ev.article_ids[0]) if res_ev.article_ids else None
                if not res_art:
                    continue
                is_nex, _ = verify_india_business_nexus(res_ev, res_art)
                if not is_nex:
                    continue
                is_g_ok, _ = is_geopolitical_market_impact_eligible(res_ev.canonical_title, res_art)
                if not is_g_ok:
                    continue
                mat_res = evaluate_investment_materiality(res_ev, res_art, ctx=ctx)
                m_score = mat_res[1] if isinstance(mat_res, (tuple, list)) else getattr(mat_res, "score", 0.0)
                if m_score < 60.0:
                    continue

                sc = build_story_context(res_ev, res_art, ctx=ctx)
                replacement_story = prepare_final_story(sc, ctx=ctx)
                cur_india_ids.add(res_ev.id)
                event_by_id[res_ev.id] = res_ev
                log_exec(f"[STAGE8_GEOPOLITICAL_GUARD] Successfully replaced with qualified reserve '{replacement_story.headline}' (event_id={res_ev.id})")
                break

            if replacement_story:
                final_india_curated.append(replacement_story)
            else:
                final_india_curated.append(story)

        selection_payload.india_stories = final_india_curated

        # Headline institutional style verification and Summary grounding validation
        all_curated_sections = [
            ("domestic", selection_payload.domestic_stories),
            ("india", selection_payload.india_stories),
            ("international", selection_payload.international_stories),
        ]
        for sec_name, story_list in all_curated_sections:
            for idx, story in enumerate(story_list):
                ev = event_by_id.get(story.event_id)
                art = ctx.articles_lookup.get(ev.article_ids[0]) if ev and ev.article_ids else None
                sc = build_story_context(ev, art, ctx=ctx) if ev else None
                if sc:
                    story_list[idx] = prepare_final_story(
                        sc, ctx=ctx, preferred_headline=story.headline, preferred_summary=story.summary
                    )

        # =========================================================================
        # STAGE 8.5: Autonomous Deduplication Self-Healing Guard
        # Pre-emptively replaces any 3-day historical duplicate stories in selection_payload
        # with qualified clean reserve candidates before Stage 9 Final Validation.
        # =========================================================================
        if history_store:
            sections_to_check = [
                ("domestic", selection_payload.domestic_stories, NewsCategory.DOMESTIC),
                ("india", selection_payload.india_stories, NewsCategory.INDIA),
                ("international", selection_payload.international_stories, NewsCategory.INTERNATIONAL),
            ]

            used_event_ids: Set[str] = {
                s.event_id for s in (
                    (selection_payload.domestic_stories or [])
                    + (selection_payload.india_stories or [])
                    + (selection_payload.international_stories or [])
                ) if s and s.event_id
            }

            for sec_name, story_list, sec_cat in sections_to_check:
                if not story_list:
                    continue
                for idx, story in enumerate(story_list):
                    ev = event_by_id.get(story.event_id)
                    if not ev:
                        continue
                    is_rep, rep_reason = is_event_historical_repeat(
                        event=ev,
                        history_store=history_store,
                        target_date=target_briefing_date,
                        lookback_days=3,
                        headline=story.headline,
                    )
                    if not is_rep:
                        continue

                    log_exec(
                        f"[STAGE8_DEDUP_SELF_HEALING] Story in {sec_name} '{story.headline}' (event_id={ev.id}) "
                        f"is a 3-day historical repeat ({rep_reason}). Seeking qualified reserve replacement..."
                    )
                    if hasattr(ctx, "dedup_rejected_event_ids"):
                        ctx.dedup_rejected_event_ids.add(ev.id)

                    if sec_cat == NewsCategory.DOMESTIC:
                        raw_cands = [s.event for s in (getattr(candidate_pool, "domestic_candidates", []) or [])]
                    elif sec_cat == NewsCategory.INDIA:
                        raw_cands = (
                            (getattr(ctx, "india_reserve_pool", []) or [])
                            + [s.event for s in (getattr(candidate_pool, "india_candidates", []) or [])]
                        )
                    else:
                        raw_cands = [s.event for s in (getattr(candidate_pool, "international_candidates", []) or [])]
                    raw_cands = (
                        raw_cands
                        + (ctx.verified_events or [])
                        + (ctx.high_confidence_single_candidates or [])
                        + (ctx.single_source_events or [])
                    )

                    cur_india_comps: Set[str] = set()
                    if sec_cat == NewsCategory.INDIA:
                        for s_other in story_list:
                            if s_other.event_id != ev.id:
                                o_ev = event_by_id.get(s_other.event_id)
                                if o_ev:
                                    o_art = ctx.articles_lookup.get(o_ev.article_ids[0]) if o_ev.article_ids else None
                                    o_clean = sanitize_company_entities(getattr(o_ev, "companies_involved", []) or [], publisher=o_art.source_name if o_art else None)
                                    for oc in o_clean:
                                        on = normalize_entity_name(oc)
                                        if on != "unspecified_entity":
                                            cur_india_comps.add(on)

                    for res_ev in raw_cands:
                        if not isinstance(res_ev, Event) or res_ev.id in used_event_ids:
                            continue
                        if res_ev.event_category != sec_cat:
                            continue
                        if hasattr(ctx, "dedup_rejected_event_ids") and res_ev.id in ctx.dedup_rejected_event_ids:
                            continue

                        res_art = ctx.articles_lookup.get(res_ev.article_ids[0]) if res_ev.article_ids else None
                        if not res_art:
                            continue

                        if sec_cat == NewsCategory.INDIA:
                            res_clean = sanitize_company_entities(getattr(res_ev, "companies_involved", []) or [], publisher=res_art.source_name if res_art else None)
                            res_conflict = False
                            for rc in res_clean:
                                rn = normalize_entity_name(rc)
                                if rn in cur_india_comps and rn != "unspecified_entity":
                                    res_conflict = True
                                    break
                            if res_conflict:
                                continue

                        cand_rep, _ = is_event_historical_repeat(
                            event=res_ev,
                            history_store=history_store,
                            target_date=target_briefing_date,
                            lookback_days=3,
                            headline=res_ev.canonical_title,
                        )
                        if cand_rep:
                            if hasattr(ctx, "dedup_rejected_event_ids"):
                                ctx.dedup_rejected_event_ids.add(res_ev.id)
                            continue

                        if sec_cat == NewsCategory.INDIA:
                            is_nex, _ = verify_india_business_nexus(res_ev, res_art)
                            if not is_nex:
                                continue
                            is_g_ok, _ = is_geopolitical_market_impact_eligible(res_ev.canonical_title, res_art)
                            if not is_g_ok:
                                continue

                        tier = getattr(res_ev, "verification_tier", None)
                        if tier not in (VerificationTier.TWO_SOURCE_VERIFIED, VerificationTier.HIGH_CONFIDENCE_SINGLE_SOURCE):
                            continue

                        sc = build_story_context(res_ev, res_art, ctx=ctx)
                        if not sc:
                            continue

                        replacement_story = prepare_final_story(sc, ctx=ctx)
                        used_event_ids.discard(ev.id)
                        used_event_ids.add(res_ev.id)
                        event_by_id[res_ev.id] = res_ev
                        story_list[idx] = replacement_story
                        log_exec(
                            f"[STAGE8_DEDUP_SELF_HEALING] Successfully swapped duplicate '{story.headline}' "
                            f"with qualified reserve '{replacement_story.headline}' (event_id={res_ev.id})"
                        )
                        break

        # Stage 8.5b: Check 10 Self-Healing (intra-section duplicate company resolution for India and International)
        from app.models.entity_sanitizer import sanitize_company_entities
        from app.deduplication.fingerprint import normalize_entity_name

        comp_sections_to_check = [
            ("india", selection_payload.india_stories, NewsCategory.INDIA),
            ("international", selection_payload.international_stories, NewsCategory.INTERNATIONAL),
        ]
        for sec_name, story_list, sec_cat in comp_sections_to_check:
            if not story_list:
                continue
            seen_section_comps: Set[str] = set()
            for idx, story in enumerate(story_list):
                ev = event_by_id.get(story.event_id)
                if not ev:
                    continue
                art = ctx.articles_lookup.get(ev.article_ids[0]) if ev.article_ids else None
                raw_comps = getattr(ev, "companies_involved", []) or []
                clean_comps = sanitize_company_entities(raw_comps, publisher=art.source_name if art else None)
                has_dup_comp = False
                dup_comp_name = ""
                for c in clean_comps:
                    norm = normalize_entity_name(c)
                    if norm in seen_section_comps and norm != "unspecified_entity":
                        has_dup_comp = True
                        dup_comp_name = c
                        break
                if not has_dup_comp:
                    for c in clean_comps:
                        norm = normalize_entity_name(c)
                        if norm != "unspecified_entity":
                            seen_section_comps.add(norm)
                    continue

                log_exec(
                    f"[STAGE8_COMPANY_DEDUP_SELF_HEALING] Story in {sec_name} '{story.headline}' (event_id={ev.id}) "
                    f"has duplicate company '{dup_comp_name}'. Seeking qualified reserve replacement..."
                )
                if sec_cat == NewsCategory.INDIA:
                    raw_cands = (
                        (getattr(ctx, "india_reserve_pool", []) or [])
                        + [s.event for s in (getattr(candidate_pool, "india_candidates", []) or [])]
                    )
                else:
                    raw_cands = (
                        (getattr(ctx, "intl_reserve_pool", []) or [])
                        + [s.event for s in (getattr(candidate_pool, "international_candidates", []) or [])]
                    )
                raw_cands = (
                    raw_cands
                    + (ctx.verified_events or [])
                    + (ctx.high_confidence_single_candidates or [])
                    + (ctx.single_source_events or [])
                )

                for res_ev in raw_cands:
                    if not isinstance(res_ev, Event) or res_ev.id in used_event_ids:
                        continue
                    if res_ev.event_category != sec_cat:
                        continue
                    if hasattr(ctx, "dedup_rejected_event_ids") and res_ev.id in ctx.dedup_rejected_event_ids:
                        continue

                    res_art = ctx.articles_lookup.get(res_ev.article_ids[0]) if res_ev.article_ids else None
                    if not res_art:
                        continue

                    res_raw_comps = getattr(res_ev, "companies_involved", []) or []
                    res_clean_comps = sanitize_company_entities(res_raw_comps, publisher=res_art.source_name if res_art else None)
                    res_has_conflict = False
                    for rc in res_clean_comps:
                        rn = normalize_entity_name(rc)
                        if rn in seen_section_comps and rn != "unspecified_entity":
                            res_has_conflict = True
                            break
                    if res_has_conflict:
                        continue

                    if history_store:
                        cand_rep, _ = is_event_historical_repeat(
                            event=res_ev,
                            history_store=history_store,
                            target_date=target_briefing_date,
                            lookback_days=3,
                            headline=res_ev.canonical_title,
                        )
                        if cand_rep:
                            if hasattr(ctx, "dedup_rejected_event_ids"):
                                ctx.dedup_rejected_event_ids.add(res_ev.id)
                            continue

                    if sec_cat == NewsCategory.INDIA:
                        is_nex, _ = verify_india_business_nexus(res_ev, res_art)
                        if not is_nex:
                            continue
                        is_g_ok, _ = is_geopolitical_market_impact_eligible(res_ev.canonical_title, res_art)
                        if not is_g_ok:
                            continue

                    tier = getattr(res_ev, "verification_tier", None)
                    if tier not in (VerificationTier.TWO_SOURCE_VERIFIED, VerificationTier.HIGH_CONFIDENCE_SINGLE_SOURCE):
                        continue

                    sc = build_story_context(res_ev, res_art, ctx=ctx)
                    if not sc:
                        continue

                    replacement_story = prepare_final_story(sc, ctx=ctx)
                    used_event_ids.discard(ev.id)
                    used_event_ids.add(res_ev.id)
                    event_by_id[res_ev.id] = res_ev
                    story_list[idx] = replacement_story
                    for rc in res_clean_comps:
                        rn = normalize_entity_name(rc)
                        if rn != "unspecified_entity":
                            seen_section_comps.add(rn)
                    log_exec(
                        f"[STAGE8_COMPANY_DEDUP_SELF_HEALING] Successfully swapped duplicate company story '{story.headline}' "
                        f"with qualified reserve '{replacement_story.headline}' (event_id={res_ev.id})"
                    )
                    break

        # Count PORTFOLIO_SELECTED from actual final India selections using canonical PortfolioMatch

        from app.ranking.watchlist import match_portfolio_company
        final_pf_selected = sum(
            1 for s in (selection_payload.india_stories or [])
            if match_portfolio_company(
                event=event_by_id.get(s.event_id),
                article=ctx.articles_lookup.get(event_by_id[s.event_id].article_ids[0]) if (s.event_id in event_by_id and event_by_id[s.event_id].article_ids) else None,
            ) is not None
        )
        log_exec(f"PORTFOLIO_SELECTED={final_pf_selected}")
        logger.info("PORTFOLIO_SELECTED=%d", final_pf_selected)

        # Sanitize formatting artifacts across all stories before saving and validating
        from app.ai.summary_grounding import (
            sanitize_briefing_summary,
            build_descriptive_investment_summary,
            build_executive_market_summary,
        )
        for st in (
            (selection_payload.domestic_stories or [])
            + (selection_payload.india_stories or [])
            + (selection_payload.international_stories or [])
        ):
            if getattr(st, "summary", None):
                ev = event_by_id.get(st.event_id)
                art = ctx.articles_lookup.get(ev.article_ids[0]) if (ev and ev.article_ids) else None
                st.summary = sanitize_briefing_summary(st.summary, headline=st.headline, event=ev, article=art)

        # Ensure top-level executive summary is populated
        if not getattr(selection_payload, "executive_summary", None):
            selection_payload.executive_summary = build_executive_market_summary(selection_payload)
        else:
            selection_payload.executive_summary = sanitize_briefing_summary(selection_payload.executive_summary)

        save_json_artifact(data_dir / "final_15_stories.json", {
            "executive_summary": selection_payload.executive_summary,
            "domestic":      [s.model_dump() for s in selection_payload.domestic_stories],
            "india":         [s.model_dump() for s in selection_payload.india_stories],
            "international": [s.model_dump() for s in selection_payload.international_stories],
        })
        save_json_artifact(data_dir / "final_10_stories.json", {
            "india":         [s.model_dump() for s in selection_payload.india_stories],
            "international": [s.model_dump() for s in selection_payload.international_stories],
        })
        metrics.stop_timer("editorial_seconds")

        # =========================================================================
        # STAGE 9: Final Validation
        # =========================================================================
        log_exec("=" * 60)
        log_exec("STAGE 9: Final Validation — 20-check deterministic gatekeeper")
        log_exec("=" * 60)
        validator = FinalValidationEngine(history_store=history_store)
        validation_report = validator.validate_briefing(
            payload=selection_payload,
            events_lookup=event_by_id,
            articles_lookup=ctx.articles_lookup,
            target_date=ctx.target_date,
            strict_5_per_section=True,
            quality_ladder_mode=True,
            run_reference_time=run_reference_time,
        )

        # Stage 9 Autonomous Format Repair Guard for Check 20 format issues
        c20_failed = any(not r.passed and r.check_id == 20 for r in validation_report.check_results)
        if c20_failed and validation_report.failed_checks == 1:
            log_exec("[STAGE9_AUTONOMOUS_REPAIR] Check 20 format violation detected — repairing summaries with grounded investment fallbacks...")
            for st in (
                (selection_payload.domestic_stories or [])
                + (selection_payload.india_stories or [])
                + (selection_payload.international_stories or [])
            ):
                ev = event_by_id.get(st.event_id)
                art = ctx.articles_lookup.get(ev.article_ids[0]) if (ev and ev.article_ids) else None
                st.summary = sanitize_briefing_summary(
                    build_descriptive_investment_summary(st.headline, event=ev, article=art),
                    headline=st.headline,
                    event=ev,
                    article=art,
                )
            # Re-run validation
            validation_report = validator.validate_briefing(
                payload=selection_payload,
                events_lookup=event_by_id,
                articles_lookup=ctx.articles_lookup,
                target_date=ctx.target_date,
                strict_5_per_section=True,
                quality_ladder_mode=True,
                run_reference_time=run_reference_time,
            )
            log_exec(f"[STAGE9_AUTONOMOUS_REPAIR] Post-repair passed checks: {validation_report.passed_checks} / 20 (is_valid={validation_report.is_valid})")
            save_json_artifact(data_dir / "final_15_stories.json", {
                "executive_summary": selection_payload.executive_summary,
                "domestic":      [s.model_dump() for s in selection_payload.domestic_stories],
                "india":         [s.model_dump() for s in selection_payload.india_stories],
                "international": [s.model_dump() for s in selection_payload.international_stories],
            })
            save_json_artifact(data_dir / "final_10_stories.json", {
                "india":         [s.model_dump() for s in selection_payload.india_stories],
                "international": [s.model_dump() for s in selection_payload.international_stories],
            })

        log_exec(f"Stage 9 Summary:")
        log_exec(f"  Status:        {validation_report.status.value}")
        log_exec(f"  Passed checks: {validation_report.passed_checks} / 20")
        log_exec(f"  Failed checks: {validation_report.failed_checks} / 20")

        # Structured Validation Audit Logging
        for res in validation_report.check_results:
            audit_msg = (
                f"[VALIDATION_AUDIT] check_id={res.check_id} name=\"{res.check_name}\" passed={res.passed} "
                f"details=\"{res.failure_reason if not res.passed else 'OK'}\""
            )
            log_exec(audit_msg)
            logger.info(audit_msg)

        # =========================================================================
        # STAGE 10: Formatter
        # =========================================================================
        log_exec("=" * 60)
        log_exec("STAGE 10: Formatter — generating final briefing text")
        log_exec("=" * 60)
        briefing_text = ""
        formatting_succeeded = False
        all_final = (
            (selection_payload.domestic_stories if selection_payload else []) +
            (selection_payload.india_stories if selection_payload else []) +
            (selection_payload.international_stories if selection_payload else [])
        )
        target_briefing_date = ctx.target_date

        # Structured Story Decision Logging
        for s in all_final:
            ev = event_by_id.get(s.event_id)
            mat_score = (ev.metadata or {}).get("investment_materiality_score") if ev else None
            tier_str = ev.verification_tier.value if ev and hasattr(ev.verification_tier, "value") else str(getattr(ev, "verification_tier", "UNKNOWN"))
            log_msg = (
                f"[STORY_DECISION] section={s.section} title=\"{s.headline}\" publisher=\"{s.source}\" "
                f"materiality={mat_score} tier={tier_str} decision=ACCEPTED"
            )
            log_exec(log_msg)
            logger.info(log_msg)

        if validation_report.is_valid:
            delivery_msg = (
                f"[DELIVERY_DECISION] payload_size={len(all_final)} is_valid=True "
                f"status=DELIVERED reason=\"All 20 validation checks passed\""
            )
            log_exec(delivery_msg)
            logger.info(delivery_msg)
            try:
                formatter = BriefingFormatter()
                formatted = formatter.format(selection_payload, briefing_date=target_briefing_date, shorten_urls=False)
                briefing_text = formatted.text
                if not briefing_text or not briefing_text.strip():
                    raise ValueError("Formatter produced empty briefing text")

                # Atomic artifact writes via temporary files
                tmp_final = data_dir / "final_briefing.tmp"
                with open(tmp_final, "w", encoding="utf-8") as f:
                    f.write(briefing_text)
                os.replace(tmp_final, data_dir / "final_briefing.txt")

                # Save final_15_stories.json atomically
                import json
                stories_payload = [
                    {
                        "section": s.section,
                        "position": idx + 1,
                        "headline": s.headline,
                        "summary": s.summary,
                        "source": s.source,
                        "url": s.url,
                    }
                    for idx, s in enumerate(all_final)
                ]
                tmp_json = data_dir / "final_15_stories.tmp"
                with open(tmp_json, "w", encoding="utf-8") as f:
                    json.dump(stories_payload, f, indent=2, ensure_ascii=False)
                os.replace(tmp_json, data_dir / "final_15_stories.json")

                # Save copy_paste_briefing.txt atomically
                from app.formatting.formatter import build_copy_paste_text
                copy_text = build_copy_paste_text(stories_payload, briefing_date=target_briefing_date)
                tmp_copy = data_dir / "copy_paste_briefing.tmp"
                with open(tmp_copy, "w", encoding="utf-8") as f:
                    f.write(copy_text)
                os.replace(tmp_copy, data_dir / "copy_paste_briefing.txt")

                # Save briefing_date.txt for freshness validation
                (data_dir / "briefing_date.txt").write_text(target_briefing_date.isoformat(), encoding="utf-8")

                formatting_succeeded = True
                if is_weekend_or_monday(ctx):
                    cleanup_partial_weekend_state(data_dir)
                log_exec("Briefing and atomic artifacts successfully formatted!")

                history_stories = []
                for s in all_final:
                    ev = event_by_id.get(s.event_id)
                    comp = ev.companies_involved[0] if (ev and ev.companies_involved) else "unspecified"
                    ev_type = (ev.metadata or {}).get("event_type") if (ev and ev.metadata) else getattr(ev, "event_type", None) or "general"
                    fp_key, _ = generate_event_fingerprint(
                        company=comp,
                        event_type=ev_type,
                        key_facts=ev.financial_figures if ev else None,
                        event_date=target_briefing_date,
                    )
                    history_stories.append({
                        "event_id":          s.event_id,
                        "event_fingerprint": fp_key,
                        "headline":          s.headline,
                        "company_name":      comp,
                        "category":          s.section,
                        "source_count":      len(ev.article_ids) if ev else 1,
                        "published_date":    target_briefing_date,
                    })
                history_store.save_briefing(target_briefing_date, history_stories)
                log_exec(f"Saved {len(history_stories)} selected stories to SQLite briefing history.")
            except Exception as e:
                formatting_succeeded = False
                log_exec(f"Error during briefing formatting: {e}")
                logger.error("FORMATTING_FAILED: Exception during briefing formatting: %s", e, exc_info=True)
        else:
            delivery_msg = (
                f"[DELIVERY_DECISION] payload_size={len(all_final)} is_valid=False "
                f"status=BLOCKED reason=\"Validation failed on check #{validation_report.failed_check_id}: {validation_report.failure_reason}\""
            )
            log_exec(delivery_msg)
            logger.info(delivery_msg)
            log_exec(f"Briefing NOT formatted — validation failed: {validation_report.failure_reason}")
            if is_weekend_or_monday(ctx):
                save_partial_weekend_state(ctx, len(domestic_pool), len(india_pool), len(intl_pool), data_dir)

    # =========================================================================
    # STAGE 11: Output & URL Audit
    # =========================================================================
    log_exec("=" * 60)
    log_exec("STAGE 11: Output & URL Audit")
    log_exec("=" * 60)
    GeminiUsageLogger.print_summary()

    with open(data_dir / "pipeline_execution_log.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(execution_log_lines))

    # Audit final stories
    all_final = (
        (selection_payload.domestic_stories if selection_payload else []) +
        (selection_payload.india_stories if selection_payload else []) +
        (selection_payload.international_stories if selection_payload else [])
    )
    print_final_story_audit(all_final, event_by_id, ctx.articles_lookup)

    if briefing_text and formatting_succeeded:
        print("\n" + "=" * 60)
        print("FINAL BRIEFING OUTPUT")
        print("=" * 60)
        print(briefing_text)
        with open(data_dir / "briefing_output.txt", "w", encoding="utf-8") as f:
            f.write(briefing_text)
        dom_c = len(selection_payload.domestic_stories) if selection_payload else 0
        ind_c = len(selection_payload.india_stories) if selection_payload else 0
        int_c = len(selection_payload.international_stories) if selection_payload else 0
        print(f"FINAL_REGION_COUNTS: DOMESTIC={dom_c} INDIA={ind_c} INTERNATIONAL={int_c} TOTAL={len(all_final)}")
        from config import is_testing_or_dry_run
        if is_testing_or_dry_run():
            print("EMAIL=MOCKED DASHBOARD=MOCKED PIPELINE_STATUS=SUCCESS")
    else:
        print("\nFINAL BRIEFING: NOT GENERATED")
        if not sufficient:
            for reg_name, pool_len in [("DOMESTIC", len(domestic_pool)), ("INDIA", len(india_pool)), ("INTERNATIONAL", len(intl_pool))]:
                if pool_len < 5:
                    print(f"INSUFFICIENT_VALID_STORIES: region={reg_name} required=5 available={pool_len}")
                    print(f"PIPELINE_FAILED stage={reg_name}_SELECTION required=5 valid={pool_len}")
            deficient_sections = []
            if len(domestic_pool) < 5:
                deficient_sections.append(f"Domestic ({len(domestic_pool)}/5)")
            if len(india_pool) < 5:
                deficient_sections.append(f"India ({len(india_pool)}/5)")
            if len(intl_pool) < 5:
                deficient_sections.append(f"International ({len(intl_pool)}/5)")
            section_msg = f"{', '.join(deficient_sections)} remained below 5 quality-eligible stories after fallback exhaustion ({pipeline_status})."
            print(f"Reason: {section_msg}")
        elif validation_report and validation_report.failure_reason:
            print(f"Reason: {validation_report.failure_reason}")
            print(f"PIPELINE_FAILED stage=FINAL_VALIDATION check_id={validation_report.failed_check_id} reason={validation_report.failure_reason}")
        elif not formatting_succeeded:
            print("Reason: Briefing formatting or artifact generation failed.")
            print("PIPELINE_FAILED stage=FORMATTER reason=formatting_or_artifact_error")

    metrics.stop_timer("total_seconds")
    summary_metrics = metrics.format_summary()
    print("\n" + summary_metrics + "\n")
    logger.info("\n%s", summary_metrics)

    if (
        not ctx.all_extracted
        and not (sufficient and validation_report and validation_report.is_valid)
    ):
        message = "No News Found: discovery and recovery produced zero extracted articles; skipping publication."
        log_exec(message)
        no_news_marker.write_text(date_str, encoding="utf-8")
        with open(data_dir / "pipeline_execution_log.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(execution_log_lines))
        history_store.close()
        return 0

    return 0 if (sufficient and validation_report and validation_report.is_valid and formatting_succeeded) else 1
