/**
 * Namrex Weather: weekly copy of the site's backups to your own Google Drive.
 *
 * This runs in YOUR Google account (script.google.com), so GitHub never gets access to your Drive. Each week it
 * fetches the latest "backup-..." release from GitHub (the whole published site and its data) and the site's code,
 * and saves them in a Drive folder called "Namrex Weather backups". Old copies are tidied the same way as on GitHub:
 * the last 8 weeks are kept, plus the first copy of each month for good.
 *
 * Set up once (on a computer is easiest):
 *   1. Go to https://script.google.com, signed in to the Google account whose Drive you want to use.
 *   2. New project. Delete what's there, paste in this whole file, and save (name it "Namrex backup").
 *   3. In the function list at the top choose "setup", then press Run. Allow the permissions it asks for
 *      (Drive, and connecting to outside websites). It makes the first copy and sets up the weekly run.
 * To stop it: Triggers (the clock icon on the left) > delete the trigger.
 */
const REPO = "namrex83/downs-rain";
const FOLDER = "Namrex Weather backups";

function setup() {
  ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
  // Mondays about 6-7am Queensland time, a few hours after GitHub makes the week's backup
  ScriptApp.newTrigger("copyBackup").timeBased().onWeekDay(ScriptApp.WeekDay.MONDAY).atHour(6).inTimezone("Australia/Brisbane").create();
  copyBackup();
}

function copyBackup() {
  const folder = getFolder_();
  const rels = JSON.parse(UrlFetchApp.fetch(`https://api.github.com/repos/${REPO}/releases?per_page=30`,
    {headers: {Accept: "application/vnd.github+json"}}).getContentText());
  const rel = rels.filter(r => /^backup-\d{4}-\d\d-\d\d$/.test(r.tag_name)).sort((a, b) => b.tag_name.localeCompare(a.tag_name))[0];
  if (!rel) throw new Error("No backup release found on GitHub");
  const day = rel.tag_name.slice(7);
  // the site and its data (one zip, or numbered parts if it has grown large: join them before unzipping)
  for (const a of rel.assets) save_(folder, a.name, a.browser_download_url);
  // the code, as it is on the main branch now
  save_(folder, `namrex-code-${day}.zip`, `https://github.com/${REPO}/archive/refs/heads/main.zip`);
  tidy_(folder);
}

function getFolder_() {
  const it = DriveApp.getFoldersByName(FOLDER);
  return it.hasNext() ? it.next() : DriveApp.createFolder(FOLDER);
}

function save_(folder, name, url) {
  if (folder.getFilesByName(name).hasNext()) return;   // already copied
  const r = UrlFetchApp.fetch(url, {followRedirects: true, muteHttpExceptions: true});
  if (r.getResponseCode() !== 200) throw new Error(`Couldn't download ${name}: ${r.getResponseCode()}`);
  folder.createFile(r.getBlob().setName(name));
}

// keep the last 8 weeks, plus the earliest copy in each month
function tidy_(folder) {
  const byDay = {};
  const files = folder.getFiles();
  while (files.hasNext()) {
    const f = files.next(), m = f.getName().match(/(\d{4}-\d\d-\d\d)/);
    if (m) (byDay[m[1]] = byDay[m[1]] || []).push(f);
  }
  const days = Object.keys(byDay).sort().reverse(), keep = new Set(days.slice(0, 8)), firstOfMonth = {};
  days.slice().sort().forEach(d => { if (!firstOfMonth[d.slice(0, 7)]) firstOfMonth[d.slice(0, 7)] = d; });
  Object.values(firstOfMonth).forEach(d => keep.add(d));
  days.filter(d => !keep.has(d)).forEach(d => byDay[d].forEach(f => f.setTrashed(true)));
}
