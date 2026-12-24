from urllib.parse import parse_qsl, urlencode, urlparse
from typing import Dict, Iterable, List, Optional, Set, Tuple
import logging
import re
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)

_CATEGORY_PREFIX = re.compile(r"^\s*(?:#?[A-Za-z][A-Za-z &]{1,25})\s*:\s*")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_TRACKING_PARAMS = {
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "smid", "source",
}
_MIN_DUP_TITLE_CHARS = 20
_MIN_DUP_TITLE_WORDS = 4


def _publisher_domain(url: Optional[str]) -> str:
    try:
        host = (urlparse(url or "").hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""
    for domain in ("freemalaysiatoday.com", "nst.com.my", "bernama.com", "malaymail.com", "thesun.my"):
        if host == domain or host.endswith("." + domain):
            return domain
    return host


def normalize_url(url: Optional[str]) -> str:
    """Canonical URL key: ignores scheme, www., fragment, trailing slash,
    and tracking query parameters (while keeping meaningful params like id=)."""
    if not url:
        return ""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return ""
    if not parsed.hostname:
        return ""
    host = _publisher_domain(url)
    path = parsed.path.rstrip("/").lower()
    kept = []
    if parsed.query:
        for k, v in parse_qsl(parsed.query, keep_blank_values=False):
            kl = k.lower()
            if kl.startswith("utm_") or kl in _TRACKING_PARAMS:
                continue
            kept.append((kl, v))
        kept.sort()
    query = f"?{urlencode(kept)}" if kept else ""
    return f"{host}{path}{query}"


def normalize_title(title: Optional[str]) -> str:
    """Canonical headline key: strips publisher section prefixes like
    'Business : ', 'General : ', '#SHOWBIZ: ', and normalizes punctuation/case."""
    if not title:
        return ""
    cleaned = _CATEGORY_PREFIX.sub("", title.strip(), count=1)
    return _NON_ALNUM.sub(" ", cleaned.lower()).strip()


def _meaningful_words(norm_title: str) -> Set[str]:
    return {w for w in norm_title.split() if len(w) >= 3}


def _is_eligible_for_title_dedup(norm_title: str) -> bool:
    return len(norm_title) >= _MIN_DUP_TITLE_CHARS and len(norm_title.split()) >= _MIN_DUP_TITLE_WORDS


class DeduplicatorService:
    def __init__(self, similarity_threshold: float = 0.8):
        self.similarity_threshold = similarity_threshold

    def is_duplicate_url(self, url: str, existing_urls: Iterable[str]) -> bool:
        if url in existing_urls:
            return True
        norm = normalize_url(url)
        return bool(norm and norm in existing_urls)

    def is_similar_title(self, title: str, existing_titles: Iterable[str],
                         threshold: Optional[float] = None) -> bool:
        limit = self.similarity_threshold if threshold is None else threshold
        norm = normalize_title(title)
        if not norm:
            return False
        for existing_title in existing_titles:
            if self.title_similarity(norm, normalize_title(existing_title)) >= limit:
                return True
        return False

    def title_similarity(self, title1: str, title2: str) -> float:
        return SequenceMatcher(None, title1.lower(), title2.lower()).ratio()

    @staticmethod
    def is_duplicate_of_existing(
        url: Optional[str],
        title: Optional[str],
        known_norm_urls: Set[str],
        known_titles_by_domain: Dict[str, Set[str]],
        fuzzy_threshold: float = 0.85,
        known_title_words_by_domain: Optional[Dict[str, List[Tuple[str, Set[str]]]]] = None,
    ) -> bool:
        """Double-check whether an article already exists in the DB for the
        same publisher (by normalized URL, exact normalized title, or very
        high headline similarity)."""
        if not url or not title:
            return False
        norm_url = normalize_url(url)
        if norm_url and norm_url in known_norm_urls:
            return True
        domain = _publisher_domain(url)
        if not domain:
            return False
        norm_title = normalize_title(title)
        if not _is_eligible_for_title_dedup(norm_title):
            return False
        existing_exact = known_titles_by_domain.get(domain)
        if existing_exact and norm_title in existing_exact:
            return True
        if fuzzy_threshold is not None:
            words = _meaningful_words(norm_title)
            candidates = (
                known_title_words_by_domain.get(domain, ())
                if known_title_words_by_domain is not None
                else ((t, _meaningful_words(t)) for t in (existing_exact or ()))
            )
            for existing_norm, existing_words in candidates:
                # Quick overlap filter avoids expensive SequenceMatcher on unrelated headlines.
                if len(words & existing_words) < 3:
                    continue
                if SequenceMatcher(None, norm_title, existing_norm).ratio() >= fuzzy_threshold:
                    return True
        return False

    def remove_duplicates(self, articles: List[Dict]) -> List[Dict]:
        seen_urls = set()
        seen_norm_urls = set()
        seen_titles: Dict[str, List[str]] = {}
        seen_norm_titles: Dict[str, Set[str]] = {}
        unique_articles = []

        for article in articles:
            url = article.get("url")
            title = article.get("title", "")

            if not url or not title:
                continue

            try:
                parsed = urlparse(url)
                if not parsed.hostname:
                    logger.warning(f"Skipping article with malformed URL: {url!r}")
                    continue
                domain = _publisher_domain(url)
                norm_url = normalize_url(url)
                duplicate = (url in seen_urls) or bool(norm_url and norm_url in seen_norm_urls)
            except ValueError:
                # A malformed link skips only this article, not the rest of the batch.
                logger.warning(f"Skipping article with malformed URL: {url!r}")
                continue
            if duplicate:
                logger.debug(f"Skipping duplicate URL: {url}")
                continue

            norm_title = normalize_title(title)
            domain_exact = seen_norm_titles.setdefault(domain, set())
            if _is_eligible_for_title_dedup(norm_title) and norm_title in domain_exact:
                logger.debug(f"Skipping duplicate normalized title ({domain}): {title}")
                continue

            if self.is_similar_title(title, seen_titles.get(domain, [])):
                logger.debug(f"Skipping similar title: {title}")
                continue

            seen_urls.add(url)
            if norm_url:
                seen_norm_urls.add(norm_url)
            seen_titles.setdefault(domain, []).append(title)
            if _is_eligible_for_title_dedup(norm_title):
                domain_exact.add(norm_title)
            unique_articles.append(article)

        return unique_articles