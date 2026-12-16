# -*- coding: utf-8 -*-
"""
KLinePro Web — 零依赖本地服务（三市场版）

市场：
  crypto  币安（BTC/ETH…，直连，毫秒级实时）
  us      美股（yfinance，需代理）
  cn      A股（akshare，东财日线 + 新浪分钟线，直连）

设计要点：
  1. 统一输出 [ms, open, high, low, close, volume]
  2. 带 TTL 缓存 —— 东财接口有严格限流，自动刷新不能直打
  3. 美股调用期间临时设置代理环境变量，用锁保证不与其他请求交错

启动：python server.py [端口]
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
BINANCE = "https://data-api.binance.vision/api/v3/klines"

# 全局连接池：币安是跨境链路，每次重新握手要 3 个 RTT（实测 2.5s vs 0.3s）
_http = requests.Session()
_http.headers.update({"User-Agent": "KLinePro/0.3"})
_adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=1)
_http.mount("https://", _adapter)
_http.mount("http://", _adapter)

# 加密货币专用会话：走 Clash 代理。
# 实测（1000 根 1h）：直连平均 650~900ms 且抖动大，走代理稳定 350~380ms。
# 中国大陆直连币安会被限速，代理反而更快。
_http_proxy = requests.Session()
_http_proxy.headers.update({"User-Agent": "KLinePro/0.3"})
_http_proxy.mount("https://", _adapter)
_http_proxy.mount("http://", _adapter)
_proxy_url = os.environ.get("KLPRO_PROXY", "")   # 需要代理请自己设置，例如 http://127.0.0.1:7897
_http_proxy.proxies = {"http": _proxy_url, "https": _proxy_url} if _proxy_url else {}

# 一次至少取这么多根，之后按 limit 切片 → 改根数不用重新请求
MIN_FETCH = 500

# 美股代理（Clash 默认 HTTP 端口）
PROXY = os.environ.get("KLPRO_PROXY", "")       # 需要代理请自己设置

# 各市场支持的周期
INTERVALS = {
    "crypto": ["1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"],
    "us":     ["1m", "5m", "15m", "30m", "1h", "2h", "1d"],
    "cn":     ["5m", "15m", "30m", "1h", "2h", "1d"],
}

# 缓存 TTL（秒）：分钟线短、日线长
TTL = {"1m": 10, "5m": 20, "15m": 30, "30m": 45, "1h": 60, "2h": 90, "4h": 120, "1d": 300}

# 加密货币走另一套：全量数据缓存久一点（省流量），
# 但每次请求会用「只取最后 3 根」的方式把尾部刷新一遍，
# 这样最后一根始终最新，而不用每次重下 1000 根。
TTL_CRYPTO = {"1m": 30, "5m": 60, "15m": 120, "30m": 180,
              "1h": 300, "2h": 600, "4h": 600, "1d": 900}
_TAIL_TS = {}
TAIL_MIN_INTERVAL = 0.8

_cache = {}
_cache_lock = threading.Lock()


# 记录本次请求实际用了哪个数据源（每个请求一个线程，用 threading.local 避免串台）
_TL = threading.local()
_SRC_CACHE = {}          # 缓存键 → 当时用的数据源


def set_source(name):
    _TL.source = name


def get_source():
    return getattr(_TL, "source", None)


def cache_get(key, ttl):
    with _cache_lock:
        item = _cache.get(key)
    if not item:
        return None
    ts, rows = item
    if time.time() - ts > ttl:
        return None
    return rows


def cache_put(key, rows, source=None):
    with _cache_lock:
        _cache[key] = (time.time(), rows)
        if source:
            _SRC_CACHE[key] = source
        if len(_cache) > 200:                       # 防止无限增长
            oldest = sorted(_cache.items(), key=lambda kv: kv[1][0])[:50]
            for k, _ in oldest:
                _cache.pop(k, None)


# ---------------------------------------------------------------- 加密货币
def _merge_bars(rows, factor=2):
    """
    把小周期 K 线按 factor 根合并成大周期（用于没有原生 2h 的数据源）。

    合并规则：
      开 = 第一根的开，高 = 区间最高，低 = 区间最低，收 = 最后一根的收，量 = 求和。
      时间戳取第一根的时间（即这根 2h K 线的起始时刻）。

    遇到跳空就断开，不硬凑：
      比如 A股中午休市、美股隔夜，相邻两根时间差远大于正常间隔，
      这时宁可让最后剩下的一根单独成 K 线，也不把上午和下午揉在一起。
    """
    if not rows:
        return []

    # 用前 50 个间隔的中位数估计"正常间隔"
    gaps = [rows[i + 1][0] - rows[i][0] for i in range(min(len(rows) - 1, 50))]
    gaps = [g for g in gaps if g > 0]
    base = sorted(gaps)[len(gaps) // 2] if gaps else 0

    out = []
    i = 0
    while i < len(rows):
        grp = [rows[i]]
        j = i + 1
        while j < len(rows) and len(grp) < factor:
            gap = rows[j][0] - grp[-1][0]
            if base and gap > base * 1.5:
                break
            grp.append(rows[j])
            j += 1
        out.append([
            grp[0][0],
            grp[0][1],
            max(r[2] for r in grp),
            min(r[3] for r in grp),
            grp[-1][4],
            sum(r[5] for r in grp),
        ])
        i = j
    return out

def fetch_crypto(symbol, interval, limit, before=None):
    set_source("binance")
    qs = {"symbol": symbol.upper(), "interval": interval, "limit": max(1, min(limit, 1000))}
    if before:
        # 往左拖动时按 endTime 取更早的数据
        qs["endTime"] = int(before) - 1
    data = None
    # 先走代理（更快更稳），失败再直连
    if PROXY:
        try:
            r = _http_proxy.get(BINANCE, params=qs, timeout=15)
            r.raise_for_status()
            data = r.json()
        except Exception:
            data = None
    if data is None:
        r = _http.get(BINANCE, params=qs, timeout=25)
        r.raise_for_status()
        data = r.json()
    out = []
    for k in data:
        if isinstance(k, list) and len(k) >= 6:
            out.append([int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])])
    return out


# ---------------------------------------------------------------- 美股
_us_lock = threading.Lock()

_YF_INTERVAL = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "1d": "1d"}
# Yahoo 对各周期的历史长度有限制
_YF_MAXDAYS = {"1m": 7, "5m": 60, "15m": 60, "30m": 60, "1h": 730, "1d": 4000}


# ---------------------------------------------------------------- 美股（新浪）
# 新浪美股比 Yahoo 给得更多，而且不用代理：
#   日线 2000 条（约 8 年）  vs Yahoo 1000 条（约 4 年）
#   30m  1023 条（约 4 个月）vs Yahoo 527 条（约 2 个月）
# Yahoo 只在 1m（新浪没有）和万一新浪失败时兜底。
_US_SINA = "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20_x=/"
_US_TZ = None
try:
    from zoneinfo import ZoneInfo
    _US_TZ = ZoneInfo("America/New_York")
except Exception:
    _US_TZ = None


def _us_epoch(s, fmt):
    """美东时间字符串 → 毫秒时间戳。"""
    d = datetime.strptime(s, fmt)
    if _US_TZ is not None:
        d = d.replace(tzinfo=_US_TZ)
    else:
        # 兜底：粗略按东部时区（3~11 月夏令时 UTC-4，其余 UTC-5）
        d = d.replace(tzinfo=timezone(timedelta(hours=-4 if 3 <= d.month <= 11 else -5)))
    return int(d.timestamp() * 1000)


def _sina_jsonp(url):
    r = _http.get(url, timeout=20)
    txt = r.text
    i, j = txt.find("("), txt.rfind(")")
    if i < 0 or j <= i:
        return []
    return json.loads(txt[i + 1:j])


def _fetch_us_sina(symbol, interval, limit):
    """返回 [] 表示新浪没有这个周期（交给 Yahoo）。"""
    sym = symbol.upper()
    if interval == "1d":
        arr = _sina_jsonp(f"{_US_SINA}US_MinKService.getDailyK?symbol={sym}&___qn=3")
        out = []
        for r in arr:
            try:
                # 用 ET 00:00，和 Yahoo 日线的落点一致
                out.append([_us_epoch(r["d"], "%Y-%m-%d"),
                            float(r["o"]), float(r["h"]), float(r["l"]),
                            float(r["c"]), float(r["v"])])
            except Exception:
                continue
        return out

    typ = {"5m": "5", "15m": "15", "30m": "30", "1h": "60", "2h": "60"}.get(interval)
    if typ is None:
        return []                       # 1m：新浪没有

    arr = _sina_jsonp(f"{_US_SINA}US_MinKService.getMinK?symbol={sym}&type={typ}")
    # 新浪的分钟线用「K 线结束时刻」标注，Yahoo（以及主流图表软件）用「开始时刻」。
    # 实测同一根 K 线：新浪 03:45 与 Yahoo 03:30 的 OHLC 完全相同，
    # 所以统一减掉一个周期，改成开始时刻。
    shift_ms = int(typ) * 60 * 1000
    out = []
    for r in arr:
        try:
            out.append([_us_epoch(r["d"], "%Y-%m-%d %H:%M:%S") - shift_ms,
                        float(r["o"]), float(r["h"]), float(r["l"]),
                        float(r["c"]), float(r["v"])])
        except Exception:
            continue
    if interval == "2h":
        out = _merge_bars(out, 2)
    return out

def fetch_us(symbol, interval, limit, before=None):
    """
    美股数据源：Yahoo 为主，新浪兜底。

    为什么主用 Yahoo：
      Yahoo 的 OHLC 是【前复权】的（拆股自动调整），新浪是【未复权】原始价。
      实测苹果 2020-08-28（4:1 拆股前最后一天）：
          新浪 499.23（原始成交价）  Yahoo 124.81（499.23 / 4）
      用未复权数据画长周期图，拆股处会凭空出现一个 -75% 的假暴跌。

      新浪的优势是数据条数更多（日线 2000 条、30m 1023 条），
      但价格口径不对，所以只在 Yahoo 失败时兜底用。
    """
    try:
        rows = _fetch_us_yahoo(symbol, interval, limit, before)
        if rows:
            set_source("yahoo")
            return rows
    except Exception:
        pass
    # 兜底：新浪（未复权价，复权口径不同，前端会标红提示）
    rows = _fetch_us_sina(symbol, interval, limit)
    if rows:
        set_source("sina")
    return rows[-limit:] if limit else rows


def _fetch_us_yahoo(symbol, interval, limit, before=None):
    # 2h 没有原生数据，取 1h 再合并
    base_iv = "1h" if interval == "2h" else interval
    need = limit * 2 if interval == "2h" else limit
    iv = _YF_INTERVAL.get(base_iv, "1d")
    maxdays = _YF_MAXDAYS.get(base_iv, 4000)
    minutes = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "1d": 1440}[interval]

    # 取满数据源允许的最大跨度，再按 limit 裁剪。
    # 之前是按"刚好够 need 根"倒推跨度，导致分钟线只拿到很少的数据
    # （比如 15m 只查 19 天，而 Yahoo 允许 60 天）。
    if interval in ("1m", "5m", "15m", "30m", "1h", "2h"):
        # 留 1 天余量：Yahoo 要求严格在 60/730 天以内，
        # 取满上限会因为时间戳边界被判超限，直接返回空
        span_days = max(2, maxdays - 1)
    else:
        # 日线：够 need 根即可，但不低于一年
        span_days = min(maxdays, max(365, int(need * 1.6) + 30))
    end = datetime.now()
    start = end - timedelta(days=span_days)

    with _us_lock:
        old = {k: os.environ.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY")}
        os.environ["HTTP_PROXY"] = PROXY
        os.environ["HTTPS_PROXY"] = PROXY
        try:
            import yfinance as yf
            df = yf.Ticker(symbol.upper()).history(
                start=start.strftime("%Y-%m-%d"),
                end=end.strftime("%Y-%m-%d"),
                interval=iv, auto_adjust=False)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    if df is None or len(df) == 0:
        return []

    out = []
    for idx, row in df.iterrows():
        try:
            ms = int(idx.timestamp() * 1000)
            o, h, l, c = float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"])
            v = float(row["Volume"]) if row["Volume"] == row["Volume"] else 0.0
            if h < l:
                continue
            out.append([ms, o, h, l, c, v])
        except Exception:
            continue
    if interval == "2h":
        out = _merge_bars(out, 2)
    return out


# ---------------------------------------------------------------- A股
def _cn_prefix(code):
    code = code.strip().lower()
    if code.startswith(("sh", "sz", "bj")):
        return code
    digits = "".join(ch for ch in code if ch.isdigit())
    if not digits:
        return code
    if digits.startswith(("6", "9")):
        return "sh" + digits
    if digits.startswith(("0", "3", "2")):
        return "sz" + digits
    if digits.startswith(("4", "8")):
        return "bj" + digits
    return "sh" + digits


def _cn_kind(code, prefixed):
    """判断 A股代码属于 指数 / ETF / 个股。"""
    # ETF：51/56/58 开头（沪）、15/16 开头（深）
    if code[:2] in ("51", "56", "58", "15", "16"):
        return "etf"
    # 指数：399xxx 是深证指数；sh000xxx 是上证指数（000001 个股 vs 指数靠前缀区分）
    if code.startswith("399"):
        return "index"
    if code.startswith("000") and prefixed.startswith("sh"):
        return "index"
    return "stock"


def _cn_append_today(rows, prefixed, is_index):
    """
    新浪的日线在盘中不含当天那根（要等收盘后才有）。
    用腾讯日线补上当天的一根；只在「日期更新」且「价格口径一致」时才补。
    腾讯返回顺序：[日期, 开, 收, 高, 低, 量(手)]，量要 x100 换成股。
    """
    if not rows:
        return rows
    try:
        q = prefixed if prefixed[:2].lower() in ("sh", "sz", "bj") else _cn_prefix(prefixed)
        url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,3,qfq" % q
        txt = _http.get(url, timeout=12).text
        j = json.loads(txt)
        d = j["data"][q]
        arr = d.get("qfqday") or d.get("day")
        if not arr or len(arr) < 1:
            return rows
        last = arr[-1]
        dt = datetime.strptime(last[0], "%Y-%m-%d").replace(hour=15)
        ts = int(dt.timestamp() * 1000)
        if ts <= rows[-1][0]:
            return rows
        if len(arr) >= 2:
            pc = float(arr[-2][2])
            base = float(rows[-1][4])
            if base > 0 and abs(pc - base) / base > 0.005:
                return rows
        o, c, h, l, v = (float(last[1]), float(last[2]), float(last[3]),
                         float(last[4]), float(last[5]))
        if not (o > 0 and c > 0 and h > 0 and l > 0):
            return rows
        rows = list(rows)
        rows.append([ts, o, h, l, c, v * 100.0])
        set_source("sina+tencent")
    except Exception:
        pass
    return rows


def fetch_cn(symbol, interval, limit, before=None):
    """
    A股数据源策略（重要）：
      东财 push2 接口有严格的反爬限流，触发后 IP 会被封 5~40 分钟，
      而且反复调用会延长时间。所以主源不能用东财。

      主源：新浪（日线 stock_zh_a_hist_sina / 分钟 stock_zh_a_hist_min_sina）
      备份：腾讯（日线）
      兜底：东财（仅在前两者都失败时尝试，且失败不再重试）
    """
    import akshare as ak
    raw = str(symbol).strip()
    code = "".join(ch for ch in raw if ch.isdigit()) or raw
    # 如果调用方给了明确前缀（sh/sz/bj），就照用，不要重算
    # —— 否则 sh000688（科创50指数）会被算成 sz000688（一只真实个股）
    if raw[:2].lower() in ("sh", "sz", "bj"):
        prefixed = raw[:2].lower() + code
    else:
        prefixed = _cn_prefix(code)

    kind = _cn_kind(code, prefixed)

    # 指数 / ETF：只有日线（新浪分钟线接口不支持它们）
    if kind in ("index", "etf") and interval == "1d":
        try:
            if kind == "index":
                df = ak.index_zh_daily_sina(symbol=prefixed)
            else:
                df = ak.fund_etf_hist_sina(symbol=prefixed)
            if df is not None and len(df) > 0:
                out = []
                for _, row in df.iterrows():
                    d = row["date"]
                    dt = datetime(d.year, d.month, d.day, 15, 0, 0)
                    out.append([int(dt.timestamp() * 1000),
                                float(row["open"]), float(row["high"]),
                                float(row["low"]), float(row["close"]),
                                float(row["volume"])])
                set_source("sina")
                out = _cn_append_today(out, prefixed, kind == "index")
                return out[-limit:]
        except Exception:
            pass
        return []

    if interval == "1d":
        # 主源：新浪
        try:
            df = ak.stock_zh_a_hist_sina(symbol=prefixed, adjust="qfq")
            if df is not None and len(df) > 0:
                out = []
                for _, row in df.iterrows():
                    d = row["date"]
                    dt = datetime(d.year, d.month, d.day, 15, 0, 0)
                    out.append([int(dt.timestamp() * 1000),
                                float(row["open"]), float(row["high"]),
                                float(row["low"]), float(row["close"]),
                                float(row["volume"])])
                set_source("sina")
                out = _cn_append_today(out, prefixed, False)
                return out[-limit:]
        except Exception:
            pass

        # 备份：腾讯
        try:
            end = datetime.now()
            start = end - timedelta(days=max(60, int(limit * 2.2) + 60))
            df = ak.stock_zh_a_hist_tx(
                symbol=prefixed,
                start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
                adjust="qfq")
            if df is not None and len(df) > 0:
                out = []
                for _, row in df.iterrows():
                    d = row["date"]
                    dt = datetime(d.year, d.month, d.day, 15, 0, 0)
                    out.append([int(dt.timestamp() * 1000),
                                float(row["open"]), float(row["high"]),
                                float(row["low"]), float(row["close"]),
                                float(row["volume"])])
                set_source("tencent")
                return out[-limit:]
        except Exception:
            pass
        return []

    # 分钟线：新浪（2h 没有原生数据，取 1h 再合并）
    base_iv = "1h" if interval == "2h" else interval
    period = {"5m": "5", "15m": "15", "30m": "30", "1h": "60"}[base_iv]
    df = ak.stock_zh_a_hist_min_sina(symbol=prefixed, period=period, adjust="qfq")
    if df is None or len(df) == 0:
        return []
    out = []
    for _, row in df.iterrows():
        dt = datetime.strptime(str(row["day"]), "%Y-%m-%d %H:%M:%S")
        ms = int(dt.timestamp() * 1000)
        out.append([ms, float(row["open"]), float(row["high"]),
                    float(row["low"]), float(row["close"]), float(row["volume"])])
    if interval == "2h":
        out = _merge_bars(out, 2)
    set_source("sina")
    return out[-limit:]


FETCHERS = {"crypto": fetch_crypto, "us": fetch_us, "cn": fetch_cn}


def _tail_patch(market, symbol, interval, rows):
    """只刷新尾部，让最后一根保持新鲜。"""
    if not rows:
        return rows
    # A股日线：缓存里的是收盘数据，用腾讯把当天那根更新成盘中最新
    if market == "cn" and interval == "1d":
        key0 = (market, str(symbol).upper(), interval)
        now0 = time.time()
        if now0 - _TAIL_TS.get(key0, 0) < TAIL_MIN_INTERVAL:
            return rows
        _TAIL_TS[key0] = now0
        try:
            pref = str(symbol)
            if pref[:2].lower() not in ("sh", "sz", "bj"):
                pref = _cn_prefix("".join(ch for ch in pref if ch.isdigit()) or pref)
            return _cn_append_today(list(rows), pref, False)
        except Exception:
            return rows
    if market != "crypto":
        return rows
    key = (market, symbol.upper(), interval)
    now = time.time()
    if now - _TAIL_TS.get(key, 0) < TAIL_MIN_INTERVAL:
        return rows
    _TAIL_TS[key] = now
    try:
        tail = FETCHERS[market](symbol, interval, 3)
    except Exception:
        return rows
    if not tail:
        return rows
    by_t = {r[0]: r for r in rows}
    for r in tail:
        by_t[r[0]] = r
    return [by_t[t] for t in sorted(by_t)]


def get_klines(market, symbol, interval, limit, before=None):
    """
    缓存策略：按 (市场, 代码, 周期) 缓存整段数据，再按 limit 切片。

    这样"改根数"完全不发请求，只有"换周期/换标的"才取一次。
    缓存里至少保留 MIN_FETCH 根，不足时重新取。
    """
    if market not in FETCHERS:
        raise ValueError(f"未知市场: {market}")
    if interval not in INTERVALS[market]:
        raise ValueError(f"{market} 不支持周期 {interval}，可选 {INTERVALS[market]}")

    # 历史回溯：绕过缓存，按 before 取更早的一段
    if before:
        page = FETCHERS[market](symbol, interval, limit, before=before)
        return page, False

    want = max(limit, MIN_FETCH)
    key = (market, symbol.upper(), interval)
    ttl = (TTL_CRYPTO if market == 'crypto' else TTL).get(interval, 30)

    rows = cache_get(key, ttl)
    if rows is not None and len(rows) >= limit:
        set_source(_SRC_CACHE.get(key))
        patched = _tail_patch(market, symbol, interval, rows)
        if patched is not rows:
            cache_put(key, patched, _SRC_CACHE.get(key))
        return patched[-limit:], True

    set_source(None)
    fetched = FETCHERS[market](symbol, interval, want)
    if fetched:
        cache_put(key, fetched, get_source())
        return fetched[-limit:], False
    return rows[-limit:] if rows else [], rows is not None


def warmup():
    """后台预热：首次 import akshare/yfinance 要 2~3 秒，放到启动时做，避免首屏卡顿。"""
    def work():
        t0 = time.time()
        try:
            import akshare  # noqa: F401
        except Exception as e:
            print(f"  warmup akshare 失败: {e}")
        try:
            import yfinance  # noqa: F401
        except Exception as e:
            print(f"  warmup yfinance 失败: {e}")
        print(f"  预热完成 {time.time()-t0:.1f}s")

    threading.Thread(target=work, daemon=True).start()


MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png", ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "KLinePro/0.2"

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else ""):
            print("  " + (fmt % args))

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/meta":
            self._json(200, {"ok": True, "intervals": INTERVALS})
            return

        if path == "/api/kline":
            qs = urllib.parse.parse_qs(parsed.query)
            market = (qs.get("market") or ["crypto"])[0]
            symbol = (qs.get("symbol") or ["BTCUSDT"])[0]
            interval = (qs.get("interval") or ["1h"])[0]
            try:
                limit = int((qs.get("limit") or ["500"])[0])
            except ValueError:
                limit = 500
            before = None
            if qs.get("before"):
                try:
                    before = int(qs["before"][0])
                except ValueError:
                    before = None

            t0 = time.time()
            try:
                rows, cached = get_klines(market, symbol, interval, limit, before)
                self._json(200, {
                    "ok": True, "market": market, "symbol": symbol,
                    "interval": interval, "rows": rows,
                    "source": get_source(),
                    "cached": cached, "elapsedMs": int((time.time() - t0) * 1000),
                })
            except Exception as e:
                self._json(502, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            return

        if path in ("/", ""):
            path = "/index.html"
        rel = path.lstrip("/").replace("\\", "/")
        full = os.path.normpath(os.path.join(HERE, rel))
        if not full.startswith(HERE) or not os.path.isfile(full):
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return

        ext = os.path.splitext(full)[1].lower()
        with open(full, "rb") as f:
            body = f.read()
        self._send(200, body, MIME.get(ext, "application/octet-stream"))


def main():
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8848
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"KLinePro Web  http://127.0.0.1:{port}")
    print(f"  美股代理: {PROXY}")
    print("  Ctrl+C 停止")
    warmup()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
