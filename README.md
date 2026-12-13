# 台灣公開監視器 YOLO＋LOS

Windows 桌面程式，可瀏覽台灣公開交通鏡頭，使用 YOLO 與 ByteTrack 統計雙向車流與行人，並依校正後的路段旅行時間估計道路服務水準（LOS）。

## 安裝與啟動

以下使用在 Windows 驗證過的 Python 3.15.2。請在專案根目錄開啟 PowerShell。

```powershell
py -3.15 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\taiwan_cctv_yolo_system.py
```

可用 `pythonw.exe run_gui.pyw` 以無主控台視窗方式啟動。若需要桌面捷徑，使用同一個虛擬環境執行 `create_desktop_shortcut.py`。首次開始辨識時，Ultralytics 會嘗試下載預設的 `yolo11n.pt`。也可在介面選擇本機權重。公開影像、目錄更新及下載權重需要網路。

## 使用方式

### 府前路本機統計與網頁匯入

1. 另解壓新版到新資料夾，保留舊版、原資料庫與權重。用上述環境開啟 `run_gui.pyw`，選擇「臺南市／府前路一段與台灣銀行前西桿(向西)」及「雙向越線」。建議預先載入權重，確認本機可連線。
2. 分頁 2 勾選「府前路本機統計 JSON」，選擇輸出資料夾、日期與每天的開始及結束時間（台灣時間，同一天內）。請提前至少 15 秒啟動排程，讓系統預先載入模型及連線，時段內才推論計數，保持電腦清醒和網路連線。此模式停用影片及截圖。每天實際開始的工作階段結束後，排程紀錄會列出 `fuchien-*.json` 路徑。完全未啟動的時段沒有報表。
3. 在同版本網頁底部「匯入本機統計」選該檔。僅在瀏覽器檢視，清除或重新整理即可移除。匯入檔未經簽章驗證，不會更新即時資料、上傳或觸發推論。若要回復，關閉新版，重新開啟舊資料夾的程式即可。

`fuchien.line.v1` 只接受官方 HTTPS 鏡頭 `7e8d489e`。時間是本機接收時間，無法驗證拍攝時間。以連續成功推論的相鄰影格間隔估算有效秒數，略過連續像素完全相同的影格；重新編碼的凍結影像仍可能漏判。保守顯示條件為至少 3 張、有效秒數達排程 95%、首尾空窗和影格間距各不超過 2.5 秒，且未偵測到中斷、推論失敗或提早停止。此門檻不代表辨識準確率。

達標時顯示越線事件，0 表示未測得越線；方向為畫面上下。未達標時 JSON 車數及方向為 null。LOS 沿用既有路段校正、至少 10 個最長號誌週期與各方向旅行樣本條件，沒有足夠證據則留空。原 SQLite 和 CSV 維持原本區間統計，不含上述完整度判斷。瀏覽器外部預覽不參與計數。

### 網頁版即時操作

安裝相同的 Python 套件後，在專案根目錄執行以下指令。瀏覽器會開啟 [本機監測介面](http://127.0.0.1:8765/)。

```powershell
.\.venv\Scripts\python.exe .\web_app.py --open
```

依縣市、行政區與路段篩選鏡頭，按「開啟預覽」或雙擊鏡頭即可看影像。開始統計後可查看雙向通過量與 LOS，停止統計後保留本次結果及即時預覽。可展開「計數線與 LOS 校正」調整畫面位置與實測參數。校正與最近一次完成的 LOS 結果存於 `web_data`，各分頁共用同一個鏡頭及統計工作階段。

服務僅監聽本機位址。串流解碼與 YOLO 推論由執行程式的 Windows 電腦處理。若已下載權重，可用 `--model` 指定檔案。若要帶入現有的可信任桌面鏡頭目錄，首次啟動可用 `--import-catalog` 指定快取檔案。按 Ctrl+C 即可關閉伺服器。

### 雲端操作

`Dockerfile` 提供同時執行網頁、串流解碼與 CPU 版 YOLO 的映像。雲端主機只需對外提供 HTTPS，操作者用瀏覽器登入，Windows 電腦可關閉。GitHub Pages 提供人工測試工作台，雲端即時監測透過容器的網址開啟。

使用 Azure Container Apps 時，將容器的目標連接埠設為 `8080`，只開放 HTTPS，並以 `/healthz` 設定健康探測。以 1 vCPU、2 GiB 記憶體和最多一個執行個體開始測試。將 `CCTV_PUBLIC_ORIGIN` 設成容器的完整 HTTPS 網址（無結尾斜線），並以平台密鑰存放 `CCTV_OPERATOR_PASSWORD`（至少 24 個 ASCII 字元）。登入帳號是 `operator`。請勿把密碼提交至 GitHub。

容器使用 `/data` 保存校正及最近一次 LOS 結果。若需跨版本保留，請掛載可由 UID 10001 寫入的持久磁碟。最低執行個體設為 0 時，閒置可縮減資源，冷啟動要等待服務就緒，長時間不使用頁面時執行中的統計可能結束。

#### GitHub Actions 正式部署

`.github/workflows/transfer-azure-image.yml` 在 `main` push 時先對同一完整 commit SHA 執行 Windows YOLO/LOS 測試與 Linux 容器 smoke tests；PR 只執行這些測試，不會取得 Azure OIDC token 或呼叫正式資源。測試全通過後，才會用 SHA 建立並推送 `dashboard:<40 位 SHA>`，鎖定 ACR tag，再更新既有 Container App 的 image。部署以 `az containerapp update --image` 僅換映像，保留現有 ingress、登入、資料掛載與 ACR pull 設定；部署會等待 revision healthy/running、驗證公開 HTTPS `/healthz` 的 `X-Build-Sha` 和 `Cache-Control: no-store`，並確認 active revision 使用相同 SHA。多 revision 模式會在 readiness 後切換 100% 流量。失敗會恢復上一個健康 revision／映像。部署透過 GitHub `production` environment 序列化。

**一次性設定（不需新增 GitHub secrets）**：

1. 在 GitHub 建立 `production` environment，將 deployment branch 限制為 `main`（可加 required reviewers），並在該 environment 設定以下 Variables：`AZURE_CLIENT_ID`（既有 Azure 身分的 client ID）、`AZURE_TENANT_ID`、`AZURE_SUBSCRIPTION_ID`（Container App 與 ACR 所在 subscription）、`AZURE_ACR_NAME`（不含 `.azurecr.io`）、`AZURE_RESOURCE_GROUP`、`AZURE_CONTAINER_APP`。這些是資源識別值，不是憑證。
2. 在**既有** Azure service principal 或 user-assigned managed identity 加上 GitHub OIDC federated credential：issuer `https://token.actions.githubusercontent.com`、audience `api://AzureADTokenExchange`、subject `repo:wuga0608-blip/taiwan-cctv-yolo-los:environment:production`。不要建立 client secret。
3. 只給該身分必要的 RBAC：自訂角色於單一 Container App resource scope（`/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/<AZURE_RESOURCE_GROUP>/providers/Microsoft.App/containerApps/<AZURE_CONTAINER_APP>`）授予 `Microsoft.App/containerApps/read`, `Microsoft.App/containerApps/write`, `Microsoft.App/containerApps/revisions/read`；ACR 權限只限該 registry，需允許推送 dashboard image、讀取 repository metadata，以及將 `dashboard:<sha>` 的 `writeEnabled` 設為 `false`。RBAC registry 使用 `AcrPush` 並確認其可更新該 tag attribute；ABAC-enabled registry 使用 `Container Registry Repository Contributor`，加上限制 `repository == 'dashboard'` 的 condition。不要授予 subscription/resource-group Contributor。既有 Container App 的 pull identity 仍需保有該 ACR 的 pull 權限。
4. 確認 Container App 使用既有外部 HTTPS ingress、健康檢查及 ACR pull identity；部署不會修改這些設定。ACR `dashboard` repo 必須允許以 SHA image tag 設為 write-disabled。

如需手動重跑或回滾，從 `main` 的 **Actions → Transfer dashboard image to Azure → Run workflow** 執行；`release_sha` 留白會重跑目前 `main`，輸入已知的 40 位成功版本 SHA（必須已合入 `main`）則會先對該 commit 重跑相同測試，再部署它。可重現驗收：開一個只改無害文件的 PR，確認兩項測試通過且無部署環境／Azure login；合併後不手動觸發，從 workflow 的 push run 取得 merge commit SHA，執行 `curl -fsS -D - -o /dev/null https://<正式網域>/healthz`，確認 `X-Build-Sha` 完全相同且 `Cache-Control: no-store`，再以 `az containerapp revision list -g "$AZURE_RESOURCE_GROUP" -n "$AZURE_CONTAINER_APP" -o table` 確認 `dashboard:<同一 SHA>` revision active。PR 階段可實測程式、mock rollout/rollback 與 YAML；完整容器 smoke 需可下載 PyTorch/模型的網路，OIDC federation、Azure RBAC/ACR tag locking、revision rollout/rollback 及正式 URL 驗收需完成上述 Azure 權限後實測。

[Azure for Students](https://azure.microsoft.com/en-us/free/students/) · [Azure Container Apps 部署](https://learn.microsoft.com/en-us/azure/container-apps/containerapp-up)

### Windows 桌面版

1. 依縣市、行政區和路段篩選鏡頭，雙擊預覽。初始清單涵蓋部分縣市，國道、省道及其他支援來源可在介面更新。[資料來源與涵蓋範圍](DATA_SOURCES.md)
2. 按「開始統計」啟動雙向計數。箭頭表示畫面方向。歷史資料存在本機 SQLite，原始明細可匯出 CSV，刪除須在介面確認。
3. 若要計算市區／郊區號誌幹道 LOS，到「道路服務水準 LOS」設定車道範圍、兩道量測線、線間實測距離、速限、最長號誌週期和路段起訖。確認畫面涵蓋該路段及停等範圍後再開始統計。系統按方向累計完整通過樣本，符合觀測條件後顯示等級。[運研所《臺灣公路容量手冊》第十六章](https://thcs.iot.gov.tw/DownLoad/HandBook/CH16.pdf)

若畫面僅涵蓋局部、缺少路段校正或觀測時間不足，LOS 等級會留空。真實道路的辨識與計數準確率需要用人工點數核對。

## 測試

```powershell
.\.venv\Scripts\python.exe -B .\check_los.py
.\.venv\Scripts\python.exe -B .\check_yolo.py
```

測試使用暫存資料庫和本機測試影像。若已備有權重，可先將環境變數 `CCTV_TEST_MODEL_PATH` 設為權重檔的完整路徑，供 `check_yolo.py` 使用。

GitHub Actions 在推送、Pull Request 或手動觸發時，會在 Windows 2025 依序執行 `check_los.py` 和 `check_yolo.py`。第二項使用官方 YOLO11n 權重，並檢查 SHA-256。雲端 smoke workflow 另外建置 CPU 容器、驗證 YOLO inference、登入限制、目錄 API、唯讀健康端點與映像 SHA 標頭；Azure 發布 workflow 會將兩類測試綁定同一 commit。測試結果可在儲存庫的 **Actions** 或 Pull Request 的 **Checks** 查看。

## 人工測試工作台

[開啟人工測試工作台](https://wuga0608-blip.github.io/taiwan-cctv-yolo-los/)，在 Windows 啟動桌面程式後，依清單驗證預覽、雙向越線、機車與行人分類、路邊停車排除、歷史報表及 LOS。你可以在網頁標記結果、記錄雙向人工點數、預覽桌面程式匯出的 CSV，並下載 Markdown 報告。測試紀錄儲存在目前瀏覽器，影像預覽、YOLO 與 LOS 計算由 Windows 桌面程式執行。

## 授權與資料

專案作者尚未指定本專案的程式碼授權。公開發布前請確認採用的授權和 Ultralytics 的使用條件。模型權重由官方管道取得。公開鏡頭資料與行政區界依各來源條款使用，來源見 `DATA_SOURCES.md`。[Ultralytics 授權](https://www.ultralytics.com/license) · [政府資料開放授權條款](https://data.gov.tw/license)
