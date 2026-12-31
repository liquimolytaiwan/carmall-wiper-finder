#!/usr/bin/env python3
"""Re-fetch all BOSCH wiper products (price + stock + variants) from Cyberbiz (carmall.com.tw)
via the public sitemap, the collection and category listings, and the per-product .json
endpoints. Writes wiper_products.json, promos.json
and wiper_products_status.json (when prices were last fetched).
Used both locally and by the scheduled GitHub Action to keep price/stock current.

When CarMall can't be reached
-----------------------------
From 2026-12-17 every refresh that landed on a GitHub runner in AWS us-west-2 (this repo,
carmall-ngk-finder and carmall-parts-finder alike) had each TLS handshake to
carmall.com.tw reset, for the whole run, while runs on Azure runners at the same hour were
fine. Retrying inside the run therefore rarely helps, and failing the job left every price
stale with nothing but a red run to show for it.

So a *connection* failure (reset, timeout, 5xx, 429) that outlasts the retry budget keeps
the previous wiper_products.json and promos.json byte-for-byte, warns, and exits 0 so
data.json is still rebuilt. Nothing is written until every fetch has succeeded, so a
connection dropped halfway can't publish a partial catalogue or an empty promos.json.
Data problems keep their existing signals: no products at all fails here, and a product
the collections list but we never fetched fails the workflow after the push.

Retrying on the same runner rarely helps (the reset lasts as long as the runner), but a new
job gets a new runner, and the job after a us-west-2 one has always landed on Azure (probe
on 2026-12-22 in carmall-ngk-finder). So the workflow runs this script with --no-fallback in
up to three separate jobs: exit code 75 means "unreachable from this runner, try another".
Only when all of them were unreachable does the refresh job call --keep-previous, which
keeps the previous files and warns. Without arguments (local use) the script falls back by
itself, as before.

Stale prices must not go unnoticed: wiper_products_status.json records the last good fetch,
and once that is older than STALE_MAX_HOURS the workflow's last step fails the run.

(Structure mirrors carmall-ngk-finder's fetch_products.py on purpose; keep them in step.)
"""
import datetime, http.client, urllib.parse, urllib.request, urllib.error, json, os, re, sys, time
BASE=os.path.dirname(os.path.abspath(__file__))
UA="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124 Safari/537.36"
SITE=os.environ.get("WIPER_SITE","https://www.carmall.com.tw").rstrip("/")
PRODUCTS=os.path.join(BASE,"wiper_products.json")
PROMOS=os.path.join(BASE,"promos.json")
STATUS=os.path.join(BASE,"wiper_products_status.json")
# Not a dotfile: in CI it travels from the fetch job to the refresh job as an artifact, and
# upload-artifact skips hidden files.
FLAG=os.path.join(BASE,"fetch_incomplete.txt")
# Product-line singles that must always be fetched even if absent from sitemap (e.g. HELLA not yet in sitemap).
# hella-premium (HELLA 鐵骨雨刷 PREMIUM) has no 「雨刷」 in its handle, so the sitemap filter below
# can never pick it up — it is only reachable through this list.
EXTRA_HANDLES=["bosch博世-通用型軟骨雨刷","hella-三節式雨刷-hybrid-wiper","hella-premium"]
# "buy N for $M" promo collections (special_collection). Parsed from the collection's display name.
# key -> collection handle (URL slug may be stale; the collection NAME carries the live price)
PROMO_COLLECTIONS={"bosch_pair":"bosch雨刷-2件859"}
# Wiper collections. sitemap.xml lags behind (2026-08-14: it listed 7 of the 10 rear
# wipers, missing the three newest), so the collections are enumerated as well and both
# sources are merged. Every product in these collections is a wiper, so no handle filter
# is applied to them.
WIPER_COLLECTIONS=["bosch-後檔雨刷","bosch-旗艦款雨刷","hella-三節式雨刷","hella-premium"]
# The store's wiper category: one listing of every wiper with its real handle, without the
# 24-item cap of the collection endpoint. The HELLA 鐵骨 PREMIUM sets (90, from 2026-12-31)
# depend on it: their handles (hella-premium-<car>) don't say 「雨刷」, so the sitemap filter
# skips them, and the collection endpoint can only show the first 24.
WIPER_CATEGORY="product/wiper-blades"
# The category also holds non-wipers (glass film remover); washer fluid (雨刷精) isn't one either.
WIPER_TITLE=re.compile(r"雨刷(?!精)")

# One retry budget shared by every request in the run, so ~230 requests can't each burn a
# full backoff. Unlike NGK (13 requests) the budget is charged only for time lost to failed
# attempts and backoff sleeps, not wall-clock: a healthy run already takes ~3 minutes on
# GitHub, and a blip near its end must still get its retries. Env overrides exist for
# local tests.
RETRY_BUDGET=float(os.environ.get("WIPER_RETRY_BUDGET","300"))   # seconds
REQUEST_TIMEOUT=float(os.environ.get("WIPER_REQUEST_TIMEOUT","30"))
BACKOFF_FIRST,BACKOFF_CAP=5.0,60.0
MIN_ATTEMPT=3.0   # don't start a retry with less time than this left in the budget
# Two scheduled runs a day: 48h is about four refreshes in a row without fresh prices.
STALE_MAX_HOURS=float(os.environ.get("WIPER_STALE_MAX_HOURS","48"))


class Unreachable(Exception):
    """CarMall could not be reached (as opposed to answering with something wrong)."""


def transient(e):
    if isinstance(e, urllib.error.HTTPError):       # subclass of URLError: check first
        return e.code == 429 or e.code >= 500
    # URLError, ConnectionResetError, TimeoutError and ssl.SSLError are all OSError.
    return isinstance(e, (OSError, http.client.HTTPException))


_spent=0.0   # seconds of RETRY_BUDGET used so far (failed attempts + backoff sleeps)


def get(url, raw=False):
    """GET with exponential backoff on connection-level failures, within the shared
    RETRY_BUDGET. Every URL gets one attempt; retries only happen while budget is left,
    and none starts after it runs out. Raises Unreachable then; non-transient errors
    (e.g. 404) are raised as-is on the first try."""
    global _spent
    wait, attempt, timeout = BACKOFF_FIRST, 0, REQUEST_TIMEOUT
    while True:
        attempt += 1
        t0 = time.monotonic()
        try:
            req=urllib.request.Request(url, headers={
                "User-Agent":UA, "Accept":"application/json, text/xml, */*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data=r.read()
            return data if raw else data.decode("utf-8","replace")
        except Exception as e:
            if not transient(e):
                raise
            _spent += time.monotonic() - t0
            if RETRY_BUDGET - _spent - wait < MIN_ATTEMPT:
                raise Unreachable(f"{url}: {e} (attempt {attempt}, retry budget spent)") from e
            print(f"  retry {attempt} for {url} in {wait:.0f}s: {e}", flush=True)
            time.sleep(wait)
            _spent += wait
            timeout = min(REQUEST_TIMEOUT, RETRY_BUDGET - _spent)
            wait = min(wait * 2, BACKOFF_CAP)

def plain(t):
    """Title with its HTML promo banner stripped, for log lines."""
    return re.sub(r"<[^>]+>","",t or "").strip()

def collection_handles(handle):
    """Product handles listed by a collection's .json endpoint.

    This is the only storefront endpoint that returns real handles for products the
    sitemap has not picked up yet. It caps at 24 items and ignores ?page / ?limit /
    sort params, so it cannot replace the sitemap — it supplements it. Completeness is
    covered separately by collection_titles() + the audit in main()."""
    url=SITE+"/collections/"+urllib.parse.quote(handle,safe="-")+".json"
    out=[]
    for p in json.loads(get(url)):
        u=p.get("url") or ""
        if "/products/" in u:
            out.append(urllib.parse.unquote(u.rsplit("/products/",1)[-1]))
    return out

def collection_items(handle, max_pages=40):
    """Every (product id, title) in a collection, read from the paginated HTML page's
    analytics payload. Unlike the .json endpoint this honours ?page, so it is the only
    complete listing the storefront exposes — used to prove nothing was missed.

    The audit keys on the numeric id, never the title: renaming a product changes both
    its title and its handle, and the HTML listing can serve a cached older title than
    the .json endpoint. Comparing titles made that skew look like a missing product."""
    items=[]; seen=set()
    for page in range(1,max_pages+1):
        html=get(SITE+"/collections/"+urllib.parse.quote(handle,safe="-")+"?page="+str(page))
        pairs=re.findall(r'"id"\s*:\s*(\d+)\s*,\s*"name"\s*:\s*"((?:[^"\\]|\\.)*)"', html)
        new=0
        for pid,raw in pairs:
            if pid in seen: continue
            seen.add(pid); new+=1
            try: title=json.loads('"'+raw+'"')
            except ValueError: title=raw
            items.append((int(pid),title))
        if not new: break
    return items

def category_items(path, max_pages=40):
    """Yield (product id, title, handle) for every wiper in a category's .json listing.

    On 2026-12-31 it returned everything on page 1 (524 items for the largest category) and
    [] for page 2; paging until nothing new appears covers a page cap being added later. A
    generator, so that items read before a bad page are still used by the caller."""
    seen=set()
    for page in range(1,max_pages+1):
        new=[p for p in json.loads(get(SITE+"/categories/"+urllib.parse.quote(path)
                                       +".json?page="+str(page))) if p["id"] not in seen]
        if not new: break
        for p in new:
            seen.add(p["id"])
            if WIPER_TITLE.search(plain(p["title"])):
                yield p["id"], p["title"], urllib.parse.unquote(p["url"].rsplit("/products/",1)[-1])

def fetch_all(seen):
    """Fetch everything. Writes nothing: Unreachable from any request propagates, so the
    caller can keep the previous files intact. Data problems found before that point are
    recorded in `seen` so a later dropped connection can't hide them."""
    sm=get(SITE+"/sitemap.xml")
    urls=sorted(set(re.findall(r"https://www\.carmall\.com\.tw/products/[^< ]+", sm)))
    wiper=[]
    for u in urls:
        h=urllib.parse.unquote(u.rsplit("/products/",1)[-1])
        if "雨刷" not in h: continue
        wiper.append(h)
    from_sitemap=len(wiper)
    for h in EXTRA_HANDLES:
        if h not in wiper: wiper.append(h)
    coll_items=seen["coll_items"]; audit_broken=seen["audit_broken"]
    for c in WIPER_COLLECTIONS:
        try:
            added=[h for h in collection_handles(c) if h not in wiper]
            wiper+=added
            if added: print(f"  collection {c}: +{len(added)} not in sitemap")
        except Unreachable:
            raise
        except Exception as e:
            print(f"  collection handles fail {c}: {e}")
        # An audit that cannot run must not read as an audit that passed. Both a raised
        # error and an empty listing (the storefront changing its embedded payload would
        # make the regex match nothing without raising) mean this collection proved
        # nothing, so it is reported exactly like a missing product.
        try:
            items=collection_items(c)
            if not items:
                audit_broken.append((c,"清單是空的（版面可能改了）")); continue
            coll_items[c]=items
        except Unreachable:
            raise
        except Exception as e:
            audit_broken.append((c,str(e)))
            print(f"  collection listing fail {c}: {e}")
    # Same rules as the collections above: unreachable propagates, and a listing that is
    # wrong or empty is reported. Its items join the audit, so a product it lists that then
    # fails to fetch goes red too.
    listed=coll_items[WIPER_CATEGORY]=[]
    before=len(wiper)
    try:
        for pid,title,h in category_items(WIPER_CATEGORY):
            listed.append((pid,title))
            if h not in wiper: wiper.append(h)
        if not listed:
            audit_broken.append((WIPER_CATEGORY,"分類清單是空的（網址或版面可能改了）"))
    except Unreachable:
        raise
    except Exception as e:
        audit_broken.append((WIPER_CATEGORY,f"分類清單讀不懂：{e!r}"))
    print(f"  category {WIPER_CATEGORY}: {len(listed)} wipers, +{len(wiper)-before} not listed elsewhere")
    print(f"handles: {from_sitemap} from sitemap, {len(wiper)} after collections+extras+category")
    out=seen["out"]; fail=[]
    for h in wiper:
        url=SITE+"/products/"+urllib.parse.quote(h, safe="-")+".json"
        try:
            d=json.loads(get(url))
            vs=[{"option1":v.get("option1"),"sku":v.get("sku"),"qty":v.get("inventory_quantity"),
                 "available":v.get("available"),"id":v.get("id"),"price":v.get("price")} for v in d.get("variants",[])]
            out.append({"id":d.get("id"),"handle":d.get("handle"),"title":d.get("title"),
                        "url":"https://www.carmall.com.tw"+(d.get("url") or ("/products/"+h)),
                        "price":d.get("price"),"available":d.get("available"),"variants":vs})
        except Unreachable:
            raise
        except Exception as e:
            fail.append((h,str(e)))
    seen["products_done"]=True
    # ---- promos: parse "N件$M" from each promo collection's display name ----
    promos={}
    for key,handle in PROMO_COLLECTIONS.items():
        try:
            html=get(SITE+"/collections/"+urllib.parse.quote(handle,safe="-")+"?page=1")
            m=re.search(r'collectionName"?\s*[:=]\s*"([^"]+)"', html)
            name=m.group(1) if m else ""
            mm=re.search(r'(\d+)\s*件\s*\$?\s*([0-9]+)', name)
            if mm:
                promos[key]={"qty":int(mm.group(1)),"price":int(mm.group(2)),"name":name}
        except Unreachable:
            raise
        except Exception as e:
            print(f"  promo fetch fail {key}: {e}")
    return out, fail, promos, coll_items, audit_broken


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def gh_output(**kv):
    path=os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path,"a") as f:
            for k,v in kv.items():
                f.write(f"{k}={v}\n")


def gh_summary(text):
    path=os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path,"a") as f:
            f.write(text+"\n")


def keep_previous(reason):
    """CarMall unreachable: leave wiper_products.json / promos.json untouched and say so loudly."""
    if not os.path.exists(PRODUCTS):
        print(f"ERROR: CarMall unreachable and no previous wiper_products.json: {reason}",
              file=sys.stderr)
        sys.exit(1)
    last=None
    try:
        last=datetime.datetime.fromisoformat(json.load(open(STATUS))["last_success"])
        if last.tzinfo is None:
            last=None                    # can't tell how old it is: treat as unknown
    except (OSError, ValueError, KeyError, TypeError):
        pass
    age_h=(now_utc()-last).total_seconds()/3600 if last else None
    too_old=age_h is None or age_h > STALE_MAX_HOURS
    age_txt=f"{age_h:.0f} 小時前" if age_h is not None else "時間不明"
    when=last.astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime(
        "%Y-%m-%d %H:%M")+"（台灣）" if last else "不明"
    print(f"CarMall unreachable: {reason}")
    print(f"::warning title=價格庫存這次沒更新::連不上 CarMall，沿用上一次抓到的價格庫存"
          f"（{when}，{age_txt}）。其餘資料照常重建。")
    gh_summary(f"### ⚠️ 價格庫存這次沒更新\n連不上 CarMall，沿用 {when} 抓到的資料（{age_txt}）。\n\n"
               f"原因：`{reason}`")
    gh_output(stale="true", stale_hours=f"{age_h:.1f}" if age_h is not None else "unknown",
              last_success=when, max_hours=f"{STALE_MAX_HOURS:g}",
              too_old="true" if too_old else "false")


def audit(out, coll_items, audit_broken, extra=()):
    """Completeness audit; drops FLAG (red after push) when something is missing.
    `extra` carries other data errors that must go red the same way."""
    # ---- completeness audit ----
    # build_data.py can only prove "everything fetched is correct"; it cannot prove
    # "everything on the shelf was fetched". Comparing against each collection's own
    # listing closes that gap: anything the store shows but we never fetched is named
    # here instead of quietly missing from the finder.
    fetched_ids=set(p["id"] for p in out if p.get("id") is not None)
    missing=[]
    for c,items in coll_items.items():
        for pid,t in items:
            # The wiper collections also carry a few accessories (e.g. the glass film
            # remover bundled into 旗艦款). Only wipers belong in the finder, so keeping
            # them out of the audit is what stops this warning from becoming noise.
            if "雨刷" not in t: continue
            if pid not in fetched_ids: missing.append((c,pid,t))
    # A gap must not merely be logged. It also must not abort the run: the other ~200
    # products' prices and stock are still worth publishing, and killing the step here
    # would leave them stale on top of the missing one. So finish the refresh, then drop
    # a marker the workflow checks AFTER the commit — data stays fresh and the job still
    # goes red (which is what actually reaches Jerry; a log line does not).
    lines=list(extra)
    if missing:
        print(f"\n⚠️  集合裡有、但沒抓到的商品：{len(missing)}（查詢器不會有這些）")
        for c,pid,t in missing: print(f"    - [{c}] #{pid} {plain(t)[:80]}")
        print("    → 既有產品線的新商品：通常是 handle 與標題不一致且 sitemap 還沒收錄，加進 EXTRA_HANDLES")
        print("    → 全新的產品線：只加 EXTRA_HANDLES 會讓這裡變綠、查詢器卻照樣不賣它；"
              "要在 build_data.py 的 LINES 加一條線（2026-11-16 HELLA 鐵骨就是這樣加的）")
        lines+= [f"沒抓到 [{c}] #{pid} {plain(t)}" for c,pid,t in missing]
    if audit_broken:
        print(f"\n⚠️  這些集合查不到清單，等於沒檢查：{len(audit_broken)}")
        for c,why in audit_broken: print(f"    - [{c}] {why}")
        lines+= [f"查不到清單 [{c}] {why}" for c,why in audit_broken]
    if lines:
        print("::error::" + "；".join(lines[:5]))
        with open(FLAG,"w") as fh: fh.write("\n".join(lines))
    elif coll_items:
        print(f"完整性檢查：{sum(len(v) for v in coll_items.values())} 個集合商品全部抓到 ✓")


EXIT_UNREACHABLE = 75   # EX_TEMPFAIL: the workflow tries again on another runner


def main():
    args=sys.argv[1:]
    if args[:1]==["--keep-previous"]:
        # Called by the workflow after every runner it tried was unreachable.
        keep_previous(" ".join(args[1:]) or "every attempt was unreachable")
        return
    no_fallback = args==["--no-fallback"]
    if args and not no_fallback:
        sys.exit("usage: fetch_products.py [--no-fallback | --keep-previous REASON]")
    # A marker from an earlier local run must not outlive it (on GitHub the checkout is fresh).
    if os.path.exists(FLAG): os.remove(FLAG)
    seen={"audit_broken":[], "coll_items":{}, "out":[], "products_done":False}
    try:
        out, fail, promos, coll_items, audit_broken = fetch_all(seen)
    except Unreachable as e:
        # CarMall already answered wrongly before the connection dropped: that is a data
        # problem a human must see, so don't let it pass as a quiet "kept the old prices".
        # (With zero products every listed item would read as missing: report that once.)
        # Missing products can only be judged once the product loop has finished.
        done, got = seen["products_done"], seen["out"]
        audit(got, seen["coll_items"] if done and got else {}, seen["audit_broken"],
              ["一個商品都沒抓到"] if done and not got else [])
        if no_fallback:
            print(f"CarMall unreachable from this runner: {e}")
            if os.path.exists(FLAG):
                # Another runner won't fix a data problem, and three unreachable runners
                # would end in --keep-previous, which can't know about it. Fail red here
                # (nothing has been written), like carmall-ngk-finder does.
                print("ERROR: CarMall answered wrongly before the connection dropped",
                      file=sys.stderr)
                sys.exit(1)
            sys.exit(EXIT_UNREACHABLE)
        # Local use: keep the previous files (exit 0; exit 1 if wiper_products.json is missing).
        # A marker, if written, is only acted on by the workflow; locally the ::error::
        # line above is the signal.
        keep_previous(str(e))
        return

    if not out:
        print("ERROR: no products fetched", file=sys.stderr); sys.exit(1)
    json.dump(out, open(PRODUCTS,"w"), ensure_ascii=False, indent=1)
    json.dump(promos, open(PROMOS,"w"), ensure_ascii=False, indent=1)
    with open(STATUS,"w") as f:
        json.dump({"last_success": now_utc().isoformat(timespec="seconds"), "products": len(out)},
                  f, indent=1)
        f.write("\n")
    gh_output(stale="false", too_old="false")
    print(f"promos: {promos}")
    print(f"wiper products: {len(out)} | failures: {len(fail)}")
    for f in fail: print("  FAIL", f[0], f[1])
    audit(out, coll_items, audit_broken)


if __name__=="__main__":
    main()
