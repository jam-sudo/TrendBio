"""Check the latest public topics with a temporary spend ledger and no data writes."""

import argparse
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from pipeline.budget import Budget
from pipeline.config import load_scoring, load_taxonomy
from pipeline.llm import LLM
from pipeline.openai_synthesis import OpenAISynthesis, daily_model
from pipeline.store import Store
from pipeline.synthesize import synthesize_top


def check(domain: str, provider: OpenAISynthesis, budget: Budget, limit: int | None) -> None:
    store = Store(Path('data'), domain)
    day = store.latest_day()
    ranked, evidence = [], {}
    for row in day.ranked[:limit]:
        topic = store.get_topic(row.slug)
        entry = next(h for h in topic.history if h.date == day.date)
        ids = list(dict.fromkeys(entry.item_ids + entry.attached_item_ids))
        evidence[row.slug] = [store.get_item(id) for id in ids]
        ranked.append((topic, row.signals, row.scores))
    taxonomy = load_taxonomy(domain)
    llm = LLM(None, budget, field=taxonomy.label, synthesis_guidance=taxonomy.synthesis_guidance, openai=provider)
    topics, _, notes = synthesize_top(
        ranked, evidence, llm, budget, load_scoring(), day.date, backfill=False, load_day=store.get_day,
    )
    failed = []
    for rank, topic in enumerate(topics, 1):
        linked = any(i.type in {'published', 'preprint'} for i in evidence[topic.slug])
        if (topic.synthesis_model != daily_model(rank) or not topic.synthesis
                or (linked and not topic.findings) or f'synthesis-fallback:{topic.slug}' in notes):
            failed.append(topic.slug)
        print(f'{domain} date={day.date} rank={rank} model={topic.synthesis_model} '
              f'slug={topic.slug} findings={len(topic.findings)}')
        if rank <= 4:
            for finding in topic.findings:
                print(f'  {finding.heading} ({len(finding.item_ids)} sources)')
    if not topics or failed:
        raise RuntimeError(f'{domain} synthesis check failed for {failed}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--all', action='store_true', help='Check every rank in each field')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    key = os.environ.get('OPENAI_API_KEY', '').strip()
    if not key:
        raise SystemExit('Set OPENAI_API_KEY before checking synthesis')
    with TemporaryDirectory() as temp:
        provider = OpenAISynthesis(key)
        budget = Budget(Path(temp) / 'usage.json', 5)
        try:
            for field in ('computational', 'physics', 'biology'):
                check(field, provider, budget, None if args.all else 4)
        finally:
            provider.client.close()
            print(f'usage={budget.usage()} estimated_usd={budget.total_spend_usd():.6f}')
