#!/usr/bin/env python3
"""Daily news digest for mushfikurkhan.netlify.app.

Reads a few trusted science/tech feeds, asks Gemini to pick 1-3 stories and
write short notes in English and Bangla (in its own words, with a source
link), and adds them to posts.json. A GitHub Action then opens a pull
request; nothing goes live until the owner merges it.
Only the Python standard library is used.
"""
import json, os, re, sys, html, time, datetime, urllib.request, urllib.error
import xml.etree.ElementTree as ET

FEEDS = [
    ("NASA", "https://www.nasa.gov/news-release/feed/"),
    ("NASA", "https://www.nasa.gov/feed/"),
    ("arXiv (Machine Learning)", "https://rss.arxiv.org/rss/cs.LG"),
    ("arXiv (Signal Processing)", "https://rss.arxiv.org/rss/eess.SP"),
    ("Nature", "https://www.nature.com/nature.rss"),
    ("IEEE Spectrum", "https://spectrum.ieee.org/feeds/feed.rss"),
    ("ScienceDaily", "https://www.sciencedaily.com/rss/computers_math/artificial_intelligence.xml"),
    ("ScienceDaily", "https://www.sciencedaily.com/rss/health_medicine/medical_devices.xml"),
    ("ScienceDaily", "https://www.sciencedaily.com/rss/space_time.xml"),
]
MAX_PER_FEED = 8          # newest items taken from each feed
MAX_POSTS = 3             # at most this many notes per day
POSTS_FILE = "posts.json"
UA = {"User-Agent": "mushfikurkhan-news-digest/1.0 (+https://mushfikurkhan.netlify.app)"}
API = "https://generativelanguage.googleapis.com/v1beta"


def get(url, data=None, headers=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def clean(text, limit=700):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def local(tag):
    return tag.rsplit("}", 1)[-1]


def read_feed(source, url):
    """Return [{source,title,link,summary}] from an RSS or Atom feed."""
    try:
        root = ET.fromstring(get(url))
    except Exception as e:                      # a broken feed must not stop the digest
        print(f"skip {url}: {e}", file=sys.stderr)
        return []
    out = []
    for node in root.iter():
        if local(node.tag) not in ("item", "entry"):
            continue
        f = {local(c.tag): c for c in node}
        title = clean(f["title"].text if "title" in f else "", 200)
        link = ""
        if "link" in f:
            link = (f["link"].text or f["link"].get("href") or "").strip()
        summary = ""
        for k in ("description", "summary", "content", "encoded"):
            if k in f and (f[k].text or "").strip():
                summary = clean(f[k].text)
                break
        if title and link.startswith("https://"):
            out.append({"source": source, "title": title, "link": link, "summary": summary})
        if len(out) >= MAX_PER_FEED:
            break
    return out


RETRY_CODES = {429, 500, 502, 503, 504}


def gemini(key, path, body=None, tries=5):
    """Call the Gemini API, waiting and retrying when Google is busy (503/429)."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    for i in range(tries):
        try:
            return json.loads(get(f"{API}/{path}", data=data, headers=headers, timeout=180))
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_CODES or i == tries - 1:
                raise
            print(f"Gemini busy ({e.code}), retrying in {15 * (i + 1)} s", file=sys.stderr)
        except urllib.error.URLError as e:
            if i == tries - 1:
                raise
            print(f"network problem ({e.reason}), retrying", file=sys.stderr)
        time.sleep(15 * (i + 1))


def models_to_try(key):
    """The preferred model first, then other text 'flash' models as fallbacks."""
    want = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-3.8-flash"
    try:
        data = gemini(key, "models?pageSize=200")
    except Exception as e:
        print(f"could not list models: {e}", file=sys.stderr)
        return [want]
    bad = ("tts", "live", "image", "audio", "embed", "preview", "exp", "thinking")
    names = [m["name"].split("/", 1)[1] for m in data.get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])
             and "flash" in m["name"] and not any(b in m["name"] for b in bad)]
    full = sorted([n for n in names if "lite" not in n], reverse=True)
    lite = sorted([n for n in names if "lite" in n], reverse=True)
    order = ([want] if want in names else []) + full + lite
    return list(dict.fromkeys(order)) or [want]


PROMPT = """You write a short daily science and technology digest for the personal website of
Md. Mushfikur Rahman Khan, a lecturer in Electrical and Electronic Engineering (Bangladesh) who works on
biomedical signal processing (ECG, EMG, EEG), machine learning and medical AI. Readers are students,
engineers and researchers in Bangladesh.

From the CANDIDATES below choose the {n} most important or interesting stories for these readers
(prefer: AI/ML methods, biomedical engineering and medical devices, signal processing, space science,
notable inventions). Skip stories that are mainly politics, business deals or opinion. Do not choose
two stories on the same subject.

For each chosen story write:
- "en": {{"title": short headline, "body": [2 to 3 short paragraphs]}}
  Paragraph 1-2: what was found or built, in plain words. Last paragraph starts with "Why it matters:".
- "bn": the same note in natural, correct standard Bangla (প্রমিত বাংলা) as a Bangladeshi science
  writer would write it — not word-for-word translation. Keep widely used technical terms in English in
  brackets where helpful, e.g. মেশিন লার্নিং (machine learning). Last paragraph starts with "কেন গুরুত্বপূর্ণ:".
- "id": the candidate's id number.

Rules: write everything in your own words; never copy sentences from the candidate text; quote nothing.
Use only facts in the candidate's title and summary; if something is unclear, say less rather than guess.
No hype words ("breakthrough", "revolutionary") unless the source itself establishes it. Each body
paragraph at most 60 words.

Return only JSON: {{"posts": [{{"id": 0, "en": {{...}}, "bn": {{...}}}}]}}

CANDIDATES:
{cands}
"""


def ask_gemini(key, models, cands, n):
    listing = "\n".join(f"[{i}] ({c['source']}) {c['title']}\n    {c['summary']}" for i, c in enumerate(cands))
    body = {
        "contents": [{"role": "user", "parts": [{"text": PROMPT.format(n=n, cands=listing)}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4},
    }
    last = None
    for model in models[:4]:
        try:
            print(f"asking {model}")
            resp = gemini(key, f"models/{model}:generateContent", body, tries=3)
            parts = resp["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
            return json.loads(text).get("posts", [])
        except Exception as e:           # busy, missing or bad answer: try the next model
            print(f"{model} failed: {e}", file=sys.stderr)
            last = e
    raise SystemExit(f"Gemini did not answer today ({last}). The digest will try again tomorrow.")


def valid_side(s):
    return (isinstance(s, dict) and isinstance(s.get("title"), str) and s["title"].strip()
            and isinstance(s.get("body"), list) and 1 <= len(s["body"]) <= 4
            and all(isinstance(p, str) and p.strip() for p in s["body"]))


def main():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        sys.exit("GEMINI_API_KEY is not set (add it under Settings > Secrets and variables > Actions).")
    with open(POSTS_FILE, encoding="utf-8") as f:
        posts = json.load(f)
    used = {l.get("url") for p in posts for l in p.get("links", [])}

    cands, seen = [], set()
    for source, url in FEEDS:
        for it in read_feed(source, url):
            if it["link"] in used or it["link"] in seen:
                continue
            seen.add(it["link"])
            cands.append(it)
    print(f"{len(cands)} new candidate stories")
    if not cands:
        return

    models = models_to_try(key)
    chosen = ask_gemini(key, models, cands[:60], min(MAX_POSTS, len(cands)))

    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=6))).date().isoformat()
    new, lines = [], []
    for p in chosen[:MAX_POSTS]:
        try:
            c = cands[int(p["id"])]
        except (KeyError, ValueError, IndexError, TypeError):
            continue                              # the link must be one we actually read
        if not (valid_side(p.get("en")) and valid_side(p.get("bn"))):
            continue
        new.append({
            "date": today, "tag": "News", "ai": True,
            "en": {"title": p["en"]["title"].strip(), "body": [x.strip() for x in p["en"]["body"]]},
            "bn": {"title": p["bn"]["title"].strip(), "body": [x.strip() for x in p["bn"]["body"]]},
            "links": [{"label": c["source"], "url": c["link"]}],
        })
        lines.append(f"### {p['en']['title'].strip()}\n\n" + "\n\n".join(p["en"]["body"])
                     + f"\n\n**{p['bn']['title'].strip()}**\n\n" + "\n\n".join(p["bn"]["body"])
                     + f"\n\nSource: {c['source']} — {c['link']}\n")
    if not new:
        print("nothing usable today")
        return

    with open(POSTS_FILE, "w", encoding="utf-8") as f:
        json.dump(new + posts, f, ensure_ascii=False, indent=2)
        f.write("\n")
    with open("pr_body.md", "w", encoding="utf-8") as f:
        f.write("Today's notes. Read them, then tap **Merge pull request** to publish, or close it to skip.\n"
                "Each note is shown in English and Bangla below.\n\n"
                + "\n---\n".join(lines))
    print(f"added {len(new)} notes")


if __name__ == "__main__":
    main()
