"""Citation metrics calculations."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from .models import CitationSnapshot, Publication, Researcher, ResearcherSnapshot


@dataclass
class PaperMetrics:
    """Metrics for a single publication."""
    title: str
    year: int | None
    current_citations: int
    previous_citations: int | None
    citation_delta: int | None
    velocity: float  # citations per day (30-day window)
    citations_per_year: float | None
    new_citations_7d: int | None = None
    new_citations_30d: int | None = None


@dataclass
class ResearcherMetrics:
    """Computed metrics for a researcher."""
    scholar_id: str
    name: str
    total_citations: int
    h_index: int
    i10_index: int
    num_publications: int
    citation_velocity: float  # total citations gained per day (30-day)
    citation_acceleration: float  # change in velocity between windows
    citation_half_life: float | None  # weighted median age by velocity
    trending_papers: list[PaperMetrics] = field(default_factory=list)
    declining_papers: list[PaperMetrics] = field(default_factory=list)


@dataclass
class HIndexCandidate:
    """A paper that still needs citations to count toward h+1."""
    title: str
    publication_id: int
    current_citations: int
    citations_needed: int
    velocity: float  # blended 30/90-day citations per day
    days_to_h: float | None  # estimated days to reach h+1 citations at that velocity
    in_core: bool = False  # currently counts toward h but sits exactly at h


@dataclass
class HIndexOutlook:
    """What it takes to move the h-index from h to h+1."""
    h_index: int
    target: int  # h + 1
    papers_short: int  # how many more papers must reach `target` citations
    projected_days: float | None  # when the papers_short-th fastest paper gets there
    candidates: list[HIndexCandidate] = field(default_factory=list)


class MetricsCalculator:
    """Computes standard and custom citation metrics."""

    def __init__(self, session: Session, window_days: int = 30):
        self.session = session
        self.window_days = window_days

    def compute(self, scholar_id: str) -> ResearcherMetrics | None:
        """Compute all metrics for a researcher."""
        researcher = (
            self.session.query(Researcher)
            .filter(Researcher.scholar_id == scholar_id)
            .first()
        )
        if not researcher:
            return None

        # Latest researcher snapshot
        latest_snap = (
            self.session.query(ResearcherSnapshot)
            .filter(ResearcherSnapshot.researcher_id == researcher.id)
            .order_by(ResearcherSnapshot.recorded_at.desc())
            .first()
        )

        total_citations = latest_snap.total_citations if latest_snap else 0
        h_index = latest_snap.h_index if latest_snap else 0
        i10_index = latest_snap.i10_index if latest_snap else 0

        publications = (
            self.session.query(Publication)
            .filter(Publication.researcher_id == researcher.id)
            .all()
        )

        paper_metrics = []
        for pub in publications:
            pm = self._compute_paper_metrics(pub)
            if pm:
                paper_metrics.append(pm)

        velocity = sum(pm.velocity for pm in paper_metrics)
        acceleration = self._compute_acceleration(researcher.id)

        # Trending: top 10 by velocity (positive only)
        trending = sorted(
            [pm for pm in paper_metrics if pm.velocity > 0],
            key=lambda pm: pm.velocity,
            reverse=True,
        )[:10]

        # Declining: negative delta
        declining = sorted(
            [pm for pm in paper_metrics if pm.citation_delta is not None and pm.citation_delta < 0],
            key=lambda pm: pm.citation_delta,
        )

        half_life = self._compute_half_life(paper_metrics)

        return ResearcherMetrics(
            scholar_id=scholar_id,
            name=researcher.name,
            total_citations=total_citations,
            h_index=h_index,
            i10_index=i10_index,
            num_publications=len(publications),
            citation_velocity=velocity,
            citation_acceleration=acceleration,
            citation_half_life=half_life,
            trending_papers=trending,
            declining_papers=declining,
        )

    def _compute_paper_metrics(self, pub: Publication) -> PaperMetrics | None:
        """Compute metrics for a single publication."""
        snapshots = (
            self.session.query(CitationSnapshot)
            .filter(CitationSnapshot.publication_id == pub.id)
            .order_by(CitationSnapshot.recorded_at.desc())
            .all()
        )

        if not snapshots:
            return None

        current = snapshots[0]
        now = datetime.utcnow()
        delta, velocity = self._window_velocity(snapshots, self.window_days, now)

        previous_citations = snapshots[1].citation_count if len(snapshots) >= 2 else None
        citation_delta = current.citation_count - previous_citations if previous_citations is not None else delta

        # Citations per year (annualized)
        cpy = None
        if pub.year and current.citation_count > 0:
            years = max(now.year - pub.year, 1)
            cpy = current.citation_count / years

        # New citations in last 7 and 30 days
        new_7d = self._citations_since(snapshots, current, now - timedelta(days=7))
        new_30d = self._citations_since(snapshots, current, now - timedelta(days=30))

        return PaperMetrics(
            title=pub.title,
            year=pub.year,
            current_citations=current.citation_count,
            previous_citations=previous_citations,
            citation_delta=citation_delta,
            velocity=velocity,
            citations_per_year=cpy,
            new_citations_7d=new_7d,
            new_citations_30d=new_30d,
        )

    @staticmethod
    def _window_velocity(
        snapshots: list, window_days: int, now: datetime
    ) -> tuple[int | None, float]:
        """Return (citation delta, citations/day) over roughly *window_days*.

        Baseline is the newest snapshot at or before the window start; if the
        history is shorter than the window, the earliest snapshot is used.
        *snapshots* must be ordered most-recent-first.
        """
        current = snapshots[0]
        window_start = now - timedelta(days=window_days)
        baseline = next((s for s in snapshots if s.recorded_at <= window_start), None)
        if baseline is None or baseline.id == current.id:
            if len(snapshots) < 2:
                return None, 0.0
            baseline = snapshots[-1]
        delta = current.citation_count - baseline.citation_count
        days_elapsed = (current.recorded_at - baseline.recorded_at).total_seconds() / 86400
        return delta, delta / max(days_elapsed, 1)

    def _blended_velocity(self, snapshots: list, now: datetime) -> float:
        """Average of 30- and 90-day velocity.

        Snapshots are ~weekly, so a 30-day window swings on a single citation;
        mixing in 90 days steadies it while still favouring recent momentum.
        """
        if len(snapshots) < 2:
            return 0.0
        _, v30 = self._window_velocity(snapshots, 30, now)
        _, v90 = self._window_velocity(snapshots, 90, now)
        return max((v30 + v90) / 2, 0.0)

    @staticmethod
    def _citations_since(
        snapshots: list, current, cutoff: datetime
    ) -> int | None:
        """Return new citations since the snapshot closest to *cutoff*.

        *snapshots* must be ordered most-recent-first (as returned by
        ``_compute_paper_metrics``).  Returns ``None`` when no snapshot
        exists at or before *cutoff*.
        """
        baseline = None
        for snap in snapshots:
            if snap.recorded_at <= cutoff:
                baseline = snap
                break
        if baseline is None or baseline.id == current.id:
            return None
        return current.citation_count - baseline.citation_count

    def _compute_acceleration(self, researcher_id: int) -> float:
        """Compute citation acceleration (change in velocity between windows)."""
        now = datetime.utcnow()
        window1_start = now - timedelta(days=self.window_days)
        window2_start = now - timedelta(days=self.window_days * 2)

        # Get total citations at three points in time
        def _total_at(before: datetime) -> int | None:
            snap = (
                self.session.query(ResearcherSnapshot)
                .filter(
                    ResearcherSnapshot.researcher_id == researcher_id,
                    ResearcherSnapshot.recorded_at <= before,
                )
                .order_by(ResearcherSnapshot.recorded_at.desc())
                .first()
            )
            return snap.total_citations if snap else None

        current_snap = (
            self.session.query(ResearcherSnapshot)
            .filter(ResearcherSnapshot.researcher_id == researcher_id)
            .order_by(ResearcherSnapshot.recorded_at.desc())
            .first()
        )
        if not current_snap:
            return 0.0

        c_now = current_snap.total_citations or 0
        c_w1 = _total_at(window1_start)
        c_w2 = _total_at(window2_start)

        if c_w1 is not None and c_w2 is not None:
            v_recent = (c_now - c_w1) / self.window_days
            v_prev = (c_w1 - c_w2) / self.window_days
            return v_recent - v_prev

        return 0.0

    def _compute_half_life(self, paper_metrics: list[PaperMetrics]) -> float | None:
        """Compute citation half-life: weighted median age of papers by velocity."""
        now = datetime.utcnow()
        weighted = []
        for pm in paper_metrics:
            if pm.year and pm.velocity > 0:
                age = max(now.year - pm.year, 0)
                weighted.append((age, pm.velocity))

        if not weighted:
            return None

        # Sort by age
        weighted.sort(key=lambda x: x[0])
        total_weight = sum(w for _, w in weighted)
        if total_weight == 0:
            return None

        cumulative = 0.0
        for age, weight in weighted:
            cumulative += weight
            if cumulative >= total_weight / 2:
                return float(age)

        return weighted[-1][0]

    def h_index_candidates(self, scholar_id: str) -> HIndexOutlook | None:
        """Work out what it takes to move the h-index from h to h+1.

        Reaching h+1 needs h+1 papers with at least h+1 citations, so papers
        sitting exactly at h (inside the current h-core) must each gain one
        too; usually several papers have to cross, not just one.

        Candidates are ranked by estimated days to reach h+1 citations at
        their blended 30/90-day velocity, not by how few they need, so a
        fast-moving paper further back isn't hidden behind stalled ones.
        Stalled papers are listed only when they're close (within ~10%).
        """
        researcher = (
            self.session.query(Researcher)
            .filter(Researcher.scholar_id == scholar_id)
            .first()
        )
        if not researcher:
            return None

        publications = (
            self.session.query(Publication)
            .filter(Publication.researcher_id == researcher.id)
            .all()
        )

        now = datetime.utcnow()
        pub_info = []  # (pub_id, title, citations, velocity)
        for pub in publications:
            snapshots = (
                self.session.query(CitationSnapshot)
                .filter(CitationSnapshot.publication_id == pub.id)
                .order_by(CitationSnapshot.recorded_at.desc())
                .all()
            )
            if not snapshots:
                continue
            pub_info.append((pub.id, pub.title, snapshots[0].citation_count,
                             self._blended_velocity(snapshots, now)))

        pub_info.sort(key=lambda x: x[2], reverse=True)

        h_index = 0
        for rank, (_, _, cites, _) in enumerate(pub_info, 1):
            if cites >= rank:
                h_index = rank

        target = h_index + 1
        papers_short = max(target - sum(1 for p in pub_info if p[2] >= target), 0)
        near = max(3, -(-target // 10))  # stalled papers this close are still worth listing

        candidates = []
        for rank, (pub_id, title, cites, vel) in enumerate(pub_info, 1):
            needed = target - cites
            if needed <= 0:
                continue  # already has h+1 citations
            if vel <= 0 and needed > near:
                continue  # stalled and far away: noise
            candidates.append(HIndexCandidate(
                title=title,
                publication_id=pub_id,
                current_citations=cites,
                citations_needed=needed,
                velocity=vel,
                days_to_h=round(needed / vel, 1) if vel > 0 else None,
                in_core=rank <= h_index,
            ))

        candidates.sort(key=lambda c: (c.days_to_h is None,
                                       c.days_to_h if c.days_to_h is not None else 0,
                                       c.citations_needed))

        # The h-index ticks up once the papers_short-th fastest paper arrives.
        etas = [c.days_to_h for c in candidates if c.days_to_h is not None]
        projected = etas[papers_short - 1] if 0 < papers_short <= len(etas) else None

        return HIndexOutlook(
            h_index=h_index,
            target=target,
            papers_short=papers_short,
            projected_days=projected,
            candidates=candidates,
        )
