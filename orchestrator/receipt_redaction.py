"""Redact local correlation nonces at export, never in authoritative state."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import re

from .agent_inbox import scrub
from .remote_closure import digest

_NONCE = re.compile(r'''(?i)\bnonce["']?\s*[:=]\s*["']?([0-9a-f]{16,64})\b''')


def nonce_values(text):
    return set(_NONCE.findall(text))


def redact_nonce_text(text, known_nonces=()):
    # Remove exact known values before generic scrubbing/truncation can obscure
    # their labels. This does not change prompts, job state or local result files.
    values = set(known_nonces) | nonce_values(text)
    for nonce in sorted((v for v in values if v), key=lambda v: (-len(v), v)):
        text = text.replace(nonce, '[REDACTADO]')
    return text


def export_text(text, known_nonces=()):
    return scrub(redact_nonce_text(text, known_nonces))


def git_receipt_export(value):
    """Return a deterministic, explicitly labelled projection if redaction occurs.

    An old native receipt stays unchanged in the closure store. The original
    hash identifies that retained object; receipt_sha256 hashes exported bytes.
    A projection must never be submitted back as a new native receipt.
    """
    native = value.get('receipt')
    if not isinstance(native, dict):
        return value
    result = deepcopy(value)
    public = result['receipt']
    evidence = public.get('evidence', [])
    texts = [public.get('summary', '')]
    texts.extend(v for row in evidence for k, v in row.items() if k in ('id', 'content') and isinstance(v, str))
    nonces = set().union(*(nonce_values(t) for t in texts))
    public['summary'] = redact_nonce_text(public.get('summary', ''), nonces)
    changes = []
    for index, row in enumerate(evidence):
        old_sha = row['sha256']
        row['id'] = redact_nonce_text(row['id'], nonces)
        row['content'] = redact_nonce_text(row['content'], nonces)
        row['sha256'] = hashlib.sha256(row['content'].encode()).hexdigest()
        if row['sha256'] != old_sha:
            if row['id'] == 'herdr:' + old_sha:
                row['id'] = 'herdr:' + row['sha256']
            changes.append({'index': index, 'native_sha256': old_sha, 'exported_sha256': row['sha256']})
    if public == native:
        return value
    original_hash = value.get('receipt_export', {}).get('native_receipt_sha256', value.get('receipt_sha256'))
    result['receipt_sha256'] = digest(public)
    result['receipt_export'] = {'mode': 'redacted_projection', 'version': 1,
        'native_receipt_sha256': original_hash, 'native_integrity': value.get('integrity'),
        'evidence_changes': changes, 'not_native_receipt': True}
    return result
