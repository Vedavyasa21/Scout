/**
 * Scout - Google Workspace bridge.
 *
 * Deploy this file as a web app with Execute as: Me and Who has access: Anyone.
 * "Anyone" is required because Scout calls the bridge server-side without a
 * Google session; the shared TOKEN below is what protects it. Paste the
 * deployment URL into Scout as SCOUT_GOOGLE_SCRIPT_URL.
 *
 * Shared secret: required. Set TOKEN below and the same value in
 * SCOUT_GOOGLE_SCRIPT_TOKEN. The token is sent in the JSON body, never logged.
 * The script refuses every request while TOKEN is empty, because otherwise anyone
 * holding the deployment URL could read and send mail as you.
 */

var TOKEN = '';

function doPost(e) {
  try {
    var body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
    if (!TOKEN) {
      return json({ ok: false, error: 'Set TOKEN in the Apps Script, then deploy a new version' });
    }
    if (body.token !== TOKEN) {
      return json({ ok: false, error: 'Unauthorized' });
    }
    var action = body.action;
    var result;
    switch (action) {
      case 'gmail_search': result = gmailSearch(body.query, body.max_results); break;
      case 'gmail_read': result = gmailRead(body.thread_id); break;
      case 'gmail_send': result = gmailSend(body.to, body.subject, body.body); break;
      case 'calendar_list': result = calendarList(body.days, body.max_results); break;
      case 'calendar_create': result = calendarCreate(body.title, body.start, body.end, body.description); break;
      case 'calendar_cancel': result = calendarCancel(body.event_id, body.start); break;
      case 'drive_search': result = driveSearch(body.query, body.max_results); break;
      case 'docs_read': result = docsRead(body.document_id); break;
      case 'docs_append': result = docsAppend(body.document_id, body.text); break;
      case 'sheets_read': result = sheetsRead(body.spreadsheet_id, body.range_ || body.range); break;
      case 'sheets_append': result = sheetsAppend(body.spreadsheet_id, body.range_ || body.range, body.values); break;
      case 'ping': result = { service: 'scout-workspace-bridge', status: 'ready' }; break;
      default: throw new Error('Unknown action: ' + action);
    }
    return json({ ok: true, result: result });
  } catch (err) {
    return json({ ok: false, error: String((err && err.message) || err) });
  }
}

function doGet() {
  return json({ ok: true, result: { service: 'scout-workspace-bridge', status: 'ready' } });
}

function json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

// Local time with its offset: Scout reads these out, and UTC would be the wrong hour.
function localTime(date) {
  return Utilities.formatDate(
    date, CalendarApp.getDefaultCalendar().getTimeZone(), "yyyy-MM-dd'T'HH:mm:ssXXX");
}

function limit(value, fallback, max) {
  var n = parseInt(value, 10);
  if (!n || n < 1) n = fallback;
  return Math.min(n, max);
}

// ------------------------------------------------------------------ Gmail

function gmailSearch(query, maxResults) {
  var limitCount = limit(maxResults, 5, 20);
  var threads = GmailApp.search(query || '', 0, limitCount);
  return threads.map(function (thread) {
    var messages = thread.getMessages();
    var last = messages[messages.length - 1];
    return {
      thread_id: thread.getId(),
      subject: last.getSubject(),
      from: last.getFrom(),
      date: localTime(last.getDate()),
      snippet: last.getPlainBody().slice(0, 300),
      unread: thread.isUnread(),
      labels: thread.getLabels().map(function (label) { return label.getName(); })
    };
  });
}

// The newest messages of a conversation, within a budget the model can read.
function gmailRead(threadId) {
  var thread = GmailApp.getThreadById(String(threadId || ''));
  if (!thread) throw new Error('No email with that thread_id; use gmail_search first');
  var all = thread.getMessages();
  var budget = 8000;
  var messages = [];
  for (var i = all.length - 1; i >= 0 && messages.length < 5 && budget > 0; i--) {
    var body = all[i].getPlainBody().replace(/\r/g, '');
    if (i > 0) body = body.replace(/^>.*$/gm, ''); // quotes of the earlier messages
    body = body.replace(/\n\s*\n\s*\n/g, '\n\n').trim();
    messages.unshift({
      from: all[i].getFrom(),
      to: all[i].getTo(),
      date: localTime(all[i].getDate()),
      body: body.slice(0, budget),
      cut: body.length > budget,
      attachments: all[i].getAttachments({ includeInlineImages: false })
        .map(function (file) { return file.getName(); })
    });
    budget -= body.length;
  }
  return {
    subject: thread.getFirstMessageSubject(),
    total_messages: all.length,
    messages: messages
  };
}

function gmailSend(to, subject, body) {
  if (!to || !subject || !body) throw new Error('to, subject and body are required');
  GmailApp.sendEmail(to, subject, body);
  return { sent: true, to: to, subject: subject };
}

// --------------------------------------------------------------- Calendar

function calendarList(days, maxResults) {
  var span = limit(days, 7, 60);
  var limitCount = limit(maxResults, 10, 50);
  var now = new Date();
  var end = new Date(now.getTime() + span * 86400000);
  var events = CalendarApp.getDefaultCalendar().getEvents(now, end);
  return events.slice(0, limitCount).map(function (event) {
    return {
      id: event.getId(),
      title: event.getTitle(),
      start: localTime(event.getStartTime()),
      end: localTime(event.getEndTime()),
      all_day: event.isAllDayEvent(),
      location: event.getLocation(),
      description: event.getDescription().slice(0, 1000)
    };
  });
}

function calendarCreate(title, start, end, description) {
  if (!title || !start || !end) throw new Error('title, start and end are required');
  var startDate = new Date(start);
  var endDate = new Date(end);
  if (isNaN(startDate.getTime()) || isNaN(endDate.getTime())) {
    throw new Error('start and end must be valid ISO 8601 dates');
  }
  if (endDate <= startDate) throw new Error('end must be after start');
  var event = CalendarApp.getDefaultCalendar().createEvent(title, startDate, endDate, {
    description: description || ''
  });
  return {
    created: true,
    id: event.getId(),
    title: event.getTitle(),
    start: localTime(event.getStartTime()),
    end: localTime(event.getEndTime())
  };
}

// All days of a repeating event share one id, so the start picks the day to cancel.
function calendarCancel(eventId, start) {
  var time = new Date(start).getTime();
  if (!eventId || isNaN(time)) throw new Error('event_id and start are required');
  var near = CalendarApp.getDefaultCalendar()
    .getEvents(new Date(time - 60000), new Date(time + 60000));
  var found = near.filter(function (event) {
    return event.getId() === eventId && Math.abs(event.getStartTime().getTime() - time) < 60000;
  })[0];
  if (!found) throw new Error('No such event at that time; use calendar_list first');
  var title = found.getTitle();
  found.deleteEvent();
  return { cancelled: true, title: title, start: localTime(new Date(time)) };
}

// ------------------------------------------------------------------ Drive

function driveSearch(query, maxResults) {
  var limitCount = limit(maxResults, 10, 50);
  var safe = String(query || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'");
  var files = DriveApp.searchFiles("fullText contains '" + safe + "'");
  var results = [];
  while (files.hasNext() && results.length < limitCount) {
    var file = files.next();
    results.push({
      id: file.getId(),
      name: file.getName(),
      mime_type: file.getMimeType(),
      url: file.getUrl(),
      updated: file.getLastUpdated().toISOString()
    });
  }
  return results;
}

// ------------------------------------------------------------------- Docs

function docsRead(documentId) {
  var doc = DocumentApp.openById(documentId);
  return { document_id: documentId, title: doc.getName(), text: doc.getBody().getText() };
}

function docsAppend(documentId, text) {
  if (!text) throw new Error('text is required');
  var doc = DocumentApp.openById(documentId);
  doc.getBody().appendParagraph(text);
  doc.saveAndClose();
  return { appended: true, document_id: documentId };
}

// ----------------------------------------------------------------- Sheets

function sheetsRead(spreadsheetId, rangeText) {
  var spreadsheet = SpreadsheetApp.openById(spreadsheetId);
  var text = String(rangeText || 'Sheet1');
  var parts = text.split('!');
  var named = spreadsheet.getSheetByName(parts[0]);
  var sheet = parts.length > 1 ? named : named || spreadsheet.getSheets()[0];
  if (!sheet) throw new Error('Sheet not found: ' + parts[0]);
  var a1 = parts.length > 1
    ? parts[1]
    : (!named && (/^[A-Za-z]{1,3}[0-9]+$/.test(text) || text.indexOf(':') >= 0) ? text : 'A1:Z100');
  var range = sheet.getRange(a1);
  return {
    spreadsheet_id: spreadsheetId,
    sheet: sheet.getName(),
    range: range.getA1Notation(),
    values: range.getDisplayValues()
  };
}

function sheetsAppend(spreadsheetId, rangeText, values) {
  if (!values || !values.length) throw new Error('values must contain at least one row');
  var spreadsheet = SpreadsheetApp.openById(spreadsheetId);
  var name = String(rangeText || 'Sheet1').split('!')[0];
  var sheet = spreadsheet.getSheetByName(name) || spreadsheet.getSheets()[0];
  var width = 0;
  values.forEach(function (row) { width = Math.max(width, row.length); });
  if (width === 0) throw new Error('values rows cannot be empty');
  var padded = values.map(function (row) {
    var copy = row.slice();
    while (copy.length < width) copy.push('');
    return copy;
  });
  sheet
    .getRange(sheet.getLastRow() + 1, 1, padded.length, width)
    .setValues(padded);
  return { appended: true, rows: padded.length, sheet: sheet.getName() };
}
