"""台積電逐筆成交「大單規律」分析。

每天收盤後跑：從富果 (Fugle) 抓當天每一筆成交，算出大單分佈和可疑規律，
只把「分析結果」存到 data/ticks/<代號>.json，再組成 ticks.html。

注意：富果規定行情資料不能轉給別人，網頁又是公開的，
所以原始逐筆資料只在記憶體裡用，不寫進檔案、不上網頁。
"""
import datetime as dt, json, os, statistics, sys, time, urllib.parse, urllib.request
from collections import defaultdict

ROOT = os.path.dirname(os.path.abspath(__file__))
TZ = dt.timezone(dt.timedelta(hours=8))
SYMBOLS = {"2330": "台積電"}
BIG = 50             # 單筆 ≥ 50 張 算「大單」（台積電約 1 億元）
REPEAT_MIN = 20      # 看「重複張數」時，只看 ≥ 20 張的成交
REPEAT_FLAG = 5      # 同一個不整齊張數出現 ≥ 5 次，而且是附近張數平均的 ≥ 2.5 倍 → 標記
REPEAT_NB = 2.5
GAP_CV = 0.35        # 間隔的變異係數 < 0.35 → 「間隔規律」
KEEP_DAYS = 90
SEQ_MIN, SEQ_MAX = 3, 5   # 找連續 3～5 筆的張數順序（例如 1-1-1-3）
SEQ_KEEP = 2              # 出現 ≥ 2 次的順序才存（給查詢用）
SEQ_DAYS = 3              # 完整的順序次數表只留最近 3 天（檔案才不會太大）
SEQ_FLAG_N = 15           # 出現 ≥ 15 次（順序的組合有上千種，次數太少的偶然也會「看起來很多倍」）
SEQ_FLAG_LIFT = 5         # 而且是隨機期望的 ≥ 5 倍 → 標記
SEQ_HOUR_LIFT = 3         # 或某一個小時內是期望的 ≥ 3 倍 → 標記「集中在某個時段」
BIN_MIN = 10         # 時段圖：每 10 分鐘一格
BUCKETS = [(1, 9, "1–9 張"), (10, 49, "10–49 張"), (50, 99, "50–99 張"), (100, 499, "100–499 張"), (500, 10**9, "500 張以上")]
# 公股券商（名稱關鍵字）
GOV_BROKERS = ["臺銀", "台銀", "土銀", "合庫", "第一金", "華南", "兆豐", "彰銀", "台企銀", "臺企銀"]
UA = {"User-Agent": "Mozilla/5.0 (daily-news ticks)"}


def get(url, headers=None, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "ignore")
            if e.code == 429:
                time.sleep(15 * (i + 1))
                continue
            raise RuntimeError(f"HTTP {e.code}: {body}")
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))
    raise RuntimeError("太多次 429，富果限流")


def fetch_trades(sym, key):
    base = f"https://api.fugle.tw/marketdata/v1.0/stock/intraday/trades/{sym}"
    rows, off, meta = [], 0, {}
    while True:
        j = get(f"{base}?limit=500&offset={off}&sort=asc", {"X-API-KEY": key})
        meta = {k: j.get(k) for k in ("date", "exchange", "market", "symbol")}
        d = j.get("data") or []
        if not d:
            break
        rows += d
        off += len(d)
        time.sleep(1.1)          # 基本方案每分鐘 60 次
    # 去重（serial）
    seen, out = set(), []
    for r in rows:
        s = r.get("serial")
        if s in seen:
            continue
        seen.add(s)
        out.append(r)
    return meta, out


def hhmm(t):
    return t.strftime("%H:%M")


def analyse(meta, rows):
    # 排除 14:30 盤後定價（serial 99999999）
    rows = [r for r in rows if r.get("serial") != 99999999 and r.get("price") and r.get("size")]
    for r in rows:
        r["t"] = dt.datetime.fromtimestamp(r["time"] / 1e6, TZ)
    rows.sort(key=lambda r: (r["t"], r.get("serial", 0)))
    # 單位：富果整股是「張」；萬一給的是股數（都是 1000 的倍數且很大）就換算
    sizes = [r["size"] for r in rows]
    if sizes and statistics.median(sizes) >= 1000 and all(s % 1000 == 0 for s in sizes):
        for r in rows:
            r["size"] //= 1000
    total = sum(r["size"] for r in rows)

    def side(r):
        p, a, b = r["price"], r.get("ask") or 0, r.get("bid") or 0
        if a and p >= a:
            return "a"      # 外盤：成交在賣價 → 買方主動
        if b and p <= b:
            return "b"      # 內盤：成交在買價 → 賣方主動
        return "n"

    for r in rows:
        r["s"] = side(r)
    # 開盤第一筆、13:30 收盤是集合競價，不分方向
    if rows and hhmm(rows[0]["t"]) == "09:00":
        rows[0]["s"] = "n"
    for r in rows:
        if r["t"].time() >= dt.time(13, 30):
            r["s"] = "n"

    first_t = rows[0]["t"]
    open_auc = rows[0]["size"] if hhmm(first_t) == "09:00" else 0
    close_rows = [r for r in rows if r["t"].time() >= dt.time(13, 30)]
    close_auc = sum(r["size"] for r in close_rows)
    close_px = rows[-1]["price"]

    # 單筆大小分佈
    buckets = []
    for lo, hi, lab in BUCKETS:
        rr = [r for r in rows if lo <= r["size"] <= hi]
        buckets.append({"label": lab, "n": len(rr), "vol": sum(r["size"] for r in rr),
                        "a": sum(r["size"] for r in rr if r["s"] == "a"), "b": sum(r["size"] for r in rr if r["s"] == "b")})

    # 大單（不含開收盤集合競價，那兩筆是很多人的單一起撮合）
    cont = [r for r in rows if r not in close_rows and not (open_auc and r is rows[0])]
    big = [r for r in cont if r["size"] >= BIG]
    big_a = sum(r["size"] for r in big if r["s"] == "a")
    big_b = sum(r["size"] for r in big if r["s"] == "b")

    # 時段分佈（每 10 分鐘）
    bins = defaultdict(lambda: {"vol": 0, "a": 0, "b": 0})
    for r in cont:
        m = (r["t"].hour * 60 + r["t"].minute - 9 * 60) // BIN_MIN
        k = f"{9 + (m * BIN_MIN) // 60:02d}:{(m * BIN_MIN) % 60:02d}"
        bins[k]["vol"] += r["size"]
        if r["size"] >= BIG and r["s"] in ("a", "b"):
            bins[k][r["s"]] += r["size"]
    by_time = [[k, v["vol"], v["a"], v["b"]] for k, v in sorted(bins.items())]

    # 重複出現的張數
    occ = defaultdict(list)
    for r in cont:
        if r["size"] >= REPEAT_MIN:
            occ[r["size"]].append(r)
    allcnt = defaultdict(int)
    for r in cont:
        allcnt[r["size"]] += 1

    def neighbours(sz):
        nb = [allcnt.get(sz + d, 0) for d in (-3, -2, -1, 1, 2, 3) if (sz + d) % 5]
        return round(sum(nb) / len(nb), 1) if nb else 0

    repeats = []
    for sz, rr in occ.items():
        if len(rr) < 3:
            continue
        ts = [r["t"].timestamp() for r in rr]
        gaps = [b - a for a, b in zip(ts, ts[1:]) if b - a > 0]
        mean = statistics.mean(gaps) if gaps else 0
        cv = statistics.pstdev(gaps) / mean if len(gaps) >= 3 and mean else None
        rnd = sz % 10 == 0 or sz % 25 == 0
        repeats.append({
            "size": sz, "n": len(rr), "a": sum(1 for r in rr if r["s"] == "a"), "b": sum(1 for r in rr if r["s"] == "b"),
            "first": hhmm(rr[0]["t"]), "last": hhmm(rr[-1]["t"]), "gap": round(mean), "cv": round(cv, 2) if cv is not None else None,
            "round": rnd, "nb": neighbours(sz),
            "px": [min(r["price"] for r in rr), max(r["price"] for r in rr)],
        })
    repeats.sort(key=lambda x: (-(x["n"] * x["size"])))
    repeats = repeats[:15]

    # 每種張數出現幾次（≥10 張），給搜尋用
    size_hist = defaultdict(lambda: [0, 0, 0, None, None])
    for r in cont:
        if r["size"] >= 10:
            h = size_hist[r["size"]]
            h[0] += 1
            h[1] += r["s"] == "a"
            h[2] += r["s"] == "b"
            h[3] = h[3] or hhmm(r["t"])
            h[4] = hhmm(r["t"])
    # 每個價位成交幾張（全部）與大單成交幾張
    px_all, px_big = defaultdict(int), defaultdict(int)
    for r in rows:
        px_all[r["price"]] += r["size"]
    for r in big:
        px_big[r["price"]] += r["size"]
    big_vol = sum(px_big.values()) or 1
    price_big = [{"price": p, "vol": v, "share": round(v / big_vol * 100, 1), "all": px_all[p]}
                 for p, v in sorted(px_big.items(), key=lambda x: -x[1])[:8]]

    seq, sizes_all = sequences(cont)
    hour_n = [0] * 5
    for r in cont:
        hour_n[min(4, r["t"].hour - 9)] += 1

    return {
        "seq": seq, "size_all": sizes_all, "hour_n": hour_n,
        "date": meta.get("date"), "close": close_px,
        "high": max(r["price"] for r in rows), "low": min(r["price"] for r in rows),
        "total": total, "n": len(rows),
        "open_auc": open_auc, "close_auc": close_auc,
        "close_auc_pct": round(close_auc / total * 100, 2) if total else 0,
        "big": {"th": BIG, "n": len(big), "vol": sum(r["size"] for r in big), "a": big_a, "b": big_b, "net": big_a - big_b,
                "pct": round(sum(r["size"] for r in big) / total * 100, 1) if total else 0},
        "buckets": buckets, "by_time": by_time, "repeats": repeats,
        "size_hist": {str(k): v for k, v in sorted(size_hist.items())},
        "price_all": {f"{p:g}": v for p, v in sorted(px_all.items())},
        "price_big": price_big,
    }


def sequences(cont):
    """連續成交的張數順序（例如 1-1-1-3）。
    gram：連續 SEQ_MIN~SEQ_MAX 筆成交的張數排在一起，算出現幾次、幾次全是外盤/全是內盤。
    期望次數：假設每一筆張數是隨機的（照今天各種張數出現的比例），這個順序「應該」出現幾次。
    """
    n = len(cont)
    cnt = defaultdict(int)
    for r in cont:
        cnt[r["size"]] += 1
    p = {k: v / n for k, v in cnt.items()} if n else {}
    # 每個小時自己的張數比例（午盤、尾盤的單子大小跟早上不一樣，要分開算期望）
    hcnt = [defaultdict(int) for _ in range(5)]
    for r in cont:
        hcnt[min(4, r["t"].hour - 9)][r["size"]] += 1
    hn = [sum(c.values()) for c in hcnt]
    grams = {}
    for L in range(SEQ_MIN, SEQ_MAX + 1):
        g = defaultdict(lambda: [0, 0, 0, None, None, [0] * 5])
        for i in range(n - L + 1):
            w = cont[i:i + L]
            key = "-".join(str(r["size"]) for r in w)
            h = g[key]
            h[0] += 1
            sides = {r["s"] for r in w}
            h[1] += sides == {"a"}
            h[2] += sides == {"b"}
            t = hhmm(w[0]["t"])
            h[3] = h[3] or t
            h[4] = t
            h[5][min(4, w[0]["t"].hour - 9)] += 1
        for key, h in g.items():
            if h[0] < SEQ_KEEP:
                continue
            exp = (n - L + 1)
            hexp = []
            for i in range(5):
                e = hn[i]
                for s in key.split("-"):
                    e *= hcnt[i].get(int(s), 0) / hn[i] if hn[i] else 0
                hexp.append(round(e, 1))
            for s in key.split("-"):
                exp *= p[int(s)]
            grams[key] = h + [round(exp, 2), hexp]
    return grams, {str(k): v for k, v in sorted(cnt.items())}


def cycle_of(seq):
    """seq 如果是某個更短的順序一直重複（例如 1-1-1-3-1 = 1-1-1-3 循環），回傳那個循環（轉成最小的寫法）"""
    w = seq.split("-")
    L = len(w)
    for p in range(1, L):
        if all(w[i] == w[i + p] for i in range(L - p)):
            base = w[:p]
            if len(set(base)) == 1 or (p < 3 and L < p + 2):
                return None
            rots = ["-".join(base[i:] + base[:i]) for i in range(p)]
            return min(rots, key=lambda r: [int(t) for t in r.split("-")])
    return None


def seq_top(day):
    """比「隨機」多出很多的順序：出現 ≥ SEQ_FLAG_N 次，排除全部同一個張數（例如 1-1-1-1）"""
    out = []
    for key, h in (day.get("seq") or {}).items():
        parts = key.split("-")
        if len(set(parts)) == 1 or h[0] < SEQ_FLAG_N or not h[6]:
            continue
        hot = None   # 某一個小時特別集中：該小時次數 ≥ SEQ_FLAG_N 且是該小時期望的 ≥ SEQ_HOUR_LIFT 倍
        for i in range(5):
            e = h[7][i]
            if e > 0 and h[5][i] >= SEQ_FLAG_N and h[5][i] / e >= SEQ_HOUR_LIFT and (not hot or h[5][i] / e > hot[2]):
                hot = [9 + i, h[5][i], round(h[5][i] / e, 1), round(e, 1)]
        out.append({"seq": key, "n": h[0], "a": h[1], "b": h[2], "first": h[3], "last": h[4], "hours": h[5],
                    "exp": h[6], "lift": round(h[0] / h[6], 1), "hot": hot})
    # 循環：像 1-1-1-3-1、1-3-1-1-1 其實都是「1-1-1-3 一直重複」，合併成同一個循環
    groups = {}
    for x in out:
        c = cycle_of(x["seq"])
        if not c:
            continue
        x["cycle"] = c
        g = groups.get(c)
        if not g or (x["hot"] or [0, 0])[1] + x["n"] > (g["hot"] or [0, 0])[1] + g["n"]:
            groups[c] = x
    for c, x in groups.items():
        x["seq"] = c
    out = list(groups.values()) + [x for x in out if "cycle" not in x]
    out.sort(key=lambda x: -max(x["lift"], x["hot"][2] if x["hot"] else 0))
    keep = []
    for x in out:   # 已經依明顯程度排好；跟前面留下的順序互相包含（例如 1-1-3 和 1-1-1-3）就跳過
        xs = f"-{x['seq']}-"
        dup = False
        for y in keep:
            ys = "-" + "-".join([y["seq"]] * 3) + "-" if y.get("cycle") else f"-{y['seq']}-"
            if xs in ys or (not x.get("cycle") and ys in xs):
                dup = True
                break
        if not dup:
            keep.append(x)
    return keep[:12]


def flags(day, hist):
    """找出今天「不尋常」的地方，每一條都附白話說明。hist = 之前的日子（不含今天）"""
    out = []
    nseq = 0
    for x in day.get("seq_top", []):
        if nseq >= 3:      # 最多列 3 條，其他看「連續張數順序」表
            break
        nseq += bool(x["lift"] >= SEQ_FLAG_LIFT or x["hot"])
        if x["hot"] and x["lift"] < SEQ_FLAG_LIFT:
            hr, c, lf, e = x["hot"]
            nm = f"「{x['seq']}」一直循環" if x.get("cycle") else f"「{x['seq']}」"
            out.append({"k": "seq", "t": f"{nm}在 {hr} 點那一小時出現 {c} 次，是平常的 {lf} 倍",
                        "d": f"照那一小時的成交筆數和那一小時各種張數的比例，隨機應該只出現約 {e:g} 次。整天合計 {x['n']} 次（隨機期望 {x['exp']:g}）不算特別多，但集中在這一個小時，像是有人在這段時間用固定順序下單。"})
        if x["lift"] >= SEQ_FLAG_LIFT:
            side = "幾乎都是外盤（買方主動）" if x["a"] >= x["n"] * 0.6 else "幾乎都是內盤（賣方主動）" if x["b"] >= x["n"] * 0.6 else "買賣方向混合"
            out.append({"k": "seq", "t": f"「{x['seq']}」這個連續張數順序出現 {x['n']} 次，是隨機的 {x['lift']} 倍",
                        "d": f"如果每一筆張數都是隨機的，照今天各種張數的比例，它應該只出現約 {x['exp']:g} 次。{x['first']}–{x['last']} 之間，{side}。同一個順序一再出現，像是同一套程式用固定節奏拆單。"})
    for r in day["repeats"]:
        if not r["round"] and r["n"] >= REPEAT_FLAG and r["n"] >= REPEAT_NB * max(r.get("nb", 0), 1):
            side = "多數是外盤（買方主動）" if r["a"] > r["b"] * 2 else "多數是內盤（賣方主動）" if r["b"] > r["a"] * 2 else "買賣方向混合"
            out.append({"k": "repeat", "t": f"「{r['size']} 張」這個不整齊的數字出現 {r['n']} 次",
                        "d": f"附近的張數（±3 張）平均只出現 {r.get('nb', 0):g} 次。{r['first']}–{r['last']} 之間，{side}。比旁邊的數字多這麼多，比較像同一個人或同一套程式在用固定張數拆單。"})
        if r["cv"] is not None and r["cv"] < GAP_CV and r["n"] >= REPEAT_FLAG:
            m, s = divmod(r["gap"], 60)
            out.append({"k": "gap", "t": f"「{r['size']} 張」大約每 {m} 分 {s} 秒出現一次，間隔很規律",
                        "d": f"間隔的忽長忽短程度（變異係數）只有 {r['cv']}，低於 {GAP_CV}。固定時間下固定張數，是程式自動拆單（例如分批買進）的典型樣子。"})
    if day["price_big"]:
        p = day["price_big"][0]
        if p["share"] >= 25 and day["big"]["n"] >= 5:
            out.append({"k": "price", "t": f"大單有 {p['share']}% 集中在 {p['price']:g} 元",
                        "d": f"今天 {day['big']['n']} 筆大單裡，在 {p['price']:g} 元成交了 {p['vol']:,} 張。大單集中在同一個價位，代表有人在這個價位特別積極地買或賣（例如掛單守住這個價）。"})
    past = [h for h in hist if h.get("close_auc_pct")]
    if len(past) >= 5:
        avg = statistics.mean(h["close_auc_pct"] for h in past[-20:])
        if day["close_auc_pct"] >= avg * 1.5 and day["close_auc_pct"] >= 3:
            out.append({"k": "close", "t": f"尾盤集合競價占全天 {day['close_auc_pct']}%，是最近平均的 {day['close_auc_pct'] / avg:.1f} 倍",
                        "d": f"最近 {len(past[-20:])} 天平均是 {avg:.2f}%。13:25–13:30 一口氣成交很多，常見於大型法人或基金在收盤價買賣（例如追蹤指數、作帳、護盤）。"})
        nets = [h["big"]["net"] for h in past[-20:]]
        sd = statistics.pstdev(nets) or 1
        mu = statistics.mean(nets)
        z = (day["big"]["net"] - mu) / sd
        if abs(z) >= 2:
            out.append({"k": "net", "t": f"大單淨主動{'買' if z > 0 else '賣'} {abs(day['big']['net']):,} 張，比平常{'多' if z > 0 else '少'}很多",
                        "d": f"最近 {len(nets)} 天平均是 {mu:+,.0f} 張，今天離平均有 {abs(z):.1f} 個標準差（2 以上就算少見）。"})
    elif day["close_auc_pct"] >= 5:
        out.append({"k": "close", "t": f"尾盤集合競價占全天 {day['close_auc_pct']}%",
                    "d": "資料還不到 5 天，先不跟過去比；累積 5 天以上會自動跟最近 20 天平均比較。13:25–13:30 一口氣成交很多，常見於大型法人或基金在收盤價買賣。"})
    return out


def brokers(sym, date):
    """公股券商分點（FinMind，需要付費等級；拿不到就回 None）"""
    tok = (os.environ.get("FINMIND_TOKEN") or "").strip()
    q = {"data_id": sym, "date": date}
    if tok:
        q["token"] = tok
    for url in ("https://api.finmindtrade.com/api/v4/taiwan_stock_trading_daily_report?",):
        try:
            j = get(url + urllib.parse.urlencode(q), tries=2)
        except Exception as e:
            print("分點資料拿不到:", e)
            return {"err": str(e)[:160]}
        rows = j.get("data") or []
        if not rows:
            print("分點資料是空的:", str(j)[:200])
            return {"err": str(j.get("msg") or j)[:160]}
        agg = defaultdict(lambda: [0, 0])
        for r in rows:
            name = r.get("securities_trader", "")
            agg[name][0] += r.get("buy", 0)
            agg[name][1] += r.get("sell", 0)
        gov = []
        for name, (b, s) in agg.items():
            if any(k in name for k in GOV_BROKERS):
                gov.append({"name": name, "buy": round(b / 1000), "sell": round(s / 1000), "net": round((b - s) / 1000)})
        gov.sort(key=lambda x: -x["net"])
        return {"gov": gov, "net": sum(g["net"] for g in gov)}
    return None


def main():
    key = (os.environ.get("FUGLE_API_KEY") or "").strip()
    os.makedirs(os.path.join(ROOT, "data", "ticks"), exist_ok=True)
    status = {"ok": True, "msg": ""}
    pages = {}
    for sym, name in SYMBOLS.items():
        path = os.path.join(ROOT, "data", "ticks", f"{sym}.json")
        store = {"symbol": sym, "name": name, "days": {}}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                store = json.load(f)
        if not key:
            status = {"ok": False, "msg": "還沒設定富果金鑰（GitHub Secrets 裡的 FUGLE_API_KEY）"}
        else:
            try:
                meta, rows = fetch_trades(sym, key)
                print(sym, meta, "成交筆數", len(rows))
                if rows:
                    day = analyse(meta, rows)
                    day["seq_top"] = seq_top(day)
                    hist = [v for k, v in sorted(store["days"].items()) if k < day["date"]]
                    day["flags"] = flags(day, hist)
                    day["brokers"] = brokers(sym, day["date"])
                    store["days"][day["date"]] = day
                    store["days"] = dict(sorted(store["days"].items())[-KEEP_DAYS:])
                    for k in list(store["days"])[:-SEQ_DAYS]:
                        store["days"][k].pop("seq", None)
                    print("大單", day["big"], "標記", [x["t"] for x in day["flags"]])
                else:
                    status = {"ok": False, "msg": "富果今天沒有回傳成交資料（可能是休市日）"}
            except Exception as e:
                print("抓取失敗:", e, file=sys.stderr)
                status = {"ok": False, "msg": f"這次抓資料失敗：{str(e)[:120]}"}
        store["updated"] = dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, separators=(",", ":"))
        pages[sym] = store
    render(pages, status)


def render(pages, status):
    with open(os.path.join(ROOT, "ticks_template.html"), encoding="utf-8") as f:
        html = f.read()
    now = dt.datetime.now(TZ)
    data = {"pages": pages, "status": status, "big": BIG, "seq_n": SEQ_FLAG_N, "seq_lift": SEQ_FLAG_LIFT, "seq_hour": SEQ_HOUR_LIFT, "repeat_min": REPEAT_MIN, "repeat_flag": REPEAT_FLAG, "repeat_nb": REPEAT_NB, "gap_cv": GAP_CV}
    html = html.replace("{{UPDATED}}", now.strftime("%m/%d %H:%M"))
    html = html.replace("{{DATA}}", json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/"))
    with open(os.path.join(ROOT, "ticks.html"), "w", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    main()
