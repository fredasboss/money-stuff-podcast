#!/usr/bin/env python3
"""
process_article.py
Turns an article you emailed to your +podcast address into a podcast episode.

Run by .github/workflows/generate-article.yml. It:
  1. cleans up the email text (forwarding headers, links, footnote numbers),
     or, if you only sent a link, downloads the article from that link;
  2. reads it aloud with the Kokoro voice;
  3. saves an MP3 in articles/audio/ and adds it to articles/feed.xml.
"""

import json
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIO_DIR = os.path.join(HERE, "audio")
FEED_FILE = os.path.join(HERE, "feed.xml")

GITHUB_USERNAME = os.environ.get("GITHUB_USERNAME", "fredasboss")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "money-stuff-podcast")
BASE_URL = f"https://{GITHUB_USERNAME}.github.io/{GITHUB_REPO}/articles"

VOICE = os.environ.get("KOKORO_VOICE", "af_heart")
SPEED = float(os.environ.get("KOKORO_SPEED", "1.0"))
KEEP = int(os.environ.get("KEEP_EPISODES", "60"))
MAX_AUDIO_MB = int(os.environ.get("MAX_AUDIO_MB", "350"))   # GitHub Pages allows 1 GB for the whole site
MODEL_DIR = os.environ.get("KOKORO_MODEL_DIR", "models")
MAX_CHARS = 120_000  # roughly 2 hours of audio

ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"


# --------------------------------------------------------------------------
# 1. Getting and cleaning the text
# --------------------------------------------------------------------------

FWD_MARKERS = [
    r"^-{3,}\s*Forwarded message\s*-{3,}",
    r"^Begin forwarded message:",
    r"^-{3,}\s*Original Message\s*-{3,}",
    r"^_{5,}\s*$",  # Outlook draws a line before the forwarded header
]
HEADER_LINE = re.compile(r"^(From|Sent|Date|To|Cc|Subject|Reply-To)\s*:", re.I)


def strip_forwarding(text: str) -> str:
    """Drop everything up to and including the forwarded-message header block
    (your own note and signature sit above it)."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        s = line.strip()
        if any(re.match(m, s, re.I) for m in FWD_MARKERS):
            start = i + 1
            break
        # Outlook sometimes has no marker line, just a From:/Sent: block
        if re.match(r"^From\s*:", s, re.I) and i + 1 < len(lines) and HEADER_LINE.match(lines[i + 1].strip()):
            start = i
            break
    if start is None:
        return text
    j = start
    while j < len(lines) and (HEADER_LINE.match(lines[j].strip()) or not lines[j].strip()):
        j += 1
    return "\n".join(lines[j:])


def find_url(text: str):
    urls = re.findall(r"https?://[^\s<>\"]+", text)
    return urls[0].rstrip(").,>") if urls else None


def fetch_article(url: str):
    """Download a web page and pull out the article text and title."""
    import trafilatura

    try:
        downloaded = trafilatura.fetch_url(url)
    except Exception as e:
        print(f"Download failed: {e}")
        return None, None
    if not downloaded:
        return None, None
    body = trafilatura.extract(downloaded, include_comments=False, include_tables=True,
                               favor_precision=True)
    meta = trafilatura.extract_metadata(downloaded)
    title = meta.title if meta and meta.title else None
    return title, body


# --- PDFs ---------------------------------------------------------------
def held_file_request(asset, method="GET"):
    import urllib.request
    owner, repo = os.environ.get("GITHUB_USERNAME", "fredasboss"), os.environ.get("GITHUB_REPO", "money-stuff-podcast")
    headers = {"Accept": "application/octet-stream" if method == "GET" else "application/vnd.github+json", "User-Agent": "podcast"}
    req = urllib.request.Request(f"https://api.github.com/repos/{owner}/{repo}/releases/assets/{int(asset)}",
                                 headers=headers, method=method)
    # not passed on when GitHub redirects to its file store
    req.add_unredirected_header("Authorization", "Bearer " + os.environ.get("GITHUB_TOKEN", ""))
    return req


def delete_held_files(payload):
    """Delete the emailed PDFs from the holding area once the episode is out."""
    import urllib.request
    for f in payload.get("pdfs") or []:
        for asset in (f.get("asset"), f.get("text_asset")):
            if asset:
                try:
                    urllib.request.urlopen(held_file_request(asset, "DELETE"), timeout=60).close()
                    print("Deleted an emailed PDF from the holding area")
                except Exception as e:
                    print(f"Could not delete a held file (the weekly clean-up will): {e}")


def held_file(asset) -> bytes:
    """The inbox watcher puts PDFs in a private holding area (a draft release) and sends only their ids."""
    import urllib.request
    if not str(asset or "").isdigit():
        return b""
    req = held_file_request(asset)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:
            print(f"Could not download attachment (try {attempt + 1}): {e}")
            time.sleep(5)
    return b""


def fetch_pdf(url: str) -> bytes:
    """The file behind a link, if it is a PDF."""
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "application/pdf,*/*"})
        with urllib.request.urlopen(req, timeout=60) as r:
            if "pdf" in (r.headers.get("Content-Type") or "").lower() or ".pdf" in url.lower():
                data = r.read(60_000_000)
                return data if data[:1024].find(b"%PDF") != -1 else b""
    except Exception as e:
        print(f"Could not download that link as a PDF: {e}")
    return b""


def read_pdf(data: bytes, name: str = "", plain: str = ""):
    """-> (text, footnotes, title, headings). `plain` is Google's text version, used for scans."""
    import tempfile
    paras, notes, title = [], [], ""
    if data:
        try:
            from pdf_article import extract
            with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
                tmp.write(data)
                tmp.flush()
                paras, notes, title = extract(tmp.name)
        except Exception as e:
            print(f"Could not read {name or 'the PDF'} by layout: {e}")
    words = sum(len(p.split()) for p, _ in paras)
    print(f"PDF {name}: {words} words of article text, {len(notes)} footnotes")
    if words < 150 and len(plain.split()) > words:
        print("Using Google's text version instead (probably a scan)")
        return plain, [], title, set()
    return "\n\n".join(p for p, _ in paras), notes, title, {squash(p) for p, h in paras if h}


def squash(x: str) -> str:
    return re.sub(r"[\W_]+", "", x).lower()


# Footnote numbers glued to the end of a sentence or word: "milk.1 If", "protein.2–5",
# "DV).6", "reagents.21". Decimals like "0.35" and names like "B12" are left alone.
CITE_AFTER_PUNCT = re.compile(
    r"(?<=[A-Za-z\)%”\"’])([\.\,;:\)”\"’]+)(\d{1,3}(?:\s?[–\-,]\s?\d{1,3})*)(?=\s|$)")
UNITS = {
    "mg/mL": "milligrams per milliliter", "CFU/mL": "colony-forming units per milliliter",
    "mg/dL": "milligrams per deciliter", "mg": "milligrams", "kg": "kilograms",
    "km": "kilometers", "mph": "miles per hour", "bps": "basis points",
}
CITE_AFTER_WORD = re.compile(r"(?<=[a-z]{3})(\d{1,2}(?:[–\-,]\d{1,2})*)(?=[\s\.,;:]|$)")


def clean_paragraph(p: str) -> str:
    p = re.sub(r"https?://\S+", "", p)
    p = re.sub(r"\bmailto:\S*", "", p)
    # image descriptions and share buttons in [brackets]; short [insertions] in quotes are kept
    p = re.sub(r"\[\s*(?:photo|image|illustration|chart|graphic|video|logo|share|tweet|post to|email this|"
               r"axios on|follow|view in|a (?:line|bar)? ?chart)[^\]]*\]?", "", p, flags=re.I)
    p = re.sub(r"\[[^\]]{40,}\]", "", p)
    if re.fullmatch(r"(?:\s*\[[^\]]*\]?[\s.,|]*)+", p):
        return ""
    p = re.sub(r"(^|\s)\*+(?=\s)", r"\1", p)                  # inline "*" bullets
    p = re.sub(r"\*(\S(?:[^*]*?\S)?)\*", r"\1", p)            # *emphasis*
    p = p.replace("*", "")                                     # any stray asterisks
    p = re.sub(r"_+", " ", p).strip()                          # _underscore_ formatting
    p = re.sub(r"\s+[|•·]\s+", ". ", p)               # " | " and " · " separators
    # words run together where a link used to be: "HuangBuilt", "ofAnthropic"
    p = re.sub(r"\b([a-z]{2,}|[A-Z][a-z]{2,})([A-Z][a-z]{2,})\b", r"\1 \2", p)
    p = re.sub(r"([a-z]{2})\.([A-Z][a-z])", r"\1. \2", p)     # "so.Next" -> "so. Next"
    p = re.sub(r"^[*•·▪●\-–]\s+", "", p)        # list bullets
    p = re.sub(r"\[\d+(?:[–\-,]\d+)*\]", "", p)            # [12] style references
    p = re.sub(r"\b((?:19|20)\d\d)\.\d{1,3}(?=\s|$)", r"\1.", p)   # "2014.18" -> "2014."
    p = CITE_AFTER_PUNCT.sub(lambda m: m.group(1), p)
    for unit, spoken in UNITS.items():
        p = re.sub(rf"(?<=\d)\s*{re.escape(unit)}\b", " " + spoken, p)
        p = re.sub(rf"\b{re.escape(unit)}\b", spoken, p)
    p = CITE_AFTER_WORD.sub("", p)
    p = p.replace("\t", ", ")                             # table cells
    p = re.sub(r"(\d)\s*°\s*F\b", r"\1 degrees Fahrenheit", p)
    p = re.sub(r"(\d)\s*°\s*C\b", r"\1 degrees Celsius", p)
    p = re.sub(r"~\s*(?=\d)", "about ", p)
    p = re.sub(r"<\s*(?=\d)", "less than ", p)
    p = re.sub(r">\s*(?=\d)", "more than ", p)
    p = re.sub(r"#(?=\d)", "number ", p)
    # round-by-round scores: 78-82-85-95—340 -> 78, 82, 85, 95, 340
    p = re.sub(r"(?<![\d-])\d{2}(?:[–-]\d{2}){2,3}(?:\s*[—–-]\s*\d{3})?(?![\d-])", lambda m: re.sub(r"\s*[—–-]\s*", ", ", m.group(0)), p)
    p = re.sub(r"(\d)\s*[–-]\s*(\d)", r"\1 to \2", p)       # 4–5 -> 4 to 5
    p = p.replace("—", ", ").replace("–", ", ")
    p = re.sub(r"\s+([,.;:!?])(?=[\s\"”’)]|$)", r"\1", p)     # "word ." -> "word."
    p = re.sub(r"([?!])\.", r"\1", p)                          # "BTD?." -> "BTD?"
    p = re.sub(r"[ \t]{2,}", " ", p)
    return p.strip()


ABBREV_END = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Mx|Dr|Prof|Sen|Rep|Gov|Gen|Lt|Col|Sgt|Capt|Adm|Maj|Brig|Cmdr|Cpl|Spc|Sens|Reps|Rev|Hon|St|Mt|Ft|"
                        r"vs|No|Inc|Corp|Co|Jr|Sr)\.|\b(?:[A-Z]\.){2,})$")
# "... led by Maj. Gen. John B." + "Hinson, was headed": the line wrapped after a middle initial
INITIAL_END = re.compile(r"\b(?:Mr|Ms|Mrs|Dr|Gen|Lt|Col|Maj|Sgt|Capt|Adm|Sen|Rep|Gov|Judge|Justice|General|Senator)\.? "
                         r"(?:[A-Z][a-z]+ )?[A-Z]\.$")
CAPTION_CREDIT = re.compile(r"(\.\s+the new york times|for (the )?(new york times|washington post|wall street journal|the times)|"
                            r"getty images|associated press|reuters|agence france-presse|\bafp|\bepa\b|"
                            r"bloomberg|shutterstock|alamy|department of justice|courtesy of [^.]{1,60}|"
                            r"via [A-Z][^.]{0,40}|/ ?[A-Z][\w.]+)\.?$", re.I)


DANGLING_WORD = re.compile(r"\b(a|an|the|of|in|on|to|for|with|and|or|by|at|from|as|its|their|his|her|our|your)$", re.I)
BULLET_START = re.compile(r"[*•·▪●\-–]\s")


PHOTO_CREDIT_END = (r"(?:[A-Z][\w.'’-]+\s+){1,3}[A-Z][\w.'’-]+\s*/\s*(?:The\s+New\s+York\s+Times|[A-Z]{2,5}|"
                    r"Getty\s+Images|Reuters|Associated\s+Press|Agence\s+France-Presse|Bloomberg|Shutterstock|"
                    r"The\s+Athletic|USA\s+Today\s+Sports|Imagn\s+Images|AFP\s+via\s+Getty\s+Images|"
                    r"[A-Z][\w&.-]+(?:\s+[A-Z][\w&.-]+){0,2}\s+via\s+Getty\s+Images|EPA|AP)(?:\s*(?:—|–|-|,|/)\s*(?:Getty\s+Images|Shutterstock|Reuters|Redux|Polaris))?(?=[A-Z\s]|$)")


try:
    from wordfreq import zipf_frequency
except ImportError:                       # optional: only used to split glued words
    zipf_frequency = None


GLUE_SMALL = set("""a an the and or but of in on at to for with by as is it its from that this his her their our
    your my we he she they was were has have had be been not than then into onto about after before""".split())
GLUE_VERBS = set("says said makes made writes wrote reports reported notes noted explains argues has had is was".split())


def unglue_words(b: str) -> str:
    """'glass fromhis' / 'lowerin' / 'Lukemakes the case' -> words run together where a link was removed.
    Only splits off a small common word (or a reporting verb after a name), so compounds like
    'robotaxis' or 'Polymarket' are left alone."""
    if zipf_frequency is None:
        return b
    def fix(m):
        w = m.group(0)
        if zipf_frequency(w.lower(), "en") > 0:
            return w
        for i in range(2, len(w) - 1):
            a, c = w[:i], w[i:]
            al = a.lower()
            if a[0].isupper() and c in GLUE_VERBS and zipf_frequency(al, "en") >= 3.5:
                return a + " " + c
            if (al in GLUE_SMALL and w[0].islower() and zipf_frequency(c, "en") >= 3.5) or \
               (c in GLUE_SMALL and zipf_frequency(al, "en") >= 3.5):
                return a + " " + c
        return w
    return re.sub(r"(?<![\w@./-])[A-Za-z][a-z]{4,}(?![\w@-]|\.\w)", fix, b)


# a caption that ends in a credit with no photographer's name or no slash
BLOCK_CREDIT = re.compile(r"(?:\bObtained by The New York Times|@\w+, ?via \w+|/ ?Agence France-Presse|"
                          r"[.”] Agence France-Presse(?: ?[—–-] ?Getty Images)?|[.”] (?:Reuters|Associated Press|Getty Images|"
                          r"Agence France-Presse|EPA)(?:, via [A-Z][\w ]{2,25})?)$")


def drop_credited_captions(text: str) -> str:
    """Drop '... after the Iranian attack on March 1. Obtained by The New York Times' and
    '... friendly fire. @name, via X', keeping a headline stuck to the end of it."""
    out = []
    for block in re.split(r"(\n[ \t]*\n)", text):
        lines = block.split("\n")
        for i in range(1, min(len(lines), 9) + 1):
            flat = " ".join(" ".join(lines[:i]).split())
            rest = [l.strip() for l in lines[i:] if l.strip()]
            if len(flat) < 450 and BLOCK_CREDIT.search(flat) and (
                    not rest or (len(rest) == 1 and len(rest[0]) < 90 and not re.search(r"[.!”]$", rest[0]))):
                marker = re.match(r"[\s)]*\[image:[^\]]*\]", block)      # keep the picture marker for the later steps
                block = (marker.group(0) + "\n\n" if marker else "") + "\n".join(rest)
                break
        out.append(block)
    return "".join(out)


LOOSE_CREDIT = re.compile(r"^(.{10,350}?)(?:[A-Z][\w.'’-]+\s+){1,3}[A-Z][\w.'’-]+\s*/\s*"
                          r"(?:The New York Times|Getty Images|Associated Press|Agence France-Presse|[A-Z]{2,5}\b|"
                          r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)(?:\s*(?:—|–|,)\s*Getty Images)?(.*)$", re.S)


def drop_loose_caption(b: str) -> str:
    """A photo caption with no image marker before it: 'Guests scrape off bites... Yamini Potluri/Moet Hennessy'
    or '... Toby Melville/ReutersA new auction record' (caption, credit, then the next headline)."""
    m = LOOSE_CREDIT.match(b)
    if not m:
        return b
    rest = m.group(2).strip()
    if rest == "" or (len(rest) < 90 and rest[:1].isupper() and not re.search(r"[.!?]", rest)):
        return rest
    return b


def drop_captions(text: str) -> str:
    """Drop the photo caption that follows an [image: ...] placeholder (NYT style:
    'Leon Black ... in a photo the Justice Department released. U.S. Department of Justice')."""
    def repl(m):
        cap = m.group(2)
        flat = " ".join(cap.split())
        if len(flat) < 320 and (CAPTION_CREDIT.search(flat) or re.search(r"\b(photo|pictured|photograph)\b", flat, re.I)):
            return m.group(1) + "\n"
        return m.group(0)
    return re.sub(r"(\[image:[^\]]*\])[ \t]*\n(?:[ \t]*\n)+((?:[^\n]*\S[^\n]*\n){1,4})(?=[ \t]*\n|\Z)",
                  repl, text.replace("\r\n", "\n"))


RELATED_HEAD = re.compile(r"(?im)^[ \t]*(?:\[image:[^\]]*\])?[ \t]*(?:top [a-z .'&-]{0,25}stories|more (?:from|on) [^\n]{1,40}|"
                          r"related(?: stories| coverage| reading| articles)?|recommended(?: for you| reading)?|read next|"
                          r"most (?:popular|read)|editors?['’]? picks|our picks|trending(?: now)?|you might also like|"
                          r"also on [^\n]{1,30}|latest [a-z ]{0,20}(?:news|stories)|catch up on [^\n]{1,50}|"
                          r"(?:more of |read )?our [^\n]{1,30} coverage|further reading|previously|in case you missed it)[ \t:]*$")
NAME = r"[A-Z][a-z]+(?: [A-Z]\.)? [A-Z][\w'’-]+"
CAPTION_ONLY = re.compile(r"(?:[A-Z][\w.'’-]+ ){1,3}[A-Z][\w.'’-]+ ?/ ?[A-Z][\w .&-]{1,40}")


def drop_widgets(text: str) -> str:
    """Remove sports widgets, 'Top stories' link lists and related-article teasers."""
    # The Athletic pick'em poll: PICK'EM / Tonight 8:00 PM / TOR / @MIN / 16% Picked / 294 votes
    text = re.sub(r"(?ims)^[ \t]*pick['’]?em\b[^\n]*\n(?:[^\n]*\n){0,12}?[ \t]*[\d,]+ votes?[ \t]*$", "", text)
    text = re.sub(r"(?im)^[ \t]*(\d{1,3}% picked|[\d,]+ votes?)[ \t]*$", "", text)
    # "TOP NHL STORIES" + the headlines under it (short blocks that don't read as sentences)
    out, pos = [], 0
    for m in RELATED_HEAD.finditer(text):
        if m.start() < pos:
            continue
        out.append(text[pos:m.start()])
        rest = text[m.end():]
        blocks = re.split(r"(\n[ \t]*\n)", rest)
        used, n = 0, 0
        first = next((x.strip() for x in blocks if x.strip()), "")
        bullets_only = bool(BULLET_START.match(first))
        while n < 8 and used < len(blocks):
            b = blocks[used].strip(" \t\n\u200a\u200b\u00a0")
            if not b:
                used += 1
                continue
            flat = " ".join(b.split())
            if bullets_only and not BULLET_START.match(flat) and not CAPTION_ONLY.fullmatch(flat):
                break
            if len(flat) > 220 or flat[:1] in "“\"" or re.search(r"[a-z]\.$", flat):
                break
            used += 2   # the block and the blank line after it
            n += 1
        pos = m.end() + len("".join(blocks[:used]))
    out.append(text[pos:])
    text = "".join(out)
    # related-story teaser: a headline line followed directly by its byline ("Fluto Shinzawa and Rachael Tinde")
    text = re.sub(rf"(?m)(?:(?<=\n\n)|(?<=[.!?”\"]\n))[^\n]{{10,160}}?(?<![.,;:])\n(?!York Times|Street Journal)"
                  rf"{NAME}(?: and {NAME})?[ \t]*$", "", text)
    text = re.sub(r"(The Athletic)(?=[a-z])", r"\1 ", text)
    return text


def clean_substack(text: str) -> str:
    """Raw-text junk in Substack emails, mostly in hand-forwarded copies."""
    # "Forwarded this email? Subscribe here" ... title, subtitle, author, date, buttons ... "READ IN APP"
    text = re.sub(r"(?is)Forwarded this email\?\s*Subscribe here.{0,6000}?READ IN APP[^\n]*", "\n\n", text, count=1)
    # copyright line and mailing address at the very end
    m = list(re.finditer(r"(?m)^[ \t]*©?[ \t]*20\d\d[ \t]+[A-Z][\w.'’& -]{2,45}(?:<[^\n]*)?$", text))
    if m and re.search(r"unsubscribe", text[m[-1].start():], re.I) and m[-1].start() > len(text) * 0.5:
        text = text[:m[-1].start()]
    # the picture at the top: its caption is the first line, ending in a credit: "... in Nebraska. (White House)"
    text = re.sub(r"(?is)\A(\s*View this post on the web at[^\n]*\n\s*(?:[^\n]{1,160}\n\s*)?)"
                  r"[^\n]{10,200}\((?-i:[A-Z])[^()\n]{1,60}\)\.?[ \t\r]*\n", r"\1\n", text, count=1)
    # embedded posts from X: handle, picture and "5:54 AM · Dec 27, 2026 · 117 Views" lines
    text = re.sub(r"(?m)^[ \t]*(?:\[X avatar for [^\]]*\]|@\w{2,20}|\[Image\])[ \t]*$", "", text)
    text = re.sub(r"(?m)^[ \t]*\d{1,2}:\d\d [AP]M\b[^\n]{0,60}\bViews?[ \t]*$", "", text)
    text = re.sub(r"(?im)^[ \t]*(?:share|upgrade to paid|leave a comment|subscribe(?: now)?|restack|like|comment)"
                  r"[ \t]*(?:<[^>\n]*>|\[[^\]\n]*\])?[ \t]*$", "", text)
    text = re.sub(r"[\u00b9\u00b2\u00b3\u2070-\u2079]+(?=\s|$)(?<=[.,;:!?”’\")][\u00b9\u00b2\u00b3\u2070-\u2079])", "", text)  # footnote marks
    # lines the English voice can't read (Hebrew, Arabic, Cyrillic, Chinese ...)
    def foreign(line):
        letters = [c for c in line if c.isalpha()]
        return len(letters) >= 3 and sum(ord(c) > 0x36f for c in letters if not 0x1e00 <= ord(c) <= 0x1eff) > len(letters) * 0.5
    return "\n".join("" if foreign(l) else l for l in text.split("\n"))


def to_paragraphs(text: str):
    """Split into paragraphs, rejoin hard-wrapped lines, and mark headings."""
    # emoji rating legend ("🟡 for “meh.” 🔴 for “yeah?”")
    text = re.sub(r"(?:[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]\ufe0f?\s*for\s+[“\"][^”\"\n]{1,25}[”\"][ \t]*)+", "", text)
    text = text.replace("\r\n", "\n").replace("\u00a0", " ")
    # invisible padding characters newsletters put after the preview line
    text = "".join(ch for ch in text
                   if ch == "\u00b0" or (unicodedata.category(ch) not in ("So", "Sk", "Cs", "Co")
                                          and not 0x2190 <= ord(ch) <= 0x21ff
                                          and not 0xfe00 <= ord(ch) <= 0xfe0f and ch != "\u20e3"))
    text = re.sub(r"\u2060\d{1,3}", "", text)          # NYT footnote/graphic markers ("sex.\u20605")
    text = re.sub("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f"
                  "\u2028-\u202e\u2060-\u2064\u3164\ufeff\uffa0]", "", text)
    # leftovers of links: a "<" or "<URL>" on its own line sat mid-sentence, so rejoin it
    text = re.sub(r"https?://[^\s>]+", "", text)
    text = re.sub(r"<[^<>]*?(?:\?subject=|&body=|%[0-9A-Fa-f]{2})[^<>]*>", " ", text, flags=re.S)  # share-by-email links
    text = re.sub(r"\S*(?:mailto:|\?subject=|&body=)\S*", "", text)
    text = re.sub(r"\S*%[0-9A-Fa-f]{2}\S*", "", text)                     # URL-encoded leftovers
    text = drop_credited_captions(text)
    # caption on its own line: "Charles Kunkle (left) with 18-year-old Arnold Palmer at 1948 Sunnehanna Amateur"
    text = re.sub(r"(?m)^[ \t]*[A-Z][^\n(]{0,60}\((?:left|right|center|far left|far right)\)[^\n]{0,120}[^\n.!?:,;”\" \t][ \t]*$", "", text)
    text = re.sub(r"(for The New York Times)(?=[A-Z])", r"\1\n\n", text)   # caption glued to next headline
    # caption directly under an image, ending in a photo credit ("... Kenny Holston/The New York Times")
    text = re.sub(r"(\[image:[^\]]*\])[ \t]*\n(?:[ \t]*\n)*(?:[^\[\n][^\[]{0,400}?" + PHOTO_CREDIT_END + r"|"
                  r"(?:The New York Times|Getty Images)[ \t]*(?=\n))[ \t]*", "\\1\n\n\x01", text)
    text = re.sub(r"(?m)^[ \t|]*[\w-]+(?:\.[\w-]+)*\.(?:com|org|net)[ \t]*$", "", text)       # "|nytimes.com"
    text = re.sub(r"\(?\s*Was\s+this\s+(?:newsletter|email)\s+forwarded\s+to\s+you\?\s*Sign\s+up\s+here\.?\s*\)?", "", text, flags=re.I)
    text = re.sub(r"(?is)^[ \t]*puzzle of the day[ \t]*\n.{0,1500}?(?:try|play) the (?:newest|latest|new) puzzle here[^\n]*\n(?:\s*\.[ \t]*\n)?",
                  "", text, flags=re.M)
    text = re.sub(r"(The\s+New\s+York\s+Times)[ \t]*\n(?=[^\n])", r"\1\n\n", text)   # credit glued to next headline
    text = re.sub(r"[ \t]*\[\s*\]", "", text)                                   # "[ ]" left where a link was
    text = clean_substack(text)
    # "Also in today's DD ..." + the headlines of later sections, one per line
    text = re.sub(r"(?im)^[ \t]*(?:also )?in (?:today|this week|this issue|this edition)['’]?s?\b[^\n]{0,40}(?:…|\.\.\.|:)[ \t]*\n"
                  r"(?:[ \t]*\n|[^\n]{3,110}(?<![.!?”\"])[ \t]*\n){1,8}?(?=[^\n]{111}|[^\n]*[.!?”\"][ \t]*\n)", "\n\n", text)
    text = drop_captions(text)
    text = drop_widgets(text)
    text = re.sub(r"\*([^*\n]{0,59}[A-Za-z0-9])\*(?=[A-Za-z0-9])", r"*\1* ", text)      # "*The Athletic*this" -> spaced
    text = re.sub(r"\[image:[^\]]*\]", "", text)
    text = re.sub(r"(?im)^[ \t]*(skip )?advertisement[ \t]*$", "", text)         # NYT "SKIP ADVERTISEMENT"
    # interactive-graphic labels glued together ("BusinessAcademiaEntertainment...")
    text = re.sub(r"(?m)^(?:[A-Z][a-z]+){4,}[ \t]*\n(?:[A-Z][a-z]+[ \t]*\n(?=[ \t]*\n))?", "", text)
    # "(Read more on how we reported this story.)" whose link was removed
    text = re.sub(r"\((?:read|see|watch|listen|learn)\b[^()]{0,120}?\.?\s*\)", "", text, flags=re.I)
    text = re.sub(r"(?im)^[ \t]*view[ \t]*\n[ \t]*in (your )?browser[ \t]*$", "", text)
    text = re.sub(r"(?im)^[ \t]*(view|in browser)[ \t]*$", "", text)
    # Markdown-style newsletters (e.g. The Race): headings, dividers, image lines, [links](...)
    text = re.sub(r"-{4,}", "\n\n", text)                                      # ---------- dividers
    text = re.sub(r"(?m)^[ \t]*(#{1,6}[ \t]*)+", "", text)                       # ###### heading marks
    text = re.sub(r"(?m)[ \t]#{2,6}[ \t]", " ", text)
    text = re.sub(r"(?im)^[ \t]*(view image|follow image link|image|caption)[ \t]*:.*$", "", text)
    text = re.sub(r"\[([^\]\n]*)\]\([^)\n]*\)?", r"\1", text)                # [text](link) -> text
    text = re.sub(r"(?<![\w])_([^_\n]+?)_(?![\w])", r"\1", text)               # _italics_
    text = re.sub(r"[ \t]*\([ \t]*\)?[ \t]*$", "", text, flags=re.M)              # "(" left where a link was
    text = re.sub(r"(?im)^[ \t]*(read|view) in (your )?browser[ \t]*$", "", text)
    text = re.sub(r"[ \t]*\n[ \t]*[<>][<> \t]*\n[ \t]*(?=\S)", " ", text)
    text = re.sub(r"<(?!\s*\d)|(?<!\d)>(?!\s*\d)", " ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = "\n".join(l.strip() for l in text.split("\n"))
    # Each line is its own paragraph, except lines that look hard-wrapped
    # (long, and not ending a sentence), which are joined to the next line.
    blocks, cur = [], ""
    after_scrap = False
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            if cur:
                blocks.append(cur)
            cur = ""
            continue
        # a removed link left a blank line mid-sentence: rejoin it to the previous block
        if not cur and blocks and "\t" not in blocks[-1] and (
                line[:1] in ")],;.:”’" or
                (line[:1].islower() and not re.search(r"[.!?:;\"”)]$", blocks[-1]))):
            cur = blocks.pop() + " " + line
            continue
        mid_sentence = cur and not BULLET_START.match(line) and (
            ABBREV_END.search(cur) or INITIAL_END.search(cur) or line[:1] in ")],;.:”’—–" or after_scrap or re.search(r",[”\"]$", cur) or (DANGLING_WORD.search(cur) and not line.startswith("By ")) or
            (line[:1].islower() and not re.search(r"[.!?][\"”]?$", cur)))
        after_scrap = False
        if cur.startswith("\x01"):          # headline left over after a photo caption was removed
            mid_sentence = True
        if cur and "\t" not in cur and "\t" not in line and (mid_sentence or (
                50 <= len(cur) and not re.search(r"[.!?:;\"”)][\d,–-]*$", cur))):
            cur += " " + line
            # a line that is only punctuation (":", "”") means a link was cut out mid-sentence
            after_scrap = bool(re.fullmatch(r"[:;,”’\"]+", line))
        else:
            if cur:
                blocks.append(cur)
            cur = line
    if cur:
        blocks.append(cur)
    blocks = [re.sub(r"(?<!\.)(?<!\.\s)([.!?])\s+\.(?=\s|$)(?!\s*\.)", r"\1", b.replace("\x01", "")) for b in blocks]
    blocks = [b for b in blocks if b.strip()]
    blocks = [re.sub(r"(?<=[a-z][.?!])(?=[A-Z][a-z])", " ", re.sub(r"\s+([.,;:!?])(?=[A-Z])", r"\1 ", b)) for b in blocks]
    blocks = [unglue_words(b) for b in blocks]
    blocks = [b for b in (drop_loose_caption(b) for b in blocks) if b.strip()]

    out = []
    for b in blocks:
        if "\t" in b:  # a table row: drop footnote numbers from the last cell, read as one sentence
            cells = [c.strip() for c in b.split("\t") if c.strip()]
            if cells:
                cells[-1] = re.sub(r"(?<=[A-Za-z\)])\d{1,3}(?:[,–-]\d{1,3})*$", "", cells[-1])
            para = clean_paragraph(", ".join(cells))
            if para:
                out.append((para if re.search(r"[.!?]$", para) else para + ".", False))
            continue
        b = re.sub(r"\s+\)", ")", b)
        while b.count(")") > b.count("("):            # a ")" whose "(" went with a removed link
            b = re.sub(r"^(.*?)\)", lambda m: m.group(1) if m.group(1).count("(") == 0 else m.group(0) + "\x00", b, count=1)
            if "\x00" in b:
                b = b.replace("\x00", "")
                break
        b = re.sub(r"\b(The Athletic|The Times|The Journal)(?=[a-z]{2,})", r"\1 ", b)
        para = clean_paragraph(b)
        if not para or re.fullmatch(r"[\W\d_]+", para):
            continue
        heading = len(para) < 90 and not re.search(r"[.!?:;”\"]$", para)
        if heading:
            para += "."
        out.append((para, heading))
    return drop_junk(out)


# ---- newsletter junk: sponsor blocks, photo credits, share buttons, footers ----

AD_LINE = re.compile(r"^(presented by|sponsored by|brought to you by|powered by|in partnership with)\b", re.I)
AD_BLOCK = re.compile(r"^(a message from|advertisement|sponsored( content)?|partner content|together with|"
                      r"from our (partners?|sponsors?)|a word from)\b", re.I)
CALL_TO_ACTION = re.compile(r"^(get the|get your|buy|shop|learn more|sign up|register|subscribe|download|contact us|"
                            r"discover|join|claim|order|book now|reserve|apply|request|find out|click|see how)\b|"
                            r"(learn more|sign up|get started|buy now|shop now|order now)[.!]?$", re.I)
CREDIT = re.compile(r"^(photo( illustration)?|illustration|images?|chart|graphic|data|sources?|credit|video|map|"
                    r"stock)s?:\s", re.I)
PHOTO_CREDIT = re.compile(r"(getty images|/ ?(ap|afp|reuters|epa|imagn|usa today sports)\b|\bap photo\b|"
                          r"^via [^.]{0,50}\b(instagram|x|twitter|tiktok|youtube|threads)\b|^photo by\b|"
                          r"^(courtesy|credit) of\b)", re.I)
NOISE = re.compile(r"(view (it |this )?(in (your )?|on )?(browser|online|web)|web version|"
                   r"\b[\d,]+ words, an? [\d.]+.minute read|^share (this|on)\b|^forward(ed)? (this|to a friend)|"
                   r"^go deeper\b|^read (more|the full|on)\b|^continue reading|"
                   r"plain text version of this|\b(launched|new) (a )?(weekly |daily )?\w* ?newsletter\b)", re.I)
FOOTER = re.compile(r"^(thanks for reading|thank you for reading|thanks to .{0,60} for (editing|copy)|"
                    r"we'?d (like|love) (your feedback|to hear from you)|tell your friends|"
                    r"if (you received|someone forwarded) this|you (are |were )?(received|receiving) this|"
                    r"you'?re receiving this|to stop receiving|unsubscribe|manage (your )?(email )?preferences|"
                    r"advertise with us|.{0,25}thanks our partners|follow .{0,30}\b(on|across)\b|connect with us|"
                    r"why stop here|please invite your friends|like this .{0,30}(style|format)|copyright|"
                    r"all rights reserved|need help\?|privacy policy|was this (email|newsletter) forwarded|"
                    r"love .{0,40}\? check out|check out our other newsletters|follow our writers|to opt out)", re.I)


LINK_LIST_INTRO = re.compile(r"\b(links?|bookmark|resources|more from|quick reads|useful)\b", re.I)


def drop_link_lists(paras):
    """A heading like "Useful F1 links to bookmark" followed only by more short
    headings ("2026 schedule", "Standings", ...) is a list of links. Drop the
    intro and the list, keeping the last two headings of the run, which are
    usually the next story's titles."""
    out, i, n = [], 0, len(paras)
    while i < n:
        p, h = paras[i]
        if h and len(p) < 60 and LINK_LIST_INTRO.search(p):
            j = i + 1
            while j < n and paras[j][1] and len(paras[j][0]) < 60:
                j += 1
            run = paras[i:j]
            if len(run) >= 3:
                out.extend(run[-2:] if j < n else [])
                i = j
                continue
        out.append((p, h))
        i += 1
    return out


def drop_repeated_labels(paras):
    """Short labels repeated 3+ times (graphic captions like "Sexual contact") aren't prose."""
    from collections import Counter
    counts = Counter(p.lower() for p, h in paras if h and len(p) < 45)
    return [(p, h) for p, h in paras if not (h and len(p) < 45 and counts[p.lower()] >= 3)]


CAPTION_TAIL = re.compile(r"(\b[A-Z][a-z]+ [A-Z][\w'’-]+ ?/ ?The New York Times|\b[A-Z][a-z]+ [A-Z][\w'’-]+ ?/ ?(?:The Athletic|Getty Images|USA Today Sports|Imagn Images|AP|AFP|Reuters|[A-Z]{2,5}I? via Getty Images)|\.\s*(U\.S\. )?Department of Justice|\b[A-Z][a-z]+ [A-Z][\w'’-]+ for The New York Times|"
                          r"/\s*Getty Images|\.\s*Getty Images)\.?$")


CREDIT_ONLY = re.compile(r"(the new york times|getty images|associated press|reuters|the athletic|"
                         r"(january|february|march|april|may|june|july|august|september|october|november|december)"
                         r" \d{1,2}, \d{4}|(mon|tues|wednes|thurs|fri|satur|sun)day,? \w+ \d{1,2},? \d{4})\.?", re.I)


GAME_PROMO = re.compile(r"[^.!?]*(?:\b(?:Connections|Wordle|Spelling Bee|Strands)\b|\b(?:[Cc]rossword|[Nn]ews quiz|"
                        r"week['’]s quiz|[Pp]uzzle of the day)\b)[^.!?]*[.!?]+(?:\s+[^.!?]{0,80}\b(?:easier|harder|"
                        r"hard|fun|good luck|try it|give it a (?:try|shot))\b[^.!?]*[.!?]+)?")


def drop_game_promos(p: str) -> str:
    """'Also: take this week's news quiz. And look for our DealBook themed Connections game tomorrow.'"""
    def repl(m):
        return "" if re.search(r"\b(games?|quiz|puzzles?|play|edition|solve|solvers?)\b", m.group(0), re.I) else m.group(0)
    return re.sub(r"\s{2,}", " ", GAME_PROMO.sub(repl, p)).strip()


# --- Substack newsletters ---------------------------------------------------
SUBSTACK_PITCH = re.compile(r"(view this post on the web|reader[- ]supported (?:publication|newsletter)|becom(e|ing) a (free or )?paid subscriber|"
                            r"subscribe for free to receive|upgrade (to paid|your subscription)|not already a paid subscriber|"
                            r"this post is (public|free) so feel free to share|consider(ing)? a paid subscription|"
                            r"^get \d+% off (for|a) |currently a (free|paid) subscriber to|for the full experience, upgrade|"
                            r"^(english )?(editor|translator|translation|translated by)\s*:)", re.I)
# "... in Jerusalem, December 21, 2026. (Yonatan Sindel/Flash90)" / "(JDVance/X)"
PAREN_CREDIT = re.compile(r"\([A-Z][\w.'’ -]{1,50}/ ?[A-Z][\w.'’ -]{0,40}\)\.?$")
# "Donald Trump during Operation Absolute Resolve, January 3, 2026. (White House)"
DATED_CAPTION = re.compile(r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, "
                           r"20\d\d\.? ?\([A-Z][^()]{1,60}\)\.?$")
DONATE = re.compile(r"^(donate (today|now|here)|click (here )?to donate|make a donation|support (the )?campaign)\b", re.I)
DONATE_LEGAL = re.compile(r"(501\(c\)\(3\)|donations? (is|are) tax[- ]deductible|fundraising campaign is)", re.I)


def drop_donation_appeal(paras):
    """A sponsored fundraising appeal: a run of short paragraphs ending in 'DONATE TODAY: ...'.
    Removes the donate line, the legal note, and the short paragraphs leading up to it. Stops at the
    last full-length paragraph of the article, a heading, or 40 paragraphs."""
    texts = [p for p, h in paras]
    at = next((i for i, p in enumerate(texts) if DONATE.search(p)), None)
    if at is None or not any(DONATE_LEGAL.search(p) for p in texts[at:at + 3]):
        return paras
    start = at
    while start > 0 and at - start < 40 and len(texts[start - 1]) < 330 and not paras[start - 1][1]:
        start -= 1
    end = at + 1
    while end < len(texts) and DONATE_LEGAL.search(texts[end]):
        end += 1
    if start == 0:                 # never throw away a whole article
        start = at
    return paras[:start] + paras[end:]


SIGN_OFF = re.compile(r"^(thank you|thanks),? (as (ever|always)|(so much )?for (reading|subscribing|your (continu(ing|ed) )?support))\b|"
                      r"^(we|i)['’](ll|m) be back\b|help (us )?spread the word|please feel free to e-?mail (me|us)\b|"
                      r"^(until (then|next time|tomorrow|next week)|see you (tomorrow|next week|soon|on (mon|tues|wednes|thurs|fri|satur|sun)day))\b", re.I)


def drop_sign_off(paras):
    """Closing pleasantries: 'Thank you, as ever ... help spread the word' / 'We'll be back Thursday ...'."""
    end = len(paras)
    while end > max(3, len(paras) - 5) and len(paras[end - 1][0]) < 500 and SIGN_OFF.search(paras[end - 1][0]):
        end -= 1
    return paras[:end]


def drop_junk(paras):
    paras = [(p, h) for p, h in paras if not (len(p) < 400 and SUBSTACK_PITCH.search(p))]
    paras = [(p, h) for p, h in paras if not (len(p) < 300 and (
        PAREN_CREDIT.search(p.rstrip(".") if h else p) or DATED_CAPTION.search(p)))]
    # the preview line and the first line of a forwarded newsletter are often the same sentence
    paras = [x for i, x in enumerate(paras) if not (i and len(x[0]) > 80 and x[0] == paras[i - 1][0])]
    paras = drop_donation_appeal(paras)
    paras = drop_repeated_labels(paras)
    paras = [(drop_game_promos(p), h) for p, h in paras]
    paras = [(p, h) for p, h in paras if p and not re.fullmatch(r"(also|and|plus)[:,.]?", p, re.I)]
    paras = [(p, h) for p, h in paras if not CREDIT_ONLY.fullmatch(p.strip())]
    # Axios chart footnotes: "Data: FactSet; Chart: Matt Phillips/Axios; Note: ..."
    paras = [(p, h) for p, h in paras if not re.match(r"(data|sources?|note|chart|map|graphic)s?:.{0,400}"
                                                       r"(chart|map|graphic|visuals?):", p, re.I)]
    paras = [(p, h) for p, h in paras if not (len(p) < 250 and CAPTION_TAIL.search(p))]
    paras = drop_link_lists([(p, h) for p, h in paras if not (len(p) < 90 and PHOTO_CREDIT.search(p))])
    out, skip = [], 0
    n = len(paras)
    for i, (p, h) in enumerate(paras):
        if skip:
            skip -= 1
            if (CALL_TO_ACTION.search(p) and len(p) < 120) or i + 1 < n and re.match(r"^\d+\.\s", paras[i + 1][0]):
                skip = 0           # the sponsor block ends with its "buy now" / before the next numbered story
            continue
        if i > n * 0.55 and FOOTER.search(p):
            break                  # everything after this is the email footer
        if AD_BLOCK.search(p) and len(p) < 80:
            skip = 6               # drop the sponsor block that follows (at most 6 paragraphs)
            continue
        if AD_LINE.search(p) and len(p) < 80:
            continue
        if (CREDIT.search(p) and len(p) < 250) or (NOISE.search(p) and len(p) < 200):
            continue
        out.append((p, h))
    return drop_partner_pitch(drop_sign_off(out))


def tidy_title(subject: str) -> str:
    t = "".join(ch for ch in (subject or "") if unicodedata.category(ch) not in ("So", "Sk", "Cs", "Co")
                and not 0xfe00 <= ord(ch) <= 0xfe0f and ch != "\u200d")
    t = re.sub(r"^\s*((fwd?|fw|re)\s*:\s*)+", "", t, flags=re.I).strip()
    return t


# --------------------------------------------------------------------------
# 2. Reading it aloud
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Pronunciation: the voice guesses at all-caps abbreviations it can sound out
# ("NCAA" -> "nicka", "SEC" -> "sek"), so those are spelled letter by letter,
# and AP-style state abbreviations ("State College, Pa.") are read in full.
# --------------------------------------------------------------------------

STATES_AP = {"Ala": "Alabama", "Ariz": "Arizona", "Ark": "Arkansas", "Calif": "California", "Colo": "Colorado",
             "Conn": "Connecticut", "Del": "Delaware", "Fla": "Florida", "Ga": "Georgia", "Ill": "Illinois",
             "Ind": "Indiana", "Kan": "Kansas", "Kans": "Kansas", "Ky": "Kentucky", "La": "Louisiana",
             "Md": "Maryland", "Mass": "Massachusetts", "Mich": "Michigan", "Minn": "Minnesota",
             "Miss": "Mississippi", "Mo": "Missouri", "Mont": "Montana", "Neb": "Nebraska", "Nev": "Nevada",
             "N.H": "New Hampshire", "N.J": "New Jersey", "N.M": "New Mexico", "N.Y": "New York",
             "N.C": "North Carolina", "N.D": "North Dakota", "Okla": "Oklahoma", "Ore": "Oregon",
             "Pa": "Pennsylvania", "R.I": "Rhode Island", "S.C": "South Carolina", "S.D": "South Dakota",
             "Tenn": "Tennessee", "Vt": "Vermont", "Va": "Virginia", "Wash": "Washington",
             "W.Va": "West Virginia", "Wis": "Wisconsin", "Wyo": "Wyoming", "Ont": "Ontario", "Que": "Quebec",
             "Alta": "Alberta", "Sask": "Saskatchewan", "Man": "Manitoba"}
STATES_POSTAL = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
                 "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
                 "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
                 "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
                 "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
                 "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
                 "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
                 "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
                 "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
                 "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming"}
# abbreviations that are said as words, which the voice already gets right
SAID_AS_WORDS = set("""NASA NATO OPEC SPAC SPACS FIFA UNICEF NAFTA LIBOR SOFR COVID AIDS SWAT FOMO YOLO GIF JPEG
    NIMBY LASIK RAM ROM PIN CAPEX OPEX EBITDA ESOP ASAP NASCAR NAACP AWOL SARS ZIP ISIS IKEA LEGO SIM TED WASP
    UEFA CONCACAF MAGA DOGE JAMA FINRA FAANG SAFE GASP WHOA AARP FIDE FEMA NASDAQ HORSE LIV HUD MATCH""".split())
# ordinary words sometimes written in capitals for emphasis
CAPS_WORDS = set("""A I AM AN AND ANY ARE AS AT BE BIG BUT BY CAN DID DO GO HAS HAD HE HER HIM HIS HOW IF IN IS IT
    ITS ME MY NO NOT NOW OF OFF OH OK ON ONE OR OUR OUT SO THE THEY THIS TO TOO TWO UP WAS WE WHAT WHY WIN
    WON YES YOU ALL HOT NEW TOP WOW YET JUST ONLY EVER ALSO VERY MUST MORE MOST LESS BEST LAST NEXT HERE FREE
    LIVE NEWS SALE STOP WILL HAVE WERE WITH FROM INTO OVER LIKE LOVE GOOD BAD DONE EVEN EACH BEEN THAT THEN
    THAN SAID SAYS SEE YOUR NEVER REAL GOAL GOALS LOL OMG""".split())
LETTERS = {"A": "eɪ", "B": "biː", "C": "siː", "D": "diː", "E": "iː", "F": "ɛf", "G": "dʒiː", "H": "eɪtʃ",
           "I": "aɪ", "J": "dʒeɪ", "K": "keɪ", "L": "ɛl", "M": "ɛm", "N": "ɛn", "O": "oʊ", "P": "piː",
           "Q": "kjuː", "R": "ɑːɹ", "S": "ɛs", "T": "tiː", "U": "juː", "V": "viː", "W": "dʌbəljuː",
           "X": "ɛks", "Y": "waɪ", "Z": "ziː"}
CAPS_TOKEN = re.compile(r"(?<![\w&.'’-])([A-Z]{2,5})(s|['’]s)?(?![\w&'’-]|\.[A-Za-z])")


def expand_places(p: str) -> str:
    """'State College, Pa., fans' -> 'State College, Pennsylvania, fans'; 'Erie, PA' likewise."""
    def ap(m):
        full = STATES_AP[m.group(1)]
        return full + ("" if re.match(r"\s*([,;:)]|$)|\s+[a-z]", m.group(2)) else ".") + m.group(2)
    keys = "|".join(sorted((re.escape(k) for k in STATES_AP), key=len, reverse=True))
    p = re.sub(rf"(?<=[A-Za-z], )({keys})\.(\s*[,;:)]|\s+\S|$)", ap, p)
    safe = "|".join(c for c in STATES_POSTAL if c not in ("OK", "IN", "OR", "ME", "HI", "OH", "ID", "AL", "DE", "MA"))
    p = re.sub(rf"(\b[A-Z][a-z]+, )({safe})(?![\w.])", lambda m: m.group(1) + STATES_POSTAL[m.group(2)], p)
    p = re.sub(rf"(\b[A-Z][a-z]+, )({'|'.join(STATES_POSTAL)})(?= \d{{5}}\b)",
               lambda m: m.group(1) + STATES_POSTAL[m.group(2)], p)
    return p


# Words spelled the same but said differently, picked by the words around them.
# The voice already handles many (record, project, estimate, object, live, lead, has read).
DETERMINER = r"(?:a|an|the|my|his|her|your|their|our|its|whose|this|that|every|each|one['’]s|[A-Z][a-z]+['’]s)"
RESUME_ADJ = r"(?:\s+(?:strong|impressive|long|short|thin|glowing|stellar|padded|updated|new|old|polished|perfect|" \
             r"best|entire|full|whole|professional|one-page|two-page|impeccable|sparkling|thick|lengthy|brief))?"
CLOSE_SUBJECT = r"(?:stocks|shares|markets?|indexes|indices|index|futures|bonds|treasuries|prices|deals?|transaction|" \
                r"acquisition|merger|takeover|sale|offering|round|window|offer|exchange|shops|stores|plants?|banks)"
USE_SUBJECT = r"(?:people|companies|firms|banks|investors|customers|clients|users|consumers|we|they|you|I|teams|drivers|" \
              r"managers|traders|funds|households|students|doctors|patients|businesses|countries|governments|lenders|" \
              r"borrowers|states|cities|employers|workers|engineers|researchers|analysts|developers|automakers|retailers)"
PRONOUNCE = [
    # résumé (the document) vs resume (start again)
    (re.compile(rf"\b({DETERMINER}{RESUME_ADJ}\s+)resume(s?)\b", re.I), lambda m: m.group(1) + "résumé" + m.group(2)),
    (re.compile(r"\b((?:send|sending|sent|submit|submitted|review|reviewed|reviewing|screen|screening|polish|update|"
                r"updated|attach|upload|pad|padded|scan|scanning)\s+)resume(s?)\b", re.I),
     lambda m: m.group(1) + "résumé" + m.group(2)),
    # "stocks close higher", "the deal should close in March", "at the close" -> cloze
    (re.compile(rf"\b({CLOSE_SUBJECT}(?:\s+(?:are|is|was|were)\s+(?:expected|set|scheduled|likely|due)\s+to|"
                rf"\s+(?:will|would|should|could|may|might|must|can|to|did|didn['’]t|won['’]t))?\s+)close\b(?!\s+to\b)", re.I),
     lambda m: m.group(1) + "cloze"),
    (re.compile(r"\b((?:at|before|after|near|by|into|until|till|toward|towards|since|from)\s+the\s+)close\b(?!\s+to\b)", re.I),
     lambda m: m.group(1) + "cloze"),
    (re.compile(r"\b(the\s+(?:market|trading|session|day|year|quarter|week|month)['’]?s?\s+)close\b", re.I),
     lambda m: m.group(1) + "cloze"),
    # "companies use AI" -> verb (yooz); "the use of" stays a noun
    (re.compile(rf"\b({USE_SUBJECT}\s+(?:still\s+|now\s+|also\s+|already\s+|often\s+|mostly\s+)?)use\b", re.I),
     lambda m: m.group(1) + "yooz"),
]


ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen " \
       "seventeen eighteen nineteen".split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def two_digits(n: int) -> str:
    if n < 20:
        return ONES[n]
    return TENS[n // 10] + ("" if n % 10 == 0 else "-" + ONES[n % 10])


def year_words(y: int) -> str:
    """2019 -> twenty nineteen, 2005 -> two thousand five, 1987 -> nineteen eighty-seven, 1905 -> nineteen oh five."""
    hi, lo = divmod(y, 100)
    if 2000 <= y <= 2009:
        return "two thousand" + ("" if lo == 0 else " " + ONES[lo])
    if lo == 0:
        return two_digits(hi) + " hundred"
    if lo < 10:
        return two_digits(hi) + " oh " + ONES[lo]
    return two_digits(hi) + " " + two_digits(lo)


def decade_words(y: int) -> str:
    """1990 -> nineteen nineties, 2020 -> twenty twenties, 2000 -> two thousands, 1900 -> nineteen hundreds."""
    hi, lo = divmod(y, 100)
    if y == 2000:
        return "two thousands"
    if lo == 0:
        return two_digits(hi) + " hundreds"
    t = two_digits(lo)
    return two_digits(hi) + " " + (t[:-1] + "ies" if t.endswith("y") else t + "s")


NOT_A_YEAR_AFTER = (r"(?:employees|people|workers|jobs|shares|units|homes|houses|cars|vehicles|miles|feet|foot|meters|"
                    r"metres|yards|points|calories|pounds|lbs|tons|tonnes|barrels|acres|stores|locations|members|customers|"
                    r"patients|users|students|games|votes|words|pages|rooms|beds|seats|troops|cases|deaths|hours|"
                    r"rpm|hp|mg|kg|km|mph|m|ft|bps|basis|square|sq|per|times|x\b|%)")
YEAR = re.compile(r"(?<![\d$€£¥.,#/-])(?<!No\. )(1[1-9]\d\d|20\d\d)(?:\s*[–-]\s*(\d\d)(?!\d))?(?![\d,.%]\d|\d|%)"
                  rf"(?!\s+{NOT_A_YEAR_AFTER})")


def say_years(p: str) -> str:
    """Years as people say them: 'in 2019' -> 'in twenty nineteen', 'the 1990s' -> 'the nineteen nineties'."""
    months = {"Jan": "January", "Feb": "February", "Mar": "March", "Apr": "April", "Aug": "August", "Sept": "September",
              "Sep": "September", "Oct": "October", "Nov": "November", "Dec": "December"}
    p = re.sub(r"\b(Jan|Feb|Mar|Apr|Aug|Sept|Sep|Oct|Nov|Dec)\.?(?=\s+\d)", lambda m: months[m.group(1)], p)
    p = re.sub(r"\bFY\s?(\d{2}(?:\d{2})?)\b", lambda m: "fiscal " + (m.group(1) if len(m.group(1)) == 4
               else "20" + m.group(1)), p)
    p = re.sub(r"(?<![\d$])(1[1-9]\d0|20\d0)(['’]?s)\b", lambda m: decade_words(int(m.group(1))), p)
    p = re.sub(r"(?<![\w\d])['’](\d0)s\b", lambda m: decade_words(1900 + int(m.group(1)))
               .replace("nineteen ", ""), p)
    def year(m):
        y = int(m.group(1))
        words = year_words(y)
        before = m.string[max(0, m.start() - 12):m.start()]
        if re.search(r"\b(section|route|room|rule|chapter|article|form|title|flight|model|suite|highway|interstate|"
                     r"exhibit|item|no\.|number|pin|code|unit|apt\.?|box)\s*$", before, re.I):
            return m.group(0)
        if m.group(2):                                   # season / fiscal span "2025-26", "2008-09"
            n = int(m.group(2))
            words += " to " + ("oh " + ONES[n] if n < 10 else two_digits(n))
        return words
    p = re.sub(r"(?<![\d$])((?:1[1-9]|20)\d\d)\s*[–-]\s*((?:1[1-9]|20)\d\d)(?!\d)", r"\1 to \2", p)   # 1999–2000
    p = YEAR.sub(year, p)
    # "December 18" -> "December eighteenth"
    return re.sub(r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
                  r"Jan\.|Feb\.|Aug\.|Sept?\.|Oct\.|Nov\.|Dec\.)\s+(\d{1,2})(?:st|nd|rd|th)?\b(?![\d,.]\d|:)",
                  lambda m: m.group(1) + " " + ordinal_words(int(m.group(2))) if 1 <= int(m.group(2)) <= 31 else m.group(0), p)


ORDINAL = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth",
           "twelve": "twelfth"}


def ordinal_words(n: int) -> str:
    w = two_digits(n)
    head, _, last = w.rpartition("-")
    last = ORDINAL.get(last, last[:-1] + "ieth" if last.endswith("y") else last + "th")
    return (head + "-" if head else "") + last


# "Lt. Gen. Patrick Frank" -> "Lieutenant General Patrick Frank"
TITLES = {"Lt": "Lieutenant", "Maj": "Major", "Brig": "Brigadier", "Gen": "General", "Gens": "Generals", "Col": "Colonel",
          "Adm": "Admiral", "Capt": "Captain", "Cmdr": "Commander", "Sgt": "Sergeant", "Cpl": "Corporal",
          "Pfc": "Private First Class", "Pvt": "Private", "Spc": "Specialist", "Sen": "Senator", "Sens": "Senators",
          "Rep": "Representative", "Reps": "Representatives", "Gov": "Governor", "Govs": "Governors", "Prof": "Professor",
          "Rev": "Reverend"}
TITLE_TOKEN = re.compile(r"\b(" + "|".join(sorted(TITLES, key=len, reverse=True)) + r")\.(?=\s+[A-Z“])")
AIRCRAFT = re.compile(r"\b(KC|EC|AC|MC|HC|RC|MQ|RQ|UH|AH|CH|MH|EA|[ABCEFPUV])-(\d{1,3})([A-Z]?)(s?)\b")


def expand_titles(p: str) -> str:
    """Ranks and titles in full, and aircraft the way they're said (KC-135 -> 'KC one thirty-five')."""
    def plane(m):
        n = int(m.group(2))
        if n >= 100 and n % 100 == 0:
            return m.group(0)
        words = two_digits(n) if n < 100 else two_digits(n // 100) + " " + (
            two_digits(n % 100) if n % 100 > 9 else "oh " + two_digits(n % 100))
        tail = f" {m.group(3)}" if m.group(3) else ""
        if m.group(4):
            tail = f" {m.group(3)}'s" if m.group(3) else ""
            if not m.group(3):
                words = words[:-1] + "ies" if words.endswith("y") else words + ("es" if words[-1] in "x" else "s")
        return f"{m.group(1)}{'-' if m.group(1) == 'A' else ' '}{words}{tail}"
    p = TITLE_TOKEN.sub(lambda m: TITLES[m.group(1)], p)
    # "St. Helena": the period would be read as a stop
    p = re.sub(r"\bSt\.(?=\s(?:Helena|Louis|Paul|Petersburg|Augustine|Andrews|John|Lucia|Kitts|Barts|George|Patrick|Thomas|"
               r"Moritz|Tropez|Regis|Joseph|Francis|Mary|Vincent|Jude|Martin|Croix|Lawrence|Simons|James|Peter)\b)", "Saint", p)
    p = re.sub(r"\bNo\.\s+(?=\d)", "Number ", p)
    # "5Ks" -> "5 K's", "10-Qs" -> "10 Q's", "401(k)s" -> "four oh one K's"
    p = re.sub(r"\b(401|403|457) ?\(?([kKbB])\)?(['’]?s)?(?!\w)", lambda m: " ".join(
        {"0": "oh"}.get(c) or two_digits(int(c)) for c in m.group(1)) + " " + m.group(2).upper() + ("'s" if m.group(3) else ""), p)
    p = re.sub(r"\b(\d{1,3})-?([A-Z]|k)['’]?s\b", lambda m: f"{m.group(1)} {m.group(2).upper()}'s", p)
    # "in his 60s" -> "sixties", "747s" -> "seven forty-sevens", "76ers" -> "seventy-sixers"
    def plural(w):
        return w[:-1] + "ies" if w.endswith("y") else w + ("es" if w.endswith("x") else "s")
    p = re.sub(r"(?<![\w$£€.,:'’])(?<![\dA-Z]-)(\d)?([1-9]\d)s\b", lambda m: (two_digits(int(m.group(1))) + " " if m.group(1) else "")
               + plural(two_digits(int(m.group(2)))), p)
    p = re.sub(r"\b([2-9]\d)ers\b", lambda m: re.sub(r"e$", "", two_digits(int(m.group(1)))) + "ers", p)
    # a middle initial's period would be read as a stop: "John B. Hinson" -> "John B Hinson"
    p = re.sub(r"\b(?!(?:Plan|Class|Series|Hepatitis|Vitamin|Grade|Group|Part|Generation|Section|Exhibit|Article|Team|On|In|To)\b)"
               r"([A-Z][a-z]+ )([A-HJ-Z])\.(?=\s+[A-Z][a-z])",
               lambda m: m.group(0) if SENTENCE_START.match(m.string, m.end()) else m.group(1) + m.group(2), p)
    return AIRCRAFT.sub(plane, p)


# "$78 a barrel" -> "78 dollars a barrel"; "a $78 ticket" -> "a 78 dollar ticket"; "$4.50" -> "4 dollars and 50 cents"
CURRENCY = {"$": ("dollar", "dollars"), "US$": ("U.S. dollar", "U.S. dollars"), "A$": ("Australian dollar", "Australian dollars"),
            "C$": ("Canadian dollar", "Canadian dollars"), "HK$": ("Hong Kong dollar", "Hong Kong dollars"),
            "NZ$": ("New Zealand dollar", "New Zealand dollars"), "S$": ("Singapore dollar", "Singapore dollars"),
            "£": ("pound", "pounds"), "€": ("euro", "euros"), "¥": ("yen", "yen")}
SCALE = {"k": "thousand", "m": "million", "mm": "million", "mn": "million", "mln": "million", "b": "billion", "bn": "billion",
         "bln": "billion", "t": "trillion", "tn": "trillion", "trn": "trillion"}
SCALE_WORD = r"(?:hundred|thousand|million|billion|trillion|quadrillion)"
MONEY = re.compile(r"(?<![\w$])(US\$|HK\$|NZ\$|A\$|C\$|S\$|[$£€¥]) ?(\d[\d,]*(?:\.\d+)?|\.\d+)"
                   r"(?:([ -]" + SCALE_WORD + r"(?: " + SCALE_WORD + r")?)\b|(MM|mm|[Bb]ln|[Mm]ln|[Bb]n|[Mm]n|[Tt]r?n|[KkMmBbTt])\b)?"
                   r"(?![\d%]|s\b)(?: (?:US )?dollars?\b)?", re.I)
MONEY_RANGE = re.compile(r"([$£€¥]) ?(\d[\d,]*(?:\.\d+)?)( to | and | or |-)(?:\1 ?)?(\d[\d,]*(?:\.\d+)?)"
                         r"(?= " + SCALE_WORD + r"\b|(?:bn|mn|[KkMmBbTt])\b)")
MONEY_DET = re.compile(r"(?:\b(a|an)|\b(?:the|this|that|his|her|its|their|our|my|your|another|every|one|whose)|['’]s|s['’])\s+"
                       r"(?:(?:roughly|about|nearly|almost|approximately|estimated|reported|whopping|staggering|proposed|initial|new)\s+)?[“\"]?$", re.I)
# words that can't be the thing a price describes: after these it's "dollars"
MONEY_STOP = set("""a an the and or but nor of in on at to for with by as is it its from that this these those his her their our
    my your we he she they you i who which what when while where was were has have had be been being are am not than then into
    onto about after before if so because since until till over under up down off out per each every more less apiece annually
    yearly monthly weekly daily last next today yesterday tomorrow tonight now ago later earlier already also just only even
    still again too both all any some worth combined total altogether extra here there through during within without between
    across against around among toward towards versus vs plus minus would will could should can may might must did do does
    monday tuesday wednesday thursday friday saturday sunday january february march april june july august september october
    november december if whether though although however including according instead rather either neither no yet almost
    nearly back away left short high higher low lower available via amid despite like unless upon above below""".split())
# things commonly priced this way without "a" or "the" in front ("$7,000 bribes", "$20 million events")
MONEY_NOUN = set("""fine loan deal bribe payout wager bet valuation investment acquisition merger takeover fund bill package contract
    project program prize purse grant lawsuit settlement judgment penalty tax market industry business company loss profit gain
    debt deficit surplus budget order offer offering check note coin stablecoin ticket subscription fee bonus salary mortgage
    home house mansion event plan buyback stake round trade position portfolio bond premium price toll gift card question
    fraud scheme bailout charge writedown impairment dividend commitment facility credit portfolio donation endowment estate
    fortune empire gap hole shortfall tournament biotech startup unicorn giant operating campaign tariff rebate coupon
    tuna meal dinner bottle watch car truck jet plane yacht painting jackpot pot pledge initiative expansion factory plant
    set-aside championship challenger rent range mark level threshold barrier limit cap minimum maximum""".split())


def say_money(p: str) -> str:
    if not re.search(r"[$£€¥] ?[.\d]", p):
        return p
    # "$4 to $5 billion", "$4 to 5 billion": the unit is said once, at the end
    p = MONEY_RANGE.sub(lambda m: m.group(2) + m.group(3).replace("-", " to ") + m.group(1) + m.group(4)
                        if m.group(3) != " and " or re.search(r"\bbetween\s+$", m.string[:m.start()], re.I) else m.group(0), p)

    def repl(m):
        one, many = CURRENCY[m.group(1).upper()]
        number = m.group(2).rstrip(",")
        comma = "," if m.group(2).endswith(",") else ""
        scale = (m.group(3) or "").strip(" -") or SCALE.get((m.group(4) or "").lower(), "")
        whole, _, cents = number.partition(".")
        digits = whole.replace(",", "")
        if len(digits) > 3:                       # "$1950" is an amount, not a year
            whole = f"{int(digits):,}"
        before, after = p[:m.start()], p[m.end():]
        det = MONEY_DET.search(before)
        nxt = re.match(r"([-–])?\s?[“\"]?([A-Za-z][\w'’-]*)", after) if not comma else None
        word = nxt.group(2).lower() if nxt else ""
        single = word[:-1] if word.endswith("s") and not word.endswith("ss") else word
        if nxt and nxt.group(1):                          # "$78-a-barrel oil", "$10-per-month plan"
            describes = True
        elif not word or word in MONEY_STOP or word.endswith("ly"):
            describes = False
        elif det and det.group(1):                        # "a $20 million fine"
            describes = True
        elif det:                                         # "the $20 million fine", but "the $100 wagered on it"
            describes = word in MONEY_NOUN or word in ("planned", "proposed", "existing", "pending") or \
                not re.search(r"(?:ed|ing|spent|made|paid|lost|won|owed|raised)$", word)
        else:
            describes = word in MONEY_NOUN or single in MONEY_NOUN
        unit = one if describes else many
        if scale:
            said = f"{whole}{'.' + cents if cents else ''} {scale} {unit}"
        elif len(cents) == 2 and many != "yen":
            small = "pence" if many == "pounds" else "cent" if describes or int(cents) == 1 else "cents"
            if int(cents) == 0:
                said = f"{whole} {one if whole == '1' else unit}"
            elif not digits or int(digits) == 0:
                said = f"{int(cents)} {small}"
            else:
                said = f"{whole} {one if whole == '1' else unit} {'' if describes else 'and '}{int(cents)} {small}"
        else:
            said = f"{(whole or '0') + '.' + cents if cents else whole} {one if number == '1' else unit}"
        return said + comma
    p = MONEY.sub(repl, p)
    # "78 dollar-a-barrel" -> "78 dollar a barrel"
    p = re.sub(r"\b(dollar|pound|euro|yen|cent)[-–](?:(an?|per)[-–])?(?=[A-Za-z])",
               lambda m: m.group(1) + " " + (m.group(2) + " " if m.group(2) else ""), p)
    return re.sub(r"\b(dollars?|pounds?|euros?|cents)\+", r"\1 plus", p)


OVER = {"y": "year", "q": "quarter", "m": "month", "w": "week"}


def say_shorthand(p: str) -> str:
    """Finance and chart shorthand: ~4x, P/E, y/y, 40%-80%, vs, GW."""
    p = re.sub(r"\s?\(!+\)", "", p)
    p = re.sub(r"~\s?(?=[\d$£€.])", "about ", p)
    p = re.sub(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)x\s?[-–]\s?(?=\d)", r"\1 to ", p)            # 2x-3x -> 2 to 3 times
    p = re.sub(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)x(?![\w])", lambda m: m.group(1) + (" time" if m.group(1) == "1" else " times"), p)
    p = re.sub(r"(\d%)\s?[-–]\s?(?=\d)", r"\1 to ", p)
    p = re.sub(r"\b([yqmw])/\1\b", lambda m: f"{OVER[m.group(1)]} over {OVER[m.group(1)]}", p)
    p = re.sub(r"\b([YQMW])o\1\b", lambda m: f"{OVER[m.group(1).lower()]} over {OVER[m.group(1).lower()]}", p)
    p = re.sub(r"\bYTD\b", "year to date", p)
    p = re.sub(r"\bP/E(s?)\b", lambda m: "P E's" if m.group(1) else "P E", p)
    p = re.sub(r"\bvs\b\.?", "versus", p)
    p = re.sub(r"(?<=\d )([GMT])W\b", lambda m: {"G": "giga", "M": "mega", "T": "tera"}[m.group(1)] + "watts", p)
    p = re.sub(r"\bGW\b", "gigawatts", p)
    p = re.sub(r"\b([12])/3 of\b", lambda m: ("one third" if m.group(1) == "1" else "two thirds") + " of", p)
    p = re.sub(r"\b3/4 of\b", "three quarters of", p)
    p = re.sub(r"\band/or\b", "and or", p)
    p = re.sub(r"\b(24/7|50/50)\b", lambda m: m.group(1).replace("/", " "), p)
    return re.sub(r"(?<![\w/.])([A-Za-z]?[a-z]{2,})/([a-z]{3,})(?![\w/.])", r"\1 \2", p)          # stable/rising


def fix_pronunciation(p: str) -> str:
    p = expand_titles(say_money(say_shorthand(p)))
    p = say_years(p)
    for pattern, repl in PRONOUNCE:
        p = pattern.sub(repl, p)
    return p


def speakable(p: str) -> str:
    """Text tweaks before narration: state names, capitals that are ordinary words, words said two ways."""
    p = fix_pronunciation(expand_places(p))
    if not re.search(r"[a-z]", p):
        return p
    # an all-caps opening ("THE NEW YORK DEALMAKER Todd ...", "STATE COLLEGE, Pa. ...") -> Title Case
    lead = re.match(r"(?:[A-Z][A-Z'’.&-]*[ ,]+){2,}", p)
    if lead:
        p = re.sub(r"[A-Z][A-Z'’-]{2,}", lambda m: m.group(0) if m.group(0) in SAID_AS_WORDS
                   else m.group(0).capitalize(), lead.group(0)) + p[lead.end():]
    # emphasis capitals ("I did NOT say") -> lower case, so they aren't spelled out
    return re.sub(r"\b[A-Z]{2,5}\b", lambda m: m.group(0).lower()
                  if m.group(0) in CAPS_WORDS and m.group(0) not in ("I", "OK") else m.group(0), p)


def letters_to_spell(p: str):
    """All-caps abbreviations in ordinary text that the voice would try to say as a word."""
    if not re.search(r"[a-z]", p):          # an all-caps heading: leave it alone
        return []
    lead = re.match(r"(?:[A-Z][A-Z'’.&-]*[ ,]+){2,}", p)   # all-caps opening ("STATE COLLEGE, Pa. ...")
    skip_to = lead.end() if lead else 0
    found = []
    for m in CAPS_TOKEN.finditer(p):
        word = m.group(1)
        if m.start() < skip_to or word in SAID_AS_WORDS or word in CAPS_WORDS or re.fullmatch(r"[IVX]+", word):
            continue
        found.append(m)
    return found


# Names the voice gets wrong, in its own phonetic alphabet. Matched exactly as capitalized here.
NAMES = {
    # Israel and the Middle East
    "Hamas": "həmˈɑːs", "Ben Gvir": "bˈɛn ɡvˈɪɹ", "Ben-Gvir": "bˈɛn ɡvˈɪɹ", "Itamar": "ˈiːtəmˌɑːɹ",
    "Eisenkot": "ˈaɪzənkˌoʊt", "Gadi": "ɡˈɑːdi", "Bibi": "bˈiːbi", "Knesset": "kənˈɛsɛt", "Likud": "lɪkˈuːd",
    "Hezbollah": "hˌɛzbəlˈɑː", "Hizballah": "hˌɛzbəlˈɑː", "Houthi": "hˈuːθi", "Houthis": "hˈuːθiz",
    "Smotrich": "smˈoʊtɹɪtʃ", "Bezalel": "bˈɛtsəlˌɛl", "Lapid": "lɑːpˈiːd", "Yair": "jɑːˈɪɹ", "Golan": "ɡoʊlˈɑːn",
    "Yoav Gallant": "jˈoʊɑːv ɡəlˈɑːnt", "Haredi": "hɑːɹˈeɪdi", "Haredim": "hɑːɹeɪdˈiːm", "Haaretz": "hɑːˈɑːɹɛts",
    "Ayalon": "ˌɑːjɑːlˈoʊn", "Haifa": "hˈaɪfə", "Negev": "nˈɛɡɛv", "Shas": "ʃˈɑːs", "Tibi": "tˈiːbi",
    "Mansour": "mænsˈʊɹ", "Abbas": "əbˈɑːs", "Khamenei": "hˌɑːmənˈeɪ", "Rafah": "ɹˈɑːfə",
    "Khan Younis": "kˈɑːn jˈuːnɪs", "Ramallah": "ɹəmˈɑːlə", "Sinwar": "sɪnwˈɑːɹ", "Kiryat": "kˈɪɹjɑːt",
    "Yitzhak": "jˈɪtsɑːk", "Rabin": "ɹɑːbˈiːn", "Amit Segal": "ɑːmˈiːt sˈɛɡəl", "Nadav": "nɑːdˈɑːv", "Eyal": "ɛjˈɑːl",
    "Barak": "bəɹˈɑːk", "Ravid": "ɹɑːvˈiːd", "Zini": "zˈiːni", "Katif": "kɑːtˈiːf", "Basij": "bɑːsˈiːdʒ",
    "Ariel Sharon": "ˈɑːɹiəl ʃəɹˈoʊn", "Shabbat": "ʃəbˈɑːt", "Iran": "ɪɹˈɑːn", "Iranian": "ɪɹˈɑːniən",
    "Iranians": "ɪɹˈɑːniənz", "Hormuz": "hɔːɹmˈuːz", "Qatar": "kətˈɑːɹ", "Kulanu": "kuːlˈɑːnuː",
    "Tel Aviv": "tˈɛl əvˈiːv", "Aviv": "əvˈiːv", "Ayatollah": "ˌaɪətˈoʊlə", "ayatollah": "ˌaɪətˈoʊlə",
    "Mahmoud": "mɑːmˈuːd", "Ahmadinejad": "ˌɑːmədˈiːnədʒˌɑːd", "Riyadh": "ɹiːˈɑːd", "Manama": "mənˈɑːmə",
    "Herzliya": "hˌɛɹtsəlˈiːə", "Caesarea": "sˌiːzəɹˈiːə", "Chaim": "hˈaɪɪm", "Chabad": "həbˈɑːd", "Nir": "nˈɪɹ",
    "Kfir": "kfˈɪɹ", "Araghchi": "ɑːɹˈɑːktʃi", "Natanz": "nɑːtˈɑːnz", "Isfahan": "ˌɪsfəhˈɑːn",
    # the military
    "Pentagon": "pˈɛntəɡˌɑːn", "pentagon": "pˈɛntəɡˌɑːn", "Kaine": "kˈeɪn", "Hegseth": "hˈɛɡsɛθ", "ATACMS": "ətˈækəmz",
    "HIMARS": "hˈaɪmɑːɹz", "Landstuhl": "lˈændʃtuːl", "Al Udeid": "ˌæl uːdˈeɪd", "Octagon": "ˈɑːktəɡˌɑːn",
    "octagon": "ˈɑːktəɡˌɑːn", "hexagon": "hˈɛksəɡˌɑːn",
    "SaaS": "sˈæs", "Cembalest": "sˈɛmbəlˌɛst", "Kaliningrad": "kəlˈiːnɪnɡɹˌæd", "Rassemblement": "ɹɑːsˌɑːmbləmˈɑːn", "MATCH": "mˈætʃ",
    "FOMC": "ˈɛf ˌoʊ ˌɛm sˈiː", "ASML": "ˈeɪ ˌɛs ˌɛm ˈɛl", "CSIS": "sˈiː ˌɛs ˌaɪ ˈɛs", "GOP": "dʒˈiː ˌoʊ pˈiː",
    # California
    "Napa": "nˈæpə", "Palo": "pˈæloʊ", "Ojai": "ˈoʊhaɪ", "Cupertino": "kˌuːpɚtˈiːnoʊ", "Tiburon": "tˈɪbəɹˌɑːn",
    "Robles": "ɹˈoʊbəlz", "Tulare": "tuːlˈɛɹi", "Carmel Valley": "kɑːɹmˈɛl vˈæli",
    # the Supreme Court
    "Kagan": "kˈeɪɡən", "Elena Kagan": "ᵻlˈeɪnə kˈeɪɡən", "Sotomayor": "sˌoʊtoʊmaɪˈɔːɹ", "Alito": "əlˈiːɾoʊ",
    "Gorsuch": "ɡˈɔːɹsətʃ", "Ketanji": "kətˈɑːndʒi", "Coney": "kˈoʊni", "Vladeck": "vlˈædɛk",
    "SCOTUSblog": "skˈoʊtəsblˌɑːɡ", "SCOTUS": "skˈoʊtəs", "HUD": "hˈʌd", "POTUS": "pˈoʊtəs", "certiorari": "sˌɜːʃiəɹˈɑːɹi",
    # sports and business
    "Koepka": "kˈɛpkə", "Thorbjornsen": "θˈɔːɹbjɔːɹnsən", "Verstappen": "vɚstˈæpən", "Leclerc": "ləklˈɛɹ",
    "Vasseur": "væsˈɜː", "Piastri": "piˈæstɹi", "Sainz": "sˈaɪnz", "Xi Jinping": "ʃˈiː dʒˈɪnpˈɪŋ", "Huawei": "wˈɑːweɪ",
    # golf
    "McIlroy": "mˈækəlɹˌɔɪ", "Schauffele": "ʃˈɔːfəlˌeɪ", "Ludvig": "lˈuːdvɪɡ", "Aldrich Potgieter": "ˈɔːldɹɪk pˈɑːtɡiːtɚ", "Åberg": "ˈoʊbɜːɡ", "Aberg": "ˈoʊbɜːɡ", "Hideki": "hᵻdˈɛki",
    "Matsuyama": "mˌɑːtsuːjˈɑːmə", "DeChambeau": "dᵻʃˈæmboʊ", "Joaquin": "wɑːkˈiːn", "Joaquín": "wɑːkˈiːn",
    "Sahith": "sˈɑːhɪθ", "Theegala": "θiːɡˈɑːlə", "Séamus": "ʃˈeɪməs", "Seamus": "ʃˈeɪməs", "Padraig": "pˈɔːdɹɪɡ", "Pádraig": "pˈɔːdɹɪɡ",
    "Sungjae": "sˈʌŋdʒeɪ", "Finau": "fiːnˈaʊ", "Bhatia": "bˈɑːtiə", "Højgaard": "hˈɔɪɡɑːɹd", "Hojgaard": "hˈɔɪɡɑːɹd",
    "Detry": "dᵻtɹˈiː", "Thitikul": "tˈiːtikˌuːn", "Oosthuizen": "ˈuːsthˌeɪzən", "Charl": "ʃˈɑːɹl",
    "Bezuidenhout": "bəzˈeɪdənhˌoʊt", "Potgieter": "pˈɑːtɡiːtɚ", "Doral": "dəɹˈæl", "Lytham": "lˈɪðəm", "Medinah": "mədˈaɪnə", "Gaby": "ɡˈæbi",
    "LIV": "lˈɪv", "SoFi": "sˈoʊfaɪ",
}
NAME_TOKEN = re.compile(r"(?<![\w-])(" + "|".join(sorted((re.escape(n).replace("\\ ", r"\s+") for n in NAMES), key=len, reverse=True))
                        + r")(['’]s)?(?![\w])")


def spell_out(word: str, plural: str) -> str:
    """'DOJ' -> 'dˌiː ˌoʊ dʒˈeɪ': one clear letter at a time, stress mark right before the vowel, last letter strongest."""
    out = []
    for n, c in enumerate(word):
        mark = "ˈ" if n == len(word) - 1 else "ˌ"
        out.append(re.sub(r"([aeiouɑɛɪʊʌəɔ])", mark + r"\1", LETTERS[c], count=1))
    return " ".join(out) + (("ɪz" if word[-1] in "SXCZ" and word[-1] != "C" else "z") if plural else "")


# New York Times style: "I.P.O.s", "C.E.O.", "A.I.'s", "M.&A.", and also "S&P", "R&D"
DOTTED = re.compile(r"(?<![\w.&])((?:[A-Z]\.){2,}|[A-Z]\.?&[A-Z]\b\.?)(s\b|['’]s\b)?")
SENTENCE_START = re.compile(r"[”\"’)]*(?:\s*$|\s+[“\"]?(?:The|A|An|But|And|It|Its|In|He|She|They|We|I|If|When|While|For|On|At|As|To|"
                            r"That|This|These|Those|There|His|Her|Their|Our|My|Not|No|Now|Yet|So|What|Who|How|Why|Some|Many|"
                            r"Most|One|After|Before|Since|With|By|Still|Then|Also|Even|Such|Or|You)\b)")


def dotted_hits(p: str):
    for m in DOTTED.finditer(p):
        word, plural = m.group(1), m.group(2)
        if "&" in word:
            a, b = re.findall(r"[A-Z]", word)
            ph = spell_out(a, "").replace("ˈ", "ˌ") + " ænd " + spell_out(b, plural)
        else:
            ph = spell_out(word.replace(".", ""), plural)
        # "... in the U.S. The Fed ...": that last period also ends the sentence
        if not plural and word.endswith(".") and SENTENCE_START.match(p, m.end()):
            ph += "."
        yield m.start(), m.end(), ph


def to_phonemes(p: str, phonemize):
    """Phonemes for a paragraph, with abbreviations spelled out and hard names given; None when nothing needs it."""
    hits = [(m.start(), m.end(), spell_out(m.group(1), m.group(2))) for m in letters_to_spell(p)]
    hits += [h for h in dotted_hits(p) if not any(a < h[1] and h[0] < b for a, b, _ in hits)]
    for m in NAME_TOKEN.finditer(p):
        if any(a < m.end() and m.start() < b for a, b, _ in hits):
            continue
        ph = NAMES[re.sub(r"\s+", " ", m.group(1))]
        if m.group(2):
            ph += "ɪz" if ph[-1] in "szʃʒ" else "s" if ph[-1] in "ptkf" else "z"
        hits.append((m.start(), m.end(), ph))
    if not hits:
        return None
    parts, pos = [], 0
    def add(text):
        ph = phonemize(text).strip()
        if ph[:1] in tuple(".,;:!?)”") and parts:      # keep punctuation attached to the word before it
            parts[-1] += ph
        elif ph:
            parts.append(ph)
    for a, b, ph in sorted(hits):
        if p[pos:a].strip():
            add(p[pos:a])
        parts.append(ph)
        pos = b
    if p[pos:].strip():
        add(p[pos:])
    return re.sub(r"([(“])\s+", r"\1", " ".join(parts))


# Soft two-note chime (with a little silence around it) before every episode, so it's clear a new one is
# starting even when the player trims silence (Overcast "Smart Speed"). Then 5 seconds of silence at the end.
CHIME = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chime.wav")
CHIME_FILTER = ("[0:a]loudnorm=I=-16:TP=-1.5,aformat=sample_rates=24000:channel_layouts=mono[v];"
                "[1:a]aformat=sample_rates=24000:channel_layouts=mono[c];"
                "[c][v]concat=n=2:v=0:a=1,apad=pad_dur=5[out]")


def narrate(paragraphs, wav_path):
    import numpy as np
    import soundfile as sf
    from kokoro_onnx import Kokoro

    k = Kokoro(os.path.join(MODEL_DIR, "kokoro-v1.0.onnx"),
               os.path.join(MODEL_DIR, "voices-v1.0.bin"))
    sr = 24000
    pause = lambda s: np.zeros(int(sr * s), dtype=np.float32)
    chunks = [pause(0.5)]
    for i, (p, heading) in enumerate(paragraphs, 1):
        p = speakable(p)
        ph = to_phonemes(p, lambda t: k.tokenizer.phonemize(t, "en-us"))
        if ph:
            audio, _ = k.create(ph, voice=VOICE, speed=SPEED, lang="en-us", is_phonemes=True)
        else:
            audio, _ = k.create(p, voice=VOICE, speed=SPEED, lang="en-us")
        if heading:
            chunks.append(pause(0.6))
        chunks.append(audio.astype(np.float32))
        chunks.append(pause(0.9 if heading else 0.6))
        print(f"  narrated {i}/{len(paragraphs)}", flush=True)
    chunks.append(pause(1.0))
    sf.write(wav_path, np.concatenate(chunks), sr)


# --------------------------------------------------------------------------
# 3. Updating the feed
# --------------------------------------------------------------------------

def load_feed():
    ET.register_namespace("itunes", ITUNES)
    if os.path.exists(FEED_FILE):
        tree = ET.parse(FEED_FILE)
        return tree, tree.getroot().find("channel")
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    ET.SubElement(channel, "title").text = "Evan's Reading List"
    ET.SubElement(channel, "link").text = BASE_URL
    ET.SubElement(channel, "description").text = "Articles sent by email, read aloud."
    ET.SubElement(channel, "language").text = "en-us"
    ET.SubElement(channel, f"{{{ITUNES}}}author").text = "Evan"
    ET.SubElement(channel, f"{{{ITUNES}}}explicit").text = "false"
    ET.SubElement(channel, f"{{{ITUNES}}}type").text = "episodic"
    return ET.ElementTree(root), channel


def add_to_feed(title, summary, filename, size, duration_s, when):
    tree, channel = load_feed()
    url = f"{BASE_URL}/audio/{filename}"
    if url in [i.findtext("guid") for i in channel.findall("item")]:
        print("Episode already in feed; skipping.")
        return
    pub = format_datetime(when)
    lb = channel.find("lastBuildDate")
    if lb is None:
        lb = ET.SubElement(channel, "lastBuildDate")
    lb.text = pub

    item = ET.Element("item")
    ET.SubElement(item, "title").text = title
    ET.SubElement(item, "pubDate").text = pub
    ET.SubElement(item, "guid", isPermaLink="false").text = url
    ET.SubElement(item, "description").text = summary
    enc = ET.SubElement(item, "enclosure", url=url, length=str(size), type="audio/mpeg")
    ET.SubElement(item, f"{{{ITUNES}}}title").text = title
    ET.SubElement(item, f"{{{ITUNES}}}duration").text = str(int(duration_s))
    ET.SubElement(item, f"{{{ITUNES}}}explicit").text = "false"

    items = channel.findall("item")
    if items:
        channel.insert(list(channel).index(items[0]), item)
    else:
        channel.append(item)

    # keep only the newest KEEP episodes so the site stays small
    for old in channel.findall("item")[KEEP:]:
        old_url = old.find("enclosure").get("url")
        old_file = os.path.join(AUDIO_DIR, old_url.rsplit("/", 1)[-1])
        if os.path.exists(old_file):
            os.remove(old_file)
        channel.remove(old)

    # ... and no more than MAX_AUDIO_MB of audio in total (newest 15 always kept)
    size_of = lambda i: int(i.find("enclosure").get("length") or 0)
    items = channel.findall("item")
    while len(items) > 15 and sum(map(size_of, items)) > MAX_AUDIO_MB * 1_000_000:
        old = items.pop()
        old_file = os.path.join(AUDIO_DIR, old.find("enclosure").get("url").rsplit("/", 1)[-1])
        if os.path.exists(old_file):
            os.remove(old_file)
        channel.remove(old)

    ET.indent(tree, space="  ")
    tree.write(FEED_FILE, encoding="unicode", xml_declaration=True)
    print(f"Feed updated: {title}")


# --------------------------------------------------------------------------

PAYWALL = re.compile(
    r"(?:keep|continue) reading with a \d+[- ]day free trial"
    r"|continue reading this (?:post|issue|article|story) (?:for free|in the substack app)"
    r"|claim my free post|purchase a paid subscription"
    r"|for those (?:of you )?who (?:aren['’]t|are not) (?:yet )?paid subscribers|for those who are, please read on"
    r"|\bthis (?:post|issue|edition|article|episode|thread|content|newsletter) is (?:only )?(?:for|available to|visible to|reserved for) "
    r"(?:our |my )?(?:paid|paying|premium|founding)\b"
    r"|the rest of (?:this|today['’]s) .{0,40}\b(?:is|are) (?:only )?(?:for|available to|behind).{0,30}\b(?:paid|paying|premium|paywall)"
    r"|(?:subscribe|upgrade)\b.{0,80}\bto (?:keep|continue) reading"
    r"|to (?:keep|continue) reading,? .{0,40}\b(?:subscribe|upgrade|become)"
    r"|(?:subscribe|upgrade)\b.{0,60}\bto (?:read|unlock|access|get) the (?:full|rest|entire|whole)\b"
    r"|(?:read|unlock|access) the (?:full|rest|entire).{0,60}\b(?:subscribe|upgrade|paid subscri)"
    r"|(?:you['’]re|you are) (?:reading|on) (?:a |the )?free (?:preview|version)"
    r"|this is a (?:free )?preview of"
    r"|not paid subscribers, the next free (?:installment|issue)", re.I | re.S)
TEASER = re.compile(r"read (?:the )?(?:full|complete|whole|entire) (?:article|story|post|piece|newsletter)", re.I)


# short sales or welcome emails from a newsletter ("20% off a paid subscription", "You're on the list!")
SALES = re.compile(r"\d+ ?(?:%|percent) off\b.{0,60}\bsubscription|redeem (?:your )?special offer|"
                   r"benefits you unlock with a paid subscription|thanks (?:very much |so much )?for (?:joining as a subscriber|subscribing)", re.I)


def is_sales_email(body: str) -> bool:
    flat = re.sub(r"\s+", " ", re.sub(r"https?://\S+|<[^>\n]*>", " ", body)).replace("*", "")
    return len(flat.split()) < 250 and bool(SALES.search(flat))


# "The Daily Drive is proud to count Folds of Honor as a partner, ..." and the pitch after it, at the very end
PARTNER_PITCH = re.compile(r"\bis proud to (?:count|call|have|partner)\b.{0,60}\b(?:partners?|sponsors?|with)\b", re.I)


def drop_partner_pitch(paras):
    for i, (p, h) in enumerate(paras):
        if i >= len(paras) - 6 and i > len(paras) * 0.5 and PARTNER_PITCH.search(p):
            return paras[:i]
    return paras


def is_preview(body: str) -> bool:
    """True for emails that hold only the opening of a subscriber-only piece.
    The paywall notice comes where the text stops, so it only counts in the last 40% of the email
    (or anywhere in a very short one). An article that merely mentions paid subscribers is kept."""
    flat = re.sub(r"https?://\S+|<[^>\n]*>", " ", body)
    flat = re.sub(r"[\u00ad\u034f\u200b-\u200f\u2060\ufeff]", "", flat)
    flat = re.sub(r"\s+", " ", flat).strip()
    words = len(flat.split())
    start = 0 if words < 250 else int(len(flat) * 0.6)
    wall = PAYWALL.search(flat, start)
    if wall:
        # a long article with a "keep reading" box under it is worth hearing; a short opening isn't
        return len(flat[:wall.start()].split()) < 1000
    return words < 200 and bool(TEASER.search(flat))


PAYWALL_BOX = re.compile(r"(?im)^[ \t*\[]*(?:get \d+% off a group subscription|(?:keep|continue) reading with a \d+[- ]day free trial|"
                         r"subscribe to .{2,60} to (?:keep|continue) reading)")


def cut_paywall_box(body: str) -> str:
    """Drop the "Keep reading with a 7-day free trial ... A subscription gets you" box and what follows it."""
    m = next((m for m in PAYWALL_BOX.finditer(body) if m.start() > len(body) * 0.6), None)
    return body[:m.start()].rstrip(" \t\r\n[*") if m else body


def split_footnotes(body: str):
    """Hand-forwarded copies end with '1', the note, '2', the note ... Returns the body without them, and the notes."""
    if not re.search(r"\S\u00b9|\S\[1\]", body):
        return body, []
    number = r"(?m)^[ \t]*(?:\[(\d{1,2})\]|(\d{1,2}))[ \t]*$"
    marks = [(int(m.group(1) or m.group(2)), m.start(), m.end()) for m in re.finditer(number, body)]
    starts = [k for k, (n, a, _) in enumerate(marks) if n == 1 and a > len(body) * 0.4]
    if not starts:
        return body, []
    run, want = [], 1
    for n, a, b in marks[starts[-1]:]:
        if n == want:
            run.append((n, a, b))
            want += 1
    stop = re.compile(r"(?im)^[ \t]*(?:you['’]re currently a|upgrade to paid|©|unsubscribe|share\b|\[?start your substack)")
    end = stop.search(body, run[-1][2])
    end = end.start() if end else len(body)
    bounds = [a for _, a, _ in run[1:]] + [end]
    notes = [(n, body[b:e].strip()) for (n, _, b), e in zip(run, bounds)]
    return body[:run[0][1]] + "\n\n" + body[end:], [(n, t) for n, t in notes if t]


def footnote_paragraphs(notes):
    out = []
    for n, text in notes:
        paras = [p for p, _ in to_paragraphs(text)]
        if paras:
            out.append((f"Footnote {n}. {paras[0]}", False))
            out += [(p, False) for p in paras[1:]]
    return [("Footnotes.", True)] + out if out else []


def main():
    payload = json.loads(os.environ["ARTICLE_PAYLOAD"])
    subject = tidy_title(payload.get("subject", ""))
    text = payload.get("text", "") or ""
    when = datetime.now(timezone.utc)
    if payload.get("date"):
        try:
            when = datetime.fromisoformat(payload["date"].replace("Z", "+00:00"))
        except ValueError:
            pass

    body = strip_forwarding(text).strip()
    # article pasted into the subject line with an empty body: read the subject instead
    raw_subject = payload.get("subject", "") or ""
    if len(body.split()) < 30 and len(raw_subject.split()) > 60:
        print("Body is empty; using the text pasted into the subject line")
        body, subject = raw_subject, ""

    url = find_url(body)
    words_without_links = len(re.sub(r"https?://\S+", "", body).split())

    # attached PDFs, or a link to one
    pdfs = []
    for f in payload.get("pdfs") or []:
        plain = held_file(f.get("text_asset")).decode("utf-8", "replace")
        pdfs.append((f.get("name", ""), held_file(f.get("asset")), plain))
    if not pdfs and url and words_without_links < 80:
        data = fetch_pdf(url)
        if data:
            pdfs.append((url.split("?")[0].rsplit("/", 1)[-1], data, ""))
    pdf_notes, headings = [], set()
    if pdfs:
        texts = []
        for name, data, plain in pdfs:
            t, n, title, hs = read_pdf(data, name, plain)
            if not t.strip():
                continue
            texts.append(t)
            pdf_notes += n
            headings |= hs
            stem = re.sub(r"\.pdf$", "", name, flags=re.I)
            if len(subject) < 4 or squash(subject) in (squash(name), squash(stem)):
                subject = title or re.sub(r"[-_]+", " ", stem).strip().title()
        if not texts:
            print("No text could be read from the attached PDF (it may be locked).")
            sys.exit(1)                     # shows up as a failure, so Evan hears about it
        note = body if words_without_links >= 250 else ""      # a real article in the email itself
        body = "\n\n".join([note] * bool(note) + texts)

    # If the email is basically just a link, go and get the article.
    if not pdfs and url and words_without_links < 80:
        print(f"Fetching article from {url}")
        page_title, page_text = fetch_article(url)
        if page_text:
            body = page_text
            subject = subject or page_title or ""
            if page_title and len(subject) < 4:
                subject = page_title
        else:
            print("Could not read that page (it may be paywalled).")

    if re.search(r"\b(connections puzzle|crossword|play our|re-send)\b", subject, re.I):
        print(f"Skipping promotional email: {subject}")
        sys.exit(0)

    if not pdfs and is_sales_email(body):
        print(f"Skipping promotional email: {subject}")
        sys.exit(0)

    if not pdfs and is_preview(body):
        print(f"Skipping subscriber-only preview: {subject}")
        sys.exit(0)

    body = cut_paywall_box(body)
    body, notes = split_footnotes(body)
    if payload.get("footnotes"):            # sent separately by the inbox watcher
        notes = [(f.get("n"), f.get("text", "")) for f in payload["footnotes"]]
    if pdf_notes:
        notes = pdf_notes
    paragraphs = [(p, h or squash(p) in headings) for p, h in to_paragraphs(body)]
    if sum(len(p) for p, _ in paragraphs) < 200:
        # an empty or near-empty email (e.g. a duplicate forward): skip quietly, not an error
        print("Not enough article text found in that email; skipping it.")
        sys.exit(0)

    if not subject:
        first = paragraphs[0][0]
        first = re.sub(r"^[A-Z][A-Z .'’-]{2,}(?:, [A-Z][A-Za-z.]{1,15})?,?\s+(?:[—–-]\s*)?(?=[A-Z][a-z])", "", first)
        sent = re.match(r"(.{15,140}?[.!?])(\s|$)", first)
        if sent:
            subject = sent.group(1)
        elif len(first) <= 90:
            subject = first.rstrip(".")
        else:
            subject = first[:80].rsplit(" ", 1)[0] + "…"
    # don't read the title twice if the article starts with it
    if paragraphs and squash(paragraphs[0][0]) == squash(subject):
        paragraphs = paragraphs[1:]

    paragraphs += footnote_paragraphs(notes)

    total = 0
    trimmed = []
    for p in paragraphs:
        total += len(p[0])
        if total > MAX_CHARS:
            trimmed.append(("The rest of this article was cut off because it was very long.", False))
            break
        trimmed.append(p)
    title_line = subject if re.search(r"[.!?…]$", subject) else subject + "."
    paragraphs = [(title_line, True)] + trimmed

    slug = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")[:50] or "article"
    filename = f"{when.strftime('%Y-%m-%d-%H%M')}-{slug}.mp3"
    os.makedirs(AUDIO_DIR, exist_ok=True)
    mp3_path = os.path.join(AUDIO_DIR, filename)

    if payload.get("test"):                     # a test from the inbox watcher: no episode
        print(f"TEST OK: '{subject}', {len(paragraphs)} paragraphs, {sum(len(p.split()) for p, _ in paragraphs)} words, "
              f"{len(notes)} footnotes. No episode made.")
        return
    if os.environ.get("DRY_RUN"):
        for p, h in paragraphs:
            print(("## " if h else "") + p + "\n")
        return

    print(f"Narrating '{subject}' ({len(paragraphs)} paragraphs)")
    narrate(paragraphs, "narration.wav")
    os.system(
        f'ffmpeg -y -loglevel error -i narration.wav -i {CHIME} -filter_complex '
        f'"{CHIME_FILTER}" -map "[out]" '
        f'-ac 1 -ar 24000 -c:a libmp3lame -b:a 64k '
        f'-metadata title={json.dumps(subject)} -metadata album="Evan\'s Reading List" '
        f'"{mp3_path}"')
    import soundfile as sf
    duration = sf.info("narration.wav").duration + sf.info(CHIME).duration + 5
    os.remove("narration.wav")

    summary = " ".join(p for p, h in paragraphs[1:4] if not h)[:400]
    if not os.environ.get("DEFER_FEED"):
        add_to_feed(subject, summary, filename, os.path.getsize(mp3_path), duration, when)
    # publish_episode.sh adds this to the newest feed when it is ready to publish
    with open("episode.json", "w", encoding="utf-8") as fh:
        json.dump({"title": subject, "summary": summary, "filename": filename, "size": os.path.getsize(mp3_path),
                   "duration": duration, "when": when.isoformat()}, fh)


def add_saved_episode(path):
    with open(path, encoding="utf-8") as fh:
        e = json.load(fh)
    add_to_feed(e["title"], e["summary"], e["filename"], e["size"], e["duration"], datetime.fromisoformat(e["when"]))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--add-to-feed":
        add_saved_episode(sys.argv[2])
    elif sys.argv[1:] == ["--delete-pdfs"]:
        delete_held_files(json.loads(os.environ["ARTICLE_PAYLOAD"]))
    else:
        main()
