import hashlib
import json
import shutil
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from typer.testing import CliRunner

from pipeline.budget import Budget
from pipeline.cluster import append_history, match_or_create
from pipeline.config import load_scoring, load_taxonomy
from pipeline.embed import l2_normalize
from pipeline.jsonio import item_path
from pipeline.llm import Enrichment, Synthesis
from pipeline.models import Finding, Item
from pipeline.sources.arxiv import ArxivAdapter
from pipeline.sources.arxiv_announcements import PhysicsAnnouncements
from pipeline.sources.europepmc import EuropePmcAdapter
from pipeline.store import Store
from pipeline.run import (
    Deps, is_degraded, run_backfill, run_day, run_reprocess, run_repair_synthesis, synthesis_repair_targets,
)
from pipeline.__main__ import app


TODAY = date(2026, 11, 20)


class FakeAdapter:
    def __init__(self, name, items=(), error=None):
        self.name, self.items, self.error = name, items, error
        self.calls = []

    def fetch(self, start, end, client):
        self.calls.append((start, end))
        if self.error:
            raise self.error
        return [item.model_copy(deep=True) for item in self.items
                if start <= item.published_at <= end]


class FakeLLM:
    def __init__(self, budget):
        self.budget = budget
        self.fallback = False
        self.calls = []
        self.batches = []
        self.irrelevant_ids: set[str] = set()

    def enrich(self, item, taxonomy, hints):
        self.budget.record('claude-haiku-5-5', 100, 20)
        return Enrichment(summary=item.title, primary='structural', secondary=[],
                          relevant=item.id not in self.irrelevant_ids)

    def review_cohesion(self, prompt, items, key, *, model='claude-haiku-5-5', effort='low'):
        assert all(item.title in prompt for item in items)
        return {'groups': [{'topic': 'Fixture shared research question', 'evidence': [{'id': i.id} for i in items]}]}

    def enrich_batch(self, items, taxonomy, hints_by_id, model='claude-haiku-5-5'):
        self.batches.append([item.id for item in items])
        self.budget.record('claude-haiku-5-5', 100 * len(items), 20 * len(items), batch=True)
        return {item.id: Enrichment(summary=item.title, primary='structural', secondary=[],
                                    relevant=item.id not in self.irrelevant_ids)
                for item in items}

    def synthesize(self, topic, items, signals, previous, model, *, on_repeated_429=None):
        self.calls.append(model)
        self.budget.record(model, 100, 20)
        if self.fallback:
            return None
        return Synthesis(label='Protein Design', headline='Protein design evidence', summary='New evidence.',
                         synthesis='Evidence from these items.', item_one_liners={})


class FakeEmbedder:
    def embed(self, texts):
        return np.array([[1, *(byte / 2550 for byte in hashlib.sha256(
            text.split('\n', 1)[0].encode()).digest()[:4])] for text in texts], dtype=np.float32)


def tree(root):
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}


@pytest.fixture
def ctx(tmp_path, fixtures_root):
    root = tmp_path / 'data'
    shutil.copytree(fixtures_root / 'data', root)
    store = Store(root, 'computational')
    items = [Item(id=f'biorxiv:test-{i}', source='biorxiv', type='preprint',
                  title=f'Protein binder experiment {i}', url=f'https://example.org/{i}',
                  doi=None, published_at=TODAY, first_seen=TODAY, authors=[], org=None,
                  abstract=f'Binder experiment {i}.', summary=None, primary_category=None,
                  published_doi=None, preprint_id=None) for i in range(3)]
    budget = Budget(root / 'computational/llm_spend.json', 50)
    llm = FakeLLM(budget)
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: pytest.fail(f'unexpected network: {request.url}')))
    deps = Deps([FakeAdapter('biorxiv', items), FakeAdapter('arxiv'), FakeAdapter('pubmed')],
                llm, FakeEmbedder(), budget, load_scoring(), load_taxonomy('computational'), {}, client)
    yield SimpleNamespace(store=store, deps=deps, items=items, root=root)
    client.close()


def test_retracted_clinical_study_cannot_reenter_a_restored_daily_window(ctx, monkeypatch):
    adapter = EuropePmcAdapter({'europepmc': {'journals': []}})
    report = [item.model_copy(update={'source': 'europepmc', 'type': 'published', 'id': f'med:{n}',
                                      'metadata': {'pmid': str(n)}}) for n, item in enumerate(ctx.items)]
    def fetch(self, start, end, client):
        self.screening = {'0': {'status': 'retracted'}} if end > TODAY else {}
        return report[1:] if end > TODAY else report

    monkeypatch.setattr(EuropePmcAdapter, 'fetch', fetch)
    ctx.deps.adapters = [adapter]
    assert run_day('computational', TODAY, ctx.store, ctx.deps).ranked
    next_day = run_day('computational', TODAY + timedelta(days=1), ctx.store, ctx.deps)
    assert not next_day.ranked
    assert ctx.store.get_day(TODAY).ranked
    assert not ctx.store.get_item('med:0').relevant
    assert ctx.store.get_item('med:0').metadata['screening_status'] == 'retracted'


def test_announcement_editions_retain_their_collection_and_survive_source_failure(ctx, tmp_path, monkeypatch):
    store = Store(tmp_path / 'trial', 'physics-expanded')
    ctx.deps.adapters = [ArxivAdapter({'arxiv': {'categories': ['physics.atom-ph']}})]
    seen = []
    def fetch(adapter, start, day, client):
        seen.append(day)
        adapter.mailings = {str(start + timedelta(days=i)): {'new': 0, 'cross': 0, 'replacement': 0}
                            for i in range((day - start).days + 1)}
        return []
    monkeypatch.setattr(PhysicsAnnouncements, 'fetch', fetch)
    first = run_day(store.domain, TODAY, store, ctx.deps, arxiv_announcements=True)
    following = TODAY + timedelta(days=1)
    next_day = run_day(store.domain, following, store, ctx.deps)
    assert len(first.run.arxiv_mailings) == len(next_day.run.arxiv_mailings) == 7
    assert str(following) in next_day.run.arxiv_mailings and str(following) not in first.run.arxiv_mailings
    assert run_day(store.domain, following, store, ctx.deps, replay=True).run.arxiv_mailings == next_day.run.arxiv_mailings
    assert seen == [TODAY, following]
    before = tree(store.root)
    def unavailable(*args):
        raise ValueError('Missing mailing page')
    monkeypatch.setattr(PhysicsAnnouncements, 'fetch', unavailable)
    with pytest.raises(ValueError, match='Missing mailing page'):
        run_day(store.domain, following + timedelta(days=1), store, ctx.deps)
    with pytest.raises(ValueError, match='field pilot'):
        run_backfill(store.domain, TODAY, following, store, ctx.deps, resume=True)
    assert tree(store.root) == before
    first.run.arxiv_mailings = None
    other = Store(tmp_path / 'submission', store.domain)
    other.put_day(first)
    with pytest.raises(ValueError, match='separate'):
        run_day(other.domain, following, other, ctx.deps, arxiv_announcements=True)


def test_replay_uses_only_the_latest_saved_snapshot(ctx, monkeypatch):
    with pytest.raises(ValueError, match='latest saved edition'):
        run_day('computational', TODAY, ctx.store, ctx.deps, replay=True)
    original = run_day('computational', TODAY, ctx.store, ctx.deps)
    original.run.source_status['pubmed'] = 'partial'
    original.run.notes.extend(['book-date-source-unavailable:test:id', 'cohesion-review-failed:stale'])
    ctx.store.put_day(original)
    monkeypatch.setattr(FakeAdapter, 'fetch', lambda *args: pytest.fail('replay fetched new papers'))
    monkeypatch.setattr('pipeline.run.collect_attention', lambda *args, **kwargs: pytest.fail('replay refreshed attention'))
    replay = run_day('computational', TODAY, ctx.store, ctx.deps, replay=True)
    assert replay.ranked == original.ranked and replay.run.source_status == original.run.source_status
    assert replay.run.status == 'degraded' and replay.run.backfilled == original.run.backfilled
    assert 'book-date-source-unavailable:test:id' in replay.run.notes and 'cohesion-review-failed:stale' not in replay.run.notes
    ctx.store.put_day(original.model_copy(update={'date': TODAY + timedelta(days=1)}))
    with pytest.raises(ValueError, match='latest saved edition'):
        run_day('computational', TODAY, ctx.store, ctx.deps, replay=True)


def test_edition_keeps_the_arxiv_subjects_actually_queried(ctx, monkeypatch):
    arxiv = ArxivAdapter({'arxiv': {'categories': ['quant-ph']}})
    monkeypatch.setattr(arxiv, 'fetch', lambda *args: [])
    ctx.deps.adapters = [a for a in ctx.deps.adapters if a.name != 'arxiv'] + [arxiv]
    original = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert original.run.arxiv_categories == ['quant-ph']
    arxiv.config['arxiv']['categories'].append('physics.atom-ph')
    replay = run_day('computational', TODAY, ctx.store, ctx.deps, replay=True)
    assert replay.run.arxiv_categories == ['quant-ph']
    recollected = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert recollected.run.arxiv_categories == ['quant-ph', 'physics.atom-ph']
    recollected.run.arxiv_categories = None
    ctx.store.put_day(recollected)
    assert 'arxiv_categories' not in run_day('computational', TODAY, ctx.store, ctx.deps, replay=True).run.model_dump()


def test_28_day_collection_audit_replay_and_store_isolation(ctx, tmp_path):
    from pipeline.edition_audit import audit_edition, compare_windows

    field = 'earth-environment'
    store = Store(tmp_path / 'monthly', field)
    papers = [ctx.items[0].model_copy(update={
        'id': f'doi:10.1234/river-{age}', 'source': 'crossref', 'type': 'published',
        'title': f'River level observations at station {age}', 'abstract': 'Water levels were measured.',
        'published_at': TODAY - timedelta(days=age),
    }) for age in (28, 27, 14, 0)]
    ctx.deps.adapters = [FakeAdapter('crossref', papers)]
    ctx.deps.taxonomy = load_taxonomy(field).model_copy(update={'review_cluster_cohesion': False})
    result = run_day(field, TODAY, store, ctx.deps, window_days=28)
    assert result.run.window_days == 28 and result.window_start == papers[1].published_at
    assert not store.has_item(papers[0].id)
    ranked, = result.ranked
    entry, = store.get_topic(ranked.slug).history
    assert set(entry.item_ids) == {p.id for p in papers[1:]} and entry.count_7d == 1
    assert ranked.signals.published == 3
    report, = audit_edition(store, TODAY, TODAY)['days']
    assert report['window_start'] == str(result.window_start) and report['top10_evidence_items'] == 3
    assert compare_windows(store, TODAY)['weekly_clusters'] == [0, 0, 0, 0]
    assert run_day(field, TODAY, store, ctx.deps, replay=True).ranked == result.ranked
    before = tree(store.root)
    with pytest.raises(ValueError, match='separate data root'):
        run_day(field, TODAY, store, ctx.deps, window_days=7)
    assert tree(store.root) == before
    next_day = run_day(field, TODAY + timedelta(days=28), store, ctx.deps)
    assert next_day.run.window_days == 28 and not next_day.ranked


def test_physics_replay_resynthesizes_when_the_reviewed_passage_changes(ctx, monkeypatch, tmp_path):
    field = 'physics-expanded'
    store = Store(tmp_path / 'reviewed', field)
    ctx.deps.taxonomy = load_taxonomy(field)
    papers = [paper.model_copy(update={'source': 'arxiv', 'id': f'arxiv:test-{n}', 'primary_category': 'stellar',
              'title': f'Rotation period in cluster {n}', 'abstract': 'Periods are measured. Uncertainty is reported.',
              'summary': 'Stellar rotation periods.'}) for n, paper in enumerate(ctx.items)]
    ctx.deps.adapters = [FakeAdapter('arxiv', papers)]
    passage = 'Periods are measured.'
    def review(prompt, items, key, **options):
        evidence = [{'id': item.id} for item in items]
        if options.get('compare_results'):
            for item, anchor in zip(items, evidence, strict=True):
                anchor.update(field='abstract', start=item.abstract.index(passage), length=len(passage),
                              reported_output='Stellar rotation period')
        return {'groups': [{'topic': 'How do stellar rotation periods vary?', 'evidence': evidence}]}
    monkeypatch.setattr(ctx.deps.llm, 'review_cohesion', review)
    received = []
    def write(topic, items, signals, previous, model, **kwargs):
        received.append(kwargs['result_passages'])
        return Synthesis(label='Stellar rotation', headline='Measured stellar periods', summary='Rotation periods.',
                         synthesis='Observed periods in star clusters.', item_one_liners={})
    monkeypatch.setattr(ctx.deps.llm, 'synthesize', write)
    day = run_day(field, TODAY, store, ctx.deps)
    assert len(day.ranked) == 1 and received == [{p.id: passage for p in papers}]
    assert store.get_topic(day.ranked[0].slug).history[-1].result_passages == received[0]
    run_day(field, TODAY, store, ctx.deps, replay=True)
    assert len(received) == 1
    passage = 'Uncertainty is reported.'
    ctx.deps.taxonomy.comparison_guidance += ' Also identify the reported uncertainty.'
    run_day(field, TODAY, store, ctx.deps, replay=True)
    assert len(received) == 2 and received[-1] == {p.id: passage for p in papers}
    first_review = store.get_topic(day.ranked[0].slug).history[-1].result_review
    ctx.deps.taxonomy.comparison_guidance += ' Compare the observing programs.'
    run_day(field, TODAY, store, ctx.deps, replay=True)
    assert len(received) == 3 and received[-1] == received[-2]
    assert store.get_topic(day.ranked[0].slug).history[-1].result_review != first_review


def test_findings_stay_with_their_edition_on_rerun_and_fallback(ctx, monkeypatch):
    def synthesize(self, topic, items, signals, previous, model, **kwargs):
        if self.fallback:
            return None
        finding = Finding(heading='Shared inputs', body='The studies used shared inputs.', item_ids=[items[0].id])
        return Synthesis(label='Test', headline='Inputs', summary='Shared inputs.', synthesis=finding.body,
                         findings=[finding])

    monkeypatch.setattr(FakeLLM, 'synthesize', synthesize)
    first = run_day('computational', TODAY, ctx.store, ctx.deps)
    row = first.ranked[0]
    assert row.findings and ctx.store.get_topic(row.slug).findings == row.findings
    assert run_day('computational', TODAY, ctx.store, ctx.deps).ranked == first.ranked
    ctx.deps.llm.fallback = True
    following = run_day('computational', TODAY + timedelta(days=1), ctx.store, ctx.deps)
    assert following.ranked and all(not r.findings and r.synthesis is None for r in following.ranked)
    assert ctx.store.get_day(TODAY).ranked == first.ranked


def test_run_day_writes_day_topics_items(ctx, monkeypatch):
    enrich = ctx.deps.llm.enrich

    def mixed_categories(item, taxonomy, hints):
        result = enrich(item, taxonomy, hints)
        if item.id == ctx.items[-1].id:
            result.primary = 'systems'
        return result

    monkeypatch.setattr(ctx.deps.llm, 'enrich', mixed_categories)
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert ctx.store.get_day(TODAY) == result
    assert ctx.store.get_map().points
    assert result.ranked and result.run.status == 'ok'
    assert ctx.deps.adapters[0].calls == [(TODAY - timedelta(days=6), TODAY)]
    for item in ctx.items:
        assert ctx.store.get_item(item.id).summary
    assert ctx.store.get_embeddings([item.id for item in ctx.items]).shape == (3, 5)
    for topic in ctx.store.all_topics():
        assert len(topic.related) == 3 and topic.slug not in topic.related
        if topic.slug in {row.slug for row in result.ranked}:
            entry = next(entry for entry in topic.history if entry.date == TODAY)
            assert entry.rank and entry.signals.preprint == 3
            assert entry.category == topic.category == 'structural'
            assert entry.secondary_categories == topic.secondary_categories == ['systems']
        else:
            assert all(entry.date != TODAY for entry in topic.history)


def test_social_editions_share_only_prompt_matched_decisions(ctx, tmp_path, monkeypatch):
    domain = 'social-sciences'
    ctx.deps.taxonomy = load_taxonomy(domain)
    papers = [paper.model_copy(update={
        'source': 'arxiv', 'id': f'arxiv:classroom-{n}', 'title': f'Classroom attendance survey {n}',
        'abstract': 'The survey compares attendance across local schools.',
    }) for n, paper in enumerate(ctx.items)]
    ctx.deps.adapters = [FakeAdapter('arxiv', papers)]
    monkeypatch.setattr(FakeLLM, 'enrich', lambda self, item, taxonomy, hints:
                        Enrichment(summary=item.title, primary='education', secondary=[], relevant=True))
    first = Store(tmp_path / 'first', domain)
    second = Store(tmp_path / 'second', domain)
    for store in (first, second):
        for paper in papers:
            store.put_item(paper.model_copy(update={'summary': 'Previously excluded.', 'relevant': False}))
    baseline = run_day(domain, TODAY, first, ctx.deps)
    assert len(baseline.ranked) == 1
    decisions = first.root / domain / 'decisions'
    assert {p.name for p in decisions.iterdir()} == {'classifications', 'cohesion'}
    shutil.copytree(decisions, second.root / domain / 'decisions')
    receipt, = (decisions / 'cohesion').glob('*.json')
    local = second.root / domain / 'cohesion' / receipt.name
    second._write(local, {'groups': []})
    assert second.get_day(TODAY) is None
    monkeypatch.setattr(FakeLLM, 'enrich', lambda *args: pytest.fail('classified a known request'))
    monkeypatch.setattr(FakeLLM, 'review_cohesion', lambda *args: pytest.fail('reviewed a known group'))
    assert run_day(domain, TODAY, second, ctx.deps).ranked == baseline.ranked
    assert local.read_bytes() == receipt.read_bytes()
    for store, expected_hits in ((first, 0), (second, len(papers))):
        audit = json.loads((store.root / domain / 'audits' / f'screening-{TODAY}.json').read_text())
        assert audit['reused'] == expected_hits and audit['requested'] == len(papers) - expected_hits
        assert not audit['unavailable']
        assert all(store.get_item(paper.id).primary_category == 'education' for paper in papers)


def test_rerun_same_day_is_idempotent(ctx, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    before = tree(ctx.root)
    run_day('computational', TODAY, ctx.store, ctx.deps)
    assert tree(ctx.root) == before
    receipts = [json.loads(record.message.split(' edition_receipt=', 1)[1])
                for record in caplog.records if ' edition_receipt=' in record.message]
    first, retry = receipts
    assert first['attempt_model_cost_usd'] == first['cumulative_model_cost_usd'] == result.run.model_cost_usd
    assert retry == {**first, 'attempt_model_cost_usd': 0}
    topic = ctx.store.get_topic(result.ranked[0].slug)
    assert sum(entry.date == TODAY for entry in topic.history) == 1


@pytest.mark.parametrize('previous_rank, expected_calls', [(3, []), (4, ['gpt-6.2-sol'])])
def test_rerun_refreshes_summaries_crossing_the_top_three(ctx, previous_rank, expected_calls):
    ctx.deps.llm.openai = object()
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    result.ranked[0].rank = previous_rank
    ctx.store.put_day(result)
    ctx.deps.llm.calls.clear()
    run_day('computational', TODAY, ctx.store, ctx.deps)
    assert ctx.deps.llm.calls == expected_calls


def test_rerun_restores_legacy_growth_labels_without_model_spend(ctx):
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert result.ranked
    for row in result.ranked:
        row.signals.rise_baseline = None
    ctx.store.put_day(result)
    spend = ctx.deps.budget.total_spend_usd()
    rerun = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert ctx.deps.budget.total_spend_usd() == spend
    assert all(row.signals.rise_baseline == "field_median" for row in rerun.ranked)


def test_first_regular_run_after_a_backfill_uses_its_own_clock_and_cost(ctx):
    old = run_day('computational', TODAY, ctx.store, ctx.deps, backfill=True)
    assert old.run.model_cost_usd is None
    old.run.started -= timedelta(days=3)
    old.run.finished -= timedelta(days=3)
    ctx.store.put_day(old)
    spend = ctx.deps.budget.total_spend_usd()
    live = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert live.run.started > old.run.finished and live.run.finished >= live.run.started
    assert live.run.model_cost_usd == pytest.approx(ctx.deps.budget.total_spend_usd() - spend)


def test_zero_clusters_writes_empty_ranked_ok_status(ctx):
    ctx.deps.adapters[0].items = ctx.items[:1]
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert result.ranked == [] and result.run.status == 'ok'


def test_all_paper_sources_failed_writes_nothing_and_exits_nonzero(ctx, monkeypatch):
    from pipeline.collect import AllPaperSourcesFailed

    for adapter in ctx.deps.adapters:
        adapter.error = RuntimeError('offline')
    before = tree(ctx.root)
    with pytest.raises(AllPaperSourcesFailed):
        run_day('computational', TODAY, ctx.store, ctx.deps)
    assert tree(ctx.root) == before
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    result = CliRunner().invoke(app, ['run', '--domain', 'computational', '--date', str(TODAY),
                                    '--data-root', str(ctx.root)])
    assert result.exit_code == 1
    assert 'AllPaperSourcesFailed' in result.output
    assert tree(ctx.root) == before


def test_dry_run_leaves_data_untouched(ctx, capsys):
    before = tree(ctx.root)
    result = run_day('computational', TODAY, ctx.store, ctx.deps, dry_run=True)
    assert result.ranked and tree(ctx.root) == before
    output = json.loads(capsys.readouterr().out)
    assert output['estimated_usd'] > 0
    assert output['usage']['claude-haiku-5-5']['input_tokens'] == 300
    assert output['usage']['claude-opus-5-5']['output_tokens'] == 20
    assert Store(Path(output['staging_root']), 'computational').get_day(TODAY) == result


@pytest.mark.parametrize('count,attempted,expected', [
    pytest.param(3, 10, False, id='few_enrichment_fallbacks_do_not_degrade'),
    pytest.param(4, 100, False, id='fallbacks_above_floor_but_below_rate_do_not_degrade'),
    pytest.param(5, 10, True, id='many_enrichment_fallbacks_degrade'),
    pytest.param(4, 20, False, id='fallbacks_at_rate_do_not_degrade'),
])
def test_enrichment_fallback_threshold(count, attempted, expected):
    notes = [f'enrichment-fallback:{i}' for i in range(count)]
    sources = dict.fromkeys(('biorxiv', 'arxiv', 'pubmed', 'github', 'rss'), 'ok')
    assert is_degraded(notes, sources, over_ceiling=False,
                       window_item_ids={str(i) for i in range(attempted)}, cfg=load_scoring()) is expected


@pytest.mark.parametrize('topics,minimum,expected', [
    ([], 2, False),
    (['topic'], 2, False),
    (['topic', 'other'], 2, True),
    (['topic', 'topic'], 2, False),
    (['topic'], 1, True),
    (['topic', 'other'], 3, False),
])
def test_synthesis_fallback_threshold(topics, minimum, expected):
    cfg = load_scoring().model_copy(update={'degraded_synthesis_fallback_min': minimum})
    assert is_degraded([f'synthesis-fallback:{topic}' for topic in topics], {},
                       over_ceiling=False, window_item_ids=set(), cfg=cfg) is expected


def test_paper_source_failure_always_degrades():
    assert is_degraded([], {'pubmed': 'failed'},
                       over_ceiling=False, window_item_ids=set(), cfg=load_scoring())


@pytest.mark.parametrize('copies', [2, 5])
def test_duplicate_fallback_notes_count_once(copies):
    assert not is_degraded(['enrichment-fallback:x'] * copies, {},
                           over_ceiling=False, window_item_ids={'x'}, cfg=load_scoring())


def test_budget_over_ceiling_always_degrades():
    assert is_degraded([], {}, over_ceiling=True,
                       window_item_ids=set(), cfg=load_scoring())


@pytest.mark.parametrize('synthesis_fallback', [False, True])
def test_degraded_when_two_synthesis_fallbacks_present(ctx, monkeypatch, synthesis_fallback):
    ctx.items.extend(ctx.items[0].model_copy(update={
        'id': f'biorxiv:test-{i}', 'title': f'Protein binder experiment {i}',
        'url': f'https://example.org/{i}',
    }) for i in range(3, 8))
    monkeypatch.setattr(ctx.deps.embedder, 'embed', lambda texts: np.array([
        [1, 0, 0, 0, 0] if int(text.split('\n', 1)[0].split()[-1]) < 4 else [0, 1, 0, 0, 0]
        for text in texts
    ], dtype=np.float32))
    original = ctx.deps.llm.enrich
    monkeypatch.setattr(ctx.deps.llm, 'enrich', lambda item, *args:
                        None if item.id == ctx.items[0].id else original(item, *args))
    ctx.deps.llm.fallback = synthesis_fallback
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert result.run.status == ('degraded' if synthesis_fallback else 'ok')
    assert sum(note.startswith('enrichment-fallback:') for note in result.run.notes) == 1
    assert sum(note.startswith('synthesis-fallback:') for note in result.run.notes) == (2 if synthesis_fallback else 0)
    before = tree(ctx.root)
    run_day('computational', TODAY, ctx.store, ctx.deps)
    assert tree(ctx.root) == before


def test_degraded_threshold_counts_window_before_relevance_filter(ctx, monkeypatch):
    ctx.items.extend(ctx.items[0].model_copy(update={
        'id': f'biorxiv:test-{i}', 'title': f'Protein binder experiment {i}',
        'url': f'https://example.org/{i}',
    }) for i in range(3, 20))
    ctx.deps.llm.irrelevant_ids = {item.id for item in ctx.items[4:]}
    fallback_ids = {item.id for item in ctx.items[:4]}
    original = ctx.deps.llm.enrich
    monkeypatch.setattr(ctx.deps.llm, 'enrich', lambda item, *args:
                        None if item.id in fallback_ids else original(item, *args))
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert sum(note.startswith('enrichment-fallback:') for note in result.run.notes) == 4
    assert result.run.status == 'ok'


def test_backfill_runs_days_in_order_and_resumes_from_checkpoint(ctx, monkeypatch):
    import pipeline.run as runner

    real_run = runner.run_day
    calls = []
    end = TODAY + timedelta(days=2)

    def interrupted(domain, day, store, deps, **kwargs):
        calls.append(day)
        assert kwargs == {'backfill': True, 'skip_collect': True}
        if day == end:
            raise RuntimeError('interrupted')
        return real_run(domain, day, store, deps, **kwargs)

    monkeypatch.setattr(runner, 'run_day', interrupted)
    with pytest.raises(RuntimeError, match='interrupted'):
        run_backfill('computational', TODAY, end, ctx.store, ctx.deps, resume=False)
    assert calls == [TODAY, TODAY + timedelta(days=1), end]
    checkpoint = ctx.root / 'computational/.backfill_state.json'
    assert json.loads(checkpoint.read_text())['last_day'] == str(TODAY + timedelta(days=1))
    assert json.loads(checkpoint.read_text())['range'] == {'from': str(TODAY), 'to': str(end)}
    batches = len(ctx.deps.llm.batches)
    source_calls = [len(adapter.calls) for adapter in ctx.deps.adapters]
    calls.clear()

    def resumed(domain, day, store, deps, **kwargs):
        calls.append(day)
        return real_run(domain, day, store, deps, **kwargs)

    monkeypatch.setattr(runner, 'run_day', resumed)
    run_backfill('computational', TODAY, end, ctx.store, ctx.deps, resume=True)
    assert calls == [end]
    assert len(ctx.deps.llm.batches) == batches
    assert [len(adapter.calls) for adapter in ctx.deps.adapters] == source_calls
    assert ctx.store.get_day(end).run.backfilled
    assert ctx.store.get_day(end).run.synthesis_model == 'claude-haiku-5-5'


@pytest.fixture
def october_checkpoint(ctx):
    path = ctx.root / 'computational/.backfill_state.json'
    state = {
        'range': {'from': '2026-10-01', 'to': '2026-10-31'},
        'stage': 'days', 'last_day': '2026-10-31',
        'done_sources': [adapter.name for adapter in ctx.deps.adapters],
        'next_chunk': {adapter.name: '2026-11-01' for adapter in ctx.deps.adapters},
        'failed_chunks': [{'source': 'arxiv', 'start': '2026-10-01', 'end': '2026-10-31'}],
    }
    ctx.store._write(path, state)
    return path


def test_resume_ignores_checkpoint_from_other_range(ctx, october_checkpoint, caplog):
    start, end = date(2026, 9, 1), date(2026, 9, 30)
    run_backfill('computational', start, end, ctx.store, ctx.deps, resume=True)
    assert all(ctx.store.get_day(start + timedelta(days=i)) is not None for i in range(30))
    assert all(adapter.calls == [(start, end)] for adapter in ctx.deps.adapters)
    assert any(record.levelname == 'WARNING' and record.getMessage() == (
        'stage=backfill event=checkpoint_ignored reason=range_mismatch previous=2026-10-01..2026-10-31'
    ) for record in caplog.records)


def test_resume_ignores_legacy_checkpoint_without_range(ctx, october_checkpoint, caplog):
    state = json.loads(october_checkpoint.read_text())
    del state['range']
    ctx.store._write(october_checkpoint, state)
    start, end = date(2026, 9, 1), date(2026, 9, 30)
    run_backfill('computational', start, end, ctx.store, ctx.deps, resume=True)
    assert all(ctx.store.get_day(start + timedelta(days=i)) is not None for i in range(30))
    assert all(adapter.calls == [(start, end)] for adapter in ctx.deps.adapters)
    assert any(record.levelname == 'WARNING' and record.getMessage() == (
        'stage=backfill event=checkpoint_ignored reason=range_mismatch previous=unknown..unknown'
    ) for record in caplog.records)


def test_completed_backfill_removes_checkpoint(ctx, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    assert ctx.store.get_day(TODAY) is not None
    assert not (ctx.root / 'computational/.backfill_state.json').exists()
    assert f'stage=backfill event=complete range={TODAY}..{TODAY}' in caplog.text


def test_backfill_without_resume_starts_fresh(ctx, october_checkpoint, monkeypatch):
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    result = CliRunner().invoke(app, ['backfill', '--domain', 'computational',
                                    '--from', '2026-10-01', '--to', '2026-10-31',
                                    '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    start, end = date(2026, 10, 1), date(2026, 10, 31)
    assert all(ctx.store.get_day(start + timedelta(days=i)) is not None for i in range(31))
    assert all(adapter.calls == [(start, end - timedelta(days=1)), (end, end)]
               for adapter in ctx.deps.adapters)
    assert not october_checkpoint.exists()


def test_unexpected_failure_rolls_back_items_and_budget(ctx, monkeypatch):
    before = tree(ctx.root)

    def fail(*args, **kwargs):
        raise RuntimeError('after enrichment')

    monkeypatch.setattr('pipeline.run.synthesize_top', fail)
    with pytest.raises(RuntimeError, match='after enrichment'):
        run_day('computational', TODAY, ctx.store, ctx.deps)
    assert tree(ctx.root) == before
    assert not list(ctx.root.parent.glob('.pipeline-stage-*'))


def test_commit_failure_restores_replaced_files(ctx, monkeypatch):
    import os

    before = tree(ctx.root)
    original_replace = os.replace
    committed = []

    def interrupted(source, target):
        if Path(target).is_relative_to(ctx.root):
            committed.append(Path(target))
            if Path(target).name == 'protein-design-binders-a1b2.json':
                raise OSError('commit interrupted')
        return original_replace(source, target)

    monkeypatch.setattr('pipeline.run.os.replace', interrupted)
    with pytest.raises(OSError, match='commit interrupted'):
        run_day('computational', TODAY, ctx.store, ctx.deps)
    assert len(committed) >= 4
    assert tree(ctx.root) == before


def test_cli_resynthesize_honors_model(ctx, monkeypatch):
    run_day('computational', TODAY, ctx.store, ctx.deps, backfill=True)
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    result = CliRunner().invoke(app, ['resynthesize', '--domain', 'computational',
                                    '--from', str(TODAY), '--to', str(TODAY),
                                    '--model', 'claude-opus-5-5', '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    day = ctx.store.get_day(TODAY)
    assert day.run.synthesis_model == ctx.deps.llm.calls[-1] == 'claude-opus-5-5'
    assert ctx.store.get_topic(day.ranked[0].slug).synthesis_model == 'claude-opus-5-5'


def test_cli_resynthesize_uses_threshold_rule(ctx, monkeypatch):
    day = run_day('computational', TODAY, ctx.store, ctx.deps, backfill=True)
    day.run.status = 'degraded'
    day.run.notes = [f'enrichment-fallback:{item.id}' for item in ctx.items[:2]]
    day.run.notes += [f'enrichment-fallback:outside-{i}' for i in range(60)]
    ctx.store.put_day(day)
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    result = CliRunner().invoke(app, ['resynthesize', '--domain', 'computational',
                                    '--from', str(TODAY), '--to', str(TODAY),
                                    '--model', 'claude-opus-5-5', '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    refreshed = ctx.store.get_day(TODAY)
    assert refreshed.run.status == 'ok'
    assert refreshed.run.notes == sorted(day.run.notes)


def test_cli_redacts_secret_exception_messages(ctx, monkeypatch):
    secret = 'test-key-never-log-this'
    monkeypatch.setenv('ANTHROPIC_API_KEY', secret)

    def fail(*args):
        raise RuntimeError(f'bad key: {secret}')

    monkeypatch.setattr('pipeline.__main__.build_deps', fail)
    result = CliRunner().invoke(app, ['run', '--data-root', str(ctx.root)])
    assert result.exit_code == 1
    assert 'RuntimeError: bad key: [redacted]' in result.output
    assert secret not in result.output


def test_partial_paper_failure_marks_day_degraded(ctx):
    ctx.deps.adapters[1].error = RuntimeError('offline')
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert result.run.status == 'degraded'
    assert result.run.source_status['arxiv'] == 'failed'


def test_backfill_chunks_dates_and_preserves_publication_day(ctx, monkeypatch):
    import pipeline.run as runner

    start = TODAY - timedelta(days=61)
    end = TODAY
    ctx.items[0].published_at = ctx.items[0].first_seen = start
    ctx.items[1].published_at = ctx.items[1].first_seen = start + timedelta(days=30)
    calls = []
    def record_day(domain, day, *args, **kwargs):
        calls.append(day)
        return SimpleNamespace(ranked=[])

    monkeypatch.setattr(runner, 'run_day', record_day)
    run_backfill('computational', start, end, ctx.store, ctx.deps, resume=False)
    assert ctx.deps.adapters[0].calls == [
        (start, start + timedelta(days=29)),
        (start + timedelta(days=30), start + timedelta(days=59)),
        (start + timedelta(days=60), end),
    ]
    assert calls == [start + timedelta(days=i) for i in range(62)]
    for item in ctx.items:
        assert ctx.store.get_item(item.id).first_seen == item.published_at
    assert ctx.deps.llm.batches
    assert all(len(batch) <= 2000 for batch in ctx.deps.llm.batches)


@pytest.mark.parametrize('setting', [{}, {'history_seeding': False}])
def test_backfill_skips_disabled_github_history(ctx, monkeypatch, caplog, setting):
    from pipeline.sources.github import GithubAdapter

    caplog.set_level('INFO', logger='pipeline.run')
    github = GithubAdapter({'github': {'watchlist': ['org/watchlist'], **setting}})
    github.fetch = lambda *args: []
    ctx.deps.adapters.append(github)
    before = ctx.store.star_counts()
    monkeypatch.setattr('pipeline.run.seed_star_history',
                        lambda *args: pytest.fail('disabled history seeding must not run'))
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    messages = [record.getMessage() for record in caplog.records if 'stage=github' in record.getMessage()]
    assert messages == ['stage=github_history event=skipped reason=disabled_in_config']
    assert ctx.store.star_counts() == before
    assert ctx.store.get_day(TODAY).run.status == 'ok'


def test_backfill_seeds_long_github_history_and_daily_run_prunes_it(ctx, monkeypatch, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    import pipeline.run as runner
    from pipeline.sources.github import GithubAdapter

    github = GithubAdapter({'github': {'watchlist': ['org/watchlist'], 'history_seeding': True}},
                           star_gain_threshold=100)
    github.fetch = lambda *args: []
    github.repo_cache = {'repos': {'org/topic': {'full_name': 'org/topic', 'stargazers_count': 30}}}
    ctx.deps.adapters.append(github)
    history = [(TODAY - timedelta(days=300), 1), (TODAY - timedelta(days=7), 20), (TODAY, 30)]
    fetched = []

    def star_history(repo, client):
        fetched.append(repo)
        return history

    monkeypatch.setattr('pipeline.sources.github.fetch_star_history', star_history)
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    assert fetched == ['org/watchlist', 'org/topic']
    assert any('stage=github_star_history event=end elapsed=' in record.getMessage()
               and 'repos=2' in record.getMessage() for record in caplog.records)
    assert ctx.store.star_counts() == dict.fromkeys(fetched, history)
    github.observations = dict.fromkeys(fetched, 31)
    run_day('computational', TODAY + timedelta(days=1), ctx.store, ctx.deps)
    assert ctx.store.star_counts() == dict.fromkeys(fetched, history[1:] + [(TODAY + timedelta(days=1), 31)])


@pytest.mark.parametrize('statuses', [(401, 401, 401), (403, 403, 403), (404, 404, 404), (401, 403, 404)])
def test_backfill_stops_unavailable_github_history(ctx, caplog, statuses):
    from pipeline.sources.github import GithubAdapter

    repos = [f'org/repo-{i}' for i in range(4)]
    github = GithubAdapter({'github': {'watchlist': repos, 'history_seeding': True}})
    github.fetch = lambda *args: []
    ctx.deps.adapters.append(github)
    paths = []
    failures = iter(statuses)

    def respond(request):
        paths.append(request.url.path)
        if request.url.path.endswith('/stargazers'):
            return httpx.Response(next(failures), headers={'X-RateLimit-Remaining': '4863'})
        return httpx.Response(200, json={'stargazers_count': 10})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        ctx.deps.client = client
        run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
        assert client.event_hooks['response'] == []
    assert paths == [path for repo in repos[:3]
                     for path in (f'/repos/{repo}', f'/repos/{repo}/stargazers')]
    warnings = [record.getMessage() for record in caplog.records if record.levelname == 'WARNING']
    assert warnings == [f'stage=github_history event=stopped reason=endpoint_unavailable status={statuses[-1]}']
    assert ctx.store.get_day(TODAY).run.status == 'ok'


def test_stage_logs_have_timings_and_counts_without_item_content(ctx, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    run_day('computational', TODAY, ctx.store, ctx.deps)
    messages = [record.getMessage() for record in caplog.records if record.name == 'pipeline.run']
    for stage in ('collect', 'dedupe', 'enrich', 'embed', 'cluster', 'continuity',
                  'score_rank', 'synthesize', 'write', 'commit'):
        for event in ('start', 'end'):
            assert any(f'stage={stage} event={event} elapsed=' in message for message in messages)
    assert any('source=biorxiv items=3' in message for message in messages)
    assert any('new=3 llm_fallbacks=0' in message for message in messages)
    assert any('model=claude-opus-5-5' in message for message in messages)
    assert all(item.abstract not in caplog.text and item.url not in caplog.text for item in ctx.items)


def test_daily_embeds_new_and_existing_missing_embeddings_in_one_call(ctx):
    from unittest.mock import Mock

    existing = ctx.items[0].model_copy(update={'id': 'biorxiv:existing', 'summary': 'Already summarized',
                                            'primary_category': 'structural'})
    ctx.store.put_item(existing)
    ctx.deps.embedder.embed = Mock(wraps=ctx.deps.embedder.embed)
    run_day('computational', TODAY, ctx.store, ctx.deps)
    ctx.deps.embedder.embed.assert_called_once()
    assert len(ctx.deps.embedder.embed.call_args.args[0]) == 4
    assert ctx.store.get_embeddings([existing.id]).shape == (1, 5)


def test_daily_embedding_failure_leaves_no_enrichment_committed(ctx):
    from unittest.mock import Mock

    before = tree(ctx.root)
    ctx.deps.embedder.embed = Mock(side_effect=RuntimeError('embedding failed'))
    with pytest.raises(RuntimeError, match='embedding failed'):
        run_day('computational', TODAY, ctx.store, ctx.deps)
    assert tree(ctx.root) == before


def test_cli_configures_safe_stdout_logging(monkeypatch):
    import logging
    from unittest.mock import Mock
    from pipeline.__main__ import configure_logging

    configure = Mock()
    monkeypatch.setattr(logging, 'basicConfig', configure)
    configure_logging()
    assert configure.call_args.kwargs['level'] == logging.INFO
    assert configure.call_args.kwargs['format'] == '%(asctime)s %(levelname)s %(name)s: %(message)s'
    for name in ('httpx', 'httpcore', 'httpx2', 'httpcore2'):
        assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING


def test_enrich_stage_logs_fallback_reason_counts(ctx, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    reasons = ['refusal:bio', 'api_error:401', 'refusal:bio']
    ctx.deps.llm.fallback_reasons = {item.id: reason for item, reason in zip(ctx.items, reasons)}
    ctx.deps.llm.enrich = lambda *args: None
    run_day('computational', TODAY, ctx.store, ctx.deps)
    message = next(record.getMessage() for record in caplog.records
                   if 'stage=enrich event=end' in record.getMessage())
    assert "llm_fallbacks=3 fallback_reasons={'refusal:bio': 2, 'api_error:401': 1}" in message
    assert all(item.abstract not in caplog.text for item in ctx.items)


def test_backfill_chunk_failure_is_logged_and_skipped(ctx, caplog, capsys):
    caplog.set_level('INFO', logger='pipeline.run')
    adapter = ctx.deps.adapters[0]
    adapter.config = {'biorxiv': {'backfill_chunk_days': 1}}
    for index, item in enumerate(ctx.items):
        item.published_at = TODAY + timedelta(days=index)
    fetch = adapter.fetch
    failed_day = TODAY + timedelta(days=1)

    def flaky(start, end, client):
        if start == failed_day:
            raise RuntimeError('https://example.org/?secret=must-not-log')
        return fetch(start, end, client)

    adapter.fetch = flaky
    run_backfill('computational', TODAY, TODAY + timedelta(days=2), ctx.store, ctx.deps, resume=False)
    assert ctx.store.get_item(ctx.items[0].id).summary
    assert ctx.store.get_item(ctx.items[1].id) is None
    assert ctx.store.get_item(ctx.items[2].id).summary
    state = json.loads((ctx.root / 'computational/.backfill_state.json').read_text())
    assert state['failed_chunks'] == [{'source': 'biorxiv', 'start': str(failed_day), 'end': str(failed_day)}]
    assert state['stage'] == 'days' and state['last_day'] == str(TODAY + timedelta(days=2))
    assert caplog.text.count('stage=map event=start') == 1
    assert ctx.store.get_map().points
    assert ctx.store.get_day(failed_day).run.source_status['biorxiv'] == 'failed'
    assert ctx.store.get_day(failed_day).run.status == 'degraded'
    assert (f'stage=collect event=chunk_failed source=biorxiv chunk={failed_day}..{failed_day} '
            'error=RuntimeError') in caplog.text
    assert 'secret' not in caplog.text
    summary = 'backfill_summary collected=2 failed_chunks=1'
    assert summary in capsys.readouterr().out
    assert any(record.levelname == 'WARNING' and record.getMessage() == summary for record in caplog.records)


def test_backfill_resume_retries_failed_chunks_first(ctx):
    adapter = ctx.deps.adapters[0]
    adapter.config = {'biorxiv': {'backfill_chunk_days': 1}}
    ctx.items[1].published_at = TODAY + timedelta(days=1)
    fetch = adapter.fetch
    interrupted = True
    calls = []

    def flaky(start, end, client):
        calls.append(('biorxiv', start))
        if interrupted:
            if start == TODAY:
                raise RuntimeError('temporary')
            if start == TODAY + timedelta(days=2):
                raise KeyboardInterrupt()
        return fetch(start, end, client)

    adapter.fetch = flaky
    with pytest.raises(KeyboardInterrupt):
        run_backfill('computational', TODAY, TODAY + timedelta(days=2), ctx.store, ctx.deps, resume=False)
    state = json.loads((ctx.root / 'computational/.backfill_state.json').read_text())
    assert state['next_chunk']['biorxiv'] == str(TODAY + timedelta(days=2))
    assert len(state['failed_chunks']) == 1
    interrupted = False
    calls.clear()
    run_backfill('computational', TODAY, TODAY + timedelta(days=2), ctx.store, ctx.deps, resume=True)
    assert calls == [('biorxiv', TODAY), ('biorxiv', TODAY + timedelta(days=2))]
    assert all(ctx.store.get_item(item.id).summary for item in ctx.items)
    assert not (ctx.root / 'computational/.backfill_state.json').exists()


def test_backfill_resume_after_days_enriches_recovered_items_and_updates_days(ctx):
    ctx.deps.adapters[0].error = RuntimeError('offline')
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    assert ctx.store.get_day(TODAY).run.source_status['biorxiv'] == 'failed'
    other_calls = [len(adapter.calls) for adapter in ctx.deps.adapters[1:]]
    ctx.deps.adapters[0].error = None
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=True)
    assert [len(adapter.calls) for adapter in ctx.deps.adapters[1:]] == other_calls
    assert all(ctx.store.get_item(item.id).summary for item in ctx.items)
    assert ctx.store.get_day(TODAY).run.source_status['biorxiv'] == 'ok'
    assert ctx.store.get_day(TODAY).ranked


def test_backfill_all_paper_chunks_failed_raises(ctx):
    from pipeline.collect import AllPaperSourcesFailed

    for adapter in ctx.deps.adapters:
        adapter.config = {adapter.name: {'backfill_chunk_days': 1}}
        adapter.error = RuntimeError('offline')
    with pytest.raises(AllPaperSourcesFailed):
        run_backfill('computational', TODAY, TODAY + timedelta(days=1), ctx.store, ctx.deps, resume=False)
    assert ctx.store.get_day(TODAY) is None
    assert not ctx.deps.llm.batches
    state = json.loads((ctx.root / 'computational/.backfill_state.json').read_text())
    assert len(state['failed_chunks']) == 6
    assert state['stage'] == 'collect'
    assert all(len(adapter.calls) == 2 for adapter in ctx.deps.adapters)
    ctx.deps.adapters[1].error = None
    run_backfill('computational', TODAY, TODAY + timedelta(days=1), ctx.store, ctx.deps, resume=True)
    assert ctx.store.get_day(TODAY)
    state = json.loads((ctx.root / 'computational/.backfill_state.json').read_text())
    assert len(state['failed_chunks']) == 4


def test_backfill_per_source_chunk_sizes_and_github_whole_range(ctx, monkeypatch):
    ctx.deps.adapters[1].config = {'arxiv': {'backfill_chunk_days': 2}}
    github = FakeAdapter('github')
    ctx.deps.adapters.append(github)
    monkeypatch.setattr('pipeline.run.run_day', lambda *args, **kwargs: SimpleNamespace(ranked=[]))
    end = TODAY + timedelta(days=30)
    run_backfill('computational', TODAY, end, ctx.store, ctx.deps, resume=False)
    assert len(ctx.deps.adapters[0].calls) == 2
    assert len(ctx.deps.adapters[1].calls) == 16
    assert ctx.deps.adapters[1].calls[0] == (TODAY, TODAY + timedelta(days=1))
    assert ctx.deps.adapters[1].calls[-1] == (end, end)
    assert github.calls == [(TODAY, end)]


def test_backfill_stage_logs_and_fallback_reasons(ctx, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    ctx.deps.llm.enrich_batch = lambda *args: {}
    ctx.deps.llm.fallback_reasons = {ctx.items[0].id: 'refusal:bio',
                                     ctx.items[1].id: 'refusal:bio', ctx.items[2].id: 'api_error:401'}
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    messages = [record.getMessage() for record in caplog.records if record.name == 'pipeline.run']
    for stage in ('collect', 'enrich_batch', 'day'):
        for event in ('start', 'end'):
            assert any(f'stage={stage} event={event} elapsed=' in message for message in messages)
    batch = next(message for message in messages if 'stage=enrich_batch event=end' in message)
    assert 'items=3 chunk=1 waited=' in batch
    assert "fallback_reasons={'refusal:bio': 2, 'api_error:401': 1} llm_fallbacks=3" in batch
    assert any(f'day={TODAY} topics=' in message and 'ranked=' in message for message in messages)
    assert all(item.abstract not in caplog.text and item.url not in caplog.text for item in ctx.items)


@pytest.mark.parametrize('status', [None, 404])
def test_github_history_failure_does_not_degrade_day(ctx, monkeypatch, caplog, status):
    from pipeline.sources.github import GithubAdapter

    caplog.set_level('DEBUG', logger='pipeline.sources.github')
    github = GithubAdapter({'github': {'watchlist': ['org/bad', 'org/good'], 'history_seeding': True}})
    code = ctx.items[0].model_copy(update={
        'id': 'github:org/good', 'source': 'github', 'type': 'code', 'title': 'org/good',
    })
    github.fetch = lambda *args: [code]
    ctx.deps.adapters.append(github)
    fetched = []

    def history(repo, client):
        fetched.append(repo)
        if repo == 'org/bad':
            if status is not None:
                httpx.Response(status, request=httpx.Request(
                    'GET', 'https://example.org/?secret=must-not-log')).raise_for_status()
            raise RuntimeError('https://example.org/?secret=must-not-log')
        return [(TODAY, 10)]

    monkeypatch.setattr('pipeline.sources.github.fetch_star_history', history)
    run_backfill('computational', TODAY, TODAY + timedelta(days=1), ctx.store, ctx.deps, resume=False)
    assert fetched == ['org/bad', 'org/good']
    assert not (ctx.root / 'computational/.backfill_state.json').exists()
    for day in [TODAY, TODAY + timedelta(days=1)]:
        assert ctx.store.get_day(day).run.source_status['github'] == 'ok'
        assert ctx.store.get_day(day).run.status == 'ok'
    assert ctx.store.get_item(code.id) is not None
    assert ctx.store.star_counts()['org/good'] == [(TODAY, 10)]
    assert f"repo=org/bad status={status or 'unknown'}" in caplog.text
    assert 'secret' not in caplog.text


def test_resynthesize_updates_topic_and_day(ctx, monkeypatch):
    days = [TODAY, TODAY + timedelta(days=1)]
    for day in days:
        run_day('computational', day, ctx.store, ctx.deps, backfill=True)
    for topic in ctx.store.all_topics():
        topic.related = ['missing-topic']
        ctx.store.put_topic(topic)
    outputs = []

    def synthesize(self, topic, items, signals, previous, model, *, on_repeated_429=None):
        assert model == 'claude-haiku-5-5'
        result = Synthesis(label=f'Grounded Biology {len(outputs)}',
                           headline=f'New scientific finding {len(outputs)}',
                           summary=f'New evidence {len(outputs)}',
                           synthesis=f'Common scientific thread {len(outputs)}')
        outputs.append((topic.slug, result))
        return result

    monkeypatch.setattr(FakeLLM, 'synthesize', synthesize)
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    result = CliRunner().invoke(app, ['resynthesize', '--domain', 'computational',
                                    '--from', str(days[0]), '--to', str(days[-1]),
                                    '--model', 'claude-haiku-5-5', '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    rows = [row for day in days for row in ctx.store.get_day(day).ranked]
    assert len(outputs) == len(rows) > 1
    outputs_by_slug = {}
    for slug, output in outputs:
        outputs_by_slug.setdefault(slug, []).append(output)
    for row in rows:
        output = outputs_by_slug[row.slug].pop(0)
        assert (row.headline, row.summary) == (output.headline, output.summary)
    for slug, output in dict(outputs).items():
        topic = ctx.store.get_topic(slug)
        assert (topic.label, topic.headline, topic.summary, topic.synthesis) == (
            output.label, output.headline, output.summary, output.synthesis)
        assert topic.synthesized_on == days[-1]
    for topic in ctx.store.all_topics():
        assert len(topic.related) == 3
        assert all(ctx.store.get_topic(slug) is not None for slug in topic.related)


def test_github_history_seeding_caps_discovery_and_keeps_watchlist(ctx, monkeypatch):
    from pipeline.sources.github import GithubAdapter

    github = GithubAdapter({'github': {'watchlist': ['org/watch', 'org/104'], 'history_seeding': True}})
    github.fetch = lambda *args: []
    github.repo_cache = {'repos': {f'org/{i}': {'full_name': f'org/{i}', 'stargazers_count': i}
                                  for i in range(105)}}
    ctx.deps.adapters.append(github)
    seeded = []
    monkeypatch.setattr('pipeline.sources.github.fetch_star_history', lambda repo, client: seeded.append(repo))
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    assert seeded == ['org/watch', 'org/104'] + [f'org/{i}' for i in range(103, 3, -1)]


@pytest.mark.parametrize('source,backfill,expected', [
    ('github', False, 'ok'), ('github', True, 'ok'), ('rss', False, 'ok'),
    ('rss', True, 'ok'),
])
def test_nonpaper_collection_failure_does_not_degrade_day(ctx, source, backfill, expected):
    ctx.deps.adapters.append(FakeAdapter(source, error=RuntimeError('offline')))
    result = run_day('computational', TODAY, ctx.store, ctx.deps, backfill=backfill)
    assert result.run.source_status[source] == 'failed'
    assert result.run.status == expected


@pytest.mark.parametrize('window_size', [20, 40, 1400])
def test_backfill_day_counts_only_window_fallbacks(ctx, monkeypatch, window_size):
    window = [ctx.items[0].model_copy(update={
        'id': f'biorxiv:window-{i}', 'relevant': False,
    }) for i in range(window_size)]
    notes = [f'enrichment-fallback:{item.id}' for item in window[:5]]
    notes += [f'enrichment-fallback:biorxiv:outside-{i}' for i in range(55)]
    ctx.store._write(ctx.root / 'computational/.backfill_state.json', {
        'done_sources': ['biorxiv', 'arxiv', 'pubmed'], 'failed_chunks': [], 'notes': notes,
    })
    monkeypatch.setattr(Store, 'items_between', lambda self, start, end, **kwargs: window)
    result = run_day('computational', TODAY, ctx.store, ctx.deps, backfill=True, skip_collect=True)
    assert result.run.status == ('degraded' if window_size == 20 else 'ok')


@pytest.mark.parametrize('source', ['rss', 'github'])
def test_rss_failure_does_not_degrade(source):
    assert not is_degraded([], {source: 'failed'}, over_ceiling=False,
                           window_item_ids=set(), cfg=load_scoring())


@pytest.mark.parametrize('source', ['biorxiv', 'arxiv', 'pubmed'])
def test_paper_source_failure_degrades(source):
    assert is_degraded([], {source: 'failed'}, over_ceiling=False,
                       window_item_ids=set(), cfg=load_scoring())


def test_backfilled_day_source_status_reflects_chunks(ctx):
    ctx.deps.adapters += [FakeAdapter('rss'), FakeAdapter('github')]
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    assert ctx.store.get_day(TODAY).run.source_status == dict.fromkeys(
        ['biorxiv', 'arxiv', 'pubmed', 'rss', 'github'], 'ok')


def test_backfilled_day_failures_are_limited_to_affected_windows(ctx):
    ctx.store._write(ctx.root / 'computational/.backfill_state.json', {
        'done_sources': ['biorxiv', 'arxiv', 'rss'],
        'failed_chunks': [{'source': 'arxiv', 'start': str(TODAY), 'end': str(TODAY)}],
    })
    for offset in [0, 6, 7]:
        result = run_day('computational', TODAY + timedelta(days=offset), ctx.store, ctx.deps,
                         backfill=True, skip_collect=True)
        assert result.run.source_status == {
            'biorxiv': 'ok', 'arxiv': 'failed' if offset <= 6 else 'ok',
            'rss': 'ok', 'pubmed': 'skipped', 'github': 'skipped',
        }


def test_restatus_rewrites_only_status(ctx):
    for offset in [0, 1]:
        day = run_day('computational', TODAY + timedelta(days=offset), ctx.store, ctx.deps, backfill=True)
        day.run.status = 'degraded'
        day.run.source_status['rss'] = 'failed'
        day.run.notes = [f'enrichment-fallback:outside-{i}' for i in range(60)]
        day.run.notes.append('synthesis-fallback:topic')
        if offset:
            day.run.notes.append('synthesis-fallback:other')
        ctx.store.put_day(day)
    before = tree(ctx.root)
    result = CliRunner().invoke(app, ['restatus', '--domain', 'computational',
                                    '--from', str(TODAY), '--to', str(TODAY + timedelta(days=2)),
                                    '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == 'restatus days=2 degraded=1 ok=1'
    path = f'computational/days/{TODAY}.json'
    before[path] = before[path].replace(b'"status": "degraded"', b'"status": "ok"')
    assert tree(ctx.root) == before


def test_restatus_preserves_budget_degradation(ctx):
    day = run_day('computational', TODAY, ctx.store, ctx.deps, backfill=True)
    day.run.status = 'degraded'
    ctx.store.put_day(day)
    ctx.store._write(ctx.deps.budget.path, {day.run.finished.strftime('%Y-%m'): 56})
    before = tree(ctx.root)
    result = CliRunner().invoke(app, ['restatus', '--from', str(TODAY), '--to', str(TODAY),
                                    '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == 'restatus days=1 degraded=1 ok=0'
    assert tree(ctx.root) == before


def test_restatus_rejects_reversed_range(ctx):
    before = tree(ctx.root)
    result = CliRunner().invoke(app, ['restatus', '--from', str(TODAY),
                                    '--to', str(TODAY - timedelta(days=1)),
                                    '--data-root', str(ctx.root)])
    assert result.exit_code != 0
    assert tree(ctx.root) == before


@pytest.mark.parametrize('backfill', [False, True])
def test_collect_stage_logs_dropped_revisions(ctx, caplog, backfill):
    caplog.set_level('INFO', logger='pipeline.run')
    ctx.deps.adapters[0].dropped_revisions = 3
    if backfill:
        run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    else:
        run_day('computational', TODAY, ctx.store, ctx.deps)
    assert any('stage=collect event=end' in record.getMessage()
               and 'source=biorxiv' in record.getMessage()
               and 'dropped_revisions=3' in record.getMessage() for record in caplog.records)


def test_irrelevant_items_are_excluded_from_clustering_and_signals(ctx):
    ctx.items.append(ctx.items[0].model_copy(update={
        'id': 'biorxiv:test-3', 'title': 'Protein binder experiment 3',
        'url': 'https://example.org/3', 'abstract': 'Binder experiment 3.',
    }))
    item = ctx.items[0]
    ctx.deps.llm.irrelevant_ids = {item.id}
    run_day('computational', TODAY, ctx.store, ctx.deps)
    topics = ctx.store.all_topics()
    assert all(item.id not in entry.item_ids for topic in topics for entry in topic.history)
    with pytest.raises(KeyError):
        ctx.store.get_embeddings([item.id])
    raw = json.loads(item_path(ctx.root, 'computational', item).read_text())
    assert raw['relevant'] is False
    entries = [entry for topic in topics for entry in topic.history if entry.date == TODAY]
    assert sum(entry.count_7d for entry in entries) == 3
    assert sum(entry.signals.preprint for entry in entries) == 3


def test_enrich_stage_logs_irrelevant_count(ctx, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    ctx.deps.llm.irrelevant_ids = {ctx.items[0].id}
    run_day('computational', TODAY, ctx.store, ctx.deps)
    message = next(record.getMessage() for record in caplog.records
                   if 'stage=enrich event=end' in record.getMessage())
    assert 'irrelevant=1' in message


def test_backfill_enrich_batch_sets_relevance_and_logs_count(ctx, caplog):
    caplog.set_level('INFO', logger='pipeline.run')
    item = ctx.items[0]
    ctx.deps.llm.irrelevant_ids = {item.id}
    run_backfill('computational', TODAY, TODAY, ctx.store, ctx.deps, resume=False)
    assert ctx.store.get_item(item.id).relevant is False
    message = next(record.getMessage() for record in caplog.records
                   if 'stage=enrich_batch event=end' in record.getMessage())
    assert 'irrelevant=1' in message


def prepare_reprocess(ctx, monkeypatch):
    # Fixture topics supply distinct, compatible vectors without any model download.
    vectors = {id: topic.centroid for topic in ctx.store.all_topics()
               for entry in topic.history for id in entry.item_ids}
    for item in ctx.store.items_between(date.min, date.max):
        ctx.store.put_embedding(item.id, np.array(vectors[item.id]))
    monkeypatch.setattr(ctx.deps.embedder, 'embed', lambda _: pytest.fail('existing embeddings must be reused'))
    return date(2026, 10, 1), date(2026, 10, 31)


def test_reprocess_resets_range_and_reranks(ctx, monkeypatch, capsys, caplog):
    import pipeline.run as runner
    from pipeline.jsonio import day_path

    start, end = prepare_reprocess(ctx, monkeypatch)
    root = ctx.root / 'computational'
    embeddings = tree(root / 'embeddings')
    originals = {item.id: item for item in ctx.store.items_between(date.min, date.max)}
    day_before = day_path(ctx.root, ctx.store.domain, end).read_bytes()
    outside_day = day_path(ctx.root, ctx.store.domain, end + timedelta(days=1))
    outside_bytes = outside_day.read_bytes()
    topics = ctx.store.all_topics()
    outside_history = {topic.slug: [entry for entry in topic.history if entry.date > end] for topic in topics}
    deleted = topics[0].model_copy(deep=True, update={'slug': 'obsolete-topic'})
    deleted.history = [entry for entry in deleted.history if start <= entry.date <= end]
    ctx.store.put_topic(deleted)
    checkpoint = root / '.backfill_state.json'
    checkpoint.write_text('{}')
    reset = runner.reset_derived
    resets = []

    def check_reset(store, first, last):
        counts = reset(store, first, last)
        resets.append(counts)
        assert store.get_topic(deleted.slug) is None
        assert store.get_day(end) is None and store.get_day(end + timedelta(days=1)) is not None
        assert all(not first <= entry.date <= last for topic in store.all_topics() for entry in topic.history)
        return counts

    monkeypatch.setattr(runner, 'reset_derived', check_reset)
    with caplog.at_level('INFO'):
        run_reprocess('computational', start, end, ctx.store, ctx.deps)
    assert len(resets) == 1 and resets[0]['topics_deleted'] == 1
    assert caplog.text.count('stage=map event=start') == 1
    assert ctx.store.get_map().points
    assert day_path(ctx.root, ctx.store.domain, end).read_bytes() != day_before
    assert ctx.store.get_day(end).ranked
    assert outside_day.read_bytes() == outside_bytes
    assert len(list((root / 'days').glob('2026-10-*.json'))) == 31
    assert tree(root / 'embeddings') == embeddings
    assert not checkpoint.exists() and not (root / '.reprocess_state.json').exists()
    assert 'stage=attention' not in caplog.text
    assert ctx.deps.llm.batches == [] and all(adapter.calls == [] for adapter in ctx.deps.adapters)
    out_of_scope = 0
    for item in ctx.store.items_between(date.min, date.max):
        expected = originals.pop(item.id).model_copy(deep=True)
        if item.source == 'pubmed':
            expected.relevant = False
            expected.metadata['relevance_reason'] = 'venue'
            out_of_scope += 1
        assert item == expected
    assert not originals and out_of_scope > 0
    for slug, history in outside_history.items():
        assert [entry for entry in ctx.store.get_topic(slug).history if entry.date > end] == history
    assert f'reprocess_summary days=31 reenriched=0 out_of_scope={out_of_scope}' in capsys.readouterr().out
    for stage in ('pubmed_scope', 'reset', 'day', 'cluster', 'score_rank', 'synthesize'):
        assert f'stage={stage} event=end' in caplog.text


@pytest.mark.parametrize('start,end', [
    (date(2026, 10, 2), date(2026, 10, 31)),
    (date(2026, 10, 1), date(2026, 10, 30)),
    (date(2026, 11, 1), date(2026, 10, 31)),
])
def test_reprocess_rejects_partial_months(ctx, start, end):
    before = tree(ctx.root)
    with pytest.raises(ValueError):
        run_reprocess('computational', start, end, ctx.store, ctx.deps)
    assert tree(ctx.root) == before


def test_reprocess_reenriches_all_items_preserves_scope_and_resumes_days(ctx, monkeypatch, capsys):
    import pipeline.run as runner

    start, end = prepare_reprocess(ctx, monkeypatch)
    root = ctx.root / 'computational'
    embeddings = tree(root / 'embeddings')
    items = ctx.store.items_between(start, end)
    fallback = next(item for item in items if item.source == 'biorxiv')
    routine = next(item for item in items if item.id != fallback.id and item.source == 'biorxiv')
    ctx.deps.llm.irrelevant_ids.add(routine.id)
    old_day = ctx.store.get_day(end)
    old_day.run.source_status['pubmed'] = 'failed'
    old_day.run.notes = [f'enrichment-fallback:{routine.id}', 'enrichment-fallback:biorxiv:outside-range']
    ctx.store.put_day(old_day)
    batches = ctx.deps.llm.enrich_batch
    models = []

    def enrich(items, taxonomy, hints, model):
        models.append(model)
        results = batches(items, taxonomy, hints)
        results[fallback.id] = None
        return results

    monkeypatch.setattr(ctx.deps.llm, 'enrich_batch', enrich)
    real_run = runner.run_day
    days = []

    def interrupted(domain, day, store, deps, **kwargs):
        days.append(day)
        if day == start + timedelta(days=1):
            raise RuntimeError('interrupted')
        return real_run(domain, day, store, deps, **kwargs)

    monkeypatch.setattr(runner, 'run_day', interrupted)
    with pytest.raises(RuntimeError, match='interrupted'):
        run_reprocess('computational', start, end, ctx.store, ctx.deps, reenrich=True, model='custom-model')
    state = json.loads((root / '.reprocess_state.json').read_text())
    assert state['command'] == 'reprocess' and state['last_day'] == str(start)
    assert state['reenriched'] == len(items)
    assert models == ['custom-model']
    assert set(ctx.deps.llm.batches[0]) == {item.id for item in items}
    assert all(item.summary is not None for item in items)
    assert ctx.store.get_item(fallback.id).relevant
    assert not ctx.store.get_item(routine.id).relevant
    assert all(not item.relevant and item.metadata['relevance_reason'] == 'venue'
               for item in ctx.store.items_between(start, end) if item.source == 'pubmed')
    before = tree(ctx.root)
    with pytest.raises(ValueError, match='different range or options'):
        run_reprocess('computational', start, end, ctx.store, ctx.deps)
    assert tree(ctx.root) == before
    monkeypatch.setattr(runner, 'run_day', real_run)
    monkeypatch.setattr(runner, 'reset_derived', lambda *args: pytest.fail('must not reset completed days'))
    run_reprocess('computational', start, end, ctx.store, ctx.deps, reenrich=True, model='custom-model')
    assert len(ctx.deps.llm.batches) == 1
    assert tree(root / 'embeddings') == embeddings
    assert not (root / '.reprocess_state.json').exists()
    assert f'reenriched={len(items)}' in capsys.readouterr().out
    assert f'enrichment-fallback:{fallback.id}' in ctx.store.get_day(end).run.notes
    assert f'enrichment-fallback:{routine.id}' not in ctx.store.get_day(end).run.notes
    assert 'enrichment-fallback:biorxiv:outside-range' in ctx.store.get_day(end).run.notes
    assert ctx.store.get_day(end).run.source_status['pubmed'] == 'failed'
    for item in ctx.store.items_between(start, end):
        if item.id != fallback.id:
            assert item.summary == item.title and item.primary_category == 'structural'


def test_cli_reprocess_passes_range_and_options(ctx, monkeypatch):
    from unittest.mock import Mock

    process = Mock()
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    monkeypatch.setattr('pipeline.__main__.run_reprocess', process)
    result = CliRunner().invoke(app, ['reprocess', '--from', '2026-10-01', '--to', '2026-10-31',
                                     '--reenrich', '--model', 'custom-model', '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    assert process.call_args.args[:3] == ('computational', date(2026, 10, 1), date(2026, 10, 31))
    assert process.call_args.kwargs == {'reenrich': True, 'model': 'custom-model',
                                        'only_missing_synthesis': False, 'rebuild_topics': False}


def test_reprocess_only_missing_preserves_synthesis_without_enrichment(ctx, monkeypatch):
    start, end = prepare_reprocess(ctx, monkeypatch)
    preserved = {}
    for topic in ctx.store.all_topics():
        if topic.slug == 'never-ranked-fixture-0000':
            continue
        if topic.history[-1].rank > 5:
            topic.headline = topic.summary = topic.synthesis = topic.synthesis_model = None
            ctx.store.put_topic(topic)
        else:
            preserved[topic.slug] = (topic.label, topic.headline, topic.summary, topic.synthesis,
                                     topic.synthesis_model, topic.synthesized_on, topic.item_one_liners)
    for method in ('enrich', 'enrich_batch'):
        monkeypatch.setattr(ctx.deps.llm, method, lambda *a, **k: pytest.fail('no enrichment allowed'))
    called = []
    synthesize = ctx.deps.llm.synthesize

    def capture(topic, *args, **kwargs):
        called.append(topic.slug)
        return synthesize(topic, *args, **kwargs)

    monkeypatch.setattr(ctx.deps.llm, 'synthesize', capture)
    run_reprocess('computational', start, end, ctx.store, ctx.deps,
                  reenrich=False, only_missing_synthesis=True)
    # The fixture edition outside October cannot supply text for the earlier rankings.
    # Generate each ranked topic once, then reuse its dated copy on later October days.
    ranked = {row.slug for day in ctx.store.all_days() if start <= day.date <= end for row in day.ranked}
    assert len(called) == len(ranked) == 39
    assert set(called) == ranked
    for row in ctx.store.get_day(end).ranked:
        if row.slug in preserved:
            assert row.headline != preserved[row.slug][1]
    for slug, fields in preserved.items():
        topic = ctx.store.get_topic(slug)
        assert (topic.label, topic.headline, topic.summary, topic.synthesis,
                topic.synthesis_model, topic.synthesized_on, topic.item_one_liners) == fields
    # Removing nonpapers from cluster formation leaves one fewer eligible fixture topic.
    assert len(ctx.store.get_day(end).ranked) == 39
    assert all(adapter.calls == [] for adapter in ctx.deps.adapters)


def test_cli_reprocess_no_reenrich_only_missing(ctx, monkeypatch):
    from unittest.mock import Mock

    process = Mock()
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    monkeypatch.setattr('pipeline.__main__.run_reprocess', process)
    result = CliRunner().invoke(app, ['reprocess', '--from', '2026-10-01', '--to', '2026-10-31',
                                     '--no-reenrich', '--only-missing-synthesis', '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    assert process.call_args.kwargs == {'reenrich': False, 'model': 'claude-haiku-5-5',
                                        'only_missing_synthesis': True, 'rebuild_topics': False}


def add_cluster(ctx, store, day, prefix, vector):
    items = [ctx.items[0].model_copy(update={
        'id': f'biorxiv:{prefix}-{i}', 'title': f'Protein {prefix} evidence {i}',
        'first_seen': day, 'published_at': day, 'summary': 'Evidence',
        'primary_category': 'structural',
    }) for i in range(3)]
    for item in items:
        store.put_item(item)
        store.put_embedding(item.id, np.array(vector))
    return items


@pytest.mark.parametrize('strong_first', [False, True])
def test_one_cluster_per_topic_per_day(ctx, tmp_path, monkeypatch, strong_first):
    store = Store(tmp_path / 'isolated', 'computational')
    weaker = add_cluster(ctx, store, TODAY, 'weak', [1., 0, 0])
    stronger = add_cluster(ctx, store, TODAY, 'strong', [.7, np.sqrt(.51), 0])
    items = {item.id: item for item in weaker + stronger}
    titles = [item.title for item in items.values()]
    old = match_or_create([item.id for item in stronger], np.array([1., 0, 0]), [],
                          TODAY, ctx.deps.cfg, titles, titles, items)
    append_history(old, TODAY - timedelta(days=1), [item.id for item in stronger], 3)
    store.put_topic(old)
    clusters = [[item.id for item in group] for group in (weaker, stronger)]
    monkeypatch.setattr('pipeline.run.cluster_items', lambda *a: clusters[::-1] if strong_first else clusters)
    run_day('computational', TODAY, store, ctx.deps, backfill=True, skip_collect=True)
    topics = store.all_topics()
    assert len(topics) == 2
    continued = store.get_topic(old.slug)
    assert continued.history[-1].item_ids == [item.id for item in stronger]
    assert len([entry for entry in continued.history if entry.date == TODAY]) == 1
    assert {id for topic in topics for entry in topic.history if entry.date == TODAY
            for id in entry.item_ids} == set(items)


def test_inactive_topic_does_not_gain_history_or_revive(ctx, tmp_path):
    store = Store(tmp_path / 'isolated', 'computational')
    add_cluster(ctx, store, TODAY, 'first', [1., 0, 0])
    run_day('computational', TODAY, store, ctx.deps, backfill=True, skip_collect=True)
    original = store.all_topics()[0]
    for offset in range(7, 31):
        run_day('computational', TODAY + timedelta(days=offset), store, ctx.deps,
                backfill=True, skip_collect=True)
    assert store.get_topic(original.slug).history == original.history
    add_cluster(ctx, store, TODAY + timedelta(days=31), 'return', [1., 0, 0])
    run_day('computational', TODAY + timedelta(days=31), store, ctx.deps,
            backfill=True, skip_collect=True)
    assert len(store.all_topics()) == 2


def test_sixty_days_of_three_drifting_clusters(ctx, tmp_path):
    store = Store(tmp_path / 'isolated', 'computational')
    ctx.deps.cfg.top_n = 0
    for offset in range(60):
        day = date(2026, 1, 1) + timedelta(days=offset)
        for group in range(3):
            vector = np.zeros(7)
            vector[0] = np.sqrt(.85)
            vector[1 + 2 * group:3 + 2 * group] = np.sqrt(.15) * np.array([
                np.cos(offset * .03), np.sin(offset * .03),
            ])
            add_cluster(ctx, store, day, f'group{group}-day{offset}', vector)
        run_day('computational', day, store, ctx.deps, backfill=True, skip_collect=True)
    topics = store.all_topics()
    assert 3 <= len(topics) <= 10
    for topic in topics:
        groups = {id.split('group')[1].split('-')[0]
                  for entry in topic.history for id in entry.item_ids}
        assert len(groups) == 1
        latest = topic.history[-1]
        expected = l2_normalize([store.get_embeddings(latest.item_ids).mean(axis=0)])[0]
        np.testing.assert_allclose(topic.centroid, expected, atol=1e-6)


def test_reprocess_rebuild_topics_recreates_identities(ctx, tmp_path, monkeypatch):
    store = Store(tmp_path / 'isolated', 'computational')
    start, end = date(2026, 10, 1), date(2026, 10, 31)
    first = add_cluster(ctx, store, start, 'first', [1., 0, 0])
    second = add_cluster(ctx, store, start + timedelta(days=20), 'second', [.85, np.sqrt(1 - .85 ** 2), 0])
    items = {item.id: item for item in first + second}
    titles = [item.title for item in items.values()]
    mega = match_or_create(list(items), np.array([1., 0, 0]), [], start,
                           ctx.deps.cfg, titles, titles, items)
    mega.slug = 'old-mega-topic'
    mega.headline = mega.summary = mega.synthesis = 'Stale synthesis'
    for offset in range(31):
        append_history(mega, start + timedelta(days=offset), list(items), 6)
    store.put_topic(mega)
    untouched = mega.model_copy(deep=True, update={'slug': 'untouched', 'history': []})
    append_history(untouched, start - timedelta(days=40), ['outside'], 1)
    store.put_topic(untouched)
    affected = mega.model_copy(deep=True, update={'slug': 'trimmed-survivor'})
    append_history(affected, end + timedelta(days=40), ['outside'], 1)
    store.put_topic(affected)
    monkeypatch.setattr(ctx.deps.embedder, 'embed', lambda _: pytest.fail('reuse embeddings'))
    real_run = run_day
    attempted = []

    def interrupted(domain, day, store, deps, **kwargs):
        attempted.append(day)
        if day == start + timedelta(days=2):
            raise RuntimeError('interrupted')
        return real_run(domain, day, store, deps, **kwargs)

    monkeypatch.setattr('pipeline.run.run_day', interrupted)
    with pytest.raises(RuntimeError, match='interrupted'):
        run_reprocess('computational', start, end, store, ctx.deps,
                      rebuild_topics=True, only_missing_synthesis=True)
    assert attempted == [start, start + timedelta(days=1), start + timedelta(days=2)]
    assert store.get_topic(mega.slug) is None
    surviving = store.get_topic(affected.slug)
    assert surviving.headline == surviving.synthesis == 'Stale synthesis'
    assert surviving.synthesized_on is None
    assert [entry.date for entry in surviving.history] == [end + timedelta(days=40)]
    with pytest.raises(ValueError, match='different range or options'):
        run_reprocess('computational', start, end, store, ctx.deps, only_missing_synthesis=True)
    monkeypatch.setattr('pipeline.run.run_day', real_run)
    monkeypatch.setattr('pipeline.run.reset_derived', lambda *a: pytest.fail('must not reset twice'))
    run_reprocess('computational', start, end, store, ctx.deps,
                  rebuild_topics=True, only_missing_synthesis=True)
    rebuilt = [topic for topic in store.all_topics() if topic.slug not in {untouched.slug, affected.slug}]
    assert len(rebuilt) == 2
    assert all((topic.history[-1].date - topic.history[0].date).days == 6 for topic in rebuilt)
    assert all(topic.headline and topic.synthesis != 'Stale synthesis' for topic in rebuilt)
    assert len(ctx.deps.llm.calls) == 2 and set(ctx.deps.llm.calls) == {'claude-haiku-5-5'}
    assert store.get_topic(untouched.slug).headline == untouched.headline
    assert store.get_topic(untouched.slug).synthesis == untouched.synthesis
    assert len(store.all_days()) == 31
    assert store.get_map().points
    assert not (store.root / store.domain / '.reprocess_state.json').exists()


def test_cli_reprocess_rebuild_topics(ctx, monkeypatch):
    from unittest.mock import Mock

    process = Mock()
    monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
    monkeypatch.setattr('pipeline.__main__.run_reprocess', process)
    result = CliRunner().invoke(app, ['reprocess', '--from', '2026-10-01', '--to', '2026-10-31',
                                     '--rebuild-topics', '--only-missing-synthesis', '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    assert process.call_args.kwargs['rebuild_topics'] is True
    assert process.call_args.kwargs['only_missing_synthesis'] is True


def test_rebuild_keeps_synthesis_of_topic_with_history_before_range(ctx, monkeypatch):
    topic = ctx.store.all_topics()[0]
    start, end = date(2026, 10, 1), date(2026, 10, 31)
    topic.history = [topic.history[0].model_copy(update={'date': start - timedelta(days=1)})]
    append_history(topic, start, [], 0)
    topic.headline = 'Earlier headline'
    topic.summary = 'Earlier summary'
    topic.synthesis = 'Earlier synthesis'
    topic.synthesis_model = 'claude-haiku-5-5'
    topic.synthesized_on = start - timedelta(days=1)
    topic.item_one_liners = {'earlier': 'Earlier evidence'}
    ctx.store.put_topic(topic)

    def stop_after_reset(*args, **kwargs):
        raise RuntimeError('stop after reset')

    monkeypatch.setattr('pipeline.run.run_day', stop_after_reset)
    with pytest.raises(RuntimeError, match='stop after reset'):
        run_reprocess('computational', start, end, ctx.store, ctx.deps, rebuild_topics=True)
    saved = ctx.store.get_topic(topic.slug)
    assert [entry.date for entry in saved.history] == [start - timedelta(days=1)]
    for field in ('headline', 'summary', 'synthesis', 'synthesis_model', 'synthesized_on', 'item_one_liners'):
        assert getattr(saved, field) == getattr(topic, field)


@pytest.mark.parametrize('command', ['resynthesize', 'repair-synthesis'])
def test_historical_synthesis_reads_prior_edition_and_keeps_latest_topic(ctx, monkeypatch, command):
    first, middle, last = [run_day('computational', TODAY + timedelta(days=offset), ctx.store, ctx.deps)
                           for offset in range(3)]
    slug = last.ranked[0].slug
    rows = [next(row for row in day.ranked if row.slug == slug) for day in (first, middle, last)]
    rows[0].synthesis = 'Context from the earlier edition.'
    middle.run.notes.append(f'synthesis-fallback:{slug}')
    ctx.store.put_day(first)
    ctx.store.put_day(middle)
    topic = ctx.store.get_topic(slug)
    topic.synthesis = 'Context from the later edition.'
    tool = ctx.items[0].model_copy(update={'id': 'github:example/reader', 'source': 'github', 'type': 'code'})
    ctx.store.put_item(tool)
    entry = next(entry for entry in topic.history if entry.date == middle.date)
    entry.attached_item_ids.append(tool.id)
    ctx.store.put_topic(topic)
    captured = {}

    def synthesize(self, topic, items, signals, previous, model, **kwargs):
        captured[topic.slug] = (previous, topic.label, {item.id for item in items})
        return Synthesis(label='Archive topic', headline='Revised archived headline', summary='Revised summary.',
                         synthesis='Revised synthesis.', findings=[
                             Finding(heading='Revised result', body='Revised synthesis.', item_ids=[items[0].id]),
                         ])

    monkeypatch.setattr(FakeLLM, 'synthesize', synthesize)
    if command == 'resynthesize':
        monkeypatch.setattr('pipeline.__main__.build_deps', lambda *args: ctx.deps)
        result = CliRunner().invoke(app, [command, '--from', str(middle.date), '--to', str(middle.date),
                                          '--model', 'claude-haiku-5-5', '--data-root', str(ctx.root)])
        assert result.exit_code == 0, result.output
    else:
        run_repair_synthesis('computational', middle.date, middle.date, ctx.store, ctx.deps, retry_fallbacks=True)
    assert captured[slug] == (rows[0].synthesis, rows[1].headline, set(entry.item_ids + entry.attached_item_ids))
    assert ctx.store.get_topic(slug) == topic and ctx.store.get_day(last.date) == last
    revised = next(row for row in ctx.store.get_day(middle.date).ranked if row.slug == slug)
    assert revised.synthesis == 'Revised synthesis.'
    assert revised.findings[0].heading == 'Revised result'
    assert revised.findings[0].item_ids[0] in entry.item_ids


def prepare_synthesis_repair(ctx, *, blank_topic=False, bad_row=False):
    day = run_day('computational', TODAY, ctx.store, ctx.deps)
    row = day.ranked[0]
    topic = ctx.store.get_topic(row.slug)
    if blank_topic:
        topic.headline = topic.summary = topic.synthesis = None
        topic.synthesized_on = topic.synthesis_model = None
        ctx.store.put_topic(topic)
    if bad_row:
        row.headline = 'Untitled Topic'
        row.summary = ''
        day.run.notes = [f'synthesis-fallback:{row.slug}']
        day.run.status = 'degraded'
        ctx.store.put_day(day)
    ctx.deps.llm.calls.clear()
    return day, topic


def test_repair_fills_blank_topic_without_changing_ranks(ctx, capsys, monkeypatch):
    day, topic = prepare_synthesis_repair(ctx, blank_topic=True)
    before = tree(ctx.root)
    history = topic.model_dump()['history']
    map_before = ctx.store.get_map().model_dump()
    expected_items = next(entry.item_ids for entry in topic.history if entry.date == TODAY)
    real_synthesize = FakeLLM.synthesize

    def synthesize(self, topic, items, *args, **kwargs):
        assert [item.id for item in items] == expected_items
        return real_synthesize(self, topic, items, *args, **kwargs)

    monkeypatch.setattr(FakeLLM, 'synthesize', synthesize)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    saved = ctx.store.get_topic(topic.slug)
    assert saved.headline == 'Protein design evidence' and saved.summary == 'New evidence.'
    assert saved.model_dump()['history'] == history
    assert ctx.store.get_day(TODAY) == day
    assert len(ctx.deps.llm.calls) == 1
    after = tree(ctx.root)
    changed = {path for path in before if before[path] != after[path]}
    assert changed <= {f'computational/topics/{topic.slug}.json', 'computational/llm_spend.json',
                       'computational/map.json'}
    assert ctx.store.get_map().model_dump() == map_before
    assert 'topics_repaired=1 rows_repaired=0' in capsys.readouterr().out


def test_repair_clears_note_and_status_on_success(ctx, capsys):
    day, topic = prepare_synthesis_repair(ctx, bad_row=True)
    day.run.notes += ['kept-note']
    ctx.store.put_day(day)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    saved = ctx.store.get_day(TODAY)
    row = saved.ranked[0]
    assert row.headline == 'Protein design evidence' and row.summary == 'New evidence.'
    assert saved.run.notes == ['kept-note'] and saved.run.status == 'ok'
    assert saved.run.synthesis_model == day.run.synthesis_model
    assert saved.run.started == day.run.started and saved.run.finished == day.run.finished
    assert row.model_dump(exclude={'headline', 'summary'}) == day.ranked[0].model_dump(exclude={'headline', 'summary'})
    assert ctx.store.get_topic(topic.slug) == topic
    assert ctx.deps.llm.calls == ['claude-haiku-5-5']
    assert 'days_degraded_before=1 days_degraded_after=0' in capsys.readouterr().out


def test_repair_keeps_note_on_item_fallback(ctx, capsys):
    from pipeline.synthesize import top_evidence

    day, topic = prepare_synthesis_repair(ctx, bad_row=True)
    day.run.notes.append('synthesis-fallback:other')
    ctx.store.put_day(day)
    ctx.deps.llm.fallback = True
    entry = next(entry for entry in topic.history if entry.date == TODAY)
    top = top_evidence([ctx.store.get_item(id) for id in entry.item_ids])
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    saved = ctx.store.get_day(TODAY)
    assert saved.ranked[0].headline == top.title
    assert saved.ranked[0].summary == top.summary
    assert set(saved.run.notes) == set(day.run.notes) and saved.run.status == 'degraded'
    assert saved.run.synthesis_model == day.run.synthesis_model
    assert 'rows_on_item_fallback=1' in capsys.readouterr().out


@pytest.mark.parametrize('fallback,empty_enrichment', [(False, False), (True, False), (True, True)])
def test_repair_is_idempotent(ctx, fallback, empty_enrichment):
    day, topic = prepare_synthesis_repair(ctx, blank_topic=True, bad_row=True)
    ctx.deps.llm.fallback = fallback
    if empty_enrichment:
        for entry in topic.history:
            for id in entry.item_ids:
                item = ctx.store.get_item(id)
                item.summary = None
                ctx.store.put_item(item)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    assert ctx.deps.llm.calls == ['claude-haiku-5-5']
    before = tree(ctx.root)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    assert ctx.deps.llm.calls == ['claude-haiku-5-5']
    assert tree(ctx.root) == before


@pytest.mark.parametrize('truncated', [False, True])
def test_repair_uses_latest_ranked_history_and_preserves_map_coordinates(ctx, truncated):
    day, topic = prepare_synthesis_repair(ctx, blank_topic=True)
    if truncated:
        topic.headline, topic.summary = 'Old headline…', 'Old summary…'
    earlier = topic.history[-1].model_copy(update={'date': TODAY - timedelta(days=1), 'item_ids': ['missing:older']})
    later_unranked = topic.history[-1].model_copy(update={'date': TODAY + timedelta(days=1), 'rank': None, 'item_ids': ['missing:later']})
    topic.history = [later_unranked, *topic.history, earlier]
    ctx.store.put_topic(topic)
    mapping = ctx.store.get_map()
    for point in mapping.points:
        if point.slug == topic.slug:
            point.headline = topic.label
    ctx.store.put_map(mapping)
    before = mapping.model_dump()
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps, model='claude-sonnet-5-5')
    assert ctx.deps.llm.calls == ['claude-sonnet-5-5']
    after = ctx.store.get_map().model_dump()
    for point in before['points']:
        if point['slug'] == topic.slug:
            point['headline'] = 'Protein design evidence'
    assert after == before
    assert ctx.store.get_topic(topic.slug).history == topic.history


@pytest.mark.parametrize('source_failure', [False, True])
def test_repair_status_preserves_other_degradation_and_ignores_current_budget(ctx, source_failure):
    day, _ = prepare_synthesis_repair(ctx, bad_row=True)
    if source_failure:
        day.run.source_status['pubmed'] = 'failed'
        ctx.store.put_day(day)
    ctx.deps.budget.record('claude-opus-5-5', 20_000_000, 0)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    assert ctx.store.get_day(TODAY).run.status == ('degraded' if source_failure else 'ok')


def test_repair_missing_evidence_fails_without_writes_or_llm(ctx):
    day, topic = prepare_synthesis_repair(ctx, bad_row=True)
    next(entry for entry in topic.history if entry.date == TODAY).item_ids = ['missing:item']
    ctx.store.put_topic(topic)
    before = tree(ctx.root)
    with pytest.raises(ValueError, match='missing evidence'):
        run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    assert not ctx.deps.llm.calls and tree(ctx.root) == before


def test_cli_repair_synthesis(ctx, monkeypatch):
    from unittest.mock import Mock

    process = Mock()
    initialize = Mock(return_value=ctx.deps)
    monkeypatch.setattr('pipeline.__main__.build_deps', initialize)
    monkeypatch.setattr('pipeline.__main__.run_repair_synthesis', process)
    result = CliRunner().invoke(app, ['repair-synthesis', '--from', str(TODAY), '--to', str(TODAY),
                                    '--model', 'claude-sonnet-5-5', '--data-root', str(ctx.root)])
    assert result.exit_code == 0, result.output
    assert initialize.call_args.kwargs == {'synthesis_only': True}
    assert process.call_args.args[:3] == ('computational', TODAY, TODAY)
    assert process.call_args.kwargs == {'model': 'claude-sonnet-5-5', 'retry_fallbacks': False}


def test_cluster_excludes_code_and_industry(ctx, monkeypatch):
    from pipeline.cluster import cluster_items

    extras = [ctx.items[0].model_copy(update={'id': f'{source}:extra', 'source': source, 'type': kind,
                                               'title': f'{kind} for protein binders'})
              for source, kind in [('github', 'code'), ('rss', 'industry')]]
    ctx.deps.adapters.append(FakeAdapter('github', extras))
    seen = []

    def capture(ids, vectors, cfg):
        seen.extend(ids)
        return cluster_items(ids, vectors, cfg)

    monkeypatch.setattr('pipeline.run.cluster_items', capture)
    run_day('computational', TODAY, ctx.store, ctx.deps)
    assert set(seen) == {item.id for item in ctx.items}


def test_attached_items_do_not_change_rise_volume_or_continuity(ctx, monkeypatch):
    from pipeline.cluster import continuity_candidates

    first = run_day('computational', TODAY, ctx.store, ctx.deps)
    before = ctx.store.get_topic(first.ranked[0].slug)
    extras = [ctx.items[0].model_copy(update={'id': f'{source}:extra', 'source': source, 'type': kind,
                                               'title': f'{kind} for protein binders'})
              for source, kind in [('github', 'code'), ('rss', 'industry')]]
    ctx.deps.adapters.append(FakeAdapter('github', extras))
    synthesis_items = []
    original = ctx.deps.llm.synthesize

    def capture(topic, items, *args, **kwargs):
        synthesis_items.extend(item.id for item in items)
        return original(topic, items, *args, **kwargs)

    monkeypatch.setattr(ctx.deps.llm, 'synthesize', capture)
    second = run_day('computational', TODAY, ctx.store, ctx.deps)
    after = ctx.store.get_topic(second.ranked[0].slug)
    assert after.slug == before.slug
    assert after.centroid == before.centroid
    assert after.history[-1].item_ids == before.history[-1].item_ids
    assert after.history[-1].count_7d == before.history[-1].count_7d == 3
    assert set(after.history[-1].attached_item_ids) == {item.id for item in extras}
    assert set(synthesis_items) == {item.id for item in ctx.items + extras}
    assert second.ranked[0].scores.rise == first.ranked[0].scores.rise
    assert second.ranked[0].scores.volume == first.ranked[0].scores.volume
    candidates = continuity_candidates(before.history[-1].item_ids, np.array(before.centroid),
                                       [after], TODAY, ctx.deps.cfg)
    assert candidates[0][0] == 1.0
    # Even perfect overlap with attached evidence must not establish Jaccard continuity.
    strict = ctx.deps.cfg.model_copy(update={'continuity_threshold': 1.0})
    assert not continuity_candidates([item.id for item in extras], -np.array(before.centroid),
                                     [after], TODAY, strict)


def test_signals_count_attached_items(ctx):
    extras = [ctx.items[0].model_copy(update={'id': f'{source}:extra', 'source': source, 'type': kind,
                                               'title': f'{kind} for protein binders'})
              for source, kind in [('github', 'code'), ('rss', 'industry')]]
    ctx.deps.adapters.append(FakeAdapter('github', extras))
    ctx.store.put_star_counts({'extra': [(TODAY - timedelta(days=7), 10), (TODAY, 110)]})
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    row = result.ranked[0]
    assert row.signals.code == row.signals.industry == 1
    assert row.signals.preprint == 3
    assert row.signals.star_gain_7d == 100
    assert row.scores.diversity == .75
    assert row.scores.code_velocity > 0


@pytest.mark.parametrize('field,length', [('headline', 70), ('headline', 90), ('headline', 91),
                                         ('summary', 140), ('summary', 160), ('summary', 161)])
@pytest.mark.parametrize('target', ['row', 'topic'])
def test_repair_targets_old_truncation_signature(ctx, field, length, target):
    day, topic = prepare_synthesis_repair(ctx)
    setattr(day.ranked[0] if target == 'row' else topic, field, 'x' * (length - 1) + '…')
    ctx.store.put_day(day)
    ctx.store.put_topic(topic)
    _, _, topics, rows, jobs, _ = synthesis_repair_targets(ctx.store, TODAY, TODAY)
    assert len(topics) == (target == 'topic')
    assert len(rows) == (target == 'row')
    assert list(jobs) == [(TODAY, topic.slug)]


@pytest.mark.parametrize('field,length', [('headline', 92), ('headline', 112), ('headline', 120), ('headline', 150),
                                         ('summary', 162), ('summary', 220), ('summary', 250)])
@pytest.mark.parametrize('target', ['row', 'topic'])
def test_repair_targets_any_truncation(ctx, field, length, target):
    day, topic = prepare_synthesis_repair(ctx)
    setattr(day.ranked[0] if target == 'row' else topic, field, 'x' * (length - 1) + '…')
    ctx.store.put_day(day)
    ctx.store.put_topic(topic)
    _, _, topics, rows, jobs, _ = synthesis_repair_targets(ctx.store, TODAY, TODAY)
    assert len(topics) == (target == 'topic')
    assert len(rows) == (target == 'row')
    assert list(jobs) == [(TODAY, topic.slug)]


def test_repair_truncation_idempotent(ctx, monkeypatch):
    day, topic = prepare_synthesis_repair(ctx)
    for value in (day.ranked[0], topic):
        value.headline = 'An old headline…'
        value.summary = 'An old summary…'
    ctx.store.put_day(day)
    ctx.store.put_topic(topic)
    mapping = ctx.store.get_map().model_dump()
    real_synthesize = FakeLLM.synthesize

    def synthesize(self, *args, **kwargs):
        result = real_synthesize(self, *args, **kwargs)
        return Synthesis(**{**result.model_dump(), 'headline': 'h' * 120, 'summary': 's' * 220})

    monkeypatch.setattr(FakeLLM, 'synthesize', synthesize)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    assert ctx.deps.llm.calls == ['claude-haiku-5-5']  # Row and topic share one job.
    saved = ctx.store.get_topic(topic.slug)
    assert saved.headline == 'h' * 120 and saved.summary == 's' * 220
    assert synthesis_repair_targets(ctx.store, TODAY, TODAY)[4] == {}
    assert saved.history == topic.history
    assert saved.centroid == topic.centroid
    assert saved.label == topic.label
    row = ctx.store.get_day(TODAY).ranked[0]
    assert (row.headline, row.summary) == (saved.headline, saved.summary)
    assert row.model_dump(exclude={'headline', 'summary'}) == day.ranked[0].model_dump(exclude={'headline', 'summary'})
    for point in mapping['points']:
        if point['slug'] == topic.slug:
            point['headline'] = saved.headline
    assert ctx.store.get_map().model_dump() == mapping
    before = tree(ctx.root)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    assert ctx.deps.llm.calls == ['claude-haiku-5-5']
    assert tree(ctx.root) == before


@pytest.mark.parametrize('field,length', [('title', 112), ('summary', 220)])
def test_repair_skips_truncated_item_fallback(ctx, field, length):
    from pipeline.synthesize import top_evidence

    day, topic = prepare_synthesis_repair(ctx)
    item = top_evidence([ctx.store.get_item(id) for id in topic.history[-1].item_ids])
    setattr(item, field, 'x' * (length - 1) + '…')
    ctx.store.put_item(item)
    day.ranked[0].headline, day.ranked[0].summary = item.title, item.summary
    day.run.notes.append(f'synthesis-fallback:{topic.slug}')
    ctx.store.put_day(day)
    before = tree(ctx.root)
    run_repair_synthesis('computational', TODAY, TODAY, ctx.store, ctx.deps)
    assert not ctx.deps.llm.calls
    assert tree(ctx.root) == before


def test_cli_repair_synthesis_dry_run(ctx, monkeypatch):
    from unittest.mock import Mock

    prepare_synthesis_repair(ctx, blank_topic=True, bad_row=True)
    initialize = Mock(side_effect=AssertionError('dry run must not initialize dependencies'))
    monkeypatch.setattr('pipeline.__main__.build_deps', initialize)
    before = tree(ctx.root)
    result = CliRunner().invoke(app, ['repair-synthesis', '--from', str(TODAY), '--to', str(TODAY),
                                    '--data-root', str(ctx.root), '--dry-run'])
    assert result.exit_code == 0, result.output
    assert 'rows=1 topics=1 estimated_jobs=1' in result.output
    assert not initialize.called and not ctx.deps.llm.calls
    assert tree(ctx.root) == before


@pytest.mark.parametrize('failure', ['credentials', 'login', 'http', 'unexpected', 'write'])
def test_attention_failure_never_degrades_or_changes_day(ctx, monkeypatch, caplog, failure):
    from pipeline import attention
    monkeypatch.delenv('BLUESKY_HANDLE', raising=False)
    monkeypatch.delenv('BLUESKY_APP_PASSWORD', raising=False)
    baseline = run_day('computational', TODAY, ctx.store, ctx.deps)
    calls = len(ctx.deps.llm.calls)
    usage = ctx.deps.budget.usage()
    caplog.clear()
    if failure != 'credentials':
        monkeypatch.setenv('BLUESKY_HANDLE', 'private-handle')
        monkeypatch.setenv('BLUESKY_APP_PASSWORD', 'private-password')
        def handler(request):
            if failure == 'unexpected':
                raise RuntimeError('private-password did:plc:secret')
            if request.url.path.endswith(attention.SESSION) and failure != 'login':
                return httpx.Response(200, json={'accessJwt': 'private-token'})
            return httpx.Response(500, json={'message': 'private-handle private-password did:plc:secret'})
        ctx.deps.client = httpx.Client(transport=httpx.MockTransport(handler))
        real_api = attention.Bluesky
        monkeypatch.setattr(attention, 'Bluesky', lambda client, **kwargs: real_api(client, sleep=lambda _: None, **kwargs))
    if failure == 'write':
        monkeypatch.setattr('pipeline.run.collect_attention', lambda *args: {'date': str(TODAY), 'partial': False})
        monkeypatch.setattr(Store, 'put_attention', lambda *args: (_ for _ in ()).throw(OSError('private-token')))
    result = run_day('computational', TODAY, ctx.store, ctx.deps)
    assert result == baseline and result.run.status == 'ok'
    assert ctx.store.get_day(TODAY) == baseline
    assert len(ctx.deps.llm.calls) == calls and ctx.deps.budget.usage() == usage
    assert not (ctx.root / 'computational/attention' / f'{TODAY}.json').exists()
    warnings = [r for r in caplog.records if r.levelname == 'WARNING']
    assert len(warnings) == 1 and 'stage=attention' in warnings[0].message
    assert not any(secret in caplog.text for secret in ['private-', 'did:plc:', 'at://'])


@pytest.mark.parametrize('backfill,skip_collect,dry_run', [(True, False, False), (True, True, False),
                                                        (False, True, False), (False, False, True)])
def test_attention_skipped_outside_daily(ctx, monkeypatch, backfill, skip_collect, dry_run):
    monkeypatch.setattr('pipeline.run.collect_attention', lambda *args: pytest.fail('unexpected attention stage'))
    run_day('computational', TODAY, ctx.store, ctx.deps, backfill=backfill,
            skip_collect=skip_collect, dry_run=dry_run)


@pytest.mark.parametrize("partial", [False, True])
def test_attention_success_does_not_use_llm_or_change_ranking(ctx, monkeypatch, partial):
    monkeypatch.delenv('BLUESKY_HANDLE', raising=False)
    baseline = run_day('computational', TODAY, ctx.store, ctx.deps)
    calls, usage = len(ctx.deps.llm.calls), ctx.deps.budget.usage()
    payload = {'date': str(TODAY), 'partial': partial, 'papers': []}
    monkeypatch.setattr('pipeline.run.collect_attention', lambda *args: payload)
    assert run_day('computational', TODAY, ctx.store, ctx.deps) == baseline
    assert ctx.deps.budget.usage() == usage and len(ctx.deps.llm.calls) == calls
    assert json.loads((ctx.root / 'computational/attention' / f'{TODAY}.json').read_text()) == payload


@pytest.mark.parametrize("domain,source,category,expected", [
    ("physics", "arxiv", "quant-ph", "quantum"),
    ("biology", "biorxiv", "ecology", "ecology"),
    ("math", "arxiv", "math.NA", "numerical-analysis"),
    ("math", "crossref", "2363-9555", "number-theory"),
    ("math", "crossref", "0006-3835", "numerical-analysis"),
    ("math", "crossref", "0960-3174", "statistical-methodology"),
    ("earth-environment", "crossref", "Ocean Science", "oceans"),
    ("chemistry", "crossref", "0003-2700", "analytical"),
])
def test_edition_uses_its_own_sources_categories_and_store(ctx, monkeypatch, domain, source, category, expected):
    from pipeline.__main__ import build_deps
    from pipeline.llm import _messages

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'fixture')
    deps = build_deps(domain, ctx.root, synthesis_only=True)
    try:
        expected_sources = {'biology': ['biorxiv', 'pubmed'], 'math': ['arxiv', 'crossref']}.get(domain, [source])
        assert [adapter.name for adapter in deps.adapters] == expected_sources
        assert deps.budget.path == ctx.root / domain / 'llm_spend.json'
        prompt = _messages(ctx.items[0], deps.taxonomy, [])[0]['content']
        assert deps.taxonomy.label in prompt and deps.taxonomy.relevance.strip() in prompt and 'biomedicine' not in prompt
        title = {'physics': 'Quantum measurement', 'biology': 'Forest canopy survey',
                 'math': 'Error bounds for quadrature', 'earth-environment': 'Ocean temperature observations',
                 'chemistry': 'Spectroscopic measurements of solutions'}[domain]
        hint = {'arxiv': 'arxiv_primary_category', 'biorxiv': 'biorxiv_category', 'crossref': 'journal'}[source]
        if source == 'crossref' and domain in {'chemistry', 'math'}:
            hint = 'issn'
        items = [item.model_copy(update={
            'source': source, 'id': f'{source}:fixture-{i}', 'title': f'{title} {i}',
            'abstract': title, 'metadata': {hint: category},
        }) for i, item in enumerate(ctx.items)]
        deps.adapters = [FakeAdapter(source, items)]
        deps.embedder, deps.llm = FakeEmbedder(), ctx.deps.llm
        def classify(item, taxonomy, hints):
            if taxonomy.share_editorial_decisions:
                from pipeline.llm import Enrichment
                return Enrichment(summary=item.title, primary=hints[0], secondary=[], relevant=True)
            return None

        monkeypatch.setattr(deps.llm, 'enrich', classify)
        monkeypatch.setattr(deps.llm, 'synthesize', lambda *args, **kwargs: None)
        monkeypatch.setattr('pipeline.run.collect_attention', lambda *args: None)
        before = tree(ctx.store.root / 'computational')
        store = Store(ctx.root, domain)
        day = run_day(domain, TODAY, store, deps)
        assert store.get_day(TODAY) == day and day.ranked[0].category == expected
        assert day.run.source_status[source] == 'ok' and day.run.source_status['github'] == 'skipped'
        assert tree(ctx.store.root / 'computational') == before
        deps.adapters[0].error = RuntimeError('offline')
        from pipeline.collect import AllPaperSourcesFailed
        with pytest.raises(AllPaperSourcesFailed):
            run_day(domain, TODAY, store, deps)
        assert store.get_day(TODAY) == day
    finally:
        deps.client.close()
