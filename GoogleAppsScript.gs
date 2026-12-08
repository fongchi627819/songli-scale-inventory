const INVENTORY_TABLES = {
  suppliers: {
    sheet: '廠商',
    headers: ['編號', '廠商名稱', '聯絡人', '電話', 'Email', '地址', '備註', '統一編號'],
  },
  customers: {
    sheet: '客戶',
    headers: ['編號', '公司抬頭', '統一編號', '聯絡人', '電話', 'Email', '分公司出貨地址', '備註'],
  },
  products: {
    sheet: '商品型號',
    headers: ['編號', '品名／分類', '廠牌', '型號', '規格', '備註'],
  },
  units: {
    sheet: '單台庫存',
    headers: ['編號', '商品編號', 'S/N', '狀態', '進貨日期', '廠商編號', '未稅成本', '稅額', '含稅成本', '出貨日期', '客戶', '未稅售價', '銷項稅額', '含稅售價'],
  },
  movements: {
    sheet: '進出貨紀錄',
    headers: ['編號', '類型', '日期', '商品編號', '設備編號', '廠商編號', '對象', '未稅金額', '稅額', '含稅金額', '備註'],
  },
  prices: {
    sheet: '價格歷史',
    headers: ['編號', '日期', '商品編號', '廠商編號', '設備編號', '類型', '未稅金額', '稅額', '含稅金額'],
  },
};

function setupInventorySheets() {
  const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  if (!spreadsheet) throw new Error('請從 Google 試算表的「擴充功能 → Apps Script」開啟這個專案。');
  Object.keys(INVENTORY_TABLES).forEach((key) => {
    const definition = INVENTORY_TABLES[key];
    let sheet = spreadsheet.getSheetByName(definition.sheet);
    if (!sheet) sheet = spreadsheet.insertSheet(definition.sheet);
    if (sheet.getLastRow() === 0) {
      sheet.getRange(1, 1, 1, definition.headers.length).setValues([definition.headers]);
      sheet.setFrozenRows(1);
    } else if (sheet.getLastColumn() < definition.headers.length) {
      const missing = definition.headers.slice(sheet.getLastColumn());
      sheet.getRange(1, sheet.getLastColumn() + 1, 1, missing.length).setValues([missing]);
    }
  });

  const properties = PropertiesService.getScriptProperties();
  let token = properties.getProperty('INVENTORY_API_TOKEN');
  if (!token) {
    token = Utilities.getUuid().replace(/-/g, '') + Utilities.getUuid().replace(/-/g, '');
    properties.setProperty('INVENTORY_API_TOKEN', token);
    Logger.log('請複製這組 API Token 到 Streamlit Secrets 的 SHEETS_API_TOKEN：' + token);
  } else {
    Logger.log('API Token 已存在；如需重新查看，請執行 showInventoryToken。');
  }
  installInventoryEditTrigger();
  Logger.log('庫存試算表分頁已準備完成。');
}

// Installable trigger can use the script services needed to update the revision.
function installInventoryEditTrigger() {
  const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  if (!spreadsheet) throw new Error('無法找到綁定的庫存試算表。');
  ScriptApp.getProjectTriggers().forEach((trigger) => {
    if (trigger.getHandlerFunction() === 'handleInventoryEdit') {
      ScriptApp.deleteTrigger(trigger);
    }
  });
  ScriptApp.newTrigger('handleInventoryEdit').forSpreadsheet(spreadsheet).onEdit().create();
}

// Streamlit caches the Google Sheets snapshot by revision. Manual edits do not
// pass through saveSnapshot(), so advance the revision when table data changes.
// Script writes do not fire edit triggers, so website saves only increment once.
function handleInventoryEdit(event) {
  if (!event || !event.range) return;
  const sheet = event.range.getSheet();
  const isInventorySheet = Object.keys(INVENTORY_TABLES).some((key) =>
    INVENTORY_TABLES[key].sheet === sheet.getName()
  );
  if (!isInventorySheet || event.range.getLastRow() < 2) return;

  const lock = LockService.getScriptLock();
  lock.waitLock(10000);
  try {
    const properties = PropertiesService.getScriptProperties();
    const revision = Number(properties.getProperty('INVENTORY_REVISION') || '0');
    properties.setProperty('INVENTORY_REVISION', String(revision + 1));
  } finally {
    lock.releaseLock();
  }
}

function showInventoryToken() {
  const token = PropertiesService.getScriptProperties().getProperty('INVENTORY_API_TOKEN');
  if (!token) throw new Error('請先執行 setupInventorySheets。');
  Logger.log('Streamlit Secrets 的 SHEETS_API_TOKEN：' + token);
}

function doPost(event) {
  const lock = LockService.getScriptLock();
  try {
    const request = JSON.parse((event && event.postData && event.postData.contents) || '{}');
    const expectedToken = PropertiesService.getScriptProperties().getProperty('INVENTORY_API_TOKEN');
    if (!expectedToken || request.token !== expectedToken) {
      return jsonOutput({ ok: false, error: 'unauthorized' });
    }

    if (!lock.tryLock(25000)) {
      return jsonOutput({ ok: false, message: '試算表正在更新，請稍後再試。' });
    }
    try {
      if (request.action === 'revision') {
        const revision = Number(PropertiesService.getScriptProperties().getProperty('INVENTORY_REVISION') || '0');
        return jsonOutput({ ok: true, revision: revision });
      }
      ensureSheetsExist();
      if (request.action === 'get') return jsonOutput(readSnapshot());
      if (request.action === 'save') return jsonOutput(saveSnapshot(request));
      return jsonOutput({ ok: false, message: '不支援的操作。' });
    } finally {
      lock.releaseLock();
    }
  } catch (error) {
    return jsonOutput({ ok: false, message: String(error && error.message ? error.message : error) });
  }
}

function ensureSheetsExist() {
  const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  if (!spreadsheet) throw new Error('無法找到綁定的庫存試算表。');
  Object.keys(INVENTORY_TABLES).forEach((key) => {
    const definition = INVENTORY_TABLES[key];
    let sheet = spreadsheet.getSheetByName(definition.sheet);
    if (!sheet) sheet = spreadsheet.insertSheet(definition.sheet);
    if (sheet.getLastRow() === 0) {
      sheet.getRange(1, 1, 1, definition.headers.length).setValues([definition.headers]);
      sheet.setFrozenRows(1);
    } else if (sheet.getLastColumn() < definition.headers.length) {
      const missing = definition.headers.slice(sheet.getLastColumn());
      sheet.getRange(1, sheet.getLastColumn() + 1, 1, missing.length).setValues([missing]);
    }
  });
}

function readSnapshot() {
  const properties = PropertiesService.getScriptProperties();
  const revision = Number(properties.getProperty('INVENTORY_REVISION') || '0');
  const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  const tables = {};
  Object.keys(INVENTORY_TABLES).forEach((key) => {
    const sheet = spreadsheet.getSheetByName(INVENTORY_TABLES[key].sheet);
    const lastRow = sheet.getLastRow();
    if (lastRow < 2) {
      tables[key] = [];
      return;
    }
    tables[key] = sheet.getRange(2, 1, lastRow - 1, INVENTORY_TABLES[key].headers.length)
      .getValues()
      .map((row) => row.map(normalizeValue));
  });
  return { ok: true, revision: revision, tables: tables };
}

function saveSnapshot(request) {
  const properties = PropertiesService.getScriptProperties();
  const currentRevision = Number(properties.getProperty('INVENTORY_REVISION') || '0');
  if (Number(request.expectedRevision) !== currentRevision) {
    return { ok: false, error: 'conflict', revision: currentRevision };
  }

  const spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  const requestedTables = request.tables || {};
  Object.keys(requestedTables).forEach((key) => {
    const definition = INVENTORY_TABLES[key];
    if (!definition) throw new Error('不支援的資料表：' + key);
    const sheet = spreadsheet.getSheetByName(definition.sheet);
    const oldRows = Math.max(0, sheet.getLastRow() - 1);
    if (oldRows > 0) sheet.getRange(2, 1, oldRows, definition.headers.length).clearContent();
    const rows = requestedTables[key] || [];
    if (rows.length) {
      const values = rows.map((row) => {
        const result = row.slice(0, definition.headers.length);
        while (result.length < definition.headers.length) result.push(null);
        return result.map(safeCellValue);
      });
      sheet.getRange(2, 1, values.length, definition.headers.length).setValues(values);
    }
  });
  const nextRevision = currentRevision + 1;
  properties.setProperty('INVENTORY_REVISION', String(nextRevision));
  return { ok: true, revision: nextRevision };
}

function normalizeValue(value) {
  if (value instanceof Date) return value.toISOString();
  if (value === '') return null;
  return value;
}

function safeCellValue(value) {
  if (typeof value === 'string' && /^[=+@\-]/.test(value)) return "'" + value;
  return value === undefined ? null : value;
}

function jsonOutput(value) {
  return ContentService.createTextOutput(JSON.stringify(value))
    .setMimeType(ContentService.MimeType.JSON);
}
