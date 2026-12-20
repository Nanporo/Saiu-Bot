import discord
from discord.ext import commands, tasks
import json
from datetime import datetime, timezone, timedelta
from modules.database import get_all_settings
from modules.cache_manager import load_cache
import logging
import math
from modules.location_matcher import town_mapping_cache
from modules.discord_utils import safe_channel_send
from modules import wot_iot

logger = logging.getLogger(__name__)

def haversine_dist(lat1, lon1, lat2, lon2):
    R = 6371.0 # 地球半徑(公里)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

class AqiAlertCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        cache = load_cache()
        self.alert_status = cache.get("aqi_status", {})  # 紀錄伺服器某測站當日是否已發送過預警
        self.check_aqi_loop.start()

    def save_state(self):
        return {"aqi_status": self.alert_status}

    def get_api_key(self):
        try:
            with open('config.json', 'r', encoding='utf-8') as f:
                return json.load(f).get('MOENV_API_KEY', '')
        except Exception:
            return ''

    def cog_unload(self):
        self.check_aqi_loop.cancel()

    @tasks.loop(minutes=30.0)
    async def check_aqi_loop(self):
        api_key = self.get_api_key()
        if not api_key: return

        try:
            settings = get_all_settings()
        except Exception: return

        # 若沒有伺服器設定空品預警，則不呼叫 API
        has_aqi_alerts = any('aqi_alerts' in d and d['aqi_alerts'] for d in settings.values())
        if not has_aqi_alerts: return

        url = "https://data.moenv.gov.tw/api/v2/aqx_p_432"
        params = {"api_key": api_key}
        records = []
        try:
            async with self.bot.session.get(url, params=params) as response:
                if response.status == 200:
                    if getattr(self, 'last_aqi_status', None) not in (None, 200):
                        logger.info("✅ [空品預警] 資料來源已恢復正常")
                    self.last_aqi_status = 200
                    data = await response.json()
                    if isinstance(data, dict):
                        records = data.get('records', [])
                    else:
                        records = data
                else:
                    if getattr(self, 'last_aqi_status', None) != response.status:
                        logger.warning("⚠️ [空品預警] 資料來源回應異常：HTTP %s", response.status)
                        self.last_aqi_status = response.status
        except Exception as e:
            err_str = f"EXC_{type(e).__name__}"
            if getattr(self, 'last_aqi_status', None) != err_str:
                logger.warning("⚠️ [空品預警] 資料取得失敗：%r", e)
                self.last_aqi_status = err_str

        # 環境物聯網微型感測器 (PM2.5)，作為測站之外的補充來源；僅在有伺服器啟用時才抓取
        iot_sensors = []
        has_iot_alerts = any(d.get('aqi_alerts') and d.get('aqi_iot_enabled') for d in settings.values())
        if has_iot_alerts:
            try:
                iot = await wot_iot.get_iot_readings(self.bot.session)
                if iot:
                    iot_sensors = iot["sensors"]
            except Exception as e:
                logger.warning("⚠️ [空品預警] 微型感測器資料取得失敗：%r", e)

        if not records and not iot_sensors: return

        # 將 API 回傳資料轉換為字典 (sitename -> record)
        aqi_data = {r.get('sitename'): r for r in records if r.get('sitename')}

        # 當前時間戳記
        now_ts = datetime.now(timezone(timedelta(hours=8))).timestamp()

        # 清理超過 24 小時的狀態，避免記憶體不斷增加
        keys_to_delete = []
        for k, ts in self.alert_status.items():
            # 兼容舊的 True/False 狀態，如果值是 bool 則轉換為 0 以觸發重新發送並蓋過
            if isinstance(ts, bool):
                ts = 0
            if now_ts - ts > 24 * 3600:
                keys_to_delete.append(k)
        for k in keys_to_delete:
            del self.alert_status[k]

        sent_cnt = 0
        for guild_id, d in settings.items():
            global_silent = d.get('global_silent', False)
            iot_enabled = bool(d.get('aqi_iot_enabled', False))
            for loc_name, alert_info in d.get('aqi_alerts', {}).items():
                record = None
                nearest_msg = ""
                target_lat = target_lon = None

                if loc_name in aqi_data:
                    record = aqi_data[loc_name]
                    try:
                        target_lat, target_lon = float(record.get('latitude')), float(record.get('longitude'))
                    except (TypeError, ValueError):
                        pass
                else:
                    # 嘗試利用經緯度尋找最近測站
                    matches = town_mapping_cache.get(loc_name, [])
                    for m in matches:
                        if m[0] == loc_name and m[1] is not None and m[2] is not None:
                            target_lat, target_lon = m[1], m[2]
                            break

                    if target_lat and target_lon:
                        min_dist = float('inf')
                        for r in records:
                            try:
                                s_lat = float(r.get('latitude', 0))
                                s_lon = float(r.get('longitude', 0))
                                dist = haversine_dist(target_lat, target_lon, s_lat, s_lon)
                                if dist < min_dist:
                                    min_dist = dist
                                    record = r
                            except ValueError:
                                continue

                        if record:
                            ref_sitename = record.get('sitename', '未知')
                            nearest_msg = f" (鄰近測站：{ref_sitename})"

                # 測站 AQI
                aqi_val = None
                if record:
                    aqi_str = str(record.get('aqi', ''))
                    status_str = str(record.get('status', ''))
                    if aqi_str and aqi_str != "無資料" and status_str and status_str != "設備維護":
                        try:
                            aqi_val = int(aqi_str)
                        except ValueError:
                            aqi_val = None

                # 周邊 3 公里內微型感測器 PM2.5 中位數 (至少 3 個感測器)
                iot_pm25 = iot_count = None
                if iot_enabled and iot_sensors and target_lat and target_lon:
                    iot_pm25, iot_count = wot_iot.nearby_median(iot_sensors, target_lat, target_lon)

                # 0 = 無, 1 = 橘, 2 = 紅
                station_level = 0
                if aqi_val is not None:
                    station_level = 2 if aqi_val > 150 else 1 if aqi_val > 100 else 0
                iot_level = 0
                if iot_pm25 is not None:
                    iot_level = 2 if iot_pm25 > 54.4 else 1 if iot_pm25 > 35.4 else 0
                level = max(station_level, iot_level)
                if level == 0:
                    continue

                status_key_red = f"{guild_id}_{loc_name}_red"
                status_key_orange = f"{guild_id}_{loc_name}_orange"

                last_red = self.alert_status.get(status_key_red, 0)
                if isinstance(last_red, bool): last_red = 0

                last_orange = self.alert_status.get(status_key_orange, 0)
                if isinstance(last_orange, bool): last_orange = 0

                ch_id = alert_info.get('channel_id') if isinstance(alert_info, dict) else alert_info
                if not isinstance(ch_id, int): continue

                channel = self.bot.get_channel(ch_id)
                if not channel: continue

                guild_name = channel.guild.name if getattr(channel, "guild", None) else "未知伺服器"

                if level == 2:
                    # 紅色警戒：距離上次紅害大於 8 小時
                    if now_ts - last_red <= 8 * 3600:
                        continue
                    icon, color = "🔴", discord.Color.red()
                    content = "🔴 空氣品質不良預警 (對所有族群不健康)"
                    advice = "建議留在室內並減少體力消耗活動，必要外出應配戴口罩。"
                else:
                    # 橘色警戒：距離上次橘警或紅害大於 8 小時
                    if now_ts - last_orange <= 8 * 3600 or now_ts - last_red <= 8 * 3600:
                        continue
                    icon, color = "🟠", discord.Color.orange()
                    content = "🟠 空氣品質不良預警 (對敏感族群不健康)"
                    advice = "敏感族群建議減少戶外劇烈活動。"

                mention_role_id = d.get('aqi_mention_role_id')
                if mention_role_id:
                    content += f" <@&{mention_role_id}>"

                desc_lines = []
                if aqi_val is not None:
                    a_icon = "🔴" if aqi_val > 150 else "🟠" if aqi_val > 100 else "🟡" if aqi_val > 50 else "🟢"
                    desc_lines.append(f"**{loc_name}** 當前空氣品質指標 (AQI){nearest_msg}：`{a_icon} {aqi_val}`")
                if iot_pm25 is not None:
                    p_icon = wot_iot.pm25_level(iot_pm25)[1]
                    prefix = "周邊" if desc_lines else f"**{loc_name}** 周邊"
                    desc_lines.append(f"{prefix}微型感測器 PM2.5 中位數 ({iot_count} 個)：`{p_icon} {iot_pm25:.0f} μg/m³`")
                desc_lines.append(advice)
                embed = discord.Embed(title="", description="\n".join(desc_lines), color=color)
                if iot_level > station_level:
                    embed.set_footer(text="本次預警由環境物聯網微型感測器觸發，數值僅供參考")

                if hasattr(self.bot, 'is_abnormal_grace_period') and self.bot.is_abnormal_grace_period():
                    logger.info(f"⏭️ [系統] 異常啟動期間，略過發送通知至 {channel.name}")
                else:
                    await safe_channel_send(channel, context="空品預警", content=content, embed=embed, silent=global_silent)
                    sent_cnt += 1
                logger.debug(f"📢 [空品預警] 已發送{'紅害' if level == 2 else '橘警'}至 {guild_name} ({channel.name}) - {loc_name} (AQI: {aqi_val}, IoT PM2.5: {iot_pm25})")
                if level == 2:
                    self.alert_status[status_key_red] = now_ts
                self.alert_status[status_key_orange] = now_ts  # 發送紅害後，橘警時間也重置

        if sent_cnt > 0:
            logger.info(f"📢 [空品預警] 廣播完成 | 共發送 {sent_cnt} 個頻道")

    @check_aqi_loop.before_loop
    async def before_check_aqi(self):
        await self.bot.wait_until_ready()

async def setup(bot):
    await bot.add_cog(AqiAlertCog(bot))
