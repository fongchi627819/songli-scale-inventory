# 松利磅秤進銷存

繁體中文的進銷存網站，提供庫存、商品、廠商、客戶、進貨、出貨、價格歷史與 CSV 備份分頁。廠商資料維持一家公司一筆，供進貨選用；客戶資料可用相同公司抬頭與統一編號建立多個不同的分公司出貨地址，統一編號可留白以支援市場攤商，出貨時選擇實際地址，從出貨頁新增的客戶地址與聯絡人也會存入客戶資料。進貨可登錄無序號零件及數量；出貨可一次選擇多台設備並分別輸入售價，也可取消錯誤出貨並恢復庫存。出貨價格可選未稅、含稅或不開發票；不開發票時輸入金額直接作為成交金額，稅額記為 0。每種商品規格各自建立商品記錄，同一廠牌與型號可有多種規格。單台設備只有「庫存中」和「已售出」狀態。

## 本機執行

1. 安裝 Python 3.10 以上版本（安裝時勾選 Add Python to PATH）。
2. 在本資料夾開啟 CMD，第一次安裝套件：

   ```cmd
   python -m pip install -r requirements.txt
   ```

3. 執行 `run.cmd`，再用瀏覽器開啟 http://localhost:8501 。
4. 關閉網站時回到 CMD 按 Ctrl+C。

本機資料存於 `inventory.db`。這個檔案只供本機使用，不要上傳到 GitHub。

## 雲端共用：Google 試算表 + Streamlit

雲端版由網站透過 Apps Script 讀寫 Google 試算表；員工從私人 Streamlit 網址操作，也可以直接編輯原始試算表。網站用 SQLite 暫存資料，每次重新整理只檢查版本號；只有試算表資料真的變更時才重新載入完整資料。儲存時只回寫有變更的工作表。Apps Script 會在網站儲存或試算表資料格手動編輯後更新版本號，並以版本號偵測同時修改，避免較舊資料覆蓋新資料。若同時送出造成衝突，網站會重新載入最新資料並提示重試。

### 1. 建立並設定 Google 試算表

1. 用你的 Google 帳號建立一份空白試算表。
2. 在試算表選「擴充功能 → Apps Script」。刪除預設內容，貼上本專案的 `GoogleAppsScript.gs`，儲存。
3. 在 Apps Script 上方選 `setupInventorySheets`，按「執行」。第一次執行時，依 Google 畫面授權此腳本存取這份試算表；此設定也會安裝「手動編輯時更新版本」的觸發器。執行記錄會顯示 API Token；複製並保管好，不要貼到程式碼或 GitHub。
4. 選「部署 → 新增部署 → 網頁應用程式」：
   - 執行身分：我
   - 具有存取權的使用者：任何人
5. 部署後複製網頁應用程式網址（以 `/exec` 結尾）。如果 Google 要求確認授權或存取範圍，請由試算表擁有者親自檢查並授權。

腳本只接受含正確 Token 的讀寫請求。不要把 API Token 分享給員工；不要公開試算表或 Apps Script 編輯權限。網站需使用 Streamlit 私人分享功能邀請員工。

### 2. 部署 Streamlit

1. 將本專案程式放在私人 GitHub repository；不要加入 `inventory.db`、Streamlit Secrets 或 API Token。
2. 在 Streamlit Community Cloud 以私人 repository 部署 `app.py`。
3. 在 Streamlit app 的 Settings → Secrets 設定：

   ```toml
   CLOUD_MODE = true
   SHEETS_API_URL = "https://script.google.com/macros/s/你的部署代碼/exec"
   SHEETS_API_TOKEN = "上一步複製的Token"
   ```

4. 儲存 Secrets 後重新啟動 app。首頁應顯示「Google 試算表共用儲存」。
5. 透過 Streamlit app 的 Share 設為私人並邀請員工 Email。員工登入同一個網址後會共用同一份庫存。

更新既有雲端部署時，先將新版 `GoogleAppsScript.gs` 貼到綁定試算表的 Apps Script 專案並儲存，執行一次 `setupInventorySheets`（如出現授權畫面請完成授權），再選「部署 → 管理部署作業 → 編輯 → 新版本 → 部署」，讓新版手動編輯同步程式生效。接著推送新版 Streamlit 程式碼，讓 Cloud 重新部署。既有資料會保留。修改試算表後，回到網站重新整理或進行下一次操作即可載入更新。

### 試算表分頁

Apps Script 會建立「商品型號」、「廠商」、「客戶」、「單台庫存」、「進出貨紀錄」、「價格歷史」六個工作表。可以從網站或試算表新增／修改資料；欄位編號及各表之間的編號關聯請保持不變。試算表可保留在你的 Google 帳號中，員工只需網站存取權。

## 金額與成本顯示

未稅金額以 5% 計稅；含稅進貨價 × 1.4 作為建議售價。側邊欄的「一般／進階」是顯示模式，不是角色權限；所有受邀員工都可能切換並查看進貨成本。若不希望員工查看成本，需先加入角色權限控制。

## 備份

在網站「資料備份」分頁下載 CSV。Google 試算表另有版本記錄；建議定期建立副本。不要將本機 `inventory.db` 上傳到 GitHub，`.gitignore` 也已排除它。
