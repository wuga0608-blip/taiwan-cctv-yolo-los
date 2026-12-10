"""Official public traffic camera sources and district lookup."""

import csv
import gzip
import html
import io
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from zipfile import ZipFile

import cv2
import numpy as np


CITIES = (
    "臺南市", "臺北市", "新北市", "基隆市", "桃園市", "新竹市", "新竹縣",
    "苗栗縣", "臺中市", "彰化縣", "南投縣", "雲林縣", "嘉義市", "嘉義縣",
    "高雄市", "屏東縣", "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣", "金門縣", "連江縣",
)
UNKNOWN_DISTRICT = "行政區未分類"
UNKNOWN_ROAD = "路段未分類"
TAIWAN_DISTRICTS = Path(__file__).with_name("town_boundaries_1140318.json.gz")
TAINAN_RESOURCE = "https://data.tainan.gov.tw/Resource/e09691fb-cb0c-4204-b58e-910cb60d7a02"


@dataclass(frozen=True)
class CatalogSource:
    agency: str
    dataset: str
    url: str
    format: str


CATALOG_SOURCES = {
    "臺南市": CatalogSource("臺南市政府交通局", TAINAN_RESOURCE,
        "https://soa.tainan.gov.tw/Api/Service/Get/e09691fb-cb0c-4204-b58e-910cb60d7a02", "json"),
    "嘉義縣": CatalogSource("嘉義縣政府", "https://data.gov.tw/dataset/122133",
        "https://ws-tm.cyhg.gov.tw/Download.ashx?n=Y2N0dmxpc3QtdjEub2Rz&u=LzAwMS9VcGxvYWQvMTM0Mi9yZWxmaWxlLzEyNTU4LzE5NjM5NS81ZTYwMzg5Zi0yZmE5LTQ3ZGQtYWY2NS0zYzZkMDc2ZWVmNDYub2Rz", "ods"),
    "基隆市": CatalogSource("基隆市政府交通處", "https://data.gov.tw/dataset/59458",
        "https://www.klcg.gov.tw/wSite/public/Attachment/016/f1728008895657.csv", "csv"),
    "嘉義市": CatalogSource("嘉義市政府", "https://data.gov.tw/dataset/173813",
        "https://data.chiayi.gov.tw/opendata/api/getResource?oid=452283a9-bb9f-40fd-b748-228dd5c3fb1e&rid=c353736b-c126-4652-bc33-951423d73431", "xml"),
    "臺中市": CatalogSource("臺中市政府交通局", "https://data.gov.tw/dataset/85093",
        "https://newdatacenter.taichung.gov.tw/api/v1/no-auth/resource.download?rid=695dc746-4b1e-4d1d-98a8-a894e7d8dc81", "json"),
}
POINTS_ONLY = {
    "臺北市": "https://data.gov.tw/dataset/121253",
    "新北市": "https://data.gov.tw/dataset/158108",
    "高雄市": "https://data.gov.tw/dataset/170694",
}
ROAD_NAME = re.compile(r"[\u3400-\u9fffA-Za-z0-9]+?(?:大道|道路|公路|路|街|線)(?:[一二三四五六七八九十0-9]+段)?(?:[0-9]+巷)?$")


def _json_rows(payload: object) -> list[dict]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key.lower() in {"data", "result", "records", "cctvs", "items", "value"}:
                rows = _json_rows(value)
                if rows:
                    return rows
    return []


def decode_rows(content: bytes, format_name: str) -> list[dict]:
    """Read official JSON, CSV, XML or ODS into named columns."""
    if format_name == "json":
        return _json_rows(json.loads(content))
    if format_name == "html":
        # The official resource also publishes a JSON text preview in its HTML.
        page = html.unescape(content.decode("utf-8-sig"))
        start = re.search(r'\[\s*\{\s*"Location"\s*:', page)
        return _json_rows(json.JSONDecoder().raw_decode(page[start.start():])[0]) if start else []
    if format_name == "csv":
        try:
            raw = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raw = content.decode("cp950")
        return list(csv.DictReader(io.StringIO(raw)))
    if format_name == "xml":
        root = ET.fromstring(content)
        return [
            {child.tag.split("}")[-1]: child.text for child in row.iter() if child is not row and not len(child)}
            for row in root.iter() if row.tag.split("}")[-1].lower() == "cctv"
        ]
    if format_name == "ods" and content.startswith(b"PK"):
        ns = {"t": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
              "p": "urn:oasis:names:tc:opendocument:xmlns:text:1.0"}
        with ZipFile(io.BytesIO(content)) as book:
            if book.getinfo("content.xml").file_size > 20_000_000:
                raise ValueError("ODS 內容超出預期大小")
            root = ET.fromstring(book.read("content.xml"))
        rows = []
        repeat = "{" + ns["t"] + "}number-columns-repeated"
        for row in root.findall(".//t:table-row", ns):
            values = []
            for cell in list(row)[:64]:
                value = " ".join("".join(paragraph.itertext()) for paragraph in cell.findall("p:p", ns))
                values.extend([value] * min(int(cell.get(repeat, "1")), 64 - len(values)))
            if any(values):
                rows.append(values)
        for index, row in enumerate(rows):
            if "videostreamurl" in [value.strip().lower() for value in row]:
                return [dict(zip(row, values)) for values in rows[index + 1:]]
        return []
    if format_name == "ods":
        return decode_rows(content, "csv")
    raise ValueError(f"未支援的資料格式：{format_name}")


def road_sections(location: str) -> tuple[str, ...]:
    """Index each named approach while retaining the full published location separately."""
    cleaned = re.split(r"[(（]", location, maxsplit=1)[0]
    values = []
    for part in re.split(r"與|及|／|、|[×Ｘ]", cleaned):
        part = re.split(r"路口|街口", part.strip(), maxsplit=1)[0] + (
            "路" if "路口" in part else "街" if "街口" in part else ""
        )
        part = re.sub(r"口.*$", "", part)
        matches = ROAD_NAME.search(part.strip())
        if matches:
            values.append(matches.group())
    return tuple(dict.fromkeys(values))


@lru_cache(maxsize=1)
def district_boundaries() -> dict:
    """Read packaged NLSC 114-03-18 longitude/latitude polygon rings."""
    if not TAIWAN_DISTRICTS.exists():
        return {}
    with gzip.open(TAIWAN_DISTRICTS, "rt", encoding="utf-8") as data:
        return {
            city: {
                district: (bbox, [np.asarray(ring, dtype=np.float32) for ring in rings])
                for district, (bbox, rings) in districts.items()
            }
            for city, districts in json.load(data).items()
        }


def resolve_district(city: str, location: str, lon: str, lat: str) -> str:
    """Use an explicit district prefix, then polygon containment by public camera coordinates."""
    districts = district_boundaries().get(city, {})
    name = location.strip()
    if name.startswith(city):
        name = name[len(city):].lstrip()
    for district in districts:
        if name.startswith(district):
            return district
    try:
        point = (float(lon), float(lat))
    except (ValueError, TypeError):
        return ""
    if not (118 <= point[0] <= 123 and 21 <= point[1] <= 27):
        return ""
    containing = []
    for district, ((xmin, ymin, xmax, ymax), rings) in districts.items():
        if xmin <= point[0] <= xmax and ymin <= point[1] <= ymax:
            positions = [cv2.pointPolygonTest(ring, point, False) for ring in rings]
            if 0 in positions:
                return ""
            if sum(position > 0 for position in positions) % 2:
                containing.append(district)
    return containing[0] if len(containing) == 1 else ""
