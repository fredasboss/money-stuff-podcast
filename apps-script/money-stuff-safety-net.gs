

/* ---- Safety net (added Dec 2026) ----------------------------------------
 * GitHub occasionally accepts a newsletter (response 204) but never builds the
 * episode. Every 10 minutes this checks that each Money Stuff sent in the last
 * two days is actually in the feed. If one is still missing an hour after the
 * email arrived, it removes the "money-stuff-processed" label so that
 * checkForNewNewsletter sends it again on its next run (at most 3 times).
 * Run setUpMoneyStuffSafetyNet() once to start it. Appended to the end of the
 * Money Stuff Podcast Apps Script (evaneason@gmail.com); uses its SEARCH_QUERY.
 * Note: a newsletter moved to Trash is invisible to it.
 */
const MS_FEED_URL = 'https://fredasboss.github.io/money-stuff-podcast/feed.xml';
const MS_PROCESSED_LABEL = 'money-stuff-processed';

function checkMoneyStuffArrived() {
  const label = GmailApp.getUserLabelByName(MS_PROCESSED_LABEL);
  if (!label) return;
  // Search like checkForNewNewsletter does, then read labels directly (label search can lag)
  const threads = GmailApp.search(SEARCH_QUERY + ' newer_than:2d', 0, 10).filter(function (t) {
    return t.getLabels().some(function (l) { return l.getName() === MS_PROCESSED_LABEL; });
  });
  if (!threads.length) { Logger.log('No newsletters sent in the last 2 days.'); return; }

  const res = UrlFetchApp.fetch(MS_FEED_URL + '?check=' + Date.now(), { muteHttpExceptions: true });
  if (res.getResponseCode() !== 200) { Logger.log('Feed not reachable (' + res.getResponseCode() + '); will check again.'); return; }
  const norm = function (s) {
    return String(s).toLowerCase().replace(/&[a-z0-9#]+;/g, '').replace(/[^a-z0-9]/g, '');
  };
  const feed = norm(res.getContentText());

  const props = PropertiesService.getScriptProperties();
  const resends = JSON.parse(props.getProperty('MS_RESENDS') || '{}');
  const now = Date.now();

  threads.forEach(function (thread) {
    const msg = thread.getMessages()[thread.getMessageCount() - 1];
    const subject = msg.getSubject();
    if (!/money stuff/i.test(subject)) return;
    const ageMin = (now - msg.getDate().getTime()) / 60000;
    if (ageMin < 60) return;                        // give the normal build time to finish
    if (feed.indexOf(norm(subject)) !== -1) return; // the episode is in the feed
    const id = msg.getId();
    if ((resends[id] || 0) >= 3) return;            // tried enough; leave it
    resends[id] = (resends[id] || 0) + 1;
    thread.removeLabel(label);                      // checkForNewNewsletter will send it again
    Logger.log('Not in feed after ' + Math.round(ageMin) + ' min, re-sending (' + resends[id] + '/3): ' + subject);
  });
  props.setProperty('MS_RESENDS', JSON.stringify(resends));
  Logger.log('Checked ' + threads.length + ' sent newsletter(s) against the feed.');
}

function setUpMoneyStuffSafetyNet() {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'checkMoneyStuffArrived') ScriptApp.deleteTrigger(t);
  });
  ScriptApp.newTrigger('checkMoneyStuffArrived').timeBased().everyMinutes(10).create();
}
