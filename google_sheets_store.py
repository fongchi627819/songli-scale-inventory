"""Google Sheets persistence bridge backed by a session-local SQLite cache."""

import sqlite3

import requests


TABLES = ("suppliers", "products", "units", "movements", "prices")


class SheetsStoreError(RuntimeError):
    pass


class GoogleSheetsStore:
    def __init__(self, endpoint: str, token: str):
        self.endpoint = endpoint
        self.token = token
        # Streamlit may rerun a session on a different script thread. This
        # connection is cached in session_state, so allow that connection to
        # be reused across those reruns.
        self.db = sqlite3.connect(":memory:", timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.revision = None

    def _request(self, action: str, **payload):
        try:
            response = requests.post(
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
        snapshot = self._request("get")
        revision = int(snapshot.get("revision", 0))
        if not force and self.revision == revision:
            return

        tables = snapshot.get("tables") or {}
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
                        values.append(tuple(None if value == "" else value for value in row))
                    self.db.executemany(sql, values)
        finally:
            self.db.execute("PRAGMA foreign_keys=ON")
        self.revision = revision

    def save(self):
        tables = {}
        for table in TABLES:
            tables[table] = [
                list(row)
                for row in self.db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            ]
        result = self._request(
            "save", expectedRevision=self.revision, tables=tables
        )
        self.revision = int(result.get("revision", self.revision or 0))
