from motor.motor_asyncio import AsyncIOMotorClient
from app.core.config import settings
from app.models.user import UserInDB, UserCreate
from app.models.article import ArticleInDB, ArticleCreate
from app.models.interaction import InteractionInDB, InteractionCreate
from app.models.source_credibility import SourceCredibilityInDB, SourceCredibilityCreate
from typing import List, Optional
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

class StorageService:
    def __init__(self):
        self.client = AsyncIOMotorClient(settings.MONGODB_URL, serverSelectionTimeoutMS=5000)
        self.db = self.client[settings.DATABASE_NAME]
        self.users = self.db.users
        self.articles = self.db.articles
        self.interactions = self.db.interactions
        self.source_credibility = self.db.source_credibility
        self.user_library = self.db.user_library
        # In-memory cache for source_credibility (tiny, rarely changes).
        # Keyed by collection object identity so test fixtures swapping the
        # collection always get a fresh cache.
        self._cred_cache_col_id = None
        self._cred_cache = {}
        self._cred_cache_loaded_at = 0.0

    _CRED_CACHE_TTL = 300.0  # 5 minutes

    # Fields omitted when querying articles purely for feed list cards.
    _FEED_LIST_PROJECTION = {
        "content_excerpt": 0,
        "keywords": 0,
        "trust_explanation": 0,
        "trust_components": 0,
        "trust_weights": 0,
        "trust_evidence": 0,
        "trust_content_checks": 0,
        "trust_scored_at": 0,
        "sentiment_score": 0,
    }

    # Minimal projection for corroboration / story grouping / thread indexing.
    _MATCH_PROJECTION = {
        "_id": 1,
        "title": 1,
        "url": 1,
        "source": 1,
        "published_date": 1,
        "description": 1,
        "content_excerpt": 1,
        "summary": 1,
        "topic": 1,
        "keywords": 1,
        "story_id": 1,
        "thread_id": 1,
        "sentiment": 1,
        "tone_label": 1,
        "trust_score": 1,
        "trust_version": 1,
        "processing_status": 1,
    }

    async def ensure_indexes(self):
        """Create indexes needed for data integrity (safe to call repeatedly)."""
        try:
            await self.users.create_index("email", unique=True)
        except Exception as exc:
            logger.warning(f"Could not ensure users.email unique index: {exc}")

        try:
            # Enforce uniqueness on article URL at the database level. This is
            # the authoritative guard against duplicate articles: even if two
            # fetch cycles overlap (e.g. the background worker's startup run
            # racing with a manual "Refresh News" click or the scheduled email
            # job's pre-send refresh), MongoDB itself will reject the second
            # insert instead of silently creating a duplicate row.
            await self.articles.create_index("url", unique=True)
        except Exception as exc:
            logger.warning(f"Could not ensure articles.url unique index: {exc}")

        try:
            # Feed, search and digests read the newest completed articles: this
            # index lets MongoDB read them in order instead of sorting them all.
            await self.articles.create_index([("processing_status", 1), ("published_date", -1)])
            # Related-report lookup during trust scoring (shared keywords, last 72 h).
            await self.articles.create_index([("keywords", 1), ("published_date", -1)])
            # Fast lookup for articles still on an older trust-score formula.
            await self.articles.create_index([("processing_status", 1), ("trust_version", 1), ("published_date", -1)])
            await self.articles.create_index("story_id")
            await self.articles.create_index("thread_id")
            await self.source_credibility.create_index("domain")
        except Exception as exc:
            logger.warning(f"Could not ensure article query indexes: {exc}")

    # User methods
    async def create_user(self, user: UserCreate) -> UserInDB:
        from app.core.security import get_password_hash
        hashed_password = get_password_hash(user.password)
        user_dict = user.dict()
        user_dict["hashed_password"] = hashed_password
        del user_dict["password"]
        user_dict["created_at"] = user_dict["updated_at"] = datetime.utcnow()
        result = await self.users.insert_one(user_dict)
        user_dict["_id"] = str(result.inserted_id)
        return UserInDB(**user_dict)

    async def get_user_by_email(self, email: str) -> Optional[UserInDB]:
        user_doc = await self.users.find_one({"email": email})
        if user_doc:
            user_doc["_id"] = str(user_doc["_id"])
            return UserInDB(**user_doc)
        return None

    async def get_user_by_id(self, user_id: str) -> Optional[UserInDB]:
        from bson import ObjectId
        user_doc = await self.users.find_one({"_id": ObjectId(user_id)})
        if user_doc:
            user_doc["_id"] = str(user_doc["_id"])
            return UserInDB(**user_doc)
        return None

    async def update_user_by_email(self, email: str, update_data: dict) -> Optional[UserInDB]:
        update_data["updated_at"] = datetime.utcnow()
        await self.users.update_one(
            {"email": email},
            {"$set": update_data}
        )
        return await self.get_user_by_email(email)

    async def delete_user_by_email(self, email: str) -> bool:
        """Permanently delete a user account. Returns True if a document was deleted."""
        result = await self.users.delete_one({"email": email})
        return result.deleted_count > 0

    # Article methods
    async def create_article(self, article: ArticleCreate) -> Optional[ArticleInDB]:
        """Insert a new article. Returns None (instead of raising) if an
        article with the same URL already exists, so callers can treat this
        as a normal "already ingested, skip it" outcome rather than a crash -
        this is what actually prevents duplicate news from ever being stored,
        even if two fetch cycles run concurrently."""
        from pymongo.errors import DuplicateKeyError
        try:
            result = await self.articles.insert_one(article.dict())
        except DuplicateKeyError:
            logger.info(f"Skipping duplicate article (URL already exists): {article.url}")
            return None
        article_dict = article.dict()
        article_dict["_id"] = str(result.inserted_id)
        self.bump_articles_version()
        return ArticleInDB(**article_dict)

    async def get_article_by_id(self, article_id: str) -> Optional[ArticleInDB]:
        from bson import ObjectId
        if not ObjectId.is_valid(article_id):
            return None
        article_doc = await self.articles.find_one({"_id": ObjectId(article_id)})
        if article_doc:
            article_doc["_id"] = str(article_doc["_id"])
            return ArticleInDB(**article_doc)
        return None

    async def get_article_by_url(self, url: str) -> Optional[ArticleInDB]:
        article_doc = await self.articles.find_one({"url": url})
        if article_doc:
            article_doc["_id"] = str(article_doc["_id"])
            return ArticleInDB(**article_doc)
        return None

    async def get_recent_urls(self, limit: int = 2000) -> set:
        """Return URLs of the most recent articles without loading full documents."""
        cursor = self.articles.find({}, {"url": 1, "_id": 0}).sort("published_date", -1).limit(limit)
        return {doc["url"] async for doc in cursor if doc.get("url")}

    async def get_recent_article_signatures(self, limit: int = 3000):
        """Return lightweight dedup signatures from the most recent completed
        articles in one index-covered projection query:
        (raw_urls, norm_urls, norm_titles_by_domain, title_words_by_domain)."""
        from app.services.deduplicator import (
            _is_eligible_for_title_dedup,
            _meaningful_words,
            _publisher_domain,
            normalize_title,
            normalize_url,
        )
        raw_urls = set()
        norm_urls = set()
        titles_by_domain = {}
        title_words_by_domain = {}
        cursor = self.articles.find(
            {"processing_status": "completed"},
            {"url": 1, "title": 1, "_id": 0},
        ).sort("published_date", -1).limit(limit)
        async for doc in cursor:
            url = doc.get("url")
            title = doc.get("title")
            if url:
                raw_urls.add(url)
                nu = normalize_url(url)
                if nu:
                    norm_urls.add(nu)
            if url and title:
                domain = _publisher_domain(url)
                nt = normalize_title(title)
                if domain and _is_eligible_for_title_dedup(nt):
                    exact_set = titles_by_domain.setdefault(domain, set())
                    if nt not in exact_set:
                        exact_set.add(nt)
                        title_words_by_domain.setdefault(domain, []).append((nt, _meaningful_words(nt)))
        return raw_urls, norm_urls, titles_by_domain, title_words_by_domain

    async def get_existing_urls(self, urls: List[str]) -> set:
        """Return the subset of `urls` already stored, in a single indexed query."""
        unique = [u for u in set(urls) if u]
        if not unique:
            return set()
        cursor = self.articles.find({"url": {"$in": unique}}, {"url": 1, "_id": 0})
        return {doc["url"] async for doc in cursor if doc.get("url")}

    async def get_articles_by_status(self, status: str, limit: int = 100) -> List[ArticleInDB]:
        cursor = self.articles.find({"processing_status": status}).limit(limit)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def get_latest_articles(self, limit: int = 50, topic: Optional[str] = None, light: bool = False) -> List[ArticleInDB]:
        """Return the most recently published completed articles, newest first.
        If `topic` is given, matches against either the primary `topic` field
        or the `topics` array (an article can belong to up to 3 categories).
        When `light=True`, heavy detail-only fields are omitted by MongoDB."""
        excluded_topics = ["Education", "Lifestyle", "Property", "Malaysia", "World"]
        query = {
            "processing_status": "completed",
            "topic": {"$nin": excluded_topics},
            "topics": {"$nin": excluded_topics}
        }
        if topic and topic.lower() != "all":
            query["$or"] = [{"topic": topic}, {"topics": topic}]
        projection = self._FEED_LIST_PROJECTION if light else None
        cursor = self.articles.find(query, projection).sort("published_date", -1).limit(limit)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            if light:
                doc.setdefault("keywords", [])
            articles.append(ArticleInDB(**doc))
        return articles

    async def get_articles_with_old_score(self, score_version: str, limit: int = 500) -> List[ArticleInDB]:
        """Newest completed articles whose trust score was made by an older formula."""
        query = {"processing_status": "completed", "trust_version": {"$ne": score_version}}
        cursor = self.articles.find(query).sort("published_date", -1).limit(limit)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def get_latest_articles_for_topics(self, topics: List[str], limit: int = 10) -> List[ArticleInDB]:
        """Return the most recent completed articles matching any of the
        given topics, checking both the primary `topic` field and the
        `topics` array (an article can belong to up to 3 categories).
        If `topics` is empty, falls back to the latest articles overall so
        callers (e.g. email digests) always have something to send."""
        query = {"processing_status": "completed"}
        if topics:
            query["$or"] = [{"topic": {"$in": topics}}, {"topics": {"$in": topics}}]
        cursor = self.articles.find(query).sort("published_date", -1).limit(limit)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    @staticmethod
    def visible_filter(publishers: Optional[List[str]] = None) -> dict:
        """Articles a reader can see: completed, in a shown topic, and from
        one of `publishers` (all publishers when None)."""
        import re as _re
        excluded_topics = ["Education", "Lifestyle", "Property", "Malaysia", "World"]
        query = {
            "processing_status": "completed",
            "topic": {"$nin": excluded_topics},
            "topics": {"$nin": excluded_topics},
            "$and": [],
        }
        if publishers:
            query["$and"].append({"$or": [{"source": {"$regex": _re.escape(p), "$options": "i"}} for p in publishers]})
        return query

    @staticmethod
    def search_query(text: str, publishers: Optional[List[str]] = None) -> Optional[dict]:
        """The one search rule used by search, suggestions and their counts:
        a completed article matches when every word of `text` starts a word
        (case-insensitive) in its headline, summary, description or publisher
        ("ring" finds "ringgit" but not "during"), and it comes from one of
        `publishers` (all publishers when None)."""
        import re as _re
        words = [w for w in (text or "").split() if w][:6]
        if not words:
            return None
        fields = ("title", "summary", "description", "source")
        query = StorageService.visible_filter(publishers)
        query["$and"] += [{"$or": [{f: {"$regex": r"\b" + _re.escape(w), "$options": "i"}} for f in fields]}
                          for w in words]
        return query

    async def search_articles(self, text: str, limit: int = 100,
                              publishers: Optional[List[str]] = None) -> List[ArticleInDB]:
        """Matching articles (see search_query), newest first."""
        query = self.search_query(text, publishers)
        if query is None:
            return []
        cursor = self.articles.find(query).sort("published_date", -1).limit(limit)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def count_search(self, text: str, publishers: Optional[List[str]] = None) -> int:
        """Exact number of articles a search for `text` returns."""
        query = self.search_query(text, publishers)
        return await self.articles.count_documents(query) if query else 0

    async def count_articles(self) -> int:
        try:
            return await self.articles.estimated_document_count()
        except Exception:
            return await self.articles.count_documents({})

    async def find_articles_by_keywords(self, keywords: List[str], exclude_url: str, hours: int = 72, limit: int = 100) -> List[ArticleInDB]:
        """Find recently-ingested articles (from any source) sharing at
        least one extracted keyword with the given article, excluding the
        article itself. Used for real cross-source corroboration: if
        multiple independent outlets are reporting the same story, that's
        strong evidence it actually happened, and trust score should reflect
        that instead of staying flat around a default midpoint."""
        if not keywords:
            return []
        from datetime import datetime, timedelta
        cutoff = datetime.utcnow() - timedelta(hours=hours)
        query = {
            "keywords": {"$in": keywords},
            "url": {"$ne": exclude_url},
            "published_date": {"$gte": cutoff},
            "processing_status": "completed"
        }
        cursor = self.articles.find(query, self._MATCH_PROJECTION).sort("published_date", -1).limit(limit)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    # --- story groups (one story reported by several publishers) ---------------

    async def find_story_candidates(self, keywords: List[str], exclude_url: str, published: datetime,
                                    window, limit: int = 200) -> List[ArticleInDB]:
        """Articles sharing a keyword and published within `window` of `published`."""
        if not keywords:
            return []
        query = {"keywords": {"$in": keywords}, "url": {"$ne": exclude_url},
                 "published_date": {"$gte": published - window, "$lte": published + window},
                 "processing_status": "completed"}
        cursor = self.articles.find(query, self._MATCH_PROJECTION).sort("published_date", 1).limit(limit)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def merge_story(self, story_id: str, article_ids: List[str], story_ids: List[str]):
        """Put the given articles, and every article of the given stories, into `story_id`."""
        from bson import ObjectId
        conditions = []
        if article_ids:
            conditions.append({"_id": {"$in": [ObjectId(i) for i in article_ids]}})
        if story_ids:
            conditions.append({"story_id": {"$in": story_ids}})
        if not conditions:
            return
        await self.articles.update_many({"$or": conditions}, {"$set": {"story_id": story_id}})
        self.bump_articles_version()

    async def set_thread(self, thread_id: str, article_ids: List[str]):
        from bson import ObjectId
        if not article_ids:
            return
        await self.articles.update_many({"_id": {"$in": [ObjectId(i) for i in article_ids]}},
                                        {"$set": {"thread_id": thread_id}})
        self.bump_articles_version()

    async def get_articles_by_thread(self, thread_id: str) -> List[ArticleInDB]:
        cursor = self.articles.find({"thread_id": thread_id, "processing_status": "completed"}).sort("published_date", 1)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def count_thread_updates(self, thread_ids) -> dict:
        """Number of stories (updates) in each given thread."""
        thread_ids = [t for t in thread_ids if t]
        if not thread_ids:
            return {}
        pipeline = [{"$match": {"thread_id": {"$in": thread_ids}, "processing_status": "completed"}},
                    {"$group": {"_id": "$thread_id", "stories": {"$addToSet": "$story_id"}}}]
        return {doc["_id"]: len(doc["stories"]) async for doc in self.articles.aggregate(pipeline)}

    async def get_articles_since(self, since: datetime, projection: Optional[dict] = None) -> List[ArticleInDB]:
        cursor = self.articles.find(
            {"processing_status": "completed", "published_date": {"$gte": since}},
            projection,
        ).sort("published_date", 1)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def count_articles_in_developing_stories(self) -> int:
        """Articles in threads that span more than one story."""
        pipeline = [{"$match": {"thread_id": {"$ne": None}}},
                    {"$group": {"_id": "$thread_id", "stories": {"$addToSet": "$story_id"}, "n": {"$sum": 1}}},
                    {"$match": {"stories.1": {"$exists": True}}},
                    {"$group": {"_id": None, "total": {"$sum": "$n"}}}]
        result = [doc async for doc in self.articles.aggregate(pipeline)]
        return result[0]["total"] if result else 0

    async def get_articles_by_story(self, story_id: str) -> List[ArticleInDB]:
        cursor = self.articles.find({"story_id": story_id, "processing_status": "completed"}).sort("published_date", 1)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def get_all_articles_oldest_first(self) -> List[ArticleInDB]:
        cursor = self.articles.find({"processing_status": "completed"}).sort("published_date", 1)
        articles = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            articles.append(ArticleInDB(**doc))
        return articles

    async def count_articles_in_shared_stories(self) -> int:
        pipeline = [{"$match": {"story_id": {"$ne": None}}},
                    {"$group": {"_id": "$story_id", "n": {"$sum": 1}}},
                    {"$match": {"n": {"$gt": 1}}},
                    {"$group": {"_id": None, "total": {"$sum": "$n"}}}]
        result = [doc async for doc in self.articles.aggregate(pipeline)]
        return result[0]["total"] if result else 0

    async def migration_done(self, migration_id: str) -> bool:
        return bool(await self.db.migrations.find_one({"_id": migration_id}))

    async def mark_migration_done(self, migration_id: str, info: Optional[dict] = None):
        await self.db.migrations.update_one(
            {"_id": migration_id}, {"$set": {**(info or {}), "applied_at": datetime.utcnow()}}, upsert=True)

    async def update_article_status(self, article_id: str, status: str, processed_at: Optional[datetime] = None):
        from bson import ObjectId
        from datetime import datetime
        update_dict = {"processing_status": status}
        if processed_at:
            update_dict["processed_at"] = processed_at
        else:
            update_dict["processed_at"] = datetime.utcnow()
        await self.articles.update_one(
            {"_id": ObjectId(article_id)},
            {"$set": update_dict}
        )
        self.bump_articles_version()

    async def update_article_fields(self, article_id: str, update_data: dict):
        from bson import ObjectId
        await self.articles.update_one(
            {"_id": ObjectId(article_id)},
            {"$set": update_data}
        )
        self.bump_articles_version()

    # Articles change only when the news worker saves or rescores them. This
    # counter lets readers (the cached feed) know when their copy is stale.
    articles_version = 0

    def bump_articles_version(self):
        self.articles_version += 1

    # Interaction methods
    async def create_interaction(self, interaction: InteractionCreate) -> InteractionInDB:
        result = await self.interactions.insert_one(interaction.dict())
        interaction_dict = interaction.dict()
        interaction_dict["_id"] = str(result.inserted_id)
        return InteractionInDB(**interaction_dict)

    async def get_interactions_by_user_and_article(self, user_id: str, article_id: str) -> List[InteractionInDB]:
        cursor = self.interactions.find({"user_id": user_id, "article_id": article_id})
        interactions = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            interactions.append(InteractionInDB(**doc))
        return interactions

    # Source credibility methods
    def invalidate_source_credibility_cache(self):
        self._cred_cache = {}
        self._cred_cache_loaded_at = 0.0

    async def create_source_credibility(self, source: SourceCredibilityCreate) -> SourceCredibilityInDB:
        result = await self.source_credibility.insert_one(source.dict())
        source_dict = source.dict()
        source_dict["_id"] = str(result.inserted_id)
        self.invalidate_source_credibility_cache()
        return SourceCredibilityInDB(**source_dict)

    async def get_source_credibility_by_domain(self, domain: str) -> Optional[SourceCredibilityInDB]:
        import time as _time
        now = _time.monotonic()
        col_id = id(self.source_credibility)
        if col_id != self._cred_cache_col_id or (now - self._cred_cache_loaded_at) > self._CRED_CACHE_TTL:
            cache = {}
            async for doc in self.source_credibility.find():
                doc["_id"] = str(doc["_id"])
                cache[doc["domain"]] = SourceCredibilityInDB(**doc)
            self._cred_cache_col_id = col_id
            self._cred_cache = cache
            self._cred_cache_loaded_at = now
        return self._cred_cache.get(domain)

    async def get_all_source_credibility(self) -> List[SourceCredibilityInDB]:
        cursor = self.source_credibility.find()
        sources = []
        async for doc in cursor:
            doc["_id"] = str(doc["_id"])
            sources.append(SourceCredibilityInDB(**doc))
        return sources

    async def follow_new_platforms_once(self, migration_id: str, previous_ids: List[str], new_ids: List[str]) -> int:
        """One time only: accounts that follow every previous publisher also
        follow newly added ones. Accounts that chose fewer publishers keep
        their choice. Returns how many accounts were updated."""
        if await self.db.migrations.find_one({"_id": migration_id}):
            return 0
        query = {"followed_platforms": {"$all": previous_ids, "$size": len(previous_ids)}}
        result = await self.users.update_many(query, {"$addToSet": {"followed_platforms": {"$each": new_ids}}})
        await self.db.migrations.insert_one({"_id": migration_id, "updated_users": result.modified_count,
                                             "applied_at": datetime.utcnow()})
        return result.modified_count

    async def seed_source_credibility(self):
        """Populate known source credibility scores if the collection is
        empty. Without this, every article gets the flat 0.5 (50%) default
        reputation score regardless of how reputable the outlet actually is,
        which is why trust scores previously clustered tightly around
        40-60%. Real, well-established outlets now get meaningfully higher
        baseline scores, and known-corroborating cross-source matches can
        push well-evidenced stories up into the 80-95% range."""
        try:
            known_sources = [
                {"source_name": "Bernama", "domain": "www.bernama.com", "credibility_score": 92, "category": "news_agency"},
                {"source_name": "Bernama", "domain": "bernama.com", "credibility_score": 92, "category": "news_agency"},
                {"source_name": "New Straits Times", "domain": "www.nst.com.my", "credibility_score": 87, "category": "newspaper"},
                {"source_name": "New Straits Times", "domain": "nst.com.my", "credibility_score": 87, "category": "newspaper"},
                {"source_name": "Free Malaysia Today", "domain": "www.freemalaysiatoday.com", "credibility_score": 83, "category": "news_site"},
                {"source_name": "Free Malaysia Today", "domain": "freemalaysiatoday.com", "credibility_score": 83, "category": "news_site"},
                {"source_name": "Malay Mail", "domain": "www.malaymail.com", "credibility_score": 82, "category": "newspaper"},
                {"source_name": "Malay Mail", "domain": "malaymail.com", "credibility_score": 82, "category": "newspaper"},
                {"source_name": "The Sun", "domain": "thesun.my", "credibility_score": 78, "category": "newspaper"},
                {"source_name": "The Sun", "domain": "www.thesun.my", "credibility_score": 78, "category": "newspaper"},
                {"source_name": "The Edge Markets", "domain": "www.theedgemarkets.com", "credibility_score": 86, "category": "business_news"},
                {"source_name": "Astro AWANI", "domain": "www.astroawani.com", "credibility_score": 81, "category": "broadcast_news"},
                {"source_name": "Focus Malaysia", "domain": "focusmalaysia.my", "credibility_score": 74, "category": "news_site"},
                {"source_name": "Reuters", "domain": "www.reuters.com", "credibility_score": 93, "category": "news_agency"},
                {"source_name": "Associated Press", "domain": "apnews.com", "credibility_score": 93, "category": "news_agency"},
                {"source_name": "BBC", "domain": "www.bbc.com", "credibility_score": 91, "category": "broadcast_news"},
                {"source_name": "Channel News Asia", "domain": "www.channelnewsasia.com", "credibility_score": 88, "category": "broadcast_news"},
            ]

            # Add sources that are not stored yet; scores already stored are kept as they are.
            existing = {doc["domain"] async for doc in self.source_credibility.find({}, {"domain": 1})}
            docs = [SourceCredibilityCreate(**s).dict() for s in known_sources if s["domain"] not in existing]
            if docs:
                await self.source_credibility.insert_many(docs)
                self.invalidate_source_credibility_cache()
                logger.info(f"Seeded {len(docs)} known source credibility records.")
        except Exception as exc:
            logger.warning(f"Could not seed source credibility: {exc}")

storage_service = StorageService()