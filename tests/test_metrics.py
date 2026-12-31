"""Tests for h-index outlook (h -> h+1 candidates)."""

from datetime import datetime, timedelta

import pytest

from scholar_watch.config import AppConfig, DatabaseConfig
from scholar_watch.database import get_session, init_db, reset_engine
from scholar_watch.metrics import MetricsCalculator
from scholar_watch.models import CitationSnapshot, Publication, Researcher, ScrapeRun


@pytest.fixture
def session(tmp_path):
    reset_engine()
    config = AppConfig(database=DatabaseConfig(path=str(tmp_path / "test.db")))
    init_db(config)
    s = get_session(config)
    yield s
    s.close()
    reset_engine()


def _add_paper(session, researcher, title, history):
    """history: list of (days_ago, citation_count)."""
    pub = Publication(researcher_id=researcher.id, title=title)
    session.add(pub)
    run = ScrapeRun(status="completed")
    session.add(run)
    session.flush()
    now = datetime.utcnow()
    for days_ago, count in history:
        session.add(CitationSnapshot(
            publication_id=pub.id,
            scrape_run_id=run.id,
            citation_count=count,
            recorded_at=now - timedelta(days=days_ago),
        ))
    return pub


def test_outlook_counts_core_papers_and_ranks_by_eta(session):
    r = Researcher(scholar_id="abc", name="Test")
    session.add(r)
    session.flush()

    # h = 3: three papers with >= 3 citations; two sit exactly at 3.
    _add_paper(session, r, "big", [(100, 10), (0, 10)])
    _add_paper(session, r, "core-stalled", [(100, 3), (0, 3)])
    _add_paper(session, r, "core-moving", [(100, 2), (0, 3)])
    # Below the core: one close but stalled, one far back but fast.
    _add_paper(session, r, "close-stalled", [(100, 2), (0, 2)])
    _add_paper(session, r, "far-fast", [(100, 0), (40, 0), (0, 3)])
    session.commit()

    out = MetricsCalculator(session).h_index_candidates("abc")
    assert out.h_index == 3
    assert out.target == 4
    # Only "big" has >= 4, so three more papers must reach 4.
    assert out.papers_short == 3

    titles = [c.title for c in out.candidates]
    # Moving papers come first (by ETA), stalled ones last.
    assert titles.index("far-fast") < titles.index("close-stalled")
    assert titles[-1] in ("core-stalled", "close-stalled")
    core = {c.title: c.in_core for c in out.candidates}
    assert core["core-stalled"] is True and core["core-moving"] is True
    assert core["far-fast"] is False
    # Only two papers are moving but three must cross, so there's no projected date.
    assert out.projected_days is None


def test_projected_days_is_kth_fastest(session):
    r = Researcher(scholar_id="xyz", name="Test")
    session.add(r)
    session.flush()
    _add_paper(session, r, "a", [(100, 5), (0, 5)])
    _add_paper(session, r, "b", [(100, 1), (0, 2)])   # h = 2, target 3
    _add_paper(session, r, "c", [(100, 0), (0, 2)])
    session.commit()

    out = MetricsCalculator(session).h_index_candidates("xyz")
    assert out.h_index == 2
    assert out.papers_short == 2
    etas = sorted(c.days_to_h for c in out.candidates)
    assert out.projected_days == etas[1]


def test_unknown_researcher_returns_none(session):
    assert MetricsCalculator(session).h_index_candidates("nope") is None
