#!/usr/bin/env python3
"""Run fetch_products.py + build_data.py against a fake CarMall on localhost.

The fake store sells everything in wiper_products.json plus 90 「HELLA 鐵骨 PREMIUM」 sets
(cloned from the 90 三節式 sets) that only the wiper category lists in full: they are not in
the sitemap, and the collection .json stops at 24. Nothing in the repo is written.

    python tools/test_fetch_products.py
"""
import http.server, json, os, re, shutil, subprocess, sys, tempfile, threading, unittest, urllib.parse
HERE=os.path.dirname(os.path.abspath(__file__))
SITE="https://www.carmall.com.tw"
OLD=[p for p in json.load(open(os.path.join(HERE,"wiper_products.json")))
     if not (p["handle"] or "").startswith("hella-premium-")]


def make_sets():
    out=[]
    for p in OLD:
        t=re.sub(r"<[^>]+>","",p["title"])
        if "三節式" in t and "適用車型" in t:
            i=len(out); h=f"hella-premium-car-{i}"
            out.append({"id":90000000+i,"handle":h,"url":"/products/"+h,"price":300.0,"available":True,
                        "title":"HELLA 鐵骨雨刷 PREMIUM (2支/組) 適用車型"+t.split("適用車型",1)[1],
                        "variants":[{"id":91000000+i,"option1":None,"sku":None,"price":300.0,
                                     "available":True,"inventory_quantity":5}]})
    return out[:90]


SETS=make_sets()
FILM={"id":69410267,"title":"BOSCH 博世 ClearDrive玻璃油膜去除膏","url":"/products/film"}
WASH={"id":1,"title":"LIQUI MOLY 濃縮雨刷精","url":"/products/wash"}


class Store(http.server.BaseHTTPRequestHandler):
    category="ok"      # ok | paged | empty | bad | bad2 | 404 | down
    broken=None        # handle whose product page is a 404

    def log_message(self,*a): pass

    def reply(self,body,code=200):
        data=(body if isinstance(body,str) else json.dumps(body)).encode()
        self.send_response(code); self.send_header("Content-Length",str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        u=urllib.parse.urlsplit(self.path); path=urllib.parse.unquote(u.path)
        page=int(urllib.parse.parse_qs(u.query).get("page",["1"])[0])
        old=[{**p,"url":p["url"].replace(SITE,"")} for p in OLD]
        premium=[p for p in old if p["handle"]=="hella-premium"]+SETS
        if path=="/sitemap.xml":
            return self.reply("".join(f"<loc>{p['url']}</loc>" for p in OLD))
        if path.startswith("/categories/"):
            mode, items = Store.category, SETS+old+[FILM,WASH]
            if mode=="down": return self.reply("",503)
            if mode=="404": return self.reply("",404)
            if mode=="empty": return self.reply([])
            if mode=="bad" or (mode=="bad2" and page==2): return self.reply("<html>oops")
            size=100 if mode in ("paged","bad2") else 10**6
            return self.reply(items[(page-1)*size:page*size])
        if path.startswith("/collections/"):
            items=premium if "hella-premium" in path else old[:3]
            if path.endswith(".json"): return self.reply(items[:24])
            return self.reply("".join(json.dumps({"id":p["id"],"name":p["title"]})
                                      for p in items[(page-1)*24:page*24]))
        h=path[len("/products/"):-len(".json")]
        p=next((p for p in old+SETS if p["handle"]==h),None)
        if not p or h==Store.broken: return self.reply("",404)
        self.reply({**p,"variants":[{"inventory_quantity":v.get("qty"),**v} for v in p["variants"]]})


class FetchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv=http.server.ThreadingHTTPServer(("127.0.0.1",0),Store)
        threading.Thread(target=cls.srv.serve_forever,daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()

    def run_fetch(self,category="ok",broken=None):
        Store.category, Store.broken = category, broken
        tmp=tempfile.mkdtemp(); self.addCleanup(shutil.rmtree,tmp)
        self.tools=os.path.join(tmp,"tools")
        shutil.copytree(HERE,self.tools,ignore=shutil.ignore_patterns("audit","backups","__pycache__"))
        self.before=self.read("wiper_products.json")
        env={**os.environ,"WIPER_SITE":f"http://127.0.0.1:{self.srv.server_port}",
             "WIPER_RETRY_BUDGET":"1","no_proxy":"127.0.0.1"}
        env.pop("GITHUB_OUTPUT",None); env.pop("GITHUB_STEP_SUMMARY",None)
        r=subprocess.run([sys.executable,os.path.join(self.tools,"fetch_products.py"),"--no-fallback"],
                         env=env,capture_output=True,text=True)
        flag=os.path.join(self.tools,"fetch_incomplete.txt")
        self.flag=self.read("fetch_incomplete.txt") if os.path.exists(flag) else ""
        return r.returncode

    def read(self,name):
        with open(os.path.join(self.tools,name)) as f: return f.read()

    def got(self):
        return {p["handle"] for p in json.loads(self.read("wiper_products.json"))}

    def test_all_90_sets_reach_data_json(self):
        self.assertGreater(len(SETS),80)   # far past the collection's 24; 90 on 2026-12-31
        for mode in ("ok","paged"):
            with self.subTest(mode):
                self.assertEqual(self.run_fetch(mode),0)
                self.assertEqual(self.flag,"")
                # Everything sold before is still there; film remover and washer fluid are not.
                self.assertEqual(self.got(),{p["handle"] for p in OLD+SETS})
        subprocess.run([sys.executable,os.path.join(self.tools,"build_data.py")],check=True,
                       capture_output=True)
        data=self.read("../data.json")
        self.assertEqual([p["handle"] for p in SETS if p["url"]+'"' not in data],[])

    def test_wrong_listing_goes_red(self):
        for mode in ("empty","bad","404"):
            with self.subTest(mode):
                self.assertEqual(self.run_fetch(mode),0)
                self.assertIn("查不到清單 [product/wiper-blades]",self.flag)
                self.assertTrue({p["handle"] for p in OLD}<=self.got())

    def test_items_before_a_bad_page_are_kept(self):
        self.assertEqual(self.run_fetch("bad2"),0)
        self.assertIn("查不到清單 [product/wiper-blades]",self.flag)
        self.assertEqual(self.got(),{p["handle"] for p in OLD+SETS})   # the sets are on page 1

    def test_unreachable_listing_changes_nothing(self):
        self.assertEqual(self.run_fetch("down"),75)
        self.assertEqual(self.flag,"")
        self.assertEqual(self.read("wiper_products.json"),self.before)

    def test_listed_product_that_fails_goes_red(self):
        self.assertEqual(self.run_fetch("ok",broken=SETS[-1]["handle"]),0)
        self.assertIn(f"沒抓到 [product/wiper-blades] #{SETS[-1]['id']}",self.flag)


if __name__=="__main__":
    unittest.main()
