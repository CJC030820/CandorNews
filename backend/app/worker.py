from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

from app.services.news_fetcher import NewsFetcherService
from app.services.deduplicator import DeduplicatorService
from app.services.topic_classifier import TopicClassifierService
from app.services.summarizer import SummarizerService
from app.services.sentiment_analyzer import SentimentAnalyzerService
from app.services.trust_scorer import TrustScorerService, SCORE_VERSION
from app.services import image_cache
from app.services import story_grouper, story_threads
from app.services.keyword_extractor import KeywordExtractorService
from app.services.storage import storage_service
from app.core.config import settings
import asyncio
from typing import Dict, List, Optional

# Characters of article text kept per article (read by the content checks of the trust score).
CONTENT_EXCERPT_CHARS = 2000

logger = logging.getLogger(__name__)

try:
    from langdetect import detect, DetectorFactory
    # Make detection deterministic (langdetect is otherwise seeded randomly,
    # which can flip borderline results between runs).
    DetectorFactory.seed = 0
    _LANGDETECT_AVAILABLE = True
except ImportError:
    _LANGDETECT_AVAILABLE = False
    logger.warning("langdetect not available; falling back to heuristic English filter only.")

# Common Malay/Indonesian function words. If a title/description is heavy
# with these but detection is unavailable or inconclusive, treat it as
# non-English. Kept intentionally short and high-signal to avoid false
# positives against English text.
_MALAY_STOPWORDS = {
    "yang", "dan", "untuk", "dengan", "ini", "itu", "pada", "dari", "ke",
    "akan", "adalah", "kata", "telah", "tidak", "juga", "sebagai", "kerana",
    "selepas", "sebelum", "antara", "mereka", "kami", "kita", "beliau",
    "dijangka", "berkata", "menteri", "kerajaan", "negara",
    "dakwa", "didakwa", "bunuh", "nenek", "keluar", "hari",
    "sertai", "parti"
}


def _looks_malay(text: str) -> bool:
    """Cheap heuristic: if enough recognizable Malay/Indonesian stopwords
    appear in the text, treat it as Malay even if langdetect disagrees."""
    words = re.findall(r"[a-zA-Z']+", text.lower())
    if not words:
        return False
    malay_hits = sum(1 for w in words if w in _MALAY_STOPWORDS)
    return malay_hits >= 2


def is_english_article(title: str, description: str = "", content: str = "") -> bool:
    """Return True if the article text looks like English, so non-English
    (mainly Bahasa Malaysia) articles from mixed-language RSS feeds like
    Free Malaysia Today get filtered out before ever being saved."""
    sample = " ".join(t for t in (title, description, content[:300] if content else "") if t).strip()
    if not sample:
        return True  # nothing to judge - don't block on missing text

    if _looks_malay(sample):
        return False

    if _LANGDETECT_AVAILABLE:
        try:
            return detect(sample) == "en"
        except Exception:
            # Detection failed (e.g. text too short/ambiguous) - fall back to
            # allowing it through rather than silently dropping articles.
            return True

    return True


def in_quiet_hours(now: datetime = None) -> bool:
    """True overnight (12am-6am Malaysia time by default), when automatic
    news collection is paused. Manual refreshes are not affected."""
    from zoneinfo import ZoneInfo
    start, end = settings.NEWS_QUIET_START_HOUR, settings.NEWS_QUIET_END_HOUR
    if start == end:
        return False
    local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(settings.EMAIL_TIMEZONE))
    hour = local.hour
    return start <= hour < end if start < end else hour >= start or hour < end


def _parse_published_date(raw_value, fallback_now=True):
    """Normalize aware feed dates to naive UTC for MongoDB storage."""
    parsed = raw_value if isinstance(raw_value, datetime) else None
    if isinstance(raw_value, str):
        try:
            parsed = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(raw_value)
            except (ValueError, TypeError):
                pass
    if parsed is None:
        return datetime.utcnow() if fallback_now else None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


class NewsWorker:
    def __init__(self):
        """Initialize the news worker with all required services."""
        self.scheduler = AsyncIOScheduler()
        self._thread_index = None           # recent articles for linking updates (story_threads)
        self.news_fetcher = NewsFetcherService()
        self.deduplicator = DeduplicatorService()
        self.topic_classifier = TopicClassifierService()
        self.summarizer = SummarizerService()
        self.sentiment_analyzer = SentimentAnalyzerService()
        self.trust_scorer = TrustScorerService()
        self.keyword_extractor = KeywordExtractorService()
        self.running = False
        self.last_run_at = None
        self.last_run_stats = {}
        # Guards against overlapping fetch cycles (e.g. the background
        # worker's startup run racing with a manual "Refresh News" click, or
        # the scheduled email job's pre-send refresh firing at the same time
        # as the periodic interval run). Without this, two cycles could both
        # fetch the same upstream articles and race on the same URLs.
        self._fetch_lock = asyncio.Lock()
        # Separate lock for slow background maintenance (image recovery,
        # backfill, rescoring) so manual quick refreshes never wait behind it.
        self._maintenance_lock = asyncio.Lock()
        self._bg_tasks = set()

    async def process_article(self, raw_article: Dict, skip_existing_check: bool = False) -> bool:
        """Process a single raw article through the pipeline. Returns True if
        it was newly saved, False if skipped (missing fields or already exists)."""
        url = raw_article.get("url")
        title = raw_article.get("title")
        source = raw_article.get("source") or "Unknown"

        try:
            parsed_url = urlparse(url or "")
        except ValueError:
            return False
        if not url or not title or parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
            return False

        try:
            # Skip articles we've already ingested (persistent dedup across runs)
            if not skip_existing_check:
                existing = await storage_service.get_article_by_url(url)
                if existing:
                    return False

            description = raw_article.get("description") or ""
            content = raw_article.get("content") or ""

            # Filter out non-English articles (some feeds, e.g. Free
            # Malaysia Today, mix English and Bahasa Malaysia articles in
            # the same RSS feed).
            if not is_english_article(title, description, content):
                logger.info(f"Skipping non-English article: {title}")
                return False

            # Topic classification (up to 3 categories, ranked by relevance)
            # Same text as is stored (so re-tagging later gives the same result),
            # plus the publisher's section from the link or headline.
            topics = self.topic_classifier.classify_topics(
                title, description, content[:CONTENT_EXCERPT_CHARS], url=url)
            primary_topic = topics[0]

            # Summarization
            summary = self.summarizer.summarize(content or description or title)

            # Sentiment analysis
            sentiment_result = self.sentiment_analyzer.analyze_article_sentiment(raw_article)

            # Extract keywords (used both for storage and cross-source
            # corroboration lookup below)
            keywords = self.keyword_extractor.extract_keywords(
                f"{title} {description} {content}", max_keywords=10
            )

            # Look for other recently-ingested articles (from other sources)
            # that are genuinely reporting the same story (checked via real
            # title similarity, not just a shared generic keyword - sharing
            # a word like "government" or "said" is not real corroboration).
            # If multiple independent outlets are reporting the same actual
            # event, that's real evidence it happened, and the trust score
            # should reflect that with a meaningfully higher score instead of
            # staying flat around the cold-start default.
            candidate_articles = await storage_service.find_articles_by_keywords(
                keywords, exclude_url=url
            )
            original_date = _parse_published_date(raw_article.get("published_at"), fallback_now=False)
            published_date = original_date or datetime.utcnow()
            # Score from exactly the text that is stored, so later re-scoring gives the same result.
            content_excerpt = content[:CONTENT_EXCERPT_CHARS] if content else None
            score_input = {**raw_article, **sentiment_result, "content_excerpt": content_excerpt,
                           "published_date": original_date}
            trust_result = await self.trust_scorer.calculate_trust_score(
                score_input, [a.dict() for a in candidate_articles])

            # Prepare article for storage
            article_data = {
                "title": title,
                "author": raw_article.get("author"),
                "source": source,
                "url": url,
                "published_date": published_date,
                "publication_date_inferred": original_date is None,
                "description": description or None,
                "content_excerpt": content_excerpt,
                "image_url": raw_article.get("urlToImage") or raw_article.get("image"),
                "topic": primary_topic,
                "topics": topics,
                "summary": summary,
                "keywords": keywords,
                "sentiment": sentiment_result["sentiment"],
                "sentiment_score": sentiment_result["sentiment_score"],
                "tone_label": sentiment_result.get("tone_label"),
                "trust_score": trust_result["trust_score"],
                "trust_explanation": trust_result["trust_explanation"],
                "processing_status": "completed",
                "processed_at": datetime.utcnow()
            }

            article_data.update(trust_result)
            from app.models.article import ArticleCreate
            created = await storage_service.create_article(ArticleCreate(**article_data))
            if created is None:
                # Another concurrent fetch cycle already inserted this exact
                # URL between our existence check and this insert - treat it
                # as already-ingested rather than a new save.
                return False
            logger.info(f"Saved new article: {title}")
            try:
                story_id = await story_grouper.assign_story(created)
                created.story_id = story_id
                if self._thread_index is None:
                    self._thread_index = await story_threads.build_index()
                await story_threads.assign_thread(created, self._thread_index)
            except Exception as exc:   # grouping is extra; the article itself is saved
                logger.error(f"Could not group article into a story {url}: {exc}", exc_info=True)
            return True

        except Exception as e:
            logger.error(f"Error processing article {url}: {e}", exc_info=True)
            return False

    def _schedule_image_cache(self, image_urls: List[str], missing_image_articles: Optional[List[Dict]] = None):
        """Download newly saved article images (and resolve OG images for any
        saved without one, e.g. Bernama) in the background so manual refreshes
        return immediately without waiting on slow publisher hosts."""
        targets = [u for u in image_urls if u]
        missing = list(missing_image_articles or [])
        if not targets and not missing:
            return
        async def _run():
            try:
                loop = asyncio.get_running_loop()
                if missing:
                    recovered = await loop.run_in_executor(
                        None, self.news_fetcher.fetch_missing_images, missing)
                    for row, img_url in zip(missing, recovered):
                        if img_url:
                            await storage_service.update_article_fields(row["id"], {"image_url": img_url})
                            targets.append(img_url)
                if targets:
                    await loop.run_in_executor(None, image_cache.download_many, targets)
                storage_service.bump_articles_version()
            except Exception as exc:
                logger.debug(f"Background image caching failed: {exc}")
        task = asyncio.create_task(_run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def fetch_and_process_news(self, selected_platforms=None, quick_refresh=False) -> Dict:
        """Fetch news from sources and process them. Returns run stats.
        Fetch + save is serialized via `_fetch_lock`. Slow maintenance
        (image recovery, backfill, rescoring) runs under `_maintenance_lock`
        so manual quick refreshes are never blocked behind maintenance."""
        if self._fetch_lock.locked():
            logger.info("A news fetch cycle is already running; waiting for it to finish instead of starting a duplicate run.")

        stats = {"fetched": 0, "unique": 0, "saved": 0, "started_at": datetime.utcnow().isoformat()}
        saved_images: List[str] = []
        missing_image_articles: List[Dict] = []
        loop = asyncio.get_running_loop()

        async with self._fetch_lock:
            stats, saved_images, missing_image_articles = await self._fetch_and_save_locked(
                selected_platforms, quick_refresh, stats, loop)

        if quick_refresh:
            stats["images_cached"] = 0
            stats["images_backfilled"] = 0
            stats["rescored"] = 0
            if saved_images or missing_image_articles:
                self._schedule_image_cache(saved_images, missing_image_articles)
        elif "error" not in stats:
            async with self._maintenance_lock:
                await self._run_maintenance(stats, saved_images, loop)

        stats["finished_at"] = datetime.utcnow().isoformat()
        self.last_run_at = stats["finished_at"]
        self.last_run_stats = stats
        storage_service.bump_articles_version()      # image copies and run stats changed too
        return stats

    async def _fetch_and_save_locked(self, selected_platforms, quick_refresh, stats, loop):
        from app.services.deduplicator import (
            _is_eligible_for_title_dedup,
            _meaningful_words,
            _publisher_domain,
            normalize_title,
            normalize_url,
        )
        logger.info("Starting news fetch cycle")
        saved_images: List[str] = []
        missing_image_articles: List[Dict] = []
        stats["duplicates_skipped"] = 0
        try:
            # First check (before fetching): load lightweight URL + normalized
            # headline signatures from recent completed articles so duplicate
            # reposts never trigger publisher OG-image fetches.
            (known_urls, known_norm_urls, known_titles_by_domain,
             known_title_words_by_domain) = await storage_service.get_recent_article_signatures(limit=3000)
            all_articles = await loop.run_in_executor(
                None,
                self.news_fetcher.fetch_all_sources,
                selected_platforms,
                known_urls,
                not quick_refresh,
                known_titles_by_domain,
            )
            stats["fetched"] = len(all_articles)
            logger.info(f"Total articles fetched: {len(all_articles)}")

            # Deduplicate within this batch (normalized URLs + normalized/fuzzy headlines)
            unique_articles = self.deduplicator.remove_duplicates(all_articles)
            stats["unique"] = len(unique_articles)
            logger.info(f"After deduplication: {len(unique_articles)} articles")

            # Second check (before processing/saving):
            # 1) Indexed batch lookup on exact stored URLs (covers older articles beyond 3000 too).
            # 2) Canonical URL + same-publisher normalized/fuzzy headline check against recent DB.
            candidate_urls = [a["url"] for a in unique_articles if a.get("url")]
            existing_urls = await storage_service.get_existing_urls(candidate_urls)
            new_articles = []
            duplicates_skipped = 0
            for article in unique_articles:
                url = article.get("url")
                title = article.get("title")
                if not url or url in existing_urls:
                    duplicates_skipped += 1
                    continue
                if self.deduplicator.is_duplicate_of_existing(
                    url,
                    title,
                    known_norm_urls,
                    known_titles_by_domain,
                    known_title_words_by_domain=known_title_words_by_domain,
                ):
                    duplicates_skipped += 1
                    logger.debug(f"Skipping duplicate already in DB: {title} ({url})")
                    continue
                new_articles.append(article)
            stats["duplicates_skipped"] = duplicates_skipped

            saved_count = 0
            if new_articles:
                self._thread_index = await story_threads.build_index()   # recent articles, to find updates
                for article in new_articles:
                    saved = await self.process_article(article, skip_existing_check=True)
                    if saved:
                        saved_count += 1
                        # Update in-memory signatures immediately so later variants
                        # in the same cycle cannot slip past the double check.
                        url = article.get("url")
                        title = article.get("title")
                        nu = normalize_url(url)
                        if nu:
                            known_norm_urls.add(nu)
                        domain = _publisher_domain(url)
                        nt = normalize_title(title)
                        if domain and _is_eligible_for_title_dedup(nt):
                            exact_set = known_titles_by_domain.setdefault(domain, set())
                            if nt not in exact_set:
                                exact_set.add(nt)
                                known_title_words_by_domain.setdefault(domain, []).append(
                                    (nt, _meaningful_words(nt))
                                )
                        img = article.get("image")
                        if img:
                            saved_images.append(img)
                        elif article.get("url"):
                            saved_doc = await storage_service.get_article_by_url(article["url"])
                            if saved_doc and not saved_doc.image_url:
                                missing_image_articles.append({"id": saved_doc.id, "url": saved_doc.url})
            stats["saved"] = saved_count
            logger.info(
                f"News fetch cycle completed. {saved_count} new article(s) saved, "
                f"{duplicates_skipped} duplicate(s) skipped."
            )
        except Exception as e:
            logger.error(f"Error in fetch and process news: {e}", exc_info=True)
            stats["error"] = str(e)
        return stats, saved_images, missing_image_articles

    async def _run_maintenance(self, stats, saved_images, loop):
        """Cache new images, recover missing ones, backfill older cache gaps,
        and refresh recent trust scores. Runs outside `_fetch_lock`."""
        try:
            # Keep a local copy of new images while the publisher is reachable.
            stats["images_cached"] = await loop.run_in_executor(None, image_cache.download_many, saved_images)
            # Self-repair: retry recent articles whose image is still missing.
            recent = await storage_service.get_latest_articles(limit=500, light=True)
            articles_without_image = [
                article for article in recent
                if not article.image_url and article.url
            ][:image_cache.BACKFILL_LIMIT]
            if articles_without_image:
                image_rows = [{"url": article.url} for article in articles_without_image]
                recovered_images = await loop.run_in_executor(
                    None, self.news_fetcher.fetch_missing_images, image_rows)
                recovered_urls = []
                for article, image_url in zip(articles_without_image, recovered_images):
                    if image_url:
                        await storage_service.update_article_fields(article.id, {"image_url": image_url})
                        recovered_urls.append(image_url)
                stats["images_recovered"] = len(recovered_urls)
                stats["recovered_images_cached"] = await loop.run_in_executor(
                    None, image_cache.download_many, recovered_urls)
            missing = [a.image_url for a in recent if a.image_url and not image_cache.has_cached(a.image_url)]
            stats["images_backfilled"] = await loop.run_in_executor(
                None, image_cache.download_many, missing[:image_cache.BACKFILL_LIMIT])
            stats["rescored"] = await self.rescore_recent_articles()
        except Exception as e:
            logger.error(f"Error in post-fetch maintenance: {e}", exc_info=True)
            stats["error"] = str(e)

    async def retag_topics_once(self, migration_id: str = "topics-v2") -> int:
        """One time: classify every stored article again with the current topic
        rules (from its stored text and link). Returns how many changed."""
        if await storage_service.migration_done(migration_id):
            return 0
        changed = 0
        for article in await storage_service.get_all_articles_oldest_first():
            topics = self.topic_classifier.classify_topics(
                article.title, article.description or "", article.content_excerpt or "", url=article.url)
            if topics != list(article.topics or []):
                await storage_service.update_article_fields(article.id, {"topic": topics[0], "topics": topics})
                changed += 1
        await storage_service.mark_migration_done(migration_id, {"changed": changed})
        logger.info(f"Re-tagged topics: {changed} article(s) changed.")
        return changed

    async def scheduled_fetch(self):
        """The automatic run every WORKER_INTERVAL_MINUTES; skipped overnight."""
        if in_quiet_hours():
            logger.info("Overnight pause: automatic news collection skipped.")
            return None
        return await self.fetch_and_process_news()

    async def rescore_recent_articles(self):
        """Refresh the latest 500 records after each batch, plus up to 500 older
        records still scored with a previous formula (so every article moves to
        the current formula within a few runs). Uses an in-memory keyword index
        over the last 72 hours instead of querying MongoDB per article."""
        from datetime import timedelta
        articles = await storage_service.get_latest_articles(limit=500)
        seen = {a.id for a in articles}
        articles += [a for a in await storage_service.get_articles_with_old_score(SCORE_VERSION, limit=500)
                     if a.id not in seen]
        if not articles:
            self.last_rescore_changed = 0
            return 0
        # Build one in-memory keyword index for corroboration lookups (0 per-article DB queries).
        cutoff = datetime.utcnow() - timedelta(hours=72)
        recent_pool = await storage_service.get_articles_since(cutoff, projection=storage_service._MATCH_PROJECTION)
        by_keyword: Dict[str, List[dict]] = {}
        for item in sorted(recent_pool, key=lambda a: a.published_date, reverse=True):
            item_dict = item.dict()
            for kw in set(item.keywords or []):
                by_keyword.setdefault(kw, []).append(item_dict)
        changed = 0
        for article in articles:
            candidates = []
            if article.keywords:
                seen_urls = {article.url}
                matches = {}
                for kw in article.keywords:
                    for cand in by_keyword.get(kw, ()):
                        curl = cand["url"]
                        if curl not in seen_urls and curl not in matches:
                            matches[curl] = cand
                if matches:
                    candidates = sorted(
                        matches.values(), key=lambda c: c["published_date"], reverse=True
                    )[:100]
            result = await self.trust_scorer.calculate_trust_score(article.dict(), candidates)
            # Only write when the score or its evidence changed (the time stamp alone does not count).
            if any(getattr(article, k, None) != v for k, v in result.items() if k != "trust_scored_at"):
                await storage_service.update_article_fields(article.id, result)
                changed += 1
        self.last_rescore_changed = changed
        return len(articles)

    def start(self):
        """Start the background worker: runs once immediately, then on a
        recurring interval (WORKER_INTERVAL_MINUTES)."""
        if not self.running:
            self.scheduler.add_job(
                self.scheduled_fetch,
                IntervalTrigger(minutes=settings.WORKER_INTERVAL_MINUTES),
                id='news_fetch_job',
                replace_existing=True,
                next_run_time=datetime.utcnow()  # kick off an immediate first run
            )
            self.scheduler.start()
            self.running = True
            logger.info(
                f"Background news worker started (fetching every {settings.WORKER_INTERVAL_MINUTES} minutes)."
            )

    def stop(self):
        """Stop the background worker"""
        if self.running:
            self.scheduler.shutdown(wait=False)
            self.running = False
            logger.info("Background worker stopped")


# Create a global instance of the worker for import in other modules
news_worker = NewsWorker()
