import requests
import feedparser
import time
import re
import html
import threading
from requests.adapters import HTTPAdapter
from urllib.parse import urljoin, urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Optional
from app.core.config import settings
from app.services.deduplicator import _is_eligible_for_title_dedup, _publisher_domain, normalize_title, normalize_url
import logging

_ORIG_REQUESTS_GET = requests.get
_OG_MAX_BYTES = 64 * 1024  # og:image / twitter:image always live in <head>
_thread_local = threading.local()


def _get_session() -> requests.Session:
    """Thread-local HTTP session with keep-alive connection pooling."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session


def _http_get(url: str, **kwargs):
    """Use a pooled keep-alive Session unless tests monkeypatched requests.get."""
    if requests.get is not _ORIG_REQUESTS_GET:
        return requests.get(url, **kwargs)
    return _get_session().get(url, **kwargs)

# Publisher names for feeds whose own feed title is untidy
# ("Malay Mail  -  Malaysia", "News – The Sun Malaysia").
FEED_SOURCE_NAMES = {"malaymail.com": "Malay Mail", "thesun.my": "The Sun"}
# Feeds served from a cache that can be hours old; a changing query value
# (every 5 minutes) asks for an up-to-date copy.
CACHE_BUSTED_HOSTS = {"malaymail.com"}


def _feed_host(feed_url: str) -> str:
    try:
        return (urlparse(feed_url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""

logger = logging.getLogger(__name__)

_SECRET_PARAM = re.compile(r"((?:api[_-]?key|apikey|token|key|secret|password)=)[^&\s'\"]+", re.I)


def _redact(text) -> str:
    """Hide credential values in URLs before they reach the logs."""
    return _SECRET_PARAM.sub(lambda m: m.group(1) + "***", str(text))


def _normalize_article_url(url: Optional[str]) -> Optional[str]:
    """Upgrade Bernama article links to https:// because their http:// server
    currently redirects to a broken host (https://bernama.comen/...)."""
    if not url:
        return url
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme == "http" and host in {"bernama.com", "www.bernama.com"}:
            return parsed._replace(scheme="https").geturl()
    except ValueError:
        return url
    return url


def _safe_page_get(url: str, max_redirects: int = 3, **kwargs):
    """GET a publisher page only if it (and every redirect) is on the public
    internet, so a feed link cannot make the server reach private addresses."""
    from app.services.image_cache import is_public_http_url
    url = _normalize_article_url(url)
    for _ in range(max_redirects + 1):
        if not is_public_http_url(url):
            return None
        response = _http_get(url, allow_redirects=False, **kwargs)
        location = response.headers.get("Location") if hasattr(response, "headers") and response.headers else None
        if response.status_code in (301, 302, 303, 307, 308) and location:
            if hasattr(response, "close"):
                response.close()
            next_url = urljoin(url, location)
            # Defensive repair for Bernama's malformed redirect missing the slash.
            if next_url.startswith("https://bernama.comen/"):
                next_url = "https://bernama.com/en/" + next_url[len("https://bernama.comen/"):]
            elif next_url.startswith("http://bernama.comen/"):
                next_url = "https://bernama.com/en/" + next_url[len("http://bernama.comen/"):]
            url = _normalize_article_url(next_url)
            continue
        return response
    return None


def _repair_mojibake(value: str) -> str:
    """Repair common UTF-8-as-Windows-1252 corruption from RSS feeds."""
    if not value or not re.search(r"[ÃÂâ€™â€œâ€â€“â€”â€¦ðŸ]", value):
        return value
    try:
        repaired = value.encode("cp1252").decode("utf-8")
        return repaired if repaired != value else value
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _strip_html(raw_html: Optional[str]) -> str:
    """Convert publisher HTML fragments into clean display text.

    RSS descriptions commonly contain entities such as ``&nbsp;`` and
    numeric entities. Decode them after removing tags, then normalize all
    whitespace so entities never reach the UI or database.
    """
    if not raw_html:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(raw_html))
    text = html.unescape(text)
    text = _repair_mojibake(text)
    text = re.sub(r"[\s\u00a0\u2007\u202f]+", " ", text).strip()
    return text

class NewsFetcherService:
    def __init__(self):
        self.newsapi_key = settings.NEWSAPI_KEY
        self.gnews_api_key = settings.GNEWS_API_KEY
        # Conditional GET cache per RSS feed URL: {url: {"etag": str, "last_modified": str, "articles": list}}
        self._feed_cache: Dict[str, Dict] = {}
        self._feed_cache_lock = threading.Lock()

    def _make_request_with_retry(self, url: str, params: dict, max_retries: int = 3, backoff_factor: float = 0.5) -> requests.Response:
        """Make a GET request with retry logic.

        Args:
            url: The URL to request
            params: Query parameters
            max_retries: Maximum number of retry attempts
            backoff_factor: Backoff factor for exponential delay between retries

        Returns:
            requests.Response object

        Raises:
            requests.RequestException: If all retries fail
        """
        for attempt in range(max_retries + 1):
            try:
                response = requests.get(url, params=params, timeout=10)
                response.raise_for_status()
                return response
            except requests.RequestException as e:
                if attempt < max_retries:
                    wait_time = backoff_factor * (2 ** attempt)
                    logger.warning(f"Request failed (attempt {attempt + 1}/{max_retries + 1}): {_redact(e)}. Retrying in {wait_time:.1f}s...")
                    time.sleep(wait_time)
                else:
                    logger.error(f"Request failed after {max_retries + 1} attempts: {_redact(e)}")
                    raise

    def fetch_from_newsapi(self, query: str = "", category: str = "", language: str = "en", country: str = "my") -> List[Dict]:
        if not self.newsapi_key:
            logger.warning("NewsAPI key not configured")
            return []
        url = "https://newsapi.org/v2/top-headlines"
        params = {
            "apiKey": self.newsapi_key,
            "q": query,
            "category": category,
            "language": language,
            "country": country,
            "pageSize": 100
        }
        try:
            response = self._make_request_with_retry(url, params)
            data = response.json()
            articles = []
            for article in data.get("articles", []):
                articles.append({
                    "title": _strip_html(article.get("title")),
                    "author": article.get("author"),
                    "source": article.get("source", {}).get("name"),
                    "url": article.get("url"),
                    "published_at": article.get("publishedAt"),
                    "description": _strip_html(article.get("description")),
                    "content": _strip_html(article.get("content")),
                    "urlToImage": article.get("urlToImage")
                })
            return articles
        except requests.RequestException:
            # Already logged in helper
            return []
        except Exception as e:
            logger.error(f"Error fetching from NewsAPI: {_redact(e)}")
            return []

    def fetch_from_gnews(self, query: str = "", category: str = "", language: str = "en", country: str = "my") -> List[Dict]:
        if not self.gnews_api_key:
            logger.warning("GNews API key not configured")
            return []
        url = "https://gnews.io/api/v4/top-headlines"
        params = {
            "token": self.gnews_api_key,
            "q": query,
            "category": category,
            "lang": language,
            "country": country,
            "max": 100
        }
        try:
            response = self._make_request_with_retry(url, params)
            data = response.json()
            articles = []
            for article in data.get("articles", []):
                articles.append({
                    "title": _strip_html(article.get("title")),
                    "author": article.get("author"),
                    "source": article.get("source", {}).get("name"),
                    "url": article.get("url"),
                    "published_at": article.get("publishedAt"),
                    "description": _strip_html(article.get("description")),
                    "content": _strip_html(article.get("content")),
                    "image": article.get("image")
                })
            return articles
        except Exception as e:
            # Already logged in helper for request errors, but catch any other exceptions
            logger.error(f"Error fetching from GNews: {_redact(e)}")
            return []

    def fetch_from_rss(self, feed_url: str, known_urls: Optional[set] = None,
                       resolve_missing_images: bool = True,
                       known_titles: Optional[Dict[str, set]] = None) -> List[Dict]:
        try:
            host = _feed_host(feed_url)
            params = {"t": int(time.time() // 300)} if host in CACHE_BUSTED_HOSTS else None
            headers = {"User-Agent": "Mozilla/5.0 (compatible; CandorNewsBot/1.0)"}
            # Ask unchanged feeds to answer 304 Not Modified so we skip re-downloading/parsing XML.
            with self._feed_cache_lock:
                cached = self._feed_cache.get(feed_url)
            if cached and requests.get is _ORIG_REQUESTS_GET:
                if cached.get("etag"):
                    headers["If-None-Match"] = cached["etag"]
                if cached.get("last_modified"):
                    headers["If-Modified-Since"] = cached["last_modified"]
            response = _http_get(
                feed_url,
                params=params,
                timeout=8,
                headers=headers
            )
            if cached and getattr(response, "status_code", None) == 304:
                return [dict(a) for a in cached.get("articles", [])]
            response.raise_for_status()
            feed = feedparser.parse(response.content)
            source_name = FEED_SOURCE_NAMES.get(host) or feed.feed.get("title", "Unknown")
            articles = []
            for entry in feed.entries:
                content = entry.get("content", [{}])[0].get("value") if entry.get("content") else None
                raw_description = entry.get("description") or entry.get("summary")
                image_url = self._extract_rss_image(entry, content, raw_description)
                link = _normalize_article_url(entry.get("link"))
                if not image_url and link:
                    # Avoid opening every article page during refresh. RSS
                    # media/enclosure images are already extracted above.
                    image_url = None
                articles.append({
                    "title": _strip_html(entry.get("title")),
                    "author": entry.get("author", None),
                    "source": source_name,
                    "url": link,
                    "published_at": entry.get("published"),
                    "description": _strip_html(raw_description),
                    "content": _strip_html(content),
                    "image": self._normalize_image_url(image_url, link)
                })

            # Double-check against known URLs (raw & canonical) and same-publisher
            # headlines BEFORE opening publisher pages for Open Graph images.
            known_urls = known_urls or set()
            known_norm_urls = {normalize_url(u) for u in known_urls if u}
            known_norm_urls.discard("")
            known_titles = known_titles or {}
            missing_images = []
            seen_feed_urls = set()
            seen_feed_titles = set()
            for article in articles:
                if not resolve_missing_images or article.get("image") or not article.get("url"):
                    continue
                url = article["url"]
                norm_url = normalize_url(url)
                domain = _publisher_domain(url)
                norm_title = normalize_title(article.get("title"))
                if url in known_urls or (norm_url and norm_url in known_norm_urls):
                    continue
                if norm_url and norm_url in seen_feed_urls:
                    continue
                if _is_eligible_for_title_dedup(norm_title):
                    if norm_title in known_titles.get(domain, ()) or (domain, norm_title) in seen_feed_titles:
                        continue
                    seen_feed_titles.add((domain, norm_title))
                if norm_url:
                    seen_feed_urls.add(norm_url)
                missing_images.append(article)
            if missing_images:
                with ThreadPoolExecutor(max_workers=min(12, len(missing_images))) as executor:
                    futures = {
                        executor.submit(self._fetch_og_image, article["url"]): article
                        for article in missing_images
                    }
                    for future in as_completed(futures):
                        article = futures[future]
                        try:
                            article["image"] = self._normalize_image_url(future.result(), article.get("url"))
                        except Exception as exc:
                            logger.debug(f"Could not resolve fallback image for {article.get('url')}: {exc}")

            # Store conditional-GET validators only when the response carries real string headers.
            resp_headers = getattr(response, "headers", None)
            if isinstance(resp_headers, dict) or hasattr(resp_headers, "get"):
                etag = resp_headers.get("ETag") if resp_headers is not None else None
                last_modified = resp_headers.get("Last-Modified") if resp_headers is not None else None
                if isinstance(etag, str) or isinstance(last_modified, str):
                    with self._feed_cache_lock:
                        self._feed_cache[feed_url] = {
                            "etag": etag if isinstance(etag, str) else None,
                            "last_modified": last_modified if isinstance(last_modified, str) else None,
                            "articles": [dict(a) for a in articles],
                        }

            return articles
        except Exception as e:
            logger.error(f"Error fetching from RSS feed {feed_url}: {e}")
            return []

    @staticmethod
    def _normalize_image_url(image_url: Optional[str], article_url: Optional[str]) -> Optional[str]:
        """Return an absolute, browser-safe image URL."""
        if not image_url:
            return None
        value = html.unescape(str(image_url)).strip()
        if value.startswith("//"):
            value = "https:" + value
        elif article_url:
            value = urljoin(article_url, value)
        parsed = urlparse(value)
        return value if parsed.scheme in {"http", "https"} and parsed.netloc else None

    def _extract_rss_image(self, entry: dict, content: Optional[str], raw_description: Optional[str]) -> Optional[str]:
        """Best-effort extraction of an article image from an RSS entry,
        checking (in order): media:content, media:thumbnail, enclosures,
        then falling back to the first <img> tag found in the raw HTML
        content/description/summary."""
        media_content = entry.get("media_content")
        if media_content:
            url = media_content[0].get("url")
            if url:
                return url

        media_thumbnail = entry.get("media_thumbnail")
        if media_thumbnail:
            url = media_thumbnail[0].get("url")
            if url:
                return url

        enclosures = entry.get("enclosures")
        if enclosures:
            for enc in enclosures:
                enc_type = enc.get("type", "")
                if enc_type.startswith("image") or not enc_type:
                    url = enc.get("href") or enc.get("url")
                    if url:
                        return url

        # Fall back to scanning raw HTML for the first <img src="...">
        for html_blob in (content, raw_description, entry.get("summary")):
            if html_blob:
                match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', html_blob)
                if match:
                    return match.group(1)

        return None

    def _fetch_og_image(self, article_url: str) -> Optional[str]:
        """Fetch an article page and extract its Open Graph / Twitter card
        image URL. Streams only the head (up to 64 KB) so large pages don't
        slow down ingestion. Fails silently (returns None) so a slow/broken
        page never blocks ingestion of the rest of the batch."""
        response = None
        try:
            response = _safe_page_get(
                article_url,
                timeout=(3, 5),
                stream=True,
                headers={"User-Agent": "Mozilla/5.0 (compatible; CandorNewsBot/1.0)"}
            )
            if response is None or response.status_code != 200:
                return None
            # Stream only the <head> portion where OG/Twitter tags live.
            html_chunk = ""
            if hasattr(response, "iter_content"):
                total = 0
                parts = []
                tail = ""
                for chunk in response.iter_content(chunk_size=8192, decode_unicode=True):
                    if not chunk:
                        continue
                    piece = chunk if isinstance(chunk, str) else chunk.decode("utf-8", errors="ignore")
                    parts.append(piece)
                    total += len(piece)
                    if "</head>" in (tail + piece).lower() or total >= _OG_MAX_BYTES:
                        break
                    tail = piece[-8:]
                html_chunk = "".join(parts)
            else:
                html_chunk = (response.text or "")[:_OG_MAX_BYTES]
            for pattern in (
                r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
            ):
                match = re.search(pattern, html_chunk)
                if match:
                    return match.group(1)
            return None
        except Exception as e:
            logger.debug(f"Could not fetch OG image for {article_url}: {e}")
            return None
        finally:
            if response is not None and hasattr(response, "close"):
                response.close()

    def fetch_missing_images(self, articles: List[Dict]) -> List[Optional[str]]:
        """Retry page image lookup for recent stored articles that lacked one.

        Publisher pages can briefly time out or omit metadata while an article
        is being published. Retrying in later collection cycles lets those
        stories recover instead of keeping a permanent placeholder.
        """
        if not articles:
            return []
        with ThreadPoolExecutor(max_workers=min(12, len(articles))) as executor:
            return list(executor.map(lambda article: self._fetch_og_image(article["url"]), articles))

    def fetch_all_sources(self, selected_platforms: Optional[List[str]] = None, known_urls: Optional[set] = None,
                          resolve_missing_images: bool = True,
                          known_titles: Optional[Dict[str, set]] = None) -> List[Dict]:
        """Fetch news from configured sources, optionally restricted to selected platforms."""
        all_articles = []
        selected = {name.strip().lower() for name in (selected_platforms or []) if name and name.strip()}

        selected_feeds = []
        feed_aliases = {
            "bernama": ("bernama",),
            "new straits times": ("nst",),
            "free malaysia today": ("freemalaysiatoday",),
            "malay mail": ("malaymail",),
            "the sun": ("thesun",),
        }
        if selected:
            for feed_url in settings.RSS_FEEDS.split(","):
                feed_url = feed_url.strip()
                if feed_url and any(
                    alias in feed_url.lower()
                    for platform in selected
                    for alias in feed_aliases.get(platform, (platform.replace(" ", ""),))
                ):
                    selected_feeds.append(feed_url)
        else:
            selected_feeds = [feed.strip() for feed in settings.RSS_FEEDS.split(",") if feed.strip()]

        def fetch_feed(feed_url):
            if known_titles is None:
                return feed_url, self.fetch_from_rss(feed_url, known_urls, resolve_missing_images)
            return feed_url, self.fetch_from_rss(feed_url, known_urls, resolve_missing_images, known_titles)

        with ThreadPoolExecutor(max_workers=min(10, max(1, len(selected_feeds)))) as executor:
            futures = [executor.submit(fetch_feed, feed_url) for feed_url in selected_feeds]
            for future in as_completed(futures):
                feed_url, rss_articles = future.result()
                all_articles.extend(rss_articles)
                logger.info(f"Fetched {len(rss_articles)} articles from RSS feed: {feed_url}")

        if not selected:
            return all_articles

        filtered = [
            article for article in all_articles
            if any(name in (article.get("source") or "").lower() for name in selected)
        ]
        logger.info(f"Filtered refresh to platforms {sorted(selected)}: {len(filtered)} article(s)")
        return filtered
