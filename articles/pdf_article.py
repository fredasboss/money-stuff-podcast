"""Pull the article text out of a PDF by its layout.

Only the font the article is written in is kept, so charts, tables, axis labels, running headers and
small print are left out. Columns are read one after the other and footnotes are returned separately.

    python3 articles/pdf_article.py report.pdf
"""
import collections
import re
import sys

import pymupdf

BULLETS = "•▪●■◦‣∙\uf0b7\uf0a7"
TAIL_LEGAL = re.compile(r"(?:important |legal |general |analyst |other )*(?:disclosures?|disclaimers?|legal notices?|"
                        r"(?:important|legal) information)(?: (?:and|&) [\w ]{3,40})?:?\.?", re.I)
CAPTION = re.compile(r"(?:figure|fig\.|table|chart|exhibit|graph|source|sources|note)\s?(?:[A-Z]?\d+[\w.]*)?\s?[:.–|]", re.I)
TAIL_REFERENCES = re.compile(r"(?:\d+\.? )?(?:references|bibliography|works cited|literature cited|endnotes)\.?", re.I)


def family(font):
    f = re.split(r"[-,]", font.split("+")[-1])[0]
    f = re.sub(r"(?:MT|PS)+$", "", f)
    f = re.sub(r"(?<=[a-z])(?:Bold|Italic|Oblique|Regular|Medium|Light)+$", "", f)
    return re.sub(r"(?<=[A-Z])\d{1,2}$", "", f)            # LaTeX puts the size in the name: CMR10


def is_bold(span):
    return bool(span["flags"] & 16 or re.search(r"bold|black|heavy|CMBX|-Demi|Medi\b", span["font"], re.I))


def join(a, b):
    """Rejoin two lines, mending words split by a hyphen."""
    m = re.search(r"([A-Za-z]+)-$", a)
    n = re.match(r"[a-z]+", b)
    if a.endswith("\u00ad"):
        return a[:-1] + b
    if not m:
        return a + " " + b
    if n:
        try:
            from wordfreq import zipf_frequency as z
            whole, left, right = m.group(1) + n.group(0), m.group(1), n.group(0)
            if z(whole, "en") >= 2 and z(whole, "en") > min(z(left, "en"), z(right, "en")) - 1.5:
                return a[:-1] + b
        except ImportError:
            pass
    return a + b


def body_fonts(doc):
    """The font(s) the running text is set in: the most used, in long lines, and not small print."""
    words, lines = collections.Counter(), collections.Counter()
    for page in doc:
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                seen = set()
                for s in l["spans"]:
                    if s["text"].strip():
                        key = (family(s["font"]), round(s["size"] * 2) / 2)
                        words[key] += len(s["text"].split())
                        seen.add(key)
                for key in seen:
                    lines[key] += 1
    if not words:
        return None, set()
    prose = {k: v for k, v in words.items() if v / max(lines[k], 1) >= 4.5} or dict(words)
    main = max(prose, key=prose.get)
    return main, {k for k, v in prose.items() if v >= prose[main] * 0.25 and k[1] >= main[1] * 0.88 and k[1] <= main[1] * 1.3}


def split_columns(lines, x0, x1, depth=0):
    """Order lines for reading: full-width parts stay in place, side-by-side columns go one after the other."""
    if depth > 2 or len(lines) < 8:
        return [sorted(lines, key=lambda l: l["mid"])]
    best = None
    for step in range(20, 81):
        x = x0 + (x1 - x0) * step / 100
        left = [l for l in lines if l["x1"] <= x + 1]
        right = [l for l in lines if l["x0"] >= x - 1]
        cross = len(lines) - len(left) - len(right)
        wide = lambda ls: sum(1 for l in ls if l["x1"] - l["x0"] > (x1 - x0) * 0.18)
        if wide(left) >= 4 and wide(right) >= 4 and cross <= len(lines) * 0.35:
            score = cross * 10 + abs(step - 50) / 10
            if best is None or score < best[0]:
                best = (score, x)
    if not best:
        return [sorted(lines, key=lambda l: l["mid"])]
    x = best[1]
    out, band = [], []

    def flush():
        left = [l for l in band if l["x1"] <= x + 1]
        right = [l for l in band if l["x0"] >= x - 1]
        for part, a, b in ((left, x0, x), (right, x, x1)):
            if part:
                out.extend(split_columns(part, a, b, depth + 1))
        band.clear()
    for l in sorted(lines, key=lambda l: l["mid"]):
        if l["x1"] > x + 1 and l["x0"] < x - 1:      # runs across both columns
            flush()
            if out and out[-1] and out[-1][-1].get("full"):
                out[-1].append(l)
            else:
                out.append([l])
            l["full"] = True
        else:
            band.append(l)
    flush()
    return out


def page_lines(page, fonts, size):
    raw = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            if abs(l["dir"][0] - 1) > 0.05:          # sideways text
                continue
            spans = [s for s in l["spans"] if s["text"].strip()]
            if spans:
                raw.append((l["bbox"], spans, l["spans"]))

    def body(s):
        return (family(s["font"]), round(s["size"] * 2) / 2) in fonts

    def tiny(s):
        return s["size"] < size * 0.78 and re.fullmatch(r"[\d,*†‡ ]+|st|nd|rd|th", s["text"].strip())
    kept = []
    for box, spans, every in raw:
        chars = sum(len(s["text"].strip()) for s in spans)
        good = sum(len(s["text"].strip()) for s in spans if body(s))
        words = " ".join(s["text"] for s in spans).split()
        heading = (all(s["size"] >= size * 1.15 or (is_bold(s) and s["size"] >= size * 0.97) for s in spans)
                   and len(words) <= 16 and re.search(r"[A-Za-z]{3}", " ".join(words)))
        bullet = len(spans) == 1 and spans[0]["text"].strip() in set(BULLETS) | {"o", "–"} and spans[0]["size"] > size * 0.5
        number = len(spans) == 1 and tiny(spans[0]) and (family(spans[0]["font"]) in {f for f, _ in fonts})
        same_size = all(abs(s["size"] - size) < 0.8 or tiny(s) for s in spans)
        # footnotes in smaller type at the foot of the page
        note = (box[1] > page.rect.height * 0.5 and not good and not number and all(tiny(s) or (
            family(s["font"]) in {f for f, _ in fonts} and size * 0.68 <= s["size"] < size * 0.97) for s in spans[:2]))
        if note:
            kept.append({"mid": (box[1] + box[3]) / 2, "x0": box[0], "x1": box[2], "parts": [(box[0], every)], "kind": "note"})
        elif good >= chars * 0.5 or bullet or number or heading or (same_size and good > 0):
            kind = "body" if good >= chars * 0.5 or (same_size and good > 0) else "mark" if bullet or number else "heading"
            kept.append({"mid": (box[1] + box[3]) / 2, "x0": box[0], "x1": box[2], "parts": [(box[0], every)], "kind": kind})
    # one printed line (bullet, text, superscripts) can come in pieces
    kept.sort(key=lambda l: (l["mid"], l["x0"]))
    lines = []
    for l in kept:
        for p in reversed(lines[-8:]):
            gap = max(l["x0"] - p["x1"], p["x0"] - l["x1"])
            near = size * (2.5 if "mark" in (l["kind"], p["kind"]) else 0.9)
            if abs(l["mid"] - p["mid"]) < size * 0.5 and gap < near:
                p["cells"] = p.get("cells", 1) + l.get("cells", 1) if gap > size * 0.25 and "mark" not in (l["kind"], p["kind"]) else p.get("cells", 1)
                p["parts"] += l["parts"]
                p["x0"], p["x1"] = min(p["x0"], l["x0"]), max(p["x1"], l["x1"])
                if p["kind"] == "mark" and l["kind"] == "note":
                    p["kind"] = "note"
                elif l["kind"] == "body":
                    p["kind"], p["mid"] = "body", l["mid"] if p["kind"] == "mark" else p["mid"]
                break
        else:
            lines.append(l)
    return [l for l in lines if l["kind"] != "mark"]


def drop_tables(column, size):
    """Cells side by side inside one column are a table, not text."""
    rows = {id(l) for l in column for o in column if o is not l and abs(o["mid"] - l["mid"]) < size * 0.4
            and "note" not in (l["kind"], o["kind"])}
    mids = [l["mid"] for l in column if id(l) in rows]
    return [l for l in column if id(l) not in rows and not (
        l.get("cells", 1) >= 2 and any(0 < abs(m - l["mid"]) < size * 3.5 for m in mids))]


def read_line(line, size):
    """(text, leading footnote mark, all bold?)"""
    text, mark, bold, end = "", None, True, None
    for _, spans in sorted(line["parts"], key=lambda p: p[0]):
        for s in spans:
            t = s["text"]
            if end is not None and s["bbox"][0] - end > size * 0.14 and not text.endswith(" ") and not t.startswith(" "):
                text += " "
            end = s["bbox"][2]
            if s["size"] < size * 0.78 and re.fullmatch(r"\s*[\d,*†‡ ]+\s*", t) and t.strip():
                if not text.strip():
                    mark = t.strip()
                continue
            if len(t.strip()) > 1 and not is_bold(s):
                bold = False
            text += t
    return re.sub(r"\s+", " ", text).strip(), mark, bold


def extract(path):
    """-> ([(paragraph, is_heading)], [(footnote number, text)], title)"""
    doc = pymupdf.open(path)
    main, fonts = body_fonts(doc)
    if not main:
        return [], [], ""
    size = main[1]
    paras, notes = [], []
    full = True                                       # did the last line read fill its column?
    for page in doc:
        w, h = page.rect.width, page.rect.height
        first_on_page = True
        for column in (c for c in split_columns(page_lines(page, fonts, size), 0, w) if c):
            column = drop_tables(column, size)
            if not column:
                continue
            right = max(l["x1"] for l in column)
            left = min(l["x0"] for l in column)
            in_note, prev = False, None
            for l in column:
                text, mark, bold = read_line(l, size)
                if not text or re.search(r"(?:\. ?){6,}\s*\d+$", text) or re.fullmatch(r"(?:page )?\d{1,4}(?: of \d+)?", text, re.I):
                    continue
                number = int(mark) if mark and mark.isdigit() else 0
                last = max([n for n, _ in notes] or [0])
                if last < number <= last + 3 and l["mid"] > h * 0.35 and l["x0"] < left + size * 2.5:
                    notes.append([number, text])
                    in_note = True
                    continue
                if in_note:
                    notes[-1][1] = join(notes[-1][1], text)
                    continue
                if l["kind"] == "note":                # small print that isn't a footnote
                    continue
                bullet = re.match(rf"(?:[{BULLETS}]|[o–](?= [A-Z])|\(?\d{{1,2}}[.)](?= )|\([a-z]\)(?= ))\s*", text)
                if bullet and bullet.group(0)[0] in BULLETS + "o–":
                    text = text[bullet.end():]
                heading = l["kind"] == "heading" or bold
                if heading and l["kind"] != "heading" and prev is not None and not prev["heading"] and (
                        text[:1].islower() or prev["x1"] > right - size * 2 and l["mid"] - prev["mid"] < size * 1.5
                        and not re.search(r"[.!?:]$", prev["text"])):
                    heading = False                    # bold words inside a paragraph
                if prev is None and not first_on_page or (prev is None and paras):     # new column or page
                    new = (bool(bullet) or not paras or paras[-1][1] or heading or not full and not text[:1].islower()
                           or bool(re.search(r"[.!?:”\"]$", paras[-1][0])) and not text[:1].islower())
                elif prev is None:
                    new = True
                else:
                    new = (bool(bullet) or l["mid"] - prev["mid"] > size * 1.75 or heading != prev["heading"] and
                           (prev["heading"] and prev["x1"] < right - size * 2 or heading)
                           or not heading and prev["x1"] < right - size * 4 and bool(re.search(r"[.!?:;”\")\]]$|[^-]$", prev["text"]))
                           or not prev["in_list"] and l["x0"] > prev["x0"] + size * 0.8 and abs(prev["x0"] - left) < 2)
                    if heading and prev["heading"] and not new:
                        new = False
                if new:
                    paras.append([text, heading])
                else:
                    paras[-1][0] = join(paras[-1][0], text)
                    paras[-1][1] = paras[-1][1] and heading
                l["heading"], l["text"] = heading, text
                l["in_list"] = bool(bullet) or (not new and prev is not None and prev["in_list"])
                prev, first_on_page = l, False
                full = l["x1"] > right - size * 4

    # running headers and footers repeat on many pages; the contents page isn't worth hearing
    key = lambda p: re.sub(r"\d+", "#", p)
    seen = collections.Counter(key(p) for p, _ in paras)
    limit = max(3, len(doc) * 0.3)
    paras = [(p, bool(b) and len(p) < 160) for p, b in paras
             if not (seen[key(p)] >= limit and len(p) < 200) and not re.fullmatch(r"(table of )?contents", p, re.I)
             and re.search(r"[A-Za-z]{2}", p) and not (len(p) < 300 and CAPTION.match(p))]
    for i, (p, b) in enumerate(paras):                # legal pages and reference lists at the end
        if (i > len(paras) * 0.5 and TAIL_LEGAL.fullmatch(p.strip())) or (i > len(paras) * 0.4 and TAIL_REFERENCES.fullmatch(p.strip())):
            rest = next((j for j in range(i + 1, len(paras)) if re.match(r"(appendix|annex)\b", paras[j][0], re.I)), None)
            paras = paras[:i] + (paras[rest:] if rest and TAIL_REFERENCES.fullmatch(p.strip()) else [])
            break
    title = find_title(doc, path)
    squash = lambda t: re.sub(r"\W+", "", t).lower()
    paras = [(p, b) for i, (p, b) in enumerate(paras) if not (i < 4 and squash(p) in squash(title))]
    return paras, [(n, t) for n, t in notes], title


def find_title(doc, path):
    """The biggest text on the first page, led by the document's own title if that says something else."""
    spans = [s for b in doc[0].get_text("dict")["blocks"] for l in b.get("lines", []) if abs(l["dir"][0] - 1) < 0.05
             for s in l["spans"] if re.search(r"[A-Za-z]{2}", s["text"])]
    big = ""
    if spans:
        top = max(s["size"] for s in spans)
        big = re.sub(r"\s+", " ", " ".join(s["text"] for s in spans if s["size"] > top - 0.6)).strip()
        if not 3 < len(big) < 160:
            big = ""
    meta = re.sub(r"\s+", " ", (doc.metadata or {}).get("title") or "").strip()
    if not 3 < len(meta) < 150 or re.search(r"\.(docx?|pdf|indd|pptx?|tex|qxd)\b|^microsoft|^untitled|_|^\S+\d\S*$", meta, re.I):
        meta = ""
    squash = lambda t: re.sub(r"\W+", "", t).lower()
    if big and meta and len(set(big.lower().split()) & set(meta.lower().split())) >= 2:
        return big
    if big and meta and squash(big) not in squash(meta) and squash(meta) not in squash(big):
        return f"{meta}: {big}" if len(meta + big) < 120 else big
    return max(big, meta, key=len)


if __name__ == "__main__":
    ps, ns, title = extract(sys.argv[1])
    print("TITLE:", title, "\n")
    for p, b in ps:
        print(("## " if b else "") + p + "\n")
    for n, t in ns:
        print(f"[note {n}] {t}\n")
