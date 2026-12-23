import http.server
import socketserver
import urllib.request
import urllib.parse
import urllib.error
import xml.etree.ElementTree as ET
import json
import time
import threading
import ssl
import os

# =========================================================
# 1. 서비스 키 및 기본 설정 (대전 514번 버스 전용)
#    인증키는 코드에 적지 않고 환경 변수(BUS_API_KEY)에서만 읽어옵니다.
# =========================================================
SERVICE_KEY = os.environ.get("BUS_API_KEY", "")

TARGET_ROUTE_NO = "514"
TARGET_STOP_NAME = "부사오거리"

ROUTE_INFO_URL = "https://apis.data.go.kr/6300000/busRouteInfo/getRouteInfo"
ROUTE_STOPS_URL = "https://apis.data.go.kr/6300000/busRouteInfo/getStaionByRoute"
BUS_POS_URL = "https://apis.data.go.kr/6300000/busposinfo/getBusPosByRtid"
ARR_INFO_URL = "https://apis.data.go.kr/6300000/arrive/getArrInfoByStopid"
TAGO_ROUTE_URL = "https://apis.data.go.kr/1613000/BusRouteInfoInqireService/getRouteNoList"

CANDIDATE_514_IDS = ["30300054", "30300053", "30300055", "30300052"]

CACHE_TTL = 10
cache_lock = threading.Lock()

state_cache = {
    "route_id": "",
    "route_no": TARGET_ROUTE_NO,
    "start_stop": "",
    "end_stop": "",
    "buses": [],
    "official_arrivals": [],
    "stops_up": [],
    "stops_down": [],
    "last_fetched": 0,
    "fetched_time_str": "--:--:--",
    "status_code": "INIT",
    "status_msg": f"대전시 서버에서 {TARGET_ROUTE_NO}번 공식 노선 ID 검증 중..."
}

def normalize_service_key(raw_key):
    stripped = "".join(raw_key.split())
    decoded_once = urllib.parse.unquote(stripped)
    return urllib.parse.quote(decoded_once, safe="")

def find_all_items(root):
    for tag in [".//itemList", ".//item", ".//row"]:
        found = root.findall(tag)
        if found:
            return found
    return []

def call_api(url):
    ssl_ctx = ssl._create_unverified_context()
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/xml, text/xml, */*"
            }
        )
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as res:
            return res.read().decode("utf-8", errors="replace"), None
    except urllib.error.HTTPError as he:
        return he.read().decode("utf-8", errors="replace"), f"HTTP {he.code}"
    except Exception as e:
        return None, str(e)

def check_api_error(xml_txt):
    if not xml_txt:
        return "대전시 API 서버 응답 없음"
    if "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in xml_txt:
        return "인증키 미등록 오류: 공공데이터포털에서 [대전광역시_버스노선정보조회], [버스위치정보조회], [정류소도착정보조회] 활용신청 여부를 확인해 주세요."
    if "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR" in xml_txt:
        return "일일 API 호출 한도 초과"
    try:
        root = ET.fromstring(xml_txt)
        err_msg = root.findtext(".//returnAuthMsg") or root.findtext(".//resultMsg") or ""
        err_code = root.findtext(".//returnReasonCode") or root.findtext(".//resultCode") or ""
        if err_code and err_code not in ("00", "0", "INFO-000"):
            return f"대전시 API 오류 [{err_code}]: {err_msg}"
    except Exception:
        snippet = xml_txt.strip().replace("\n", " ")[:120]
        return f"XML 형식 아님: {snippet}"
    return None

def verify_route_id_is_514(f_key, rid):
    url = f"{ROUTE_INFO_URL}?serviceKey={f_key}&busRouteId={rid}"
    xml_txt, _ = call_api(url)
    if xml_txt and not check_api_error(xml_txt):
        try:
            root = ET.fromstring(xml_txt)
            for item in find_all_items(root):
                tmap = {c.tag.upper(): (c.text or "").strip() for c in item if (c.text or "").strip() != ""}
                rno = tmap.get("ROUTE_NO", tmap.get("ROUTE_CD", ""))
                if rno == TARGET_ROUTE_NO:
                    return True, tmap.get("START_NODE_NAME", ""), tmap.get("END_NODE_NAME", "")
        except Exception:
            pass
    return False, "", ""

def find_exact_route_id(f_key):
    global state_cache
    if state_cache["route_id"]:
        return state_cache["route_id"]

    last_api_err = ""

    for cid in CANDIDATE_514_IDS:
        ok, s_node, e_node = verify_route_id_is_514(f_key, cid)
        if ok:
            state_cache["route_id"] = cid
            state_cache["route_no"] = TARGET_ROUTE_NO
            state_cache["start_stop"] = s_node
            state_cache["end_stop"] = e_node
            print(f"[공식 노선 검증 성공] 514번 ID: {cid}", flush=True)
            return cid

    tago_url = f"{TAGO_ROUTE_URL}?serviceKey={f_key}&cityCode=25&routeNo={TARGET_ROUTE_NO}&_type=xml"
    xml_txt, _ = call_api(tago_url)
    if xml_txt and not check_api_error(xml_txt):
        try:
            root = ET.fromstring(xml_txt)
            for item in find_all_items(root):
                tmap = {c.tag.upper(): (c.text or "").strip() for c in item if (c.text or "").strip() != ""}
                rno = tmap.get("ROUTENO", "")
                raw_rid = tmap.get("ROUTEID", "")
                clean_rid = raw_rid.replace("DJB", "")
                if rno == TARGET_ROUTE_NO and clean_rid:
                    ok, s_node, e_node = verify_route_id_is_514(f_key, clean_rid)
                    if ok:
                        state_cache["route_id"] = clean_rid
                        state_cache["route_no"] = TARGET_ROUTE_NO
                        state_cache["start_stop"] = s_node or tmap.get("STARTNODENM", "")
                        state_cache["end_stop"] = e_node or tmap.get("ENDNODENM", "")
                        print(f"[TAGO 교차검증 성공] 514번 ID: {clean_rid}", flush=True)
                        return clean_rid
        except Exception:
            pass

    for num in range(1, 160):
        cid = f"3030{num:04d}"
        if cid in CANDIDATE_514_IDS:
            continue
        url = f"{ROUTE_INFO_URL}?serviceKey={f_key}&busRouteId={cid}"
        xml_txt, err = call_api(url)
        if not xml_txt:
            last_api_err = f"연결 실패 ({err})"
            break
        api_err = check_api_error(xml_txt)
        if api_err:
            last_api_err = api_err
            break
        try:
            root = ET.fromstring(xml_txt)
            for item in find_all_items(root):
                tmap = {c.tag.upper(): (c.text or "").strip() for c in item if (c.text or "").strip() != ""}
                if tmap.get("ROUTE_NO") == TARGET_ROUTE_NO:
                    state_cache["route_id"] = cid
                    state_cache["route_no"] = TARGET_ROUTE_NO
                    state_cache["start_stop"] = tmap.get("START_NODE_NAME", "")
                    state_cache["end_stop"] = tmap.get("END_NODE_NAME", "")
                    print(f"[전수검증 성공] 514번 ID: {cid}", flush=True)
                    return cid
        except Exception:
            pass

    state_cache["status_code"] = "NOT_FOUND"
    state_cache["status_msg"] = last_api_err if last_api_err else "대전시 API에서 '514'번 공식 ID를 확인하지 못했습니다."
    print(f"[노선 검증 실패] {state_cache['status_msg']}", flush=True)
    return None

def load_official_route_stops(f_key, rid, force=False):
    global state_cache
    if not force and len(state_cache["stops_up"]) > 0:
        return True

    url = f"{ROUTE_STOPS_URL}?serviceKey={f_key}&busRouteId={rid}"
    xml_txt, err = call_api(url)
    if not xml_txt:
        state_cache["status_code"] = "NET_ERR"
        state_cache["status_msg"] = f"노선 정류장 수신 실패 ({err})"
        return False

    api_err = check_api_error(xml_txt)
    if api_err:
        state_cache["status_code"] = "API_ERR"
        state_cache["status_msg"] = api_err
        return False

    try:
        root = ET.fromstring(xml_txt)
        items = find_all_items(root)
        if not items:
            state_cache["status_code"] = "API_ERR"
            state_cache["status_msg"] = f"ID({rid})의 정류장 목록이 비어 있습니다."
            return False

        all_stops = []
        for idx, item in enumerate(items, start=1):
            tmap = {c.tag.upper(): (c.text or "").strip() for c in item if (c.text or "").strip() != ""}
            name = tmap.get("BUSSTOP_NM", tmap.get("STATION_NM", ""))
            ud = tmap.get("UD_TYPE", tmap.get("DIR", ""))
            node_id = tmap.get("BUS_NODE_ID", tmap.get("STATION_ID", ""))
            ars_id = tmap.get("BUS_STOP_ID", tmap.get("ARS_ID", ""))
            seq_str = tmap.get("BUSSTOP_SEQ", tmap.get("SEQ", str(idx)))
            raw_seq = int(seq_str) if seq_str.isdigit() else idx

            try:
                lat = float(tmap.get("GPS_LATI", "0"))
                lng = float(tmap.get("GPS_LONG", "0"))
            except ValueError:
                lat, lng = 0.0, 0.0

            if name:
                all_stops.append({
                    "raw_seq": raw_seq,
                    "node_id": node_id,
                    "ars_id": ars_id,
                    "name": name,
                    "lat": lat,
                    "lng": lng,
                    "ud": ud
                })

        all_stops.sort(key=lambda x: x["raw_seq"])

        ud0 = [s for s in all_stops if s["ud"] == "0"]
        ud1 = [s for s in all_stops if s["ud"] == "1"]

        if len(ud0) > 5 and len(ud1) > 5:
            up_list = ud0
            down_list = ud1
        else:
            mid = len(all_stops) // 2
            up_list = all_stops[:mid + 1]
            down_list = all_stops[mid:]

        for i, st in enumerate(up_list, start=1):
            st["seq"] = i
        for i, st in enumerate(down_list, start=1):
            st["seq"] = i

        state_cache["stops_up"] = up_list
        state_cache["stops_down"] = down_list
        return True
    except Exception as e:
        state_cache["status_code"] = "PARSE_ERR"
        state_cache["status_msg"] = f"정류장 XML 파싱 오류: {e}"
        return False

def fetch_official_arrivals(f_key, rid, stops_up, stops_down):
    arrivals = []
    node_ids = []
    for st in (stops_up + stops_down):
        if TARGET_STOP_NAME in st["name"] and st["node_id"] and st["node_id"] not in node_ids:
            node_ids.append(st["node_id"])

    for nid in node_ids:
        url = f"{ARR_INFO_URL}?serviceKey={f_key}&busStopId={nid}"
        xml_txt, _ = call_api(url)
        if not xml_txt:
            continue
        try:
            root = ET.fromstring(xml_txt)
            for item in find_all_items(root):
                tmap = {c.tag.upper(): (c.text or "").strip() for c in item}
                if tmap.get("ROUTE_NO") == TARGET_ROUTE_NO or tmap.get("BUS_ROUTE_ID") == rid:
                    extime = tmap.get("EXTIME_MIN", "")
                    status_pos = tmap.get("STATUS_POS", "")
                    plate = tmap.get("PLATE_NO", "").replace(" ", "")
                    arrivals.append({
                        "node_id": nid,
                        "extime_min": int(extime) if extime.isdigit() else -1,
                        "status_pos": int(status_pos) if status_pos.isdigit() else -1,
                        "plate": plate
                    })
        except Exception:
            pass
    arrivals.sort(key=lambda x: x["extime_min"] if x["extime_min"] >= 0 else 999)
    return arrivals

def match_bus_to_official_stop(tmap, stops_up, stops_down):
    dir_val = tmap.get("DIR", tmap.get("UD_TYPE", "0"))
    node_id = tmap.get("BUS_NODE_ID", tmap.get("STATION_ID", ""))
    seq_str = tmap.get("BUSSTOP_SEQ", tmap.get("STOP_SEQ", ""))
    raw_seq = int(seq_str) if seq_str.isdigit() else -1

    try:
        lat = float(tmap.get("GPS_LATI", "0"))
        lng = float(tmap.get("GPS_LONG", "0"))
    except ValueError:
        lat, lng = 0.0, 0.0

    if node_id:
        for st in stops_up:
            if st["node_id"] == node_id:
                return "0", st
        for st in stops_down:
            if st["node_id"] == node_id:
                return "1", st

    if raw_seq > 0:
        for st in stops_up:
            if st["raw_seq"] == raw_seq:
                return "0", st
        for st in stops_down:
            if st["raw_seq"] == raw_seq:
                return "1", st

    target_stops = stops_up if dir_val == "0" else stops_down
    if target_stops and 35.0 < lat < 38.0 and 126.0 < lng < 129.0:
        best_st = min(
            target_stops,
            key=lambda s: (lat - s["lat"]) ** 2 + (lng - s["lng"]) ** 2
        )
        return dir_val, best_st

    return dir_val, None

def fetch_bus_positions(force_refresh=False):
    global state_cache

    with cache_lock:
        now = time.time()
        if not force_refresh and now - state_cache["last_fetched"] < CACHE_TTL and state_cache["last_fetched"] != 0:
            return dict(state_cache)

        clean_key = "".join(SERVICE_KEY.split())
        if not clean_key:
            state_cache["status_code"] = "KEY_NEEDED"
            state_cache["status_msg"] = "환경 변수(BUS_API_KEY)가 설정되지 않았습니다."
            return dict(state_cache)

        f_key = normalize_service_key(SERVICE_KEY)
        rid = find_exact_route_id(f_key)
        if not rid:
            return dict(state_cache)

        ok = load_official_route_stops(f_key, rid, force=(len(state_cache["stops_up"]) == 0))
        if not ok:
            return dict(state_cache)

        url = f"{BUS_POS_URL}?serviceKey={f_key}&busRouteId={rid}"
        xml_txt, err = call_api(url)
        if not xml_txt:
            state_cache["status_code"] = "NET_ERR"
            state_cache["status_msg"] = f"버스 위치 수신 지연 ({err})"
            return dict(state_cache)

        api_err = check_api_error(xml_txt)
        if api_err:
            state_cache["status_code"] = "API_ERR"
            state_cache["status_msg"] = api_err
            return dict(state_cache)

        stops_up = state_cache["stops_up"]
        stops_down = state_cache["stops_down"]
        active_buses = []

        try:
            root = ET.fromstring(xml_txt)
            items = find_all_items(root)
            for idx, item in enumerate(items, start=1):
                tmap = {c.tag.upper(): (c.text or "").strip() for c in item if (c.text or "").strip() != ""}
                plate = tmap.get("PLATE_NO", f"차량-{idx}").replace(" ", "")
                inferred_dir, matched_st = match_bus_to_official_stop(tmap, stops_up, stops_down)

                active_buses.append({
                    "plate": plate,
                    "dir": inferred_dir,
                    "seq": matched_st["seq"] if matched_st else 0,
                    "stop_name": matched_st["name"] if matched_st else "",
                    "node_id": matched_st["node_id"] if matched_st else ""
                })
        except ET.ParseError:
            state_cache["status_code"] = "NET_ERR"
            state_cache["status_msg"] = "버스 위치 XML 파싱 오류"
            return dict(state_cache)

        official_arrivals = fetch_official_arrivals(f_key, rid, stops_up, stops_down)

        state_cache["buses"] = active_buses
        state_cache["official_arrivals"] = official_arrivals
        state_cache["status_code"] = "OK"
        state_cache["status_msg"] = f"노선 {TARGET_ROUTE_NO}번 공식 ID({rid}) 검증됨"
        state_cache["last_fetched"] = now
        state_cache["fetched_time_str"] = time.strftime("%H:%M:%S")
        return dict(state_cache)

class BusServerHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/bus-full":
                q = urllib.parse.parse_qs(parsed.query)
                force = q.get("force", ["0"])[0] == "1"
                data = fetch_bus_positions(force_refresh=force)
                payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            else:
                payload = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        return

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>대전 514번 실시간 도착 시간 & 정류장 안내</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background-color: #eef1f5;
            color: #111111;
            display: flex;
            flex-direction: column;
            height: 100vh;
            padding: 10px;
            gap: 8px;
        }
        body.urgent-mode { background-color: #ffeaea; }
        header {
            background: #ffffff;
            border-radius: 14px;
            padding: 10px 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.05);
            display: flex;
            align-items: center;
            justify-content: space-between;
            border-left: 6px solid #0056b3;
            flex-shrink: 0;
            gap: 6px;
        }
        .header-left { display: flex; align-items: center; gap: 8px; min-width: 0; }
        .route-badge {
            background-color: #0056b3;
            color: #ffffff;
            font-size: 1.3rem;
            font-weight: 900;
            padding: 5px 10px;
            border-radius: 10px;
            flex-shrink: 0;
        }
        .station-info { font-size: 1.02rem; font-weight: 900; color: #111111; }
        .direction { font-size: 0.76rem; color: #0056b3; font-weight: 700; margin-top: 1px; }
        .btn-group { display: flex; gap: 4px; flex-shrink: 0; }
        .action-btn {
            background-color: #f1f3f5;
            color: #0056b3;
            border: 1.5px solid #cbd5e1;
            border-radius: 9px;
            padding: 6px 8px;
            font-size: 0.74rem;
            font-weight: 800;
            cursor: pointer;
        }
        .action-btn.primary {
            background-color: #0056b3;
            color: #ffffff;
            border-color: #0056b3;
        }
        .my-location-card {
            background: #ffffff;
            border-radius: 14px;
            padding: 9px 14px;
            box-shadow: 0 2px 6px rgba(0,0,0,0.04);
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 8px;
            border: 1px solid #dbeafe;
            flex-shrink: 0;
        }
        .loc-title { font-size: 0.83rem; font-weight: 900; color: #0056b3; }
        .loc-meta { font-size: 0.73rem; color: #475569; font-weight: 700; margin-top: 2px; }
        .map-link-btn {
            background-color: #e0f2fe;
            color: #0369a1;
            border: 1px solid #bae6fd;
            border-radius: 8px;
            padding: 6px 10px;
            font-size: 0.74rem;
            font-weight: 800;
            cursor: pointer;
            flex-shrink: 0;
        }
        main {
            background: #ffffff;
            border-radius: 16px;
            padding: 14px 14px;
            display: flex;
            flex-direction: column;
            align-items: center;
            box-shadow: 0 2px 8px rgba(0,0,0,0.05);
            flex-shrink: 0;
        }
        .time-label { font-size: 0.82rem; font-weight: 700; color: #666666; }
        .time-display {
            font-size: 2.35rem;
            font-weight: 900;
            color: #d90429;
            letter-spacing: -1px;
            line-height: 1.15;
            margin: 4px 0 3px 0;
            text-align: center;
            word-break: keep-all;
        }
        .time-display.nearest-mode { color: #0056b3; font-size: 1.75rem; }
        .time-display.standby { color: #1e293b; font-size: 1.45rem; }
        .stop-name-sub {
            font-size: 0.86rem;
            color: #1e293b;
            font-weight: 800;
            background-color: #f8fafc;
            border: 1px solid #e2e8f0;
            padding: 4px 12px;
            border-radius: 10px;
            margin-top: 3px;
            text-align: center;
            word-break: keep-all;
        }
        .stop-name-sub strong { color: #0056b3; }
        .status-badge {
            font-size: 0.73rem;
            font-weight: 800;
            padding: 5px 12px;
            border-radius: 12px;
            background-color: #f1f3f5;
            color: #495057;
            margin-top: 7px;
            text-align: center;
            line-height: 1.35;
            word-break: keep-all;
        }
        .status-badge.urgent { background-color: #d90429; color: #ffffff; }
        .status-badge.info { background-color: #e0f2fe; color: #0369a1; }
        .status-badge.warning { background-color: #fff3cd; color: #856404; }
        .route-map-section {
            background-color: #ffffff;
            border-radius: 16px;
            padding: 12px 14px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.05);
            flex-grow: 1;
            display: flex;
            flex-direction: column;
            min-height: 0;
        }
        .map-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding-bottom: 8px;
            margin-bottom: 6px;
            border-bottom: 1px solid #e9ecef;
            flex-shrink: 0;
        }
        .map-title { font-size: 0.82rem; font-weight: 900; color: #0056b3; }
        .legend-box { display: flex; gap: 6px; font-size: 0.71rem; font-weight: 800; }
        .leg-coming { color: #d90429; }
        .leg-passed { color: #6c757d; }
        .route-scroll {
            overflow-y: auto;
            flex-grow: 1;
            scroll-behavior: smooth;
        }
        .route-list { position: relative; display: flex; flex-direction: column; }
        .route-list::before {
            content: '';
            position: absolute;
            top: 16px;
            bottom: 16px;
            left: 17px;
            width: 4px;
            background-color: #0056b3;
            border-radius: 2px;
            z-index: 1;
        }
        .route-node {
            position: relative;
            z-index: 2;
            display: flex;
            align-items: center;
            padding: 8px 8px;
            border-bottom: 1px dashed #e9ecef;
            gap: 10px;
        }
        .route-node:last-child { border-bottom: none; }
        .node-circle {
            width: 22px;
            height: 22px;
            border-radius: 50%;
            background-color: #ffffff;
            border: 4px solid #0056b3;
            flex-shrink: 0;
        }
        .route-node.passed-zone .node-circle { border-color: #adb5bd; }
        .route-node.passed-zone .node-name { color: #6c757d; }
        .node-info { flex-grow: 1; min-width: 0; }
        .node-name { font-size: 0.92rem; font-weight: 800; color: #212529; }
        .node-sub { font-size: 0.7rem; font-weight: 600; color: #868e96; margin-top: 2px; }
        .route-node.my-station {
            background-color: #eef6ff;
            border-radius: 10px;
            border: 2px solid #0056b3;
            margin: 4px 0;
        }
        .route-node.my-station .node-circle { border-color: #0056b3; background-color: #0056b3; }
        .route-node.my-station .node-name { color: #0056b3; font-size: 1.0rem; font-weight: 900; }
        .route-node.bus-coming { background-color: #fff2f2; border-radius: 10px; }
        .route-node.bus-coming .node-circle { border-color: #d90429; background-color: #d90429; }
        .route-node.bus-coming .node-name { color: #d90429; }
        .route-node.bus-passed { background-color: #f8f9fa; border-radius: 10px; border: 1px solid #ced4da; }
        .route-node.bus-passed .node-circle { border-color: #495057; background-color: #495057; }
        .tags-col { display: flex; flex-direction: column; align-items: flex-end; gap: 3px; flex-shrink: 0; }
        .tag-coming {
            font-size: 0.72rem;
            font-weight: 900;
            color: #ffffff;
            background-color: #d90429;
            padding: 3px 8px;
            border-radius: 6px;
        }
        .tag-passed {
            font-size: 0.72rem;
            font-weight: 800;
            color: #ffffff;
            background-color: #495057;
            padding: 3px 8px;
            border-radius: 6px;
        }
        .tag-my {
            font-size: 0.69rem;
            font-weight: 800;
            color: #ffffff;
            background-color: #0056b3;
            padding: 2px 8px;
            border-radius: 6px;
        }
        footer {
            display: flex;
            justify-content: space-between;
            font-size: 0.71rem;
            color: #666666;
            font-weight: 700;
            padding: 0 4px;
            flex-shrink: 0;
        }
    </style>
</head>
<body>
    <header>
        <div class="header-left">
            <div class="route-badge">514번</div>
            <div>
                <div class="station-info">부사오거리 기준</div>
                <div id="dir-subtitle" class="direction">대전시 공식 514번 확인 중...</div>
            </div>
        </div>
        <div class="btn-group">
            <button class="action-btn primary" onclick="toggleDirection()">방면전환</button>
            <button class="action-btn" onclick="focusMyStop()">내정류장</button>
            <button id="refresh-btn" class="action-btn" onclick="manualRefresh()">↻</button>
        </div>
    </header>

    <section class="my-location-card">
        <div>
            <div class="loc-title">📍 기준 정류장: 부사오거리</div>
            <div id="loc-path-hint" class="loc-meta">이전 정류장 ➔ 부사오거리 ➔ 다음 정류장</div>
        </div>
        <button class="map-link-btn" onclick="openExternalMap()">지도</button>
    </section>

    <main>
        <div id="time-label" class="time-label">부사오거리 도착 예정 시간</div>
        <div id="time-display" class="time-display">계산 중...</div>
        <div id="stop-name-sub" class="stop-name-sub">현재 위치 정류장 확인 중...</div>
        <div id="status-badge" class="status-badge">대전시 서버에서 514번 공식 노선 ID 검증 중</div>
    </main>

    <section class="route-map-section">
        <div class="map-header">
            <span id="map-title" class="map-title">514번 공식 전체 정류장</span>
            <div class="legend-box">
                <span class="leg-coming">● 오고 있음</span>
                <span class="leg-passed">● 이미 지남</span>
            </div>
        </div>
        <div class="route-scroll">
            <div id="route-list" class="route-list"></div>
        </div>
    </section>

    <footer>
        <span id="last-sync">수신: --:--:--</span>
        <span id="bus-summary">514번 확인 중...</span>
    </footer>

    <script>
        let currentDir = 'UP';
        let latestData = null;
        let firstScrollDone = false;
        let isFetching = false;

        function openExternalMap() {
            const q = encodeURIComponent("대전 514번 버스 부사오거리");
            window.open(`https://map.naver.com/v5/search/${q}`, '_blank');
        }

        function toggleDirection() {
            currentDir = (currentDir === 'UP') ? 'DOWN' : 'UP';
            if (latestData) {
                renderScreen(latestData);
                setTimeout(focusMyStop, 100);
            }
        }

        function focusMyStop() {
            const myNode = document.querySelector('.route-node.my-station');
            if (myNode) {
                myNode.scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
        }

        function manualRefresh() {
            const btn = document.getElementById('refresh-btn');
            btn.disabled = true;
            btn.innerText = "...";
            isFetching = false;
            updateAll(true).finally(() => {
                setTimeout(() => {
                    btn.disabled = false;
                    btn.innerText = "↻";
                }, 400);
            });
        }

        async function fetchWithTimeout(url, timeoutMs = 8000) {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), timeoutMs);
            try {
                const res = await fetch(url, {
                    signal: controller.signal,
                    cache: 'no-store'
                });
                clearTimeout(timer);
                return res;
            } catch (err) {
                clearTimeout(timer);
                throw err;
            }
        }

        async function updateAll(force = false, retryCount = 0) {
            if (isFetching && !force) return;
            isFetching = true;

            try {
                const url = `/api/bus-full?force=${force ? '1' : '0'}&_t=${Date.now()}`;
                const res = await fetchWithTimeout(url, 8000);
                const data = await res.json();
                latestData = data;
                renderScreen(data);

                if (!firstScrollDone && data.status_code === "OK") {
                    firstScrollDone = true;
                    setTimeout(focusMyStop, 200);
                }
            } catch (e) {
                if (retryCount < 3) {
                    isFetching = false;
                    setTimeout(() => updateAll(true, retryCount + 1), 800);
                    return;
                }
                document.getElementById('status-badge').innerText = "서버 재연결 대기 중 (10초마다 자동 조회)";
            } finally {
                isFetching = false;
            }
        }

        document.addEventListener("visibilitychange", () => {
            if (document.visibilityState === "visible") {
                isFetching = false;
                updateAll(true, 0);
            }
        });
        window.addEventListener("pageshow", () => {
            isFetching = false;
            updateAll(true, 0);
        });
        window.addEventListener("focus", () => {
            isFetching = false;
            updateAll(false, 0);
        });

        function renderScreen(data) {
            const labelElem = document.getElementById('time-label');
            const timeElem = document.getElementById('time-display');
            const subStopElem = document.getElementById('stop-name-sub');
            const badgeElem = document.getElementById('status-badge');

            timeElem.className = 'time-display';
            badgeElem.className = 'status-badge';
            document.body.classList.remove('urgent-mode');

            if (data.status_code !== "OK") {
                timeElem.innerText = "노선 검증 대기";
                timeElem.classList.add('standby');
                subStopElem.innerHTML = "현재 정류장 정보 대기 중";
                badgeElem.classList.add('warning');
                badgeElem.innerText = data.status_msg;
                document.getElementById('route-list').innerHTML = '';
                return;
            }

            const stops = (currentDir === 'UP') ? (data.stops_up || []) : (data.stops_down || []);
            const targetDirCode = (currentDir === 'UP') ? '0' : '1';

            const firstStopName = stops.length > 0 ? stops[0].name : "기점";
            const lastStopName = stops.length > 0 ? stops[stops.length - 1].name : "종점";

            document.getElementById('dir-subtitle').innerText = `${lastStopName} 방면 (${stops.length}정류장)`;
            document.getElementById('map-title').innerText = `${firstStopName} ➔ ${lastStopName}`;

            const myStopObj = stops.find(s => s.name.includes("부사오거리"));
            const mySeq = myStopObj ? myStopObj.seq : Math.ceil(stops.length / 2);

            const prevStopName = (mySeq > 1 && stops[mySeq - 2]) ? stops[mySeq - 2].name : "이전 정류장";
            const nextStopName = (mySeq < stops.length && stops[mySeq]) ? stops[mySeq].name : "다음 정류장";
            document.getElementById('loc-path-hint').innerText = `이전: ${prevStopName} ➔ 현재: ${myStopObj ? myStopObj.name : '부사오거리'} ➔ 다음: ${nextStopName}`;

            const buses = data.buses || [];
            const dirBuses = buses
                .filter(b => b.dir === targetDirCode && b.seq >= 1 && b.seq <= stops.length)
                .map(b => ({
                    ...b,
                    diff: mySeq - b.seq
                }));

            const comingBuses = dirBuses.filter(b => b.diff >= 0);

            const officialArrivals = data.official_arrivals || [];
            const myNodeId = myStopObj ? myStopObj.node_id : "";
            const matchedArr = officialArrivals.filter(a => (!myNodeId || a.node_id === myNodeId) && a.extime_min >= 0);

            if (comingBuses.length > 0) {
                const nearest = comingBuses.reduce((a, b) => (a.diff < b.diff ? a : b));

                let remainMin = null;
                let isOfficialMin = false;

                const plateMatchedArr = matchedArr.find(a => a.plate && nearest.plate && a.plate.includes(nearest.plate.slice(-4)));
                if (plateMatchedArr) {
                    remainMin = plateMatchedArr.extime_min;
                    isOfficialMin = true;
                } else if (matchedArr.length > 0) {
                    remainMin = matchedArr[0].extime_min;
                    isOfficialMin = true;
                } else {
                    remainMin = Math.max(1, Math.round(nearest.diff * 1.8));
                    isOfficialMin = false;
                }

                if (nearest.diff === 0 || remainMin <= 1) {
                    labelElem.innerText = "부사오거리 진입 임박 · 남은 시간";
                    timeElem.innerText = "곧 도착 (약 1분 이내)";
                    badgeElem.innerText = `${data.status_msg} · 탑승 준비`;
                    badgeElem.classList.add('urgent');
                    document.body.classList.add('urgent-mode');
                } else if (nearest.diff === 1 || remainMin <= 2) {
                    labelElem.innerText = "바로 앞 정류장 출발 · 남은 시간";
                    timeElem.innerText = `약 ${remainMin}분 후 도착`;
                    badgeElem.innerText = `${data.status_msg} · 곧 도착 임박`;
                    badgeElem.classList.add('urgent');
                    document.body.classList.add('urgent-mode');
                } else {
                    labelElem.innerText = isOfficialMin ? "대전시 공식 남은 도착 시간" : "부사오거리 예상 남은 시간";
                    timeElem.innerText = `약 ${remainMin}분 후 도착`;
                    badgeElem.innerText = data.status_msg;
                }

                if (nearest.diff === 0) {
                    subStopElem.innerHTML = `📍 현재 위치: <strong>${nearest.stop_name}</strong> (정류장 진입 · ${nearest.plate})`;
                } else {
                    subStopElem.innerHTML = `📍 현재 위치: <strong>${nearest.stop_name}</strong> (${nearest.diff}정류장 전 · ${nearest.plate})`;
                }

            } else if (dirBuses.length > 0) {
                const nearestPassed = dirBuses.reduce((a, b) => (Math.abs(a.diff) < Math.abs(b.diff) ? a : b));
                labelElem.innerText = "접근 중인 버스 없음 (다음 차량 대기)";
                timeElem.innerText = "도착 예정 정보 없음";
                timeElem.classList.add('nearest-mode');
                subStopElem.innerHTML = `📍 최근 통과 위치: <strong>${nearestPassed.stop_name}</strong> (${Math.abs(nearestPassed.diff)}정류장 지남 · ${nearestPassed.plate})`;
                badgeElem.classList.add('info');
                badgeElem.innerText = data.status_msg;
            } else if (buses.length > 0) {
                labelElem.innerText = "현재 선택 방면 운행 차량 없음";
                timeElem.innerText = `반대방면 ${buses.length}대 운행 중`;
                timeElem.classList.add('nearest-mode');
                subStopElem.innerHTML = `상단 <strong>[방면전환]</strong>을 눌러 반대 방면 남은 시간을 확인하세요`;
                badgeElem.classList.add('info');
                badgeElem.innerText = data.status_msg;
            } else {
                labelElem.innerText = "현재 운행 중인 514번 없음";
                timeElem.innerText = "운행 종료 (첫차 대기)";
                timeElem.classList.add('standby');
                subStopElem.innerHTML = `📍 기준 정류장: <strong>부사오거리</strong>`;
                badgeElem.classList.add('info');
                badgeElem.innerText = data.status_msg;
            }

            document.getElementById('last-sync').innerText = `수신: ${data.fetched_time_str || '--:--:--'}`;
            document.getElementById('bus-summary').innerText = `${data.route_no}번(${data.route_id}) · 운행 ${buses.length}대`;

            renderCycleList(stops, dirBuses, mySeq);
        }

        function renderCycleList(stops, dirBuses, mySeq) {
            const listElem = document.getElementById('route-list');
            let html = '';

            stops.forEach(stop => {
                const isMyStop = (stop.seq === mySeq) || stop.name.includes("부사오거리");
                const isPassedZone = (stop.seq > mySeq);
                const busesHere = dirBuses.filter(b => b.seq === stop.seq);

                const classes = ['route-node'];
                if (isPassedZone) classes.push('passed-zone');
                if (isMyStop) classes.push('my-station');
                if (busesHere.length > 0) {
                    classes.push(isPassedZone ? 'bus-passed' : 'bus-coming');
                }

                const diff = mySeq - stop.seq;
                let subLabel = `${stop.seq}. `;
                if (diff > 0) subLabel += `${diff}정류장 전 (오고 있는 구간)`;
                else if (diff === 0) subLabel += `기준 정류장 (ID ${stop.node_id || '확인됨'})`;
                else subLabel += `${Math.abs(diff)}정류장 지남 (이미 통과한 구간)`;

                let tags = '';
                busesHere.forEach(b => {
                    if (isPassedZone) {
                        tags += `<span class="tag-passed">지남 · ${b.plate}</span>`;
                    } else if (isMyStop) {
                        tags += `<span class="tag-coming">곧 도착 · ${b.plate}</span>`;
                    } else {
                        tags += `<span class="tag-coming">🚌 ${diff}정류장 전 · ${b.plate}</span>`;
                    }
                });
                if (isMyStop) {
                    tags += `<span class="tag-my">내 정류장</span>`;
                }

                html += `
                    <div class="${classes.join(' ')}">
                        <div class="node-circle"></div>
                        <div class="node-info">
                            <div class="node-name">${stop.name}</div>
                            <div class="node-sub">${subLabel}</div>
                        </div>
                        <div class="tags-col">${tags}</div>
                    </div>
                `;
            });

            listElem.innerHTML = html;
        }

        updateAll(false);
        setInterval(() => updateAll(false), 10000);
    </script>
</body>
</html>
"""

class ReusableThreadingTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

if __name__ == "__main__":
    PORT = int(os.environ.get("PORT", 10000))
    print(f"대전 514번 버스 서버 실행 중 (PORT={PORT})", flush=True)
    with ReusableThreadingTCPServer(("0.0.0.0", PORT), BusServerHandler) as httpd:
        httpd.serve_forever()
