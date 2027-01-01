# How this podcast works, and how to fix it

Email to the podcast inbox -> Apps Script watcher (`ArticlesToPodcast.gs`, every 10 minutes) -> GitHub workflow
`generate-article.yml` -> `process_article.py` cleans the text and narrates it (Kokoro, voice af_heart) ->
`publish_episode.sh` -> `articles/feed.xml` on GitHub Pages. Money Stuff has its own workflow (`generate-piper.yml`)
and feed (`/feed.xml`) but uses the same clean-up and narration functions.

- `daily_review.py [hours]` gathers the last day's emails, what was read from each, and any failures. It changes nothing.
- Pronunciations: `NAMES` in `process_article.py` (Kokoro/espeak phonemes, American; stress mark goes right before the
  vowel; case-sensitive). `SAID_AS_WORDS` lists abbreviations read as words; other capitals are spelled out.
- Junk text: `clean_substack`, `drop_junk`, `drop_credited_captions`, `SUBSTACK_PITCH`, `is_preview`, `is_sales_email`.
- Money, dates, ranks, finance shorthand: `say_money`, `say_years`, `expand_titles`, `say_shorthand`.
- PDFs: `pdf_article.py` keeps the body font only. Emailed PDFs wait in a draft release ("PDF inbox", private) and are
  deleted after the episode is made; `clean-storage.yml` sweeps leftovers each Sunday. Don't use git blobs for private
  files: GitHub keeps them, readable by id, even after they are unlinked.
- Storage: Reading List keeps 60 episodes or 350 MB; Money Stuff keeps 5 (`KEEP_EPISODES` in `update_rss.py`).

## Standing choices
- Footnotes stay in, read at the end. Captions, ads, subscribe/upgrade pitches, puzzles and link lists come out.
- Subscriber-only previews are skipped when the free part is under about 1,000 words.
- Clean-up is by rules, not by rewriting with AI.
- Chime, then about 3 seconds before the voice; 5 seconds of silence at the end.

## Making a change
1. Reproduce: `ARTICLE_PAYLOAD='{"subject":..,"date":..,"text":..}' DRY_RUN=1 python3 articles/process_article.py`.
2. Prefer a general rule to a one-off. Never drop real article text to catch a little junk.
3. Compare before and after on every recent email from `daily_review.py 168`; only the intended lines should change.
4. Commit to `main`. Changes apply from the next episode.
