/**
 * Articles → Podcast
 * Runs in the evaneasonpod@gmail.com account.
 *
 * Anything emailed to evaneasonpod@gmail.com becomes an episode
 * in your "Evan's Reading List" feed. You can send:
 *   - a forwarded email (newsletter, article someone sent you)
 *   - pasted article text
 *   - just a link to an article (works when the page isn't behind a paywall)
 *   - a .txt or .pdf attachment (sent whole to a private holding area, and deleted after the episode is made)
 *   - a link to a PDF
 * DealBook, Axios Markets/Macro, The Race and Prime Tire are auto-forwarded here from
 * evaneason@gmail.com by a Gmail filter.
 */

// GitHub token (kept in Project Settings > Script Properties as GITHUB_TOKEN)
const ARTICLES_GITHUB_TOKEN = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
const ARTICLES_REPO = 'fredasboss/money-stuff-podcast';
const ARTICLES_DONE_LABEL = 'Podcast/Done';
const ARTICLES_FAILED_LABEL = 'Podcast/Failed';
const ARTICLES_NOTIFY = 'evaneason@gmail.com';   // who hears about an email that can't be converted
const ARTICLES_MAX_CHARS = 90000;                // about 90 minutes of audio
const ARTICLES_MAX_TRIES = 3;

function checkForArticles() {
  const done = GmailApp.getUserLabelByName(ARTICLES_DONE_LABEL) || GmailApp.createLabel(ARTICLES_DONE_LABEL);
  const failed = GmailApp.getUserLabelByName(ARTICLES_FAILED_LABEL) || GmailApp.createLabel(ARTICLES_FAILED_LABEL);

  // Remember which emails were already handled (and failed tries), so nothing is read twice
  const props = PropertiesService.getScriptProperties();
  const seen = JSON.parse(props.getProperty('ARTICLES_SEEN') || '[]');
  const tries = JSON.parse(props.getProperty('ARTICLES_TRIES') || '{}');
  const save = function () {
    props.setProperty('ARTICLES_SEEN', JSON.stringify(seen.slice(-300)));
    props.setProperty('ARTICLES_TRIES', JSON.stringify(tries));
  };

  const threads = GmailApp.search('in:inbox newer_than:7d -from:google.com', 0, 30);

  threads.forEach(function (thread) {
    let allHandled = true;
    thread.getMessages().forEach(function (msg) {
      const id = msg.getId();
      if (seen.indexOf(id) !== -1) return;

      let text = msg.getPlainBody() || '';
      const pdfs = [];
      msg.getAttachments().forEach(function (att) {
        if (/\.(txt|md)$/i.test(att.getName()) || att.getContentType() === 'text/plain') {
          text += '\n\n' + att.getDataAsString();
        } else if (/\.pdf$/i.test(att.getName()) || att.getContentType() === 'application/pdf') {
          let plain = '';
          try {
            plain = pdfToText_(att.copyBlob());
          } catch (e) {
            Logger.log('Could not read PDF "' + att.getName() + '": ' + e);
          }
          try {
            const pdf = { name: att.getName(), asset: holdFile_(att.copyBlob().getBytes(), 'application/pdf') };
            if (plain) pdf.text_asset = holdFile_(Utilities.newBlob(plain).getBytes(), 'text/plain');
            pdfs.push(pdf);
          } catch (e) {
            Logger.log('Could not upload PDF "' + att.getName() + '", sending its text instead: ' + e);
            text += '\n\n' + plain;
          }
        }
      });
      // Drop tracking links to keep the message small (GitHub refuses very large ones),
      // unless the email is basically just a link to an article.
      const noLinks = text.replace(/<?https?:\/\/[^\s>]+>?/g, '');
      if (noLinks.split(/\s+/).filter(String).length >= 80) text = noLinks;
      if (text.length > ARTICLES_MAX_CHARS) text = text.substring(0, ARTICLES_MAX_CHARS);

      let ok = false;
      try {
        const payload = { subject: msg.getSubject(), date: msg.getDate().toISOString(), text: text };
        const notes = footnotesFromHtml_(msg.getBody());
        if (notes.length) payload.footnotes = notes;
        if (pdfs.length) payload.pdfs = pdfs;
        ok = sendArticleToGitHub_(payload);
      } catch (e) {
        Logger.log('Error sending "' + msg.getSubject() + '": ' + e);
      }

      if (ok) {
        seen.push(id);
        save();
        msg.markRead();
        thread.addLabel(done);
      } else {
        tries[id] = (tries[id] || 0) + 1;
        if (tries[id] >= ARTICLES_MAX_TRIES) {
          seen.push(id);
          delete tries[id];
          save();
          thread.addLabel(failed);
          MailApp.sendEmail(ARTICLES_NOTIFY,
            'Podcast: could not convert "' + msg.getSubject() + '"',
            'The email "' + msg.getSubject() + '" (received ' + msg.getDate() + ') could not be sent ' +
            'to GitHub after ' + ARTICLES_MAX_TRIES + ' tries, so it has no episode. It is labeled ' +
            ARTICLES_FAILED_LABEL + ' in evaneasonpod@gmail.com.');
        } else {
          save();
          allHandled = false;   // will try again on the next run
        }
      }
    });
    if (allHandled) thread.moveToArchive();
  });

}

// Substack leaves footnotes out of the plain-text copy of an email, so read them from the formatted one.
function footnotesFromHtml_(html) {
  const notes = [];
  let total = 0;
  try {
    (html || '').split(/<div[^>]*class="footnote"[^>]*>/i).slice(1).forEach(function (part) {
      const number = (part.match(/class="footnote-number"[^>]*>\s*(\d{1,3})/i) || [])[1];
      const at = part.search(/class="footnote-content"/i);
      if (!number || at === -1) return;
      const rest = part.substring(part.indexOf('>', at) + 1);
      const end = rest.indexOf('</div>');
      const text = (end === -1 ? rest : rest.substring(0, end))
        .replace(/<\/(p|li|blockquote)>|<br[^>]*>/gi, '\n\n')
        .replace(/<[^>]+>/g, '')
        .replace(/&#(\d+);/g, function (m, n) { return String.fromCodePoint(Number(n)); })
        .replace(/&#x([0-9a-f]+);/gi, function (m, n) { return String.fromCodePoint(parseInt(n, 16)); })
        .replace(/&nbsp;/g, ' ').replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&')
        .trim();
      total += text.length;
      if (text && total < 20000) notes.push({ n: Number(number), text: text });
    });
  } catch (e) {
    Logger.log('Could not read footnotes: ' + e);
  }
  return notes;
}

// The holding area for PDFs is a draft release, which only the project's owner can see.
function holdingArea_() {
  const api = 'https://api.github.com/repos/' + ARTICLES_REPO + '/releases';
  const headers = { Authorization: 'Bearer ' + ARTICLES_GITHUB_TOKEN, Accept: 'application/vnd.github+json' };
  const list = UrlFetchApp.fetch(api + '?per_page=100', { headers: headers, muteHttpExceptions: true });
  if (list.getResponseCode() === 200) {
    const found = JSON.parse(list.getContentText()).filter(function (r) { return r.draft && r.name === 'PDF inbox'; })[0];
    if (found) return found.id;
  }
  const made = UrlFetchApp.fetch(api, {
    method: 'post', contentType: 'application/json', headers: headers, muteHttpExceptions: true,
    payload: JSON.stringify({ tag_name: 'pdf-inbox', name: 'PDF inbox', draft: true,
                              body: 'Private holding area for emailed PDFs. Files are deleted after use.' })
  });
  if (made.getResponseCode() !== 201) {
    throw new Error('GitHub answered ' + made.getResponseCode() + ': ' + made.getContentText().substring(0, 200));
  }
  return JSON.parse(made.getContentText()).id;
}

// Put a file in the holding area and return its id for the episode maker to pick up (and then delete).
function holdFile_(bytes, type) {
  const res = UrlFetchApp.fetch('https://uploads.github.com/repos/' + ARTICLES_REPO + '/releases/' + holdingArea_() +
                                '/assets?name=' + Utilities.getUuid() + (type === 'application/pdf' ? '.pdf' : '.txt'), {
    method: 'post',
    contentType: type,
    headers: { Authorization: 'Bearer ' + ARTICLES_GITHUB_TOKEN, Accept: 'application/vnd.github+json' },
    payload: bytes,
    muteHttpExceptions: true
  });
  if (res.getResponseCode() !== 201) {
    throw new Error('GitHub answered ' + res.getResponseCode() + ': ' + res.getContentText().substring(0, 200));
  }
  return JSON.parse(res.getContentText()).id;
}

/** Run by hand: sends the newest emailed PDF (spam included) through the whole process without making an episode. */
function testPdfEndToEnd() {
  const isPdf = function (a) { return /\.pdf$/i.test(a.getName()); };
  const t = GmailApp.search('in:anywhere has:attachment filename:pdf', 0, 1)[0];
  const att = t.getMessages().map(function (m) { return m.getAttachments().filter(isPdf); })
    .reduce(function (a, b) { return a.concat(b); }, [])[0];
  const pdf = { name: att.getName(), asset: holdFile_(att.copyBlob().getBytes(), 'application/pdf') };
  Logger.log('Uploaded ' + att.getName() + ' (' + att.getSize() + ' bytes) as ' + pdf.asset);
  Logger.log('Sent: ' + sendArticleToGitHub_({ subject: '', text: '', date: new Date().toISOString(), test: true, pdfs: [pdf] }));
}

function sendArticleToGitHub_(payload) {
  const res = UrlFetchApp.fetch('https://api.github.com/repos/' + ARTICLES_REPO + '/dispatches', {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + ARTICLES_GITHUB_TOKEN,
      Accept: 'application/vnd.github+json'
    },
    payload: JSON.stringify({ event_type: 'new_article', client_payload: payload }),
    muteHttpExceptions: true
  });
  Logger.log('GitHub answered ' + res.getResponseCode() + ' for: ' + payload.subject +
             (res.getResponseCode() === 204 ? '' : ' -- ' + res.getContentText().substring(0, 200)));
  return res.getResponseCode() === 204;
}

/** Run this once by hand to make the script check every 10 minutes. */
function setUpArticleTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'checkForArticles') ScriptApp.deleteTrigger(t);
  });
  ScriptApp.newTrigger('checkForArticles').timeBased().everyMinutes(10).create();

  // Skip whatever is already in the inbox (e.g. Google's welcome emails)
  const ids = [];
  GmailApp.search('in:inbox', 0, 100).forEach(function (t) {
    t.getMessages().forEach(function (m) { ids.push(m.getId()); });
  });
  PropertiesService.getScriptProperties().setProperty('ARTICLES_SEEN', JSON.stringify(ids));
}

/** Run once by hand: archive emails that were already turned into episodes. */
function archiveDoneEmails() {
  GmailApp.search('in:inbox label:podcast-done', 0, 100).forEach(function (t) { t.moveToArchive(); });
}

/**
 * Pull the text out of a PDF by letting Google Drive convert it to a Google Doc
 * (with OCR for scanned pages), reading the Doc, then deleting it.
 * Needs the "Drive API" service turned on (Services + in the editor).
 */
function pdfToText_(blob) {
  const file = Drive.Files.create(
    { name: 'podcast-pdf-' + Date.now(), mimeType: MimeType.GOOGLE_DOCS }, blob, { ocrLanguage: 'en' });
  try {
    return DocumentApp.openById(file.id).getBody().getText();
  } finally {
    Drive.Files.remove(file.id);
  }
}

/** Run by hand to check PDF reading on the newest PDF in this inbox (sends nothing). */
function testPdfReading() {
  const t = GmailApp.search('has:attachment filename:pdf', 0, 1)[0];
  if (!t) Logger.log('No email with a PDF found; testing with a sample PDF instead.');
  const att = !t ? UrlFetchApp.fetch('https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf').getBlob().setName('sample.pdf') : t.getMessages().map(function (m) { return m.getAttachments(); })
    .reduce(function (a, b) { return a.concat(b); }, [])
    .filter(function (a) { return /\.pdf$/i.test(a.getName()) || a.getContentType() === 'application/pdf'; })[0];
  const text = pdfToText_(att.copyBlob());
  Logger.log('"' + att.getName() + '" from "' + (t ? t.getFirstMessageSubject() : 'sample') + '": ' + text.length +
             ' characters. Starts: ' + text.substring(0, 300).replace(/\s+/g, ' '));
}
