import json
import logging
import random
import re
import time
import unicodedata
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, create_model, field_validator
from pydantic.json_schema import SkipJsonSchema

from pipeline import grounding
from pipeline.budget import Budget
from pipeline.config import Taxonomy
from pipeline.models import Finding, Item, Signals, Topic
from pipeline.openai_synthesis import GPT6_MODELS, MODELS as OPENAI_MODELS, OpenAISynthesis, ResponseError


logger = logging.getLogger(__name__)
ENRICHMENT_MODEL = 'claude-haiku-5-5'


def _validation_reason(error: ValidationError) -> str:
    location = '.'.join(str(part) for part in error.errors()[0]['loc']) or 'root'
    return f'validation:{location}'


def _refusal_reason(message) -> str:
    category = getattr(getattr(message, 'stop_details', None), 'category', None)
    return f'refusal:{category or "none"}'


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    prefix = text[:limit - 1]
    if not text[limit - 1].isspace() and not prefix[-1].isspace():
        prefix = prefix.rsplit(maxsplit=1)[0]
    return prefix.rstrip() + '…'


class Enrichment(BaseModel):
    model_config = ConfigDict(extra='forbid')

    summary: str
    primary: str
    secondary: list[str]
    relevant: bool

    @field_validator('summary')
    @classmethod
    def shorten_summary(cls, value: str) -> str:
        return truncate(value, 160)


class _SynthesisFields(BaseModel):
    label: str
    headline: str
    summary: str
    item_one_liners: dict[str, str] = {}

    @field_validator('label')
    @classmethod
    def clean_label(cls, value: str) -> str:
        label = ' '.join(re.sub(r'[^\w\s]|_', ' ', value).split()[:5]).title()
        if not label:
            raise ValueError('label must contain words')
        return label


class _SynthesisDraft(_SynthesisFields):
    synthesis: str


class _FindingDraft(BaseModel):
    heading: str
    body: str
    papers: list[StrictInt]


class _GroupedDraft(_SynthesisFields):
    # Request sections from the API, but accept saved text from older responses.
    synthesis: list[_FindingDraft] | SkipJsonSchema[str]

    @field_validator('synthesis')
    @classmethod
    def require_body(cls, value):
        if isinstance(value, list) and (not value or any(not section.body.strip() for section in value)):
            raise ValueError('Each finding needs a body')
        return value


class Synthesis(_SynthesisDraft):
    findings: list[Finding] = Field(default_factory=list)

    @field_validator('headline', 'summary')
    @classmethod
    def shorten_text(cls, value: str, info) -> str:
        # Batch/backfill parsing keeps truncation because it cannot re-ask inline.
        return truncate(value, 120 if info.field_name == 'headline' else 220)


def _arxiv_ids(items: list[Item]) -> set[str]:
    return {value.lower() for item in items if item.source == 'arxiv'
            for value in (item.id.removeprefix('arxiv:'), item.url.rsplit('/', 1)[-1])}


def _citations(items: list[Item]) -> set[str]:
    return _arxiv_ids(items) | {doi.lower() for item in items for doi in (item.doi, item.published_doi) if doi}


def _findings(sections: list[_FindingDraft], items: list[Item]) -> list[Finding]:
    if not 1 <= len(sections) <= 3:
        return []
    findings = []
    seen = set()
    for section in sections:
        heading = ' '.join(section.heading.split())
        body = section.body.strip()
        if (not heading or len(heading) > 100 or not body or heading.casefold() in seen
                or not section.papers or any(i < 1 or i > len(items) for i in section.papers)):
            return []
        seen.add(heading.casefold())
        papers = [items[i - 1] for i in dict.fromkeys(section.papers)]
        if any(paper.type not in {'published', 'preprint'} for paper in papers):
            return []
        allowed = _citations(papers)
        claims, missing = grounding.check_citations(f'{heading}\n{body}', allowed)
        evidence = '\n'.join(text for p in papers for text in (p.title, p.summary or '', p.abstract))
        evidence, _ = grounding.check_citations(evidence, allowed)
        if missing or grounding.unsupported(claims, evidence):
            return []
        findings.append(Finding(heading=heading, body=body, item_ids=[paper.id for paper in papers]))
    return findings


class CohesionEvidence(BaseModel):
    paper: int
    quote: str


class CohesionGroup(BaseModel):
    topic: str
    evidence: list[CohesionEvidence]


class CohesionReview(BaseModel):
    groups: list[CohesionGroup]


class ReportedOutput(CohesionEvidence):
    result: str


class ComparisonGroup(BaseModel):
    topic: str
    papers: list[int]


class ResultComparison(BaseModel):
    observable: str = Field(description='A concrete observable, evaluated detection task or theoretical result to test across these papers.')
    results: list[ReportedOutput]
    groups: list[ComparisonGroup]


def shared_byline_note(items: list[Item]) -> str:
    credits = {}
    for number, item in enumerate(items, 1):
        for author in item.authors:
            name = ' '.join(unicodedata.normalize('NFC', author).casefold().split())
            if name:
                credits.setdefault(name, set()).add(number)
    groups = sorted({tuple(sorted(papers)) for papers in credits.values() if len(papers) > 1})
    if not groups:
        return ''
    references = [[{'paper': n, 'id': items[n - 1].id} for n in group] for group in groups]
    return ('\n\nThese papers share a credited author name. Check for companion studies or common data '
            'before describing independent replication. The byline alone establishes only a name match.\n'
            + json.dumps(references))


def _output_model(taxonomy: Taxonomy) -> type[Enrichment]:
    slugs = taxonomy.slugs()
    return create_model(
        'TaxonomyEnrichment', __base__=Enrichment,
        primary=(str, Field(json_schema_extra={'enum': slugs})),
        secondary=(list[str], Field(json_schema_extra={
            'items': {'type': 'string', 'enum': slugs},
        })),
    )


def _messages(item: Item, taxonomy: Taxonomy, hints: list[str]) -> list[dict]:
    template = Path(__file__).with_name('prompts').joinpath('enrich.md').read_text(encoding='utf-8')
    source = {'title': item.title, 'abstract': item.abstract}
    if 'description_source' in item.metadata:
        source['publication type'] = item.metadata['publication_type']
        source['description source'] = item.metadata['description_source']
    if item.source == 'europepmc':
        source['indexed publication types'] = item.metadata.get('publication_types', [])
        source['linked corrections'] = item.metadata.get('correction_links', [])
    prompt = template.format(
        field=taxonomy.label, relevance=taxonomy.relevance,
        categories='\n'.join(f'{c.slug}: {c.label} — {c.covers}' for c in taxonomy.categories),
        hints=json.dumps(hints, ensure_ascii=False),
        item=json.dumps(source, ensure_ascii=False),
    )
    return [{'role': 'user', 'content': prompt}]


def enrichment_key(item: Item, taxonomy: Taxonomy, hints: list[str]) -> str:
    request = ['classification-v1', ENRICHMENT_MODEL, 'low', taxonomy.domain, item.id,
               _messages(item, taxonomy, hints)]
    return sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _validate_categories(result: Enrichment | None, taxonomy: Taxonomy) -> Enrichment | None:
    if result is None or result.primary not in taxonomy.slugs():
        return None
    return result.model_copy(update={
        'secondary': [slug for slug in result.secondary if slug in taxonomy.slugs()][:2],
    })


class LLM:
    def __init__(self, client: anthropic.Anthropic, budget: Budget, *, field: str = 'computational biology',
                 synthesis_guidance: str = '', structured_findings: bool = True,
                 openai: OpenAISynthesis | None = None):
        # Own retries here so the SDK does not multiply attempts or retry other statuses.
        self.client = client.with_options(max_retries=0) if isinstance(client, anthropic.Anthropic) else client
        self.budget = budget
        self.field = field
        self.synthesis_guidance = synthesis_guidance
        self.structured_findings = structured_findings
        self.openai = openai
        self.fallback_reasons: dict[str, str] = {}

    def _failure(self, entity_id: str, reason: str, detail: str | None = None) -> None:
        self.fallback_reasons[entity_id] = reason
        if detail is None:
            logger.warning('llm_fallback id=%s reason=%s', entity_id, reason)
        else:
            logger.warning('llm_fallback id=%s reason=%s detail=%s', entity_id, reason, detail)

    def enrich(
        self, item: Item, taxonomy: Taxonomy, hints: list[str], model: str = ENRICHMENT_MODEL,
    ) -> Enrichment | None:
        self.fallback_reasons.pop(item.id, None)
        # Adaptive thinking shares the output budget; give the single retry more room.
        for attempt in range(2):
            result = self._parse(_output_model(taxonomy), _messages(item, taxonomy, hints), model,
                                 1024 if attempt else 512, 'low', entity_id=item.id)
            validated = _validate_categories(result, taxonomy)
            if result is not None and validated is None:
                self._failure(item.id, 'validation:primary')
            reason = self.fallback_reasons.get(item.id, '')
            if validated is not None or not (reason == 'empty_output' or reason.startswith('validation:')):
                break
            if attempt == 0:
                self.fallback_reasons.pop(item.id, None)
        if validated is not None:
            self.fallback_reasons.pop(item.id, None)
            bad = grounding.unsupported(validated.summary, item.title + ' ' + item.abstract)
            if bad:
                return self._failure(item.id, 'grounding', detail=','.join(f'{v:g}' for v in bad))
        return validated

    def review_cohesion(self, prompt, items, key, *, model='claude-haiku-5-5', effort='low', compare_results=False):
        self.fallback_reasons.pop(key, None)
        result, unmatched = self._cohesion_partition(prompt, items, key, model, effort, compare_results)
        reason = self.fallback_reasons.get(key)
        if result is None and reason in {'validation:cohesion-evidence', 'validation:cohesion-membership'}:
            choices = {}
            if reason == 'validation:cohesion-membership':
                numbers = ', '.join(str(i) for i in range(1, len(items) + 1))
                correction = f'The partition omitted or repeated a paper. Use each of these numbers exactly once: {numbers}.'
                if compare_results:
                    correction += ' Also include one result and its source passage for every paper.'
            else:
                for n in unmatched:
                    item = items[n - 1]
                    sentences = re.split(r'(?<=[.!?])\s+', ' '.join(item.abstract.split()))
                    choices[n] = {f'P{n}.{i}': text for i, text in enumerate([' '.join(item.title.split()), *sentences])
                                  if len(text) >= 12}
                correction = ('For each paper below, choose a passage supporting its assignment. In the quote field '
                              'give its passage key or copy exact source text. Split off papers with a different '
                              'result. Return all papers in the partition.\n' + json.dumps(choices, ensure_ascii=False))
                if compare_results:
                    correction += '\nInclude a specific reported output with each source passage.'
            result, _ = self._cohesion_partition(prompt + '\n\n' + correction, items, key, model, effort, compare_results, choices)
        if result is not None:
            self.fallback_reasons.pop(key, None)
        return result

    def _cohesion_partition(self, prompt, items, key, model, effort, compare_results, choices=None):
        result = self._parse(ResultComparison if compare_results else CohesionReview, [{'role': 'user', 'content': prompt}], model,
                             4096, effort, entity_id=key)
        if result is None:
            return None, []
        expected = list(range(1, len(items) + 1))
        if isinstance(result, ResultComparison):
            if not result.observable.strip():
                return self._failure(key, 'validation:cohesion-group'), []
            if (sorted(e.paper for e in result.results) != expected
                    or sorted(n for g in result.groups for n in g.papers) != expected):
                return self._failure(key, 'validation:cohesion-membership'), []
            outputs = {e.paper: e for e in result.results}
            partition = [(g.topic, [outputs[n] for n in g.papers]) for g in result.groups]
        else:
            partition = [(g.topic, g.evidence) for g in result.groups]
            if sorted(e.paper for _, entries in partition for e in entries) != expected:
                return self._failure(key, 'validation:cohesion-membership'), []
        groups, unmatched = [], []
        for topic, entries in partition:
            if not topic.strip() or not entries:
                return self._failure(key, 'validation:cohesion-group'), []
            evidence = []
            for entry in entries:
                item = items[entry.paper - 1]
                passage = ' '.join(entry.quote.split())
                if choices:
                    passage = choices.get(entry.paper, {}).get(passage, passage)
                if isinstance(entry, ReportedOutput) and not entry.result.strip():
                    unmatched.append(entry.paper)
                    continue
                for field in ('title', 'abstract'):
                    source = ' '.join(getattr(item, field).split())
                    offset = source.find(passage)
                    if len(passage) >= 12 and offset >= 0:
                        anchor = {'id': item.id, 'field': field, 'start': offset, 'length': len(passage)}
                        if isinstance(entry, ReportedOutput):
                            anchor['reported_output'] = entry.result.strip()
                        evidence.append(anchor)
                        break
                else:
                    unmatched.append(entry.paper)
            groups.append({'topic': topic.strip(), 'evidence': evidence})
        if unmatched:
            return self._failure(key, 'validation:cohesion-evidence', detail=','.join(map(str, unmatched))), unmatched
        receipt = {'groups': groups}
        if isinstance(result, ResultComparison):
            receipt['observable'] = result.observable.strip()
        return receipt, []

    def synthesize(
        self, topic: Topic, items: list[Item], signals: Signals, previous: str | None, model: str,
        *, on_repeated_429: Callable[[], None] | None = None, research_question: str | None = None,
        result_passages: dict[str, str] | None = None,
    ) -> Synthesis | None:
        self.fallback_reasons.pop(topic.slug, None)
        template = Path(__file__).with_name('prompts').joinpath('synthesize.md').read_text(encoding='utf-8')
        grouped = self.structured_findings and any(i.type in {'published', 'preprint'} for i in items)
        plain = 'Write one plain text synthesis.'
        instructions = (
            'Return an array of 2–3 distinct findings, or one if only one finding is supported. '
            'Each has a short heading stating the result (under 100 characters), a self-contained body '
            'with the comparison, scope and limits, and papers listing the supporting preprint or published '
            'row numbers (starting at 1). Cite only rows supporting that finding. Use plain text without '
            'inline references. Start with the result. Avoid generic introductions and repeated headings.'
            if grouped else plain
        )
        prompt = template.format(
            one_liners=(
                'Return an array of objects with the exact listed id and improved text (160 characters maximum). '
                'Return an empty array if no replacements are needed. Preserve the meaning.'
                if model in OPENAI_MODELS else
                'Map their exact listed ids to improved one-liners of at most 160 characters each.\n'
                "Return an empty mapping if no replacements are needed; preserve the evidence's meaning."
            ),
            instructions=instructions, number_column='number | ' if grouped else '',
            field=self.field, category=topic.category, label=topic.label, signals=signals.model_dump_json(),
            items='\n'.join(
                (f'{index} | ' if grouped else '') + f'{item.id} | {item.type} | {item.published_at} | {item.title} | {item.summary or ""}'
                + (f'\nAbstract: {item.abstract}' if self.synthesis_guidance and item.abstract else '')
                + (f"\n{item.metadata['publication_type']}. Evidence: {item.metadata['description_source']}. "
                   f"Credited contributors: {', '.join(item.authors)}. "
                   f"Venue: {item.metadata.get('journal') or item.metadata.get('imprint')}. Issue: {item.metadata.get('issue') or 'unspecified'}."
                   if 'description_source' in item.metadata else '')
                + (f"\nIndexed publication types: {', '.join(item.metadata.get('publication_types', []))}."
                   f" Linked corrections: {', '.join(item.metadata.get('correction_links', [])) or 'none listed'}."
                   if item.source == 'europepmc' else '')
                for index, item in enumerate(items, 1)
            ),
            previous=f'Previous synthesis (context only, not evidence):\n{previous}' if previous else '',
        )
        if model in GPT6_MODELS:
            prompt += (
                '\n\nWrite for the reader of a research digest. Lead with concrete findings. '
                'Describe limits through the actual population, data, method or evaluation setting. '
                'Never discuss the supplied summaries, abstracts, prompts or missing input details. '
                'A detail omitted from the input may still appear in the study. Omit unsupported '
                'claims and avoid generic caveats about unrelated papers or missing comparisons. '
                'Preserve study totals. When a study compares N approaches including the focal '
                'one, say "among N approaches", never "better than N approaches".'
            )
        if self.synthesis_guidance:
            prompt = self.synthesis_guidance + '\n\n' + prompt
        if research_question:
            prompt += (f'\n\nReviewed question for these papers: {research_question}\n'
                       'Frame the headline and short summary around this question. Attribute an answer '
                       'to the study that found it. A shared question can have different answers.')
        if result_passages:
            quotes = {item.id: quote for item in items if (quote := result_passages.get(item.id))
                      and any(quote in ' '.join(text.split()) for text in (item.title, item.abstract))}
            if quotes:
                prompt += ('\n\nSource passages for the reported results, by paper. Use the surrounding abstract '
                           'to check the observable, population and conditions in the headline and short summary.\n'
                           + json.dumps(quotes, ensure_ascii=False) + shared_byline_note(items))
        source = '\n'.join([
            signals.model_dump_json(), topic.label,
            *(text for item in items for text in (
                item.title, item.published_at.isoformat(), item.summary or '', item.abstract, str(item.metadata.get('issue') or ''),
            )),
        ])
        prompt = grounding.mark_background_citations(prompt, _arxiv_ids(items))
        evidence_ids = _citations(items)
        source, _ = grounding.check_citations(source, evidence_ids)
        output_limit = 4096
        haiku_findings = grouped and model == 'claude-haiku-5-5'
        effort = 'medium' if haiku_findings else 'high'
        # Schema, length and grounding feedback share one retry.
        for attempt in range(2):
            schema = _GroupedDraft if grouped else _SynthesisDraft
            if model in OPENAI_MODELS:
                if self.openai is None:
                    return self._failure(topic.slug, 'openai_unavailable', 'missing OPENAI_API_KEY')
                try:
                    result = self.openai.generate(prompt, schema, output_limit, self.budget,
                                                  {i.id for i in items}, model=model)
                except ResponseError as error:
                    result = self._failure(topic.slug, error.reason, error.detail)
            else:
                result = self._parse(schema, [{'role': 'user', 'content': prompt}], model, output_limit, effort,
                                     entity_id=topic.slug, fallbacks=model in {'claude-opus-5-5', 'claude-sonnet-5-5'},
                                     on_repeated_429=on_repeated_429)
            if result is None:
                reason = self.fallback_reasons.get(topic.slug, '')
                if not attempt and grouped and reason == 'finding_schema':
                    self.fallback_reasons.pop(topic.slug, None)
                    grouped = False
                    prompt = prompt.replace(instructions, plain)
                    continue
                if not attempt and grouped and (haiku_findings or model in OPENAI_MODELS) and (
                    reason in {'empty_output', 'max_tokens'} or reason.startswith('validation:')
                ):
                    self.fallback_reasons.pop(topic.slug, None)
                    effort = 'low'
                    output_limit = 8192
                    prompt += (
                        '\n\nReturn a complete, compact JSON object. Give at most two findings, '
                        'each with a short heading, a concise body and a nonempty papers array of '
                        'integer row numbers. Leave item_one_liners empty.'
                    )
                    logger.info('synthesis_retry topic=%s reason=%s max_tokens=%d', topic.slug, reason, output_limit)
                    continue
                if not attempt and self.synthesis_guidance and reason == 'empty_output':
                    self.fallback_reasons.pop(topic.slug, None)
                    output_limit *= 2
                    continue
                return None
            findings = []
            text = result.synthesis
            if isinstance(text, list):
                findings = _findings(text, items)
                text = '\n\n'.join(section.body.strip() for section in text if section.body.strip())
            if not text.strip():
                return self._failure(topic.slug, 'empty_synthesis')
            if model in GPT6_MODELS:
                editorial_text = '\n'.join([
                    result.headline, result.summary, text, *(f.heading for f in findings),
                    *result.item_one_liners.values(),
                ])
                correction = None
                if grounding.ambiguous_comparison(editorial_text, source):
                    correction = 'Keep the total number of methods compared inclusive of the focal method.'
                elif re.search(r'\bthe (?:supplied|provided) (?:summaries|summary|evidence|text|input|abstracts?)\b',
                               editorial_text, re.I):
                    correction = 'Remove commentary on the supplied material. State only reported study details.'
                if correction:
                    if attempt:
                        return self._failure(topic.slug, 'editorial_check', detail=correction)
                    logger.warning('synthesis_editorial_retry topic=%s reason=%s', topic.slug, correction)
                    prompt += '\n\n' + correction
                    continue
            overruns = {
                field: (len(getattr(result, field)), target)
                for field, limit, target in [('headline', 120, 90), ('summary', 220, 160)]
                if len(getattr(result, field)) > limit
            }
            if attempt:
                for field, (length, _) in overruns.items():
                    logger.warning('synthesis_overrun topic=%s field=%s length=%d',
                                   topic.slug, field, length)
            claims, missing_citations = grounding.check_citations('\n'.join([
                result.headline, result.summary, text, *result.item_one_liners.values(),
            ]), evidence_ids)
            bad = grounding.unsupported(claims, source)
            if not bad and not missing_citations and (not overruns or attempt):
                if grouped and not findings:
                    logger.warning('synthesis_plain_text topic=%s', topic.slug)
                return Synthesis.model_validate({**result.model_dump(), 'synthesis': text, 'findings': findings})
            if missing_citations:
                if attempt:
                    return self._failure(topic.slug, 'citation', detail=','.join(missing_citations))
                prompt += ('\n\nDescribe comparisons to earlier work in words. The supporting papers have '
                           'these identifiers: ' + (', '.join(sorted(evidence_ids)) or 'none') + '.')
            if bad:
                detail = ','.join(f'{v:g}' for v in bad)
                if attempt:
                    return self._failure(topic.slug, 'grounding', detail=detail)
                logger.warning('llm_grounding_retry id=%s values=%s', topic.slug, detail)
                prompt += (
                    '\n\nYour previous answer stated numbers not present in the items or signals: '
                    f'{detail}. Remove or correct them. '
                    'State only numbers that appear in the items, signals, or abstracts.'
                )
            for field, (length, target) in overruns.items():
                prompt += (
                    f'\n\nYour previous {field} was {length} characters. Rewrite the {field} '
                    f'to at most {target} characters as a complete sentence or phrase, no ellipsis.'
                )

    def _parse[T: BaseModel](
        self, output_model: type[T], messages: list[dict], model: str, max_tokens: int,
        effort: str, *, entity_id: str, fallbacks: bool = False,
        on_repeated_429: Callable[[], None] | None = None,
    ) -> T | None:
        api = self.client.beta.messages if fallbacks else self.client.messages
        options = {'betas': ['server-side-fallback-2026-07-01'], 'fallbacks': 'default'} if fallbacks else {}
        # Parse after recording usage so a truncated JSON response still counts against the budget.
        read_json = output_model is _GroupedDraft and model == 'claude-haiku-5-5'
        config = {'effort': effort}
        if read_json:
            config['format'] = {'type': 'json_schema', 'schema': anthropic.transform_schema(output_model)}
        else:
            options['output_format'] = output_model
        request = api.create if read_json else api.parse
        consecutive_429 = 0
        for attempt in range(4):
            try:
                response = request(
                    model=model, max_tokens=max_tokens, messages=messages, output_config=config, **options,
                )
            except anthropic.APIError as error:
                status = getattr(error, 'status_code', None)
                if status == 400 and output_model is _GroupedDraft and 'schema' in str(error).lower():
                    return self._failure(entity_id, 'finding_schema')
                consecutive_429 = consecutive_429 + 1 if status == 429 else 0
                if consecutive_429 == 2 and on_repeated_429 is not None:
                    on_repeated_429()
                retryable = isinstance(error, anthropic.APIConnectionError) or status == 429 or (
                    status is not None and 500 <= status < 600
                )
                if not retryable or attempt == 3:
                    return self._failure(entity_id, 'retries_exhausted' if retryable else f'api_error:{status}')
                time.sleep(2 ** attempt + (random.uniform(0, 0.5) if status == 429 else 0))
                continue
            except ValidationError as error:
                return self._failure(entity_id, _validation_reason(error))
            refused = response.stop_reason == 'refusal'
            self.budget.record(model, response.usage.input_tokens, response.usage.output_tokens)
            if refused:
                return self._failure(entity_id, _refusal_reason(response))
            if read_json:
                detail = f'stop_reason={response.stop_reason} usage.output_tokens={response.usage.output_tokens}'
                if response.stop_reason == 'max_tokens':
                    return self._failure(entity_id, 'max_tokens', detail=detail)
                text = ''.join(block.text for block in response.content if block.type == 'text')
                if not text.strip():
                    return self._failure(entity_id, 'empty_output', detail=detail)
                try:
                    return output_model.model_validate_json(text)
                except ValidationError as error:
                    return self._failure(entity_id, _validation_reason(error),
                                         detail=f"{detail} error={error.errors()[0]['type']}")
            if response.parsed_output is None:
                return self._failure(entity_id, 'empty_output', detail=(
                    f'stop_reason={response.stop_reason} usage.output_tokens={response.usage.output_tokens}'
                ))
            try:
                return output_model.model_validate(response.parsed_output, from_attributes=True)
            except ValidationError as error:
                return self._failure(entity_id, _validation_reason(error))

    def enrich_batch(
        self, items: list[Item], taxonomy: Taxonomy, hints_by_id: dict[str, list[str]],
        model: str = 'claude-haiku-5-5', poll_seconds: float = 30,
    ) -> dict[str, Enrichment | None]:
        results = dict.fromkeys(item.id for item in items)
        schema = anthropic.transform_schema(_output_model(taxonomy))
        batches = self.client.messages.batches
        for start in range(0, len(items), 2_000):
            chunk = items[start:start + 2_000]
            # Source ids contain punctuation the Batches API does not allow in custom_id.
            ids = {str(index): item.id for index, item in enumerate(chunk)}
            requests = [Request(
                custom_id=str(index), params=MessageCreateParamsNonStreaming(
                    model=model, max_tokens=1024,
                    messages=_messages(item, taxonomy, hints_by_id.get(item.id, [])),
                    output_config={'effort': 'low', 'format': {'type': 'json_schema', 'schema': schema}},
                ),
            ) for index, item in enumerate(chunk)]
            batch = batches.create(requests=requests)
            while batches.retrieve(batch.id).processing_status != 'ended':
                time.sleep(poll_seconds)
            for row in batches.results(batch.id):
                item_id = ids[row.custom_id]
                self.fallback_reasons.pop(item_id, None)
                if row.result.type != 'succeeded':
                    self._failure(item_id, f'batch:{row.result.type}')
                    continue
                message = row.result.message
                refused = message.stop_reason == 'refusal'
                self.budget.record(model, message.usage.input_tokens, message.usage.output_tokens, batch=True)
                if refused:
                    self._failure(item_id, _refusal_reason(message))
                    continue
                text = next((block.text for block in message.content if block.type == 'text'), None)
                if text is None:
                    self._failure(item_id, f'empty_output:{message.stop_reason}')
                    continue
                try:
                    result = Enrichment.model_validate_json(text)
                except ValidationError as error:
                    self._failure(item_id, _validation_reason(error))
                    continue
                results[item_id] = _validate_categories(result, taxonomy)
                if results[item_id] is None:
                    self._failure(item_id, 'validation:primary')
                    continue
                item = chunk[int(row.custom_id)]
                bad = grounding.unsupported(result.summary, item.title + ' ' + item.abstract)
                if bad:
                    self._failure(item_id, 'grounding', detail=','.join(f'{v:g}' for v in bad))
                    results[item_id] = None
        return results
