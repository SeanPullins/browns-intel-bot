#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import subprocess
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus, urlparse, urlunparse

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from jinja2 import Template

try:
    import trafilatura
except Exception:
    trafilatura = None

try:
    from youtube_transcript_api import YouTubeTranscriptApi
except Exception:
    YouTubeTranscriptApi = None


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
SITE_DIR = ROOT / "docs"
ARCHIVE_DIR = SITE_DIR / "archive"
LOG_DIR = ROOT / "logs"
SEEN_PATH = DATA_DIR / "seen.json"
CONFIG_PATH = ROOT / "config.yaml"


CATEGORIES = {
    "QB Room": [
        "quarterback", " qb ", "joe flacco", "kenny pickett", "dillon gabriel",
        "shedeur sanders", "deshaun watson", "starter", "first-team reps", "reps"
    ],
    "Draft Intel": [
        "draft", "mock draft", "prospect", "combine", "pro day", "senior bowl",
        "top 30", "visit", "scouting", "big board"
    ],
    "Roster / Injury": [
        "injury", "injured", "practice report", "roster", "signed", "waived",
        "released", "depth chart", "trade", "extension", "contract"
    ],
    "Front Office / Coaching": [
        "andrew berry", "kevin stefanski", "jimmy haslam", "dee haslam",
        "front office", "coach", "coordinator", "staff", "ownership"
    ],
    "Betting / Market": [
        "odds", "spread", "win total", "futures", "betting", "over/under",
        "market", "favorite", "underdog"
    ],
    "Offense": [
        "offense", "offensive", "receiver", "wide receiver", "running back",
        "tight end", "offensive line", "tackle", "guard", "center"
    ],
    "Defense": [
        "defense", "defensive", "myles garrett", "cornerback", "linebacker",
        "pass rush", "secondary", "safety", "edge"
    ],
}

PRIORITY_TERMS = [
    "cleveland browns", "browns", "andrew berry", "kevin stefanski", "myles garrett",
    "shedeur sanders", "dillon gabriel", "joe flacco", "kenny pickett",
    "quarterback", " qb ", "injury", "trade", "draft", "roster", "starter"
]

NEGATIVE_TERMS = [
    "brown university", "james brown", "antonio brown", "brown bears", "cleveland guardians"
]


@dataclass
class Item:
    id: str
    source_type: str
    source_name: str
    title: str
    url: str
    published: str
    category: str
    score: int
    summary: str
    text: str
    is_new: bool


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def clean_text(value: str) -> str:
    if not value:
        return ""
    value = html.unescape(value)
    value = BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def parse_date(value: Any) -> datetime:
    if not value:
        return now_utc()

    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)

    try:
        dt = date_parser.parse(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return now_utc()


def normalize_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def make_id(title: str, url: str) -> str:
    raw = f"{title.lower().strip()}|{normalize_url(url)}".encode("utf-8", errors="ignore")
    return hashlib.sha1(raw).hexdigest()[:16]


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError("Missing config.yaml.")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def category_for(text: str) -> str:
    t = f" {text.lower()} "
    best_category = "General Browns"
    best_score = 0

    for category, terms in CATEGORIES.items():
        score = sum(1 for term in terms if term.lower() in t)
        if score > best_score:
            best_category = category
            best_score = score

    return best_category


def relevance_score(title: str, text: str) -> int:
    joined = f" {title} {text} ".lower()
    score = 0

    for term in PRIORITY_TERMS:
        if term in joined:
            score += 6 if term.strip() in title.lower() else 3

    if "cleveland browns" in joined:
        score += 10
    elif "browns" in joined:
        score += 5

    for term in NEGATIVE_TERMS:
        if term in joined:
            score -= 40

    if "podcast" in joined or "youtube" in joined:
        score += 2

    return score


def short_summary(text: str, limit: int = 700) -> str:
    text = clean_text(text)

    if len(text) <= limit:
        return text

    sentences = re.split(r"(?<=[.!?])\s+", text)
    output = []
    total = 0

    for sentence in sentences:
        if total + len(sentence) > limit:
            break
        output.append(sentence)
        total += len(sentence)

    return " ".join(output) if output else text[:limit]


def fetch_url_text(url: str, timeout: int = 20) -> str:
    if not url:
        return ""

    try:
        if trafilatura:
            downloaded = trafilatura.fetch_url(url)
            if downloaded:
                extracted = trafilatura.extract(
                    downloaded,
                    include_comments=False,
                    include_tables=False
                )
                if extracted:
                    return clean_text(extracted)

        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 BrownsIntelBot/1.0"},
        )

        if not resp.ok:
            return ""

        soup = BeautifulSoup(resp.text, "html.parser")

        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()

        return clean_text(soup.get_text(" "))

    except Exception:
        return ""


def fetch_rss_items(cfg: Dict[str, Any], hours: int) -> List[Dict[str, Any]]:
    raw_items: List[Dict[str, Any]] = []
    cutoff = now_utc() - timedelta(hours=hours)

    for src in cfg.get("rss_sources", []):
        name = src.get("name", "RSS")
        url = src.get("url")

        if not url:
            continue

        feed = feedparser.parse(url)

        for entry in feed.entries[: int(src.get("limit", 20))]:
            title = clean_text(getattr(entry, "title", ""))
            link = getattr(entry, "link", "")
            desc = clean_text(getattr(entry, "summary", "")) or clean_text(getattr(entry, "description", ""))

            published = parse_date(
                getattr(entry, "published", None) or getattr(entry, "updated", None)
            )

            if published < cutoff:
                continue

            raw_items.append({
                "source_type": "article",
                "source_name": name,
                "title": title,
                "url": link,
                "published": published.isoformat(),
                "seed_text": desc,
            })

    return raw_items


def itunes_podcast_feed_urls(search_term: str, limit: int = 2) -> List[Dict[str, str]]:
    try:
        url = f"https://itunes.apple.com/search?media=podcast&limit={limit}&term={quote_plus(search_term)}"
        data = requests.get(url, timeout=20).json()
        feeds = []

        for result in data.get("results", []):
            feed_url = result.get("feedUrl")
            name = result.get("collectionName") or search_term

            if feed_url:
                feeds.append({"name": name, "url": feed_url})

        return feeds

    except Exception:
        return []


def fetch_podcast_items(cfg: Dict[str, Any], hours: int) -> List[Dict[str, Any]]:
    raw_items: List[Dict[str, Any]] = []
    cutoff = now_utc() - timedelta(hours=hours)

    podcast_feeds: List[Dict[str, str]] = []
    podcast_feeds.extend(cfg.get("podcast_feeds", []) or [])

    for term in cfg.get("podcast_searches", []) or []:
        podcast_feeds.extend(itunes_podcast_feed_urls(str(term), limit=1))

    seen_feeds = set()

    for src in podcast_feeds:
        name = src.get("name", "Podcast")
        url = src.get("url")

        if not url or url in seen_feeds:
            continue

        seen_feeds.add(url)
        feed = feedparser.parse(url)

        for entry in feed.entries[:10]:
            title = clean_text(getattr(entry, "title", ""))
            link = getattr(entry, "link", "") or url
            desc = clean_text(getattr(entry, "summary", "")) or clean_text(getattr(entry, "description", ""))

            published = parse_date(
                getattr(entry, "published", None) or getattr(entry, "updated", None)
            )

            if published < cutoff:
                continue

            raw_items.append({
                "source_type": "podcast",
                "source_name": name,
                "title": title,
                "url": link,
                "published": published.isoformat(),
                "seed_text": desc,
            })

    return raw_items


def run_yt_dlp_json(search: str, limit: int) -> List[Dict[str, Any]]:
    query = f"ytsearch{limit}:{search}"

    cmd = [
        "yt-dlp",
        "--dump-json",
        "--skip-download",
        "--no-warnings",
        "--ignore-errors",
        query,
    ]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        rows = []

        for line in proc.stdout.splitlines():
            line = line.strip()

            if not line:
                continue

            try:
                rows.append(json.loads(line))
            except Exception:
                pass

        return rows

    except Exception:
        return []


def youtube_video_id(url: str) -> str:
    try:
        parsed = urlparse(url)

        if parsed.netloc.endswith("youtu.be"):
            return parsed.path.strip("/")

        if "youtube.com" in parsed.netloc:
            pairs = [
                pair.split("=", 1)
                for pair in parsed.query.split("&")
                if "=" in pair
            ]
            qs = dict(pairs)
            return qs.get("v", "")

    except Exception:
        return ""

    return ""


def get_youtube_transcript(video_id: str) -> str:
    if not video_id or YouTubeTranscriptApi is None:
        return ""

    try:
        rows = YouTubeTranscriptApi.get_transcript(video_id, languages=["en", "en-US"])
        return clean_text(" ".join(row.get("text", "") for row in rows))
    except Exception:
        pass

    try:
        api = YouTubeTranscriptApi()
        transcript = api.fetch(video_id, languages=["en", "en-US"])
        return clean_text(" ".join(snippet.text for snippet in transcript))
    except Exception:
        return ""


def fetch_youtube_items(cfg: Dict[str, Any], hours: int) -> List[Dict[str, Any]]:
    raw_items: List[Dict[str, Any]] = []
    cutoff = now_utc() - timedelta(hours=hours)
    limit = int(cfg.get("youtube_limit_per_search", 8))

    for search in cfg.get("youtube_searches", []) or []:
        for row in run_yt_dlp_json(str(search), limit):
            title = clean_text(row.get("title") or "")
            url = row.get("webpage_url") or row.get("url") or ""

            if url and not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={url}"

            upload_date = row.get("upload_date")
            timestamp = row.get("timestamp")
            published = parse_date(timestamp if timestamp else upload_date)

            if published < cutoff:
                continue

            desc = clean_text(row.get("description") or "")
            channel = clean_text(row.get("channel") or row.get("uploader") or "YouTube")
            video_id = row.get("id") or youtube_video_id(url)
            transcript = get_youtube_transcript(video_id)
            seed_text = transcript or desc

            raw_items.append({
                "source_type": "youtube",
                "source_name": channel,
                "title": title,
                "url": url,
                "published": published.isoformat(),
                "seed_text": seed_text,
            })

    return raw_items


def build_items(raw: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Item]:
    seen = load_json(SEEN_PATH, {})
    min_score = int(cfg.get("min_score", 8))
    max_article_chars = int(cfg.get("max_article_chars", 7000))

    items: List[Item] = []
    local_seen = set()

    for row in raw:
        title = row.get("title", "")
        url = row.get("url", "")

        if not title or not url:
            continue

        item_id = make_id(title, url)

        if item_id in local_seen:
            continue

        local_seen.add(item_id)

        text = clean_text(row.get("seed_text", ""))

        if row.get("source_type") == "article":
            article_text = fetch_url_text(url)
            if article_text:
                text = article_text[:max_article_chars]

        joined = f"{title} {text}"
        score = relevance_score(title, joined)

        if score < min_score:
            continue

        category = category_for(joined)
        is_new = item_id not in seen

        item = Item(
            id=item_id,
            source_type=row.get("source_type", "unknown"),
            source_name=row.get("source_name", "Unknown"),
            title=title,
            url=url,
            published=row.get("published", now_utc().isoformat()),
            category=category,
            score=score,
            summary=short_summary(text, limit=900),
            text=text[:max_article_chars],
            is_new=is_new,
        )

        items.append(item)

        seen[item_id] = {
            "title": title,
            "url": url,
            "first_seen": now_utc().isoformat(),
            "source_type": item.source_type,
            "source_name": item.source_name,
        }

    save_json(SEEN_PATH, seen)
    items.sort(key=lambda x: (x.score, x.published), reverse=True)
    return items


def ollama_generate(prompt: str, model: str, timeout: int = 180) -> Optional[str]:
    try:
        resp = requests.post(
            "http://127.0.0.1:11434/api/generate",
            json={"model": model, "prompt": prompt, "stream": False},
            timeout=timeout,
        )

        if not resp.ok:
            return None

        return resp.json().get("response", "").strip() or None

    except Exception:
        return None


def make_ai_brief(items: List[Item], cfg: Dict[str, Any], hours: int) -> str:
    model = cfg.get("ollama_model", "llama3.1:8b")
    top = items[: int(cfg.get("ai_item_limit", 25))]

    if not top:
        return "No relevant Browns items were collected in this run."

    source_blocks = []

    for idx, item in enumerate(top, start=1):
        source_blocks.append(
            f"[{idx}] {item.title}\n"
            f"Type: {item.source_type} | Source: {item.source_name} | Category: {item.category}\n"
            f"URL: {item.url}\n"
            f"Text/Snippet: {item.summary[:1200]}\n"
        )

    prompt = f"""
You are Sean's Cleveland Browns intelligence analyst.

Create a detailed daily Browns intelligence brief from the source notes below.

Rules:
- Do not invent facts.
- Separate confirmed reporting from opinion/speculation.
- Include source numbers like [1], [2] after claims.
- Prioritize QB room, roster/injury, draft intel, front office/coaching, and market/betting signals.
- Call out signal vs noise.
- End with "Watch List" and "Questions for Tomorrow".
- Make it useful for a Browns fan who cares about roster-building, QB evaluation, and organizational signals.

Lookback window: last {hours} hours.

Sources:
{chr(10).join(source_blocks)}
"""

    generated = ollama_generate(prompt, model=model)

    if generated:
        return generated

    lines = [
        "AI summary was not available because Ollama did not respond. Here is a source-based fallback brief.",
        "",
        "## Top Signals",
    ]

    for item in top[:12]:
        lines.append(f"- **{item.title}** — {item.category} — {item.source_name}.")

    return "\n".join(lines)


def render_html(items: List[Item], ai_brief: str, hours: int) -> str:
    generated = datetime.now().strftime("%Y-%m-%d %I:%M %p")

    by_category: Dict[str, List[Item]] = {}

    for item in items:
        by_category.setdefault(item.category, []).append(item)

    template = Template(r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Browns Intelligence Report</title>
  <style>
    :root {
      --bg:#0b0f19;
      --card:#141a27;
      --muted:#9aa4b2;
      --text:#f6f7fb;
      --accent:#ff7a00;
      --line:#273044;
    }

    * { box-sizing:border-box; }

    body {
      margin:0;
      background:var(--bg);
      color:var(--text);
      font-family:Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }

    a {
      color:#ffd19a;
      text-decoration:none;
    }

    a:hover {
      text-decoration:underline;
    }

    .wrap {
      max-width:1180px;
      margin:0 auto;
      padding:28px 18px 80px;
    }

    .hero {
      border:1px solid var(--line);
      background:linear-gradient(135deg,#151b29,#0f1420);
      border-radius:24px;
      padding:26px;
      box-shadow:0 18px 60px rgba(0,0,0,.22);
    }

    h1 {
      margin:0 0 8px;
      font-size:clamp(28px,5vw,50px);
      letter-spacing:-.04em;
    }

    h2 {
      margin-top:34px;
      font-size:26px;
      letter-spacing:-.03em;
    }

    h3 {
      margin-top:24px;
    }

    .meta {
      color:var(--muted);
    }

    .pillrow {
      display:flex;
      flex-wrap:wrap;
      gap:10px;
      margin-top:18px;
    }

    .pill {
      border:1px solid var(--line);
      background:#101624;
      border-radius:999px;
      padding:8px 12px;
      color:#d7dce5;
      font-size:14px;
    }

    .grid {
      display:grid;
      grid-template-columns:repeat(auto-fit,minmax(260px,1fr));
      gap:14px;
      margin-top:16px;
    }

    .card {
      border:1px solid var(--line);
      background:var(--card);
      border-radius:18px;
      padding:16px;
    }

    .card h3 {
      margin:0 0 10px;
      font-size:17px;
      line-height:1.25;
    }

    .small {
      color:var(--muted);
      font-size:13px;
      line-height:1.5;
    }

    .badge {
      display:inline-block;
      font-size:12px;
      border:1px solid #3a455c;
      border-radius:999px;
      padding:4px 8px;
      margin-right:6px;
      color:#d9dee8;
    }

    .new {
      border-color:var(--accent);
      color:#ffd19a;
    }

    .brief {
      white-space:pre-wrap;
      line-height:1.62;
      border:1px solid var(--line);
      background:#111827;
      border-radius:20px;
      padding:20px;
    }

    .footer {
      margin-top:44px;
      color:var(--muted);
      font-size:13px;
    }
  </style>
</head>
<body>
  <main class="wrap">
    <section class="hero">
      <h1>Browns Intelligence Report</h1>
      <div class="meta">
        Generated {{ generated }} • Lookback: last {{ hours }} hours • Items: {{ items|length }} • New: {{ new_count }}
      </div>

      <div class="pillrow">
        {% for cat, rows in by_category.items() %}
          <span class="pill">{{ cat }}: {{ rows|length }}</span>
        {% endfor %}
      </div>
    </section>

    <h2>AI Intelligence Brief</h2>
    <section class="brief">{{ ai_brief }}</section>

    <h2>Top Source Cards</h2>
    <section class="grid">
      {% for item in items[:18] %}
        <article class="card">
          <h3><a href="{{ item.url }}" target="_blank" rel="noopener">{{ item.title }}</a></h3>
          <p class="small">
            {% if item.is_new %}<span class="badge new">NEW</span>{% endif %}
            <span class="badge">{{ item.category }}</span>
            <span class="badge">{{ item.source_type }}</span>
            <span class="badge">Score {{ item.score }}</span>
          </p>
          <p class="small">{{ item.source_name }} • {{ item.published[:16].replace("T", " ") }} UTC</p>
          <p>{{ item.summary[:420] }}{% if item.summary|length > 420 %}…{% endif %}</p>
        </article>
      {% endfor %}
    </section>

    {% for cat, rows in by_category.items() %}
      <h2>{{ cat }}</h2>
      <section class="grid">
        {% for item in rows[:12] %}
          <article class="card">
            <h3><a href="{{ item.url }}" target="_blank" rel="noopener">{{ item.title }}</a></h3>
            <p class="small">{{ item.source_name }} • {{ item.source_type }} • Score {{ item.score }}</p>
            <p>{{ item.summary[:360] }}{% if item.summary|length > 360 %}…{% endif %}</p>
          </article>
        {% endfor %}
      </section>
    {% endfor %}

    <div class="footer">
      Generated locally by Browns Intel Bot. Sources are linked on each card. Paywalled content is not bypassed.
    </div>
  </main>
</body>
</html>
""")

    return template.render(
        items=items,
        by_category=by_category,
        ai_brief=ai_brief,
        generated=generated,
        hours=hours,
        new_count=sum(1 for item in items if item.is_new),
    )


def write_outputs(items: List[Item], ai_brief: str, hours: int) -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    html_report = render_html(items, ai_brief, hours)

    (SITE_DIR / "index.html").write_text(html_report, encoding="utf-8")
    (ARCHIVE_DIR / f"report_{stamp}.html").write_text(html_report, encoding="utf-8")

    latest = {
        "generated_at": now_utc().isoformat(),
        "hours": hours,
        "ai_brief": ai_brief,
        "items": [asdict(item) for item in items],
    }

    save_json(SITE_DIR / "latest.json", latest)
    save_json(DATA_DIR / f"run_{stamp}.json", latest)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=12)
    args = parser.parse_args()

    for folder in [DATA_DIR, SITE_DIR, ARCHIVE_DIR, LOG_DIR]:
        folder.mkdir(parents=True, exist_ok=True)

    cfg = load_config()

    raw = []
    raw.extend(fetch_rss_items(cfg, args.hours))
    raw.extend(fetch_podcast_items(cfg, args.hours))
    raw.extend(fetch_youtube_items(cfg, args.hours))

    items = build_items(raw, cfg)
    ai_brief = make_ai_brief(items, cfg, args.hours)
    write_outputs(items, ai_brief, args.hours)

    print("✅ Browns Intel Bot complete")
    print(f"Items collected: {len(items)}")
    print(f"Website: {SITE_DIR / 'index.html'}")
    print(f"JSON: {SITE_DIR / 'latest.json'}")


if __name__ == "__main__":
    main()
