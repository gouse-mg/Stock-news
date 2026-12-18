"""Stock-market news analyzer.

- News: Google News RSS (free, no key) across 7 India-market-relevant themes.
- AI:   Groq, model openai/gpt-oss-20b, key from env GROQ_API_KEY (starts with gsk_).
- No database: everything lives in small in-memory caches.
"""
import asyncio
import hashlib
import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE = Path(__file__).parent
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "openai/gpt-oss-20b"

CATEGORIES = {
    "rbi": ("RBI", '("Reserve Bank of India" OR RBI) (repo rate OR monetary policy OR liquidity OR circular OR regulation)'),
    "central_schemes": ("Central schemes", 'India Union cabinet approves scheme OR yojana OR "PLI scheme" OR subsidy'),
    "state_schemes": ("State schemes", 'state government scheme India launches OR announces (Maharashtra OR Gujarat OR "Tamil Nadu" OR Karnataka OR "Uttar Pradesh" OR Telangana)'),
    "india_trade": ("India trade deals", 'India "free trade agreement" OR FTA OR "trade pact" OR "trade deal" OR CEPA'),
    "global_trade": ("Global trade deals", 'trade deal OR tariffs OR "trade war" US OR China OR EU OR ASEAN impact on India exports'),
    "technology": ("New technology", 'emerging technology AI OR semiconductor OR "green hydrogen" OR EV OR battery OR quantum India market'),
    "policy": ("Govt policies", 'India government policy GST OR SEBI OR budget OR "FDI" OR "customs duty" OR "export ban"'),
}

app = FastAPI(title="Market News Analyzer")

_news_cache = {"t": 0.0, "data": None}
_analysis_cache: dict[str, dict] = {}
NEWS_TTL = 600


# ---------------------------------------------------------------- helpers
def num(x, lo, hi, default):
    try:
        return max(lo, min(hi, float(x)))
    except (TypeError, ValueError):
        return default


def clean_text(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def timing_label(days) -> str:
    d = int(round(num(days, 0, 30, 0)))
    if d == 0:
        return "Today"
    if d == 1:
        return "Tomorrow"
    return f"In ~{d} days"


def arrows(sentiment_up: bool, magnitude: float) -> dict:
    level = 3 if magnitude >= 60 else 2 if magnitude >= 30 else 1
    return {"direction": "up" if sentiment_up else "down", "level": level}


def cache_put(key, val):
    if len(_analysis_cache) > 300:
        _analysis_cache.pop(next(iter(_analysis_cache)))
    _analysis_cache[key] = val


# ---------------------------------------------------------------- news
async def fetch_category(client: httpx.AsyncClient, key: str, label: str, query: str):
    params = {"q": f"{query} when:7d", "hl": "en-IN", "gl": "IN", "ceid": "IN:en"}
    try:
        r = await client.get("https://news.google.com/rss/search", params=params)
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except Exception:
        return []
    out = []
    for it in root.findall("./channel/item")[:12]:
        raw_title = clean_text(it.findtext("title") or "")
        source = clean_text(it.findtext("source") or "")
        title = raw_title
        if source and raw_title.endswith(" - " + source):
            title = raw_title[: -len(source) - 3]
        link = it.findtext("link") or ""
        desc = clean_text(it.findtext("description") or "")
        if desc.startswith(raw_title) or desc == title:
            desc = ""
        try:
            ts = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
        except Exception:
            ts = 0
        out.append({
            "id": hashlib.sha1(link.encode()).hexdigest()[:12],
            "category": key, "category_label": label,
            "title": title, "source": source or "Google News",
            "link": link, "summary": desc, "ts": ts,
        })
    return out


@app.get("/api/news")
async def get_news(refresh: bool = False):
    now = time.time()
    if not refresh and _news_cache["data"] and now - _news_cache["t"] < NEWS_TTL:
        return _news_cache["data"]
    headers = {"User-Agent": "Mozilla/5.0 (compatible; MarketNewsAnalyzer/1.0)"}
    async with httpx.AsyncClient(timeout=15, headers=headers, follow_redirects=True) as client:
        results = await asyncio.gather(*[fetch_category(client, k, l, q) for k, (l, q) in CATEGORIES.items()])
    seen, items = set(), []
    for batch in results:
        for n in batch:
            sig = re.sub(r"\W+", "", n["title"].lower())[:60]
            if sig and sig not in seen:
                seen.add(sig)
                items.append(n)
    items.sort(key=lambda n: n["ts"], reverse=True)
    data = {
        "fetched_at": int(now),
        "categories": {k: v[0] for k, v in CATEGORIES.items()},
        "items": items,
    }
    if items:
        _news_cache.update(t=now, data=data)
    return data


# ---------------------------------------------------------------- Groq
async def groq_json(system: str, user: str, max_tokens: int = 5000) -> dict:
    GROQ_KEY_DIRECT = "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"
    key = (os.environ.get("GROQ_API_KEY") or GROQ_KEY_DIRECT).strip()
    if not key:
        raise HTTPException(500, "GROQ_API_KEY is not set on the server.")
    body = {
        "model": GROQ_MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.3,
        "max_completion_tokens": max_tokens,
        "reasoning_effort": "low",
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(timeout=90) as client:
        for attempt in range(3):
            r = await client.post(GROQ_URL, json=body, headers=headers)
            if r.status_code == 429 and attempt < 2:
                wait = float(r.headers.get("retry-after", "5") or 5)
                if wait > 30:
                    break
                await asyncio.sleep(wait + 0.5)
                continue
            break
    if r.status_code == 429:
        raise HTTPException(429, "Groq free-tier rate/daily limit reached. Wait a bit and try again.")
    if r.status_code != 200:
        raise HTTPException(502, f"Groq error {r.status_code}: {r.text[:200]}")
    text = r.json()["choices"][0]["message"].get("content") or ""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    raise HTTPException(502, "The model returned an unreadable answer. Please retry.")


class NewsIn(BaseModel):
    title: str = Field(max_length=400)
    summary: str = Field("", max_length=1500)
    source: str = Field("", max_length=100)
    category_label: str = Field("", max_length=60)


class CompaniesIn(NewsIn):
    industry: str = Field(max_length=100)
    sentiment: str = Field(max_length=10)
    strength: float = 50
    reaction_days: float = 0


def news_block(n: NewsIn) -> str:
    return f"Headline: {n.title}\nSource: {n.source}\nTheme: {n.category_label}\nDetails: {n.summary or 'n/a'}"


# ---------------------------------------------------------------- stage 1: industries
INDUSTRY_SYS = """You are a senior Indian equity-market analyst. Given one news item, identify which Indian industries/sectors it affects.
Return ONLY JSON:
{"summary": "2-3 sentence plain-English explanation of the news and why markets care",
 "overall_sentiment": "positive"|"negative"|"mixed",
 "industries": [ {"name": "sector name", "sentiment": "positive"|"negative",
   "strength": 1-100 (how strongly this news moves the sector),
   "reaction_days": integer 0-15 (0 = the share market will react today / on next session, otherwise days until the effect shows in prices),
   "reasoning": "one or two sentences" } ]}
List 3 to 6 industries, most affected first. Use common sector names (e.g. Banking, Auto, IT Services, Pharma, FMCG, Renewable Energy, Textiles). Be realistic; do not exaggerate."""


@app.post("/api/analyze")
async def analyze(n: NewsIn):
    ck = "i:" + hashlib.sha1(n.title.encode()).hexdigest()
    if ck in _analysis_cache:
        return _analysis_cache[ck]
    raw = await groq_json(INDUSTRY_SYS, news_block(n), 2500)
    inds = []
    for it in (raw.get("industries") or [])[:6]:
        name = str(it.get("name", "")).strip()
        if not name:
            continue
        up = str(it.get("sentiment", "")).lower().startswith("pos")
        strength = num(it.get("strength"), 1, 100, 40)
        days = num(it.get("reaction_days"), 0, 30, 0)
        inds.append({
            "name": name, "sentiment": "positive" if up else "negative",
            "strength": round(strength), "reaction_days": int(round(days)),
            "timing": timing_label(days), "reasoning": str(it.get("reasoning", "")),
            "signal": arrows(up, strength),
        })
    if not inds:
        raise HTTPException(502, "No industries identified. Please retry.")
    out = {
        "summary": str(raw.get("summary", "")),
        "overall_sentiment": str(raw.get("overall_sentiment", "mixed")).lower(),
        "industries": inds,
    }
    cache_put(ck, out)
    return out


# ---------------------------------------------------------------- stage 2: companies
COMPANY_SYS = """You are a senior Indian equity-market analyst. For ONE industry affected by ONE news item, list companies.
Return ONLY JSON:
{"top_players": [10 items], "new_players": [10 items]}
- top_players: the 10 largest / market-leading companies in this industry in India (listed on NSE/BSE where possible).
- new_players: 10 newer entrants, recently listed (last ~5 years), startups or fast-emerging challengers in this industry in India (unlisted is fine).
Each item: {"name": str, "ticker": "NSE symbol or 'Unlisted'",
 "market_share_pct": number (approx % share of the Indian industry, 0-100; small for new players),
 "exposure": 0-100 (how directly this specific news touches the company's revenue/costs/business model),
 "development_score": 0-100 (how relevant/strong the company's latest known development is to this news),
 "recent_development": "max 15 words on a real recent development you know of, or 'No notable recent development'",
 "reaction_days": integer 0-15 (0 = share price reacts today, otherwise days until it shows)}
Use only companies you are confident exist. Do not invent facts."""


@app.post("/api/companies")
async def companies(c: CompaniesIn):
    ck = "c:" + hashlib.sha1(f"{c.title}|{c.industry}".encode()).hexdigest()
    if ck in _analysis_cache:
        return _analysis_cache[ck]
    user = (f"{news_block(c)}\n\nIndustry: {c.industry}\n"
            f"News effect on this industry: {c.sentiment}, strength {c.strength}/100")
    raw = await groq_json(COMPANY_SYS, user, 6000)
    up = c.sentiment.lower().startswith("pos")

    def build(lst):
        rows = []
        for it in (lst or [])[:10]:
            name = str(it.get("name", "")).strip()
            if not name:
                continue
            share = num(it.get("market_share_pct"), 0, 100, 1)
            exposure = num(it.get("exposure"), 0, 100, 40)
            dev = num(it.get("development_score"), 0, 100, 30)
            # Score: news exposure 45%, market share 30% (scaled so ~28% share = max), recent development 25%
            score = round(0.45 * exposure + 0.30 * min(100, share * 3.5) + 0.25 * dev)
            score = max(1, min(100, score))
            strength_mix = score * c.strength / 100
            days = num(it.get("reaction_days"), 0, 30, c.reaction_days)
            rows.append({
                "name": name, "ticker": str(it.get("ticker", "")) or "Unlisted",
                "market_share_pct": round(share, 1), "score": score,
                "recent_development": str(it.get("recent_development", "")),
                "signal": arrows(up, strength_mix),
                "timing": timing_label(days), "reaction_days": int(round(days)),
            })
        rows.sort(key=lambda r: r["score"], reverse=True)
        return rows

    out = {"industry": c.industry, "top_players": build(raw.get("top_players")),
           "new_players": build(raw.get("new_players"))}
    cache_put(ck, out)
    return out


@app.get("/health")
async def health():
    return {"ok": True, "groq_key_set": bool(os.environ.get("GROQ_API_KEY"))}


@app.get("/")
async def index():
    return FileResponse(BASE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
