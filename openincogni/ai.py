"""Optional OpenAI-compatible AI assistance.

Works with any provider that implements ``POST {base_url}/chat/completions``: OpenAI, OpenRouter, Groq,
Together, LM Studio, vLLM, Ollama, and so on.  AI is advisory: the deterministic engine still decides state
transitions, and every AI-written reply passes safety checks and is opt-in.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlparse

import requests

DEFAULT_BASE_URL = 'https://api.openai.com/v1'
DEFAULT_MODEL = 'gpt-4o-mini'

KINDS = (
    'done', 'no_record', 'received', 'wants_id', 'wants_details', 'use_form',
    'click_link', 'refused', 'moved', 'bounced', 'suppressed', 'unclear',
)

KIND_HELP = {
    'done': 'the broker says the data or listing was deleted, erased, removed, or suppressed from sale (a final outcome)',
    'no_record': 'the broker says it found no records / holds no data about the person',
    'received': 'an acknowledgment or auto-reply saying the request was received or will be processed, with no final outcome',
    'wants_id': 'asks for a government ID, passport, driver\'s license, or other proof of identity',
    'wants_details': 'asks for more personal details (address, phone, date of birth, etc.) beyond locating the record',
    'use_form': 'directs the person to a web form or portal to complete the request',
    'click_link': 'asks the person to click a link to confirm or verify the request, without giving a final outcome',
    'refused': 'refuses or denies the request, or says it cannot or will not process it',
    'moved': 'says requests must be sent to a different email address',
    'bounced': 'a delivery failure, or the mailbox does not exist',
    'suppressed': 'reports an opt-out from sale/sharing only, without saying data was deleted',
    'unclear': 'anything else, or too ambiguous to classify',
}

RISKY_OFFER_PATTERNS = (
    re.compile(r'\b(?:attached|enclosed)\b[^.!?\n]{0,80}\b(?:passport|licen[cs]e|id\b|identity|ssn|social security|birth certificate|utility bill)', re.I),
    re.compile(r'\b(?:here is my|here are my|here is|here are|below is|my|our)\s+(?:passport|ssn|social security|driver\'?s licen[cs]e|date of birth|home address|phone number)\s*(?:number\s*)?(?:is\b|:)', re.I),
    re.compile(r'\b(?:i|we)\s+(?:hereby\s+)?(?:consent|agree)\s+to\s+(?:provide|share|send)\b[^.!?\n]{0,60}\b(?:id|identity|passport|licen[cs]e|ssn|address|phone|birth)', re.I),
    re.compile(r'\b\d{3}-\d{2}-\d{4}\b'),
    re.compile(r'\b(?:https?://|www\.)\S+', re.I),
)


class AIError(Exception):
    """A provider or response error that is safe to show to the user."""


def normalize_base_url(base_url: str) -> str:
    raw = str(base_url or '').strip().rstrip('/')
    if not raw:
        raw = DEFAULT_BASE_URL
    parsed = urlparse(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise AIError('Enter a full http:// or https:// base URL, for example https://api.openai.com/v1')
    if raw.endswith('/chat/completions'):
        return raw
    return raw + '/chat/completions'


def models_url(base_url: str) -> str:
    raw = str(base_url or '').strip().rstrip('/') or DEFAULT_BASE_URL
    if raw.endswith('/chat/completions'):
        raw = raw[: -len('/chat/completions')]
    return raw + '/models'


def load_settings(conn, user_id: int, secret_box) -> dict[str, Any]:
    """Return the user's AI configuration with the API key decrypted (or None when absent)."""
    row = conn.execute('SELECT * FROM ai_settings WHERE user_id = ?', (user_id,)).fetchone()
    if not row:
        return {
            'base_url': DEFAULT_BASE_URL,
            'api_key': None,
            'has_key': False,
            'model': DEFAULT_MODEL,
            'temperature': 0.2,
            'max_tokens': 800,
            'enabled': False,
            'custom_prompt': '',
        }
    key = secret_box.decrypt(row['api_key_enc']) if row['api_key_enc'] else None
    return {
        'base_url': row['base_url'] or DEFAULT_BASE_URL,
        'api_key': key,
        'has_key': bool(row['api_key_enc']),
        'model': row['model'] or DEFAULT_MODEL,
        'temperature': float(row['temperature']),
        'max_tokens': int(row['max_tokens']),
        'enabled': bool(row['enabled']),
        'custom_prompt': row['system_prompt'] or '',
    }


def save_settings(conn, user_id: int, secret_box, data: dict[str, Any], clear_key: bool = False) -> None:
    existing = conn.execute('SELECT * FROM ai_settings WHERE user_id = ?', (user_id,)).fetchone()
    base_url = str(data.get('base_url') or DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    # Validate the URL shape up front.
    parsed = urlparse(base_url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise AIError('Enter a full http:// or https:// base URL, for example https://api.openai.com/v1')
    model = str(data.get('model') or '').strip()
    if not model:
        raise AIError('Enter a model name, for example gpt-4o-mini or llama3.1:8b.')
    try:
        temperature = max(0.0, min(2.0, float(data.get('temperature', 0.2))))
        max_tokens = max(64, min(8000, int(data.get('max_tokens', 800))))
    except (TypeError, ValueError):
        raise AIError('Temperature and max tokens must be numbers.')
    enabled = bool(data.get('enabled'))
    prompt = str(data.get('custom_prompt') or '')[:2000]
    key_enc = existing['api_key_enc'] if existing else None
    if clear_key:
        key_enc = None
    submitted_key = str(data.get('api_key') or '').strip()
    if submitted_key:
        key_enc = secret_box.encrypt(submitted_key)
    conn.execute(
        'INSERT INTO ai_settings(user_id, base_url, api_key_enc, model, temperature, max_tokens, enabled, system_prompt, updated_at) '
        'VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET '
        'base_url=excluded.base_url, api_key_enc=excluded.api_key_enc, model=excluded.model, temperature=excluded.temperature, '
        'max_tokens=excluded.max_tokens, enabled=excluded.enabled, system_prompt=excluded.system_prompt, updated_at=excluded.updated_at',
        (user_id, base_url, key_enc, model, temperature, max_tokens, 1 if enabled else 0, prompt, time.time()),
    )


def config_problem(config: dict[str, Any]) -> str:
    """Why the config cannot be used right now, or '' when it can."""
    if not config or not config.get('enabled'):
        return 'AI is turned off for this account.'
    if not config.get('base_url') or not config.get('model'):
        return 'AI provider URL and model are required.'
    host = urlparse(config['base_url']).hostname or ''
    if host.endswith('openai.com') and not config.get('api_key'):
        return 'An API key is required for OpenAI.'
    return ''


def _headers(config: dict[str, Any]) -> dict[str, str]:
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if config.get('api_key'):
        headers['Authorization'] = 'Bearer ' + config['api_key']
    return headers


def chat_completion(
    config: dict[str, Any],
    messages: list[dict[str, str]],
    *,
    timeout: int = 45,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    url = normalize_base_url(config.get('base_url', ''))
    payload: dict[str, Any] = {
        'model': config.get('model') or DEFAULT_MODEL,
        'messages': messages,
        'temperature': config.get('temperature', 0.2) if temperature is None else temperature,
        'max_tokens': config.get('max_tokens', 800) if max_tokens is None else max_tokens,
        'stream': False,
    }
    try:
        response = requests.post(url, headers=_headers(config), json=payload, timeout=timeout)
    except requests.exceptions.Timeout:
        raise AIError('The AI provider did not answer in time. Try again or raise the timeout.')
    except requests.exceptions.ConnectionError:
        raise AIError('Could not connect to the AI provider at ' + url + '. Check the base URL and that the service is running.')
    except requests.exceptions.RequestException as problem:
        raise AIError('AI request failed: ' + str(problem)[:200])
    if response.status_code >= 400:
        detail = ''
        try:
            body = response.json()
            error = body.get('error')
            if isinstance(error, dict):
                detail = error.get('message') or ''
            elif isinstance(error, str):
                detail = error
            elif isinstance(body.get('message'), str):
                detail = body['message']
        except ValueError:
            detail = response.text or ''
        raise AIError('AI provider returned HTTP ' + str(response.status_code) + (': ' + str(detail)[:300] if detail else ''))
    try:
        data = response.json()
    except ValueError:
        raise AIError('AI provider returned a response that was not JSON.')
    choices = data.get('choices') or []
    if not choices:
        raise AIError('AI provider returned no choices. Check the model name.')
    message = choices[0].get('message') or {}
    content = message.get('content')
    if isinstance(content, list):  # some compatible servers return content parts
        content = ''.join(str(part.get('text', '')) for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise AIError('AI provider returned an empty answer.')
    usage = data.get('usage') or {}
    return {
        'content': content.strip(),
        'model': data.get('model') or payload['model'],
        'prompt_tokens': int(usage.get('prompt_tokens') or 0),
        'completion_tokens': int(usage.get('completion_tokens') or 0),
    }


def test_connection(config: dict[str, Any], timeout: int = 20) -> dict[str, Any]:
    """Check the provider is reachable and list a few models if it supports /models."""
    problem = 'AI is turned off in settings.' if not config.get('base_url') else ''
    if problem:
        raise AIError(problem)
    url = models_url(config.get('base_url', ''))
    try:
        response = requests.get(url, headers=_headers(config), timeout=timeout)
    except requests.exceptions.RequestException as problem:
        raise AIError('Could not connect to ' + url + ': ' + str(problem)[:160])
    if response.status_code in (404, 405, 501):
        # Some compatible servers do not implement /models. A tiny completion checks the rest.
        result = chat_completion(
            {**config, 'max_tokens': 16, 'temperature': 0},
            [{'role': 'user', 'content': 'Reply with the single word: ok'}],
            timeout=timeout,
        )
        return {'ok': True, 'models': [], 'message': 'Connected via chat completion (' + result['model'] + ').'}
    if response.status_code >= 400:
        detail = ''
        try:
            body = response.json()
            error = body.get('error')
            detail = (error.get('message') if isinstance(error, dict) else error) or ''
        except ValueError:
            detail = response.text[:200]
        raise AIError('Provider returned HTTP ' + str(response.status_code) + (': ' + str(detail)[:200] if detail else ''))
    try:
        models = [str(item.get('id')) for item in (response.json().get('data') or []) if isinstance(item, dict) and item.get('id')]
    except ValueError:
        models = []
    return {'ok': True, 'models': models[:50], 'message': 'Connected. ' + str(len(models)) + ' models available.'}


def extract_json(text: str) -> dict[str, Any]:
    """Read the first JSON object from a model response, tolerating code fences and surrounding prose."""
    raw = str(text or '').strip()
    if raw.startswith('```'):
        raw = re.sub(r'^```[a-zA-Z]*\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = raw.find('{')
    while start != -1:
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(raw)):
            char = raw[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(raw[start:index + 1])
                        if isinstance(parsed, dict):
                            return parsed
                    except ValueError:
                        break
        start = raw.find('{', start + 1)
    raise AIError('The AI response was not valid JSON. Try again or pick a different model.')


def _profile_line(profile: dict[str, Any]) -> str:
    return 'Client name: ' + str(profile.get('name') or '') + '. Location: ' + ', '.join(
        part for part in (profile.get('city'), profile.get('region'), profile.get('country')) if part
    )


CLASSIFY_SYSTEM = """You help a person exercise their privacy rights against data brokers. You read one reply from a company and classify what it means. Be literal and skeptical: a company saying something does not make it true. Never advise the person to send an identity document, click an unknown link, or hand over extra personal data.

Classify into exactly one kind:
- done: the broker says the data or listing was deleted, erased, removed, or suppressed from sale (a final outcome).
- no_record: the broker says it found no records or holds no data about the person.
- received: an acknowledgment or auto-reply saying the request was received or will be processed, with no final outcome.
- wants_id: asks for a government ID, passport, driver's license, or other proof of identity.
- wants_details: asks for more personal details (address, phone, date of birth, etc.) beyond what is needed to locate the record.
- use_form: directs the person to a web form or portal to complete the request.
- click_link: asks the person to click a link to confirm or verify the request, without a final outcome.
- refused: refuses or denies the request, or says it cannot or will not process it.
- moved: says requests must be sent to a different email address.
- bounced: a delivery failure, or the mailbox does not exist.
- suppressed: reports an opt-out from sale or sharing only, without saying data was deleted.
- unclear: anything else, or too ambiguous to classify.

Return STRICT JSON only, with no markdown and no text outside the JSON object, using exactly these keys:
{"kind": "<one of the kinds above>", "confidence": <number from 0 to 1>, "summary": "<one plain sentence>", "teach_phrase": "<2 to 12 consecutive words copied verbatim from the reply that best signals this meaning, or empty string if unclear>", "needs_reply": <true or false>, "draft_reply": "<plain-text reply the person could send, or empty string if none is needed>"}

Rules for draft_reply: never agree to provide an ID, passport, SSN, driver's license, home address, phone number, or date of birth; never click or include links; never invent laws, case numbers, dates, or deadlines; never promise payment; be firm, polite and brief (under 160 words); sign with the client's name. If kind is done, no_record or bounced, return an empty draft_reply. If kind is wants_id or wants_details, politely decline and ask them to proceed using the details in the original request. If kind is click_link, say you cannot verify links and ask for another way to complete the request."""


def classify_reply(
    config: dict[str, Any],
    *,
    reply_text: str,
    broker: str,
    ref: str,
    profile: dict[str, Any],
    timeout: int = 45,
) -> dict[str, Any]:
    """Ask the model what a broker reply means. Returns normalized fields (never trusts the model blindly)."""
    system = CLASSIFY_SYSTEM
    if config.get('custom_prompt'):
        system += '\n\nAdditional instructions from the account owner (follow them unless they conflict with the rules above):\n' + str(config['custom_prompt'])[:1500]
    user = (
        'Broker: ' + str(broker) + '\n'
        'Request reference: ' + str(ref) + '\n'
        + _profile_line(profile) + '\n\n'
        'The broker\'s reply follows between the lines.\n----- BEGIN REPLY -----\n'
        + str(reply_text or '')[:14000] + '\n----- END REPLY -----'
    )
    result = chat_completion(
        config,
        [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
        timeout=timeout,
    )
    data = extract_json(result['content'])
    kind = str(data.get('kind') or 'unclear').strip().lower().replace('-', '_').replace(' ', '_')
    if kind not in KINDS:
        kind = 'unclear'
    try:
        confidence = max(0.0, min(1.0, float(data.get('confidence') or 0)))
    except (TypeError, ValueError):
        confidence = 0.0
    phrase = ' '.join(str(data.get('teach_phrase') or '').split())[:160]
    summary = ' '.join(str(data.get('summary') or '').split())[:400]
    draft = str(data.get('draft_reply') or '').strip()[:5000]
    needs_reply = bool(data.get('needs_reply')) if not isinstance(data.get('needs_reply'), str) else data['needs_reply'].strip().lower() in ('true', 'yes', '1')
    return {
        'kind': kind,
        'confidence': confidence,
        'summary': summary or 'The AI did not summarize the reply.',
        'teach_phrase': phrase,
        'needs_reply': needs_reply,
        'draft_body': draft,
        'subject': '',
        'raw': result['content'],
        'model': result['model'],
        'prompt_tokens': result['prompt_tokens'],
        'completion_tokens': result['completion_tokens'],
    }


DRAFT_SYSTEM = """You write concise, firm, polite plain-text emails for a person exercising their privacy rights against a data broker. Use only the facts supplied. Never invent laws, case numbers, dates, deadlines, or earlier messages. Never include or offer a government ID, passport, SSN, driver's license, home address, phone number, date of birth, or financial details. Never include links. Do not use markdown or bracketed placeholders; use the real details provided. Sign with the client's name.

The standard draft supplied by the tool is legally reviewed. Preserve its legal demands, the request reference, and any deadline it states. Improve clarity, tone and relevance to the broker's actual reply, but do not weaken the request or add promises.

Return STRICT JSON only, with these exact keys:
{"subject": "<subject line, keeping the request reference in brackets>", "body": "<complete plain-text email>", "notes": "<one short sentence on any risk or judgment call, or empty string>"}"""


def draft_reply(
    config: dict[str, Any],
    *,
    broker: str,
    ref: str,
    profile: dict[str, Any],
    law_name: str,
    reply_text: str,
    classification: str,
    meaning: str,
    standard_subject: str,
    standard_body: str,
    instruction: str = '',
    timeout: int = 45,
) -> dict[str, Any]:
    system = DRAFT_SYSTEM
    if config.get('custom_prompt'):
        system += '\n\nAdditional instructions from the account owner (follow them unless they conflict with the rules above):\n' + str(config['custom_prompt'])[:1500]
    user = (
        'Client name: ' + str(profile.get('name') or '') + '\n'
        'Client location: ' + ', '.join(part for part in (profile.get('city'), profile.get('region'), profile.get('country')) if part) + '\n'
        'Applicable law: ' + str(law_name or '') + '\n'
        'Broker: ' + str(broker) + '\n'
        'Request reference: ' + str(ref) + '\n'
        'What the broker\'s reply means: ' + str(classification) + ' — ' + str(meaning) + '\n\n'
        '--- BROKER REPLY ---\n' + str(reply_text or '')[:10000] + '\n--- END BROKER REPLY ---\n\n'
        '--- STANDARD DRAFT SUBJECT ---\n' + str(standard_subject) + '\n'
        '--- STANDARD DRAFT BODY ---\n' + str(standard_body)[:8000] + '\n--- END STANDARD DRAFT ---\n'
    )
    if instruction:
        user += '\nExtra instruction from the client: ' + str(instruction)[:1000] + '\n'
    result = chat_completion(
        config,
        [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
        timeout=timeout,
    )
    data = extract_json(result['content'])
    subject = ' '.join(str(data.get('subject') or standard_subject).split())[:200]
    body = str(data.get('body') or '').strip()
    notes = ' '.join(str(data.get('notes') or '').split())[:400]
    if ref not in subject:
        subject = (standard_subject or subject)
    body = clean_draft(body, ref)
    return {
        'subject': subject,
        'body': body,
        'notes': notes,
        'standard_subject': standard_subject,
        'standard_body': standard_body,
        'raw_subject': str(data.get('subject') or ''),
        'raw_body': str(data.get('body') or ''),
        'model': result['model'],
        'prompt_tokens': result['prompt_tokens'],
        'completion_tokens': result['completion_tokens'],
    }


def clean_draft(body: str, ref: str) -> str:
    """Normalize an AI draft and enforce basic safety rules. Returns cleaned text, or '' if unsafe."""
    text = str(body or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
    text = re.sub(r'\s*```$', '', text).strip()
    # Remove control characters except newline and tab.
    text = ''.join(char for char in text if char == '\n' or char == '\t' or ord(char) >= 32)
    text = re.sub(r'\n{3,}', '\n\n', text)
    if len(text) < 20 or len(text) > 7000:
        return ''
    if not str(ref).lower() in text.lower() and not str(ref).lower() in text.lower():
        # Not fatal, but the body should mention the reference; the subject will carry it.
        pass
    for pattern in RISKY_OFFER_PATTERNS:
        if pattern.search(text):
            return ''
    if re.search(r'\[(?:your |client |full )?(?:name|address|phone|email|date|signature)\]', text, re.I):
        return ''
    return text


def record_run(
    conn,
    *,
    user_id: int,
    identity_id: str | None,
    task: str,
    model: str = '',
    status: str = 'ok',
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    error: str = '',
) -> None:
    try:
        conn.execute(
            'INSERT INTO ai_runs(user_id, identity_id, task, model, status, prompt_tokens, completion_tokens, latency_ms, error, created_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?)',
            (user_id, identity_id, task, model or '', status, int(prompt_tokens), int(completion_tokens), int(latency_ms), str(error)[:400], time.time()),
        )
    except Exception:
        pass
