from datetime import date, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from pipeline.budget import Budget
from pipeline.config import load_scoring
from pipeline.llm import LLM, Synthesis
from pipeline.models import Item, Scores, Signals, Topic, TopicDay
from pipeline.synthesize import synthesize_top, tier_model


TODAY = date(2026, 11, 2)
OUTPUT = dict(label='Protein Design', headline='Protein design advances', summary='New protein design evidence.',
              synthesis=' '.join(['Evidence'] * 80), item_one_liners={'biorxiv:paper': 'New one-liner.'})


class FakeMessages:
    def __init__(self, output=None, stop_reason='end_turn', error=None):
        self.output = OUTPUT if output is None else output
        self.stop_reason = stop_reason
        self.error = error
        self.calls = []

    def _output(self, kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.output[len(self.calls) - 1] if isinstance(self.output, list) else self.output

    def create(self, **kwargs):
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[SimpleNamespace(type='text', text=json.dumps(self._output(kwargs)))],
            usage=SimpleNamespace(input_tokens=100, output_tokens=20),
        )

    def parse(self, **kwargs):
        output = self._output(kwargs)
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            parsed_output=(output if self.stop_reason == 'refusal'
                           else kwargs['output_format'].model_validate(output)),
            usage=SimpleNamespace(input_tokens=100, output_tokens=20),
        )


@pytest.fixture
def context(tmp_path):
    topic = Topic(slug='protein-design-abcd', label='protein design', category='structural',
                  secondary_categories=[], centroid=[1.0, 0.0], history=[], headline=None,
                  summary=None, synthesis=None, synthesis_model=None, synthesized_on=None)
    item = Item(id='biorxiv:paper', source='biorxiv', type='preprint', title='Protein design',
                url='https://example.org/paper', doi=None, published_at=TODAY, first_seen=TODAY,
                authors=[], org=None, abstract='Evidence from the paper.', summary='Original summary.',
                primary_category='structural', published_doi=None, preprint_id=None)
    sig = Signals(published=0, preprint=1, code=0, industry=0, rise_ratio=2.0, star_gain_7d=0)
    scores = Scores(rise=2, diversity=0.25, code_velocity=0, volume=0.2, penalty=0, total=1)
    plain, beta = FakeMessages(), FakeMessages()
    budget = Budget(tmp_path / 'spend.json', 50)
    llm = LLM(SimpleNamespace(messages=plain, beta=SimpleNamespace(messages=beta)), budget)
    return SimpleNamespace(topic=topic, item=item, sig=sig, scores=scores, plain=plain,
                           beta=beta, budget=budget, llm=llm)


def run(ctx, *, backfill=False):
    return synthesize_top([(ctx.topic, ctx.sig, ctx.scores)], {ctx.topic.slug: [ctx.item]},
                          ctx.llm, ctx.budget, load_scoring(), TODAY, backfill=backfill)


def test_dated_summary_uses_the_question_reviewed_for_that_edition(context):
    ctx = context
    entry = TopicDay(date=TODAY, rank=1, item_ids=[ctx.item.id], count_7d=1, signals=ctx.sig, scores=ctx.scores)
    assert not {'research_question', 'result_passages'}.intersection(entry.model_dump())
    questions = ['How precisely can the sensor measure time?', 'How long is each calibration stable?']
    ctx.item.abstract = 'The sensor recovers the rotation period.'
    quotes = {ctx.item.id: 'recovers the rotation period', 'another-paper': 'An unrelated result'}
    ctx.topic.history = [
        entry.model_copy(update={'research_question': questions[0], 'result_passages': quotes}),
        entry.model_copy(update={'date': TODAY + timedelta(days=1), 'research_question': questions[1],
                                 'result_passages': {ctx.item.id: 'Later measurement'}}),
    ]
    run(ctx)
    prompt = ctx.beta.calls[0]['messages'][0]['content']
    assert questions[0] in prompt and questions[1] not in prompt
    assert '"biorxiv:paper": "recovers the rotation period"' in prompt
    assert 'An unrelated result' not in prompt and 'Later measurement' not in prompt
    ctx.item.abstract = 'An updated description.'
    run(ctx)
    assert 'Source passages for the reported results' not in ctx.beta.calls[-1]['messages'][0]['content']


def test_cited_background_paper_stays_outside_the_edition_evidence(context):
    ctx = context
    ctx.llm.synthesis_guidance = 'Summarize the reported observable.'
    ctx.item = ctx.item.model_copy(update={
        'id': 'arxiv:2610.23676', 'source': 'arxiv', 'url': 'https://arxiv.org/abs/2610.23676v1',
        'abstract': 'The pressure agrees with the fit in arXiv:1204.6184. The measured value is 1104.5678.',
    })
    run(ctx)
    prompt = ctx.beta.calls[0]['messages'][0]['content']
    assert 'arxiv:2610.23676' in prompt and 'fit in the cited work' in prompt
    assert '1204.6184' not in prompt and '1104.5678' in prompt and '1204.6184' in ctx.item.abstract


def test_result_synthesis_identifies_works_with_overlapping_bylines(context):
    ctx = context
    papers = [ctx.item.model_copy(update={'id': name, 'authors': authors, 'abstract': 'Measured power output.'})
              for name, authors in [('one', ['René Example', 'René Example']), ('two', ['RENE\u0301  EXAMPLE']),
                                    ('three', ['Mei Example'])]]
    ctx.llm.synthesize(ctx.topic, papers, ctx.sig, None, 'claude-haiku-5-5',
                       result_passages={paper.id: paper.abstract for paper in papers})
    prompt = (ctx.plain.calls + ctx.beta.calls)[0]['messages'][0]['content']
    assert json.loads(prompt.split('only a name match.\n')[1]) == [[{'paper': 1, 'id': 'one'}, {'paper': 2, 'id': 'two'}]]


def test_synthesis_accepts_a_supporting_doi_but_not_its_digits_as_a_result(context):
    ctx = context
    ctx.item.doi = '10.1103/r577-33dc'
    ctx.item.abstract = 'The experiment is reported in doi:10.1103/r577-33dc.'
    citation = 'The experiment is reported in DOI:10.1103/R577-33dc.'
    ctx.beta.output = [{**OUTPUT, 'synthesis': citation + ' There were 33 trials.'},
                       {**OUTPUT, 'synthesis': citation}]
    _, _, notes = run(ctx)
    assert not notes and ctx.topic.synthesis == citation
    assert 'numbers not present in the items or signals: 33.' in ctx.beta.calls[1]['messages'][0]['content']


def test_math_synthesis_receives_original_assumptions(context):
    from pipeline.config import load_taxonomy

    ctx = context
    ctx.llm.synthesis_guidance = load_taxonomy('math').synthesis_guidance
    ctx.item.abstract = 'The estimate requires independent observations with bounded variance.'
    run(ctx)
    prompt = (ctx.plain.calls + ctx.beta.calls)[0]['messages'][0]['content']
    assert 'hypotheses' in prompt and ctx.item.abstract in prompt


@pytest.mark.parametrize('backfill,over_ceiling', [(False, False), (True, False), (False, True)])
def test_uses_opus_normally_and_haiku_when_backfill_or_over_ceiling(context, backfill, over_ceiling):
    ctx = context
    if over_ceiling:
        ctx.budget.record('claude-opus-5-5', 20_000_000, 0)
    before = ctx.budget.month_spend_usd()
    topics, model, notes = run(ctx, backfill=backfill)
    haiku = backfill or over_ceiling
    assert model == ('claude-haiku-5-5' if haiku else 'claude-opus-5-5')
    calls = ctx.plain.calls if haiku else ctx.beta.calls
    assert [call['model'] for call in calls] == [model]
    assert (ctx.beta.calls if haiku else ctx.plain.calls) == []
    assert notes == [] and topics == [ctx.topic]
    assert ctx.topic.headline == OUTPUT['headline']
    assert ctx.topic.summary == OUTPUT['summary']
    assert ctx.topic.synthesis == OUTPUT['synthesis']
    assert ctx.topic.item_one_liners == OUTPUT['item_one_liners']
    assert ctx.topic.synthesis_model == model and ctx.topic.synthesized_on == TODAY
    assert ctx.budget.month_spend_usd() - before == pytest.approx(0.00002 if haiku else 0.0008)
    call = calls[0]
    schema = call['output_config']['format']['schema'] if haiku else call['output_format'].model_json_schema()
    assert schema['properties']['synthesis']['type'] == 'array'
    assert 'papers' in schema['$defs']['_FindingDraft']['properties']
    assert call['max_tokens'] == 4096
    assert call['output_config']['effort'] == ('medium' if haiku else 'high')
    assert not {'thinking', 'budget_tokens', 'temperature'} & call.keys()
    if haiku:
        assert 'betas' not in call and 'fallbacks' not in call
    else:
        assert call['betas'] == ['server-side-fallback-2026-07-01']
        assert call['fallbacks'] == 'default'
    assert [message['role'] for message in call['messages']] == ['user']
    prompt = call['messages'][0]['content']
    assert f'{ctx.item.id} | preprint | {TODAY} | Protein design | Original summary.' in prompt
    assert ctx.topic.category in prompt and 'protein design' in prompt
    assert '"preprint":1' in prompt and '"rise_ratio":2.0' in prompt
    assert '80–160 words' in prompt and 'expert' in prompt


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('backfill', [False, True])
def test_synthesis_failure_falls_back_to_item_headline_and_note(context, existing, backfill):
    ctx = context
    if existing:
        ctx.topic.headline = 'Existing headline'
        ctx.topic.synthesis = 'Existing synthesis'
        ctx.topic.synthesized_on = TODAY - timedelta(days=1)
    ctx.topic.summary = 'Old summary'
    original = ctx.topic.model_copy(deep=True)
    ctx.plain.stop_reason = ctx.beta.stop_reason = 'refusal'
    # Refusals must be checked before attempting to validate this payload.
    ctx.plain.output = ctx.beta.output = {'headline': 'x' * 120}
    topics, model, notes = run(ctx, backfill=backfill)
    assert topics == [ctx.topic]
    assert ctx.topic.headline == ctx.item.title
    assert ctx.topic.summary == ctx.item.summary
    assert ctx.topic.synthesis == original.synthesis
    assert ctx.topic.synthesized_on == original.synthesized_on
    assert ctx.topic.synthesis_model == model
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert ctx.budget.month_spend_usd() > 0


@pytest.mark.parametrize('field,limit', [('headline', 120), ('summary', 220)])
def test_overrun_after_retry_truncates_and_logs(context, caplog, field, limit):
    ctx = context
    schema = Synthesis.model_json_schema()['properties']
    assert 'maxLength' not in schema[field]
    ctx.beta.output = {**OUTPUT, field: 'evidence ' * 30}
    _, _, notes = run(ctx)
    assert len(getattr(ctx.topic, field)) <= limit
    assert getattr(ctx.topic, field).endswith('evidence…')
    assert ctx.topic.synthesis == OUTPUT['synthesis']
    assert notes == []
    assert len(ctx.beta.calls) == 2
    assert f'synthesis_overrun topic={ctx.topic.slug} field={field} length=270' in caplog.text
    assert ctx.budget.month_spend_usd() == pytest.approx(0.0016)


@pytest.mark.parametrize('backfill', [False, True])
def test_overlong_headline_retried_once_then_kept_when_short(context, caplog, backfill):
    ctx = context
    messages = ctx.plain if backfill else ctx.beta
    messages.output = [{**OUTPUT, 'headline': 'evidence ' * 14}, OUTPUT]
    _, _, notes = run(ctx, backfill=backfill)
    assert ctx.topic.headline == OUTPUT['headline']
    assert notes == []
    assert len(messages.calls) == 2
    first, second = messages.calls
    prompt = second['messages'][0]['content']
    assert prompt.startswith(first['messages'][0]['content'])
    assert 'previous headline was 126 characters' in prompt
    assert 'headline to at most 90 characters as a complete sentence or phrase, no ellipsis' in prompt
    assert second['model'] == first['model']
    assert 'synthesis_overrun' not in caplog.text
    assert ctx.budget.month_spend_usd() == pytest.approx(0.00004 if backfill else 0.0016)


def test_overlong_summary_retried(context):
    ctx = context
    ctx.beta.output = [{**OUTPUT, 'summary': 'evidence ' * 25}, OUTPUT]
    _, _, notes = run(ctx)
    assert ctx.topic.summary == OUTPUT['summary']
    assert notes == []
    assert len(ctx.beta.calls) == 2
    prompt = ctx.beta.calls[1]['messages'][0]['content']
    assert 'previous summary was 225 characters' in prompt
    assert 'summary to at most 160 characters as a complete sentence or phrase, no ellipsis' in prompt


@pytest.mark.parametrize('headline_length,summary_length', [(90, 160), (91, 161), (120, 220)])
def test_within_limit_makes_no_extra_call(context, headline_length, summary_length):
    ctx = context
    ctx.beta.output = {**OUTPUT, 'headline': 'h' * headline_length, 'summary': 's' * summary_length}
    _, _, notes = run(ctx)
    assert ctx.topic.headline == ctx.beta.output['headline']
    assert ctx.topic.summary == ctx.beta.output['summary']
    assert notes == []
    assert len(ctx.beta.calls) == 1
    assert ctx.budget.month_spend_usd() == pytest.approx(0.0008)


@pytest.mark.parametrize('retry_ungrounded', [False, True])
def test_overruns_and_grounding_share_one_retry(context, caplog, retry_ungrounded):
    ctx = context
    overlong = {**OUTPUT, 'headline': 'evidence ' * 14, 'summary': 'evidence ' * 25}
    ctx.beta.output = [
        {**overlong, 'synthesis': '47 datasets'},
        {**overlong, 'synthesis': '47 datasets'} if retry_ungrounded else overlong,
    ]
    _, _, notes = run(ctx)
    assert len(ctx.beta.calls) == 2
    prompt = ctx.beta.calls[1]['messages'][0]['content']
    assert 'numbers not present in the items or signals: 47.' in prompt
    assert 'previous headline was 126 characters' in prompt
    assert 'previous summary was 225 characters' in prompt
    for field, length in [('headline', 126), ('summary', 225)]:
        assert f'synthesis_overrun topic={ctx.topic.slug} field={field} length={length}' in caplog.text
    assert notes == ([f'synthesis-fallback:{ctx.topic.slug}'] if retry_ungrounded else [])
    if retry_ungrounded:
        assert ctx.llm.fallback_reasons[ctx.topic.slug] == 'grounding'
    else:
        assert ctx.topic.headline.endswith('evidence…')
        assert ctx.topic.summary.endswith('evidence…')


def test_unranked_topics_untouched(context):
    ctx = context
    unranked = ctx.topic.model_copy(update={'slug': 'unranked', 'headline': 'Saved headline',
                                          'synthesis': 'Saved synthesis'}, deep=True)
    before = unranked.model_dump()
    topics, _, _ = synthesize_top(
        [(ctx.topic, ctx.sig, ctx.scores)], {ctx.topic.slug: [ctx.item], unranked.slug: [ctx.item]},
        ctx.llm, ctx.budget, load_scoring(), TODAY, backfill=False,
    )
    assert topics == [ctx.topic] and unranked.model_dump() == before
    assert len(ctx.beta.calls) == 1


@pytest.mark.parametrize('ranked_before', [False, True])
def test_previous_synthesis_and_one_liner_merge(context, ranked_before):
    ctx = context
    ctx.topic.synthesis = 'Previously saved synthesis'
    ctx.topic.synthesized_on = TODAY - timedelta(days=1)
    ctx.topic.item_one_liners = {'older:item': 'Retained', ctx.item.id: 'Replaced'}
    ctx.topic.history = [TopicDay(date=TODAY - timedelta(days=1), rank=1 if ranked_before else None,
                                  item_ids=[ctx.item.id], count_7d=1, signals=ctx.sig, scores=ctx.scores)]
    run(ctx)
    prompt = ctx.beta.calls[0]['messages'][0]['content']
    assert ('Previously saved synthesis' in prompt) == ranked_before
    assert ctx.topic.item_one_liners == {'older:item': 'Retained', **OUTPUT['item_one_liners']}
    assert ctx.item.summary == 'Original summary.'


@pytest.mark.parametrize('status,attempts', [(429, 4), (500, 4), (400, 1)])
def test_synthesis_reuses_transient_error_retries(context, monkeypatch, status, attempts):
    ctx = context
    ctx.beta.error = anthropic.APIStatusError('failure', response=httpx.Response(
        status, request=httpx.Request('POST', 'https://example.org/messages'),
    ), body=None)
    sleeps = []
    monkeypatch.setattr('pipeline.llm.time.sleep', sleeps.append)
    _, _, notes = run(ctx)
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert len(ctx.beta.calls) == attempts
    if status == 429:
        assert len(sleeps) == 3
        assert all(base <= delay <= base + 0.5 for base, delay in zip([1, 2, 4], sleeps))
    else:
        assert sleeps == ([1, 2, 4] if attempts == 4 else [])


def test_sdk_validation_error_is_not_retried(context, caplog):
    from pydantic import ValidationError

    ctx = context
    try:
        Synthesis(**{**OUTPUT, 'headline': None})
    except ValidationError as error:
        ctx.beta.error = error
    _, _, notes = run(ctx)
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert len(ctx.beta.calls) == 1
    assert f'id={ctx.topic.slug} reason=validation:headline' in caplog.text


def test_explicit_model_overrides_backfill_selection(context):
    ctx = context
    topics, model, _ = synthesize_top(
        [(ctx.topic, ctx.sig, ctx.scores)], {ctx.topic.slug: [ctx.item]},
        ctx.llm, ctx.budget, load_scoring(), TODAY, backfill=True, model='claude-opus-5-5',
    )
    assert model == topics[0].synthesis_model == 'claude-opus-5-5'
    assert ctx.beta.calls[0]['model'] == model
    assert ctx.plain.calls == []


@pytest.mark.parametrize('limit', [40, 5, 2])
def test_synthesize_caps_items_at_config_limit(context, caplog, limit):
    from unittest.mock import Mock

    ctx = context
    cfg = load_scoring().model_copy(update={'synthesis_max_items': limit})
    preprints = [ctx.item.model_copy(update={
        'id': f'preprint:{i}', 'published_at': TODAY - timedelta(days=i),
    }) for i in range(50)]
    evidence = [ctx.item.model_copy(update={
        'id': f'{kind}:evidence', 'type': kind, 'published_at': TODAY - timedelta(days=100),
    }) for kind in ('published', 'code', 'industry')]
    items = preprints[::-1] + evidence
    original = items[:]
    ctx.llm.synthesize = Mock(return_value=Synthesis(**OUTPUT))
    synthesize_top([(ctx.topic, ctx.sig, ctx.scores)], {ctx.topic.slug: items},
                   ctx.llm, ctx.budget, cfg, TODAY, backfill=False)
    selected = ctx.llm.synthesize.call_args.args[1]
    expected = sorted(evidence, key=lambda item: item.id) + preprints
    assert selected == expected[:limit]
    assert items == original
    assert f'topic={ctx.topic.slug} items=53 selected={limit}' in caplog.text


def test_synthesis_limit_must_be_positive():
    from pydantic import ValidationError
    from pipeline.config import Scoring

    with pytest.raises(ValidationError):
        Scoring(weights={}, synthesis_max_items=0)


def test_synthesis_label_replaces_auto_label(context):
    context.topic.label = 'myopia genetic'
    slug = context.topic.slug
    topics, _, notes = run(context)
    assert topics[0].label == 'Protein Design'
    assert topics[0].slug == slug
    assert notes == []
    prompt = context.beta.calls[0]['messages'][0]['content']
    assert 'Noisy automatic keywords, not the topic name; name the topic from the items: myopia genetic' in prompt


def test_synthesis_label_is_trimmed_and_normalized():
    result = Synthesis(**{**OUTPUT, 'label': '  protein-design: with neural_networks and more! '})
    assert result.label == 'Protein Design With Neural Networks'
    with pytest.raises(ValueError):
        Synthesis(**{**OUTPUT, 'label': '... -- '})


def test_headline_prompt_forbids_counts():
    prompt = Path('pipeline/prompts/synthesize.md').read_text()
    assert 'No item counts or ratios in the headline.' in prompt
    assert 'at most 90 characters' in prompt
    assert '"cluster", "category",' in prompt
    assert '"signal", "items", or "rises" in the headline' in prompt


@pytest.mark.parametrize('field', ['headline', 'summary', 'synthesis', 'item_one_liners'])
def test_ungrounded_synthesis_retries_once_then_falls_back(context, caplog, field):
    ctx = context
    ctx.item.abstract = 'We used 12 datasets.'
    text = {ctx.item.id: '47 datasets'} if field == 'item_one_liners' else '47 datasets'
    ctx.beta.output = [{**OUTPUT, field: text}, {**OUTPUT, field: text}]
    _, _, notes = run(ctx)
    assert len(ctx.beta.calls) == 2
    first, second = ctx.beta.calls
    assert second['model'] == first['model']
    assert second['messages'][0]['content'].startswith(first['messages'][0]['content'])
    assert 'Your previous answer stated numbers not present in the items or signals: 47.' in second['messages'][0]['content']
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert ctx.topic.synthesis is None
    assert ctx.topic.headline == ctx.item.title
    assert ctx.llm.fallback_reasons[ctx.topic.slug] == 'grounding'
    assert f'llm_grounding_retry id={ctx.topic.slug} values=47' in caplog.text
    assert 'reason=grounding detail=47' in caplog.text
    assert ctx.budget.month_spend_usd() == pytest.approx(0.0016)


@pytest.mark.parametrize('backfill', [False, True])
def test_ungrounded_synthesis_retry_succeeds(context, backfill):
    ctx = context
    ctx.item.abstract = 'We used 12 datasets.'
    messages = ctx.plain if backfill else ctx.beta
    messages.output = [{**OUTPUT, 'synthesis': '47 datasets'}, {**OUTPUT, 'synthesis': '12 datasets'}]
    _, _, notes = run(ctx, backfill=backfill)
    assert ctx.topic.synthesis == '12 datasets'
    assert notes == []
    assert len(messages.calls) == 2
    assert ctx.topic.slug not in ctx.llm.fallback_reasons


def test_synthesis_counts_from_signals_are_supported(context):
    ctx = context
    ctx.sig.preprint = 7
    ctx.beta.output = {**OUTPUT, 'synthesis': 'seven preprints this week'}
    _, _, notes = run(ctx)
    assert notes == []
    assert len(ctx.beta.calls) == 1


@pytest.mark.parametrize('source', ['signals', 'label', 'title', 'published_at', 'summary', 'abstract'])
def test_synthesis_grounding_includes_all_evidence(context, source):
    ctx = context
    if source == 'signals':
        ctx.sig.preprint = 47
    elif source == 'label':
        ctx.topic.label = '47 datasets'
    elif source == 'published_at':
        ctx.item.published_at = date(2026, 11, 27)
    else:
        setattr(ctx.item, source, '47 datasets')
    ctx.beta.output = {**OUTPUT, 'synthesis': '27' if source == 'published_at' else '47 datasets'}
    _, _, notes = run(ctx)
    assert notes == []
    assert len(ctx.beta.calls) == 1


def test_previous_synthesis_is_not_grounding_source(context):
    ctx = context
    ctx.beta.output = [{**OUTPUT, 'synthesis': '47 datasets'}, OUTPUT]
    result = ctx.llm.synthesize(ctx.topic, [ctx.item], ctx.sig, '47 datasets', 'claude-opus-5-5')
    assert result.synthesis == OUTPUT['synthesis']
    assert '47 datasets' in ctx.beta.calls[0]['messages'][0]['content']
    assert len(ctx.beta.calls) == 2


@pytest.mark.parametrize('backfill,over_ceiling,override', [
    (False, False, None), (True, False, None), (False, True, None),
    (True, False, 'claude-opus-5-5'), (False, False, 'claude-haiku-5-5'),
    (True, True, 'claude-opus-5-5'),
])
def test_top_forty_uses_synthesis_tiers(context, backfill, over_ceiling, override):
    ctx = context
    if over_ceiling:
        ctx.budget.record('claude-opus-5-5', 20_000_000, 0)
    ranked = [(ctx.topic.model_copy(deep=True, update={'slug': str(i)}), ctx.sig, ctx.scores)
              for i in range(40)]
    topics, model, notes = synthesize_top(
        ranked, {row[0].slug: [ctx.item] for row in ranked}, ctx.llm, ctx.budget,
        load_scoring(), TODAY, backfill=backfill, model=override,
    )
    featured = 'claude-haiku-5-5' if over_ceiling else override or ('claude-haiku-5-5' if backfill else 'claude-opus-5-5')
    assert model == featured
    assert [topic.synthesis_model for topic in topics] == [featured] * 5 + [('claude-haiku-5-5' if backfill or over_ceiling or override else 'claude-sonnet-5-5')] * 15 + ['claude-haiku-5-5'] * 20
    assert all(topic.headline and topic.summary and topic.label and topic.synthesis for topic in topics)
    assert notes == []


def test_skipping_cached_topics_preserves_rank_tiers(context):
    ctx = context
    cfg = load_scoring().model_copy(update={'featured_n': 2})
    ranked = [(ctx.topic.model_copy(deep=True, update={'slug': str(i)}), ctx.sig, ctx.scores)
              for i in range(4)]
    before = [row[0].model_dump() for row in ranked[:2]]
    topics, model, _ = synthesize_top(
        ranked, {row[0].slug: [ctx.item] for row in ranked}, ctx.llm, ctx.budget,
        cfg, TODAY, backfill=False, skip_slugs={'0', '1'},
    )
    assert model == 'claude-opus-5-5'
    assert [topic.model_dump() for topic in topics[:2]] == before
    assert len(ctx.beta.calls) == 2
    assert ctx.plain.calls == []


@pytest.mark.parametrize('rank,model', [(1, 'opus'), (5, 'opus'), (6, 'sonnet'),
                                        (20, 'sonnet'), (21, 'haiku'), (40, 'haiku')])
def test_tier_model_by_rank(rank, model):
    assert tier_model(rank, load_scoring(), False, False) == f'claude-{model}-5-5'


def test_tier_model_backfill_and_ceiling_override():
    cfg = load_scoring()
    for rank in range(1, 41):
        assert tier_model(rank, cfg, True, False) == 'claude-haiku-5-5'
        assert tier_model(rank, cfg, False, True) == 'claude-haiku-5-5'
    cfg.backfill_synthesis_model = 'claude-sonnet-5-5'
    assert tier_model(1, cfg, True, False) == 'claude-sonnet-5-5'
    assert tier_model(1, cfg, True, True) == 'claude-haiku-5-5'


def test_sonnet_uses_sdk_beta_fallback_with_opus_limits(context):
    import inspect
    from anthropic.resources.beta.messages import Messages

    ctx = context
    ctx.llm.synthesize(ctx.topic, [ctx.item], ctx.sig, None, 'claude-sonnet-5-5')
    call = ctx.beta.calls[0]
    inspect.signature(Messages.parse).bind(None, **call)
    assert call['fallbacks'] == 'default'
    assert call['betas'] == ['server-side-fallback-2026-07-01']
    assert call['max_tokens'] == 4096
    assert call['output_config'] == {'effort': 'high'}
    assert ctx.plain.calls == []
    assert ctx.budget.month_spend_usd() == pytest.approx(0.0004)


def test_synthesize_top_parallel_preserves_order_and_models(context, caplog):
    from time import perf_counter, sleep

    ctx = context
    ranked = [(ctx.topic.model_copy(deep=True, update={
        'slug': str(i), 'item_one_liners': {'older:item': 'Retained'},
    }), ctx.sig, ctx.scores) for i in range(40)]
    calls = {}

    def synthesize(topic, items, signals, previous, model, *, on_repeated_429=None):
        sleep(0.05)
        calls[topic.slug] = model
        return Synthesis(**{**OUTPUT, 'headline': topic.slug,
                            'item_one_liners': {ctx.item.id: topic.slug}})

    caplog.set_level('INFO', logger='pipeline.synthesize')
    start = perf_counter()
    topics, model, notes = synthesize_top(
        ranked, {row[0].slug: [ctx.item] for row in ranked}, SimpleNamespace(synthesize=synthesize),
        ctx.budget, load_scoring(), TODAY, backfill=False,
    )
    assert perf_counter() - start < 1.2  # Sequential calls alone take two seconds.
    assert [topic.slug for topic in topics] == [str(i) for i in range(40)]
    expected = ['claude-opus-5-5'] * 5 + ['claude-sonnet-5-5'] * 15 + ['claude-haiku-5-5'] * 20
    assert [calls[topic.slug] for topic in topics] == expected
    assert [topic.synthesis_model for topic in topics] == expected
    assert model == expected[0] and notes == []
    for topic in topics:
        assert topic.headline == topic.slug
        assert topic.item_one_liners == {'older:item': 'Retained', ctx.item.id: topic.slug}
    assert f'stage=synthesize event=complete date={TODAY} workers=12 elapsed=' in caplog.text


def test_parallel_fallback_notes_follow_rank(context):
    from threading import Event

    ctx = context
    second_finished = Event()
    ranked = [(ctx.topic.model_copy(deep=True, update={'slug': slug}), ctx.sig, ctx.scores)
              for slug in ('z-first', 'a-second')]

    def synthesize(topic, *args, **kwargs):
        if topic.slug == 'z-first':
            assert second_finished.wait(2)
        else:
            second_finished.set()
        return None

    topics, _, notes = synthesize_top(
        ranked, {row[0].slug: [ctx.item] for row in ranked}, SimpleNamespace(synthesize=synthesize),
        ctx.budget, load_scoring(), TODAY, backfill=False,
    )
    assert notes == ['synthesis-fallback:z-first', 'synthesis-fallback:a-second']
    assert all(topic.headline == ctx.item.title and topic.summary == ctx.item.summary for topic in topics)


@pytest.mark.parametrize('workers', [1, 6])
def test_synthesize_top_throttles_after_repeated_429(context, monkeypatch, caplog, workers):
    from collections import Counter
    from threading import Barrier, Lock
    from time import sleep

    ctx = context
    cfg = load_scoring().model_copy(update={'synthesis_workers': workers})
    monkeypatch.setattr('pipeline.llm.time.sleep', lambda _: None)
    caplog.set_level('INFO', logger='pipeline.synthesize')
    # Reusing the LLM on the next day must restore the configured concurrency.
    for day in (TODAY, TODAY + timedelta(days=1)):
        barrier, lock = Barrier(workers), Lock()
        attempts, active, peaks, later_starts = Counter(), 0, [], []

        def create(**kwargs):
            nonlocal active
            prompt = kwargs['messages'][0]['content']
            with lock:
                index = list(attempts).index(prompt) if prompt in attempts else len(attempts)
                attempts[prompt] += 1
                attempt = attempts[prompt]
                active += 1
                peaks.append(active)
                if index >= workers:
                    later_starts.append(active)
            try:
                if index < workers and attempt == 1:
                    barrier.wait(timeout=2)
                if index == 0 and attempt <= 2:
                    raise anthropic.APIStatusError('rate limited', response=httpx.Response(
                        429, request=httpx.Request('POST', 'https://example.org/messages'),
                    ), body=None)
                sleep(0.03)
                return SimpleNamespace(stop_reason='end_turn', content=[SimpleNamespace(type='text', text=json.dumps(OUTPUT))],
                                       usage=SimpleNamespace(input_tokens=100, output_tokens=20))
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(ctx.plain, 'create', create)
        ranked = [(ctx.topic.model_copy(deep=True, update={'slug': str(i), 'label': f'Topic {i}'}),
                   ctx.sig, ctx.scores) for i in range(18)]
        topics, _, notes = synthesize_top(
            ranked, {row[0].slug: [ctx.item] for row in ranked}, ctx.llm, ctx.budget,
            cfg, day, backfill=True,
        )
        reduced = max(1, workers // 2)
        assert max(peaks) == workers
        assert later_starts and max(later_starts) <= reduced
        assert sorted(attempts.values()) == [1] * 17 + [3]
        assert len(topics) == 18 and notes == []
        assert all(topic.synthesis == OUTPUT['synthesis'] for topic in topics)
        assert f'stage=synthesize event=throttled workers={reduced} date={day}' in caplog.text
        assert f'date={day} workers={reduced} elapsed=' in caplog.text
    assert caplog.text.count('event=throttled') == 2


@pytest.mark.parametrize('statuses,notifications', [([429, 500, 429], 0), ([429, 429], 1)])
def test_repeated_429_notification_requires_consecutive_errors(context, monkeypatch, statuses, notifications):
    ctx = context
    responses = iter(statuses + [200])
    notified = []

    def create(**kwargs):
        status = next(responses)
        if status != 200:
            raise anthropic.APIStatusError('failure', response=httpx.Response(
                status, request=httpx.Request('POST', 'https://example.org/messages'),
            ), body=None)
        return SimpleNamespace(stop_reason='end_turn', content=[SimpleNamespace(type='text', text=json.dumps(OUTPUT))],
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20))

    monkeypatch.setattr(ctx.plain, 'create', create)
    monkeypatch.setattr('pipeline.llm.time.sleep', lambda _: None)
    result = ctx.llm.synthesize(ctx.topic, [ctx.item], ctx.sig, None, 'claude-haiku-5-5',
                                on_repeated_429=lambda: notified.append(True))
    assert result is not None
    assert len(notified) == notifications


@pytest.mark.parametrize('label', ['Mechanisms Viral', 'Untitled Topic'])
def test_synthesis_fallback_uses_top_item_title(context, label):
    ctx = context
    ctx.topic.label = label
    ctx.beta.stop_reason = 'refusal'
    published = ctx.item.model_copy(update={
        'id': 'pubmed:paper', 'type': 'published', 'published_at': TODAY - timedelta(days=10),
        'title': 'A specific published finding', 'summary': 'Published enrichment.',
    })
    older = published.model_copy(update={'id': 'pubmed:older', 'published_at': TODAY - timedelta(days=11)})
    synthesize_top([(ctx.topic, ctx.sig, ctx.scores)],
                   {ctx.topic.slug: [ctx.item, older, published]}, ctx.llm, ctx.budget,
                   load_scoring(), TODAY, backfill=False)
    assert ctx.topic.headline == published.title
    assert ctx.topic.headline not in {label, 'Untitled Topic'}
    assert ctx.topic.summary == published.summary


@pytest.mark.parametrize('title, summary, metadata, expected_headline, expected_summary', [
    ('두 추정량의 비교', '두 추정량의 오차를 비교했다.', {'language': 'kor'},
     'English summary unavailable', 'Open the supporting work to read the original publication.'),
    ('두 추정량의 비교', 'The study compared two estimators.', {'abstract_language': 'en'},
     'Research summary', 'The study compared two estimators.'),
    ('A comparison of two estimators', '두 추정량의 오차를 비교했다.', {'language': 'en'},
     'A comparison of two estimators', 'Open the supporting work to read the original publication.'),
])
def test_unavailable_synthesis_keeps_the_original_title_in_the_evidence(
    context, title, summary, metadata, expected_headline, expected_summary,
):
    ctx = context
    ctx.item.title = title
    ctx.item.summary = summary
    ctx.item.metadata = metadata
    ctx.beta.stop_reason = 'refusal'
    _, _, notes = run(ctx)
    assert ctx.topic.headline == expected_headline
    assert ctx.topic.summary == expected_summary
    assert ctx.item.title == title
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']


@pytest.mark.parametrize('length', [90, 91, 120])
def test_synthesis_headline_kept_up_to_120(length):
    headline = 'h' * length
    assert Synthesis(**{**OUTPUT, 'headline': headline}).headline == headline


@pytest.mark.parametrize('length', [160, 161, 220])
def test_synthesis_summary_kept_up_to_220(length):
    summary = 's' * length
    assert Synthesis(**{**OUTPUT, 'summary': summary}).summary == summary


@pytest.mark.parametrize('enabled,kind', [(False, 'preprint'), (True, 'code'), (True, 'industry')])
def test_plain_synthesis_for_pilots_and_non_papers(context, enabled, kind):
    context.llm.structured_findings = enabled
    context.item.type = kind
    assert not run(context)[2]
    call, = context.beta.calls
    assert call['output_format'].model_json_schema()['properties']['synthesis']['type'] == 'string'
    assert 'Return an array' not in call['messages'][0]['content']


def test_rejected_finding_schema_uses_plain_synthesis_once(context, monkeypatch):
    from unittest.mock import Mock

    ctx = context
    error = anthropic.APIStatusError('Invalid output schema', response=httpx.Response(
        400, request=httpx.Request('POST', 'https://example.org/messages'),
    ), body=None)
    parse = Mock(side_effect=[error, FakeMessages().parse(output_format=Synthesis)])
    monkeypatch.setattr(ctx.beta, 'parse', parse)
    assert not run(ctx)[2]
    first, second = [call.kwargs for call in parse.call_args_list]
    assert first['output_format'].model_json_schema()['properties']['synthesis']['type'] == 'array'
    assert second['output_format'].model_json_schema()['properties']['synthesis']['type'] == 'string'
    assert 'Return an array' not in second['messages'][0]['content']
    assert ctx.topic.synthesis == OUTPUT['synthesis'] and not ctx.topic.findings
    assert ctx.topic.slug not in ctx.llm.fallback_reasons


def test_findings_use_only_numbered_input_papers_in_one_call(context):
    ctx = context
    other = ctx.item.model_copy(update={'id': 'arxiv:other', 'abstract': 'Tested on 27 datasets.'})
    ctx.beta.output = {**OUTPUT, 'synthesis': [
        {'heading': '  Larger  benchmark ', 'body': 'Results on 27 datasets.', 'papers': [2, 2]},
        {'heading': 'A shared method', 'body': 'The studies share a method.', 'papers': [1, 2]},
    ]}
    synthesize_top([(ctx.topic, ctx.sig, ctx.scores)], {ctx.topic.slug: [ctx.item, other]},
                   ctx.llm, ctx.budget, load_scoring(), TODAY, backfill=False)
    assert len(ctx.beta.calls) == 1
    prompt = ctx.beta.calls[0]['messages'][0]['content']
    assert '1 | biorxiv:paper |' in prompt and '2 | arxiv:other |' in prompt
    assert ctx.topic.synthesis == 'Results on 27 datasets.\n\nThe studies share a method.'
    assert ctx.topic.findings[0].heading == 'Larger benchmark'
    assert [f.item_ids for f in ctx.topic.findings] == [[other.id], [ctx.item.id, other.id]]
    assert Topic.model_validate_json(ctx.topic.model_dump_json()) == ctx.topic
    ctx.beta.output = OUTPUT
    run(ctx)
    assert 'findings' not in ctx.topic.model_dump()


@pytest.mark.parametrize('heading,papers', [
    ('Bad index', [-1]), ('Zero', [0]), ('Unknown', [2]), ('Mixed', [1, 2]), ('No sources', []),
    (' ', [1]), ('x' * 101, [1]), ('Studied 447 datasets', [1]), ('See arXiv:2401.76543', [1]),
])
def test_invalid_heading_or_reference_keeps_checked_prose(context, heading, papers):
    ctx = context
    ctx.beta.output = {**OUTPUT, 'synthesis': [{'heading': heading, 'body': 'Checked prose.', 'papers': papers}]}
    _, _, notes = run(ctx)
    assert not notes and not ctx.topic.findings and ctx.topic.synthesis == 'Checked prose.'
    assert len(ctx.beta.calls) == 1


def test_findings_cannot_borrow_a_number_from_an_uncited_paper(context):
    ctx = context
    other = ctx.item.model_copy(update={'id': 'arxiv:other', 'abstract': 'Compared 317 cases.'})
    ctx.plain.output = {**OUTPUT, 'synthesis': [
        {'heading': 'Cohort size', 'body': 'Compared 317 cases.', 'papers': [1]},
    ]}
    result = ctx.llm.synthesize(ctx.topic, [ctx.item, other], ctx.sig, None, 'claude-haiku-5-5')
    assert result.synthesis == 'Compared 317 cases.' and not result.findings


def test_unsupported_body_retries_within_existing_limit(context):
    ctx = context
    ctx.beta.output = {**OUTPUT, 'synthesis': [
        {'heading': 'Improved results', 'body': 'Tested on 571 cases.', 'papers': [1]},
    ]}
    _, _, notes = run(ctx)
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert len(ctx.beta.calls) == 2 and not ctx.topic.findings


@pytest.mark.parametrize('response', [[], [{'heading': 'Empty', 'body': '  ', 'papers': [1]}],
                                      [{'heading': 'Missing body', 'papers': [1]}]])
def test_empty_findings_use_existing_fallback(context, response):
    context.beta.output = {**OUTPUT, 'synthesis': response}
    assert run(context)[2] == [f'synthesis-fallback:{context.topic.slug}']


@pytest.mark.parametrize('model', ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5'])
def test_sdk_parses_structured_findings_without_network(context, model):
    import httpx2

    ctx = context
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        text = json.dumps({**OUTPUT, 'synthesis': [
            {'heading': 'Shared inputs', 'body': 'The studies shared inputs.', 'papers': [1]},
        ]})
        return httpx2.Response(200, json={
            'id': 'msg_test', 'role': 'assistant', 'type': 'message', 'model': model, 'stop_reason': 'end_turn',
            'stop_sequence': None, 'content': [{'type': 'text', 'text': text}],
            'usage': {'input_tokens': 123, 'output_tokens': 45},
        })

    with httpx2.Client(transport=httpx2.MockTransport(handle)) as client:
        llm = LLM(anthropic.Anthropic(api_key='test', http_client=client), ctx.budget)
        result = llm.synthesize(ctx.topic, [ctx.item], ctx.sig, None, model)
    assert len(requests) == 1 and requests[0]['model'] == model
    schema = requests[0]['output_config']['format']['schema']
    assert schema['properties']['synthesis']['type'] == 'array'
    assert result.findings[0].item_ids == [ctx.item.id]
    assert ctx.budget.usage()[model] == {'input_tokens': 123, 'output_tokens': 45}


@pytest.mark.parametrize('stop,text', [
    ('max_tokens', None),
    ('max_tokens', '{"label":"partial'),
    ('end_turn', '{"synthesis":['),
    ('end_turn', json.dumps({**OUTPUT, 'synthesis': []})),
    ('end_turn', json.dumps({**OUTPUT, 'synthesis': [{'heading': 'Result', 'body': 'Text.', 'papers': ['1']}]})),
    ('end_turn', None),
])
@pytest.mark.parametrize('recover', [True, False])
def test_haiku_retries_incomplete_findings_once_and_counts_both_responses(context, stop, text, recover):
    import httpx2

    ctx = context
    calls = []
    model = 'claude-haiku-5-5'
    complete = json.dumps({**OUTPUT, 'synthesis': [
        {'heading': 'A shared method', 'body': 'The studies shared a method.', 'papers': [1]},
    ]})

    def handle(request):
        calls.append(json.loads(request.content))
        success = len(calls) == 2 and recover
        content = [{'type': 'thinking', 'thinking': '...', 'signature': 'test'}]
        if text or success:
            content.append({'type': 'text', 'text': complete if success else text})
        return httpx2.Response(200, json={
            'id': 'msg_test', 'role': 'assistant', 'type': 'message', 'model': model,
            'stop_reason': 'end_turn' if success else stop, 'stop_sequence': None, 'content': content,
            'usage': {'input_tokens': 123, 'output_tokens': 4096 if len(calls) == 1 else 300},
        })

    with httpx2.Client(transport=httpx2.MockTransport(handle)) as client:
        ctx.llm = LLM(anthropic.Anthropic(api_key='test', http_client=client), ctx.budget)
        _, _, notes = run(ctx, backfill=True)
    assert [c['max_tokens'] for c in calls] == [4096, 8192]
    assert [c['output_config']['effort'] for c in calls] == ['medium', 'low']
    assert all(c['model'] == model for c in calls)
    assert calls[0]['output_config']['format'] == calls[1]['output_config']['format']
    assert 'at most two findings' in calls[1]['messages'][0]['content']
    assert ctx.budget.usage()[model] == {'input_tokens': 246, 'output_tokens': 4396}
    if recover:
        assert not notes and ctx.topic.slug not in ctx.llm.fallback_reasons
        assert ctx.topic.findings[0].item_ids == [ctx.item.id]
    else:
        assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
        assert not ctx.topic.findings and ctx.topic.synthesis is None


def test_haiku_output_recovery_shares_the_grounding_retry(context):
    ctx = context
    ctx.plain.output = [{**OUTPUT, 'synthesis': [{}]}, {**OUTPUT, 'synthesis': [
        {'heading': 'A shared method', 'body': 'The studies used 571 datasets.', 'papers': [1]},
    ]}]
    _, _, notes = run(ctx, backfill=True)
    assert len(ctx.plain.calls) == 2
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert ctx.llm.fallback_reasons[ctx.topic.slug] == 'grounding'


def openai_response(*, body='Inputs were shared.', status='completed', refuse=False):
    output = {**OUTPUT, 'synthesis': [{'heading': 'Shared inputs', 'body': body, 'papers': [1]}],
              'item_one_liners': [{'id': 'biorxiv:paper', 'text': 'Better summary.'},
                                  {'id': 'biorxiv:elsewhere', 'text': 'Not in this issue.'}]}
    block = {'type': 'refusal', 'refusal': 'Declined.'} if refuse else {'type': 'output_text', 'text': json.dumps(output)}
    return httpx.Response(200, json={
        'status': status, 'incomplete_details': {'reason': 'max_output_tokens'} if status == 'incomplete' else None,
        'output': [{'type': 'reasoning'}, {'type': 'message', 'content': [block]}],
        'usage': {'input_tokens': 200, 'output_tokens': 100},
    })


@pytest.fixture
def openai_context(context):
    from pipeline.openai_synthesis import OpenAISynthesis

    ctx = context
    ctx.requests = []
    ctx.responses = []

    def handle(request):
        assert request.url == 'https://api.openai.com/v1/responses'
        assert request.headers['Authorization'] == 'Bearer test'
        ctx.requests.append(json.loads(request.content))
        return ctx.responses.pop(0) if ctx.responses else openai_response()

    ctx.llm.openai = OpenAISynthesis('test', transport=httpx.MockTransport(handle))
    yield ctx
    ctx.llm.openai.client.close()


def test_openai_synthesis_uses_all_ranks_and_checks_sources(openai_context, caplog):
    caplog.set_level('INFO', logger='pipeline.synthesize')
    ctx = openai_context
    ranked = [(ctx.topic.model_copy(deep=True, update={'slug': f'topic-{i}'}), ctx.sig, ctx.scores) for i in range(40)]
    topics, model, notes = synthesize_top(ranked, {t.slug: [ctx.item] for t, _, _ in ranked},
                                          ctx.llm, ctx.budget, load_scoring(), TODAY, backfill=False)
    assert not notes and model == 'gpt-6.2-sol'
    expected = ['gpt-6.2-sol'] * 3 + ['gpt-6.1-terra'] * 37
    assert [topic.synthesis_model for topic in topics] == expected
    assert sorted(request['model'] for request in ctx.requests) == sorted(expected)
    assert "'gpt-6.2-sol': 3" in caplog.text and "'gpt-6.1-terra': 37" in caplog.text
    assert len(ctx.requests) == len(topics) == 40 and not ctx.plain.calls and not ctx.beta.calls
    for request in ctx.requests:
        assert request['store'] is False
        assert request['reasoning'] == {'effort': 'medium'}
        fmt = request['text']['format']
        assert fmt['type'] == 'json_schema' and fmt['strict']
        schema = fmt['schema']
        assert schema['properties']['synthesis']['type'] == 'array'
        for obj in [schema, *schema['$defs'].values(), schema['properties']['item_one_liners']['items']]:
            assert set(obj['required']) == set(obj['properties']) and obj['additionalProperties'] is False
    for topic in topics:
        assert topic.findings[0].item_ids == [ctx.item.id]
        assert topic.item_one_liners == {ctx.item.id: 'Better summary.'}
    assert ctx.budget.month_spend_usd() == pytest.approx(3 * 0.0014 + 37 * 0.0007)


def test_sol_rate_limit_does_not_disable_terra_or_move_cached_ranks(openai_context):
    ctx = openai_context
    ctx.responses = [httpx.Response(429)]
    assert run(ctx)[1] == 'claude-opus-5-5'
    ranked = [(ctx.topic.model_copy(deep=True, update={'slug': str(i)}), ctx.sig, ctx.scores) for i in range(1, 5)]
    topics, _, notes = synthesize_top(ranked, {t.slug: [ctx.item] for t, _, _ in ranked},
                                      ctx.llm, ctx.budget, load_scoring(), TODAY,
                                      backfill=False, skip_slugs={'1', '2'})
    assert not notes
    assert [r['model'] for r in ctx.requests] == ['gpt-6.2-sol', 'gpt-6.1-terra']
    assert [t.synthesis_model for t in topics[2:]] == ['claude-opus-5-5', 'gpt-6.1-terra']


@pytest.mark.parametrize('override', ['gpt-6-luna', 'gpt-6.2-sol', 'gpt-6.1-terra'])
def test_explicit_gpt6_model_applies_to_every_rank(openai_context, override):
    ctx = openai_context
    ranked = [(ctx.topic.model_copy(deep=True, update={'slug': str(i)}), ctx.sig, ctx.scores) for i in range(4)]
    topics, model, notes = synthesize_top(ranked, {t.slug: [ctx.item] for t, _, _ in ranked},
                                          ctx.llm, ctx.budget, load_scoring(), TODAY,
                                          backfill=False, model=override)
    assert not notes and model == override
    assert all(topic.synthesis_model == override for topic in topics)
    assert [r['model'] for r in ctx.requests] == [override] * 4


def test_explicit_mini_uses_previous_request_and_price_at_every_rank(openai_context):
    ctx = openai_context
    ranked = [(ctx.topic.model_copy(deep=True, update={'slug': f'topic-{i}'}), ctx.sig, ctx.scores) for i in range(6)]
    topics, model, notes = synthesize_top(ranked, {t.slug: [ctx.item] for t, _, _ in ranked},
                                          ctx.llm, ctx.budget, load_scoring(), TODAY,
                                          backfill=False, model='gpt-5.4-mini')
    assert model == 'gpt-5.4-mini' and not notes
    assert len(ctx.requests) == 6
    assert all(t.synthesis_model == model for t in topics)
    assert all(r['model'] == model and 'reasoning' not in r for r in ctx.requests)
    assert ctx.budget.month_spend_usd() == pytest.approx(6 * 0.0006)
    assert set(ctx.budget.usage()) == {model}


@pytest.mark.parametrize('status', [401, 403, 429, 503])
def test_openai_service_failure_returns_to_rank_model(openai_context, status, caplog):
    ctx = openai_context
    ctx.responses = [httpx.Response(status, text='sensitive error text')]
    topics, model, notes = run(ctx)
    assert not notes and model == topics[0].synthesis_model == 'claude-opus-5-5'
    assert len(ctx.beta.calls) == 1 and len(ctx.requests) == 1
    assert 'sensitive error text' not in caplog.text
    if status != 503:
        run(ctx)
        assert len(ctx.requests) == 1 and len(ctx.beta.calls) == 2


@pytest.mark.parametrize('case', ['grounding', 'incomplete', 'invalid', 'refusal'])
def test_openai_feedback_and_refusals(openai_context, case):
    ctx = openai_context
    ctx.responses = [{
        'grounding': openai_response(body='Compared 9874 samples.'),
        'incomplete': openai_response(status='incomplete'),
        'invalid': httpx.Response(200, json={}),
        'refusal': openai_response(refuse=True),
    }[case]]
    topics, _, notes = run(ctx)
    assert not ctx.beta.calls and not ctx.plain.calls
    if case == 'refusal':
        assert notes and len(ctx.requests) == 1 and not topics[0].findings
    else:
        assert not notes and len(ctx.requests) == 2 and topics[0].findings
        if case == 'incomplete':
            assert ctx.requests[-1]['max_output_tokens'] == 8192
        if case == 'grounding':
            assert '9874' in ctx.requests[-1]['input']
    assert ctx.budget.usage()['gpt-6.2-sol']['output_tokens'] == (200 if case in {'grounding', 'incomplete'} else 100)


def test_openai_check_cannot_substitute_another_provider(openai_context):
    ctx = openai_context
    ctx.llm.client = None
    ctx.responses = [httpx.Response(403)]
    _, _, notes = run(ctx)
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert len(ctx.requests) == 1


def test_openai_skipped_during_backfill(openai_context):
    ctx = openai_context
    assert run(ctx, backfill=True)[1] == 'claude-haiku-5-5'
    assert not ctx.requests


def test_openai_skipped_over_monthly_ceiling(openai_context):
    ctx = openai_context
    ctx.budget.record('claude-opus-5-5', 20_000_000, 0)
    assert run(ctx)[1] == 'claude-haiku-5-5'
    assert not ctx.requests and len(ctx.plain.calls) == 1


def test_manual_openai_failure_leaves_saved_summary_untouched(openai_context):
    ctx = openai_context
    ctx.topic.synthesis = 'Saved summary.'
    ctx.responses = [httpx.Response(401)]
    with pytest.raises(RuntimeError, match='No summaries were replaced'):
        synthesize_top([(ctx.topic, ctx.sig, ctx.scores)], {ctx.topic.slug: [ctx.item]},
                       ctx.llm, ctx.budget, load_scoring(), TODAY, backfill=False, model='gpt-6-luna')
    assert ctx.topic.synthesis == 'Saved summary.'
    assert not ctx.plain.calls and not ctx.beta.calls


def test_explicit_openai_model_requires_a_key(context):
    ctx = context
    with pytest.raises(ValueError, match='OPENAI_API_KEY'):
        synthesize_top([(ctx.topic, ctx.sig, ctx.scores)], {ctx.topic.slug: [ctx.item]},
                       ctx.llm, ctx.budget, load_scoring(), TODAY, backfill=False, model='gpt-6-luna')


@pytest.mark.parametrize('body', [
    'The method outperformed 4 other strategies.',
    'The supplied summary does not describe a clinical evaluation.',
])
def test_gpt6_retries_comparison_counts_and_editorial_asides(openai_context, body):
    ctx = openai_context
    ctx.item.summary = 'Compares four strategies for this task.'
    ctx.responses = [openai_response(body=body), openai_response(body='Among four strategies, one performed best.')]
    topics, _, notes = run(ctx)
    assert not notes and len(ctx.requests) == 2
    assert topics[0].synthesis == 'Among four strategies, one performed best.'
    assert ctx.budget.usage()['gpt-6.2-sol']['output_tokens'] == 200


def test_gpt6_will_not_publish_a_repeated_comparison_error(openai_context):
    ctx = openai_context
    ctx.item.summary = 'Compared 4 modeling approaches.'
    ctx.responses = [openai_response(body='Better than four approaches.') for _ in range(2)]
    topics, _, notes = run(ctx)
    assert notes == [f'synthesis-fallback:{ctx.topic.slug}']
    assert len(ctx.requests) == 2 and not topics[0].findings
    assert ctx.llm.fallback_reasons[ctx.topic.slug] == 'editorial_check'
