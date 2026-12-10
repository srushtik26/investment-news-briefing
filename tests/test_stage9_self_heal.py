"""Tests for Stage 9 autonomous self-healing and Google News resolver timeout guard."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from app.ai.models import BriefingEditorialPayload, EditorialStorySelection
from app.models.article import Article
from app.models.enums import NewsCategory, VerificationTier
from app.models.event import Event
from app.pipeline.stage9_repair import attempt_stage9_self_heal
from app.validation.engine import FinalValidationEngine


def _build_valid_15_fixture(ref_time: datetime):
    articles_lookup = {}
    events_lookup = {}
    dom_stories, ind_stories, intl_stories = [], [], []
    verified_events = []

    for i in range(1, 6):
        # Domestic
        d_art = Article(
            id=f"dom_art_{i}",
            title=f"Supreme Court directs Centre to submit status report on national highway project {i}",
            url=f"https://www.thehindu.com/news/national/sc-highway-report-{i}.ece",
            source_name="The Hindu",
            published_at=ref_time - timedelta(hours=2),
            content_text=f"The Supreme Court of India directed the central government to submit a report on national highway project {i}.",
            category=NewsCategory.DOMESTIC,
            is_verified_url=True,
            date_verified=True,
            is_valid_date=True,
        )
        d_ev = Event(
            id=f"dom_ev_{i}",
            canonical_title=d_art.title,
            description=d_art.content_text,
            event_category=NewsCategory.DOMESTIC,
            article_ids=[d_art.id],
            verification_tier=VerificationTier.TWO_SOURCE_VERIFIED,
            metadata={"domestic_trending_score": 85.0},
        )
        articles_lookup[d_art.id] = d_art
        events_lookup[d_ev.id] = d_ev
        verified_events.append(d_ev)
        dom_stories.append(
            EditorialStorySelection(
                section="domestic",
                event_id=d_ev.id,
                headline=d_art.title,
                summary=f"The apex court set a two-week deadline for compliance on highway corridor {i} across Indian states.",
                source=d_art.source_name,
                url=d_art.url,
            )
        )

        # India
        in_art = Article(
            id=f"in_art_{i}",
            title=f"Infosys Unit {i} Q3 net profit rises {10 + i}% to Rs {1000 * i} crore",
            url=f"https://www.business-standard.com/companies/results/infosys-unit-{i}-q3-profit-1261210.html",
            source_name="Business Standard",
            published_at=ref_time - timedelta(hours=3),
            content_text=f"Infosys Unit {i} reported Q3 net profit rising {10 + i}% to Rs {1000 * i} crore in India.",
            category=NewsCategory.INDIA,
            is_verified_url=True,
            date_verified=True,
            is_valid_date=True,
        )
        in_ev = Event(
            id=f"in_ev_{i}",
            canonical_title=in_art.title,
            description=in_art.content_text,
            companies_involved=[f"Infosys Unit {i}"],
            financial_figures=[f"Rs {1000 * i} crore", f"{10 + i}%"],
            event_category=NewsCategory.INDIA,
            article_ids=[in_art.id],
            verification_tier=VerificationTier.TWO_SOURCE_VERIFIED,
        )
        articles_lookup[in_art.id] = in_art
        events_lookup[in_ev.id] = in_ev
        verified_events.append(in_ev)
        ind_stories.append(
            EditorialStorySelection(
                section="india",
                event_id=in_ev.id,
                headline=in_art.title,
                summary=f"Strong domestic order execution lifted quarterly operating margins for Infosys Unit {i}.",
                source=in_art.source_name,
                url=in_art.url,
            )
        )

        # International
        int_art = Article(
            id=f"intl_art_{i}",
            title=f"GlobalTech {i} raises ${100 * i} million Series D funding round for AI infrastructure",
            url=f"https://www.reuters.com/business/globaltech-{i}-raises-series-d-2026-12-10/",
            source_name="Reuters",
            published_at=ref_time - timedelta(hours=4),
            content_text=f"GlobalTech {i} raised ${100 * i} million in a Series D funding round led by institutional funds.",
            category=NewsCategory.INTERNATIONAL,
            is_verified_url=True,
            date_verified=True,
            is_valid_date=True,
        )
        int_ev = Event(
            id=f"intl_ev_{i}",
            canonical_title=int_art.title,
            description=int_art.content_text,
            companies_involved=[f"GlobalTech {i}"],
            financial_figures=[f"${100 * i} million"],
            event_category=NewsCategory.INTERNATIONAL,
            article_ids=[int_art.id],
            verification_tier=VerificationTier.TWO_SOURCE_VERIFIED,
        )
        articles_lookup[int_art.id] = int_art
        events_lookup[int_ev.id] = int_ev
        verified_events.append(int_ev)
        intl_stories.append(
            EditorialStorySelection(
                section="international",
                event_id=int_ev.id,
                headline=int_art.title,
                summary=f"The fresh institutional capital will finance next-generation data center deployments for GlobalTech {i}.",
                source=int_art.source_name,
                url=int_art.url,
            )
        )

    payload = BriefingEditorialPayload(
        domestic_stories=dom_stories,
        india_stories=ind_stories,
        international_stories=intl_stories,
    )
    return payload, events_lookup, articles_lookup, verified_events


def test_stage9_self_heal_swaps_check14_failing_international_story():
    """If an International story fails Check 14 in Stage 9, autonomous repair swaps it with a valid reserve."""
    ref_time = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)
    payload, events_lookup, articles_lookup, verified_events = _build_valid_15_fixture(ref_time)

    # Replace slot 5 of International with a commentary article that fails Check 14
    bad_art = Article(
        id="intl_bad_art",
        title="From Pakistan to Cyprus: The strategic cost of regional double standards",
        url="https://www.reuters.com/world/regional-diplomacy-commentary-2026-12-10/",
        source_name="Reuters",
        published_at=ref_time - timedelta(hours=2),
        content_text="Diplomatic commentary examining shifting regional alliances across Europe and South Asia.",
        category=NewsCategory.INTERNATIONAL,
        is_verified_url=True,
        date_verified=True,
        is_valid_date=True,
    )
    bad_ev = Event(
        id="intl_bad_ev",
        canonical_title=bad_art.title,
        description=bad_art.content_text,
        event_category=NewsCategory.INTERNATIONAL,
        article_ids=[bad_art.id],
        verification_tier=VerificationTier.TWO_SOURCE_VERIFIED,
    )
    articles_lookup[bad_art.id] = bad_art
    events_lookup[bad_ev.id] = bad_ev
    payload.international_stories[4] = EditorialStorySelection(
        section="international",
        event_id=bad_ev.id,
        headline=bad_art.title,
        summary="Analysts weigh the diplomatic implications of shifting bilateral alliances.",
        source=bad_art.source_name,
        url=bad_art.url,
    )

    # Add a valid reserve International candidate
    reserve_art = Article(
        id="intl_reserve_art",
        title="Exa raises $500 million Series D funding round for AI agent search",
        url="https://fortune.com/2026/12/09/exa-raises-500-million-series-d/",
        source_name="Fortune",
        published_at=ref_time - timedelta(hours=3),
        content_text="Exa raised $500 million in a Series D funding round led by institutional venture investors.",
        category=NewsCategory.INTERNATIONAL,
        is_verified_url=True,
        date_verified=True,
        is_valid_date=True,
    )
    reserve_ev = Event(
        id="intl_reserve_ev",
        canonical_title=reserve_art.title,
        description=reserve_art.content_text,
        companies_involved=["Exa"],
        financial_figures=["$500 million"],
        event_category=NewsCategory.INTERNATIONAL,
        article_ids=[reserve_art.id],
        verification_tier=VerificationTier.TWO_SOURCE_VERIFIED,
    )
    articles_lookup[reserve_art.id] = reserve_art
    verified_events.append(reserve_ev)

    ctx = SimpleNamespace(
        verified_events=verified_events,
        high_confidence_single_candidates=[],
        single_source_events=[],
        articles_lookup=articles_lookup,
        dedup_rejected_event_ids=set(),
        target_date=date(2026, 12, 10),
    )

    validator = FinalValidationEngine()
    initial_report = validator.validate_briefing(
        payload=payload,
        events_lookup=events_lookup,
        articles_lookup=articles_lookup,
        target_date=ctx.target_date,
        strict_5_per_section=True,
        quality_ladder_mode=True,
        run_reference_time=ref_time,
    )
    assert initial_report.is_valid is False
    assert initial_report.failed_check_id == 14

    repaired_report = attempt_stage9_self_heal(
        validator=validator,
        validation_report=initial_report,
        payload=payload,
        event_by_id=events_lookup,
        ctx=ctx,
        history_store=None,
        run_reference_time=ref_time,
        log_exec=lambda *a, **k: None,
    )
    assert repaired_report.is_valid is True, f"Expected self-heal to pass all 20 checks, failed #{repaired_report.failed_check_id}: {repaired_report.failure_reason}"
    assert payload.international_stories[4].event_id == "intl_reserve_ev"


def test_stage9_self_heal_reverts_fabricated_headline_number():
    """If Gemini introduces an ungrounded number (Check 11/12), autonomous repair reverts to verified source title."""
    ref_time = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)
    payload, events_lookup, articles_lookup, verified_events = _build_valid_15_fixture(ref_time)

    # Inject a fabricated number into India story #1 headline
    payload.india_stories[0].headline = "Infosys Unit 1 Q3 net profit surges 99% to Rs 88888 crore"

    ctx = SimpleNamespace(
        verified_events=verified_events,
        high_confidence_single_candidates=[],
        single_source_events=[],
        articles_lookup=articles_lookup,
        dedup_rejected_event_ids=set(),
        target_date=date(2026, 12, 10),
    )

    validator = FinalValidationEngine()
    initial_report = validator.validate_briefing(
        payload=payload,
        events_lookup=events_lookup,
        articles_lookup=articles_lookup,
        target_date=ctx.target_date,
        strict_5_per_section=True,
        quality_ladder_mode=True,
        run_reference_time=ref_time,
    )
    assert initial_report.is_valid is False
    assert initial_report.failed_check_id in (11, 12)

    repaired_report = attempt_stage9_self_heal(
        validator=validator,
        validation_report=initial_report,
        payload=payload,
        event_by_id=events_lookup,
        ctx=ctx,
        history_store=None,
        run_reference_time=ref_time,
        log_exec=lambda *a, **k: None,
    )
    assert repaired_report.is_valid is True, f"Expected headline revert to heal Check 11/12, got: {repaired_report.failure_reason}"
    assert "88888" not in payload.india_stories[0].headline
    assert "1000" in payload.india_stories[0].headline
