const REPO_OWNER = 'PuddingTower';
const REPO_NAME = 'bili-nightwatch';
const ENQUEUE_EVENT = 'bili-nightwatch-enqueue';
const REPORT_EVENT = 'bili-nightwatch-report';

const INBOX_DOC_TITLE = 'BiliNightWatch_Inbox';
const INBOX_START_MARKER = '=== 待看投递区（在此行下方粘贴链接） ===';
const INBOX_END_MARKER = '=== 已投递记录（云端自动归档，请勿删除此分隔线） ===';

const REPORT_DOC_PREFIX = 'BiliNightWatch_Report_';
const SECRET_RE = /(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{30,}|SESSDATA=[A-Za-z0-9%]{16,})/;
const TARGET_DETECT_RE = /(BV[0-9A-Za-z]{10}|bilibili\.com\/|b23\.tv\/|uid\s*[:：]\s*\d+)/i;

function setupNightWatch() {
  bootstrapTokenFromDrive();
  const inboxUrl = ensureInboxDoc();
  installNightWatchTrigger();
  Logger.log('[setupNightWatch] All ready! Inbox Doc: ' + inboxUrl);
}

function bootstrapTokenFromDrive() {
  const props = PropertiesService.getScriptProperties();
  let token = props.getProperty('GITHUB_TOKEN') || '';

  if (!token) {
    let file = null;
    const folders = DriveApp.getFoldersByName('project_TrendTradingBacktest');
    while (folders.hasNext() && !file) {
      const it = folders.next().getFilesByName('github_token_trend_trading_backtest.json');
      if (it.hasNext()) file = it.next();
    }
    if (!file) {
      const it = DriveApp.getFilesByName('github_token_trend_trading_backtest.json');
      if (it.hasNext()) file = it.next();
    }
    if (!file) {
      throw new Error('Could not find github_token_trend_trading_backtest.json in Google Drive.');
    }
    const cred = JSON.parse(file.getBlob().getDataAsString('UTF-8'));
    token = String(cred.token || cred.github_token || cred.pat || '').trim();
  }

  if (!token) {
    throw new Error('GitHub token is empty.');
  }

  const res = UrlFetchApp.fetch(`https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}`, {
    method: 'get',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'BiliNightWatchOrchestrator/1.1',
    },
    muteHttpExceptions: true,
  });
  if (res.getResponseCode() !== 200) {
    throw new Error('GitHub token verification failed on ' + REPO_NAME + ': HTTP ' + res.getResponseCode());
  }
  const repo = JSON.parse(res.getContentText());
  if (!repo.permissions || !repo.permissions.push) {
    throw new Error('GitHub token lacks push permission on ' + REPO_OWNER + '/' + REPO_NAME);
  }

  props.setProperty('GITHUB_TOKEN', token);
  Logger.log('[bootstrapToken] Verified push permission on ' + REPO_OWNER + '/' + REPO_NAME);
}

function ensureInboxDoc() {
  const props = PropertiesService.getScriptProperties();
  let docId = props.getProperty('INBOX_DOC_ID') || '';
  let doc = null;

  if (docId) {
    try {
      doc = DocumentApp.openById(docId);
    } catch (_) {
      doc = null;
    }
  }

  if (!doc) {
    const it = DriveApp.getFilesByName(INBOX_DOC_TITLE);
    while (it.hasNext()) {
      const f = it.next();
      if (!f.isTrashed() && f.getMimeType() === MimeType.GOOGLE_DOCS) {
        doc = DocumentApp.openById(f.getId());
        break;
      }
    }
  }

  if (!doc) {
    doc = DocumentApp.create(INBOX_DOC_TITLE);
    const body = doc.getBody();
    body.setText(
      [
        '📌 B站云端夜巡 · 睡前待看投递箱 (BiliNightWatch_Inbox)',
        '用法说明：',
        '1. 睡前在下方【待看投递区】粘贴你想让 Gemini Task (Carbon) 看的 B 站链接、BV 号、合集链接、b23.tv 短链，或 uid:UP主ID:latest=5。',
        '2. 可选单独写一行「分析要求：...」（例如：分析要求：逐集提取核心论点、图表关键数字与实操步骤）。',
        '3. 贴完直接锁屏睡觉即可——云端每 5 分钟自动收单压制高清全模态视频包，Gemini 每小时自动逐集精看并同步到阅览室：https://puddingtower.github.io/bili-nightwatch/',
        '',
        INBOX_START_MARKER,
        '',
        '',
        INBOX_END_MARKER,
        '（此处将自动记录每次已提单的链接与时间）',
      ].join('\n')
    );
    doc.saveAndClose();
  }

  props.setProperty('INBOX_DOC_ID', doc.getId());
  const url = 'https://docs.google.com/document/d/' + doc.getId() + '/edit';
  Logger.log('[ensureInboxDoc] Ready: ' + url);
  return url;
}

function installNightWatchTrigger() {
  const triggers = ScriptApp.getProjectTriggers();
  for (const t of triggers) {
    if (t.getHandlerFunction() === 'runNightWatchTick') {
      ScriptApp.deleteTrigger(t);
    }
  }
  ScriptApp.newTrigger('runNightWatchTick')
    .timeBased()
    .everyMinutes(5)
    .create();
  Logger.log('[installTrigger] Installed 5-minute trigger for runNightWatchTick.');
}

function sha256Hex(str) {
  const bytes = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, str, Utilities.Charset.UTF_8);
  return bytes.map((b) => ('0' + ((b + 256) % 256).toString(16)).slice(-2)).join('');
}

function dispatchToGitHub(token, eventType, clientPayload) {
  const url = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/dispatches`;
  const resp = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'BiliNightWatchOrchestrator/1.1',
    },
    payload: JSON.stringify({
      event_type: eventType,
      client_payload: clientPayload,
    }),
    muteHttpExceptions: true,
  });
  const code = resp.getResponseCode();
  if (code !== 204) {
    throw new Error('GitHub dispatch (' + eventType + ') failed: HTTP ' + code + ' ' + resp.getContentText().slice(0, 300));
  }
}

function extractJsonValue(rawText) {
  let text = String(rawText || '')
    .replace(/^\uFEFF/, '')
    .replace(/[\u200B-\u200D\uFEFF]/g, '')
    .trim();
  const fenceMatch = text.match(/```(?:json)?\s*([\s\S]*?)```/i);
  if (fenceMatch) {
    text = fenceMatch[1].trim();
  }
  const objStart = text.indexOf('{');
  const arrStart = text.indexOf('[');
  let start = -1;
  let end = -1;
  if (arrStart !== -1 && (objStart === -1 || arrStart < objStart)) {
    start = arrStart;
    end = text.lastIndexOf(']');
  } else if (objStart !== -1) {
    start = objStart;
    end = text.lastIndexOf('}');
  }
  if (start === -1 || end === -1 || end <= start) {
    throw new Error('No JSON object/array found in report Doc.');
  }
  const slice = text.slice(start, end + 1);
  try {
    return JSON.parse(slice);
  } catch (firstErr) {
    // Fallback for Google Docs Markdown escape artifacts (e.g. \_ or smart quotes around keys)
    const repaired = slice
      .replace(/\\_/g, '_')
      .replace(/\\\[/g, '[')
      .replace(/\\\]/g, ']');
    return JSON.parse(repaired);
  }
}

function compressItemsB64(items) {
  const canonical = JSON.stringify({ items: items });
  const gzBlob = Utilities.gzip(Utilities.newBlob(canonical, 'application/json', 'reports.json'));
  return Utilities.base64Encode(gzBlob.getBytes());
}

function pollInboxAndEnqueue(token, props) {
  const docId = props.getProperty('INBOX_DOC_ID');
  if (!docId) return;

  const doc = DocumentApp.openById(docId);
  const body = doc.getBody();
  const fullText = body.getText();

  const sIdx = fullText.indexOf(INBOX_START_MARKER);
  const eIdx = fullText.indexOf(INBOX_END_MARKER);
  if (sIdx === -1 || eIdx === -1 || eIdx <= sIdx) {
    Logger.log('[inbox] Markers missing in BiliNightWatch_Inbox; skipping.');
    return;
  }

  const pendingZone = fullText.slice(sIdx + INBOX_START_MARKER.length, eIdx).trim();
  if (!pendingZone || !TARGET_DETECT_RE.test(pendingZone)) {
    Logger.log('[inbox] No new Bilibili links in pending zone.');
    return;
  }
  if (SECRET_RE.test(pendingZone)) {
    throw new Error('[security] Secret token detected in Inbox pending zone; refusing to dispatch.');
  }

  const focusLines = [];
  const lines = pendingZone.split(/\r?\n/);
  for (const line of lines) {
    const m = line.trim().match(/^(?:分析要求|分析重点|关注重点|重点关注|focus|prompt)\s*[:：]\s*(.+)$/i);
    if (m) focusLines.push(m[1].trim());
  }
  const focus = focusLines.join('；');

  const stamp = Utilities.formatDate(new Date(), 'Asia/Shanghai', 'yyyy-MM-dd HH:mm:ss');
  dispatchToGitHub(token, ENQUEUE_EVENT, {
    targets: pendingZone,
    focus: focus,
    batch_title: '云端投递 ' + stamp,
  });

  const beforeStart = fullText.slice(0, sIdx + INBOX_START_MARKER.length);
  const afterEnd = fullText.slice(eIdx + INBOX_END_MARKER.length);
  const compactLog = pendingZone.replace(/\s+/g, ' ').slice(0, 260);
  const updatedFull =
    beforeStart +
    '\n\n\n' +
    INBOX_END_MARKER +
    `\n[${stamp} ✅ 已提单云端压片] ${compactLog}` +
    afterEnd;

  body.setText(updatedFull);
  doc.saveAndClose();
  Logger.log('[inbox] Dispatched new targets from BiliNightWatch_Inbox -> HTTP 204');
}

function harvestGeminiReportDocs(token, props) {
  let stateMap = {};
  try {
    stateMap = JSON.parse(props.getProperty('DISPATCHED_DOCS_JSON') || '{}');
  } catch (_) {
    stateMap = {};
  }

  const query = `mimeType = 'application/vnd.google-apps.document' and title contains '${REPORT_DOC_PREFIX}' and trashed = false`;
  const it = DriveApp.searchFiles(query);
  const candidates = [];
  while (it.hasNext()) {
    const f = it.next();
    if (f.getName().indexOf(REPORT_DOC_PREFIX) === 0) {
      candidates.push(f);
    }
  }

  if (candidates.length === 0) {
    Logger.log('[harvest] No BiliNightWatch_Report_* docs found yet.');
    return;
  }

  candidates.sort((a, b) => b.getLastUpdated().getTime() - a.getLastUpdated().getTime());

  const parsedEntries = [];
  for (const f of candidates.slice(0, 40)) {
    const fId = f.getId();
    const fName = f.getName();
    const rawBody = DocumentApp.openById(fId).getBody().getText();
    if (!rawBody || !rawBody.trim()) continue;
    if (SECRET_RE.test(rawBody)) {
      Logger.log('[security] Skipping doc with secret-like pattern: ' + fName);
      continue;
    }

    const hash = sha256Hex(rawBody.trim());
    if (stateMap[fId] === hash) {
      continue;
    }

    try {
      const parsed = extractJsonValue(rawBody);
      const items = Array.isArray(parsed)
        ? parsed
        : (parsed && Array.isArray(parsed.items) ? parsed.items : (parsed && typeof parsed === 'object' ? [parsed] : []));
      if (items.length > 0) {
        parsedEntries.push({ id: fId, hash: hash, name: fName, items: items });
      }
    } catch (e) {
      Logger.log('[harvest] Skipping unparseable doc ' + fName + ': ' + e);
    }
  }

  if (parsedEntries.length === 0) {
    Logger.log('[harvest] All report docs already synced.');
    return;
  }

  // Send at most 1 batch per 5-minute tick (up to 44KB compressed, ~4-6 reports/tick)
  // so GitHub Actions concurrency queue NEVER drops overlapping dispatches.
  const curItems = [];
  const curDocs = [];

  for (const entry of parsedEntries) {
    const trialItems = curItems.concat(entry.items);
    const trialB64 = compressItemsB64(trialItems);
    if (curItems.length > 0 && trialB64.length > 44000) {
      break;
    }
    if (trialB64.length > 56000) {
      Logger.log('[harvest] Skipping oversized single doc ' + entry.name + ' (' + trialB64.length + 'B)');
      continue;
    }
    curItems.push.apply(curItems, entry.items);
    curDocs.push(entry);
  }

  if (curItems.length === 0) {
    Logger.log('[harvest] No dispatchable report items.');
    return;
  }

  const gzB64 = compressItemsB64(curItems);
  dispatchToGitHub(token, REPORT_EVENT, {
    count: curItems.length,
    reports_gz_b64: gzB64,
  });
  for (const d of curDocs) {
    stateMap[d.id] = d.hash;
    Logger.log('[harvest] Synced ' + d.name + ' (' + d.hash.slice(0, 10) + ')');
  }
  Logger.log('[harvest] Dispatched ' + curItems.length + ' item(s), gz_b64=' + gzB64.length + 'B (remaining=' + (parsedEntries.length - curDocs.length) + ') -> HTTP 204');

  const keys = Object.keys(stateMap);
  if (keys.length > 240) {
    const trimmed = {};
    for (const k of keys.slice(keys.length - 240)) trimmed[k] = stateMap[k];
    stateMap = trimmed;
  }
  props.setProperty('DISPATCHED_DOCS_JSON', JSON.stringify(stateMap));
}

function resetHarvestState() {
  PropertiesService.getScriptProperties().deleteProperty('DISPATCHED_DOCS_JSON');
  Logger.log('[resetHarvestState] Cleared DISPATCHED_DOCS_JSON; next ticks will re-sync all report docs.');
}

function runNightWatchTick() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) {
    Logger.log('[tick] Another tick is in progress; skipping.');
    return;
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const token = props.getProperty('GITHUB_TOKEN');
    if (!token) {
      throw new Error('GITHUB_TOKEN missing. Run setupNightWatch() or configure GITHUB_TOKEN in Project Settings.');
    }
    try {
      pollInboxAndEnqueue(token, props);
    } catch (e) {
      Logger.log('[inbox ERROR] ' + e);
    }
    try {
      harvestGeminiReportDocs(token, props);
    } catch (e) {
      Logger.log('[harvest ERROR] ' + e);
    }
  } finally {
    lock.releaseLock();
  }
}
