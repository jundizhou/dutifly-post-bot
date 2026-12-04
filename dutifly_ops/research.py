"""Research previews are deliberately separate from operational sources/outboxes."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from .policy import load_config
from .storage import Store

LEVELS = {"search_index_excerpt", "reddit_search_title_only"}


def prepare_previews(bundle):
    if not isinstance(bundle, dict):
        raise ValueError("research bundle must be an object")
    items = bundle.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 200:
        raise ValueError("research bundle requires 1-200 previews")
    stamp = bundle.get("retrieved_at")
    if not isinstance(stamp, str) or datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo is None:
        raise ValueError("research bundle requires a timezone-aware retrieved_at")
    prepared = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("research preview must be an object")
        community = item.get("community", "")
        if not isinstance(community, str) or not re.fullmatch(r"r/[A-Za-z0-9_]+", community):
            raise ValueError("research preview requires a subreddit")
        url = item.get("url")
        if not isinstance(url, str) or len(url) > 3000:
            raise ValueError("research preview requires a matching public Reddit post URL")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname not in {"www.reddit.com", "reddit.com", "old.reddit.com"}
                or parsed.username or parsed.password or parsed.port not in {None, 443}
                or not re.fullmatch(r"/" + re.escape(community) + r"/comments/[A-Za-z0-9]+/(?:[A-Za-z0-9_-]+/)?", parsed.path, re.I)):
            raise ValueError("research preview requires a matching public Reddit post URL")
        if item.get("evidence_level") not in LEVELS or item.get("full_post_read") is not False or item.get("comments_read") is not False:
            raise ValueError("preview import cannot claim full-post or comment verification")
        record = {"community": community, "url": "https://www.reddit.com" + parsed.path,
                  "evidence_level": item["evidence_level"], "full_post_read": False, "comments_read": False,
                  "retrieved_at": stamp, "synthetic": False}
        for field, maximum in (("title_observed", 600), ("summary_zh", 3000), ("relevance_zh", 1000)):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
                raise ValueError("invalid research " + field)
            record[field] = value
        recency = item.get("recency_observed")
        if recency is not None and (not isinstance(recency, str) or len(recency) > 200):
            raise ValueError("invalid indexed recency")
        record["recency_observed"] = recency
        prepared.append(record)
    return prepared, stamp


def import_previews(config_path, bundle_path):
    path = Path(bundle_path)
    if path.stat().st_size > 2_000_000:
        raise ValueError("research bundle exceeds 2 MB")
    prepared, stamp = prepare_previews(json.loads(path.read_text()))
    config = load_config(config_path)
    store = Store(config["database"])
    try:
        with store.transaction():
            for record in prepared:
                record["acquisition"] = "manual_import"
                store.db.execute("INSERT INTO research_items VALUES(?,?,?) ON CONFLICT(url) DO UPDATE SET record_json=excluded.record_json,captured_at=excluded.captured_at",
                                 (record["url"], json.dumps(record, ensure_ascii=False), stamp))
            store.event("research_previews_imported", {"count": len(prepared), "full_posts": 0, "operational_sources_created": 0})
    finally:
        store.close()
    return {"status": "imported", "research_previews": len(prepared), "full_posts": 0, "external_publications": 0}
