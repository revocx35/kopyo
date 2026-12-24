#!/usr/bin/env python3
"""Fetch artwork + metadata (Cinemeta public API, by IMDb id) for the local mockups. art/ is gitignored."""
import json, urllib.request, concurrent.futures as cf
T="""dune2 movie tt15239678
br2049 movie tt1856101
oppen movie tt15398776
spider movie tt9362722
inter movie tt0816692
madmax movie tt1392190
arrival movie tt2543164
parasite movie tt6751668
poor movie tt14230458
batman movie tt1877830
eeaao movie tt6710474
past movie tt13238346
budapest movie tt2278388
robot movie tt29623480
flow movie tt4772188
severance series tt11280740
bear series tt14452776
shogun series tt2788316
arcane series tt11126994
andor series tt9253284
silo series tt14688458
fallout series tt12637874
tlou series tt3581920
dark series tt5753856
chernobyl series tt7366338
slow series tt5875444""".splitlines()
def get(u):
    return urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"mockup/1.0"}),timeout=40).read()
def one(l):
    k,t,i=l.split(); m=json.loads(get(f"https://v3-cinemeta.strem.io/meta/{t}/{i}.json"))["meta"]
    o={"k":k,"t":t,"title":m["name"],"year":str(m.get("year") or m.get("releaseInfo"))[:4],"imdb":m.get("imdbRating"),"run":m.get("runtime"),
       "g":m.get("genres",[])[:3],"cast":(m.get("cast") or [])[:4],"dir":(m.get("director") or [None])[0],"desc":m.get("description")}
    if t=="series":
        v=[x for x in m.get("videos",[]) if x.get("season",0)>0]
        o["seasons"]={}
        for x in v:o["seasons"][x["season"]]=o["seasons"].get(x["season"],0)+1
        o["eps"]=[[x["episode"],x.get("name") or x.get("title"),(x.get("overview") or "")[:150]] for x in v if x["season"]==1][:9]
    for n,p in(("p","poster/medium"),("b","background/medium"),("l","logo/medium")):
        try:
            d=get(f"https://images.metahub.space/{p}/{i}/img"); f=f"art/{k}-{n}"+(".png" if d[:4]==b"\x89PNG" else ".jpg"); open(f,"wb").write(d); o[n]=f
        except Exception as e: o[n]=None
    return o
def safe(l):
    try: return one(l)
    except Exception as e: return {"k":l,"err":repr(e)}
R=list(cf.ThreadPoolExecutor(5).map(safe,T))
open("art/meta.js","w").write("window.META="+json.dumps(R,ensure_ascii=False,indent=1))
for r in R: print(r.get("err") or (r["k"],r["title"],r["year"],r["imdb"],r["run"],r["g"],r["p"],r["b"],r["l"],r.get("seasons")))
