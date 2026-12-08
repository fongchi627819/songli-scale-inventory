"""Google Sheets persistence bridge backed by a session-local SQLite cache."""

import sqlite3
import threading

import requests


TABLES = ("suppliers", "customers", "products", "units", "movements", "prices")


class SheetsStoreError(RuntimeError):
    pass


class GoogleSheetsStore:
    # Bump this if SQLite connection setup changes so old Streamlit sessions
    # discard a cached connection created by an earlier version.
    CONNECTION_VERSION = 9

    def __init__(self, endpoint: str, token: str):
        self.endpoint = endpoint
        self.token = token
        self.session = requests.Session()
        self.connection_version = self.CONNECTION_VERSION
        self.lock = threading.RLock()
        self.db = sqlite3.connect(":memory:", timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.revision = None

    def _request(self, action: str, **payload):
        try:
            response = self.session.post(
                self.endpoint,
                json={"action": action, "token": self.token, **payload},
                timeout=60,
            )
            response.raise_for_status()
            result = response.json()
        except (requests.RequestException, ValueError) as error:
            raise SheetsStoreError(
                "無法連線 Google 試算表。請確認 Apps Script 部署網址、網路連線與存取權限。"
            ) from error
        if not result.get("ok"):
            if result.get("error") == "conflict":
                raise SheetsStoreError(
                    "另一位使用者剛更新了庫存資料。已重新載入最新資料，請再確認並重新送出。"
                )
            if result.get("error") == "unauthorized":
                raise SheetsStoreError(
                    "Google 試算表驗證失敗。請確認 Streamlit Secrets 的 SHEETS_API_TOKEN 與 Apps Script 設定相同。"
                )
            raise SheetsStoreError(result.get("message") or "Google 試算表回傳錯誤。")
        return result

    def refresh(self, force=False):
        if not force and self.revision is not None:
            try:
                revision = int(self._request("revision").get("revision", 0))
            except SheetsStoreError as error:
                if "不支援的操作" not in str(error):
                    raise
            else:
                if self.revision == revision:
                    return
        snapshot = self._request("get")
        revision = int(snapshot.get("revision", 0))

        tables = snapshot.get("tables") or {}
        if "customers" not in tables:
            raise SheetsStoreError(
                "Google Apps Script 尚未更新，請先部署新版 GoogleAppsScript.gs（新增「客戶」工作表）後再使用。"
            )
        self.db.execute("PRAGMA foreign_keys=OFF")
        try:
            with self.db:
                for table in reversed(TABLES):
                    self.db.execute(f"DELETE FROM {table}")
                for table in TABLES:
                    columns = [row[1] for row in self.db.execute(f"PRAGMA table_info({table})")]
                    rows = tables.get(table, [])
                    if not rows:
                        continue
                    placeholders = ",".join("?" for _ in columns)
                    sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders})"
                    values = []
                    for row in rows:
                        row = list(row[: len(columns)])
                        row.extend([None] * (len(columns) - len(row)))
                        values.append(tuple(
                            "" if table == "customers" and columns[index] == "tax_id" and value in (None, "")
                            else None if value == "" else value
                            for index, value in enumerate(row)
                        ))
                    self.db.executemany(sql, values)
        finally:
            self.db.execute("PRAGMA foreign_keys=ON")
        self.revision = revision

    def save(self, changed_tables=None):
        selected_tables = set(changed_tables or TABLES)
        tables = {}
        for table in TABLES:
            if table not in selected_tables:
                continue
            tables[table] = [
                list(row)
                for row in self.db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            ]
        result = self._request(
            "save", expectedRevision=self.revision, tables=tables
        )
        self.revision = int(result.get("revision", self.revision or 0))
