"""Pull the article text out of a PDF by layout: body font only, so charts, tables, axis labels,
running headers and legal small print are left out. Footnotes are returned separately.

    python3 articles/pdf_article.py report.pdf > text.txt
"""
import collections
import re
import sys

import pymupdf


def family(font: str) -> str:
    return re.split(r"[-,]", font.split("+")[-1])[0].replace("MT", "")


def extract(path: str):
    doc = pymupdf.open(path)
    count = collections.Counter()
    for page in doc:
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    count[(family(s["font"]), round(s["size"], 1))] += len(s["text"].split())
    (fam, size), _ = count.most_common(1)[0]

    def join(a, b):
        return a + b if re.search(r"[A-Za-z]-$", a) else a + " " + b

    paras, notes = [], []
    for page in doc:
        rows = []
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                spans = [s for s in l["spans"] if s["text"].strip()]
                if not spans:
                    continue
                big = [s for s in spans if family(s["font"]) == fam and s["size"] > size - 0.6]
                sym = [s for s in spans if s["text"].strip() in "•▪●\uf0b7o"]
                small = [s for s in spans if family(s["font"]) in (fam, "TimesNewRomanPS") and s["size"] < size * 0.75 and re.fullmatch(r"[\d,\s]+|st|nd|rd|th", s["text"].strip())]
                if not big and not sym and not small:
                    continue
                if any(s not in big and s not in sym and s not in small and family(s["font"]) != fam for s in spans):
                    continue
                rows.append((l["bbox"], spans, l["spans"]))
        # pieces of one printed line (bullet, text, superscripts) come as separate "lines"
        rows.sort(key=lambda r: ((r[0][1] + r[0][3]) / 2, r[0][0]))
        lines = []
        for box, spans, allspans in rows:
            mid = (box[1] + box[3]) / 2
            if lines and abs(mid - lines[-1]["mid"]) < size * 0.5:
                lines[-1]["parts"].append((box[0], allspans)); lines[-1]["x1"] = max(lines[-1]["x1"], box[2])
                lines[-1]["x0"] = min(lines[-1]["x0"], box[0])
            else:
                lines.append({"mid": mid, "x0": box[0], "x1": box[2], "parts": [(box[0], allspans)]})
        right = max([l["x1"] for l in lines] or [0])
        in_note, prev = False, None
        for l in lines:
            text, mark = "", None
            bold = True
            for _, spans in sorted(l["parts"], key=lambda p: p[0]):
                for s in spans:
                    t = s["text"]
                    if s["size"] < size * 0.75 and re.fullmatch(r"\s*[\d, ]+\s*", t) and t.strip():
                        if not text.strip():
                            mark = t.strip()
                        continue
                    if t.strip() and not re.search("Bold", s["font"]) and len(t.strip()) > 1:
                        bold = False
                    text += t
            text = re.sub(r"\s+", " ", text).strip()
            if not text or re.search(r"\.{6,}\s*\d+$", text):
                continue
            bullet = re.match(r"(?:[•▪●\uf0b7]|o(?= [A-Z])|\d{1,2}\.(?= ))\s*", text)
            number = int(mark) if mark and mark.isdigit() else 0
            last = max([int(n) for n, _ in notes] or [0])
            if last < number <= last + 3 and l["mid"] > page.rect.height * 0.35 and l["x0"] < page.rect.width * 0.12:
                notes.append([mark, text]); in_note = True; prev = l; continue
            if in_note is not False:
                notes[-1][1] = join(notes[-1][1], text)
                prev = l; continue
            if bullet and bullet.group(0)[0] in "•▪●\uf0b7o":
                text = text[bullet.end():]
            gap = prev is None or l["mid"] - prev["mid"] > size * 1.75
            new = bool(bullet) or not paras or (prev is not None and (gap or prev["x1"] < right - 45 or prev["bold"] != bold and prev["x1"] < right - 20))
            if prev is None and paras:       # top of a page: carry on a sentence that ran over
                new = bool(bullet) or bool(re.search(r"[.!?:”\"]$", paras[-1][0])) or paras[-1][1] or not text[:1].islower()
            if new:
                paras.append([text, bold])
            else:
                paras[-1][0] = join(paras[-1][0], text); paras[-1][1] = paras[-1][1] and bold
            l["bold"] = bold; prev = l
    # running headers repeat on most pages; the contents page isn't worth hearing
    seen = collections.Counter(p for p, _ in paras)
    paras = [(p, b) for p, b in paras if seen[p] < 3 and not re.fullmatch(r"(table of )?contents", p, re.I)]
    return paras, [(n, t) for n, t in notes]


if __name__ == "__main__":
    ps, ns = extract(sys.argv[1])
    for p, b in ps:
        print(("## " if b and len(p) < 140 else "") + p + "\n")
    print("===== NOTES")
    for n, t in ns:
        print(n, "|", t, "\n")
