"""Structured topic summaries through the OpenAI Responses API."""

import json
from threading import Event

import httpx
from pydantic import BaseModel

from pipeline.budget import Budget


SOL = 'gpt-6.2-sol'
TERRA = 'gpt-6.1-terra'
GPT6_MODELS = {SOL, TERRA, 'gpt-6-luna'}
MODELS = GPT6_MODELS | {'gpt-5.4-mini'}


def daily_model(rank: int) -> str:
    return SOL if rank <= 3 else TERRA


class ResponseError(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def response_schema(draft: type[BaseModel]) -> dict:
    schema = draft.model_json_schema()
    # Strict schemas require fixed property names. Paper IDs are data, not keys.
    schema['properties']['item_one_liners'] = {
        'type': 'array',
        'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['id', 'text'],
            'properties': {'id': {'type': 'string'}, 'text': {'type': 'string'}},
        },
    }
    for obj in [schema, *schema.get('$defs', {}).values()]:
        obj['additionalProperties'] = False
        obj['required'] = list(obj['properties'])
    return schema


class OpenAISynthesis:
    def __init__(self, key: str, *, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(
            headers={'Authorization': f'Bearer {key}'}, timeout=90, transport=transport,
        )
        self.unavailable = {model: Event() for model in MODELS}

    def generate[T: BaseModel](self, prompt: str, draft: type[T], limit: int, budget: Budget,
                               item_ids: set[str], *, model: str) -> T:
        if model not in MODELS:
            raise ValueError(f'Unknown OpenAI synthesis model: {model}')
        if self.unavailable[model].is_set():
            raise ResponseError('openai_unavailable', 'disabled for this run')
        schema = response_schema(draft)
        payload = {
            'model': model, 'input': prompt, 'store': False, 'max_output_tokens': limit,
            'text': {'format': {'type': 'json_schema', 'name': 'topic_summary',
                                'strict': True, 'schema': schema}},
        }
        if model in GPT6_MODELS:
            payload['reasoning'] = {'effort': 'medium'}
        try:
            response = self.client.post('https://api.openai.com/v1/responses', json=payload)
        except httpx.RequestError as error:
            raise ResponseError('openai_unavailable', type(error).__name__) from None
        if response.status_code != 200:
            if response.status_code in {400, 401, 403, 404, 429}:
                self.unavailable[model].set()
            raise ResponseError('openai_unavailable', f'status={response.status_code}')
        try:
            data = response.json()
            usage = data['usage']
            budget.record(model, usage['input_tokens'], usage['output_tokens'])
            blocks = [block for output in data['output'] if output['type'] == 'message'
                      for block in output['content']]
            if any(block['type'] == 'refusal' for block in blocks):
                raise ResponseError('refusal:openai', 'refused')
            if data['status'] == 'incomplete':
                if (data.get('incomplete_details') or {}).get('reason') == 'max_output_tokens':
                    raise ResponseError('max_tokens', f"usage.output_tokens={usage['output_tokens']}")
            if data['status'] != 'completed':
                raise ResponseError('openai_incomplete', 'no completed message')
            text = ''.join(block['text'] for block in blocks if block['type'] == 'output_text')
            result = json.loads(text)
            replacements = result['item_one_liners']
            result['item_one_liners'] = {row['id']: row['text'] for row in replacements if row['id'] in item_ids}
            if schema['properties']['synthesis']['type'] == 'array' and not isinstance(result['synthesis'], list):
                raise ResponseError('validation:synthesis', 'expected findings')
            return draft.model_validate(result)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ResponseError('validation:response', type(error).__name__) from None
