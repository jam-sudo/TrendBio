"""Check the latest public topics with a temporary spend ledger and no data writes."""

import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from pipeline.budget import Budget
from pipeline.config import load_scoring, load_taxonomy
from pipeline.llm import LLM
from pipeline.openai_synthesis import MODEL, OpenAISynthesis
from pipeline.store import Store
from pipeline.synthesize import synthesize_top


def check(domain: str, provider: OpenAISynthesis, budget: Budget) -> None:
    store = Store(Path('data'), domain)
    day = store.latest_day()
    row = day.ranked[0]
    topic = store.get_topic(row.slug)
    entry = next(h for h in topic.history if h.date == day.date)
    ids = list(dict.fromkeys(entry.item_ids + entry.attached_item_ids))
    items = [store.get_item(id) for id in ids]
    taxonomy = load_taxonomy(domain)
    llm = LLM(None, budget, field=taxonomy.label, synthesis_guidance=taxonomy.synthesis_guidance, openai=provider)
    _, model, notes = synthesize_top(
        [(topic, row.signals, row.scores)], {topic.slug: items}, llm, budget, load_scoring(),
        day.date, backfill=False, model=MODEL, load_day=store.get_day,
    )
    if notes or model != MODEL or not topic.findings:
        raise RuntimeError(f'{domain} did not produce source-linked findings with {MODEL}')
    print(f'{domain} date={day.date} slug={row.slug} model={model} findings={len(topic.findings)}')
    for finding in topic.findings:
        print(f'  {finding.heading} ({len(finding.item_ids)} sources)')


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING)
    key = os.environ.get('OPENAI_API_KEY', '').strip()
    if not key:
        raise SystemExit('Set OPENAI_API_KEY before checking synthesis')
    with TemporaryDirectory() as temp:
        provider = OpenAISynthesis(key)
        budget = Budget(Path(temp) / 'usage.json', 1)
        try:
            for field in ('computational', 'physics', 'biology'):
                check(field, provider, budget)
        finally:
            provider.client.close()
            print(f'usage={budget.usage()} estimated_usd={budget.total_spend_usd():.6f}')
