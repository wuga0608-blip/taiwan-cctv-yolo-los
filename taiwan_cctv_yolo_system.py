#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
台灣公開監視器 YOLO 車輛與行人自動排程統計系統
Taiwan Public CCTV YOLO Traffic & Pedestrian Auto-Scheduled Analytics System
================================================================================

【系統功能特色】
1. 台灣公開監視器搜尋引擎：
   - 內建介接交通部高速公路局（國道 CCTV XML）與交通部公路局（省道/快速道路 CCTV XML）。
   - 支援選填交通部 TDX API（免費申請 Client ID / Secret）以搜尋全台各縣市路口監視器。
   - 支援手動輸入任意公開串流網址（MJPEG / HLS .m3u8 / RTSP / HTTP 快照）或本地影片檔測試。
2. YOLO 車輛與行人辨識追蹤（Ultralytics YOLO + ByteTrack）：
   - 可直接使用預設 YOLO 模型（如 yolo11n.pt），或透過介面選擇您先前測試成功的 .pt 權重檔。
   - 同時辨識並統計：汽車、機車、公車、卡車、腳踏車、行人。
   - 支援「虛擬越線計數（流暢串流）」與「獨立追蹤 ID 計數（低 FPS 快照鏡頭）」。
3. 精確狀態顯示與可靠的工作階段生命週期控制：
   - 依實際進度顯示「載入模型」→「連線中」→「等待第一個辨識畫面」→「辨識中」。
   - 斷線時保留具體分類錯誤原因（DNS / 逾時 / HTTP 狀態 / 無法解碼 / 無影格）並過濾網址憑證。
   - 尚未取得辨識畫面時計數顯示「—」，成功分析零車流顯示「0」，曾出畫面後斷線則標記「斷線前資料」。
   - 每次啟動持有獨立工作階段與停止訊號；停止、切鏡頭、排程結束與關窗採統一非阻塞清理流程，
     確保舊執行緒與舊影格不污染新畫面，統計尾段最多寫入一次且錄影資源確實釋放。
4. 日期區間自動排程截取與本地 SQLite 報表匯出：
   - 支援指定日期區間與每日時段自動截取、未分析任何影格的區間不誤寫零車流。
   - 支援以指令列參數 `--db` / `--cache` 或環境變數 `CCTV_DB_PATH` / `CCTV_CACHE_PATH` 指向暫存測試檔。

【安裝需求套件】
    pip install ultralytics opencv-python pillow requests numpy

【執行方式】
    python taiwan_cctv_yolo_system.py
================================================================================
"""

import argparse
import csv
import datetime
import gzip
import json
import os
import queue
import socket
import sqlite3
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from contextlib import closing
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile
from traffic_los import (
    FUCHIEN_CAMERA_SUFFIX, FUCHIEN_VIEW, MOTOR_VEHICLES, MotionEvidence, RoadView, SegmentPass,
    describe_los, road_view_lines, shares_motorcycle,
)
from cctv_catalog import (
    CATALOG_SOURCES, CITIES, POINTS_ONLY, TAINAN_RESOURCE, UNKNOWN_DISTRICT, UNKNOWN_ROAD,
    decode_rows, resolve_district, road_sections,
)
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
import requests
from PIL import Image, ImageTk

# 避免 matplotlib GUI 後端與 Tkinter 在無黑窗啟動時產生衝突
os.environ.setdefault("MPLBACKEND", "Agg")

# 嘗試匯入 Ultralytics YOLO，若尚未安裝則於介面提醒使用者
try:
    from ultralytics import YOLO
    ULTRALYTICS_AVAILABLE = True
except ImportError:
    YOLO = None
    ULTRALYTICS_AVAILABLE = False


# ==============================================================================
# 1. 系統常數、安全網址清理與錯誤分類工具
# ==============================================================================

CCTV_SOURCES = {
    "freeway": {
        "name": "國道高公局",
        "urls": [
            "https://tisvcloud.freeway.gov.tw/history/motc20/CCTV.xml",
        ],
    },
    "highway": {
        "name": "省道公路局",
        "urls": [
            "https://cctv-maintain.thb.gov.tw/opendataCCTVs.xml",
            "https://thbapp.thb.gov.tw/opendata/cctv/info/cctvs.xml",
        ],
    },
}

TARGET_CLASSES = {
    0: {"key": "person", "zh": "行人", "en": "Person", "color": (255, 193, 7), "is_vehicle": False},
    1: {"key": "bicycle", "zh": "腳踏車", "en": "Bike", "color": (156, 39, 176), "is_vehicle": True},
    2: {"key": "car", "zh": "汽車", "en": "Car", "color": (0, 230, 118), "is_vehicle": True},
    3: {"key": "motorcycle", "zh": "機車", "en": "Moto", "color": (41, 182, 246), "is_vehicle": True},
    5: {"key": "bus", "zh": "公車", "en": "Bus", "color": (255, 112, 67), "is_vehicle": True},
    7: {"key": "truck", "zh": "卡車", "en": "Truck", "color": (239, 83, 80), "is_vehicle": True},
}

COUNT_KEYS = ["car", "motorcycle", "bus", "truck", "bicycle", "person"]
NO_DATA_MARK = "—"
PREVIEW_REFRESH_SECONDS = 0.15
SNAPSHOT_INTERVAL_SECONDS = 0.25
TRACK_GAP_SECONDS = 2.5
DIRECTION_COLUMNS = ("vehicles_up", "vehicles_down", "person_up", "person_down")
DIRECTION_HEADERS = ("車輛 下→上", "車輛 上→下", "行人 下→上", "行人 上→下")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    )
}

SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "apikey", "api_key", "key",
    "secret", "password", "passwd", "pwd", "auth", "signature", "sig",
}


def sanitize_url(raw_url: str) -> str:
    """
    移除網址中的帳密憑證（user:pass@）並遮罩常見敏感查詢參數，
    避免將含有憑證的完整網址寫入介面顯示或執行紀錄。
    """
    text = (raw_url or "").strip()
    if not text or "://" not in text:
        return text
    try:
        parsed = urllib.parse.urlsplit(text)
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port else host

        sanitized_query = parsed.query
        if parsed.query:
            pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            masked_pairs = [
                (k, "***" if k.lower() in SENSITIVE_QUERY_KEYS else v)
                for k, v in pairs
            ]
            sanitized_query = urllib.parse.urlencode(masked_pairs)

        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, sanitized_query, ""))
    except Exception:
        # 解析失敗時僅保留協定與簡短提示，避免外洩憑證
        scheme = text.split("://", 1)[0]
        return f"{scheme}://<已隱藏網址>"


def extract_host(raw_url: str) -> str:
    """從串流網址中擷取不含憑證的主機名稱供錯誤說明使用。"""
    try:
        parsed = urllib.parse.urlsplit((raw_url or "").strip())
        return parsed.hostname or ""
    except Exception:
        return ""


def classify_stream_error(exc: Exception, url: str = "") -> str:
    """
    將 requests / socket / OpenCV 例外分類為清楚可讀的中文失敗原因，
    且絕不輸出帶有帳密或 Token 的完整網址。
    """
    host = extract_host(url)
    host_hint = f"（{host}）" if host else ""
    msg = str(exc)
    low = msg.lower()

    # 1. HTTP 狀態回應錯誤
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        reason = exc.response.reason or ""
        return f"HTTP 回應錯誤 {code} {reason}".strip() + host_hint

    # 2. 連線或讀取逾時
    if isinstance(exc, (requests.Timeout, TimeoutError, socket.timeout)) or "timed out" in low or "timeout" in low:
        return f"連線逾時{host_hint}"

    # 3. DNS 解析失敗（包含 Windows 11001 / getaddrinfo / NameResolutionError）
    if (
        isinstance(exc, socket.gaierror)
        or "nameresolutionerror" in low
        or "getaddrinfo failed" in low
        or "failed to resolve" in low
        or "11001" in low
        or "name or service not known" in low
    ):
        return f"DNS 解析失敗{host_hint}"

    # 4. SSL / 憑證問題
    if isinstance(exc, requests.exceptions.SSLError) or "ssl" in low or "certificate" in low:
        return f"SSL/TLS 憑證驗證失敗{host_hint}"

    # 5. 伺服器拒絕連線或中斷連線
    if "connection refused" in low or "10061" in low:
        return f"遠端主機拒絕連線{host_hint}"
    if "remotedisconnected" in low or "connection aborted" in low or "connection reset" in low or "10054" in low:
        return f"遠端主機中斷連線{host_hint}"
    if isinstance(exc, requests.ConnectionError):
        return f"網路無法連線{host_hint}"

    # 6. 其他一般例外（去除可能含憑證的原始 URL）
    safe_msg = msg
    if url and url in safe_msg:
        safe_msg = safe_msg.replace(url, sanitize_url(url))
    if len(safe_msg) > 100:
        safe_msg = safe_msg[:100] + "..."
    return f"連線異常{host_hint}：{safe_msg}" if safe_msg else f"連線異常{host_hint}"


@dataclass
class CameraInfo:
    """單一支監視器鏡頭的資料結構"""
    cctv_id: str
    source: str
    road_name: str
    description: str
    mile: str
    stream_url: str
    image_url: str
    lat: str = ""
    lon: str = ""
    city: str = ""
    district: str = ""
    sections: tuple[str, ...] = ()
    updated_at: str = ""

    @property
    def display_name(self) -> str:
        if self.city and self.description:
            return self.description
        parts = [p for p in [self.road_name, self.mile, self.description] if p]
        return " - ".join(parts) if parts else self.cctv_id

    @property
    def search_text(self) -> str:
        return " ".join((self.cctv_id, self.source, self.city, self.district,
                         self.road_name, self.mile, self.description)).replace("臺", "台").lower()

    @property
    def best_url(self) -> str:
        return self.stream_url.strip() or self.image_url.strip()

    @property
    def safe_best_url(self) -> str:
        return sanitize_url(self.best_url)

    def to_dict(self) -> dict:
        return {
            "cctv_id": self.cctv_id,
            "source": self.source,
            "road_name": self.road_name,
            "description": self.description,
            "mile": self.mile,
            "stream_url": self.stream_url,
            "image_url": self.image_url,
            "lat": self.lat,
            "lon": self.lon,
            "city": self.city,
            "district": self.district,
            "sections": self.sections,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CameraInfo":
        return cls(
            cctv_id=data.get("cctv_id", ""),
            source=data.get("source", ""),
            road_name=data.get("road_name", ""),
            description=data.get("description", ""),
            mile=data.get("mile", ""),
            stream_url=data.get("stream_url", ""),
            image_url=data.get("image_url", ""),
            lat=data.get("lat", ""),
            lon=data.get("lon", ""),
            city=data.get("city") or (data["source"][4:] if str(data.get("source", "")).startswith("TDX-") else ""),
            district=data.get("district", ""),
            sections=tuple(data.get("sections") or ()),
            updated_at=data.get("updated_at", ""),
        )


# ==============================================================================
# 2. 本地 SQLite 統計資料庫管理模組
# ==============================================================================

class TrafficDatabase:
    """
    管理車輛與行人辨識統計資料的本地 SQLite 資料庫。
    支援多執行緒安全寫入、依日期區間彙總查詢、以及 Excel 相容 CSV 匯出。
    """

    def __init__(self, db_path: str = "traffic_stats.db"):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=15)

    def _init_tables(self) -> None:
        with self._lock:
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.cursor()
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS interval_stats (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        record_date TEXT NOT NULL,
                        record_hour TEXT NOT NULL,
                        start_time TEXT NOT NULL,
                        end_time TEXT NOT NULL,
                        camera_id TEXT NOT NULL,
                        camera_name TEXT NOT NULL,
                        car INTEGER DEFAULT 0,
                        motorcycle INTEGER DEFAULT 0,
                        bus INTEGER DEFAULT 0,
                        truck INTEGER DEFAULT 0,
                        bicycle INTEGER DEFAULT 0,
                        total_vehicles INTEGER DEFAULT 0,
                        person INTEGER DEFAULT 0,
                        mode TEXT DEFAULT 'live'
                    )
                """)
                columns = {column[1] for column in cur.execute("PRAGMA table_info(interval_stats)")}
                for key in DIRECTION_COLUMNS:
                    if key not in columns:
                        cur.execute(f"ALTER TABLE interval_stats ADD COLUMN {key} INTEGER")
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_interval_date
                    ON interval_stats(record_date, camera_name)
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS camera_road_views (
                        camera_key TEXT PRIMARY KEY,
                        view_json TEXT NOT NULL
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS camera_los_results (
                        camera_key TEXT PRIMARY KEY,
                        ended_at TEXT NOT NULL,
                        view_json TEXT NOT NULL,
                        result_json TEXT NOT NULL
                    )
                """)
                conn.commit()

    def load_road_view(self, camera_key: str) -> RoadView | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT view_json FROM camera_road_views WHERE camera_key = ?", (camera_key,)).fetchone()
        return RoadView(**json.loads(row[0])) if row else None

    def save_road_view(self, camera_key: str, view: RoadView) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("""
                INSERT INTO camera_road_views (camera_key, view_json) VALUES (?, ?)
                ON CONFLICT(camera_key) DO UPDATE SET view_json = excluded.view_json
            """, (camera_key, json.dumps(asdict(view))))

    def load_los_result(self, camera_key: str) -> tuple[str, RoadView, dict] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("""
                SELECT ended_at, view_json, result_json FROM camera_los_results WHERE camera_key = ?
            """, (camera_key,)).fetchone()
        return (row[0], RoadView(**json.loads(row[1])), json.loads(row[2])) if row else None

    def save_los_result(self, camera_key: str, end: datetime.datetime, view: RoadView, result: dict) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("""
                INSERT INTO camera_los_results (camera_key, ended_at, view_json, result_json) VALUES (?, ?, ?, ?)
                ON CONFLICT(camera_key) DO UPDATE SET
                    ended_at = excluded.ended_at,
                    view_json = excluded.view_json,
                    result_json = excluded.result_json
                WHERE excluded.ended_at >= camera_los_results.ended_at
            """, (camera_key, end.isoformat(timespec="seconds"), json.dumps(asdict(view)), json.dumps(result)))

    def insert_interval_record(
        self,
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
        camera_id: str,
        camera_name: str,
        counts: Dict[str, int],
        mode: str = "live",
    ) -> None:
        car = int(counts.get("car", 0))
        moto = int(counts.get("motorcycle", 0))
        bus = int(counts.get("bus", 0))
        truck = int(counts.get("truck", 0))
        bike = int(counts.get("bicycle", 0))
        person = int(counts.get("person", 0))
        total_vehicles = car + moto + bus + truck + bike

        record_date = start_dt.strftime("%Y-%m-%d")
        record_hour = start_dt.strftime("%H:00")

        with self._lock:
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    """
                    INSERT INTO interval_stats (
                        record_date, record_hour, start_time, end_time,
                        camera_id, camera_name,
                        car, motorcycle, bus, truck, bicycle, total_vehicles, person, mode,
                        vehicles_up, vehicles_down, person_up, person_down
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record_date,
                        record_hour,
                        start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        camera_id,
                        camera_name,
                        car,
                        moto,
                        bus,
                        truck,
                        bike,
                        total_vehicles,
                        person,
                        mode,
                        *(counts.get(key) for key in DIRECTION_COLUMNS),
                    ),
                )
                conn.commit()

    def query_summary(
        self,
        start_date: str,
        end_date: str,
        camera_keyword: str = "",
        group_by: str = "hour",
        include_record_id: bool = False,
        include_directions: bool = False,
    ) -> List[Tuple]:
        with self._lock:
            with closing(self._connect()) as conn, conn:
                cur = conn.cursor()
                params: List[str] = [start_date, end_date]
                kw_sql = ""
                if camera_keyword.strip():
                    kw_sql = " AND (camera_name LIKE ? OR camera_id LIKE ?) "
                    like_kw = f"%{camera_keyword.strip()}%"
                    params.extend([like_kw, like_kw])

                aggregated = ", " + ", ".join(f"SUM({key})" for key in DIRECTION_COLUMNS) if include_directions else ""
                detail = ", " + ", ".join(DIRECTION_COLUMNS) if include_directions else ""
                if group_by == "day":
                    sql = f"""
                        SELECT
                            record_date,
                            '00:00:00 ～ 23:59:59（全日）' AS period,
                            camera_name,
                            SUM(car), SUM(motorcycle), SUM(bus),
                            SUM(truck), SUM(bicycle), SUM(total_vehicles), SUM(person){aggregated}
                        FROM interval_stats
                        WHERE record_date >= ? AND record_date <= ? {kw_sql}
                        GROUP BY record_date, camera_name
                        ORDER BY record_date DESC, camera_name ASC
                    """
                elif group_by == "raw":
                    sql = f"""
                        SELECT
                            record_date,
                            substr(start_time, 12) || ' ～ ' ||
                            CASE WHEN substr(start_time, 1, 10) = substr(end_time, 1, 10)
                                 THEN substr(end_time, 12) ELSE end_time END AS period,
                            camera_name,
                            car, motorcycle, bus, truck, bicycle, total_vehicles, person{detail}
                            {", id" if include_record_id else ""}
                        FROM interval_stats
                        WHERE record_date >= ? AND record_date <= ? {kw_sql}
                        ORDER BY start_time DESC
                    """
                else:
                    sql = f"""
                        SELECT
                            record_date,
                            record_hour || ':00 ～ ' || substr(record_hour, 1, 2) || ':59:59' AS period,
                            camera_name,
                            SUM(car), SUM(motorcycle), SUM(bus),
                            SUM(truck), SUM(bicycle), SUM(total_vehicles), SUM(person){aggregated}
                        FROM interval_stats
                        WHERE record_date >= ? AND record_date <= ? {kw_sql}
                        GROUP BY record_date, record_hour, camera_name
                        ORDER BY record_date DESC, record_hour DESC
                    """

                cur.execute(sql, params)
                return cur.fetchall()

    def delete_records(self, record_ids: list[int]) -> int:
        """在同一交易刪除指定明細，回傳實際刪除筆數。"""
        with self._lock, closing(self._connect()) as conn, conn:
            before = conn.total_changes
            conn.executemany("DELETE FROM interval_stats WHERE id = ?", ((pk,) for pk in record_ids))
            return conn.total_changes - before

    def export_csv(self, rows: List[Tuple], filepath: str) -> None:
        headers = [
            "日期", "時段", "監視器名稱",
            "汽車", "機車", "公車", "卡車", "腳踏車", "車輛總計", "行人"
        ]
        if rows and len(rows[0]) == len(headers) + len(DIRECTION_HEADERS):
            headers.extend(DIRECTION_HEADERS)
        with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for row in rows:
                writer.writerow(row)


# ==============================================================================
# 3. 台灣公開監視器搜尋與快取模組
# ==============================================================================

class TaiwanCCTVFetcher:
    """
    從台灣政府公開資料平台抓取 CCTV 清單並建立本地快取：
    - 交通部高速公路局（國道）XML
    - 交通部公路局（省道、快速道路）XML
    - 縣市政府免登入公開目錄
    """

    def __init__(self, cache_path: str = "taiwan_cctv_cache.json"):
        self.cache_path = cache_path
        self.cameras: List[CameraInfo] = []
        self._catalog_lock = threading.Lock()
        self.load_cache()
        if Path(cache_path).name == "taiwan_cctv_cache.json":
            self._load_initial_city_catalog()

    def _load_initial_city_catalog(self) -> None:
        """Supply published regional mirrors until each city is refreshed by the user."""
        seed = Path(__file__).with_name("public_city_catalog.json")
        try:
            records = json.loads(seed.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        covered = {cam.source for cam in self.cameras}
        self.cameras.extend(CameraInfo.from_dict(row) for row in records if row["source"] not in covered)

    def load_cache(self) -> int:
        if not os.path.exists(self.cache_path):
            return 0
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.cameras = [CameraInfo.from_dict(item) for item in data]
            return len(self.cameras)
        except Exception:
            return 0

    def _replace_sources(self, updates: dict[str, list[CameraInfo]]) -> None:
        """Replace only successful sources and atomically persist the new listing."""
        with self._catalog_lock:
            cameras = [cam for cam in self.cameras if cam.source not in updates]
            cameras.extend(cam for group in updates.values() for cam in group)
            cache = Path(self.cache_path)
            staging = None
            try:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache.parent, delete=False) as file:
                    staging = Path(file.name)
                    json.dump([cam.to_dict() for cam in cameras], file, ensure_ascii=False)
                staging.replace(cache)
            finally:
                if staging is not None:
                    staging.unlink(missing_ok=True)
            self.cameras = cameras

    @staticmethod
    def _strip_ns(tag: str) -> str:
        if "}" in tag:
            return tag.split("}", 1)[1]
        return tag

    def _parse_motc_xml(self, raw_bytes: bytes, source_label: str) -> List[CameraInfo]:
        if raw_bytes[:2] == b"\x1f\x8b":
            raw_bytes = gzip.decompress(raw_bytes)

        root = ET.fromstring(raw_bytes)
        parsed: List[CameraInfo] = []

        for elem in root.iter():
            if self._strip_ns(elem.tag) != "CCTV":
                continue

            fields: Dict[str, str] = {}
            for child in elem:
                tag_name = self._strip_ns(child.tag)
                if child.text and child.text.strip():
                    fields[tag_name] = child.text.strip()
                if tag_name == "RoadSection":
                    start_pt, end_pt = "", ""
                    for sub in child:
                        sub_tag = self._strip_ns(sub.tag)
                        if sub_tag == "Start" and sub.text:
                            start_pt = sub.text.strip()
                        elif sub_tag == "End" and sub.text:
                            end_pt = sub.text.strip()
                    if start_pt or end_pt:
                        fields["RoadSectionText"] = f"{start_pt}至{end_pt}"

            stream_url = fields.get("VideoStreamURL", "")
            image_url = fields.get("VideoImageURL", "")
            if not stream_url and not image_url:
                continue

            desc = fields.get("SurveillanceDescription", "") or fields.get("RoadSectionText", "")
            cam = CameraInfo(
                cctv_id=fields.get("CCTVID", "UNKNOWN"),
                source=source_label,
                road_name=fields.get("RoadName", ""),
                description=desc,
                mile=fields.get("LocationMile", ""),
                stream_url=stream_url,
                image_url=image_url,
                lat=fields.get("PositionLat", ""),
                lon=fields.get("PositionLon", ""),
            )
            parsed.append(cam)

        return parsed

    def fetch_public_sources(self, progress_cb=None) -> Tuple[int, List[str]]:
        updates: dict[str, list[CameraInfo]] = {}
        messages: List[str] = []

        for _, cfg in CCTV_SOURCES.items():
            source_name = cfg["name"]
            if progress_cb:
                progress_cb(f"正在下載 {source_name} 公開監視器清單...")

            fetched = False
            last_err = ""
            for url in cfg["urls"]:
                try:
                    resp = requests.get(url, headers=HTTP_HEADERS, timeout=25)
                    resp.raise_for_status()
                    cams = self._parse_motc_xml(resp.content, source_name)
                    if cams:
                        updates[source_name] = cams
                        messages.append(f"{source_name}：成功載入 {len(cams)} 支鏡頭")
                        fetched = True
                        break
                except Exception as exc:
                    last_err = classify_stream_error(exc, url)

            if not fetched:
                messages.append(f"{source_name} 載入失敗：{last_err}")

        if updates:
            try:
                self._replace_sources(updates)
            except OSError as exc:
                messages.append(f"快取寫入失敗，已保留原清單：{exc}")
        return len(self.cameras), messages

    def fetch_city(self, city: str) -> tuple[int, str]:
        """Download and normalize one official city listing, preserving its last good cache."""
        source = CATALOG_SOURCES[city]
        candidates = [(source.url, source.format)]
        if city == "臺南市":
            candidates.append((TAINAN_RESOURCE + "?handler=GoJson", "html"))
        errors = []
        for url, format_name in candidates:
            try:
                with requests.get(url, headers=HTTP_HEADERS, timeout=(5, 12)) as response:
                    response.raise_for_status()
                    rows = decode_rows(response.content, format_name)
                cameras = self._city_cameras(city, rows)
                if not cameras:
                    raise ValueError("資料沒有可用的鏡頭網址")
                self._replace_sources({city: cameras})
                return len(cameras), (
                    f"{city}｜{source.agency}｜更新 {len(cameras)} 支鏡頭（來源 {len(rows)} 筆）"
                )
            except (requests.RequestException, ValueError, ET.ParseError, OSError, BadZipFile) as exc:
                errors.append(classify_stream_error(exc, url))
        return 0, f"{city} 更新失敗，保留原清單：{'；'.join(errors)}"

    @staticmethod
    def _city_cameras(city: str, rows: list[dict]) -> list[CameraInfo]:
        updated_at = datetime.datetime.now().isoformat(timespec="seconds")
        cameras = {}
        for raw in rows:
            item = {str(k).strip().lower(): str(v).strip() for k, v in raw.items() if v is not None}
            url = item.get("videostreamurl") or item.get("url") or item.get("videoimageurl") or ""
            try:
                parsed = urllib.parse.urlsplit(url)
                if parsed.scheme not in {"https", "http", "rtsp"} or not parsed.hostname or parsed.username is not None:
                    continue
                normalized = parsed._replace(netloc=parsed.netloc.lower(), fragment="").geturl()
            except ValueError:
                continue
            if normalized in cameras:
                continue
            loc = item.get("location") or item.get("surveillancedescription") or item.get("roadsection") or item.get("roadname") or item.get("cctvid") or ""
            lon = item.get("wgsx") or item.get("positionlon") or item.get("px") or ""
            lat = item.get("wgsy") or item.get("positionlat") or item.get("py") or ""
            district = item.get("district") or item.get("townname") or resolve_district(city, loc, lon, lat)
            section_text = loc.removeprefix(city).strip().removeprefix(district).strip()
            roads = tuple(dict.fromkeys((*road_sections(item.get("roadname", "")), *road_sections(section_text))))
            official_id = item.get("cctvid", "")
            url_key = sha256(normalized.encode("utf-8")).hexdigest()[:20]
            # Some sources share an official ID or a location across different camera angles.
            uid = f"{city}:{official_id}:{url_key}" if official_id else f"{city}:{url_key}"
            cameras[normalized] = CameraInfo(
                cctv_id=uid, source=city, road_name=roads[0] if roads else "",
                description=loc or uid, mile="", stream_url=normalized, image_url="",
                lat=lat, lon=lon, city=city, district=district, sections=roads, updated_at=updated_at,
            )
        return list(cameras.values())

    def search(self, keyword: str = "", source_filter: str = "全部") -> List[CameraInfo]:
        tokens = keyword.replace("臺", "台").lower().split()
        results: List[CameraInfo] = []
        for cam in self.cameras:
            if source_filter != "全部" and cam.source != source_filter:
                continue
            if tokens:
                haystack = cam.search_text
                if not all(tok in haystack for tok in tokens):
                    continue
            results.append(cam)
        return results


# ==============================================================================
# 4. 智慧型影像串流讀取器（錯誤保留、重試退避重置、可即時中斷停止）
# ==============================================================================

class SmartStreamReader:
    """
    支援 Multipart MJPEG、靜態 HTTP JPEG 快照、HLS (.m3u8) / RTSP 及本機影片檔。
    特性：
    - 保留最近一次可辨識之分類失敗原因，不被通用重連文字覆蓋。
    - 收到有效影格後自動重設重試等待時間（backoff）。
    - stop(wait=False) 立即停止提供影格，由讀取執行緒關閉 HTTP 連線。
    """

    INITIAL_BACKOFF = 2.0
    MAX_BACKOFF = 15.0
    HTTP_CONNECT_TIMEOUT = 5.0
    HTTP_READ_TIMEOUT = 6.0
    FIRST_FRAME_TIMEOUT = 8.0
    MAX_FRAME_AGE = 6.0
    HTTP_READ_SIZE = 4096
    PAGE_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain", "application/json"})

    def __init__(self, url: str, fallback_image_url: str = "", snapshot_interval: float = SNAPSHOT_INTERVAL_SECONDS):
        self.url = url.strip()
        self.fallback_image_url = fallback_image_url.strip()
        self.snapshot_interval = max(0.2, snapshot_interval)

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._frame_lock = threading.Lock()

        self._latest_frame: Optional[np.ndarray] = None
        self._latest_ts: float = 0.0
        self._latest_monotonic: float = 0.0
        self._first_connection_stamp: float = 0.0
        self._state: str = "connecting"  # connecting | connected | reconnecting | stopped
        self._status_msg: str = "連線中..."
        self._last_error: str = ""
        self._source_page: bool = False
        self._has_received_frame: bool = False
        self._reset_backoff_flag: bool = False

        self._is_network_url = "://" in self.url
        self._is_local_file = os.path.isfile(self.url)

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="SmartStreamReader", daemon=True)
        self._thread.start()

    def stop(self, wait: bool = True, timeout: float = 2.5) -> None:
        """
        立即使目前影格失效。讀取執行緒會在讀取返回或逾時後關閉 HTTP。
        主執行緒呼叫時可設 wait=False，避免凍結介面。
        """
        self._stop_event.set()
        with self._frame_lock:
            self._state = "stopped"
            self._status_msg = "已停止"
            self._latest_frame = None

        # Closing a buffered response from another thread can block on its read lock.

        if wait and self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def get_frame(self) -> Tuple[Optional[np.ndarray], float, str]:
        """相容舊版介面：回傳 (影格, 時間戳, 狀態文字)。"""
        frame, ts, _state, status_msg, _err, _has_frame = self.get_snapshot()
        return frame, ts, status_msg

    def get_snapshot(self, copy_frame: bool = True, newer_than: float = 0.0) -> Tuple[Optional[np.ndarray], float, str, str, str, bool]:
        """
        回傳完整串流快照：
        (frame, frame_ts, state, status_msg, last_error, has_received_frame)
        """
        with self._frame_lock:
            state, status = self._state, self._status_msg
            fresh = state == "connected" and time.monotonic() - self._latest_monotonic < self.frame_age_limit()
            if state == "connected" and not fresh:
                state, status = "stale", "影像已過期，等待新影格或自動重連"
            has_new_frame = fresh and self._latest_frame is not None and self._latest_ts > newer_than
            frame = self._latest_frame.copy() if copy_frame and has_new_frame else None
            return (
                frame,
                self._latest_ts,
                state,
                status,
                self._last_error,
                self._has_received_frame,
            )

    def frame_age_limit(self) -> float:
        """Allow intentionally slow snapshots without showing indefinitely cached frames."""
        return max(self.MAX_FRAME_AGE, self.snapshot_interval + 1.0)

    def can_display(self, stamp: float) -> bool:
        """Check that an encoded/annotated frame still belongs to this live connection."""
        with self._frame_lock:
            age = time.monotonic() - self._latest_monotonic + (self._latest_ts - stamp)
            return (self._state == "connected"
                    and self._first_connection_stamp <= stamp <= self._latest_ts
                    and age < self.frame_age_limit())

    def _set_frame(self, frame: np.ndarray, status: str = "即時串流中") -> None:
        with self._frame_lock:
            if self._stop_event.is_set():
                return
            now = time.monotonic()
            ts = time.time()
            if (self._state != "connected" or now - self._latest_monotonic >= self.frame_age_limit()
                    or ts < self._latest_ts):
                self._first_connection_stamp = ts
            self._latest_frame = frame
            self._latest_ts = ts
            self._latest_monotonic = now
            self._state = "connected"
            self._status_msg = status
            self._last_error = ""
            self._source_page = False
            self._has_received_frame = True
            self._reset_backoff_flag = True

    def _set_connecting(self, status: str = "連線中...") -> None:
        with self._frame_lock:
            if not self._stop_event.is_set():
                self._state = "connecting"
                self._status_msg = status

    def _record_error(self, error_reason: str, *, source_page: bool = False) -> None:
        if not error_reason:
            return
        with self._frame_lock:
            self._last_error = error_reason
            self._source_page = source_page

    def _set_reconnecting(self, wait_sec: float) -> None:
        with self._frame_lock:
            if self._stop_event.is_set():
                return
            self._state = "source_unavailable" if self._source_page else "reconnecting"
            reason = self._last_error or "串流無回應或已中斷"
            prefix = "串流中斷" if self._has_received_frame and not self._source_page else "鏡頭來源暫不可用"
            self._status_msg = f"{prefix}（{reason}），{wait_sec:.0f} 秒後自動重連..."

    def _consume_backoff_reset(self) -> bool:
        with self._frame_lock:
            flag = self._reset_backoff_flag
            self._reset_backoff_flag = False
            return flag

    def _is_likely_http_mjpeg_or_image(self, url: str) -> bool:
        low = url.lower()
        if not (low.startswith("http://") or low.startswith("https://")):
            return False
        if ".m3u8" in low or ".mp4" in low or ".flv" in low:
            return False
        # 臺南等官方來源的網址末端沒有副檔名，以 HTTP Content-Type 判別。
        return True

    def _run_loop(self) -> None:
        """主讀取迴圈：自動判斷串流類型、保留具體錯誤原因並在收到有效影格後重設退避時間。"""
        backoff = self.INITIAL_BACKOFF

        while not self._stop_event.is_set():
            try:
                # 情況 1：非網路網址且本機檔案不存在
                if not self._is_network_url and not os.path.isfile(self.url):
                    self._record_error("找不到本機影片檔案")
                    self._set_reconnecting(backoff)
                    self._stop_event.wait(backoff)
                    backoff = min(backoff * 1.5, self.MAX_BACKOFF)
                    continue

                # 情況 2：本機影片檔
                if self._is_local_file or (not self._is_network_url and os.path.isfile(self.url)):
                    ok = self._read_opencv(self.url, is_file=True)
                    if self._stop_event.is_set():
                        break
                    if ok:
                        backoff = self.INITIAL_BACKOFF
                        self._stop_event.wait(0.3)
                        continue
                    self._set_reconnecting(backoff)
                    self._stop_event.wait(backoff)
                    backoff = min(backoff * 1.5, self.MAX_BACKOFF)
                    continue

                # 情況 3：HTTP MJPEG / 靜態快照優先以 requests 讀取
                if self._is_likely_http_mjpeg_or_image(self.url):
                    ok, should_try_opencv = self._read_http_stream_or_snapshot(self.url)
                    if not ok and should_try_opencv and not self._stop_event.is_set():
                        self._read_opencv(self.url, is_file=False)
                else:
                    ok = self._read_opencv(self.url, is_file=False)
                    if not ok and self.fallback_image_url and not self._stop_event.is_set():
                        self._read_http_stream_or_snapshot(self.fallback_image_url)

            except Exception as exc:
                if not self._stop_event.is_set():
                    self._record_error(classify_stream_error(exc, self.url))

            if self._stop_event.is_set():
                break

            # 若上一輪曾經收到有效影格，重連退避時間重設為初始值
            if self._consume_backoff_reset():
                backoff = self.INITIAL_BACKOFF

            self._set_reconnecting(backoff)
            self._stop_event.wait(backoff)
            backoff = min(backoff * 1.5, self.MAX_BACKOFF)

    def _reject_camera_page(self, response: requests.Response) -> bool:
        """Reject ordinary web pages before decoding or passing to OpenCV."""
        media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if media_type not in self.PAGE_MEDIA_TYPES:
            return False
        host = extract_host(response.url or self.url)
        where = f"（{host}）" if host else ""
        self._record_error(
            f"鏡頭來源回傳網頁或文字（HTTP {response.status_code}，{media_type}）{where}，未收到影像",
            source_page=True,
        )
        return True

    def _read_http_stream_or_snapshot(self, target_url: str) -> Tuple[bool, bool]:
        """
        讀取 HTTP Multipart MJPEG 或單張 JPEG 快照。
        回傳：(是否成功讀取過有效影格, 失敗時是否建議改用 OpenCV 嘗試)
        """
        self._set_connecting("連線 HTTP 監視器串流中...")
        if self._stop_event.is_set():
            return False, False
        sess = requests.Session()
        resp: Optional[requests.Response] = None

        got_any = False
        timeout = (self.HTTP_CONNECT_TIMEOUT, self.HTTP_READ_TIMEOUT)
        try:
            request_started = time.monotonic()
            resp = sess.get(target_url, headers=HTTP_HEADERS, stream=True, timeout=timeout, verify=True)
            resp.raise_for_status()
            if self._reject_camera_page(resp):
                return False, False
            content_type = resp.headers.get("Content-Type", "").lower()

            # 情況 A：單張靜態圖片快照 -> 定時輪詢模式
            if "image/jpeg" in content_type or "image/png" in content_type:
                raw_bytes = resp.content
                resp.close()

                frame = cv2.imdecode(np.frombuffer(raw_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
                if frame is None:
                    self._record_error("影像無法解碼（快照內容損毀或非有效圖片）")
                    return False, False

                self._set_frame(frame, "HTTP 快照輪詢中")
                got_any = True

                while not self._stop_event.is_set():
                    remaining = self.snapshot_interval - (time.monotonic() - request_started)
                    if self._stop_event.wait(max(0.0, remaining)):
                        break
                    try:
                        request_started = time.monotonic()
                        with sess.get(target_url, headers=HTTP_HEADERS, stream=True,
                                      timeout=timeout, verify=True) as r2:
                            r2.raise_for_status()
                            if self._reject_camera_page(r2):
                                return got_any, False
                            frm = cv2.imdecode(np.frombuffer(r2.content, dtype=np.uint8), cv2.IMREAD_COLOR)
                        if frm is None:
                            self._record_error("影像無法解碼（快照回傳無效影像）")
                            return got_any, False
                        self._set_frame(frm, "HTTP 快照輪詢中")
                    except Exception as exc:
                        if not self._stop_event.is_set():
                            self._record_error(classify_stream_error(exc, target_url))
                        return got_any, False
                return got_any, False

            # 情況 B：Multipart MJPEG 串流
            if "multipart" in content_type or "octet-stream" in content_type or content_type == "":
                buf = bytearray()
                decode_errors = 0
                deadline = time.monotonic() + self.FIRST_FRAME_TIMEOUT

                # Unlike iter_content(n), read1(n) can return a short multipart body
                # immediately without waiting for the next image to fill the block.
                while not self._stop_event.is_set():
                    chunk = resp.raw.read1(self.HTTP_READ_SIZE, decode_content=True)
                    if self._stop_event.is_set() or not chunk:
                        break
                    if time.monotonic() >= deadline:
                        self._record_error("串流停滯（未收到新影格）" if got_any else "首幀等待逾時")
                        return got_any, False
                    buf.extend(chunk)
                    if len(buf) > 2 * 1024 * 1024:
                        buf = buf[-512 * 1024:]

                    while not self._stop_event.is_set():
                        start_idx = buf.find(b"\xff\xd8")
                        end_idx = buf.find(b"\xff\xd9", start_idx + 2) if start_idx != -1 else -1
                        if end_idx == -1:
                            break
                        jpg_bytes = bytes(buf[start_idx : end_idx + 2])
                        del buf[: end_idx + 2]
                        frame = cv2.imdecode(np.frombuffer(jpg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
                        if frame is not None:
                            got_any = True
                            decode_errors = 0
                            self._set_frame(frame, "MJPEG 即時串流中")
                            deadline = time.monotonic() + self.MAX_FRAME_AGE
                        else:
                            decode_errors += 1
                            if decode_errors >= 5:
                                self._record_error("影像無法解碼（MJPEG 影格損毀）")
                                return got_any, False

                if not self._stop_event.is_set() and not got_any:
                    self._record_error("無影格（串流已關閉且未收到有效影像）")
                elif not self._stop_event.is_set() and got_any:
                    self._record_error("串流已由遠端中止")
                return got_any, False

            # 其他格式（例如 video/mp4、application/vnd.apple.mpegurl）交由 OpenCV 嘗試
            return False, True

        except Exception as exc:
            if not self._stop_event.is_set():
                reason = classify_stream_error(exc, target_url)
                if reason.startswith("連線逾時") and resp is not None:
                    reason = "串流讀取逾時" if got_any else "首幀讀取逾時"
                self._record_error(reason)
            return got_any, False
        finally:
            try:
                if resp is not None:
                    resp.close()
            finally:
                sess.close()

    def _read_opencv(self, source: str, is_file: bool = False) -> bool:
        """使用 OpenCV VideoCapture 讀取 RTSP / HLS (.m3u8) / 本機影片。"""
        self._set_connecting("開啟本機影片中..." if is_file else "透過 OpenCV 連線串流中...")
        cap = cv2.VideoCapture(source)
        if not cap.isOpened():
            cap.release()
            if not self._stop_event.is_set():
                if is_file:
                    self._record_error("影像無法解碼（OpenCV 無法開啟此影片檔）")
                else:
                    host = extract_host(source)
                    host_hint = f"（{host}）" if host else ""
                    self._record_error(f"無法開啟串流或無影格回應{host_hint}")
            return False

        fps = cap.get(cv2.CAP_PROP_FPS)
        frame_delay = (1.0 / fps) if (is_file and fps and 1 <= fps <= 120) else 0.0
        got_any = False
        fail_count = 0

        try:
            while not self._stop_event.is_set():
                t0 = time.time()
                ret, frame = cap.read()
                if not ret or frame is None:
                    fail_count += 1
                    if is_file or fail_count >= 25:
                        if not is_file and not self._stop_event.is_set():
                            self._record_error("無影格（連續讀取失敗或串流中斷）")
                        break
                    self._stop_event.wait(0.1)
                    continue

                fail_count = 0
                got_any = True
                self._set_frame(frame, "本機影片分析中" if is_file else "即時串流連線中")

                if frame_delay > 0:
                    elapsed = time.time() - t0
                    if elapsed < frame_delay:
                        self._stop_event.wait(frame_delay - elapsed)
        finally:
            cap.release()

        if is_file and not got_any and not self._stop_event.is_set():
            self._record_error("本機影片無有效影格或無法解碼")
        return got_any


# ==============================================================================
# 5. YOLO 車輛與行人偵測、追蹤與計數核心引擎
# ==============================================================================

@dataclass
class CrossingTrack:
    """Confirmed side and class evidence for one tracked object."""

    side: int = 0
    pending_side: int = 0
    pending_frames: int = 0
    class_votes: dict[str, float] = field(default_factory=dict)
    class_hits: dict[str, int] = field(default_factory=dict)
    last_motorcycle: float = float("-inf")

    def add_evidence(self, key: str, confidence: float) -> None:
        self.class_votes[key] = self.class_votes.get(key, 0.0) + confidence
        if confidence > 0:
            self.class_hits[key] = self.class_hits.get(key, 0) + 1

    def observe(self, y: int, line: int, band: int, key: str, confidence: float) -> str | None:
        self.add_evidence(key, confidence)
        observed = -1 if y < line - band else 1 if y > line + band else 0
        if observed == 0 or observed == self.side:
            self.pending_side = self.pending_frames = 0
            return None
        if observed != self.pending_side:
            self.pending_side, self.pending_frames = observed, 1
            return None
        self.pending_frames += 1
        if self.pending_frames < 2:
            return None
        previous = self.side
        self.side = observed
        self.pending_side = self.pending_frames = 0
        if previous == 0:
            return None
        return "up" if observed < previous else "down"

    def best_class(self, relative_speed: float = 0.0) -> str:
        strongest = max(self.class_votes, key=self.class_votes.__getitem__)
        if strongest != "person":
            return strongest
        motor_evidence = self.class_votes.get("motorcycle", 0)
        if relative_speed >= 1.6 and self.class_hits.get("motorcycle", 0) >= 2 and motor_evidence >= 0.4 * self.class_votes["person"]:
            return "motorcycle"
        return strongest


RIDER_HOLD_SECONDS = 0.8


@dataclass(frozen=True)
class RiderLink:
    motorcycle_id: int
    stamp: float
    rider_box: tuple[int, int, int, int]
    motorcycle_box: tuple[int, int, int, int]
    hits: int

    def project(self, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        dx = (box[0] + box[2] - self.rider_box[0] - self.rider_box[2]) // 2
        dy = box[3] - self.rider_box[3]
        x1, y1, x2, y2 = self.motorcycle_box
        return x1 + dx, y1 + dy, x2 + dx, y2 + dy


class YOLOTrafficAnalyzer:
    """
    整合 Ultralytics YOLO 與 ByteTrack 多目標追蹤演算法。
    支援越線計數（line）與獨立追蹤 ID 計數（unique_id）。
    """

    def __init__(self, model_path: str = "yolo11n.pt"):
        if not ULTRALYTICS_AVAILABLE:
            raise RuntimeError("尚未安裝 ultralytics 套件，請先執行：pip install ultralytics")
        self.model_path = model_path
        self.model = YOLO(model_path)
        self.reset_state()

    def reset_state(self) -> None:
        self.total_counts: Dict[str, int] = {k: 0 for k in COUNT_KEYS}
        self.interval_counts: Dict[str, int] = {k: 0 for k in COUNT_KEYS}
        self.direction_totals = {key: 0 for key in DIRECTION_COLUMNS}
        self.direction_interval = dict(self.direction_totals)
        self.count_mode = None
        self.travel_samples: dict[str, tuple[int, float]] = {"up": (0, 0.0), "down": (0, 0.0)}
        self.observed_seconds = 0.0
        self.review_count = 0
        self.pending_people: dict[tuple[int, str | None], tuple[float, bool]] = {}
        self.reset_tracking()

    def reset_tracking(self) -> None:
        """Drop track history when identity continuity cannot be established."""
        self.finish_pending_people()
        predictor = getattr(self.model, "predictor", None)
        for tracker in getattr(predictor, "trackers", ()):
            tracker.reset()
        self.track_seen_frames: dict[int, int] = {}
        self.counted_ids: set[int] = set()
        self.counted_directions: set[tuple[int, str]] = set()
        self.crossing_tracks: dict[int, CrossingTrack] = {}
        self.motion_tracks: dict[int, MotionEvidence] = {}
        self.segment_tracks: dict[int, SegmentPass] = {}
        self.rider_links: dict[int, RiderLink] = {}
        self.measured_tracks: set[tuple[int, str]] = set()
        self.track_trails: dict[int, list[tuple[int, int]]] = {}
        self.track_last_seen: dict[int, float] = {}
        self._last_prune = time.monotonic()
        self.last_observed_stamp: float | None = None

    def travel_summary(self) -> dict:
        return {**self.travel_samples, "observed_seconds": self.observed_seconds}

    def _record_count(self, key: str, direction: str | None = None) -> None:
        self.total_counts[key] += 1
        self.interval_counts[key] += 1
        if direction is not None:
            bucket = f"{'person' if key == 'person' else 'vehicles'}_{direction}"
            self.direction_totals[bucket] += 1
            self.direction_interval[bucket] += 1
            detail = f"{key}_{direction}"
            if detail != bucket:
                self.direction_totals[detail] = self.direction_totals.get(detail, 0) + 1

    def finish_pending_people(self, now: float = float("inf")) -> None:
        """Give rider association a short window before committing person events."""
        for event, (deadline, review) in list(self.pending_people.items()):
            if deadline > now:
                continue
            del self.pending_people[event]
            if review:
                self.review_count += 1
            else:
                self._record_count("person", event[1])

    def _record_track_event(self, track_id: int, key: str, direction: str | None,
                            motion: MotionEvidence, now: float) -> None:
        if key == "person":
            review = motion.velocity is not None and motion.speed >= 2.6
            self.pending_people[(track_id, direction)] = (now + RIDER_HOLD_SECONDS, review)
        else:
            self._record_count(key, direction)

    def _prepare_rider_tracks(self, observations: list, now: float) -> tuple[list, set[int]]:
        """Use a single motorcycle identity and bridge a brief body-box occlusion."""
        observations = list(observations)
        visible = {track_id for _, _, _, track_id, motion, _ in observations if motion is not None}
        projected = set()
        motorcycles = [(box, score, track_id, motion) for box, key, score, track_id, motion, _ in observations
                       if key == "motorcycle" and motion is not None]
        riders = set()
        for box, key, _, track_id, motion, _ in observations.copy():
            if key != "person" or motion is None:
                continue
            matches = [
                (motor_box, motor_id) for motor_box, _, motor_id, motor_motion in motorcycles
                if shares_motorcycle(box, motor_box, motion, motor_motion)
            ]
            if len(matches) == 1:
                motor_box, motor_id = matches[0]
                previous = self.rider_links.get(track_id)
                same = previous and previous.motorcycle_id == motor_id and now - previous.stamp <= RIDER_HOLD_SECONDS
                hits = min(2, previous.hits + 1) if same else 1
                self.rider_links[track_id] = RiderLink(motor_id, now, box, motor_box, hits)
                if hits < 2:
                    continue
            else:
                link = self.rider_links.get(track_id)
                if link is None or link.hits < 2:
                    continue
                if now - link.stamp > RIDER_HOLD_SECONDS or len(matches) > 1 or link.motorcycle_id in visible:
                    self.rider_links.pop(track_id, None)
                    continue
                # Limit extrapolation to plausible movement from the last observed pair.
                elapsed = now - link.stamp
                travel = max(abs(box[3] - link.rider_box[3]), abs(box[0] - link.rider_box[0]))
                if travel > (box[3] - box[1]) * (0.5 + 4 * elapsed):
                    self.rider_links.pop(track_id, None)
                    continue
                motor_id = link.motorcycle_id
                shifted = link.project(box)
                if motor_id not in projected:
                    evidence = self.motion_tracks.get(motor_id)
                    if evidence is None:
                        continue
                    x1, y1, x2, y2 = shifted
                    evidence.update(now, (x1 + x2) / 2, y2, y2 - y1)
                    observations.append((shifted, "motorcycle", None, motor_id, evidence, TARGET_CLASSES[3]))
                    projected.add(motor_id)
            riders.add(track_id)
            for direction in ("up", "down", None):
                self.pending_people.pop((track_id, direction), None)
        return observations, riders

    def pop_interval_counts(self) -> Dict[str, int]:
        snapshot = dict(self.interval_counts)
        if self.count_mode == "line":
            snapshot.update(self.direction_interval)
        self.interval_counts = {k: 0 for k in COUNT_KEYS}
        self.direction_interval = {key: 0 for key in DIRECTION_COLUMNS}
        return snapshot

    def process_frame(
        self,
        frame: np.ndarray,
        conf_threshold: float = 0.35,
        count_mode: str = "line",
        line_ratio: float = 0.60,
        road_view: RoadView | None = None,
        frame_timestamp: float | None = None,
    ) -> Tuple[np.ndarray, dict]:
        h, w = frame.shape[:2]
        line_y = int(h * max(0.1, min(0.9, line_ratio)))
        band = max(3, round(h * 0.012))
        self.count_mode = count_mode
        now = frame_timestamp if frame_timestamp is not None else time.monotonic()
        annotated = frame.copy()
        parked_now = 0
        motorcycle_floor = max(0.10, conf_threshold - 0.12)

        results = self.model.track(
            frame,
            persist=True,
            tracker="bytetrack.yaml",
            classes=list(TARGET_CLASSES.keys()),
            conf=min(conf_threshold, motorcycle_floor),
            verbose=False,
        )

        if road_view is not None:
            if self.last_observed_stamp is not None:
                elapsed = now - self.last_observed_stamp
                if 0 < elapsed <= TRACK_GAP_SECONDS:
                    self.observed_seconds += elapsed
            self.last_observed_stamp = now
            for first, second in road_view_lines(road_view, w, h):
                cv2.line(annotated, first, second, (255, 190, 60), 2)
        if count_mode == "line":
            left, right = road_view.bounds(line_y / h) if road_view is not None else (0, 1)
            cv2.line(annotated, (int(w * left), line_y), (int(w * right), line_y), (0, 255, 255), 2)
            for y in (line_y - band, line_y + band):
                cv2.line(annotated, (int(w * left), y), (int(w * right), y), (0, 130, 150), 1)
            cv2.putText(
                annotated,
                f"COUNTING LINE ({int(line_ratio * 100)}%)",
                (12, max(24, line_y - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 255, 255),
                2,
                cv2.LINE_AA,
            )

        if results and results[0].boxes is not None and len(results[0].boxes) > 0:
            boxes = results[0].boxes
            xyxy_list = boxes.xyxy.cpu().numpy()
            cls_list = boxes.cls.cpu().numpy().astype(int)
            conf_list = boxes.conf.cpu().numpy()
            ids_list = (
                boxes.id.cpu().numpy().astype(int)
                if boxes.id is not None
                else [-1] * len(xyxy_list)
            )

            observations = []
            for box, cls_id, score, track_id in zip(xyxy_list, cls_list, conf_list, ids_list):
                if cls_id not in TARGET_CLASSES:
                    continue
                key = TARGET_CLASSES[cls_id]["key"]
                if key != "motorcycle" and score < conf_threshold:
                    continue
                x1, y1, x2, y2 = map(int, box)
                coords = (x1, y1, x2, y2)
                motion = None
                if track_id != -1:
                    motion = self.motion_tracks.setdefault(track_id, MotionEvidence())
                    motion.update(now, (x1 + x2) / 2, y2, y2 - y1)
                observations.append((coords, key, float(score), track_id, motion, TARGET_CLASSES[cls_id]))

            observations, riders = self._prepare_rider_tracks(observations, now)
            for box, key, conf, track_id, motion, meta in observations:
                x1, y1, x2, y2 = box
                cx = (x1 + x2) // 2
                cy = y2 if count_mode == "line" else (y1 + y2) // 2
                color = meta["color"]
                label_override = ""
                if motion is not None:
                    evidence_score = conf or 0.0
                    motorcycle_continuity = conf is None
                    self.track_last_seen[track_id] = now
                    self.track_seen_frames[track_id] = self.track_seen_frames.get(track_id, 0) + 1
                    track = self.crossing_tracks.setdefault(track_id, CrossingTrack())
                    on_road = road_view is None or road_view.on_road(cx / w, y2 / h)
                    rider = track_id in riders
                    if key == "motorcycle" and conf is not None:
                        track.last_motorcycle = now
                    if (key == "person" and not rider and track.class_hits.get("motorcycle", 0) >= 2
                            and now - track.last_motorcycle <= RIDER_HOLD_SECONDS):
                        key = "motorcycle"
                        evidence_score = 0.0
                        motorcycle_continuity = True
                        label_override = "Motorcycle (tracked)"
                    if rider:
                        label_override = "Motorcycle rider"
                        self.segment_tracks.pop(track_id, None)
                        self.crossing_tracks.pop(track_id, None)
                    elif key in MOTOR_VEHICLES and not on_road:
                        label_override = "Curb"
                        if motion.stationary(now):
                            label_override = "Parked"
                            parked_now += 1
                            color = (148, 148, 148)
                        self.segment_tracks.pop(track_id, None)
                        self.crossing_tracks.pop(track_id, None)
                    else:
                        trail = self.track_trails.setdefault(track_id, [])
                        trail.append((cx, cy))
                        del trail[:-15]
                        for before, after in zip(trail, trail[1:]):
                            cv2.line(annotated, before, after, color, 2)

                        if count_mode == "line":
                            direction = track.observe(cy, line_y, band, key, evidence_score)
                            resolved = "motorcycle" if motorcycle_continuity else track.best_class(motion.speed)
                            if direction and (track_id, direction) not in self.counted_directions:
                                self.counted_directions.add((track_id, direction))
                                self._record_track_event(track_id, resolved, direction, motion, now)
                        else:
                            track.add_evidence(key, evidence_score)
                            resolved = "motorcycle" if motorcycle_continuity else track.best_class(motion.speed)
                            moved = resolved not in MOTOR_VEHICLES or motion.clearly_moved(y2 - y1)
                            if track_id not in self.counted_ids and self.track_seen_frames[track_id] >= 2 and moved:
                                self.counted_ids.add(track_id)
                                self._record_track_event(track_id, resolved, None, motion, now)

                        if resolved == "motorcycle" and track.class_hits.get("motorcycle", 0) >= 2:
                            for pending_direction in ("up", "down", None):
                                if self.pending_people.pop((track_id, pending_direction), None) is not None:
                                    self._record_count("motorcycle", pending_direction)

                        if road_view is not None and on_road:
                            passage = self.segment_tracks.setdefault(track_id, SegmentPass())
                            sample = passage.observe(now, y2 / h, road_view)
                            if sample:
                                direction, duration = sample
                                vehicle = resolved in MOTOR_VEHICLES
                                if vehicle and (track_id, direction) not in self.measured_tracks:
                                    self.measured_tracks.add((track_id, direction))
                                    n, total_time = self.travel_samples[direction]
                                    self.travel_samples[direction] = (n + 1, total_time + duration)

                cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)
                cv2.circle(annotated, (cx, cy), 3, color, -1)
                id_txt = f"#{track_id}" if track_id != -1 else ""
                score_text = f"{conf:.2f}" if conf is not None else "(tracked)"
                label = f"{label_override or meta['en']} {id_txt} {score_text}".strip()
                (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                cv2.rectangle(annotated, (x1, max(0, y1 - th - 8)), (x1 + tw + 6, y1), color, -1)
                cv2.putText(
                    annotated,
                    label,
                    (x1 + 3, max(12, y1 - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.5,
                    (15, 15, 15),
                    1,
                    cv2.LINE_AA,
                )

        self.finish_pending_people(now)
        if now - self._last_prune >= TRACK_GAP_SECONDS:
            self.rider_links = {key: link for key, link in self.rider_links.items()
                                if now - link.stamp <= RIDER_HOLD_SECONDS}
            for track_id, seen in list(self.track_last_seen.items()):
                if now - seen > TRACK_GAP_SECONDS:
                    self.track_last_seen.pop(track_id)
                    self.track_seen_frames.pop(track_id, None)
                    self.crossing_tracks.pop(track_id, None)
                    self.motion_tracks.pop(track_id, None)
                    self.segment_tracks.pop(track_id, None)
                    self.track_trails.pop(track_id, None)
            self._last_prune = now

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        veh_sum = (
            self.total_counts["car"]
            + self.total_counts["motorcycle"]
            + self.total_counts["bus"]
            + self.total_counts["truck"]
            + self.total_counts["bicycle"]
        )
        hud_text = (
            f"{now_str} | Vehicles: {veh_sum} "
            f"(Car:{self.total_counts['car']} Moto:{self.total_counts['motorcycle']} "
            f"Bus:{self.total_counts['bus']} Truck:{self.total_counts['truck']}) "
            f"| Person: {self.total_counts['person']}"
        )
        cv2.rectangle(annotated, (0, 0), (w, 30), (15, 23, 42), -1)
        cv2.putText(
            annotated,
            hud_text,
            (10, 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            (248, 250, 252),
            1,
            cv2.LINE_AA,
        )

        totals = dict(self.total_counts)
        if count_mode == "line":
            totals.update(self.direction_totals)
        totals["parked_now"] = parked_now
        totals["review_count"] = self.review_count
        if road_view is not None:
            totals["travel_summary"] = self.travel_summary()
        return annotated, totals


# ==============================================================================
# 6. 獨立工作階段封裝（避免重啟與停止競態、確保尾段最多寫入一次）
# ==============================================================================

FUCHIEN_URL = "https://trafficvideo.tainan.gov.tw" + FUCHIEN_CAMERA_SUFFIX
PRECONNECT = datetime.timedelta(seconds=15)
TAIPEI = datetime.timezone(datetime.timedelta(hours=8))


@dataclass
class LocalObservation:
    """One scheduled window. Timestamps are local receipt times, never camera time."""
    start: float
    end: float
    first: float | None = None
    last: float | None = None
    frames: int = 0
    duplicates: int = 0
    interrupted: bool = False
    failed: bool = False
    digest: bytes | None = None

    def accept(self, frame: np.ndarray, stamp: float) -> bool:
        if not self.start <= stamp < self.end or (self.last is not None and stamp <= self.last):
            return False
        signature = sha256(np.ascontiguousarray(frame)).digest()
        if signature == self.digest:
            self.duplicates += 1
            if self.last is not None and stamp - self.last > TRACK_GAP_SECONDS:
                self.interrupted = True
            return False
        self.digest = signature
        return True

    def analyzed(self, stamp: float) -> None:
        if self.first is None:
            self.first = stamp
        self.last = stamp
        self.frames += 1

    def save(self, session, analyzer, stopped: float) -> Path:
        def iso(stamp):
            return datetime.datetime.fromtimestamp(stamp, TAIPEI).isoformat() if stamp is not None else None

        duration = self.end - self.start
        summary = analyzer.travel_summary() if analyzer and self.frames else {}
        valid = min(duration, summary.get("observed_seconds", 0.0))
        if self.failed or analyzer is None:
            state = "error"
        elif not self.frames:
            state = "no_frames"
        elif (self.interrupted or stopped < self.end or self.first - self.start > TRACK_GAP_SECONDS
              or self.end - self.last > TRACK_GAP_SECONDS):
            state = "interrupted"
        elif valid < duration * 0.95 or self.frames < 3:
            state = "insufficient"
        else:
            state = "observed"

        usable = state == "observed"
        los = {"up": None, "down": None}
        if usable and session.road_view:
            _, rows = describe_los(session.road_view, summary)
            for key, row in zip(los, rows):
                if row[-1] != "—":
                    los[key] = row[-1]
        result = {
            "schema": "fuchien.line.v1", "camera": FUCHIEN_URL, "timezone": "Asia/Taipei",
            "start": iso(self.start), "end": iso(self.end),
            "first_frame": iso(self.first), "last_frame": iso(self.last),
            "valid_seconds": round(valid, 6), "frames": self.frames, "duplicates": self.duplicates,
            "state": state, "line_ratio": session.line_ratio, "confidence": session.confidence,
            "counts": {k: analyzer.total_counts[k] for k in COUNT_KEYS} if usable else None,
            "directions": {k: analyzer.direction_totals[k] for k in DIRECTION_COLUMNS} if usable else None,
            "los": los,
            "samples": {key: summary.get(key, (0, 0))[0] for key in los},
            "cycles": valid / session.road_view.cycle_seconds if (
                session.road_view and session.road_view.cycle_seconds
            ) else None,
        }
        folder = Path(session.output_dir)
        folder.mkdir(parents=True, exist_ok=True)
        date = datetime.datetime.fromtimestamp(self.start, TAIPEI)
        path = folder / f"fuchien-{date:%Y%m%d-%H%M}-{time.time_ns()}.json"
        with path.open("x", encoding="utf-8") as out:
            json.dump(result, out, ensure_ascii=False, allow_nan=False, indent=2)
        return path


@dataclass
class MonitoringSession:
    """每次即時監控或排程截取的獨立工作階段物件。"""
    session_id: int
    camera: CameraInfo
    mode: str  # "live" | "schedule"
    model_path: str
    interval_min: int
    record_video: bool
    save_snap: bool
    snap_min: int
    output_dir: str
    snapshot_interval: float
    confidence: float = 0.35
    count_mode: str = "line"
    line_ratio: float = 0.60
    road_view: RoadView | None = None

    stop_event: threading.Event = field(default_factory=threading.Event)
    finalized_event: threading.Event = field(default_factory=threading.Event)
    stream_reader: Optional[SmartStreamReader] = None
    shared_reader: bool = False
    earliest_frame_ts: float = 0.0
    observation: LocalObservation | None = None
    stopped_at: float | None = None
    worker_thread: Optional[threading.Thread] = None

    has_analyzed_frame: bool = False
    last_frame_dt: Optional[datetime.datetime] = None
    cleanup_error: Optional[str] = None
    _flush_lock: threading.Lock = field(default_factory=threading.Lock)
    _tail_flushed: bool = False

    def request_stop(self) -> None:
        """非阻塞要求本工作階段停止並主動中斷所屬串流連線。"""
        self.stopped_at = self.stopped_at or time.time()
        self.stop_event.set()
        reader = self.stream_reader
        if reader is not None and not self.shared_reader:
            reader.stop(wait=False)

    def claim_tail_flush(self) -> bool:
        """確保同一工作階段的尾段統計最多只寫入資料庫一次。"""
        with self._flush_lock:
            if self._tail_flushed:
                return False
            self._tail_flushed = True
            return True

    def is_finished(self) -> bool:
        thread_done = (self.worker_thread is None) or (not self.worker_thread.is_alive())
        return self.finalized_event.is_set() and thread_done


# ==============================================================================
# 7. 桌面圖形化主應用程式（Tkinter Dark Dashboard）
# ==============================================================================

class TaiwanCCTVYoloApp:
    """
    主桌面視窗：整合監視器搜尋、YOLO 即時辨識、日期區間自動排程截取與報表查詢匯出。
    """

    STOP_TIMEOUT_SEC = 8.0

    def __init__(
        self,
        root: tk.Tk,
        db_path: Optional[str] = None,
        cache_path: Optional[str] = None,
    ):
        self.root = root
        self.root.title("台灣公開監視器 YOLO 車流與行人自動排程統計系統")
        self.root.geometry("1360x860")
        self.root.minsize(1120, 720)

        resolved_db = db_path or os.environ.get("CCTV_DB_PATH") or "traffic_stats.db"
        resolved_cache = cache_path or os.environ.get("CCTV_CACHE_PATH") or "taiwan_cctv_cache.json"

        # 核心後端元件
        self.db = TrafficDatabase(resolved_db)
        self.fetcher = TaiwanCCTVFetcher(resolved_cache)

        # YOLO 模型快取（由背景執行緒在模型鎖下安全載入與推論）
        self._model_lock = threading.Lock()
        self.analyzer: Optional[YOLOTrafficAnalyzer] = None
        self.loaded_model_path: str = ""

        # 工作階段與非阻塞停止狀態管理
        self.selected_camera: Optional[CameraInfo] = None
        self.preview_camera: Optional[CameraInfo] = None
        self.preview_road_view: RoadView | None = None
        self.los_camera: CameraInfo | None = None
        self._last_los_table_update = float("-inf")
        self.preview_reader: Optional[SmartStreamReader] = None
        self._preview_frame_ts = 0.0
        self._session_seq: int = 0
        self.active_session_id: int = 0
        self.current_session: Optional[MonitoringSession] = None
        self.is_monitoring: bool = False
        self.is_stopping: bool = False
        self._is_closing: bool = False
        self._stop_callbacks: List[Callable[[], None]] = []

        # 排程控制狀態
        self.schedule_active: bool = False
        self.schedule_thread: Optional[threading.Thread] = None
        self.schedule_stop_event = threading.Event()
        self.schedule_config: dict = {}

        # 執行緒安全的 UI 佇列（以 session_id 隔離，防止舊工作階段覆蓋新狀態）
        self.ui_frame_queue: "queue.Queue[Tuple[int, np.ndarray, Dict[str, int], datetime.datetime]]" = queue.Queue(maxsize=2)
        self.ui_event_queue: "queue.Queue[Tuple[int, str, dict]]" = queue.Queue()
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self._latest_photo: Optional[ImageTk.PhotoImage] = None

        # 記錄目前畫面狀態，避免重複刷新相同文字
        self._ui_has_frame_for_session: bool = False
        self._last_banner_sig: Tuple[str, str] = ("", "")
        self._last_top_status: str = ""
        self._last_freshness_sig: Tuple[str, str] = ("", "")
        self._last_preview_placeholder: str = ""

        # 介面變數與樣式建構
        self._init_tk_vars()
        self._setup_theme()
        self._build_ui()

        self._refresh_camera_tree()
        self._refresh_history_table()
        self._poll_ui_queues()

        if not ULTRALYTICS_AVAILABLE:
            self._log("[警告] 尚未安裝 ultralytics 套件，請在終端機執行：pip install ultralytics")
            self._set_banner("尚未安裝 ultralytics，請先執行 pip install ultralytics 後重啟程式", level="warn")
        else:
            cached_n = len(self.fetcher.cameras)
            if cached_n > 0:
                self._set_banner(f"已從本地快取載入 {cached_n} 支台灣公開監視器，可直接搜尋或點選更新清單。", level="info")
            else:
                self._set_banner("請點擊「下載國道／省道公開鏡頭」以載入台灣監視器清單。", level="info")

        self.root.protocol("WM_DELETE_WINDOW", self._on_closing)

    def _init_tk_vars(self) -> None:
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        next_week_str = (datetime.date.today() + datetime.timedelta(days=7)).strftime("%Y-%m-%d")

        # 搜尋與來源變數
        self.var_search_kw = tk.StringVar(value="")
        self.var_source_filter = tk.StringVar(value="全部")
        self.var_manual_url = tk.StringVar(value="")
        self.var_district = tk.StringVar(value="全部")
        self.var_road = tk.StringVar(value="全部")
        self.var_catalog_status = tk.StringVar()
        self.var_camera_page = tk.StringVar()
        self._camera_page = 0
        self._catalog_busy = False

        # YOLO 模型設定變數
        self.var_model_path = tk.StringVar(value="yolo11n.pt")
        self.var_conf = tk.DoubleVar(value=0.35)
        self.var_count_mode = tk.StringVar(value="line")
        self.var_line_ratio = tk.DoubleVar(value=0.60)
        self.var_snapshot_sec = tk.DoubleVar(value=SNAPSHOT_INTERVAL_SECONDS)

        # 即時統計顯示變數（未取得第一個辨識結果前為「—」）
        self.var_cnt_car = tk.StringVar(value=NO_DATA_MARK)
        self.var_cnt_moto = tk.StringVar(value=NO_DATA_MARK)
        self.var_cnt_bus = tk.StringVar(value=NO_DATA_MARK)
        self.var_cnt_truck = tk.StringVar(value=NO_DATA_MARK)
        self.var_cnt_bike = tk.StringVar(value=NO_DATA_MARK)
        self.var_cnt_vehicle_total = tk.StringVar(value=NO_DATA_MARK)
        self.var_cnt_person = tk.StringVar(value=NO_DATA_MARK)
        self.var_directions = {key: tk.StringVar() for key in ("vehicles", *COUNT_KEYS)}
        self.var_stream_status = tk.StringVar(value="待命中")
        self.var_data_freshness = tk.StringVar(value="尚未開始辨識（統計數值將於第一個辨識畫面送達後更新）")
        self.var_selected_cam_label = tk.StringVar(value="尚未選擇監視器鏡頭")

        # 日期區間自動排程變數
        self.var_sched_start_date = tk.StringVar(value=today_str)
        self.var_sched_end_date = tk.StringVar(value=next_week_str)
        self.var_sched_daily_start = tk.StringVar(value="07:00")
        self.var_sched_daily_end = tk.StringVar(value="19:00")
        self.var_sched_interval_min = tk.IntVar(value=5)
        self.var_local_report = tk.BooleanVar(value=False)
        self.var_sched_record_video = tk.BooleanVar(value=False)
        self.var_sched_save_snap = tk.BooleanVar(value=True)
        self.var_sched_snap_min = tk.IntVar(value=15)
        self.var_sched_output_dir = tk.StringVar(value=os.path.abspath("captured_output"))
        self.var_sched_status = tk.StringVar(value="排程未啟動")

        # 報表查詢變數
        self.var_hist_start = tk.StringVar(value=today_str)
        self.var_hist_end = tk.StringVar(value=today_str)
        self.var_hist_kw = tk.StringVar(value="")
        self.var_hist_group = tk.StringVar(value="raw")
        self.var_hist_summary = tk.StringVar(value="查詢結果：0 筆")

    def _setup_theme(self) -> None:
        """
        設定深色高對比專業儀表板風格。
        針對 Windows 100% / 150% 縮放下 ttk.Spinbox 與 ttk.Combobox 的
        一般、唯讀、聚焦與停用狀態完整設定高對比配色，確保數值與文字清晰可讀。
        """
        self.colors = {
            "bg": "#0F172A",
            "panel": "#1E293B",
            "card": "#263449",
            "input_bg": "#0B1220",
            "input_focus": "#172554",
            "input_disabled": "#1E293B",
            "fg": "#F8FAFC",
            "muted": "#94A3B8",
            "accent": "#38BDF8",
            "success": "#22C55E",
            "warn": "#F59E0B",
            "danger": "#EF4444",
            "border": "#475569",
        }
        self.root.configure(bg=self.colors["bg"])

        # 設定 Combobox 下拉選單彈出清單（Tk Listbox）的高對比深色樣式
        self.root.option_add("*TCombobox*Listbox.background", self.colors["input_bg"])
        self.root.option_add("*TCombobox*Listbox.foreground", self.colors["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", "#0284C7")
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
        self.root.option_add("*TCombobox*Listbox.font", ("Microsoft JhengHei UI", 10))

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(".", background=self.colors["bg"], foreground=self.colors["fg"], font=("Microsoft JhengHei UI", 10))
        style.configure("TFrame", background=self.colors["bg"])
        style.configure("Panel.TFrame", background=self.colors["panel"])
        style.configure("Card.TFrame", background=self.colors["card"])
        style.configure("TLabel", background=self.colors["bg"], foreground=self.colors["fg"])
        style.configure("Panel.TLabel", background=self.colors["panel"], foreground=self.colors["fg"])
        style.configure("Muted.TLabel", background=self.colors["panel"], foreground=self.colors["muted"], font=("Microsoft JhengHei UI", 9))
        style.configure("Title.TLabel", background=self.colors["bg"], foreground=self.colors["accent"], font=("Microsoft JhengHei UI", 14, "bold"))
        style.configure("Section.TLabel", background=self.colors["panel"], foreground=self.colors["accent"], font=("Microsoft JhengHei UI", 11, "bold"))

        style.configure("TNotebook", background=self.colors["bg"], borderwidth=0)
        style.configure("TNotebook.Tab", background=self.colors["panel"], foreground=self.colors["muted"], padding=(16, 8), font=("Microsoft JhengHei UI", 10, "bold"))
        style.map("TNotebook.Tab", background=[("selected", self.colors["card"])], foreground=[("selected", self.colors["accent"])])

        style.configure("TButton", background="#334155", foreground=self.colors["fg"], padding=(10, 6), borderwidth=0)
        style.map(
            "TButton",
            background=[("disabled", "#1E293B"), ("active", "#475569")],
            foreground=[("disabled", "#64748B")],
        )

        style.configure("Accent.TButton", background="#0284C7", foreground="#FFFFFF", padding=(12, 7), font=("Microsoft JhengHei UI", 10, "bold"))
        style.map(
            "Accent.TButton",
            background=[("disabled", "#1E3A5F"), ("active", "#0369A1")],
            foreground=[("disabled", "#94A3B8")],
        )

        style.configure("Success.TButton", background="#16A34A", foreground="#FFFFFF", padding=(12, 7), font=("Microsoft JhengHei UI", 10, "bold"))
        style.map(
            "Success.TButton",
            background=[("disabled", "#14532D"), ("active", "#15803D")],
            foreground=[("disabled", "#94A3B8")],
        )

        style.configure("Danger.TButton", background="#DC2626", foreground="#FFFFFF", padding=(12, 7), font=("Microsoft JhengHei UI", 10, "bold"))
        style.map(
            "Danger.TButton",
            background=[("disabled", "#7F1D1D"), ("active", "#B91C1C")],
            foreground=[("disabled", "#FCA5A5")],
        )

        # 文字輸入框（Entry）全狀態高對比配色
        style.configure(
            "TEntry",
            fieldbackground=self.colors["input_bg"],
            foreground=self.colors["fg"],
            insertcolor=self.colors["fg"],
            bordercolor=self.colors["border"],
            lightcolor="#334155",
            darkcolor=self.colors["input_bg"],
            padding=(6, 4),
        )
        style.map(
            "TEntry",
            fieldbackground=[
                ("disabled", self.colors["input_disabled"]),
                ("readonly", self.colors["input_bg"]),
                ("focus", self.colors["input_focus"]),
            ],
            foreground=[
                ("disabled", "#94A3B8"),
                ("readonly", self.colors["fg"]),
                ("focus", "#FFFFFF"),
            ],
            bordercolor=[
                ("focus", self.colors["accent"]),
                ("active", "#64748B"),
            ],
        )

        # 下拉選單（Combobox）全狀態高對比配色（解決 clam 唯讀態白底淺字問題）
        style.configure(
            "TCombobox",
            fieldbackground=self.colors["input_bg"],
            background="#334155",
            foreground=self.colors["fg"],
            arrowcolor="#E2E8F0",
            bordercolor=self.colors["border"],
            lightcolor="#334155",
            darkcolor=self.colors["input_bg"],
            selectbackground="#0284C7",
            selectforeground="#FFFFFF",
            insertcolor=self.colors["fg"],
            padding=(6, 4),
        )
        style.map(
            "TCombobox",
            fieldbackground=[
                ("disabled", self.colors["input_disabled"]),
                ("readonly", "focus", self.colors["input_focus"]),
                ("readonly", self.colors["input_bg"]),
                ("focus", self.colors["input_focus"]),
            ],
            foreground=[
                ("disabled", "#94A3B8"),
                ("readonly", "focus", "#FFFFFF"),
                ("readonly", self.colors["fg"]),
                ("focus", "#FFFFFF"),
            ],
            selectbackground=[
                ("readonly", "#0284C7"),
                ("focus", "#0284C7"),
            ],
            selectforeground=[
                ("readonly", "#FFFFFF"),
                ("focus", "#FFFFFF"),
            ],
            bordercolor=[
                ("focus", self.colors["accent"]),
                ("active", "#64748B"),
            ],
            arrowcolor=[
                ("disabled", "#64748B"),
                ("active", self.colors["accent"]),
            ],
            background=[
                ("disabled", "#1E293B"),
                ("active", "#475569"),
            ],
        )

        # 數值微調框（Spinbox）全狀態高對比配色（解決白底白字幾乎看不見的問題）
        style.configure(
            "TSpinbox",
            fieldbackground=self.colors["input_bg"],
            background="#334155",
            foreground=self.colors["fg"],
            arrowcolor="#E2E8F0",
            bordercolor=self.colors["border"],
            lightcolor="#334155",
            darkcolor=self.colors["input_bg"],
            insertcolor=self.colors["fg"],
            selectbackground="#0284C7",
            selectforeground="#FFFFFF",
            padding=(6, 4),
        )
        style.map(
            "TSpinbox",
            fieldbackground=[
                ("disabled", self.colors["input_disabled"]),
                ("readonly", "focus", self.colors["input_focus"]),
                ("readonly", self.colors["input_bg"]),
                ("focus", self.colors["input_focus"]),
            ],
            foreground=[
                ("disabled", "#94A3B8"),
                ("readonly", "focus", "#FFFFFF"),
                ("readonly", self.colors["fg"]),
                ("focus", "#FFFFFF"),
            ],
            bordercolor=[
                ("focus", self.colors["accent"]),
                ("active", "#64748B"),
            ],
            arrowcolor=[
                ("disabled", "#64748B"),
                ("active", self.colors["accent"]),
            ],
            background=[
                ("disabled", "#1E293B"),
                ("active", "#475569"),
            ],
        )

        style.configure("TCheckbutton", background=self.colors["panel"], foreground=self.colors["fg"])
        style.map("TCheckbutton", background=[("active", self.colors["panel"])], foreground=[("disabled", "#64748B")])
        style.configure("TRadiobutton", background=self.colors["panel"], foreground=self.colors["fg"])
        style.map("TRadiobutton", background=[("active", self.colors["panel"])], foreground=[("disabled", "#64748B")])
        style.configure("Card.TRadiobutton", background=self.colors["card"], foreground=self.colors["fg"])
        style.map("Card.TRadiobutton", background=[("active", self.colors["card"])], foreground=[("disabled", "#64748B")])

        style.configure(
            "Treeview",
            background=self.colors["input_bg"],
            foreground=self.colors["fg"],
            fieldbackground=self.colors["input_bg"],
            rowheight=26,
            borderwidth=0,
        )
        style.configure("Treeview.Heading", background="#1E293B", foreground="#38BDF8", font=("Microsoft JhengHei UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#0284C7")])

    def _build_ui(self) -> None:
        header = ttk.Frame(self.root, padding=(14, 10, 14, 4))
        header.pack(fill=tk.X)

        ttk.Label(header, text="台灣公開監視器 YOLO 車輛／行人自動排程統計系統", style="Title.TLabel").pack(side=tk.LEFT)
        self.lbl_global_status = ttk.Label(
            header,
            textvariable=self.var_stream_status,
            foreground=self.colors["muted"],
            font=("Microsoft JhengHei UI", 10, "bold"),
        )
        self.lbl_global_status.pack(side=tk.RIGHT)

        self.banner_frame = tk.Frame(self.root, bg="#1E3A5F", padx=12, pady=6)
        self.banner_frame.pack(fill=tk.X, padx=14, pady=(0, 6))
        self.lbl_banner = tk.Label(
            self.banner_frame,
            text="系統初始化完成",
            bg="#1E3A5F",
            fg="#E0F2FE",
            font=("Microsoft JhengHei UI", 9),
            anchor="w",
        )
        self.lbl_banner.pack(fill=tk.X)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 12))

        self.tab_monitor = ttk.Frame(self.notebook)
        self.tab_schedule = ttk.Frame(self.notebook)
        self.tab_history = ttk.Frame(self.notebook)
        self.tab_los = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_monitor, text="  1. 監視器搜尋與即時辨識  ")
        self.notebook.add(self.tab_schedule, text="  2. 日期區間自動排程截取  ")
        self.notebook.add(self.tab_history, text="  3. 歷史統計報表與匯出  ")

        self._build_tab_monitor()
        self._build_tab_schedule()
        self.notebook.add(self.tab_los, text="  4. 道路服務水準 LOS  ")
        self._build_tab_history()
        self._build_tab_los()

    # ------------------------------------------------------------------
    # 分頁 1：監視器搜尋與即時 YOLO 辨識
    # ------------------------------------------------------------------
    def _build_tab_monitor(self) -> None:
        paned = ttk.PanedWindow(self.tab_monitor, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, pady=6)

        # 左側：台灣監視器搜尋面板
        left_panel = ttk.Frame(paned, style="Panel.TFrame", padding=10)
        paned.add(left_panel, weight=4)

        ttk.Label(left_panel, text="台灣公開監視器搜尋", style="Section.TLabel").pack(anchor="w", pady=(0, 6))

        btn_fetch_row = ttk.Frame(left_panel, style="Panel.TFrame")
        btn_fetch_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(
            btn_fetch_row,
            text="下載／更新國道與省道公開鏡頭",
            style="Accent.TButton",
            command=self._start_fetch_public_cameras,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        filters = ttk.Frame(left_panel, style="Panel.TFrame")
        filters.pack(fill=tk.X, pady=(0, 5))
        for index, (label, variable, attr) in enumerate((
            ("縣市／來源", self.var_source_filter, "cmb_source"),
            ("行政區", self.var_district, "cmb_district"),
            ("路段", self.var_road, "cmb_road"),
        )):
            ttk.Label(filters, text=label, style="Panel.TLabel").grid(row=0, column=index, sticky="w")
            control = ttk.Combobox(filters, textvariable=variable, width=10, state="readonly")
            control.grid(row=1, column=index, padx=(0, 4), sticky="ew")
            control.bind("<<ComboboxSelected>>", lambda _e, level=index: self._camera_filter_changed(level))
            setattr(self, attr, control)
            filters.columnconfigure(index, weight=1)
        updates = ttk.Frame(left_panel, style="Panel.TFrame")
        updates.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(updates, text="更新此縣市", command=self._start_fetch_city).pack(side=tk.LEFT)
        ttk.Button(updates, text="更新已支援縣市", command=lambda: self._start_fetch_city(all_cities=True)).pack(side=tk.LEFT, padx=4)
        ttk.Label(left_panel, textvariable=self.var_catalog_status, style="Muted.TLabel", wraplength=350).pack(anchor="w")

        # 關鍵字與來源篩選列
        search_row = ttk.Frame(left_panel, style="Panel.TFrame")
        search_row.pack(fill=tk.X, pady=(2, 6))
        ttk.Label(search_row, text="關鍵字:", style="Panel.TLabel").pack(side=tk.LEFT)
        ent_kw = ttk.Entry(search_row, textvariable=self.var_search_kw)
        ent_kw.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        ent_kw.bind("<KeyRelease>", lambda _e: self._refresh_camera_tree())

        tree_frame = ttk.Frame(left_panel, style="Panel.TFrame")
        tree_frame.pack(fill=tk.BOTH, expand=True)

        cols = ("source", "road", "desc", "url")
        self.cam_tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="browse")
        self.cam_tree.heading("source", text="來源")
        self.cam_tree.heading("road", text="道路／里程")
        self.cam_tree.heading("desc", text="位置說明")
        self.cam_tree.column("source", width=92, anchor="center")
        self.cam_tree.column("road", width=125)
        self.cam_tree.column("desc", width=220)
        self.cam_tree.heading("url", text="影像網址")
        self.cam_tree.column("url", width=190)
        xsb = ttk.Scrollbar(tree_frame, orient=tk.HORIZONTAL, command=self.cam_tree.xview)
        self.cam_tree.configure(xscrollcommand=xsb.set)
        xsb.pack(side=tk.BOTTOM, fill=tk.X)

        ysb = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.cam_tree.yview)
        self.cam_tree.configure(yscrollcommand=ysb.set)
        self.cam_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ysb.pack(side=tk.RIGHT, fill=tk.Y)
        self.cam_tree.bind("<<TreeviewSelect>>", self._on_camera_selected)
        self.cam_tree.bind("<Double-1>", self._open_selected_preview)

        pages = ttk.Frame(left_panel, style="Panel.TFrame")
        pages.pack(fill=tk.X)
        self.btn_prev_page = ttk.Button(pages, text="上一頁", command=lambda: self._change_camera_page(-1))
        self.btn_prev_page.pack(side=tk.LEFT)
        self.btn_next_page = ttk.Button(pages, text="下一頁", command=lambda: self._change_camera_page(1))
        self.btn_next_page.pack(side=tk.LEFT, padx=4)
        ttk.Label(pages, textvariable=self.var_camera_page, style="Panel.TLabel").pack(side=tk.LEFT)

        # 手動輸入串流或測試影片區
        manual_box = ttk.Frame(left_panel, style="Card.TFrame", padding=8)
        manual_box.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(
            manual_box,
            text="或手動輸入串流網址（MJPEG/HLS/RTSP）或本地影片測試：",
            background=self.colors["card"],
            foreground=self.colors["muted"],
            font=("Microsoft JhengHei UI", 9),
        ).pack(anchor="w")
        m_row = ttk.Frame(manual_box, style="Card.TFrame")
        m_row.pack(fill=tk.X, pady=(4, 0))
        ttk.Entry(m_row, textvariable=self.var_manual_url).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        ttk.Button(m_row, text="選影片", command=self._browse_local_video).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(m_row, text="套用", command=self._apply_manual_url).pack(side=tk.LEFT)

        # 右側：即時影像預覽 + YOLO 設定 + 即時數據卡片
        right_panel = ttk.Frame(paned, style="Panel.TFrame", padding=10)
        paned.add(right_panel, weight=6)

        top_ctrl = ttk.Frame(right_panel, style="Panel.TFrame")
        top_ctrl.pack(fill=tk.X, pady=(0, 6))
        controls = ttk.Frame(top_ctrl, style="Panel.TFrame")
        controls.pack(side=tk.RIGHT)
        ttk.Label(top_ctrl, textvariable=self.var_selected_cam_label, style="Section.TLabel",
                  wraplength=270).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.btn_start_live = ttk.Button(
            controls,
            text="開始統計",
            style="Success.TButton",
            command=self._start_live_monitoring,
        )
        self.btn_start_live.pack(side=tk.LEFT, padx=4)

        self.btn_stop_live = ttk.Button(
            controls,
            text="停止統計",
            style="Danger.TButton",
            command=self._stop_monitoring_manual,
        )
        self.btn_stop_live.pack(side=tk.LEFT)
        ttk.Button(controls, text="關閉預覽", command=self._close_preview).pack(side=tk.LEFT, padx=(4, 0))

        # YOLO 模型與參數設定條
        yolo_bar = ttk.Frame(right_panel, style="Card.TFrame", padding=8)
        yolo_bar.pack(fill=tk.X, pady=(0, 6))

        y_row1 = ttk.Frame(yolo_bar, style="Card.TFrame")
        y_row1.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(y_row1, text="YOLO 權重檔 (.pt):", background=self.colors["card"]).pack(side=tk.LEFT)
        ttk.Entry(y_row1, textvariable=self.var_model_path, width=32).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        ttk.Button(y_row1, text="選擇您測試成功的 .pt", command=self._browse_yolo_model).pack(side=tk.LEFT)

        y_row2 = ttk.Frame(yolo_bar, style="Card.TFrame")
        y_row2.pack(fill=tk.X)
        ttk.Label(y_row2, text="計數模式:", background=self.colors["card"]).pack(side=tk.LEFT)
        self.btn_count_line = ttk.Radiobutton(
            y_row2, text="雙向越線", variable=self.var_count_mode, value="line", style="Card.TRadiobutton",
        )
        self.btn_count_unique = ttk.Radiobutton(
            y_row2, text="獨立 ID", variable=self.var_count_mode, value="unique_id", style="Card.TRadiobutton",
        )
        self.btn_count_line.pack(side=tk.LEFT, padx=4)
        self.btn_count_unique.pack(side=tk.LEFT, padx=4)

        ttk.Label(y_row2, text="信心度:", background=self.colors["card"]).pack(side=tk.LEFT, padx=(10, 4))
        self.spn_conf = ttk.Spinbox(
            y_row2,
            from_=0.10,
            to=0.90,
            increment=0.05,
            format="%.2f",
            textvariable=self.var_conf,
            width=7,
        )
        self.spn_conf.pack(side=tk.LEFT)

        ttk.Label(y_row2, text="計數線高度:", background=self.colors["card"]).pack(side=tk.LEFT, padx=(10, 4))
        self.spn_line_ratio = ttk.Spinbox(
            y_row2,
            from_=0.15,
            to=0.85,
            increment=0.05,
            format="%.2f",
            textvariable=self.var_line_ratio,
            width=7,
        )
        self.spn_line_ratio.pack(side=tk.LEFT)

        # 即時影像畫布
        self.video_container = tk.Frame(right_panel, bg="#020617", bd=1, relief=tk.SOLID)
        
        self.video_canvas = tk.Canvas(self.video_container, bg="#020617", highlightthickness=0, width=1, height=1)
        self.video_canvas.pack(fill=tk.BOTH, expand=True)
        self.video_image = self.video_canvas.create_image(0, 0)
        self.video_text = self.video_canvas.create_text(
            0, 0, fill="#94A3B8", font=("Microsoft JhengHei UI", 12), justify=tk.CENTER,
            text="雙擊鏡頭預覽，或套用自訂網址／本地影片",
        )
        self._display_frame = None
        self._last_video_draw = float("-inf")
        self.video_canvas.bind("<Configure>", self._resize_video)

        # 資料即時性／斷線前資料標記列
        self.freshness_bar = tk.Frame(right_panel, bg="#172033", padx=10, pady=4)
        self.freshness_bar.pack(fill=tk.X, pady=(0, 6))
        self.lbl_freshness = tk.Label(
            self.freshness_bar,
            textvariable=self.var_data_freshness,
            bg="#172033",
            fg="#94A3B8",
            font=("Microsoft JhengHei UI", 9, "bold"),
            anchor="w",
        )
        self.lbl_freshness.pack(fill=tk.X)

        # 底部即時分類統計卡片區
        stats_grid = ttk.Frame(right_panel, style="Panel.TFrame")
        stats_grid.pack(side=tk.BOTTOM, fill=tk.X)
        self.freshness_bar.pack_forget()
        self.freshness_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(0, 6))
        self.video_container.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        cards = [
            ("vehicles", "車輛總計", self.var_cnt_vehicle_total, "#38BDF8"),
            ("car", "汽車", self.var_cnt_car, "#22C55E"),
            ("motorcycle", "機車", self.var_cnt_moto, "#0EA5E9"),
            ("bus", "公車", self.var_cnt_bus, "#FB923C"),
            ("truck", "卡車", self.var_cnt_truck, "#F87171"),
            ("bicycle", "腳踏車", self.var_cnt_bike, "#C084FC"),
            ("person", "行人", self.var_cnt_person, "#FACC15"),
        ]
        for key, title, var, color in cards:
            c_frame = tk.Frame(stats_grid, bg=self.colors["card"], padx=8, pady=6)
            c_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=3)
            tk.Label(c_frame, text=title, bg=self.colors["card"], fg="#CBD5E1", font=("Microsoft JhengHei UI", 9)).pack()
            tk.Label(c_frame, textvariable=var, bg=self.colors["card"], fg=color, font=("Consolas", 16, "bold")).pack()
            tk.Label(c_frame, textvariable=self.var_directions[key], bg=self.colors["card"],
                     fg="#CBD5E1", font=("Segoe UI", 9)).pack()

    # ------------------------------------------------------------------
    # 分頁 2：日期區間自動排程截取系統
    # ------------------------------------------------------------------
    def _build_tab_schedule(self) -> None:
        container = ttk.Frame(self.tab_schedule, padding=10)
        container.pack(fill=tk.BOTH, expand=True)

        info_card = tk.Frame(container, bg="#1E293B", padx=12, pady=10, highlightbackground="#38BDF8", highlightthickness=1)
        info_card.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            info_card,
            text=(
                "【日期區間自動排程截取運作原理】\n"
                "台灣公開監視器僅提供即時畫面（不開放歷史錄影調閱）。設定好目標「起始日期 ～ 結束日期」與「每日截取時段」後，"
                "點擊「啟動自動排程」，系統會在背景待命並於指定日期時段自動連線所選鏡頭、以 YOLO 辨識統計車輛與行人、"
                "定時寫入 SQLite 資料庫與選擇性錄影／截圖；到達結束時間後自動停止並保存結果。"
            ),
            bg="#1E293B",
            fg="#E2E8F0",
            justify=tk.LEFT,
            anchor="w",
            font=("Microsoft JhengHei UI", 9),
        ).pack(fill=tk.X)

        body = ttk.Frame(container)
        body.pack(fill=tk.BOTH, expand=True)

        form = ttk.Frame(body, style="Panel.TFrame", padding=14)
        form.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))

        ttk.Label(form, text="排程截取設定", style="Section.TLabel").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        ttk.Label(form, text="目前選定鏡頭：", style="Panel.TLabel").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Label(
            form,
            textvariable=self.var_selected_cam_label,
            foreground=self.colors["accent"],
            background=self.colors["panel"],
            wraplength=260,
        ).grid(row=1, column=1, columnspan=2, sticky="w", pady=5)

        ttk.Label(form, text="開始日期 (YYYY-MM-DD)：", style="Panel.TLabel").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Entry(form, textvariable=self.var_sched_start_date, width=18).grid(row=2, column=1, sticky="w", pady=5)

        ttk.Label(form, text="結束日期 (YYYY-MM-DD)：", style="Panel.TLabel").grid(row=3, column=0, sticky="w", pady=5)
        ttk.Entry(form, textvariable=self.var_sched_end_date, width=18).grid(row=3, column=1, sticky="w", pady=5)

        ttk.Label(form, text="每日開始時間 (HH:MM)：", style="Panel.TLabel").grid(row=4, column=0, sticky="w", pady=5)
        ttk.Entry(form, textvariable=self.var_sched_daily_start, width=18).grid(row=4, column=1, sticky="w", pady=5)

        ttk.Label(form, text="每日結束時間 (HH:MM)：", style="Panel.TLabel").grid(row=5, column=0, sticky="w", pady=5)
        ttk.Entry(form, textvariable=self.var_sched_daily_end, width=18).grid(row=5, column=1, sticky="w", pady=5)
        ttk.Label(form, text="(若設 00:00~23:59 為全天)", style="Muted.TLabel").grid(row=5, column=2, sticky="w", padx=4)

        ttk.Label(form, text="統計寫入資料庫間隔(分)：", style="Panel.TLabel").grid(row=6, column=0, sticky="w", pady=5)
        self.spn_sched_interval = ttk.Spinbox(
            form,
            from_=1,
            to=60,
            textvariable=self.var_sched_interval_min,
            width=8,
        )
        self.spn_sched_interval.grid(row=6, column=1, sticky="w", pady=5)

        media = ttk.Frame(form, style="Panel.TFrame")
        media.grid(row=7, column=0, columnspan=3, sticky="w", pady=5)
        video = ttk.Checkbutton(media, text="錄影", variable=self.var_sched_record_video)
        video.pack(side=tk.LEFT)

        snap_row = ttk.Frame(form, style="Panel.TFrame")
        snap_row.grid(row=8, column=0, columnspan=3, sticky="w", pady=5)
        snapshots = ttk.Checkbutton(snap_row, text="定期儲存標註截圖 (.jpg)，每隔", variable=self.var_sched_save_snap)
        snapshots.pack(side=tk.LEFT)

        def toggle_report():
            enabled = self.var_local_report.get()
            if enabled:
                self.var_sched_record_video.set(False)
                self.var_sched_save_snap.set(False)
            for widget in (video, snapshots, self.spn_sched_snap):
                widget.configure(state="disabled" if enabled else "normal")

        self.report_toggle = ttk.Checkbutton(
            media, text="府前路本機統計 JSON（提前 15 秒連線、不存影像）",
            variable=self.var_local_report, command=toggle_report,
        )
        self.report_toggle.pack(side=tk.LEFT, padx=6)
        self.spn_sched_snap = ttk.Spinbox(
            snap_row,
            from_=1,
            to=120,
            textvariable=self.var_sched_snap_min,
            width=7,
        )
        self.spn_sched_snap.pack(side=tk.LEFT, padx=6)
        ttk.Label(snap_row, text="分鐘", style="Panel.TLabel").pack(side=tk.LEFT)

        ttk.Label(form, text="輸出資料夾：", style="Panel.TLabel").grid(row=9, column=0, sticky="w", pady=5)
        ttk.Entry(form, textvariable=self.var_sched_output_dir, width=26).grid(row=9, column=1, sticky="we", pady=5)
        ttk.Button(form, text="瀏覽", command=self._browse_output_dir).grid(row=9, column=2, padx=(4, 0), pady=5)

        ttk.Label(form, text="排程目前狀態：", style="Panel.TLabel").grid(row=10, column=0, sticky="w", pady=(14, 5))
        ttk.Label(
            form,
            textvariable=self.var_sched_status,
            foreground=self.colors["warn"],
            background=self.colors["panel"],
            font=("Microsoft JhengHei UI", 10, "bold"),
            wraplength=260,
        ).grid(row=10, column=1, columnspan=2, sticky="w", pady=(14, 5))

        btn_sched_row = ttk.Frame(form, style="Panel.TFrame")
        btn_sched_row.grid(row=11, column=0, columnspan=3, sticky="we", pady=(12, 0))
        self.btn_start_sched = ttk.Button(
            btn_sched_row,
            text="啟動日期區間自動排程",
            style="Success.TButton",
            command=self._start_schedule,
        )
        self.btn_start_sched.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.btn_stop_sched = ttk.Button(
            btn_sched_row,
            text="停止排程",
            style="Danger.TButton",
            command=self._stop_schedule,
        )
        self.btn_stop_sched.pack(side=tk.LEFT, fill=tk.X, expand=True)

        log_panel = ttk.Frame(body, style="Panel.TFrame", padding=10)
        log_panel.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ttk.Label(log_panel, text="系統執行與自動排程紀錄", style="Section.TLabel").pack(anchor="w", pady=(0, 6))

        self.txt_log = tk.Text(
            log_panel,
            bg="#020617",
            fg="#CBD5E1",
            font=("Consolas", 10),
            state=tk.DISABLED,
            wrap=tk.WORD,
            bd=0,
            padx=8,
            pady=8,
        )
        log_sb = ttk.Scrollbar(log_panel, orient=tk.VERTICAL, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=log_sb.set)
        self.txt_log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_sb.pack(side=tk.RIGHT, fill=tk.Y)

    # ------------------------------------------------------------------
    # 分頁 3：歷史統計報表查詢與 CSV 匯出
    # ------------------------------------------------------------------
    @staticmethod
    def _road_camera_key(camera: CameraInfo) -> str:
        return sha256(camera.best_url.encode("utf-8")).hexdigest()

    def _road_view(self, camera: CameraInfo) -> RoadView | None:
        stored = self.db.load_road_view(self._road_camera_key(camera))
        if stored is not None:
            return stored
        url = urllib.parse.urlsplit(camera.best_url)
        if url.hostname == "trafficvideo.tainan.gov.tw" and url.path == FUCHIEN_CAMERA_SUFFIX:
            return FUCHIEN_VIEW
        return None

    def _build_tab_los(self) -> None:
        panel = ttk.Frame(self.tab_los, style="Panel.TFrame", padding=16)
        panel.pack(fill=tk.BOTH, expand=True)
        self.var_los_camera = tk.StringVar(value="請先預覽要量測的鏡頭")
        self.var_los_status = tk.StringVar(value="等待路段校正與車輛通過。")
        self.var_los_observation = tk.StringVar()
        self.var_road_guides = tk.BooleanVar(value=False)
        self.var_los_scope = tk.BooleanVar(value=False)
        self.vars_road = {}
        self.road_geometry_fields = (
            ("upper", "上量測線高度 %"), ("upper_left", "上線左界 %"), ("upper_right", "上線右界 %"),
            ("lower", "下量測線高度 %"), ("lower_left", "下線左界 %"), ("lower_right", "下線右界 %"),
        )
        ttk.Label(panel, textvariable=self.var_los_camera, style="Section.TLabel", wraplength=650).pack(anchor="w", pady=(0, 8))
        ttk.Label(panel, text="市區／郊區號誌幹道｜2022 年臺灣公路容量手冊表 16.12", style="Panel.TLabel").pack(anchor="w")
        form = ttk.Frame(panel, style="Panel.TFrame")
        form.pack(anchor="w", pady=8)
        for row, group in enumerate((self.road_geometry_fields[:3], self.road_geometry_fields[3:])):
            for index, (key, title) in enumerate(group):
                self.vars_road[key] = tk.StringVar()
                ttk.Label(form, text=title, style="Panel.TLabel").grid(row=row, column=index*2, sticky="w", padx=4, pady=3)
                ttk.Entry(form, textvariable=self.vars_road[key], width=8).grid(row=row, column=index*2+1, sticky="w", padx=(0, 14))
        for index, (key, title) in enumerate((
            ("distance_m", "線間實測距離 m"), ("speed_limit", "路段速限 km/h"), ("cycle_seconds", "最長號誌週期 s"),
        )):
            self.vars_road[key] = tk.StringVar()
            ttk.Label(form, text=title, style="Panel.TLabel").grid(row=2, column=index*2, sticky="w", padx=4, pady=3)
            ttk.Entry(form, textvariable=self.vars_road[key], width=8).grid(row=2, column=index*2+1, sticky="w", padx=(0, 14))
        self.vars_road["segment_name"] = tk.StringVar()
        ttk.Label(form, text="路段起訖名稱", style="Panel.TLabel").grid(row=3, column=0, sticky="w", padx=4, pady=3)
        ttk.Entry(form, textvariable=self.vars_road["segment_name"], width=44).grid(row=3, column=1, columnspan=5, sticky="ew")
        ttk.Checkbutton(
            panel, text="已確認兩道線涵蓋以上路段，以及該路段的號誌等候範圍",
            variable=self.var_los_scope, style="Card.TCheckbutton",
        ).pack(anchor="w")
        buttons = ttk.Frame(panel, style="Panel.TFrame")
        buttons.pack(fill=tk.X, pady=8)
        ttk.Button(buttons, text="載入目前鏡頭", command=self._load_current_los_camera).pack(side=tk.LEFT)
        ttk.Button(buttons, text="儲存校正", command=self._save_los_camera).pack(side=tk.LEFT, padx=6)
        ttk.Checkbutton(buttons, text="在預覽疊加車道與量測線", variable=self.var_road_guides,
                        style="Card.TCheckbutton").pack(side=tk.LEFT, padx=4)
        ttk.Label(panel, textvariable=self.var_los_status, style="Panel.TLabel", wraplength=750).pack(anchor="w", pady=(5, 4))
        ttk.Label(panel, textvariable=self.var_los_observation, style="Muted.TLabel", wraplength=750).pack(anchor="w")
        headings = ("畫面方向", "有效樣本", "平均旅行秒", "旅行速率 km/h", "速率／速限", "LOS")
        cols = tuple(str(index) for index in range(len(headings)))
        self.los_tree = ttk.Treeview(panel, columns=cols, show="headings", height=2, selectmode="none")
        for key, label in zip(cols, headings):
            self.los_tree.heading(key, text=label)
            self.los_tree.column(key, width=105, anchor="center")
        self.los_tree.pack(anchor="w", fill=tk.X, pady=(5, 6))
        ttk.Label(
            panel, text="開始統計後自動採計同一車輛的完整通過。停等紅燈計入旅行時間，停車帶內的車輛另列。",
            style="Muted.TLabel", wraplength=750,
        ).pack(anchor="w")

    def _load_current_los_camera(self) -> None:
        camera = self.preview_camera or self.selected_camera
        if camera is not None:
            self._load_los_camera(camera)
        else:
            self.var_los_status.set("請先選擇或預覽一支鏡頭。")

    def _load_los_camera(self, camera: CameraInfo) -> None:
        self.los_camera = camera
        view = self._road_view(camera) or RoadView()
        self.var_los_camera.set(camera.display_name)
        for key, _ in self.road_geometry_fields:
            self.vars_road[key].set(f"{getattr(view, key) * 100:g}")
        for key in ("distance_m", "speed_limit", "cycle_seconds"):
            value = getattr(view, key)
            self.vars_road[key].set(f"{value:g}" if value else "")
        self.vars_road["segment_name"].set(view.segment_name)
        self.var_los_scope.set(view.covers_study_segment)
        previous = self.db.load_los_result(self._road_camera_key(camera))
        if previous is not None:
            ended, measured_view, summary = previous
            self._show_los_result(measured_view, summary, f"最近一次觀測結束 {ended.replace('T', ' ')}")
        else:
            self._show_los_result(view, {}, "等待下一次統計")

    def _save_los_camera(self) -> None:
        if self.los_camera is None or self.is_monitoring or self.is_stopping:
            self.var_los_status.set("請選擇鏡頭，並在統計停止後儲存校正。")
            return
        try:
            geometry = {key: float(self.vars_road[key].get()) / 100 for key, _ in self.road_geometry_fields}
            other = {key: float(self.vars_road[key].get() or 0) for key in ("distance_m", "speed_limit", "cycle_seconds")}
            view = RoadView(
                **geometry, **other, covers_study_segment=self.var_los_scope.get(),
                segment_name=self.vars_road["segment_name"].get().strip(),
            )
            self.db.save_road_view(self._road_camera_key(self.los_camera), view)
        except (ValueError, sqlite3.Error) as exc:
            self.var_los_status.set(f"校正未儲存｜{exc}")
            return
        if self.preview_camera == self.los_camera:
            self.preview_road_view = view
        self._show_los_result(view, {}, "已儲存校正，開始統計後會更新觀測結果。")

    def _show_los_result(self, view: RoadView, summary: dict, observation: str) -> None:
        status, results = describe_los(view, summary)
        self.var_los_status.set(status)
        scope = f"｜{view.segment_name}" if view.segment_name else ""
        self.var_los_observation.set(f"{observation}{scope}｜累計有效觀測 {summary.get('observed_seconds', 0):.0f} 秒")
        self.los_tree.delete(*self.los_tree.get_children())
        for result in results:
            self.los_tree.insert("", tk.END, values=result)

    def _build_tab_history(self) -> None:
        container = ttk.Frame(self.tab_history, style="Panel.TFrame", padding=12)
        container.pack(fill=tk.BOTH, expand=True, pady=6)

        filter_bar = ttk.Frame(container, style="Panel.TFrame")
        filter_bar.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(filter_bar, text="開始日期:", style="Panel.TLabel").pack(side=tk.LEFT)
        ttk.Entry(filter_bar, textvariable=self.var_hist_start, width=12).pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(filter_bar, text="結束日期:", style="Panel.TLabel").pack(side=tk.LEFT)
        ttk.Entry(filter_bar, textvariable=self.var_hist_end, width=12).pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(filter_bar, text="鏡頭關鍵字:", style="Panel.TLabel").pack(side=tk.LEFT)
        ttk.Entry(filter_bar, textvariable=self.var_hist_kw, width=16).pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(filter_bar, text="彙總方式:", style="Panel.TLabel").pack(side=tk.LEFT)
        ttk.Radiobutton(filter_bar, text="依小時", variable=self.var_hist_group, value="hour", command=self._refresh_history_table).pack(side=tk.LEFT, padx=3)
        ttk.Radiobutton(filter_bar, text="依日期", variable=self.var_hist_group, value="day", command=self._refresh_history_table).pack(side=tk.LEFT, padx=3)
        ttk.Radiobutton(filter_bar, text="原始明細", variable=self.var_hist_group, value="raw", command=self._refresh_history_table).pack(side=tk.LEFT, padx=3)

        action_bar = ttk.Frame(container, style="Panel.TFrame")
        action_bar.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(action_bar, text="查詢統計", style="Accent.TButton", command=self._refresh_history_table).pack(side=tk.LEFT, padx=(10, 4))
        ttk.Button(action_bar, text="匯出 Excel CSV", style="Success.TButton", command=self._export_history_csv).pack(side=tk.LEFT)

        self.btn_delete_history = ttk.Button(
            action_bar, text="刪除選取資料", command=self._delete_selected_history, state=tk.DISABLED,
        )
        self.btn_delete_history.pack(side=tk.LEFT, padx=(6, 0))

        ttk.Label(
            container,
            textvariable=self.var_hist_summary,
            foreground=self.colors["accent"],
            background=self.colors["panel"],
            font=("Microsoft JhengHei UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 6))

        table_frame = ttk.Frame(container, style="Panel.TFrame")
        table_frame.pack(fill=tk.BOTH, expand=True)

        h_cols = ("date", "period", "cam", "car", "moto", "bus", "truck", "bike", "veh_total", "person", *DIRECTION_COLUMNS)
        self.hist_tree = ttk.Treeview(table_frame, columns=h_cols, show="headings", selectmode="extended")
        self.hist_tree.bind("<<TreeviewSelect>>", lambda _event: self._sync_history_delete())
        headers = [
            ("date", "日期", 100),
            ("period", "時段", 240),
            ("cam", "監視器名稱", 280),
            ("car", "汽車", 70),
            ("moto", "機車", 70),
            ("bus", "公車", 70),
            ("truck", "卡車", 70),
            ("bike", "腳踏車", 70),
            ("veh_total", "車輛總計", 90),
            ("person", "行人", 75),
            *((key, label, 100) for key, label in zip(DIRECTION_COLUMNS, DIRECTION_HEADERS)),
        ]
        for cid, text, width in headers:
            self.hist_tree.heading(cid, text=text)
            self.hist_tree.column(cid, width=width, anchor="center" if cid != "cam" else "w")

        h_sb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.hist_tree.yview)
        h_xsb = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=self.hist_tree.xview)
        self.hist_tree.configure(yscrollcommand=h_sb.set, xscrollcommand=h_xsb.set)
        h_xsb.pack(side=tk.BOTTOM, fill=tk.X)
        self.hist_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        h_sb.pack(side=tk.RIGHT, fill=tk.Y)

        self._last_hist_rows: List[Tuple] = []

    # ==========================================================================
    # UI 輔助與事件佇列輪詢
    # ==========================================================================

    def _set_banner(self, message: str, level: str = "info") -> None:
        sig = (message, level)
        if sig == self._last_banner_sig:
            return
        self._last_banner_sig = sig
        palette = {
            "info": ("#1E3A5F", "#E0F2FE"),
            "success": ("#14532D", "#DCFCE7"),
            "warn": ("#78350F", "#FEF3C7"),
            "error": ("#7F1D1D", "#FEE2E2"),
        }
        bg, fg = palette.get(level, palette["info"])
        self.banner_frame.configure(bg=bg)
        self.lbl_banner.configure(text=message, bg=bg, fg=fg)

    def _set_top_status(self, text: str, color_key: str = "muted") -> None:
        if text == self._last_top_status:
            return
        self._last_top_status = text
        self.var_stream_status.set(text)
        self.lbl_global_status.configure(foreground=self.colors.get(color_key, self.colors["fg"]))

    def _set_freshness(self, text: str, level: str = "muted") -> None:
        sig = (text, level)
        if sig == self._last_freshness_sig:
            return
        self._last_freshness_sig = sig
        palette = {
            "muted": ("#172033", "#94A3B8"),
            "live": ("#0F291E", "#86EFAC"),
            "warn": ("#451A03", "#FDE68A"),
            "error": ("#450A0A", "#FECACA"),
        }
        bg, fg = palette.get(level, palette["muted"])
        self.freshness_bar.configure(bg=bg)
        self.lbl_freshness.configure(bg=bg, fg=fg)
        self.var_data_freshness.set(text)

    def _set_preview_placeholder(self, text: str, fg: str = "#94A3B8") -> None:
        if self._ui_has_frame_for_session:
            return
        if text == self._last_preview_placeholder and self._latest_photo is None:
            return
        self._last_preview_placeholder = text
        self._latest_photo = None
        self._display_frame = None
        self.video_canvas.itemconfigure(self.video_image, image="")
        self.video_canvas.itemconfigure(self.video_text, text=text, fill=fg)

    def _clear_preview_and_counters_for_new_run(self, initial_text: str) -> None:
        """新一輪開始前立即清掉上一輪影像與計數（顯示「—」直到首個辨識畫面到達）。"""
        self._ui_has_frame_for_session = False
        self._last_preview_placeholder = ""
        self._latest_photo = None
        self._last_video_draw = float("-inf")
        self._set_preview_placeholder(initial_text, fg="#E2E8F0")
        self._clear_ui_queues()
        self._set_counter_cards_nodata()
        self._set_freshness("尚未取得辨識資料（等待第一個辨識畫面）", "muted")

    def _set_counter_cards_nodata(self) -> None:
        for var in (
            self.var_cnt_vehicle_total,
            self.var_cnt_car,
            self.var_cnt_moto,
            self.var_cnt_bus,
            self.var_cnt_truck,
            self.var_cnt_bike,
            self.var_cnt_person,
        ):
            var.set(NO_DATA_MARK)
        for var in self.var_directions.values():
            var.set("")

    def _update_counter_cards(self, counts: Dict[str, int]) -> None:
        veh_sum = (
            counts.get("car", 0)
            + counts.get("motorcycle", 0)
            + counts.get("bus", 0)
            + counts.get("truck", 0)
            + counts.get("bicycle", 0)
        )
        self.var_cnt_vehicle_total.set(str(veh_sum))
        self.var_cnt_car.set(str(counts.get("car", 0)))
        self.var_cnt_moto.set(str(counts.get("motorcycle", 0)))
        self.var_cnt_bus.set(str(counts.get("bus", 0)))
        self.var_cnt_truck.set(str(counts.get("truck", 0)))
        self.var_cnt_bike.set(str(counts.get("bicycle", 0)))
        self.var_cnt_person.set(str(counts.get("person", 0)))
        for key, var in self.var_directions.items():
            var.set(f"↑ {counts.get(key + '_up', 0)}  ↓ {counts.get(key + '_down', 0)}"
                    if "vehicles_up" in counts else "")

    def _set_count_settings_enabled(self, enabled: bool) -> None:
        for widget in (self.btn_count_line, self.btn_count_unique, self.spn_conf, self.spn_line_ratio):
            widget.state(["!disabled" if enabled else "disabled"])

    def _set_start_buttons_enabled(self, enabled: bool) -> None:
        state = tk.NORMAL if enabled else tk.DISABLED
        self.btn_start_live.configure(state=state)
        self.btn_start_sched.configure(state=state)

    def _clear_ui_queues(self) -> None:
        for q in (self.ui_frame_queue, self.ui_event_queue):
            try:
                while True:
                    q.get_nowait()
            except queue.Empty:
                pass

    def _emit_session_event(self, session_id: int, event_type: str, payload: dict) -> None:
        self.ui_event_queue.put((session_id, event_type, payload))

    def _log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.log_queue.put(f"[{ts}] {msg}")

    def _poll_ui_queues(self) -> None:
        """
        主執行緒輪詢日誌、工作階段狀態事件與最新辨識影格。
        所有非目前 active_session_id 的事件與影格一律丟棄，杜絕舊工作階段殘留訊息。
        """
        # 1. 更新日誌
        try:
            while True:
                line = self.log_queue.get_nowait()
                self.txt_log.configure(state=tk.NORMAL)
                self.txt_log.insert(tk.END, line + "\n")
                self.txt_log.see(tk.END)
                self.txt_log.configure(state=tk.DISABLED)
        except queue.Empty:
            pass

        # 2. 處理屬於目前有效工作階段的狀態事件
        try:
            while True:
                sid, ev_type, payload = self.ui_event_queue.get_nowait()
                if sid != self.active_session_id or self.is_stopping:
                    continue
                self._handle_session_event(ev_type, payload)
        except queue.Empty:
            pass

        # 3. 取出屬於目前有效工作階段的最新影格
        latest_item = None
        try:
            while True:
                item = self.ui_frame_queue.get_nowait()
                if item[0] == self.active_session_id and not self.is_stopping:
                    latest_item = item
        except queue.Empty:
            pass

        if latest_item is not None:
            _sid, bgr_frame, totals, frame_dt = latest_item
            self._ui_has_frame_for_session = True
            now = time.monotonic()
            if now - self._last_video_draw >= PREVIEW_REFRESH_SECONDS:
                self._render_frame_to_label(bgr_frame)
                self._last_video_draw = now
            self._update_counter_cards(totals)

            session = self.current_session
            if session is not None:
                mode_label = "排程辨識中" if session.mode == "schedule" else "辨識中"
                cam_name = session.camera.display_name
                self._set_top_status(mode_label, "success")
                self._set_banner(f"{mode_label}：{cam_name}", "success")
                parked = f"{totals.get('parked_now', 0)} 輛" if session.road_view else "未設定車道範圍"
                self._set_freshness(
                    f"最後更新 {frame_dt:%H:%M:%S}｜路邊停放 {parked}｜待複核 {totals.get('review_count', 0)}",
                    "live",
                )
                if (session.road_view is not None and self.los_camera == session.camera
                        and now - self._last_los_table_update >= 0.5 and "travel_summary" in totals):
                    self._show_los_result(session.road_view, totals["travel_summary"], f"本次觀測截至 {frame_dt:%Y-%m-%d %H:%M:%S}")
                    self._last_los_table_update = now

        if not self.is_monitoring and not self.is_stopping and self.preview_reader is not None:
            self._poll_raw_preview()
        if not self._is_closing:
            self.root.after(40, self._poll_ui_queues)

    def _handle_session_event(self, ev_type: str, payload: dict) -> None:
        """將背景工作階段狀態一致反映至上方通知列、右上角狀態與預覽區。"""
        if ev_type == "stage":
            top_txt = payload.get("top", "")
            banner_txt = payload.get("banner", "")
            banner_lvl = payload.get("level", "info")
            top_color = payload.get("top_color", "accent")
            preview_txt = payload.get("preview", "")
            freshness_txt = payload.get("freshness", "")
            freshness_lvl = payload.get("freshness_level", "muted")

            if top_txt:
                self._set_top_status(top_txt, top_color)
            if banner_txt:
                self._set_banner(banner_txt, banner_lvl)
            if preview_txt and not self._ui_has_frame_for_session:
                self._set_preview_placeholder(preview_txt, fg="#FDE68A" if banner_lvl in ("warn", "error") else "#CBD5E1")
            if freshness_txt:
                self._set_freshness(freshness_txt, freshness_lvl)

        elif ev_type == "model_error":
            err = payload.get("error", "模型載入失敗")
            self._set_top_status("模型載入失敗", "danger")
            self._set_banner(f"載入 YOLO 模型失敗：{err}", "error")
            self._set_preview_placeholder(f"載入 YOLO 模型失敗\n{err}", fg="#FCA5A5")
            self._set_freshness("模型載入失敗，尚未開始辨識", "error")
            # 結束本次失敗工作階段狀態
            self.active_session_id = 0
            self.is_monitoring = False
            self.current_session = None
            self._set_count_settings_enabled(True)

    def _resize_video(self, event: tk.Event) -> None:
        """圖片依畫布縮放，畫布尺寸由版面決定。"""
        self.video_canvas.coords(self.video_text, event.width / 2, event.height / 2)
        self.video_canvas.itemconfigure(self.video_text, width=max(1, event.width - 16))
        if self._display_frame is not None:
            self._render_frame_to_label(self._display_frame)

    def _render_frame_to_label(self, bgr_frame: np.ndarray) -> None:
        self._display_frame = bgr_frame
        cw, ch = self.video_canvas.winfo_width(), self.video_canvas.winfo_height()
        if cw < 2 or ch < 2:
            return
        h, w = bgr_frame.shape[:2]
        scale = min(cw / w, ch / h)
        nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
        resized = cv2.resize(bgr_frame, (nw, nh), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        self._latest_photo = ImageTk.PhotoImage(Image.fromarray(rgb))
        self.video_canvas.coords(self.video_image, cw / 2, ch / 2)
        self.video_canvas.itemconfigure(self.video_image, image=self._latest_photo)
        self.video_canvas.itemconfigure(self.video_text, text="")

    # ------------------------------------------------------------------
    # 監視器清單抓取與選取
    # ------------------------------------------------------------------

    def _start_fetch_public_cameras(self) -> None:
        self._set_banner("正在從交通部高公局與公路局下載公開監視器清單，請稍候...", level="info")

        def worker():
            total, msgs = self.fetcher.fetch_public_sources(
                progress_cb=lambda m: self.root.after(0, lambda msg=m: self._set_banner(msg, "info"))
            )
            summary = " ｜ ".join(msgs)
            self._log(f"公開鏡頭更新完成：{summary}（共 {total} 支）")
            self.root.after(0, self._refresh_camera_tree)
            self.root.after(0, lambda: self._set_banner(f"載入完成！{summary}", "success" if total > 0 else "warn"))

        threading.Thread(target=worker, daemon=True).start()

    def _start_fetch_city(self, all_cities: bool = False) -> None:
        chosen = self.var_source_filter.get()
        cities = tuple(CATALOG_SOURCES) if all_cities else (chosen,)
        if chosen not in CATALOG_SOURCES and not all_cities:
            self._set_banner("請先選擇有公開影像來源的縣市。", "warn")
            return
        if self._catalog_busy:
            return
        self._catalog_busy = True
        self._set_banner("正在下載縣市公開鏡頭目錄…", "info")

        def worker() -> None:
            results = [self.fetcher.fetch_city(city) for city in cities]
            for _, message in results:
                self._log(message)

            def finish() -> None:
                self._catalog_busy = False
                self._refresh_camera_tree()
                updated = sum(count > 0 for count, _ in results)
                self._set_banner(
                    results[0][1] if len(results) == 1 else f"已更新 {updated}/{len(results)} 個縣市，詳見執行紀錄。",
                    "success" if updated == len(results) else "warn",
                )
            if not self._is_closing:
                self.root.after(0, finish)

        threading.Thread(target=worker, daemon=True, name="PublicCityCatalog").start()

    def _camera_filter_changed(self, level: int) -> None:
        if level == 0:
            self.var_district.set("全部")
        if level <= 1:
            self.var_road.set("全部")
        self._refresh_camera_tree()

    def _change_camera_page(self, amount: int) -> None:
        self._camera_page += amount
        self._refresh_camera_tree(reset_page=False)

    def _refresh_camera_tree(self, reset_page: bool = True) -> None:
        source = self.var_source_filter.get()
        self.cmb_source.configure(values=("全部", *CITIES, *(cfg["name"] for cfg in CCTV_SOURCES.values())))
        catalog = self.fetcher.cameras
        cameras = [cam for cam in catalog if source == "全部" or (cam.city or cam.source) == source]
        districts = ("全部", *sorted({cam.district or UNKNOWN_DISTRICT for cam in cameras}))
        self.cmb_district.configure(values=districts)
        if self.var_district.get() not in districts:
            self.var_district.set("全部")
        district = self.var_district.get()
        cameras = [cam for cam in cameras if district in ("全部", cam.district or UNKNOWN_DISTRICT)]
        roads_of = lambda cam: cam.sections or (cam.road_name or UNKNOWN_ROAD,)
        roads = ("全部", *sorted({road for cam in cameras for road in roads_of(cam)}))
        self.cmb_road.configure(values=roads)
        if self.var_road.get() not in roads:
            self.var_road.set("全部")
        road = self.var_road.get()
        tokens = self.var_search_kw.get().replace("臺", "台").lower().split()
        self._filtered_cameras = [
            cam for cam in cameras if (road == "全部" or road in roads_of(cam))
            and all(token in cam.search_text for token in tokens)
        ]
        if source in CATALOG_SOURCES:
            refreshed = max((cam.updated_at for cam in self.fetcher.cameras if cam.source == source), default="")
            status = f"目錄更新：{refreshed.replace('T', ' ')}" if refreshed else "可下載官方公開鏡頭"
        elif source in POINTS_ONLY:
            status = "目前核對的官方資料含點位，未提供公開播放網址"
        elif source in CITIES:
            status = "目前尚未核對到可直接下載的公開影像來源"
        else:
            status = ""
        self.var_catalog_status.set(status)
        self.cam_tree.delete(*self.cam_tree.get_children())
        page_size = 150
        total = len(self._filtered_cameras)
        pages = max(1, (total + page_size - 1) // page_size)
        self._camera_page = 0 if reset_page else max(0, min(self._camera_page, pages - 1))
        start = self._camera_page * page_size
        self._visible_cameras = {}
        for cam in self._filtered_cameras[start:start + page_size]:
            identity = sha256(f"{cam.source}\n{cam.cctv_id}\n{cam.best_url}".encode("utf-8")).hexdigest()
            if identity in self._visible_cameras:
                continue
            self._visible_cameras[identity] = cam
            road_mile = f"{cam.road_name} {cam.mile}".strip() or cam.cctv_id
            self.cam_tree.insert("", tk.END, iid=identity, values=(cam.city or cam.source, road_mile, cam.description, cam.safe_best_url))
        self.var_camera_page.set(f"{self._camera_page + 1}/{pages} 頁，共 {total} 支")
        self.btn_prev_page.state(["!disabled" if self._camera_page > 0 else "disabled"])
        self.btn_next_page.state(["!disabled" if self._camera_page + 1 < pages else "disabled"])

    def _on_camera_selected(self, _event: tk.Event) -> None:
        selected = self.cam_tree.selection()
        camera = self._visible_cameras.get(selected[0]) if selected else None
        if camera is None:
            return
        self.selected_camera = camera
        if self.preview_reader is None and not self.is_monitoring:
            self.var_selected_cam_label.set(camera.display_name)
        self.var_manual_url.set(camera.best_url)
        self._set_banner(f"已選取：{camera.display_name}｜雙擊可預覽", "info")

    def _open_selected_preview(self, event: tk.Event) -> None:
        if self.cam_tree.identify_region(event.x, event.y) != "cell":
            return
        iid = self.cam_tree.identify_row(event.y)
        if iid:
            self.cam_tree.selection_set(iid)
            self._on_camera_selected(event)
            if self.selected_camera is not None:
                self._open_preview(self.selected_camera)

    def _open_preview(self, camera: CameraInfo) -> None:
        if self.is_stopping:
            self._set_banner("請等候上一輪統計停止。", "warn")
            return
        if self.schedule_active:
            self._set_banner("請先停止排程再切換預覽。", "warn")
            return
        if self.is_monitoring:
            self._set_banner("請先按「停止統計」再切換預覽。", "warn")
            return
        if self.preview_reader is not None and self.preview_camera == camera:
            return
        self._close_preview(update_ui=False)
        self._clear_preview_and_counters_for_new_run(f"正在連線：{camera.display_name}")
        self._set_top_status("預覽連線中", "accent")
        self.var_selected_cam_label.set(camera.display_name)
        self._set_freshness("等待原始影像｜尚未統計", "muted")
        self._set_banner(f"正在預覽：{camera.display_name}", "info")
        self.preview_camera = camera
        self.preview_road_view = self._road_view(camera)
        self._load_los_camera(camera)
        self.preview_reader = SmartStreamReader(camera.best_url, camera.image_url, snapshot_interval=SNAPSHOT_INTERVAL_SECONDS)
        self.preview_reader.start()

    def _close_preview(self, update_ui: bool = True) -> None:
        if update_ui and (self.is_monitoring or self.is_stopping):
            self._set_banner("請先停止統計再關閉預覽。", "warn")
            return
        if self.preview_reader is not None:
            self.preview_reader.stop(wait=False)
        self.preview_reader = None
        self.preview_camera = None
        self.preview_road_view = None
        self._preview_frame_ts = 0.0
        if update_ui:
            self._clear_preview_and_counters_for_new_run("雙擊鏡頭預覽")
            self._set_top_status("待命中")
            self._set_freshness("未開啟預覽", "muted")
            self.var_selected_cam_label.set(self.selected_camera.display_name if self.selected_camera else "尚未選擇監視器鏡頭")
            self._set_banner("預覽已關閉。", "info")

    def _poll_raw_preview(self) -> None:
        now = time.monotonic()
        frame_due = now - self._last_video_draw >= PREVIEW_REFRESH_SECONDS
        frame, frame_ts, state, status, error, _ = self.preview_reader.get_snapshot(
            copy_frame=frame_due, newer_than=self._preview_frame_ts,
        )
        if state == "reconnecting":
            self._set_top_status("預覽重連中", "warn")
            last = datetime.datetime.fromtimestamp(self._preview_frame_ts).strftime("%H:%M:%S") if self._preview_frame_ts else ""
            self._set_freshness(f"{'斷線前畫面 ' + last + '｜' if last else ''}{error or status}｜{status}", "warn")
            if not self._ui_has_frame_for_session:
                self._set_preview_placeholder(f"預覽重連中\n{error or status}")
            return
        if frame_due and frame is not None and frame_ts != self._preview_frame_ts:
            if self.preview_road_view is not None and self.var_road_guides.get():
                h, w = frame.shape[:2]
                for start, end in road_view_lines(self.preview_road_view, w, h):
                    cv2.line(frame, start, end, (255, 190, 60), 2)
            self._render_frame_to_label(frame)
            self._ui_has_frame_for_session = True
            self._last_video_draw = now
            self._preview_frame_ts = frame_ts
            when = datetime.datetime.fromtimestamp(frame_ts).strftime("%H:%M:%S")
            self._set_top_status("預覽中", "success")
            self._set_freshness(f"原始影像｜最後收到 {when}｜尚未統計", "live")

    def _browse_local_video(self) -> None:
        path = filedialog.askopenfilename(
            title="選擇本地測試影片",
            filetypes=[("影片檔案", "*.mp4 *.avi *.mov *.mkv *.ts"), ("所有檔案", "*.*")],
        )
        if path:
            self.var_manual_url.set(path)
            self._apply_manual_url()

    def _apply_manual_url(self) -> None:
        url = self.var_manual_url.get().strip()
        if not url:
            self._set_banner("請輸入有效的串流網址或選擇影片檔。", "warn")
            return
        safe_display = os.path.basename(url) if os.path.isfile(url) else sanitize_url(url)[:64]
        self.selected_camera = CameraInfo(
            cctv_id="CUSTOM",
            source="自訂來源",
            road_name=safe_display,
            description="",
            mile="",
            stream_url=url,
            image_url="",
        )
        self._open_preview(self.selected_camera)

    def _browse_yolo_model(self) -> None:
        path = filedialog.askopenfilename(
            title="選擇您先前測試成功的 YOLO 權重檔 (.pt)",
            filetypes=[("PyTorch YOLO 權重檔", "*.pt"), ("ONNX 模型", "*.onnx"), ("所有檔案", "*.*")],
        )
        if path:
            self.var_model_path.set(path)
            self._set_banner(f"已選擇 YOLO 模型：{os.path.basename(path)}", "success")

    def _browse_output_dir(self) -> None:
        folder = filedialog.askdirectory(title="選擇錄影與截圖存檔資料夾")
        if folder:
            self.var_sched_output_dir.set(folder)

    # ==========================================================================
    # YOLO 載入與工作階段啟動／非阻塞停止引擎
    # ==========================================================================

    def _ensure_yolo_loaded_in_worker(self, model_path: str) -> YOLOTrafficAnalyzer:
        """於背景執行緒在鎖保護下安全載入或重設 YOLO 模型。"""
        if not ULTRALYTICS_AVAILABLE:
            raise RuntimeError("尚未安裝 ultralytics 套件（pip install ultralytics）")

        with self._model_lock:
            if self.analyzer is None or self.loaded_model_path != model_path:
                self._log(f"正在載入 YOLO 模型：{model_path}")
                self.analyzer = YOLOTrafficAnalyzer(model_path)
                self.loaded_model_path = model_path
                self._log(f"成功載入 YOLO 模型：{model_path}")
            else:
                self.analyzer.reset_state()
            return self.analyzer

    def _start_live_monitoring(self) -> None:
        """啟動即時手動辨識；若目前正在停止則忽略重複要求，若正在監控則先乾淨停止再切換。"""
        if self.is_stopping:
            self._set_banner("正在停止上一個工作階段，請稍候完成後再開始。", "warn")
            return
        if self.schedule_active:
            self._set_banner("目前自動排程執行中，請先停止排程再切換即時手動模式。", "warn")
            return
        if self.selected_camera is None:
            self._set_banner("請先從左側清單選擇一支監視器，或套用自訂網址／影片。", "warn")
            return
        if not ULTRALYTICS_AVAILABLE:
            self._set_banner("無法執行：尚未安裝 ultralytics 套件（pip install ultralytics）", "error")
            return

        target_cam = self.selected_camera

        def _begin():
            if self._is_closing or self.schedule_active:
                return
            if self.preview_camera != target_cam or self.preview_reader is None:
                self._open_preview(target_cam)
            self._launch_monitoring_worker(
                cam=target_cam,
                mode="live",
                interval_min=max(1, int(self.var_sched_interval_min.get() or 5)),
                record_video=False,
                save_snap=False,
                snap_min=15,
                output_dir=self.var_sched_output_dir.get(),
            )

        if self.is_monitoring or self.current_session is not None:
            self._set_banner("請先停止目前統計。", "warn")
            return

        _begin()

    def _stop_monitoring_manual(self) -> None:
        """手動點擊停止按鈕（若排程執行中則一併停止排程）。"""
        if self.schedule_active:
            self._stop_schedule()
            return
        if self.is_stopping:
            return
        if not self.is_monitoring and self.current_session is None:
            self._set_banner("目前無執行中的統計。", "info")
            return
        self._stop_monitoring_internal(reason="手動停止")

    def _launch_monitoring_worker(
        self,
        cam: CameraInfo,
        mode: str,
        interval_min: int,
        record_video: bool,
        save_snap: bool,
        snap_min: int,
        output_dir: str,
        observation: LocalObservation | None = None,
    ) -> None:
        """建立全新獨立工作階段（獨立 session_id 與停止訊號）並啟動背景執行緒。"""
        try:
            confidence = self.var_conf.get()
            line_ratio = self.var_line_ratio.get()
            if not (0.10 <= confidence <= 0.90 and 0.15 <= line_ratio <= 0.85):
                raise ValueError("信心度或計數線高度超出範圍")
        except (tk.TclError, ValueError):
            self._set_banner("請輸入有效的信心度（0.10–0.90）與計數線高度（0.15–0.85）。", "warn")
            return
        reuse_reader = mode == "live" and self.preview_camera == cam and self.preview_reader is not None
        if not reuse_reader:
            self._close_preview(update_ui=False)
        self._session_seq += 1
        sid = self._session_seq
        model_path = self.var_model_path.get().strip() or "yolo11n.pt"
        snap_sec = float(self.var_snapshot_sec.get() or SNAPSHOT_INTERVAL_SECONDS)

        session = MonitoringSession(
            session_id=sid,
            camera=cam,
            mode=mode,
            model_path=model_path,
            interval_min=max(1, int(interval_min)),
            record_video=bool(record_video),
            save_snap=bool(save_snap),
            snap_min=max(1, int(snap_min)),
            output_dir=output_dir,
            snapshot_interval=snap_sec,
            confidence=confidence,
            count_mode="line" if observation else self.var_count_mode.get(),
            line_ratio=line_ratio,
            road_view=self._road_view(cam),
            stream_reader=self.preview_reader if reuse_reader else None,
            shared_reader=reuse_reader,
            earliest_frame_ts=time.time(),
            observation=observation,
        )

        self.active_session_id = sid
        self.current_session = session
        if self.los_camera != cam:
            self._load_los_camera(cam)
        self._show_los_result(session.road_view or RoadView(), {}, "本次觀測已開始")
        self.is_monitoring = True
        self._set_count_settings_enabled(False)
        self.var_selected_cam_label.set(cam.display_name)

        # 立即清空上一輪畫面與計數，並一致呈現「載入模型中」
        mode_prefix = "排程" if mode == "schedule" else "即時"
        self._clear_preview_and_counters_for_new_run(
            f"載入模型中...\n{os.path.basename(model_path)}\n鏡頭：{cam.display_name}"
        )
        self._set_top_status(f"{mode_prefix}｜載入模型", "accent")
        self._set_banner(f"正在載入 YOLO 模型：{os.path.basename(model_path)}...", "info")

        session.worker_thread = threading.Thread(
            target=self._monitoring_loop,
            args=(session,),
            name=f"MonitorWorker-{sid}",
            daemon=True,
        )
        session.worker_thread.start()

    def _stop_monitoring_internal(
        self,
        reason: str = "停止",
        on_complete: Optional[Callable[[], None]] = None,
        idle_status_text: str = "待命中",
    ) -> None:
        """
        統一的非阻塞停止與清理入口：
        1. 立即於 Tk 主執行緒顯示「正在停止」、暫停重複開始、讓舊工作階段失去 UI 更新權。
        2. 送出該工作階段專屬停止訊號與串流中斷。
        3. 以 50ms 輪詢等待工作階段完成 DB 尾段寫入與錄影釋放，完成或逾時後回報實際結果。
        """
        if on_complete is not None:
            self._stop_callbacks.append(on_complete)

        session = self.current_session
        if session is None:
            self.active_session_id = 0
            self.is_monitoring = False
            self.is_stopping = False
            self._set_start_buttons_enabled(True)
            self._set_top_status(idle_status_text, "muted")
            callbacks = list(self._stop_callbacks)
            self._stop_callbacks.clear()
            for cb in callbacks:
                cb()
            return

        if self.is_stopping:
            return

        self.is_stopping = True
        # 立即註銷目前 UI 工作階段 ID，避免任何舊重連或舊影格再覆蓋「正在停止」
        self.active_session_id = 0
        self._clear_ui_queues()
        self._set_start_buttons_enabled(False)

        self._set_top_status("正在停止...", "warn")
        self._set_banner(f"正在停止（{reason}），等待串流關閉與統計資料落盤...", "warn")
        if not self._ui_has_frame_for_session:
            self._set_preview_placeholder("正在停止並清理資源，請稍候...", fg="#FDE68A")

        session.request_stop()
        stop_started_at = time.monotonic()

        def _poll_stop_done():
            elapsed = time.monotonic() - stop_started_at
            done = session.is_finished()
            timed_out = elapsed >= self.STOP_TIMEOUT_SEC

            if not done and not timed_out:
                self.root.after(50, _poll_stop_done)
                return

            # 清理完成或等待逾時 -> 解除鎖定並呈現實際結果
            self.current_session = None
            self.is_monitoring = False
            self.is_stopping = False
            self._set_start_buttons_enabled(True)
            self._set_count_settings_enabled(True)

            if timed_out and not done:
                self._log(f"[警告] 停止等待逾時（>{self.STOP_TIMEOUT_SEC:.0f}秒），背景串流仍在收尾，已先解除介面鎖定。")
                self._set_top_status(idle_status_text, "warn")
                self._set_banner("停止等待逾時（背景連線收尾中），已恢復可操作狀態。", "warn")
            elif session.cleanup_error:
                self._log(f"[錯誤] 停止時資料落盤發生異常：{session.cleanup_error}")
                self._set_top_status(idle_status_text, "danger")
                self._set_banner(f"已停止，但資料保存失敗：{session.cleanup_error}", "error")
            else:
                self._set_top_status(idle_status_text, "muted")
                if not self._is_closing:
                    self._set_banner(f"已完成停止（{reason}），系統待命中。", "info")

            self._clear_preview_and_counters_for_new_run("雙擊鏡頭預覽")
            self._set_freshness("統計已停止", "muted")
            self._preview_frame_ts = 0.0

            if not self._is_closing:
                self._refresh_history_table()
                if self.los_camera == session.camera:
                    self._load_los_camera(session.camera)

            callbacks = list(self._stop_callbacks)
            self._stop_callbacks.clear()
            for cb in callbacks:
                cb()

        self.root.after(50, _poll_stop_done)

    def _monitoring_loop(self, session: MonitoringSession) -> None:
        """
        單一工作階段背景主迴圈：
        載入模型 -> 開啟串流 -> 等待第一個辨識畫面 -> 持續追蹤辨識 -> 定時存 DB / 錄影 / 截圖 -> 安全清理。
        """
        cam = session.camera
        sid = session.session_id
        mode = session.mode
        report = session.observation
        mode_prefix = "排程" if mode == "schedule" else "即時"

        self._log(f"工作階段 #{sid} 啟動：[{cam.source}] {cam.display_name}（來源：{cam.safe_best_url}，模式：{mode}）")

        interval_start_dt = datetime.datetime.now()
        last_flush_ts = time.time()
        last_snap_ts = 0.0
        last_processed_frame_ts = session.earliest_frame_ts
        tracking_interrupted = False
        interval_frames_analyzed = 0
        video_writer: Optional[cv2.VideoWriter] = None
        analyzer: Optional[YOLOTrafficAnalyzer] = None
        last_reported_stage_sig: Tuple = ()

        safe_cam_name = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in cam.cctv_id or "cam")

        def _emit_stage_once(sig: Tuple, payload: dict) -> None:
            nonlocal last_reported_stage_sig
            if sig == last_reported_stage_sig or session.stop_event.is_set():
                return
            last_reported_stage_sig = sig
            self._emit_session_event(sid, "stage", payload)

        try:
            # 階段 1：載入 YOLO 模型
            try:
                analyzer = self._ensure_yolo_loaded_in_worker(session.model_path)
            except Exception as exc:
                self._log(f"[錯誤] 工作階段 #{sid} 載入 YOLO 模型失敗：{exc}")
                self._emit_session_event(sid, "model_error", {"error": str(exc)})
                return

            if session.stop_event.is_set():
                return

            if session.record_video or session.save_snap:
                os.makedirs(session.output_dir, exist_ok=True)

            # 階段 2：連線監視器串流
            _emit_stage_once(
                ("connecting",),
                {
                    "top": f"{mode_prefix}｜連線中",
                    "top_color": "accent",
                    "banner": f"連線中：{cam.display_name}（{cam.safe_best_url}）",
                    "level": "info",
                    "preview": f"連線中...\n{cam.display_name}",
                    "freshness": "尚未取得辨識資料（連線中）",
                    "freshness_level": "muted",
                },
            )

            reader = session.stream_reader
            if reader is None:
                reader = SmartStreamReader(cam.best_url, cam.image_url, session.snapshot_interval)
                session.stream_reader = reader
                reader.start()

            while not session.stop_event.is_set():
                if report and time.time() >= report.end:
                    break
                frame, frame_ts, st_state, st_msg, st_err, _has_raw = reader.get_snapshot(
                    newer_than=last_processed_frame_ts,
                )

                # 處理斷線／連線失敗重連狀態
                if st_state in {"reconnecting", "source_unavailable", "stale"}:
                    if report and time.time() >= report.start:
                        report.interrupted = True
                    tracking_interrupted = tracking_interrupted or session.has_analyzed_frame
                    err_text = st_err or "串流無回應"
                    if session.has_analyzed_frame:
                        last_t = session.last_frame_dt.strftime("%H:%M:%S") if session.last_frame_dt else "--:--:--"
                        _emit_stage_once(
                            ("reconnecting_stale", st_msg),
                            {
                                "top": f"{mode_prefix}｜斷線重連中（顯示斷線前資料）",
                                "top_color": "warn",
                                "banner": f"{st_msg}｜畫面與計數為斷線前資料",
                                "level": "warn",
                                "freshness": f"斷線前資料（最後更新：{last_t}）｜原因：{err_text}｜{st_msg}",
                                "freshness_level": "warn",
                            },
                        )
                    else:
                        _emit_stage_once(
                            ("reconnecting_no_frame", st_msg),
                            {
                                "top": f"{mode_prefix}｜連線失敗（重試中）",
                                "top_color": "danger",
                                "banner": f"{st_msg}",
                                "level": "error",
                                "preview": f"無法取得影像\n原因：{err_text}\n狀態：{st_msg}",
                                "freshness": f"尚未取得辨識資料｜原因：{err_text}",
                                "freshness_level": "error",
                            },
                        )
                    session.stop_event.wait(0.15)
                    continue

                # 尚未有新影格可推論
                if frame is None or frame_ts <= last_processed_frame_ts:
                    if st_state == "connected" and not session.has_analyzed_frame:
                        _emit_stage_once(
                            ("waiting_first_frame",),
                            {
                                "top": f"{mode_prefix}｜等待第一個辨識畫面",
                                "top_color": "accent",
                                "banner": f"串流已連線，等待第一個辨識畫面：{cam.display_name}",
                                "level": "info",
                                "preview": f"已連線，等待第一個辨識畫面...\n{cam.display_name}",
                                "freshness": "尚未取得辨識資料（等待第一個辨識畫面）",
                                "freshness_level": "muted",
                            },
                        )
                    session.stop_event.wait(0.01)
                    continue

                if report:
                    if not report.accept(frame, frame_ts):
                        last_processed_frame_ts = frame_ts
                        continue
                    if report.last is not None and (
                        frame_ts - report.last > TRACK_GAP_SECONDS or not reader.can_display(report.last)
                    ):
                        tracking_interrupted = report.interrupted = True

                # 收到第一個原始影格、準備進行首次 YOLO 推論
                if not session.has_analyzed_frame:
                    _emit_stage_once(
                        ("waiting_first_inference",),
                        {
                            "top": f"{mode_prefix}｜等待第一個辨識畫面",
                            "top_color": "accent",
                            "banner": f"正在執行首張影格 YOLO 辨識：{cam.display_name}",
                            "level": "info",
                            "preview": f"等待第一個辨識畫面...\n{cam.display_name}",
                            "freshness": "尚未取得辨識資料（首張影格推論中）",
                            "freshness_level": "muted",
                        },
                    )

                reset_tracks = tracking_interrupted or frame_ts - last_processed_frame_ts > TRACK_GAP_SECONDS
                last_processed_frame_ts = frame_ts

                try:
                    with self._model_lock:
                        if reset_tracks and session.has_analyzed_frame:
                            analyzer.reset_tracking()
                        tracking_interrupted = False
                        annotated, totals = analyzer.process_frame(
                            frame,
                            conf_threshold=session.confidence,
                            count_mode=session.count_mode,
                            line_ratio=session.line_ratio,
                            road_view=session.road_view,
                            frame_timestamp=frame_ts,
                        )
                except Exception as exc:
                    if report:
                        report.failed = tracking_interrupted = True
                    self._log(f"[警告] 工作階段 #{sid} YOLO 推論異常：{exc}")
                    session.stop_event.wait(0.2)
                    continue

                if report:
                    report.analyzed(frame_ts)
                if session.stop_event.is_set():
                    break

                frame_now_dt = datetime.datetime.now()
                if interval_frames_analyzed == 0:
                    interval_start_dt = frame_now_dt
                interval_frames_analyzed += 1
                session.has_analyzed_frame = True
                session.last_frame_dt = frame_now_dt
                last_reported_stage_sig = ("analyzing",)

                # 推送帶有 session_id 的標註影格至主執行緒渲染
                try:
                    if self.ui_frame_queue.full():
                        self.ui_frame_queue.get_nowait()
                    self.ui_frame_queue.put_nowait((sid, annotated, totals, frame_now_dt))
                except Exception:
                    pass

                # 錄製標註影片
                if session.record_video:
                    if video_writer is None:
                        h, w = annotated.shape[:2]
                        ts_tag = frame_now_dt.strftime("%Y%m%d_%H%M%S")
                        v_path = os.path.join(session.output_dir, f"{safe_cam_name}_{ts_tag}.mp4")
                        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                        video_writer = cv2.VideoWriter(v_path, fourcc, 10.0, (w, h))
                        self._log(f"開始錄製標註影片：{v_path}")
                    video_writer.write(annotated)

                # 定期截圖存檔
                now_ts = time.time()
                if session.save_snap and (now_ts - last_snap_ts >= session.snap_min * 60):
                    ts_tag = frame_now_dt.strftime("%Y%m%d_%H%M%S")
                    s_path = os.path.join(session.output_dir, f"snap_{safe_cam_name}_{ts_tag}.jpg")
                    cv2.imwrite(s_path, annotated)
                    last_snap_ts = now_ts
                    self._log(f"已儲存定期標註截圖：{s_path}")

                # 定時寫入 SQLite：僅在該區間確實分析到有效影格時才寫入，避免將斷線空窗寫成零車流
                if now_ts - last_flush_ts >= session.interval_min * 60:
                    if interval_frames_analyzed > 0:
                        now_dt = datetime.datetime.now()
                        delta = analyzer.pop_interval_counts()
                        self.db.insert_interval_record(
                            start_dt=interval_start_dt,
                            end_dt=now_dt,
                            camera_id=cam.cctv_id,
                            camera_name=cam.display_name,
                            counts=delta,
                            mode=mode,
                        )
                        veh_n = delta["car"] + delta["motorcycle"] + delta["bus"] + delta["truck"] + delta["bicycle"]
                        self._log(
                            f"已寫入統計紀錄（{interval_start_dt.strftime('%H:%M')}~{now_dt.strftime('%H:%M')}，"
                            f"分析 {interval_frames_analyzed} 影格）："
                            f"車輛 {veh_n}（汽:{delta['car']} 機:{delta['motorcycle']} 公:{delta['bus']} 卡:{delta['truck']}）｜行人 {delta['person']}"
                        )
                        interval_frames_analyzed = 0
                        interval_start_dt = now_dt
                    last_flush_ts = now_ts

        except Exception as exc:
            if report:
                report.failed = True
            session.cleanup_error = f"監控執行異常：{exc}"
            self._log(f"[錯誤] 工作階段 #{sid} 監控迴圈異常：{exc}")

        finally:
            # 1. 停止所屬串流讀取器
            try:
                if session.stream_reader is not None and not session.shared_reader:
                    session.stream_reader.stop(wait=True, timeout=2.5)
            except Exception as exc:
                self._log(f"[警告] 工作階段 #{sid} 關閉串流時發生例外：{exc}")

            # 2. 寫入最後一批統計（受 claim_tail_flush 保護最多一次，且僅在有實際分析影格時寫入）
            if analyzer is not None:
                analyzer.finish_pending_people()
            if (analyzer is not None and (interval_frames_analyzed > 0 or any(analyzer.interval_counts.values()))
                    and session.claim_tail_flush()):
                try:
                    remaining = analyzer.pop_interval_counts()
                    end_dt = datetime.datetime.now()
                    self.db.insert_interval_record(
                        start_dt=interval_start_dt,
                        end_dt=end_dt,
                        camera_id=cam.cctv_id,
                        camera_name=cam.display_name,
                        counts=remaining,
                        mode=mode,
                    )
                    self._log(
                        f"工作階段 #{sid} 已寫入尾段統計（共分析 {interval_frames_analyzed} 影格）。"
                    )
                except Exception as exc:
                    session.cleanup_error = f"寫入尾段統計失敗：{exc}"
                    self._log(f"[錯誤] 工作階段 #{sid} {session.cleanup_error}")
            elif interval_frames_analyzed == 0:
                self._log(f"工作階段 #{sid} 結束（未分析到有效影格，略過寫入零車流紀錄）。")

            # 3. 即使統計寫入發生錯誤，錄影資源仍保證釋放
            if video_writer is not None:
                try:
                    video_writer.release()
                    self._log(f"工作階段 #{sid} 已安全封存錄製影片檔案。")
                except Exception as exc:
                    err_msg = f"釋放錄影檔失敗：{exc}"
                    session.cleanup_error = f"{session.cleanup_error}；{err_msg}" if session.cleanup_error else err_msg
                    self._log(f"[錯誤] 工作階段 #{sid} {err_msg}")

            if report:
                try:
                    path = report.save(session, analyzer, session.stopped_at or time.time())
                    self._log(f"本機統計已匯出：{path}")
                except Exception as exc:
                    session.cleanup_error = f"本機 JSON 匯出失敗：{exc}"
                    self._log(session.cleanup_error)
            if analyzer is not None and session.road_view is not None and session.has_analyzed_frame:
                try:
                    self.db.save_los_result(
                        self._road_camera_key(cam), session.last_frame_dt or datetime.datetime.now(),
                        session.road_view, analyzer.travel_summary(),
                    )
                except sqlite3.Error as exc:
                    self._log(f"[錯誤] 保存道路服務水準觀測失敗：{exc}")
            session.finalized_event.set()

    # ==========================================================================
    # 日期區間自動排程引擎（與統一非阻塞停止機制整合）
    # ==========================================================================

    @staticmethod
    def _parse_date(date_str: str) -> datetime.date:
        return datetime.datetime.strptime(date_str.strip(), "%Y-%m-%d").date()

    @staticmethod
    def _parse_hm(hm_str: str) -> datetime.time:
        return datetime.datetime.strptime(hm_str.strip(), "%H:%M").time()

    @staticmethod
    def _is_within_schedule(
        now: datetime.datetime,
        start_d: datetime.date,
        end_d: datetime.date,
        daily_start: datetime.time,
        daily_end: datetime.time,
    ) -> Tuple[str, str]:
        today = now.date()
        cur_t = now.time()

        if today > end_d:
            return "finished", "已超過結束日期，排程完成"
        if today == end_d and daily_start <= daily_end and cur_t > daily_end:
            return "finished", "今日排程時段已結束，整體排程完成"
        if today < start_d:
            return "before", f"等待開始日期（將於 {start_d} {daily_start.strftime('%H:%M')} 自動啟動）"

        if daily_start <= daily_end:
            in_window = daily_start <= cur_t <= daily_end
        else:
            in_window = (cur_t >= daily_start) or (cur_t <= daily_end)

        if in_window:
            return "active", f"排程自動截取執行中（今日時段 {daily_start.strftime('%H:%M')} ~ {daily_end.strftime('%H:%M')}）"
        return "waiting_window", f"排程待命中（等待每日時段 {daily_start.strftime('%H:%M')} ~ {daily_end.strftime('%H:%M')}）"

    def _start_schedule(self) -> None:
        if self.is_stopping:
            self._set_banner("正在停止上一個工作階段，請稍候完成後再啟動排程。", "warn")
            return
        if self.selected_camera is None:
            self._set_banner("請先至「分頁 1」選擇一支台灣監視器鏡頭，再啟動自動排程。", "warn")
            return
        if not ULTRALYTICS_AVAILABLE:
            self._set_banner("無法執行：尚未安裝 ultralytics 套件（pip install ultralytics）", "error")
            return

        try:
            start_d = self._parse_date(self.var_sched_start_date.get())
            end_d = self._parse_date(self.var_sched_end_date.get())
            daily_start = self._parse_hm(self.var_sched_daily_start.get())
            daily_end = self._parse_hm(self.var_sched_daily_end.get())
            if end_d < start_d:
                raise ValueError("結束日期不可早於開始日期。")
        except Exception as exc:
            self._set_banner(f"日期或時間格式錯誤（請使用 YYYY-MM-DD 與 HH:MM）：{exc}", "error")
            return

        local = self.var_local_report.get()
        if local:
            if self.selected_camera.best_url != FUCHIEN_URL or self.selected_camera.image_url not in ("", FUCHIEN_URL):
                self._set_banner("請選擇府前路一段與台灣銀行前西桿（向西）官方鏡頭。", "warn")
                return
            if daily_start >= daily_end or self.var_count_mode.get() != "line":
                self._set_banner("本機統計請選越線計數，並設定同一天內開始早於結束的時段（台灣時間）。", "warn")
                return

        cfg = {
            "local": local,
            "camera": self.selected_camera,
            "start_d": start_d,
            "end_d": end_d,
            "daily_start": daily_start,
            "daily_end": daily_end,
            "interval_min": max(1, int(self.var_sched_interval_min.get() or 5)),
            "record_video": not local and bool(self.var_sched_record_video.get()),
            "save_snap": not local and bool(self.var_sched_save_snap.get()),
            "snap_min": max(1, int(self.var_sched_snap_min.get() or 15)),
            "output_dir": self.var_sched_output_dir.get().strip() or os.path.abspath("captured_output"),
        }

        def _begin_schedule():
            if self._is_closing:
                return
            self.schedule_config = cfg
            self.schedule_active = True
            self.schedule_stop_event.clear()
            self._log(
                f"已啟動日期區間自動排程：{start_d} ~ {end_d}，"
                f"每日 {daily_start.strftime('%H:%M')} ~ {daily_end.strftime('%H:%M')}，"
                f"目標鏡頭：{cfg['camera'].display_name}"
            )
            self._set_banner("日期區間自動排程已啟動，請保持電腦開機與網路連線。", "success")
            self.schedule_thread = threading.Thread(
                target=self._schedule_daemon_loop,
                name="ScheduleDaemon",
                daemon=True,
            )
            self.schedule_thread.start()

        if self.is_monitoring or self.current_session is not None:
            self._stop_monitoring_internal(reason="切換至自動排程", on_complete=_begin_schedule)
            return

        _begin_schedule()

    def _stop_schedule(self) -> None:
        if not self.schedule_active and self.current_session is None:
            return
        self.schedule_active = False
        self.schedule_stop_event.set()
        self.var_sched_status.set("正在停止排程...")
        self._log("使用者要求手動停止自動排程。")
        self._stop_monitoring_internal(
            reason="手動停止排程",
            on_complete=lambda: self.var_sched_status.set("排程已手動停止"),
        )

    def _schedule_daemon_loop(self) -> None:
        """
        排程守護執行緒：所有啟動／停止工作階段動作皆派送回 Tk 主執行緒，
        與手動操作及關窗共用同一套非阻塞狀態機與清理規則。
        """
        cfg = self.schedule_config
        while not self.schedule_stop_event.is_set() and self.schedule_active:
            now = datetime.datetime.now(TAIPEI if cfg["local"] else None)
            state, desc = self._is_within_schedule(
                now, cfg["start_d"], cfg["end_d"], cfg["daily_start"], cfg["daily_end"]
            )
            if cfg["local"] and state in ("before", "waiting_window"):
                soon = now + PRECONNECT
                if (cfg["start_d"] <= soon.date() <= cfg["end_d"]
                        and cfg["daily_start"] <= soon.time() < cfg["daily_end"]):
                    state, desc = "active", "預先連線中，時段開始後才計數"
            self.root.after(0, lambda s=state, d=desc, c=cfg: self._apply_schedule_tick_on_ui(s, d, c))

            if state == "finished":
                break
            self.schedule_stop_event.wait(1.0)

    def _apply_schedule_tick_on_ui(self, state: str, desc: str, cfg: dict) -> None:
        """於 Tk 主執行緒處理排程狀態變化。"""
        if self._is_closing or not self.schedule_active or cfg is not self.schedule_config:
            return

        self.var_sched_status.set(desc)

        if state == "active":
            if not self.is_monitoring and not self.is_stopping and self.current_session is None:
                observation = None
                if cfg["local"]:
                    now = datetime.datetime.now(TAIPEI)
                    day = now.date() if cfg["daily_start"] <= now.time() < cfg["daily_end"] else (now + PRECONNECT).date()
                    start = datetime.datetime.combine(day, cfg["daily_start"], TAIPEI)
                    end = datetime.datetime.combine(day, cfg["daily_end"], TAIPEI)
                    if not (cfg["start_d"] <= day <= cfg["end_d"] and start - PRECONNECT <= now < end):
                        return
                    if cfg.get("report_date") == day:
                        return
                    observation = LocalObservation(start.timestamp(), end.timestamp())
                self._log("進入指定日期時段，自動啟動鏡頭截取與 YOLO 統計...")
                self._launch_monitoring_worker(
                    cam=cfg["camera"],
                    mode="schedule",
                    interval_min=cfg["interval_min"],
                    record_video=cfg["record_video"],
                    save_snap=cfg["save_snap"],
                    snap_min=cfg["snap_min"],
                    output_dir=cfg["output_dir"],
                    observation=observation,
                )
                if observation and self.current_session is not None:
                    cfg["report_date"] = day
        elif state in ("before", "waiting_window"):
            if (self.is_monitoring or self.current_session is not None) and not self.is_stopping:
                self._log("超出今日排程時段，自動暫停截取並保存本時段統計。")
                self._stop_monitoring_internal(
                    reason="排程時段結束",
                    idle_status_text=desc,
                )
            elif not self.is_stopping:
                self._set_top_status(desc, "muted")
        elif state == "finished":
            self.schedule_active = False
            self.schedule_stop_event.set()
            self._log("所有指定日期區間排程已執行完畢！可至「分頁 3」查詢與匯出報表。")

            def _on_sched_finished():
                self.var_sched_status.set("排程已完成")
                if cfg["local"]:
                    self._set_banner("排程已結束，請在排程紀錄確認 JSON 匯出結果及路徑。", "info")
                else:
                    self._set_banner("日期區間自動排程已完成！請至報表分頁檢視或匯出 CSV。", "success")

            if (self.is_monitoring or self.current_session is not None) and not self.is_stopping:
                self._stop_monitoring_internal(
                    reason="排程結束",
                    on_complete=_on_sched_finished,
                )
            else:
                _on_sched_finished()

    # ==========================================================================
    # 歷史統計查詢與匯出
    # ==========================================================================

    def _refresh_history_table(self) -> None:
        start_s = self.var_hist_start.get().strip()
        end_s = self.var_hist_end.get().strip()
        kw = self.var_hist_kw.get().strip()
        grp = self.var_hist_group.get()

        rows = self.db.query_summary(start_s, end_s, camera_keyword=kw, group_by=grp,
                                     include_record_id=True, include_directions=True)
        report_width = 10 + len(DIRECTION_COLUMNS)
        self._last_hist_rows = [row[:report_width] for row in rows]

        for item in self.hist_tree.get_children():
            self.hist_tree.delete(item)

        sum_veh = 0
        sum_person = 0
        for row in rows:
            record = {"iid": str(row[report_width])} if grp == "raw" else {}
            values = tuple(NO_DATA_MARK if value is None else value for value in row[:report_width])
            self.hist_tree.insert("", tk.END, values=values, **record)
            sum_veh += int(row[8] or 0)
            sum_person += int(row[9] or 0)

        self.var_hist_summary.set(
            f"查詢區間 {start_s} ~ {end_s} ｜ 共 {len(rows)} 筆紀錄 ｜ 區間累計車輛：{sum_veh} 輛 ｜ 區間累計行人：{sum_person} 人"
        )

        self._sync_history_delete()

    def _sync_history_delete(self) -> None:
        available = self.var_hist_group.get() == "raw" and bool(self.hist_tree.selection())
        self.btn_delete_history.state(["!disabled" if available else "disabled"])

    def _delete_selected_history(self) -> None:
        selected = self.hist_tree.selection()
        if self.var_hist_group.get() != "raw" or not selected:
            return
        details = [self.hist_tree.item(iid, "values") for iid in selected[:5]]
        lines = [f"{date} {period}　{camera}" for date, period, camera, *_ in details]
        summary = "\n".join(lines)
        if len(selected) > len(details):
            summary += f"\n另有 {len(selected) - len(details)} 筆"
        if not messagebox.askyesno(
            "刪除統計明細", f"確定永久刪除選取的 {len(selected)} 筆紀錄？\n\n{summary}", parent=self.root,
        ):
            return
        try:
            deleted = self.db.delete_records([int(iid) for iid in selected])
        except sqlite3.Error as exc:
            messagebox.showerror("刪除失敗", str(exc), parent=self.root)
            return
        self._refresh_history_table()
        self._set_banner(f"已刪除 {deleted} 筆統計明細。", "success")

    def _export_history_csv(self) -> None:
        if not self._last_hist_rows:
            self._set_banner("目前查詢區間無資料可匯出。", "warn")
            return

        default_name = f"taiwan_traffic_stats_{self.var_hist_start.get()}_to_{self.var_hist_end.get()}.csv"
        path = filedialog.asksaveasfilename(
            title="匯出統計報表為 CSV",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV 檔案 (Excel 相容)", "*.csv")],
        )
        if not path:
            return

        try:
            self.db.export_csv(self._last_hist_rows, path)
            self._set_banner(f"報表已成功匯出至：{path}", "success")
            self._log(f"已匯出統計 CSV：{path}")
        except Exception as exc:
            self._set_banner(f"匯出失敗：{exc}", "error")

    def _on_closing(self) -> None:
        """關閉視窗前採統一非阻塞清理流程，確保串流關閉、尾段統計落盤與錄影釋放後再銷毀視窗。"""
        if self._is_closing:
            return
        self._is_closing = True
        self._close_preview(update_ui=False)
        self.schedule_active = False
        self.schedule_stop_event.set()

        def _finish_destroy():
            try:
                self.root.destroy()
            except Exception:
                pass

        if self.is_monitoring or self.is_stopping or self.current_session is not None:
            self._set_banner("正在停止並保存資料，完成後將自動關閉視窗...", "warn")
            self._stop_monitoring_internal(
                reason="關閉程式",
                on_complete=_finish_destroy,
            )
        else:
            _finish_destroy()


# ==============================================================================
# 8. 程式進入點（支援測試用暫存資料庫與快取參數）
# ==============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="台灣公開監視器 YOLO 車流與行人自動排程統計系統")
    parser.add_argument("--db", dest="db_path", default=None, help="指定 SQLite 資料庫路徑（預設 traffic_stats.db）")
    parser.add_argument("--cache", dest="cache_path", default=None, help="指定鏡頭清單快取路徑（預設 taiwan_cctv_cache.json）")
    args, _unknown = parser.parse_known_args()

    root = tk.Tk()
    TaiwanCCTVYoloApp(root, db_path=args.db_path, cache_path=args.cache_path)
    root.mainloop()


if __name__ == "__main__":
    main()
