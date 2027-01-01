"""Gather what a daily check of the podcast needs. Changes nothing.

    python3 articles/daily_review.py [hours=26] [outdir=/tmp/review]

For every email sent for conversion in the window it writes, in outdir:
    NN-raw.txt      the email as it arrived
    NN-script.txt   what the voice read, using the clean-up rules as they are now
    NN-words.txt    uncommon names and abbreviations with the sound they get ("set" = fixed by hand)
and prints a summary: runs, failures, skipped emails, what is in the feed and whether it went live.
"""
import collections
import contextlib
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
API = "https://api.github.com/repos/fredasboss/money-stuff-podcast"


def get(url):
    return subprocess.run(["curl", "-sL", "--max-time", "90", url], capture_output=True).stdout.decode("utf-8", "replace")


def get_json(url):
    try:
        return json.loads(get(url))
    except ValueError:
        return {}


def job_log(run_id):
    jobs = get_json(f"{API}/actions/runs/{run_id}/jobs").get("jobs") or []
    if not jobs:
        return "", []
    failed = [s["name"] for s in jobs[0].get("steps", []) if s.get("conclusion") == "failure"]
    log = get(f"{API}/actions/jobs/{jobs[0]['id']}/logs")
    return "\n".join(re.sub(r"^\ufeff?\d{4}-\d\d-\d\dT\S+Z ?", "", l) for l in log.split("\n")), failed


def payload_from(log):
    """The email's text, from the settings GitHub prints at the top of the step."""
    m = re.search(r"^ *ARTICLE_PAYLOAD: (?=\{)", log, re.M)
    if m:
        for t in (log[m.end():], log[m.end():].replace("\n  ", "\n")):
            with contextlib.suppress(ValueError):
                return json.JSONDecoder().raw_decode(t)[0]
    m = re.search(r'^ *NEWSLETTER_TEXT: (".*") *$', log, re.M)
    if m:
        s = re.search(r"^ *NEWSLETTER_SUBJECT: (.*)$", log, re.M)
        d = re.search(r"^ *NEWSLETTER_DATE: (.*)$", log, re.M)
        with contextlib.suppress(ValueError):
            return {"subject": s.group(1) if s else "", "date": d.group(1) if d else "", "text": json.loads(m.group(1)), "money_stuff": True}
    return None


def script_for(pa, payload):
    if payload.get("money_stuff"):
        return "\n\n".join(("## " if h else "") + p for p, h in pa.to_paragraphs(payload["text"]))
    os.environ["ARTICLE_PAYLOAD"], os.environ["DRY_RUN"] = json.dumps(payload), "1"
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        pa.main()
    return out.getvalue()


def word_sounds(pa, text):
    try:
        from kokoro_onnx.tokenizer import Tokenizer
        from wordfreq import zipf_frequency as zipf
    except ImportError as e:
        return f"(pronunciations not checked: {e})"
    tok = Tokenizer()
    ph = lambda t: tok.phonemize(t, "en-us")
    found = collections.Counter()
    for w in re.findall(r"(?<![\w.])(?:[A-Z][\w’'.-]*[\w])", text):
        w = re.sub(r"[’']s$", "", w)
        if len(w) > 1 and (w.isupper() or zipf(w.lower(), "en") < 3.7):
            found[w] += 1
    rows = []
    for w, n in found.most_common(400):
        spoken = pa.speakable(w)
        rows.append(f"{n:3} {w:24} {(pa.to_phonemes(spoken, ph) or ph(spoken)):34} {'set' if w in pa.NAMES else ''}")
    return "\n".join(rows)


def main():
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 26
    out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/review"
    os.makedirs(out, exist_ok=True)
    import process_article as pa
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = get_json(f"{API}/actions/runs?per_page=100&created=%3E{stamp}").get("workflow_runs")
    if runs is None:
        print("ERROR: could not read GitHub's list of runs; this check is incomplete.")
        sys.exit(1)
    print(f"Window: since {stamp}. {len(runs)} runs.\n\n== Emails sent for conversion ==")
    n = 0
    for r in sorted(runs, key=lambda r: r["created_at"]):
        if r["event"] != "repository_dispatch":
            continue
        n += 1
        log, failed = job_log(r["id"])
        p = payload_from(log)
        skipped = re.search(r"^(Skipping .*|Not enough article text.*|No text could be read.*)$", log, re.M)
        state = r["conclusion"] or r["status"]
        print(f"{n:02} {r['created_at']} {state}{' FAILED AT: ' + ', '.join(failed) if failed else ''}"
              f" | {(p or {}).get('subject') or '(no subject or not readable)'}{' | ' + skipped.group(1) if skipped else ''}")
        if not p:
            print("   could not recover this email's text from the log")
            continue
        if p.get("pdfs"):                           # deleted once read, so only the log can be checked
            for l in re.findall(r"^(?:PDF .*words of article.*|Using Google.*|TEST OK.*|Narrating .*)$", log, re.M):
                print("   " + l)
            continue
        raw, script = p.get("text") or "", script_for(pa, p)
        open(f"{out}/{n:02}-raw.txt", "w").write(raw)
        open(f"{out}/{n:02}-script.txt", "w").write(script)
        open(f"{out}/{n:02}-words.txt", "w").write(word_sounds(pa, script))
        print(f"   raw {len(raw.split())} words, script {len(script.split())} words, email dated {p.get('date')}")
    print("\n== Other problems on GitHub ==")
    bad = [r for r in runs if r["event"] != "repository_dispatch" and r["conclusion"] not in ("success", None, "skipped")]
    for r in bad:
        print(f"{r['created_at']} {r['name']}: {r['conclusion']}")
    if not bad:
        print("none")
    pages = [r for r in runs if "pages" in r["name"].lower()]
    if pages:
        last = max(pages, key=lambda r: r["created_at"])
        print(f"Last feed publish: {last['created_at']} {last['conclusion'] or last['status']}")
    for name, path in (("Evan's Reading List", "articles/feed.xml"), ("Money Stuff", "feed.xml")):
        print(f"\n== Newest in the {name} feed ==")
        xml = open(os.path.join(HERE, "..", path), encoding="utf-8").read()
        for item in xml.split("<item>")[1:13]:
            g = lambda tag: (re.search(rf"<{tag}>(.*?)</{tag}>", item, re.S) or [None, "?"])[1].strip()
            print(f"{g('pubDate')} | {g('itunes:duration')} | {g('title')[:110]}")


if __name__ == "__main__":
    main()
