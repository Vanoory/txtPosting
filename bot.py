from __future__ import annotations

import asyncio
import html
import json
import os
import random
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


STATE_PATH = Path(__file__).with_name("bot_state.json")
ENV_PATH = Path(__file__).with_name(".env")
MAX_RECENT_LINKS = 200


def load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        os.environ.setdefault(key, value)


def env_str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return value.strip() if value is not None else default


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def open_url(request: urllib.request.Request, timeout: int = 60, use_system_proxy: bool = False):
    if use_system_proxy:
        return urllib.request.urlopen(request, timeout=timeout)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=timeout)


def now_utc() -> datetime:
    return datetime.now(UTC)


def strip_html(text: str) -> str:
    without_tags = re.sub(r"<[^>]+>", " ", text or "")
    without_entities = html.unescape(without_tags)
    return normalize_whitespace(without_entities)


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def clamp_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def safe_json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def parse_windows(raw_value: str, default: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    windows: list[tuple[int, int, int, int]] = []
    raw_value = raw_value.strip()
    if not raw_value:
        return default

    for chunk in raw_value.split(","):
        part = chunk.strip()
        match = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", part)
        if not match:
            continue
        start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
        if 0 <= start_hour <= 23 and 0 <= end_hour <= 23 and 0 <= start_minute <= 59 and 0 <= end_minute <= 59:
            windows.append((start_hour, start_minute, end_hour, end_minute))

    return windows or default


def format_window(window: tuple[int, int, int, int]) -> str:
    return f"{window[0]:02d}:{window[1]:02d}-{window[2]:02d}:{window[3]:02d}"


def format_windows(windows: list[tuple[int, int, int, int]]) -> str:
    return ", ".join(format_window(window) for window in windows)


def iso_to_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


@dataclass
class Config:
    telegram_token: str
    channel_id: str
    timezone: str
    admin_chat_id: int | None
    polling_timeout: int
    scheduler_sleep_seconds: int
    morning_start_hour: int
    morning_end_hour: int
    news_windows: list[tuple[int, int, int, int]]
    news_posts_per_day: int
    pulse_enabled: bool
    pulse_window: tuple[int, int, int, int]
    pulse_chance: float
    llm_api_key: str
    llm_api_url: str
    llm_model: str
    llm_temperature: float
    lookback_hours: int
    use_system_proxy: bool

    @classmethod
    def from_env(cls) -> "Config":
        default_news_windows = [(11, 0, 13, 30), (16, 0, 19, 0)]
        pulse_default = [(13, 0, 16, 0)]
        pulse_window = parse_windows(env_str("PULSE_WINDOW"), pulse_default)[0]
        llm_api_url = env_str("LLM_API_URL", "https://api.openai.com/v1/chat/completions")

        admin_chat_id_raw = env_str("ADMIN_CHAT_ID")
        admin_chat_id = int(admin_chat_id_raw) if admin_chat_id_raw else None

        return cls(
            telegram_token=env_str("TG_BOT_TOKEN"),
            channel_id=env_str("TG_CHANNEL_ID"),
            timezone=env_str("TIMEZONE", "Europe/Kiev"),
            admin_chat_id=admin_chat_id,
            polling_timeout=max(10, min(env_int("POLLING_TIMEOUT", 50), 60)),
            scheduler_sleep_seconds=max(10, env_int("SCHEDULER_SLEEP_SECONDS", 25)),
            morning_start_hour=max(0, min(env_int("MORNING_START_HOUR", 8), 23)),
            morning_end_hour=max(0, min(env_int("MORNING_END_HOUR", 10), 23)),
            news_windows=parse_windows(env_str("NEWS_WINDOWS"), default_news_windows),
            news_posts_per_day=max(1, min(env_int("NEWS_POSTS_PER_DAY", 2), 2)),
            pulse_enabled=env_bool("PULSE_ENABLED", True),
            pulse_window=pulse_window,
            pulse_chance=max(0.0, min(env_float("PULSE_CHANCE", 0.45), 1.0)),
            llm_api_key=env_str("LLM_API_KEY"),
            llm_api_url=llm_api_url,
            llm_model=env_str("LLM_MODEL", "gpt-4.1-mini"),
            llm_temperature=max(0.1, min(env_float("LLM_TEMPERATURE", 1.0), 1.5)),
            lookback_hours=max(12, min(env_int("NEWS_LOOKBACK_HOURS", 36), 120)),
            use_system_proxy=env_bool("USE_SYSTEM_PROXY", False),
        )

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass
class NewsItem:
    title: str
    link: str
    summary: str
    source: str
    published_at: str
    query: str
    score: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "link": self.link,
            "summary": self.summary,
            "source": self.source,
            "published_at": self.published_at,
            "query": self.query,
            "score": self.score,
        }


class JsonState:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "last_update_id": 0,
                "admin_chat_id": None,
                "drafts": {},
                "recent_news_links": [],
                "awaiting_photo_for": None,
                "awaiting_example_kind": None,
                "schedule": {},
                "settings": {},
            }
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raw = {}
        return {
            "last_update_id": int(raw.get("last_update_id", 0) or 0),
            "admin_chat_id": raw.get("admin_chat_id"),
            "drafts": raw.get("drafts") or {},
            "recent_news_links": raw.get("recent_news_links") or [],
            "awaiting_photo_for": raw.get("awaiting_photo_for"),
            "awaiting_example_kind": raw.get("awaiting_example_kind"),
            "schedule": raw.get("schedule") or {},
            "settings": raw.get("settings") or {},
        }

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    @property
    def last_update_id(self) -> int:
        return int(self.data.get("last_update_id", 0) or 0)

    @last_update_id.setter
    def last_update_id(self, value: int) -> None:
        self.data["last_update_id"] = int(value)
        self.save()

    @property
    def admin_chat_id(self) -> int | None:
        value = self.data.get("admin_chat_id")
        return int(value) if value is not None else None

    @admin_chat_id.setter
    def admin_chat_id(self, value: int | None) -> None:
        self.data["admin_chat_id"] = value
        self.save()

    @property
    def awaiting_photo_for(self) -> str | None:
        return self.data.get("awaiting_photo_for")

    @awaiting_photo_for.setter
    def awaiting_photo_for(self, value: str | None) -> None:
        self.data["awaiting_photo_for"] = value
        self.save()

    @property
    def awaiting_example_kind(self) -> str | None:
        return self.data.get("awaiting_example_kind")

    @awaiting_example_kind.setter
    def awaiting_example_kind(self, value: str | None) -> None:
        self.data["awaiting_example_kind"] = value
        self.save()

    @property
    def schedule(self) -> dict[str, Any]:
        return self.data["schedule"]

    @property
    def drafts(self) -> dict[str, dict[str, Any]]:
        return self.data["drafts"]

    @property
    def settings(self) -> dict[str, Any]:
        return self.data["settings"]

    def upsert_draft(self, draft: dict[str, Any]) -> None:
        self.data["drafts"][draft["id"]] = draft
        self.save()

    def get_draft(self, draft_id: str) -> dict[str, Any] | None:
        return self.data["drafts"].get(draft_id)

    def mark_recent_link(self, link: str) -> None:
        links = self.data["recent_news_links"]
        if link in links:
            links.remove(link)
        links.insert(0, link)
        del links[MAX_RECENT_LINKS:]
        self.save()

    def is_recent_link(self, link: str) -> bool:
        return link in set(self.data.get("recent_news_links") or [])

    def get_examples(self, kind: str) -> list[str]:
        examples_root = self.settings.setdefault("style_examples", {})
        examples = examples_root.setdefault(kind, [])
        return [str(example).strip() for example in examples if str(example).strip()]

    def add_example(self, kind: str, text: str) -> int:
        examples_root = self.settings.setdefault("style_examples", {})
        examples = examples_root.setdefault(kind, [])
        normalized = text.strip()
        if normalized:
            examples.append(normalized)
        examples_root[kind] = examples[-12:]
        self.save()
        return len(examples_root[kind])

    def clear_examples(self, kind: str) -> None:
        examples_root = self.settings.setdefault("style_examples", {})
        examples_root[kind] = []
        self.save()


class TelegramBotApi:
    def __init__(self, token: str, use_system_proxy: bool = False) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}/"
        self.use_system_proxy = use_system_proxy

    async def request(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        return await asyncio.to_thread(self._request_sync, method, payload or {})

    def _request_sync(self, method: str, payload: dict[str, Any]) -> Any:
        url = self.base_url + method
        body = safe_json_dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with open_url(request, timeout=60, use_system_proxy=self.use_system_proxy) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Telegram API error {exc.code}: {details}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Telegram API is unavailable: {exc}") from exc

        parsed = json.loads(raw)
        if not parsed.get("ok"):
            raise RuntimeError(f"Telegram API rejected {method}: {parsed}")
        return parsed["result"]


class NewsClient:
    SEARCH_QUERIES = [
        "bitcoin OR btc futures OR perpetual OR derivatives OR liquidation OR open interest OR funding rate",
        "bitcoin ETF OR ethereum ETF OR crypto inflows OR institutional demand bitcoin",
        "Federal Reserve OR FOMC OR CPI OR PCE OR inflation OR yields bitcoin OR crypto market",
        "oil OR dollar OR treasury yields OR tariff OR Iran risk assets bitcoin crypto",
    ]

    CRYPTO_TERMS = {
        "bitcoin",
        "btc",
        "ethereum",
        "eth",
        "crypto",
        "cryptocurrency",
        "stablecoin",
        "usdt",
        "usdc",
        "solana",
        "binance",
        "coinbase",
        "etf",
    }

    DERIVATIVES_TERMS = {
        "futures",
        "future",
        "perpetual",
        "perp",
        "derivatives",
        "options",
        "open interest",
        "funding",
        "funding rate",
        "liquidation",
        "liquidations",
        "longs",
        "shorts",
        "leverage",
        "cme",
        "basis",
        "volatility",
        "gamma",
    }

    MACRO_TERMS = {
        "federal reserve",
        "fed",
        "fomc",
        "cpi",
        "pce",
        "inflation",
        "rates",
        "rate cut",
        "rate hike",
        "treasury",
        "treasuries",
        "yield",
        "yields",
        "dollar",
        "dxy",
        "liquidity",
        "jobs report",
        "nonfarm",
        "nfp",
        "payrolls",
        "powell",
        "oil",
        "tariff",
        "iran",
    }

    NOISE_TERMS = {
        "nft",
        "gaming",
        "metaverse",
        "airdrops",
        "celebrity",
        "collection",
        "auction",
        "soccer",
    }

    TRUSTED_SOURCES = {
        "Reuters",
        "Bloomberg",
        "CoinDesk",
        "Cointelegraph",
        "The Block",
        "Decrypt",
        "CNBC",
        "CryptoSlate",
    }

    def __init__(self, config: Config, state: JsonState) -> None:
        self.config = config
        self.state = state

    async def fetch_candidates(self, keep_recent: bool = False) -> list[NewsItem]:
        tasks = [self._fetch_query(query) for query in self.SEARCH_QUERIES]
        buckets = await asyncio.gather(*tasks, return_exceptions=True)
        candidates: list[NewsItem] = []
        seen: set[str] = set()

        for bucket in buckets:
            if isinstance(bucket, Exception):
                continue
            for item in bucket:
                signature = (item.link or item.title).strip().lower()
                if not signature or signature in seen:
                    continue
                seen.add(signature)
                if not keep_recent and self.state.is_recent_link(item.link):
                    continue
                candidates.append(item)

        candidates.sort(key=lambda item: item.score, reverse=True)
        return candidates

    async def pick_best(self) -> NewsItem | None:
        candidates = await self.fetch_candidates(keep_recent=False)
        if candidates:
            return candidates[0]
        relaxed = await self.fetch_candidates(keep_recent=True)
        return relaxed[0] if relaxed else None

    async def _fetch_query(self, query: str) -> list[NewsItem]:
        encoded = urllib.parse.quote(query)
        url = f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en"
        raw_xml = await asyncio.to_thread(self._download_text, url)
        return self._parse_feed(raw_xml, query)

    def _download_text(self, url: str) -> str:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            },
            method="GET",
        )
        with open_url(request, timeout=30, use_system_proxy=self.config.use_system_proxy) as response:
            return response.read().decode("utf-8", errors="replace")

    def _parse_feed(self, raw_xml: str, query: str) -> list[NewsItem]:
        root = ET.fromstring(raw_xml)
        items: list[NewsItem] = []
        cutoff = now_utc() - timedelta(hours=self.config.lookback_hours)

        for node in root.findall("./channel/item"):
            title = normalize_whitespace(node.findtext("title", default=""))
            link = normalize_whitespace(node.findtext("link", default=""))
            description = strip_html(node.findtext("description", default=""))
            source = normalize_whitespace(node.findtext("source", default="Google News"))
            published_raw = normalize_whitespace(node.findtext("pubDate", default=""))
            published_dt = self._parse_pubdate(published_raw)
            if not title or not link or published_dt is None:
                continue
            if published_dt < cutoff:
                continue

            cleaned_title = re.sub(r"\s+-\s+[^-]+$", "", title).strip()
            if not self._is_trade_relevant(cleaned_title, description, query):
                continue
            score = self._score_item(cleaned_title, description, source, published_dt)
            if score < 8:
                continue
            items.append(
                NewsItem(
                    title=cleaned_title,
                    link=link,
                    summary=description,
                    source=source or "Google News",
                    published_at=published_dt.isoformat(),
                    query=query,
                    score=score,
                )
            )

        return items

    def _parse_pubdate(self, raw_value: str) -> datetime | None:
        if not raw_value:
            return None
        try:
            parsed = parsedate_to_datetime(raw_value)
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def _contains_any(self, haystack: str, tokens: set[str]) -> bool:
        return any(token in haystack for token in tokens)

    def _is_trade_relevant(self, title: str, summary: str, query: str) -> bool:
        haystack = f"{title} {summary}".lower()
        query_lower = query.lower()

        has_crypto = self._contains_any(haystack, self.CRYPTO_TERMS)
        has_derivatives = self._contains_any(haystack, self.DERIVATIVES_TERMS)
        has_macro = self._contains_any(haystack, self.MACRO_TERMS)
        has_noise = self._contains_any(haystack, self.NOISE_TERMS)
        query_is_macro = self._contains_any(query_lower, self.MACRO_TERMS)
        query_is_derivatives = self._contains_any(query_lower, self.DERIVATIVES_TERMS)

        if has_noise and not (has_crypto and has_derivatives):
            return False
        if has_crypto and (has_derivatives or has_macro):
            return True
        if has_crypto:
            return True
        if has_derivatives and ("bitcoin" in query_lower or "crypto" in query_lower):
            return True
        if has_macro and query_is_macro:
            return True
        if has_derivatives and query_is_derivatives:
            return True
        return False

    def _score_item(self, title: str, summary: str, source: str, published_at: datetime) -> float:
        haystack = f"{title} {summary}".lower()
        score = 0.0

        weights = {
            "bitcoin": 8,
            "btc": 8,
            "ethereum": 5,
            "eth": 5,
            "crypto": 4,
            "cryptocurrency": 4,
            "stablecoin": 3,
            "usdt": 3,
            "usdc": 3,
            "futures": 8,
            "future": 6,
            "perpetual": 8,
            "perp": 6,
            "derivatives": 7,
            "options": 5,
            "open interest": 9,
            "funding": 7,
            "funding rate": 9,
            "liquidation": 9,
            "liquidations": 9,
            "longs": 4,
            "shorts": 4,
            "leverage": 5,
            "cme": 5,
            "basis": 3,
            "volatility": 4,
            "federal reserve": 5,
            "fed": 5,
            "fomc": 6,
            "inflation": 5,
            "cpi": 6,
            "pce": 5,
            "powell": 4,
            "rates": 4,
            "yield": 4,
            "yields": 4,
            "treasury": 4,
            "treasuries": 4,
            "dollar": 4,
            "dxy": 5,
            "sec": 4,
            "etf": 7,
            "regulation": 3,
            "approval": 3,
            "inflows": 6,
            "outflows": 6,
            "tariff": 3,
            "trump": 2,
            "iran": 3,
            "oil": 4,
            "liquidity": 5,
            "market": 2,
            "trading": 3,
            "risk assets": 4,
            "exchange": 2,
        }
        for token, weight in weights.items():
            if token in haystack:
                score += weight

        if self._contains_any(haystack, self.CRYPTO_TERMS) and self._contains_any(haystack, self.DERIVATIVES_TERMS):
            score += 10
        if self._contains_any(haystack, self.CRYPTO_TERMS) and self._contains_any(haystack, self.MACRO_TERMS):
            score += 6
        if source in self.TRUSTED_SOURCES:
            score += 2
        if self._contains_any(haystack, self.NOISE_TERMS):
            score -= 8

        age_hours = max((now_utc() - published_at).total_seconds() / 3600, 0.0)
        score += max(0.0, 8.0 - min(age_hours, 8.0))
        return score


class PostWriter:
    TARGET_LENGTHS = {
        "morning": 420,
        "news": 520,
        "pulse": 360,
    }
    BANNED_SLANG = {
        "биткович",
        "битковичи",
        "битковчики",
        "битки",
        "эфирчик",
        "эфирчики",
        "криптаны",
        "хомяки",
    }
    DERIVATIVE_CLAIMS = {
        "open interest",
        "oi",
        "funding",
        "funding rate",
        "ликвидац",
        "long",
        "short",
    }

    def __init__(self, config: Config, state: JsonState) -> None:
        self.config = config
        self.state = state

    async def build_morning_post(self, news_items: list[NewsItem]) -> str:
        llm_text = await self._maybe_llm_morning(news_items)
        if llm_text:
            fitted = self._fit_post(llm_text, "morning")
            if self._is_valid_general_post(fitted):
                return fitted
        return self._fit_post(self._build_morning_fallback(news_items), "morning")

    async def build_news_post(self, item: NewsItem) -> str:
        llm_text = await self._maybe_llm_news(item)
        if llm_text:
            fitted = self._fit_post(llm_text, "news")
            if self._is_valid_news_post(item, fitted):
                return fitted
        return self._fit_post(self._build_news_fallback(item), "news")

    async def build_pulse_post(self, news_items: list[NewsItem]) -> str:
        llm_text = await self._maybe_llm_pulse(news_items)
        if llm_text:
            fitted = self._fit_post(llm_text, "pulse")
            if self._is_valid_general_post(fitted):
                return fitted
        return self._fit_post(self._build_pulse_fallback(news_items), "pulse")

    async def rewrite_post(self, draft: dict[str, Any]) -> str:
        kind = draft.get("kind")
        llm_text = await self._maybe_llm_rewrite(draft)
        if llm_text:
            fitted = self._fit_post(llm_text, kind or "news")
            if kind != "news" and self._is_valid_general_post(fitted):
                return fitted
            if draft.get("context"):
                item = self._news_from_context(draft["context"])
                if self._is_valid_news_post(item, fitted):
                    return fitted

        if kind == "news" and draft.get("context"):
            item = self._news_from_context(draft["context"])
            return self._fit_post(self._build_news_fallback(item), "news")
        if kind == "morning":
            items = [self._news_from_context(item) for item in draft.get("context", {}).get("headlines", [])]
            return self._fit_post(self._build_morning_fallback(items), "morning")
        items = [self._news_from_context(item) for item in draft.get("context", {}).get("headlines", [])]
        return self._fit_post(self._build_pulse_fallback(items), "pulse")

    def _news_from_context(self, payload: dict[str, Any]) -> NewsItem:
        return NewsItem(
            title=payload.get("title", ""),
            link=payload.get("link", ""),
            summary=payload.get("summary", ""),
            source=payload.get("source", ""),
            published_at=payload.get("published_at", now_utc().isoformat()),
            query=payload.get("query", ""),
            score=float(payload.get("score", 0.0) or 0.0),
        )

    def _examples_for(self, kind: str) -> list[str]:
        return self.state.get_examples(kind)

    def _examples_block(self, kind: str, limit: int = 3) -> str:
        examples = self._examples_for(kind)[:limit]
        if not examples:
            return ""
        block = "\n\n".join(f"Пример {index}:\n{example}" for index, example in enumerate(examples, 1))
        return (
            "\n\nОриентируйся по тону и подаче на примеры ниже, но не копируй их дословно:\n"
            f"{block}"
        )

    async def _maybe_llm_news(self, item: NewsItem) -> str | None:
        prompt = (
            "Напиши короткий новостной пост для закрытого Telegram-канала по трейдингу. "
            "Стиль очень простой и человеческий, как обычный автор телеграм-канала, без пафоса, без метафор, "
            "без странных образов и без сленга. "
            "Длина небольшая: 2 коротких абзаца, примерно на 6-10 строк в Telegram. "
            "Нужно коротко объяснить, что произошло и почему это может быть важно для Bitcoin, Ethereum или общего крипторынка. "
            "Нельзя придумывать цены, funding, open interest, ликвидации и любые метрики, если их нет во входных данных. "
            "Если данных мало, не выдумывай аналитику, а пиши осторожно и просто. Без хэштегов, без эмодзи, без списков."
        )
        user_text = (
            f"Заголовок: {item.title}\n"
            f"Источник: {item.source}\n"
            f"Кратко: {item.summary}\n"
            f"Ссылка: {item.link}\n"
        )
        return await self._llm_chat(prompt, user_text + self._examples_block("news"))

    async def _maybe_llm_morning(self, news_items: list[NewsItem]) -> str | None:
        headlines = "\n".join(f"- {item.title}" for item in news_items[:3]) or "- Без ярких новостей с утра"
        prompt = (
            "Напиши утренний пост для Telegram-канала по трейдингу. "
            "Стиль максимально простой: как в живом канале, коротко, спокойно, по-человечески. "
            "Никаких метафор, художественных фраз, странных сравнений и сложных оборотов. "
            "2 коротких абзаца или 3-4 коротких предложения, примерно на 5-8 строк в Telegram. "
            "Можно упомянуть 1-2 темы с утра, но без выдуманных фактов."
        )
        return await self._llm_chat(prompt, f"Актуальные темы с утра:\n{headlines}" + self._examples_block("morning"))

    async def _maybe_llm_pulse(self, news_items: list[NewsItem]) -> str | None:
        headlines = "\n".join(f"- {item.title}" for item in news_items[:2]) or "- Сильного новостного драйвера нет"
        prompt = (
            "Напиши короткий промежуточный пост для Telegram-канала по трейдингу. "
            "Это не новость, а обычный живой пост в стиле: сажусь смотреть рынок, есть такой-то фон, дальше смотрим реакцию. "
            "Очень просто, без пафоса, без метафор и без сложных формулировок. "
            "2 коротких абзаца или 3-4 коротких предложения, примерно на 4-7 строк в Telegram."
        )
        return await self._llm_chat(prompt, f"Контекст по рынку:\n{headlines}" + self._examples_block("pulse"))

    async def _maybe_llm_rewrite(self, draft: dict[str, Any]) -> str | None:
        kind = draft.get("kind", "news")
        prompt = (
            "Перепиши пост для Telegram-канала по трейдингу. "
            "Смысл сохрани, но сделай формулировки проще, короче и живее. "
            "Никаких метафор, странных слов и псевдоумных оборотов. "
            "Не добавляй выдуманных фактов, цен, метрик и рыночных данных. "
            "Не используй сленг вроде битковчики, битки, хомяки. "
            "Сделай короче и плотнее. Без хэштегов, без эмодзи."
        )
        return await self._llm_chat(prompt, draft.get("text", "") + self._examples_block(kind))

    async def _llm_chat(self, system_prompt: str, user_prompt: str) -> str | None:
        if not self.config.llm_api_key:
            return None

        payload = {
            "model": self.config.llm_model,
            "temperature": self.config.llm_temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        request = urllib.request.Request(
            self.config.llm_api_url,
            data=safe_json_dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {self.config.llm_api_key}",
            },
            method="POST",
        )
        try:
            raw = await asyncio.to_thread(self._read_request, request)
        except Exception:
            return None

        try:
            parsed = json.loads(raw)
            content = parsed["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            return None

        return self._clean_generated_text(content)

    def _read_request(self, request: urllib.request.Request) -> str:
        with open_url(request, timeout=60, use_system_proxy=self.config.use_system_proxy) as response:
            return response.read().decode("utf-8", errors="replace")

    def _build_morning_fallback(self, news_items: list[NewsItem]) -> str:
        opener = random.choice(
            [
                "Доброе утро!",
                "Всем привет!",
                "Всех приветствую!",
            ]
        )
        body = random.choice(
            [
                "Сажусь смотреть рынок и разбирать фон на утро.",
                "Сейчас пробегусь по графикам и посмотрю, что у нас по рынку.",
                "С утра сажусь разбирать рынок и смотреть, где может появиться движение.",
            ]
        )
        closer = random.choice(
            [
                "Если появится что-то интересное, дальше уже буду от этого отталкиваться.",
                "Дальше смотрим по реакции рынка.",
                "Если рынок даст что-то понятное, дальше уже будем работать от этого.",
            ]
        )

        themes: list[str] = []
        for item in news_items[:2]:
            theme = self._headline_to_theme(item.title)
            if theme and theme not in themes:
                themes.append(theme)

        lines = [opener, "", body]
        if themes:
            lines.append(f"С утра в фокусе {themes[0]}.")
        lines.extend(["", closer])
        return self._clean_generated_text("\n".join(lines))

    def _build_news_fallback(self, item: NewsItem) -> str:
        title = item.title.rstrip(".")
        summary_text = item.summary
        if summary_text:
            summary_text = self._trim_to_sentence(summary_text.rstrip("."), 180)
        else:
            summary_text = "Подробностей пока немного, но сам заголовок уже важный для рынка."

        impact = self._market_impact_line(item)
        post = "\n\n".join(
            [
                f"Сейчас в фокусе такая новость: {title}.",
                f"{summary_text} {impact}",
            ]
        )
        return self._clean_generated_text(post)

    def _build_pulse_fallback(self, news_items: list[NewsItem]) -> str:
        opener = random.choice(
            [
                "Всех приветствую!",
                "На связи.",
                "Коротко по рынку.",
            ]
        )
        body = random.choice(
            [
                "В ближайшее время сажусь смотреть рынок более плотно.",
                "Сейчас еще раз пробегусь по графикам и по фону.",
                "Чуть позже детальнее разберу рынок и посмотрю, где есть смысл работать.",
            ]
        )
        ending = random.choice(
            [
                "Пока без спешки, сначала смотрим реакцию.",
                "Если появится что-то понятное, дальше уже будем от этого отталкиваться.",
                "Посмотрим, даст ли рынок нормальную реакцию.",
            ]
        )

        post_lines = [opener, "", body]
        if news_items:
            post_lines.append(f"Из фона сейчас отмечу {self._headline_to_theme(news_items[0].title)}.")
        post_lines.extend(["", ending])
        return self._clean_generated_text("\n".join(post_lines))

    def _headline_to_theme(self, title: str) -> str:
        lower = title.lower()
        if any(token in lower for token in ["futures", "perpetual", "perp", "derivatives", "open interest", "funding", "liquidation"]):
            return "фьючи и общий фон по деривативам"
        if any(token in lower for token in ["federal reserve", "fed", "fomc", "cpi", "inflation", "rates"]):
            return "ФРС, ставку и макрофон"
        if any(token in lower for token in ["sec", "etf", "regulation"]):
            return "ETF и регуляторный фон"
        if any(token in lower for token in ["trump", "tariff", "iran", "oil"]):
            return "геополитику и внешний фон"
        if any(token in lower for token in ["bitcoin", "btc", "crypto", "ethereum", "eth"]):
            return "движение по Bitcoin и общей крипте"
        return "общий фон по рынку"

    def _market_impact_line(self, item: NewsItem) -> str:
        lower = f"{item.title} {item.summary}".lower()
        if any(token in lower for token in ["futures", "perpetual", "perp", "derivatives", "open interest", "funding", "liquidation"]):
            return (
                "Для трейдеров это важно в первую очередь через фьючерсы и общий настрой по рынку."
            )
        if any(token in lower for token in ["federal reserve", "fed", "fomc", "inflation", "cpi", "rates"]):
            return (
                "Для крипты это важно, потому что такие новости влияют на ликвидность и аппетит к риску, а значит и на движение Bitcoin."
            )
        if any(token in lower for token in ["sec", "etf", "regulation"]):
            return (
                "Для крипторынка это важно через ETF, институциональный спрос и общее отношение к рынку."
            )
        if any(token in lower for token in ["trump", "tariff", "iran", "oil", "war", "geopolit"]):
            return (
                "Такие новости часто меняют общее настроение по риску, а это потом быстро долетает и до крипты."
            )
        if any(token in lower for token in ["bitcoin", "btc", "ethereum", "eth", "crypto", "exchange"]):
            return (
                "Для крипты это важно через спрос, ликвидность и общую реакцию участников рынка."
            )
        return (
            "Даже если новость не про крипту напрямую, через общий фон она все равно может отразиться на Bitcoin и на рынке в целом."
        )

    def _clean_generated_text(self, text: str) -> str:
        cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
        return cleaned.strip()

    def _normalize_check_text(self, text: str) -> str:
        return normalize_whitespace(text).lower().replace("ё", "е")

    def _contains_banned_slang(self, text: str) -> bool:
        normalized = self._normalize_check_text(text)
        return any(token in normalized for token in self.BANNED_SLANG)

    def _contains_unsourced_prices(self, item: NewsItem, text: str) -> bool:
        source_text = self._normalize_check_text(f"{item.title} {item.summary}")
        text_normalized = self._normalize_check_text(text)

        source_has_price = bool(re.search(r"[$€£¥]\s?\d|\b\d[\d\s.,]*\s?(usd|eur|dollars?)\b", source_text))
        if source_has_price:
            return False

        asset_price_pattern = re.compile(
            r"(bitcoin|btc|ethereum|eth)[^.\n]{0,24}([$€£¥]\s?\d[\d\s.,k]*|\b\d[\d\s.,]*\s?(k|тыс|usd|доллар))",
            re.IGNORECASE,
        )
        return bool(asset_price_pattern.search(text_normalized))

    def _contains_unsourced_derivatives(self, item: NewsItem, text: str) -> bool:
        source_text = self._normalize_check_text(f"{item.title} {item.summary}")
        text_normalized = self._normalize_check_text(text)

        for token in self.DERIVATIVE_CLAIMS:
            if token in text_normalized and token not in source_text:
                return True
        return False

    def _looks_truncated(self, text: str) -> bool:
        stripped = text.strip()
        if stripped.endswith("...") or stripped.endswith("…"):
            return True
        return stripped[-1:] not in {".", "!", "?"}

    def _is_valid_general_post(self, text: str) -> bool:
        if not text.strip():
            return False
        if self._contains_banned_slang(text):
            return False
        if self._looks_truncated(text):
            return False
        return True

    def _is_valid_news_post(self, item: NewsItem, text: str) -> bool:
        if not text.strip():
            return False
        if self._contains_banned_slang(text):
            return False
        if self._contains_unsourced_prices(item, text):
            return False
        if self._contains_unsourced_derivatives(item, text):
            return False
        if self._looks_truncated(text):
            return False
        return True

    def _trim_to_sentence(self, text: str, limit: int) -> str:
        trimmed = text.strip()
        if len(trimmed) <= limit and trimmed[-1:] in {".", "!", "?"}:
            return trimmed

        shortened = trimmed[:limit].rstrip()
        sentence_positions = [shortened.rfind(mark) for mark in (".", "!", "?")]
        best_sentence_end = max(sentence_positions)
        if best_sentence_end >= max(60, limit // 2):
            shortened = shortened[: best_sentence_end + 1].rstrip()
        else:
            comma_end = max(shortened.rfind(","), shortened.rfind(";"), shortened.rfind(":"))
            if comma_end >= max(60, limit // 2):
                shortened = shortened[:comma_end].rstrip()

        if shortened[-1:] not in {".", "!", "?"}:
            shortened += "."
        return shortened

    def _fit_post(self, text: str, kind: str) -> str:
        limit = self.TARGET_LENGTHS.get(kind, 450)
        cleaned = self._clean_generated_text(text)
        if len(cleaned) <= limit:
            return self._trim_to_sentence(cleaned, limit)

        paragraphs = [part.strip() for part in cleaned.split("\n\n") if part.strip()]
        fitted: list[str] = []

        for paragraph in paragraphs:
            candidate = "\n\n".join(fitted + [paragraph]).strip()
            if len(candidate) <= limit:
                fitted.append(paragraph)
                continue

            remaining = limit - len("\n\n".join(fitted).strip())
            if fitted:
                remaining -= 2
            if remaining < 80:
                break

            shortened = self._trim_to_sentence(paragraph, remaining)
            fitted.append(shortened)
            break

        compact = "\n\n".join(part for part in fitted if part).strip()
        if compact:
            return self._trim_to_sentence(compact, limit)
        return self._trim_to_sentence(cleaned, limit)


class ChannelManagerBot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.state = JsonState(STATE_PATH)
        if self.config.admin_chat_id is None and self.state.admin_chat_id is not None:
            self.config.admin_chat_id = self.state.admin_chat_id
        self.api = TelegramBotApi(config.telegram_token, use_system_proxy=config.use_system_proxy)
        self.news = NewsClient(config, self.state)
        self.writer = PostWriter(config, self.state)
        self.polling_failures = 0
        self.scheduler_failures = 0
        self.last_reported_errors: dict[str, datetime] = {}

    def parse_post_kind(self, raw_value: str) -> str | None:
        value = raw_value.strip().lower()
        aliases = {
            "morning": "morning",
            "утро": "morning",
            "утренний": "morning",
            "news": "news",
            "новость": "news",
            "новости": "news",
            "pulse": "pulse",
            "live": "pulse",
            "author": "pulse",
            "авторский": "pulse",
            "промежуточный": "pulse",
        }
        return aliases.get(value)

    def post_kind_label(self, kind: str) -> str:
        return {
            "morning": "утренних",
            "news": "новостных",
            "pulse": "авторских",
        }.get(kind, kind)

    def get_morning_window(self) -> tuple[int, int, int, int]:
        raw = str(self.state.settings.get("morning_window") or "").strip()
        fallback = [(self.config.morning_start_hour, 0, self.config.morning_end_hour, 0)]
        return parse_windows(raw, fallback)[0]

    def get_news_windows(self) -> list[tuple[int, int, int, int]]:
        raw = str(self.state.settings.get("news_windows") or "").strip()
        return parse_windows(raw, self.config.news_windows)

    def get_pulse_window(self) -> tuple[int, int, int, int]:
        raw = str(self.state.settings.get("pulse_window") or "").strip()
        return parse_windows(raw, [self.config.pulse_window])[0]

    def is_pulse_enabled(self) -> bool:
        stored = self.state.settings.get("pulse_enabled")
        if stored is None:
            return self.config.pulse_enabled
        return bool(stored)

    def reset_schedule(self) -> None:
        self.state.schedule.clear()
        self.state.save()

    async def bootstrap(self) -> None:
        if not self.config.telegram_token:
            raise SystemExit("TG_BOT_TOKEN is required")
        if not self.config.channel_id:
            raise SystemExit("TG_CHANNEL_ID is required")
        try:
            await self.api.request("deleteWebhook", {"drop_pending_updates": False})
        except Exception:
            pass

    async def run(self) -> None:
        await asyncio.gather(self.polling_loop(), self.scheduler_loop())

    async def polling_loop(self) -> None:
        while True:
            payload = {
                "offset": self.state.last_update_id + 1,
                "timeout": self.config.polling_timeout,
                "allowed_updates": ["message", "callback_query"],
            }
            try:
                updates = await self.api.request("getUpdates", payload)
            except Exception as exc:
                self.polling_failures += 1
                await self._report_error(
                    "polling",
                    f"Проблема с Telegram polling: {exc}",
                    every_failures=4,
                    cooldown_seconds=900,
                )
                await asyncio.sleep(min(30, 5 * self.polling_failures))
                continue
            self.polling_failures = 0

            for update in updates:
                self.state.last_update_id = update["update_id"]
                try:
                    await self.handle_update(update)
                except Exception as exc:
                    await self._report_error("update", f"Ошибка при обработке апдейта: {exc}", cooldown_seconds=300)

    async def scheduler_loop(self) -> None:
        while True:
            try:
                await self.ensure_daily_schedule()
                await self.check_due_jobs()
            except Exception as exc:
                self.scheduler_failures += 1
                await self._report_error(
                    "scheduler",
                    f"Проблема в планировщике: {exc}",
                    every_failures=2,
                    cooldown_seconds=900,
                )
            else:
                self.scheduler_failures = 0
            await asyncio.sleep(self.config.scheduler_sleep_seconds)

    async def ensure_daily_schedule(self) -> None:
        now_local = now_utc().astimezone(self.config.tzinfo)
        schedule = self.state.schedule
        today = now_local.date().isoformat()
        if schedule.get("date") == today:
            return

        news_slots: list[str] = []
        for window in self.get_news_windows():
            planned_dt = self._pick_time_in_window(now_local.date(), window, now_local=now_local)
            if planned_dt is not None:
                news_slots.append(planned_dt.isoformat())
        news_slots.sort()

        next_pulse = None
        if self.is_pulse_enabled() and random.random() <= self.config.pulse_chance:
            pulse_dt = self._pick_time_in_window(now_local.date(), self.get_pulse_window(), now_local=now_local)
            next_pulse = pulse_dt.isoformat() if pulse_dt else None

        morning_dt = self._pick_time_in_window(now_local.date(), self.get_morning_window(), now_local=now_local)
        schedule.clear()
        schedule.update(
            {
                "date": today,
                "next_morning_at": morning_dt.isoformat() if morning_dt else None,
                "next_news_slots": news_slots,
                "next_pulse_at": next_pulse,
            }
        )
        self.state.save()

    async def check_due_jobs(self) -> None:
        if not self.config.admin_chat_id:
            return

        now_local = now_utc().astimezone(self.config.tzinfo)
        schedule = self.state.schedule

        morning_at = iso_to_dt(schedule.get("next_morning_at"))
        if morning_at and now_local >= morning_at:
            schedule["next_morning_at"] = None
            self.state.save()
            await self.generate_morning_draft(trigger="auto")

        pulse_at = iso_to_dt(schedule.get("next_pulse_at"))
        if pulse_at and now_local >= pulse_at:
            schedule["next_pulse_at"] = None
            self.state.save()
            await self.generate_pulse_draft(trigger="auto")

        slots = list(schedule.get("next_news_slots") or [])
        remaining: list[str] = []
        for raw_slot in slots:
            slot_dt = iso_to_dt(raw_slot)
            if slot_dt and now_local >= slot_dt:
                await self.generate_news_draft(trigger="auto")
            else:
                remaining.append(raw_slot)
        if remaining != slots:
            schedule["next_news_slots"] = remaining
            self.state.save()

    def _pick_time_in_window(
        self,
        day: datetime.date,
        window: tuple[int, int, int, int],
        now_local: datetime | None = None,
    ) -> datetime | None:
        start_hour, start_minute, end_hour, end_minute = window
        tz = self.config.tzinfo
        start_dt = datetime(day.year, day.month, day.day, start_hour, start_minute, tzinfo=tz)
        end_dt = datetime(day.year, day.month, day.day, end_hour, end_minute, tzinfo=tz)
        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(hours=1)

        if now_local and now_local.date() == day:
            lower_bound = max(start_dt, now_local + timedelta(minutes=1))
        else:
            lower_bound = start_dt

        if lower_bound >= end_dt:
            return None

        seconds = int((end_dt - lower_bound).total_seconds())
        offset = random.randint(0, max(seconds, 1))
        return lower_bound + timedelta(seconds=offset)

    async def show_schedule(self, chat_id: int) -> None:
        morning = format_window(self.get_morning_window())
        news = format_windows(self.get_news_windows())
        pulse = format_window(self.get_pulse_window())
        pulse_state = "on" if self.is_pulse_enabled() else "off"
        text = (
            "Текущее расписание:\n"
            f"Утренний пост: {morning}\n"
            f"Новости: {news}\n"
            f"Промежуточный пост: {pulse} ({pulse_state})\n\n"
            "Команды:\n"
            "/setmorning 08:00-10:00\n"
            "/setnews 11:00-13:30,16:00-19:00\n"
            "/setpulse 13:00-16:00\n"
            "/pulseon\n"
            "/pulseoff"
        )
        await self.send_text(chat_id, text)

    async def update_schedule_setting(self, chat_id: int, key: str, raw_value: str, expected_count: int | None = None) -> None:
        windows = parse_windows(raw_value, [])
        if not windows:
            await self.send_text(chat_id, "Не смог прочитать время. Формат нужен такой: 08:00-10:00")
            return
        if expected_count is not None and len(windows) != expected_count:
            await self.send_text(chat_id, "Для этой команды нужен ровно один диапазон времени.")
            return
        if len(windows) > 2:
            await self.send_text(chat_id, "Слишком много диапазонов. Для новостей оставь максимум два окна.")
            return
        self.state.settings[key] = format_windows(windows)
        self.state.save()
        self.reset_schedule()
        await self.send_text(chat_id, f"Сохранил: {format_windows(windows)}")

    async def set_pulse_enabled(self, chat_id: int, enabled: bool) -> None:
        self.state.settings["pulse_enabled"] = enabled
        self.state.save()
        self.reset_schedule()
        await self.send_text(chat_id, f"Промежуточный пост теперь {'включен' if enabled else 'выключен'}.")

    async def start_example_upload(self, chat_id: int, kind: str) -> None:
        self.state.awaiting_example_kind = kind
        await self.send_text(
            chat_id,
            f"Отправь одним сообщением пример для {self.post_kind_label(kind)} постов.\n\n"
            "Если передумал, отправь /skip.",
        )

    async def save_style_example(self, chat_id: int, kind: str, text: str) -> None:
        count = self.state.add_example(kind, text)
        self.state.awaiting_example_kind = None
        await self.send_text(chat_id, f"Пример сохранен. Теперь у меня {count} {self.post_kind_label(kind)} примеров.")

    async def show_style_examples(self, chat_id: int, kind: str | None = None) -> None:
        kinds = [kind] if kind else ["morning", "news", "pulse"]
        parts: list[str] = []
        for current_kind in kinds:
            examples = self.state.get_examples(current_kind)
            header = f"{self.post_kind_label(current_kind).capitalize()} примеры: {len(examples)}"
            preview = "\n".join(f"{index}. {clamp_text(example, 140)}" for index, example in enumerate(examples[:3], 1))
            parts.append(header if not preview else f"{header}\n{preview}")
        await self.send_text(chat_id, "\n\n".join(parts))

    async def clear_style_examples(self, chat_id: int, kind: str) -> None:
        self.state.clear_examples(kind)
        await self.send_text(chat_id, f"Примеры для {self.post_kind_label(kind)} постов очищены.")

    async def handle_update(self, update: dict[str, Any]) -> None:
        if "message" in update:
            await self.handle_message(update["message"])
        elif "callback_query" in update:
            await self.handle_callback(update["callback_query"])

    async def handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat", {})
        chat_id = chat.get("id")
        text = normalize_whitespace(message.get("text", ""))

        if chat.get("type") != "private":
            return

        if self.config.admin_chat_id is None:
            if text.startswith("/start"):
                self.config.admin_chat_id = int(chat_id)
                self.state.admin_chat_id = int(chat_id)
                await self.send_text(
                    chat_id,
                    "Админка привязана к этому чату.\n\n"
                    "Команды:\n"
                    "/newsnow - найти новость и собрать черновик\n"
                    "/morningnow - собрать утренний пост\n"
                    "/pulse - собрать промежуточный живой пост\n"
                    "/drafts - показать черновики\n"
                    "/schedule - показать сохраненные окна времени\n"
                    "/addexample morning|news|pulse - добавить пример стиля\n"
                    "/examples - показать количество примеров\n"
                    "/clearexamples morning|news|pulse - очистить примеры типа\n"
                    "/setmorning 08:00-10:00 - окно утреннего поста\n"
                    "/setnews 11:00-13:30,16:00-19:00 - окна новостей\n"
                    "/setpulse 13:00-16:00 - окно промежуточного поста\n"
                    "/pulseon или /pulseoff - включить или выключить промежуточный пост\n"
                    "/help - подсказка",
                )
            else:
                await self.send_text(chat_id, "Сначала отправь /start, чтобы привязать этот чат как админку.")
            return

        if int(chat_id) != int(self.config.admin_chat_id):
            await self.send_text(chat_id, "Этот бот уже привязан к другому админ-чату.")
            return

        awaiting_photo_for = self.state.awaiting_photo_for
        if awaiting_photo_for:
            if message.get("photo"):
                await self.attach_photo_to_draft(awaiting_photo_for, message)
                return
            if text.lower() in {"/skip", "skip", "отмена", "cancel"}:
                self.state.awaiting_photo_for = None
                await self.send_text(chat_id, "Ок, режим ожидания фото снял.")
                return
            await self.send_text(chat_id, "Жду именно фото. Если передумал, отправь /skip.")
            return

        awaiting_example_kind = self.state.awaiting_example_kind
        if awaiting_example_kind:
            if text.lower() in {"/skip", "skip", "отмена", "cancel"}:
                self.state.awaiting_example_kind = None
                await self.send_text(chat_id, "Ок, загрузку примера отменил.")
                return
            if not text:
                await self.send_text(chat_id, "Жду текстовый пример одним сообщением. Если передумал, отправь /skip.")
                return
            await self.save_style_example(chat_id, awaiting_example_kind, text)
            return

        if text.startswith("/start") or text.startswith("/help"):
            await self.send_text(
                chat_id,
                "Команды:\n"
                "/newsnow - сразу подготовить новостной пост\n"
                "/morningnow - сразу подготовить утренний пост\n"
                "/pulse - сразу подготовить живой промежуточный пост\n"
                "/drafts - показать активные черновики\n\n"
                "/schedule - показать окна времени\n"
                "/addexample morning|news|pulse - добавить пример стиля\n"
                "/examples или /examples morning - показать примеры\n"
                "/clearexamples morning|news|pulse - очистить примеры типа\n"
                "/setmorning 08:00-10:00 - сохранить окно утреннего поста\n"
                "/setnews 11:00-13:30,16:00-19:00 - сохранить 1-2 окна новостей\n"
                "/setpulse 13:00-16:00 - сохранить окно промежуточного поста\n"
                "/pulseon или /pulseoff - включить или выключить промежуточный пост\n\n"
                "У каждого черновика есть кнопки: одобрить, переписать, добавить фото, пропустить.",
            )
            return

        if text.startswith("/schedule"):
            await self.show_schedule(chat_id)
            return

        if text.startswith("/addexample"):
            _, _, raw_kind = text.partition(" ")
            kind = self.parse_post_kind(raw_kind)
            if not kind:
                await self.send_text(chat_id, "Используй так: /addexample morning или /addexample news или /addexample pulse")
                return
            await self.start_example_upload(chat_id, kind)
            return

        if text.startswith("/examples"):
            _, _, raw_kind = text.partition(" ")
            kind = self.parse_post_kind(raw_kind) if raw_kind.strip() else None
            if raw_kind.strip() and not kind:
                await self.send_text(chat_id, "Используй так: /examples или /examples morning")
                return
            await self.show_style_examples(chat_id, kind)
            return

        if text.startswith("/clearexamples"):
            _, _, raw_kind = text.partition(" ")
            kind = self.parse_post_kind(raw_kind)
            if not kind:
                await self.send_text(chat_id, "Используй так: /clearexamples morning или /clearexamples news или /clearexamples pulse")
                return
            await self.clear_style_examples(chat_id, kind)
            return

        if text.startswith("/setmorning"):
            _, _, value = text.partition(" ")
            await self.update_schedule_setting(chat_id, "morning_window", value.strip(), expected_count=1)
            return

        if text.startswith("/setnews"):
            _, _, value = text.partition(" ")
            await self.update_schedule_setting(chat_id, "news_windows", value.strip())
            return

        if text.startswith("/setpulse"):
            _, _, value = text.partition(" ")
            await self.update_schedule_setting(chat_id, "pulse_window", value.strip(), expected_count=1)
            return

        if text.startswith("/pulseoff"):
            await self.set_pulse_enabled(chat_id, False)
            return

        if text.startswith("/pulseon"):
            await self.set_pulse_enabled(chat_id, True)
            return

        if text.startswith("/newsnow"):
            await self.send_text(chat_id, "Ищу актуальную новость и собираю черновик...")
            await self.generate_news_draft(trigger="manual")
            return

        if text.startswith("/morningnow"):
            await self.send_text(chat_id, "Собираю утренний пост...")
            await self.generate_morning_draft(trigger="manual")
            return

        if text.startswith("/pulse"):
            await self.send_text(chat_id, "Собираю промежуточный авторский пост...")
            await self.generate_pulse_draft(trigger="manual")
            return

        if text.startswith("/drafts"):
            await self.show_pending_drafts(chat_id)
            return

        await self.send_text(chat_id, "Сообщение получил. Используй /help, если нужен список команд.")

    async def handle_callback(self, callback: dict[str, Any]) -> None:
        from_user = callback.get("from", {})
        user_id = from_user.get("id")
        if self.config.admin_chat_id is None or int(user_id) != int(self.config.admin_chat_id):
            await self.answer_callback(callback["id"], "Доступ только для админа.")
            return

        raw_data = callback.get("data", "")
        action, _, draft_id = raw_data.partition(":")
        draft = self.state.get_draft(draft_id)
        if not draft:
            await self.answer_callback(callback["id"], "Черновик не найден.")
            return

        if action == "approve":
            await self.answer_callback(callback["id"], "Отправляю в канал...")
            await self.publish_draft(draft, callback.get("message"))
            return
        if action == "rewrite":
            await self.answer_callback(callback["id"], "Переписываю...")
            await self.rewrite_draft(draft, callback.get("message"))
            return
        if action == "photo":
            self.state.awaiting_photo_for = draft_id
            await self.answer_callback(callback["id"], "Жду фото в этом чате.")
            await self.send_text(
                self.config.admin_chat_id,
                f"Пришли фото для черновика #{draft_id}. Если передумал, отправь /skip.",
            )
            return
        if action == "skip":
            draft["status"] = "skipped"
            self.state.upsert_draft(draft)
            await self.answer_callback(callback["id"], "Черновик пропущен.")
            await self.update_preview_message(draft, callback.get("message"))
            return

        await self.answer_callback(callback["id"], "Неизвестная команда.")

    async def generate_morning_draft(self, trigger: str) -> None:
        if not self.config.admin_chat_id:
            return
        context_news = await self.news.fetch_candidates(keep_recent=True)
        text = await self.writer.build_morning_post(context_news[:3])
        draft = self._create_draft(
            kind="morning",
            title="Утренний пост",
            text=text,
            context={"headlines": [item.as_dict() for item in context_news[:3]], "trigger": trigger},
        )
        await self.send_draft_preview(draft)

    async def generate_news_draft(self, trigger: str) -> None:
        if not self.config.admin_chat_id:
            return
        item = await self.news.pick_best()
        if item is None:
            await self.send_text(
                self.config.admin_chat_id,
                "Не нашел нормальную свежую новость. Попробую позже, либо можно нажать /pulse для обычного живого поста.",
            )
            return
        text = await self.writer.build_news_post(item)
        draft = self._create_draft(
            kind="news",
            title=item.title,
            text=text,
            context=item.as_dict() | {"trigger": trigger},
            source_name=item.source,
            source_url=item.link,
        )
        await self.send_draft_preview(draft)

    async def generate_pulse_draft(self, trigger: str) -> None:
        if not self.config.admin_chat_id:
            return
        context_news = await self.news.fetch_candidates(keep_recent=True)
        text = await self.writer.build_pulse_post(context_news[:2])
        draft = self._create_draft(
            kind="pulse",
            title="Промежуточный пост",
            text=text,
            context={"headlines": [item.as_dict() for item in context_news[:2]], "trigger": trigger},
        )
        await self.send_draft_preview(draft)

    def _create_draft(
        self,
        kind: str,
        title: str,
        text: str,
        context: dict[str, Any],
        source_name: str = "",
        source_url: str = "",
    ) -> dict[str, Any]:
        draft_id = uuid.uuid4().hex[:8]
        draft = {
            "id": draft_id,
            "kind": kind,
            "title": title,
            "text": text,
            "context": context,
            "source_name": source_name,
            "source_url": source_url,
            "photo_file_id": None,
            "status": "pending",
            "revision": 1,
            "created_at": now_utc().isoformat(),
            "admin_message_id": None,
            "admin_chat_id": self.config.admin_chat_id,
            "channel_message_id": None,
        }
        self.state.upsert_draft(draft)
        return draft

    async def send_draft_preview(self, draft: dict[str, Any]) -> None:
        if not self.config.admin_chat_id:
            return
        sent = await self.send_text(
            self.config.admin_chat_id,
            self.render_draft_preview(draft),
            reply_markup=self.build_draft_keyboard(draft),
        )
        draft["admin_message_id"] = sent.get("message_id")
        self.state.upsert_draft(draft)

    async def show_pending_drafts(self, chat_id: int) -> None:
        pending = [draft for draft in self.state.drafts.values() if draft.get("status") == "pending"]
        pending.sort(key=lambda item: item.get("created_at", ""))
        if not pending:
            await self.send_text(chat_id, "Сейчас нет активных черновиков.")
            return
        summary = [
            f"#{draft['id']} | {self.kind_label(draft['kind'])} | v{draft.get('revision', 1)} | "
            f"{'с фото' if draft.get('photo_file_id') else 'без фото'}"
            for draft in pending
        ]
        await self.send_text(chat_id, "Активные черновики:\n" + "\n".join(summary))

    def build_draft_keyboard(self, draft: dict[str, Any]) -> dict[str, Any]:
        draft_id = draft["id"]
        photo_label = "Поменять фото" if draft.get("photo_file_id") else "Добавить фото"
        return {
            "inline_keyboard": [
                [
                    {"text": "Одобрить и в канал", "callback_data": f"approve:{draft_id}"},
                    {"text": "Переписать", "callback_data": f"rewrite:{draft_id}"},
                ],
                [
                    {"text": photo_label, "callback_data": f"photo:{draft_id}"},
                    {"text": "Пропустить", "callback_data": f"skip:{draft_id}"},
                ],
            ]
        }

    def render_draft_preview(self, draft: dict[str, Any]) -> str:
        lines = [
            f"Черновик #{draft['id']}",
            f"Тип: {self.kind_label(draft['kind'])}",
            f"Статус: {self.status_label(draft['status'])}",
            f"Версия: {draft.get('revision', 1)}",
            f"Фото: {'прикреплено' if draft.get('photo_file_id') else 'нет'}",
        ]
        if draft.get("source_name"):
            lines.append(f"Источник: {draft['source_name']}")
        if draft.get("source_url"):
            lines.append(f"Ссылка: {draft['source_url']}")
        lines.extend(["", draft.get("text", "")])
        return "\n".join(lines).strip()

    def kind_label(self, kind: str) -> str:
        return {
            "morning": "утренний",
            "news": "новость",
            "pulse": "авторский",
        }.get(kind, kind)

    def status_label(self, status: str) -> str:
        return {
            "pending": "ждет решения",
            "sent": "отправлен",
            "skipped": "пропущен",
        }.get(status, status)

    async def rewrite_draft(self, draft: dict[str, Any], callback_message: dict[str, Any] | None) -> None:
        new_text = await self.writer.rewrite_post(draft)
        draft["text"] = new_text
        draft["revision"] = int(draft.get("revision", 1) or 1) + 1
        draft["status"] = "pending"
        self.state.upsert_draft(draft)
        await self.update_preview_message(draft, callback_message)

    async def attach_photo_to_draft(self, draft_id: str, message: dict[str, Any]) -> None:
        draft = self.state.get_draft(draft_id)
        if not draft:
            self.state.awaiting_photo_for = None
            await self.send_text(self.config.admin_chat_id, "Черновик для фото уже не найден.")
            return
        largest_photo = message["photo"][-1]
        draft["photo_file_id"] = largest_photo["file_id"]
        draft["status"] = "pending"
        self.state.upsert_draft(draft)
        self.state.awaiting_photo_for = None
        await self.send_text(self.config.admin_chat_id, f"Фото прикрепил к черновику #{draft_id}.")
        await self.update_preview_message(draft, None)

    async def publish_draft(self, draft: dict[str, Any], callback_message: dict[str, Any] | None) -> None:
        text = draft.get("text", "").strip()
        photo_file_id = draft.get("photo_file_id")
        if photo_file_id:
            if len(text) <= 1024:
                result = await self.send_photo(self.config.channel_id, photo_file_id, caption=text)
            else:
                await self.send_photo(self.config.channel_id, photo_file_id, caption="")
                result = await self.send_text(self.config.channel_id, text)
        else:
            result = await self.send_text(self.config.channel_id, text)

        draft["status"] = "sent"
        draft["channel_message_id"] = result.get("message_id")
        self.state.upsert_draft(draft)
        if draft.get("source_url"):
            self.state.mark_recent_link(draft["source_url"])
        await self.update_preview_message(draft, callback_message)
        await self.send_text(self.config.admin_chat_id, f"Черновик #{draft['id']} отправлен в канал.")

    async def update_preview_message(self, draft: dict[str, Any], callback_message: dict[str, Any] | None) -> None:
        chat_id = draft.get("admin_chat_id") or self.config.admin_chat_id
        message_id = draft.get("admin_message_id")

        if callback_message and not message_id:
            chat_id = callback_message.get("chat", {}).get("id", chat_id)
            message_id = callback_message.get("message_id")

        if not chat_id or not message_id:
            await self.send_draft_preview(draft)
            return

        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": self.render_draft_preview(draft),
        }
        if draft.get("status") == "pending":
            payload["reply_markup"] = self.build_draft_keyboard(draft)

        try:
            await self.api.request("editMessageText", payload)
        except Exception:
            await self.send_draft_preview(draft)

    async def send_text(
        self,
        chat_id: int | str,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": clamp_text(text, 4096),
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return await self.api.request("sendMessage", payload)

    async def send_photo(self, chat_id: int | str, photo: str, caption: str = "") -> dict[str, Any]:
        payload = {
            "chat_id": chat_id,
            "photo": photo,
            "caption": clamp_text(caption, 1024),
        }
        return await self.api.request("sendPhoto", payload)

    async def answer_callback(self, callback_id: str, text: str) -> None:
        try:
            await self.api.request("answerCallbackQuery", {"callback_query_id": callback_id, "text": clamp_text(text, 180)})
        except Exception:
            pass

    async def _report_error(
        self,
        key: str,
        message: str,
        every_failures: int = 1,
        cooldown_seconds: int = 300,
    ) -> None:
        if not self.config.admin_chat_id:
            return
        if key == "polling" and self.polling_failures < every_failures:
            return
        if key == "scheduler" and self.scheduler_failures < every_failures:
            return

        now = now_utc()
        last_sent = self.last_reported_errors.get(key)
        if last_sent and (now - last_sent).total_seconds() < cooldown_seconds:
            return

        try:
            await self.send_text(self.config.admin_chat_id, clamp_text(message, 3900))
            self.last_reported_errors[key] = now
        except Exception:
            pass


async def main() -> None:
    load_env_file(ENV_PATH)
    config = Config.from_env()
    bot = ChannelManagerBot(config)
    await bot.bootstrap()
    await bot.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
