"""Chinese reading translations bound to the exact source and reply version."""
from __future__ import annotations

import hashlib
import json

FIELDS = {'title': 2000, 'text': 60000, 'draft_text': 18000}


def source_hash(post):
    source = {'title': post.get('title', ''), 'text': post.get('text', ''),
              'draft_text': (post.get('draft') or {}).get('text', '')}
    return hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def prepare(post, translation):
    if not isinstance(translation, dict) or set(translation) != set(FIELDS):
        raise ValueError('provide Chinese title, text and draft_text translations')
    originals = {'title': post['title'], 'text': post['text'], 'draft_text': post['draft']['text']}
    result = {}
    for key, maximum in FIELDS.items():
        value = translation[key]
        if not isinstance(value, str) or '\x00' in value or len(value) > maximum:
            raise ValueError('invalid Chinese translation ' + key)
        value = value.strip()
        if bool(value) != bool(originals[key].strip()):
            raise ValueError('Chinese translation must match available original ' + key)
        result[key] = value
    return {**result, 'source_sha256': source_hash(post)}


def public_post(post):
    """Never expose a translation attached to an older original or reply."""
    translation = post.get('translation_zh')
    if isinstance(translation, dict) and translation.get('source_sha256') == source_hash(post):
        return {**post, 'translation_status': 'ready'}
    result = {**post, 'translation_status': 'stale' if translation else 'missing'}
    result.pop('translation_zh', None)
    return result
