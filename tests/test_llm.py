import asyncio
import json

import httpx2
import pytest
from google import genai
from google.genai import types

import llm
import monitoring
from llm import LLMError, MessageReader

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def reader_with(handler):
    reader = MessageReader("test-key", "test-model")
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    reader.client = genai.Client(api_key="test-key", http_options=types.HttpOptions(httpx_async_client=http))
    return reader


def gemini_answer(text):
    return httpx2.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}]})


async def test_reads_a_message_into_the_schema():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return gemini_answer('{"intent": "book", "day": {"days_from_today": 1}, "time": {"hour": 4}}')

    said = await reader_with(handler).read("kal 4 baje appointment chahiye", "What would you like to do?")
    assert (said.intent, said.day.days_from_today, said.time.hour, said.name) == ("book", 1, 4, None)
    assert "kal 4 baje" in json.dumps(sent[0]["contents"])
    assert sent[0]["generationConfig"]["responseMimeType"] == "application/json"


@pytest.mark.parametrize("text", ["not json", '{"intent": "delete_everything"}', '{"time": {"hour": 99}}', ""])
async def test_answers_outside_the_schema_are_rejected(text):
    with pytest.raises(LLMError):
        await reader_with(lambda request: gemini_answer(text)).read("hello", "")


async def test_api_and_network_failures_become_llm_errors():
    def refuse(request):
        raise httpx2.ConnectError("no network")

    bad_key = httpx2.Response(400, json={"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "bad key"}})
    for handler in (refuse, lambda request: bad_key):
        with pytest.raises(LLMError):
            await reader_with(handler).read("hello", "")


async def test_a_slow_answer_is_given_up(monkeypatch):
    async def hang(request):
        await asyncio.sleep(30)

    monkeypatch.setattr(llm, "TIME_LIMIT", 0.1)
    with pytest.raises(LLMError):
        await reader_with(hang).read("hello", "")


async def test_token_use_is_counted_for_the_turn():
    def handler(request):
        answer = gemini_answer('{"intent": "check"}')
        body = json.loads(answer.content)
        body["usageMetadata"] = {"promptTokenCount": 310, "candidatesTokenCount": 12, "thoughtsTokenCount": 40}
        return httpx2.Response(200, json=body)

    with monitoring.track_turn() as turn:
        await reader_with(handler).read("what is free tomorrow?", "")
    assert (turn.gemini_calls, turn.input_tokens, turn.output_tokens) == (1, 310, 52)
