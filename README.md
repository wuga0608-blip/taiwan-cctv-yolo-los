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

## 人工測試工作台

[開啟人工測試工作台](https://wuga0608-blip.github.io/taiwan-cctv-yolo-los/)，在 Windows 啟動桌面程式後，依清單驗證預覽、雙向越線、機車與行人分類、路邊停車排除、歷史報表及 LOS。你可以在網頁標記結果、記錄雙向人工點數、預覽桌面程式匯出的 CSV，並下載 Markdown 報告。測試紀錄儲存在目前瀏覽器，影像預覽、YOLO 與 LOS 計算由 Windows 桌面程式執行。

## 授權與資料

專案作者尚未指定本專案的程式碼授權。公開發布前請確認採用的授權和 Ultralytics 的使用條件。模型權重由官方管道取得。公開鏡頭資料與行政區界依各來源條款使用，來源見 `DATA_SOURCES.md`。[Ultralytics 授權](https://www.ultralytics.com/license) · [政府資料開放授權條款](https://data.gov.tw/license)
