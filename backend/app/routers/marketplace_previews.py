"""Server-side SL Marketplace preview image cache and name-matching resolver."""
from __future__ import annotations

import html as html_lib
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote_plus, urljoin

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..database import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/previews", tags=["marketplace-previews"])

MARKETPLACE_BASE = "https://marketplace.secondlife.com"
MAX_LIVE_LOOKUPS_PER_REQUEST = 12
NEGATIVE_CACHE_TTL_DAYS = 1
REQUEST_TIMEOUT_SECONDS = 4.5

_CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "cf-challenge",
    "challenge-platform",
    "attention required! | cloudflare",
    "just a moment...",
    "recaptcha",
    "hcaptcha",
    "verify you are human",
)

_GENERIC_EXACT = {
    "object", "objects", "platform", "box", "prim", "cube", "cylinder", "sphere",
    "cone", "torus", "tube", "ring", "floor", "wall", "roof", "ground", "terrain",
    "test", "temp", "tmp", "backup", "copy", "untitled", "default",
    "none", "empty", "placeholder", "sample",
}
_NEW_DEFAULT_RE = re.compile(
    r"^new\s+(object|shirt|pants|jacket|skirt|dress|shoes|socks|gloves|skin|shape|hair|eyes|eyebrows|alpha|tattoo|physics|undershirt|underpants|universal|script|notecard|gesture|landmark|sound|texture|animation|body\s*part|clothing)(\s+\d+)?$",
    re.IGNORECASE,
)


def _is_generic_item_name(name: str) -> bool:
    cleaned = _clean_search_name(name).lower()
    if not cleaned or len(cleaned) < 3:
        return True
    if _NEW_DEFAULT_RE.match(cleaned):
        return True
    if cleaned in _GENERIC_EXACT:
        return True
    return False


_DEMO_RE = re.compile(r"(^|[\s_\-\[\(\{])demo([\s_\-\]\)\}]|$)", re.IGNORECASE)
_NOISE_PATTERNS = re.compile(
    r"(\(\s*(copy|no\s*mod|no\s*copy|no\s*trans|add\s*me|wear\s*me|wear|add|unpack|unpacked|boxed|box|demo|gift|group\s*gift|hud|left|right|l|r|xs|s|m|l|xl|xxl|maitreya|lara|larax|legacy|perky|reborn|kupra|ebody|genx|freya|hourglass|isis|belleza|slink|tonic|gianni|jake|classic|curvy|petite|\d+)\s*\)"
    r"|\[\s*(boxed|box|unpack|unpacked|add\s*me|wear\s*me|wear|add|demo|gift|group\s*gift|hud|rare|common|gacha|vip|fatpack|maitreya|lara|larax|legacy|reborn|kupra|ebody|genx|left|right|\d+)\s*\])",
    re.IGNORECASE,
)
_SL_TRAILING_NOISE_RE = re.compile(
    r"(?:[\s\-–—|/]+(?:maitreya|larax|lara\s*x|lara|legacy|perky|reborn|kupra|ebody|genx|freya|hourglass|isis|belleza|slink|tonic|signature|gianni|jake|classic|curvy|petite|fatpack|unpacked|unpack|boxed|box|hud|wear\s*me|add\s*me|wear|add|left|right|v\d+(?:\.\d+)*))+\s*$",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-z0-9]+")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_previews_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS marketplace_item_previews (
                cache_key VARCHAR(256) PRIMARY KEY,
                raw_name VARCHAR(256) NOT NULL DEFAULT '',
                creator_name VARCHAR(128) NOT NULL DEFAULT '',
                preview_url TEXT NOT NULL DEFAULT '',
                product_title VARCHAR(256) NOT NULL DEFAULT '',
                product_url TEXT NOT NULL DEFAULT '',
                source VARCHAR(32) NOT NULL DEFAULT 'miss',
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL
            )
            """
        )
    )
    db.commit()


def _clean_search_name(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    s = _NOISE_PATTERNS.sub(" ", s)
    s = re.sub(r"[_]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -–—|/.,:")
    s = _SL_TRAILING_NOISE_RE.sub("", s).strip(" -–—|/.,:")
    return s[:160]


def _normalize_cache_key(name: str) -> str:
    cleaned = _clean_search_name(name).lower()
    if not cleaned:
        cleaned = (name or "").strip().lower()
    tokens = _WORD_RE.findall(cleaned)
    if tokens:
        return " ".join(tokens)[:240]
    return cleaned[:240]


def _looks_like_challenge(body: str, status_code: int) -> bool:
    if status_code in (403, 429, 503):
        return True
    low = body[:8192].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


def _parse_marketplace_cards(page_html: str) -> list[dict[str, str]]:
    """Extract candidate (title, product_url, preview_url) tuples from Marketplace search HTML."""
    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    # Strategy 1: Modern SL Marketplace <article class="listing-card"> tiles
    article_pattern = re.compile(
        r'<article[^>]+class=["\'][^"\']*listing-card[^"\']*["\'][^>]*>(.*?)</article>',
        re.IGNORECASE | re.DOTALL,
    )
    media_link_pattern = re.compile(
        r'<a[^>]+class=["\'][^"\']*listing-card__media-link[^"\']*["\'][^>]*>',
        re.IGNORECASE,
    )
    href_pattern = re.compile(r'\bhref=["\']([^"\']+)["\']', re.IGNORECASE)
    aria_pattern = re.compile(r'\baria-label=["\']([^"\']+)["\']', re.IGNORECASE)
    title_h3_pattern = re.compile(
        r'<h3[^>]+class=["\'][^"\']*listing-card__title[^"\']*["\'][^>]*>\s*<a[^>]*>(.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    card_img_pattern = re.compile(
        r'<img[^>]+class=["\'][^"\']*listing-card__image[^"\']*["\'][^>]*\ssrc=["\'](https?://[^"\']+|//[^"\']+)["\']',
        re.IGNORECASE,
    )
    generic_src_pattern = re.compile(
        r'<img[^>]+(?:data-src|\ssrc)=["\'](https?://[^"\']+|//[^"\']+)["\']',
        re.IGNORECASE,
    )

    for art_m in article_pattern.finditer(page_html):
        block = art_m.group(1)
        img_m = card_img_pattern.search(block) or generic_src_pattern.search(block)
        if not img_m:
            continue
        img_url = html_lib.unescape(img_m.group(1).strip())
        if img_url.startswith("//"):
            img_url = "https:" + img_url
        low_img = img_url.lower()
        if "noimage" in low_img or "placeholder" in low_img or "empty.svg" in low_img or "filled.svg" in low_img:
            continue

        rel_url = ""
        title = ""
        ml_m = media_link_pattern.search(block)
        if ml_m:
            tag = ml_m.group(0)
            hm = href_pattern.search(tag)
            if hm:
                rel_url = hm.group(1)
            am = aria_pattern.search(tag)
            if am:
                title = html_lib.unescape(am.group(1).strip())

        if not title:
            tm = title_h3_pattern.search(block)
            if tm:
                stripped = re.sub(r"<[^>]+>", " ", tm.group(1))
                title = html_lib.unescape(re.sub(r"\s+", " ", stripped).strip())

        full_url = urljoin(MARKETPLACE_BASE, rel_url) if rel_url else ""
        if full_url and full_url in seen_urls:
            continue
        if full_url:
            seen_urls.add(full_url)
        results.append(
            {
                "product_title": title[:240],
                "product_url": full_url[:500],
                "preview_url": img_url[:1000],
            }
        )
        if len(results) >= 24:
            return results

    # Strategy 2: Fallback for older /s/, /p/, or /products/ links
    card_pattern = re.compile(
        r'<a[^>]+href=["\'](/(?:s|p|products)/[^"\'#?]+)["\'][^>]*>(.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    alt_pattern = re.compile(r'alt=["\']([^"\']+)["\']', re.IGNORECASE)
    for m in card_pattern.finditer(page_html):
        rel_url = m.group(1)
        if "/search" in rel_url or "/reviews" in rel_url or "/wish_list" in rel_url:
            continue
        inner = m.group(2)
        img_m = generic_src_pattern.search(inner)
        if not img_m:
            continue
        img_url = html_lib.unescape(img_m.group(1).strip())
        if img_url.startswith("//"):
            img_url = "https:" + img_url
        if "noimage" in img_url.lower() or "placeholder" in img_url.lower():
            continue
        full_url = urljoin(MARKETPLACE_BASE, rel_url)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        am = alt_pattern.search(inner)
        title = html_lib.unescape(am.group(1).strip()) if am else ""
        results.append(
            {
                "product_title": title[:240],
                "product_url": full_url[:500],
                "preview_url": img_url[:1000],
            }
        )
        if len(results) >= 24:
            break

    return results


def _score_candidate(query_key: str, query_tokens: set[str], candidate_title: str) -> float:
    cand_key = _normalize_cache_key(candidate_title)
    if not cand_key or not query_key:
        return 0.1
    if cand_key == query_key:
        return 10.0
    score = 0.0
    if query_key in cand_key or cand_key in query_key:
        score += 3.0
    cand_tokens = set(_WORD_RE.findall(cand_key))
    if query_tokens and cand_tokens:
        overlap = len(query_tokens & cand_tokens)
        score += (overlap / len(query_tokens)) * 4.0
        score += (overlap / max(len(cand_tokens), 1)) * 1.5
    return score


_BRAND_TAG_RE = re.compile(r"\[([^\]]{2,24})\]|\{([^}]{2,24})\}")
_STOP_WORDS = {
    "demo", "the", "and", "for", "with", "pack", "hud", "box", "boxed",
    "unpacked", "unpack", "add", "wear", "copy", "mod", "trans", "no",
    "full", "free", "gift", "group", "v1", "v2", "v3", "v4", "v5",
    "skin", "hair", "dress", "top", "pants", "shoes", "shape", "eyes",
    "mesh", "bento", "maitreya", "lara", "larax", "legacy", "perky",
    "reborn", "kupra", "ebody", "genx", "lelutka", "genus", "belleza",
    "slink", "freya", "hourglass", "isis", "tonic", "gianni", "jake",
    "fatpack", "rare", "common", "gacha", "vip", "left", "right",
    "color", "black", "white", "red", "blue", "pink", "dark", "light",
}


def _extract_brand_tag(name: str) -> str:
    m = _BRAND_TAG_RE.search(name or "")
    if not m:
        return ""
    raw = (m.group(1) or m.group(2) or "").strip().lower()
    tokens = _WORD_RE.findall(raw)
    if not tokens:
        return ""
    joined = "".join(tokens)
    if joined in _STOP_WORDS or len(joined) < 2:
        return ""
    return joined


def _search_marketplace_once(client: httpx.Client, query_name: str, creator_name: str) -> tuple[dict[str, str] | None, bool]:
    """Perform polite HTTP GET search against SL Marketplace with strict title-match verification.

    Returns (best_match_or_None, was_blocked_by_anti_bot).
    """
    cleaned = _clean_search_name(query_name)
    if len(cleaned) < 3:
        return None, False

    brand = _extract_brand_tag(query_name)
    words = [w for w in _WORD_RE.findall(cleaned.lower()) if len(w) >= 2]
    distinctive = [w for w in words if w not in _STOP_WORDS]
    if not distinctive and not brand:
        return None, False

    attempts = [cleaned]
    if len(words) > 4:
        attempts.append(" ".join(words[:4]))
    if len(words) > 3:
        attempts.append(" ".join(words[:3]))

    q_key = _normalize_cache_key(cleaned)
    q_tokens = set(distinctive) if distinctive else set(words)

    for kw in attempts:
        url = f"{MARKETPLACE_BASE}/products/search?search[keywords]={quote_plus(kw)}"
        try:
            resp = client.get(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; InRealmInventoryPreview/1.0)",
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
        except Exception as exc:
            logger.debug("Marketplace preview search request failed for %r: %s", kw, exc)
            return None, False

        if _looks_like_challenge(resp.text or "", resp.status_code):
            logger.info("Marketplace search paused: status=%s or challenge detected", resp.status_code)
            return None, True

        if resp.status_code != 200 or not resp.text:
            continue

        candidates = _parse_marketplace_cards(resp.text)
        if not candidates:
            continue

        # Filter candidates: if item has a [Brand] tag, prefer/require brand match (collapsed alphanumeric)
        scored: list[tuple[float, dict[str, str]]] = []
        for c in candidates:
            title_low = (c.get("product_title") or "").lower()
            title_compact = "".join(_WORD_RE.findall(title_low))
            if brand and brand not in title_compact:
                continue
            sc = _score_candidate(q_key, q_tokens, c["product_title"])
            scored.append((sc, c))

        if not scored:
            continue

        scored.sort(key=lambda pair: pair[0], reverse=True)
        best_score, best = scored[0]
        # Reject weak/unrelated results so wrong thumbnails are never saved to DB
        min_required = 2.2 if brand else 3.0
        if best_score >= min_required:
            return best, False

    return None, False


def _upsert_cache_row(
    db: Session,
    *,
    cache_key: str,
    raw_name: str,
    creator_name: str,
    preview_url: str,
    product_title: str,
    product_url: str,
    source: str,
) -> None:
    now = _utcnow()
    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"
    params = {
        "k": cache_key[:256],
        "rn": (raw_name or "")[:256],
        "cn": (creator_name or "")[:128],
        "pu": (preview_url or ""),
        "pt": (product_title or "")[:256],
        "pl": (product_url or ""),
        "src": source[:32],
        "ts": now,
    }
    if dialect == "postgresql":
        db.execute(
            text(
                """
                INSERT INTO marketplace_item_previews
                    (cache_key, raw_name, creator_name, preview_url, product_title, product_url, source, updated_at)
                VALUES (:k, :rn, :cn, :pu, :pt, :pl, :src, :ts)
                ON CONFLICT (cache_key) DO UPDATE SET
                    raw_name = EXCLUDED.raw_name,
                    creator_name = EXCLUDED.creator_name,
                    preview_url = EXCLUDED.preview_url,
                    product_title = EXCLUDED.product_title,
                    product_url = EXCLUDED.product_url,
                    source = EXCLUDED.source,
                    updated_at = EXCLUDED.updated_at
                """
            ),
            params,
        )
    else:
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO marketplace_item_previews
                    (cache_key, raw_name, creator_name, preview_url, product_title, product_url, source, updated_at)
                VALUES (:k, :rn, :cn, :pu, :pt, :pl, :src, :ts)
                """
            ),
            params,
        )
    db.commit()


class PreviewItemInput(BaseModel):
    item_uuid: str
    asset_uuid: str = ""
    creator_uuid: str = ""
    creator_name: str = ""
    name: str = ""
    folder_name: str = ""


class ResolvePreviewsRequest(BaseModel):
    items: list[PreviewItemInput] = Field(default_factory=list, max_length=15000)
    force_refresh: bool = False
    cache_only: bool = False


class BindPreviewRequest(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    preview_url: str = Field(min_length=8, max_length=2000)
    creator_name: str = ""
    product_title: str = ""
    product_url: str = ""


@router.post("/resolve")
def resolve_previews(payload: ResolvePreviewsRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return cached Marketplace preview URLs keyed by item_uuid.

    For cache misses, performs up to MAX_LIVE_LOOKUPS_PER_REQUEST polite Marketplace
    searches, matches by product name, and persists the result for all users.
    """
    _ensure_previews_table(db)
    if not payload.items:
        return {}

    key_to_items: dict[str, list[PreviewItemInput]] = {}
    for item in payload.items:
        # Server-side rule: never search or cache previews for DEMO or generic SL default items
        if _DEMO_RE.search(item.name or "") or _is_generic_item_name(item.name or ""):
            continue
        k = _normalize_cache_key(item.name)
        if not k:
            continue
        key_to_items.setdefault(k, []).append(item)

    if not key_to_items:
        return {}

    # 1. Batch lookup from persistent DB cache
    cached: dict[str, dict[str, Any]] = {}
    all_keys = list(key_to_items.keys())
    chunk_size = 400
    for i in range(0, len(all_keys), chunk_size):
        chunk = all_keys[i : i + chunk_size]
        placeholders = ", ".join(f":k{j}" for j in range(len(chunk)))
        params = {f"k{j}": key for j, key in enumerate(chunk)}
        rows = db.execute(
            text(
                f"SELECT cache_key, preview_url, product_title, product_url, source, updated_at "
                f"FROM marketplace_item_previews WHERE cache_key IN ({placeholders})"
            ),
            params,
        ).fetchall()
        for r in rows:
            cached[r[0]] = {
                "preview_url": r[1] or "",
                "product_title": r[2] or "",
                "product_url": r[3] or "",
                "source": r[4] or "miss",
                "updated_at": r[5],
            }

    # 2. Identify cache misses eligible for live search
    cutoff = _utcnow() - timedelta(days=NEGATIVE_CACHE_TTL_DAYS)
    miss_keys: list[str] = []
    for k in all_keys:
        hit = cached.get(k)
        if hit is None:
            miss_keys.append(k)
        elif hit["source"] == "miss" and not hit["preview_url"]:
            if payload.force_refresh:
                miss_keys.append(k)
                continue
            ts = hit.get("updated_at")
            if isinstance(ts, str):
                try:
                    ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except ValueError:
                    ts = None
            if ts is not None:
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts < cutoff:
                    miss_keys.append(k)

    # 3. Polite live lookups (capped per request; stops immediately if blocked/challenged)
    if miss_keys and not payload.cache_only:
        lookup_slice = miss_keys[:MAX_LIVE_LOOKUPS_PER_REQUEST]
        with httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True) as client:
            for k in lookup_slice:
                sample_item = key_to_items[k][0]
                match, blocked = _search_marketplace_once(client, sample_item.name, sample_item.creator_name)
                if not match and not blocked and (sample_item.folder_name or "").strip():
                    folder_raw = sample_item.folder_name.strip()
                    if not _is_generic_item_name(folder_raw) and _normalize_cache_key(folder_raw) != k:
                        match, blocked = _search_marketplace_once(client, folder_raw, sample_item.creator_name)
                if blocked:
                    # Do not retry or bypass anti-bot/CAPTCHA gates; return what we have.
                    break
                if match and match.get("preview_url"):
                    _upsert_cache_row(
                        db,
                        cache_key=k,
                        raw_name=sample_item.name,
                        creator_name=sample_item.creator_name,
                        preview_url=match["preview_url"],
                        product_title=match.get("product_title", ""),
                        product_url=match.get("product_url", ""),
                        source="marketplace",
                    )
                    cached[k] = {
                        "preview_url": match["preview_url"],
                        "product_title": match.get("product_title", ""),
                        "product_url": match.get("product_url", ""),
                        "source": "marketplace",
                    }
                else:
                    _upsert_cache_row(
                        db,
                        cache_key=k,
                        raw_name=sample_item.name,
                        creator_name=sample_item.creator_name,
                        preview_url="",
                        product_title="",
                        product_url="",
                        source="miss",
                    )
                    cached[k] = {
                        "preview_url": "",
                        "product_title": "",
                        "product_url": "",
                        "source": "miss",
                    }

    # 4. Map back to item_uuid for hits only
    out: dict[str, dict[str, str]] = {}
    for k, items in key_to_items.items():
        hit = cached.get(k)
        if not hit or not hit.get("preview_url"):
            continue
        entry = {
            "preview_url": hit["preview_url"],
            "product_title": hit.get("product_title", ""),
            "product_url": hit.get("product_url", ""),
            "source": hit.get("source", "marketplace"),
        }
        for it in items:
            out[it.item_uuid] = entry
    return out


@router.post("/bind")
def bind_preview(payload: BindPreviewRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Manually bind/override a preview image URL for a product name (shared across all users)."""
    _ensure_previews_table(db)
    url = payload.preview_url.strip()
    if not (url.startswith("https://") or url.startswith("http://")):
        raise HTTPException(status_code=400, detail="preview_url must start with http:// or https://")
    k = _normalize_cache_key(payload.name)
    if not k:
        raise HTTPException(status_code=400, detail="Invalid item name")
    _upsert_cache_row(
        db,
        cache_key=k,
        raw_name=payload.name.strip(),
        creator_name=payload.creator_name.strip(),
        preview_url=url,
        product_title=(payload.product_title or payload.name).strip(),
        product_url=payload.product_url.strip(),
        source="manual",
    )
    return {"ok": True, "cache_key": k, "preview_url": url}


@router.post("/clear-auto")
def clear_auto_previews(db: Session = Depends(get_db)) -> dict[str, int]:
    """Delete auto-fetched Marketplace cache entries so stricter matching can re-populate cleanly.

    Preserves all manually bound previews (source = 'manual').
    """
    _ensure_previews_table(db)
    res = db.execute(text("DELETE FROM marketplace_item_previews WHERE source <> 'manual'"))
    db.commit()
    return {"deleted": int(res.rowcount or 0)}


@router.get("/stats")
def preview_stats(db: Session = Depends(get_db)) -> dict[str, int]:
    _ensure_previews_table(db)
    total = db.execute(text("SELECT COUNT(*) FROM marketplace_item_previews")).scalar() or 0
    hits = db.execute(text("SELECT COUNT(*) FROM marketplace_item_previews WHERE preview_url <> ''")).scalar() or 0
    manual = db.execute(text("SELECT COUNT(*) FROM marketplace_item_previews WHERE source = 'manual'")).scalar() or 0
    return {"total": int(total), "hits": int(hits), "manual": int(manual)}
