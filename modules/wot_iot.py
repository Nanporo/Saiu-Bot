"""
環境部 環境物聯網 (https://wot.moenv.gov.tw/) 微型感測器資料

- 感測器只量測 PM2.5，並非完整 AQI。
- 資料來源為網站前端使用的公開端點，無需 API Key，但非官方文件化的 API，格式可能變動。
"""
import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone

import aiohttp

from modules.town_mapping import load_town_mapping

logger = logging.getLogger(__name__)

TW_TZ = timezone(timedelta(hours=8))
WOT_LAYER_ROOT = "https://wot.moenv.gov.tw/Layer/"
DEVICE_LIST_URL = "http://10.0.18.30/api/v1/device/iot?fields=lon,lat,desc,name&display=true"

DEVICE_TTL = 24 * 3600      # 感測器清單 (約 1.1 MB) 一天更新一次
READINGS_TTL = 10 * 60      # 數值每 5 分鐘更新，快取 10 分鐘
MAX_VALID_PM25 = 500        # 超過視為故障值
MIN_VALUES_PER_SENSOR = 3   # 近一小時至少要有幾筆 5 分鐘數值
SLOTS_PER_HOUR = 12
OUTLIER_RADIUS_KM = 2.0     # 異常偵測的鄰近範圍
OUTLIER_MIN_NEIGHBORS = 3   # 鄰近感測器不足時無法判斷，予以保留
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)

_device_cache = {"ts": 0.0, "devices": None}
_readings_cache = {"ts": 0.0, "result": None}
_lock = asyncio.Lock()


# ---------- 等級 (沿用 cogs/aqi.py 的 PM2.5 分級) ----------
PM25_LEVELS = [
    (15.4, "良好", "🟢", (0, 232, 0, 255)),
    (35.4, "普通", "🟡", (255, 255, 0, 255)),
    (54.4, "對敏感族群不健康", "🟠", (255, 126, 0, 255)),
    (150.4, "對所有族群不健康", "🔴", (255, 0, 0, 255)),
    (250.4, "非常不健康", "🟣", (143, 63, 151, 255)),
    (float("inf"), "危害", "🟤", (126, 0, 35, 255)),
]


def pm25_level(value: float):
    """回傳 (等級名稱, emoji, RGBA)"""
    for upper, name, emoji, color in PM25_LEVELS:
        if value <= upper:
            return name, emoji, color
    return PM25_LEVELS[-1][1:]


# ---------- 地理工具 ----------
def haversine_km(lat1, lon1, lat2, lon2):
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _build_town_index():
    towns = {}
    for items in load_town_mapping().values():
        for item in items:
            fullname, lat, lon = item[0], item[1], item[2]
            if lat is not None and lon is not None:
                towns[fullname] = (lat, lon)
    grid = {}
    for name, (lat, lon) in towns.items():
        grid.setdefault((int(lat * 5), int(lon * 5)), []).append((name, lat, lon))
    return grid


def _assign_towns(devices: dict):
    """以最近的鄉鎮市區中心點指派感測器所屬地區 (0.2 度網格加速)"""
    grid = _build_town_index()
    for dev in devices.values():
        lat, lon = dev["lat"], dev["lon"]
        cx, cy = int(lat * 5), int(lon * 5)
        best, best_d = None, float("inf")
        for radius in (1, 2, 3):
            for dx in range(-radius, radius + 1):
                for dy in range(-radius, radius + 1):
                    for name, t_lat, t_lon in grid.get((cx + dx, cy + dy), ()):
                        d = haversine_km(lat, lon, t_lat, t_lon)
                        if d < best_d:
                            best, best_d = name, d
            if best is not None:
                break
        dev["town"] = best if best_d < 20 else None


# ---------- 抓取 ----------
async def _get_json(session, endpoint, params):
    async with session.get(WOT_LAYER_ROOT + endpoint, params=params, timeout=REQUEST_TIMEOUT) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        return await resp.json(content_type=None)


async def _fetch_devices(session):
    now = time.time()
    if _device_cache["devices"] is not None and now - _device_cache["ts"] < DEVICE_TTL:
        return _device_cache["devices"]
    try:
        raw = await _get_json(session, "get_json", {"url": DEVICE_LIST_URL})
        devices = {}
        for d in raw or []:
            lat, lon, dev_id = d.get("lat"), d.get("lon"), d.get("_id")
            if lat is None or lon is None or dev_id is None:
                continue
            devices[str(dev_id)] = {"lat": float(lat), "lon": float(lon), "name": d.get("name", ""), "desc": d.get("desc", "")}
        if not devices:
            raise RuntimeError("感測器清單為空")
        await asyncio.to_thread(_assign_towns, devices)
        _device_cache.update(ts=now, devices=devices)
    except Exception as e:
        logger.warning("⚠️ [微型感測器] 取得感測器清單失敗：%r", e)
    return _device_cache["devices"]  # 失敗時沿用舊清單 (可能為 None)


async def _fetch_hour(session, hour_dt):
    """回傳 {十進位 id: [12 個 5 分鐘 PM2.5 數值或 None]}"""
    result = await _get_json(session, "get_device_data", {"time": hour_dt.strftime("%Y-%m-%d %H:%M"), "type": "government"})
    if not isinstance(result, dict) or result.get("status") != "success":
        raise RuntimeError(f"status={result.get('status') if isinstance(result, dict) else type(result)}")
    out = {}
    for hex_id, series in (result.get("data") or {}).items():
        values = []
        for slot in series.split("|"):
            parts = slot.split(",")
            v = None
            if parts[0] and len(parts) != 2:  # 2 段代表帶有錯誤碼
                try:
                    v = int(parts[0], 16)
                except ValueError:
                    v = None
                if v is not None and not (0 <= v < MAX_VALID_PM25):
                    v = None
            values.append(v)
        values += [None] * (SLOTS_PER_HOUR - len(values))
        out[str(int(hex_id, 16))] = values[:SLOTS_PER_HOUR]
    return out


async def get_iot_readings(session):
    """
    取得各微型感測器近一小時的 PM2.5 平均值。
    回傳 {"time": datetime, "sensors": [{"id","lat","lon","town","pm25"}]}，失敗回傳 None。
    """
    async with _lock:
        now = time.time()
        if _readings_cache["result"] is not None and now - _readings_cache["ts"] < READINGS_TTL:
            return _readings_cache["result"]

        devices = await _fetch_devices(session)
        if not devices:
            return _readings_cache["result"]

        cur_hour = datetime.now(TW_TZ).replace(minute=0, second=0, microsecond=0)
        prev_hour = cur_hour - timedelta(hours=1)
        try:
            prev_data, cur_data = await asyncio.gather(_fetch_hour(session, prev_hour), _fetch_hour(session, cur_hour))
        except Exception as e:
            logger.warning("⚠️ [微型感測器] 取得感測數值失敗：%r", e)
            return _readings_cache["result"]

        # 以全體最後一個有數值的時段作為資料時間
        latest_slot = -1
        for series in cur_data.values():
            for i in range(SLOTS_PER_HOUR - 1, latest_slot, -1):
                if series[i] is not None:
                    latest_slot = i
                    break
        if latest_slot >= 0:
            data_time = cur_hour + timedelta(minutes=5 * latest_slot)
            window_end = SLOTS_PER_HOUR + latest_slot + 1
        else:
            data_time = prev_hour + timedelta(minutes=55)
            window_end = SLOTS_PER_HOUR
        window_start = window_end - SLOTS_PER_HOUR

        sensors = []
        empty = [None] * SLOTS_PER_HOUR
        for dev_id in set(prev_data) | set(cur_data):
            dev = devices.get(dev_id)
            if not dev:
                continue
            combined = prev_data.get(dev_id, empty) + cur_data.get(dev_id, empty)
            vals = [v for v in combined[window_start:window_end] if v is not None]
            if len(vals) < MIN_VALUES_PER_SENSOR:
                continue
            sensors.append({
                "id": dev_id,
                "lat": dev["lat"],
                "lon": dev["lon"],
                "town": dev.get("town"),
                "pm25": sum(vals) / len(vals),
            })

        if not sensors:
            return _readings_cache["result"]

        sensors, excluded = await asyncio.to_thread(_remove_outliers, sensors)
        if excluded:
            logger.debug("[微型感測器] 已排除 %d 個疑似故障感測器", excluded)

        result = {"time": data_time, "sensors": sensors, "excluded": excluded}
        _readings_cache.update(ts=now, result=result)
        return result


# ---------- 彙整 ----------
def _median(values):
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _remove_outliers(sensors):
    """
    空間異常偵測：與周邊 2 公里內感測器中位數差異過大者視為故障。
    整個區域一起偏高 (真實污染事件) 不會被剔除。
    回傳 (保留的感測器, 剔除數量)
    """
    grid = {}
    for i, s in enumerate(sensors):
        grid.setdefault((int(s["lat"] * 50), int(s["lon"] * 50)), []).append(i)  # 0.02 度網格

    kept = []
    for i, s in enumerate(sensors):
        cx, cy = int(s["lat"] * 50), int(s["lon"] * 50)
        neighbors = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((cx + dx, cy + dy), ()):
                    if j != i:
                        o = sensors[j]
                        if haversine_km(s["lat"], s["lon"], o["lat"], o["lon"]) <= OUTLIER_RADIUS_KM:
                            neighbors.append(o["pm25"])
        if len(neighbors) >= OUTLIER_MIN_NEIGHBORS:
            m = _median(neighbors)
            v = s["pm25"]
            if v > max(3 * m, m + 20) or (v < m / 3 and m - v > 20):
                continue
        kept.append(s)
    return kept, len(sensors) - len(kept)


def aggregate_by_town(sensors):
    """以鄉鎮市區彙整：最高值、最低值、中位數 (感測器已先經 _remove_outliers 剔除異常)"""
    groups = {}
    for s in sensors:
        if s.get("town"):
            groups.setdefault(s["town"], []).append(s["pm25"])
    return [
        {"town": town, "max": max(vals), "min": min(vals), "pm25": _median(vals), "count": len(vals)}
        for town, vals in groups.items()
    ]


def nearby_median(sensors, lat, lon, radius_km=3.0, min_sensors=3):
    """回傳 (中位數, 感測器數)；感測器不足回傳 (None, 數量)"""
    vals = [s["pm25"] for s in sensors
            if abs(s["lat"] - lat) < 0.05 and abs(s["lon"] - lon) < 0.05
            and haversine_km(lat, lon, s["lat"], s["lon"]) <= radius_km]
    if len(vals) < min_sensors:
        return None, len(vals)
    return _median(vals), len(vals)
