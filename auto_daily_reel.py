from __future__ import annotations
"""
100% Cloud Daily Reel Generator for Kisan Badlega (Editorial Split Reel Theme).
Two-way topic picker:
  Way 1: Picks next PENDING rows from topics.csv
  Way 2: If PENDING rows are exhausted and GEMINI_API_KEY is set, auto-generates new topics via Gemini Flash.
Downloads 3 topic-matched photos (with local fallback), builds 18s HTML from
brands/kisan-badlega/editorial-split-reel.html, generates 3 Hindi voiceovers, and renders .mp4.
"""
import argparse
import asyncio
import csv
import datetime
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import edge_tts
try:
    from gtts import gTTS
except ImportError:
    gTTS = None

from generate_gemini_voices import synthesize as gemini_tts, fit_tempo

API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CSV_PATH = "topics.csv"
TEMPLATE_CLEAN = os.path.join("brands", "kisan-badlega", "clean-editorial-reel.html")
TEMPLATE_SPLIT = os.path.join("brands", "kisan-badlega", "editorial-split-reel.html")
TEMPLATE_PATH = TEMPLATE_CLEAN
OUT_DIR = os.path.join("output", "kisan-badlega", "daily")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

FALLBACK_PHOTOS = [
    "projects/kisan-badlega-capsicum/assets/topics/capsicum_hero.jpg",
    "projects/kisan-badlega-capsicum/assets/topics/capsicum_harvest.jpg",
    "projects/kisan-badlega-capsicum/assets/topics/polyhouse_inside.jpg",
]

def now_ist() -> str:
    return datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

def load_csv(path: str) -> tuple[list[str], list[dict]]:
    with open(path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)

def save_csv(path: str, fieldnames: list[str], rows: list[dict]):
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

def ensure_sfx():
    """Generate clean SFX files in assets/audio/sfx/ if missing."""
    sfx_dir = os.path.join("assets", "audio", "sfx")
    os.makedirs(sfx_dir, exist_ok=True)
    specs = {
        "sfx_slam.mp3": ["-f", "lavfi", "-i", "sine=frequency=90:duration=0.35", "-af", "afade=t=out:st=0.05:d=0.30,volume=0.8"],
        "sfx_whoosh.mp3": ["-f", "lavfi", "-i", "anoisesrc=color=pink:duration=0.30", "-af", "bandpass=f=900:width_type=h:w=800,afade=t=in:st=0:d=0.08,afade=t=out:st=0.12:d=0.18,volume=0.5"],
        "sfx_pop.mp3": ["-f", "lavfi", "-i", "sine=frequency=520:duration=0.12", "-af", "afade=t=out:st=0.02:d=0.10,volume=0.6"],
    }
    for name, args in specs.items():
        out = os.path.join(sfx_dir, name)
        if not os.path.exists(out):
            subprocess.run(["ffmpeg", "-y", *args, "-ar", "44100", "-b:a", "128k", out], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def _unsplash_search(query: str, access_key: str, limit: int = 10) -> list[str]:
    """Return candidate photo URLs from Unsplash API for a query."""
    if not access_key:
        return []
    params = urllib.parse.urlencode({
        "query": query,
        "per_page": str(limit),
        "orientation": "portrait",
    })
    url = f"https://api.unsplash.com/search/photos?{params}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Client-ID {access_key}",
        "Accept-Version": "v1",
        "User-Agent": "KisanBadlegaBot/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"Unsplash search failed for '{query}' ({e})")
        return []
    bad_words = ("car", "vehicle", "automobile", "sedan", "suv", "traffic", "highway", "laptop", "smartphone", "office")
    urls: list[str] = []
    for item in data.get("results") or []:
        desc = f"{item.get('alt_description') or ''} {item.get('description') or ''}".lower()
        if any(f" {bw} " in f" {desc} " for bw in bad_words):
            continue
        u = (item.get("urls") or {}).get("regular") or (item.get("urls") or {}).get("full")
        if u and u not in urls:
            urls.append(u)
    return urls


def _wikimedia_search(query: str, limit: int = 12) -> list[str]:
    """Return candidate JPEG/PNG photo URLs from Wikimedia Commons for a query."""
    params = urllib.parse.urlencode({
        "action": "query",
        "generator": "search",
        "gsrnamespace": 6,
        "gsrsearch": f"{query} filetype:bitmap",
        "gsrlimit": limit,
        "prop": "imageinfo",
        "iiprop": "url|mime|size",
        "iiurlwidth": 1200,
        "format": "json",
    })
    url = f"https://commons.wikimedia.org/w/api.php?{params}"
    headers = {"User-Agent": "KisanBadlegaBot/1.0 (https://github.com/saurabhdevworks-code/videoMaker)"}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"Wikimedia search failed for '{query}' ({e})")
        return []

    pages = (data.get("query") or {}).get("pages") or {}
    skip_words = ("logo", "icon", "map", "diagram", "chart", "flag", "stamp", "coat_of_arms")
    urls = []
    for page in sorted(pages.values(), key=lambda p: p.get("index", 999)):
        title = (page.get("title") or "").lower()
        if any(w in title for w in skip_words):
            continue
        info_list = page.get("imageinfo") or []
        if not info_list:
            continue
        ii = info_list[0]
        if ii.get("mime") not in ("image/jpeg", "image/png"):
            continue
        if ii.get("width", 0) < 600:
            continue
        img_url = ii.get("thumburl") or ii.get("url")
        if img_url and img_url not in urls:
            urls.append(img_url)
    return urls


def fetch_topic_photos(row: dict, slug: str) -> list[str]:
    """Fetch 3 real topic-matched photos via Wikimedia Commons, reusing same-topic photos before local fallback."""
    topic_en = (row.get("topic_name") or row.get("slug") or "indian farming").replace("_", " ").strip()
    stop = {
        "business", "farming", "cultivation", "model", "profit", "india", "in",
        "crop", "crops", "and", "of", "best", "new", "top", "varieties", "variety",
        "icar", "iari", "rabi", "kharif", "zaid", "high", "yield", "modern",
        "smart", "guide", "tips", "2024", "2025", "2026", "2027",
    }
    core_words = [w for w in topic_en.split() if w.lower() not in stop and not w.isdigit()]
    core = " ".join(core_words) if core_words else "indian agriculture"

    unsplash_key = os.environ.get("UNSPLASH_ACCESS_KEY", "").strip()
    candidate_urls: list[str] = []
    queries = list(dict.fromkeys([
        core,
        f"{core} agriculture",
        f"{core} farm",
        f"{core} plant",
        f"{core} harvest",
        topic_en,
    ]))
    if unsplash_key:
        for q in queries:
            for u in _unsplash_search(q, unsplash_key, limit=10):
                if u not in candidate_urls:
                    candidate_urls.append(u)
            if len(candidate_urls) >= 9:
                break
    for q in queries:
        if len(candidate_urls) >= 12:
            break
        for u in _wikimedia_search(q, limit=15):
            if u not in candidate_urls:
                candidate_urls.append(u)
        if len(candidate_urls) >= 12:
            break

    headers = {"User-Agent": "KisanBadlegaBot/1.0 (https://github.com/saurabhdevworks-code/videoMaker)"}
    photos: list[str] = []
    seen_hashes: set[str] = set()
    for url in candidate_urls:
        if len(photos) >= 3:
            break
        idx = len(photos) + 1
        out_img = f"_daily_{slug}_p{idx}.jpg"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = resp.read()
            if len(data) > 15000:
                import hashlib
                h = hashlib.sha256(data).hexdigest()
                if h in seen_hashes:
                    continue
                seen_hashes.add(h)
                with open(out_img, "wb") as f:
                    f.write(data)
                photos.append(out_img)
                print(f"Downloaded Wikimedia photo {idx}: {out_img}")
                time.sleep(0.5)
        except Exception as e:
            print(f"Wikimedia download skipped ({e})")

    # Fill any remaining slots with distinct fallback photos (never reuse the same image)
    for fb in FALLBACK_PHOTOS:
        if len(photos) >= 3:
            break
        if fb not in photos:
            photos.append(fb)
    return photos[:3]

def _list_gemini_text_models() -> list[str]:
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={API_KEY}"
        with urllib.request.urlopen(url, timeout=15) as resp:
            models = json.loads(resp.read()).get("models", [])
        out = []
        for m in models:
            name = (m.get("name") or "").replace("models/", "")
            methods = m.get("supportedGenerationMethods") or []
            if "generateContent" in methods and "flash" in name and "tts" not in name and "image" not in name:
                out.append(name)
        return out
    except Exception:
        return []


def _current_indian_season() -> tuple[str, str, int, int]:
    now = datetime.datetime.now(IST)
    m = now.month
    month_name = now.strftime("%B")
    if m in (10, 11, 12, 1, 2):
        season = "Rabi (Winter)"
    elif m in (3, 4, 5):
        season = "Zaid (Summer)"
    else:
        season = "Kharif (Monsoon)"
    return month_name, season, m, now.year


def _row_matches_month(row: dict, month_num: int) -> bool:
    raw = (row.get("month") or "").strip().lower()
    if not raw or raw == "all":
        return True
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return str(month_num) in parts


def generate_topic_via_gemini(existing_topics: list[str], next_id: int) -> dict | None:
    if not API_KEY:
        return None
    month_name, season, month_num, year = _current_indian_season()
    angle = ["Best Varieties", "Top Varieties", f"New Varieties {year}", f"{month_name} Planting Guide"][next_id % 4]
    prompt = (
        f"Generate 1 unique Indian agriculture topic for an 18-second Hindi Reel focused on "
        f"current month '{month_name} {year}' ({season}) and category '{angle}' (real ICAR/IARI/state university or top hybrid crop varieties in India) "
        f"(DO NOT repeat any of: {', '.join(existing_topics[-15:])}). "
        "Return ONLY valid JSON with exact keys: "
        "slug, topic_name, badge, hook_title, sub_title, base_label, base_num, base_foot, "
        "hi_label, hi_num, hi_foot, step1_t, step1_d, step2_t, step2_d, step3_t, step3_d, "
        "profit_tag, profit_digits, bgm (one of bgm_1_desi_morning.mp3, bgm_2_mandi_profit.mp3, bgm_3_smart_agri_tech.mp3, bgm_4_kisan_documentary.mp3, bgm_5_desi_folk_groove.mp3). "
        "All text except slug/topic_name/bgm must be concise Hindi."
    )
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    candidates = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-2.0-flash-lite", "gemini-1.5-flash"]
    tried: set[str] = set()
    idx = 0
    while idx < len(candidates):
        model = candidates[idx]
        idx += 1
        if model in tried:
            continue
        tried.add(model)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={API_KEY}"
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = json.loads(resp.read())["candidates"][0]["content"]["parts"][0]["text"]
            raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            item = json.loads(raw)
            item["id"] = str(next_id)
            item["status"] = "PENDING"
            item["rendered_at"] = ""
            item["uploaded_at"] = ""
            item["platforms"] = ""
            item["video_file"] = ""
            item["notes"] = "auto-generated via Gemini"
            item["month"] = str(month_num)
            return item
        except urllib.error.HTTPError as e:
            if e.code == 404 and len(tried) == len(candidates):
                for m in _list_gemini_text_models():
                    if m not in tried:
                        candidates.append(m)
            print(f"Gemini topic gen ({model}) skipped: HTTP {e.code}")
        except Exception as e:
            print(f"Gemini topic gen ({model}) skipped: {e}")
    return None

def strict_fit_voice(path: str, max_sec: float = 5.5) -> float:
    """Guarantee voice file duration is <= max_sec so consecutive scene voices never overlap."""
    dur = float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path]
    ).decode().strip())
    if dur <= max_sec:
        return dur
    tempo = min(1.12, round(dur / max_sec + 0.02, 2))
    tmp = f"_strict_{os.path.basename(path)}"
    subprocess.run(
        ["ffmpeg", "-y", "-i", path, "-af", f"atempo={tempo}", "-ar", "44100", "-b:a", "192k", tmp],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    os.replace(tmp, path)
    dur2 = float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path]
    ).decode().strip())
    return dur2

async def edge_fallback(txt: str, fn: str, max_sec: float):
    raw = f"_raw_{os.path.basename(fn)}"
    last_err = None
    attempts = [
        ("hi-IN-MadhurNeural", {"pitch": "-4Hz"}),
        ("hi-IN-MadhurNeural", {}),
        ("hi-IN-SwaraNeural", {}),
    ]
    for voice, kw in attempts:
        try:
            await edge_tts.Communicate(txt, voice, **kw).save(raw)
            if os.path.exists(raw) and os.path.getsize(raw) > 0:
                last_err = None
                break
        except Exception as e:
            last_err = e
            await asyncio.sleep(1)

    if last_err is not None:
        print(f"edge-tts failed ({last_err}); falling back to gTTS for {fn}...")
        gTTS(text=txt, lang="hi", tld="co.in", slow=False).save(raw)

    af = "highpass=f=90,lowpass=f=7500,equalizer=f=150:width_type=o:width=1.3:g=3.0,acompressor=threshold=-18dB:ratio=3:attack=15:release=120,loudnorm=I=-16:TP=-1.5:LRA=11"
    subprocess.run(["ffmpeg", "-y", "-i", raw, "-af", af, "-ar", "44100", "-b:a", "192k", fn], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.path.exists(raw):
        os.remove(raw)
    strict_fit_voice(fn, max_sec)

def build_voices_script(row: dict) -> list[tuple[str, float]]:
    return [
        (f"{row['hook_title']} — जानिए सही फ़ॉर्मूला!", 6.8),
        (f"{row['base_label']} में {row['base_num']}, पर {row['hi_label']} में {row['hi_num']} कमाई!", 6.8),
        (f"{row['step1_t']} और {row['step2_t']} से {row['profit_digits']} कमाएं!", 6.8),
    ]

def build_html(row: dict, photos: list[str], voice_files: list[str], out_html: str, template_path: str = TEMPLATE_PATH):
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    # Point relative brand paths cleanly from repo root
    html = html.replace('href="kit.css"', 'href="brands/kisan-badlega/kit.css"')
    html = html.replace('src="assets/kisan_logo.png"', 'src="brands/kisan-badlega/assets/kisan_logo.png"')
    html = html.replace(
        'src="parts/header.html"',
        'src="brands/kisan-badlega/parts/header.html" logo="brands/kisan-badlega/assets/kisan_logo.png"',
    )

    # Inject audio tracks (BGM + 3 scene voiceovers + whoosh SFX) right after <body>
    bgm = row.get("bgm") or "bgm_1_desi_morning.mp3"
    audio_block = (
        f'\n  <audio id="bgm" src="{bgm}" data-volume="0.18" data-fade-in="0.8" data-fade-out="1.5" data-duck="0.35" loop></audio>'
        f'\n  <audio id="v1" src="{voice_files[0]}" data-start="0.2" data-volume="1.0"></audio>'
        f'\n  <audio id="v2" src="{voice_files[1]}" data-start="6.1" data-volume="1.0"></audio>'
        f'\n  <audio id="v3" src="{voice_files[2]}" data-start="12.1" data-volume="1.0"></audio>'
        f'\n  <audio id="sfxWh1" src="assets/audio/sfx/sfx_whoosh.mp3" data-start="5.85" data-volume="0.55"></audio>'
        f'\n  <audio id="sfxWh2" src="assets/audio/sfx/sfx_whoosh.mp3" data-start="11.85" data-volume="0.55"></audio>'
    )
    html = html.replace("<body>", "<body>" + audio_block, 1)

    # Update #gm-data JSON directly so {{data.*}} resolves cleanly
    if template_path.endswith("clean-editorial-reel.html"):
        words = row["hook_title"].split()
        mid = max(1, len(words) // 2)
        gm_data = {
            "title": f"Kisan Badlega — {row['topic_name']}",
            "tag": row["badge"].split("•")[0].strip(),
            "slogan": "किसान बदलेगा, तो देश बदलेगा!",
            "titlePrefix": " ".join(words[:mid]),
            "titleHighlight": " ".join(words[mid:mid+2]),
            "titleSuffix": " ".join(words[mid+2:]),
            "photo1": photos[0],
            "photo2": photos[1],
            "photo3": photos[2],
            "kicker1": row["badge"],
            "sub1": row["sub_title"],
            "accent1": "जानिए असली कमाई का गणित",
            "title2": f"{row['hi_label']} — {row['hi_foot']}",
            "m1Lbl": row["base_label"],
            "m1Num": row["base_num"],
            "m2Lbl": row["hi_label"],
            "m2Num": row["hi_num"],
            "step1T": f"1. {row['step1_t']}",
            "step1D": row["step1_d"],
            "step2T": f"2. {row['step2_t']}",
            "step2D": row["step2_d"],
            "profitText": f"{row['profit_tag']}: {row['profit_digits']}",
        }
    else:
        gm_data = {
            "title": f"Kisan Badlega — {row['topic_name']}",
            "tag": "ग्राउंड रिपोर्ट",
            "photo1": photos[0],
            "photo2": photos[1],
            "photo3": photos[2],
            "kicker1": row["badge"],
            "title1": row["hook_title"],
            "sub1": row["sub_title"],
            "title2": f"{row['hi_label']} — {row['hi_foot']}",
            "m1Lbl": row["base_label"],
            "m1Num": row["base_num"],
            "m2Lbl": row["hi_label"],
            "m2Num": row["hi_num"],
            "step1T": f"1. {row['step1_t']}",
            "step1D": row["step1_d"],
            "step2T": f"2. {row['step2_t']}",
            "step2D": f"{row['profit_tag']}: {row['profit_digits']}",
            "cta": "फॉलो करें • @kisanbadlega",
        }
    start_marker = '<script type="application/json" id="gm-data">'
    end_marker = "</script>"
    s_idx = html.find(start_marker)
    e_idx = html.find(end_marker, s_idx)
    if s_idx != -1 and e_idx != -1:
        html = html[: s_idx + len(start_marker)] + "\n" + json.dumps(gm_data, ensure_ascii=False, indent=2) + "\n" + html[e_idx:]

    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=2)
    args = parser.parse_args()

    ensure_sfx()
    os.makedirs(OUT_DIR, exist_ok=True)
    fieldnames, rows = load_csv(CSV_PATH)
    cur_month = datetime.datetime.now(IST).month
    all_pending = [r for r in rows if r.get("status", "").strip().upper() == "PENDING"]
    # Prioritize exact-month topics first, then 'all'-month topics, then any remaining PENDING topics
    exact_month = [r for r in all_pending if (r.get("month") or "").strip().lower() not in ("", "all") and _row_matches_month(r, cur_month)]
    any_month = [r for r in all_pending if r not in exact_month and _row_matches_month(r, cur_month)]
    other_pending = [r for r in all_pending if r not in exact_month and r not in any_month]
    pending = exact_month + any_month + other_pending

    while len(pending) < args.count:
        next_id = max([int(r["id"]) for r in rows if r.get("id", "").isdigit()] + [0]) + 1
        new_row = generate_topic_via_gemini([r["topic_name"] for r in rows], next_id)
        if not new_row:
            break
        rows.append(new_row)
        pending.append(new_row)
        save_csv(CSV_PATH, fieldnames, rows)

    selected = pending[:args.count]
    if not selected:
        print("No PENDING topics found in topics.csv.")
        return

    today = datetime.datetime.now(IST).strftime("%Y%m%d")
    gemini_exhausted = False
    for idx, row in enumerate(selected):
        tpl = TEMPLATE_CLEAN if idx % 2 == 0 else TEMPLATE_SPLIT
        print(f"\n=== Video {idx + 1}: {row['slug']} using {os.path.basename(tpl)} ===")
        slug = f"{today}_{row['id']}_{row['slug']}"
        photos = fetch_topic_photos(row, slug)

        voice_files = []
        for vi, (txt, max_sec) in enumerate(build_voices_script(row), start=1):
            vfile = f"_daily_{slug}_v{vi}.mp3"
            if API_KEY and not gemini_exhausted:
                try:
                    gemini_tts(txt, vfile, max_sec)
                    strict_fit_voice(vfile, max_sec)
                    time.sleep(22)
                except Exception as e:
                    if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                        gemini_exhausted = True
                    print(f"Gemini TTS failed ({e}) on {vfile}; using fallback TTS.")
                    asyncio.run(edge_fallback(txt, vfile, max_sec))
            else:
                asyncio.run(edge_fallback(txt, vfile, max_sec))
            voice_files.append(vfile)

        html_path = f"_daily_{slug}.html"
        mp4_path = os.path.join(OUT_DIR, f"kisan_{slug}.mp4")
        build_html(row, photos, voice_files, html_path, template_path=tpl)

        print(f"Rendering {mp4_path}...")
        subprocess.run(["node", "src/cli.js", "render", html_path, "-o", mp4_path], check=True)

        meta_path = os.path.splitext(mp4_path)[0] + ".json"
        with open(meta_path, "w", encoding="utf-8") as mf:
            json.dump({
                "topic_id": row["id"],
                "title": f"{row['hook_title']} | किसान बदलेगा #shorts",
                "description": f"{row['hook_title']}\n{row['sub_title']}\n\nफॉलो करें @kisanbadlega\n#shorts #kisanbadlega #farming #agriculture #indianfarmer",
                "tags": ["shorts", "kisanbadlega", "farming", "agriculture", "indianfarmer"],
            }, mf, ensure_ascii=False, indent=2)

        row["status"] = "RENDERED"
        row["rendered_at"] = now_ist()
        row["video_file"] = mp4_path.replace("\\", "/")
        save_csv(CSV_PATH, fieldnames, rows)
        print(f"DONE: {mp4_path}")

if __name__ == "__main__":
    main()
