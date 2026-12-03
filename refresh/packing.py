"""Packing check: reads the warehouse's daily packing lists from Google Drive and compares the box used
with what each courier recorded for the same parcel. Run in the Composio workbench after publish.py:

    exec(open("/mnt/files/tlc_courier/packing.py").read())

Read-only everywhere: Drive files are only listed and downloaded, courier lookups never book or change
a parcel. The result is encrypted with the dashboard password into pack.enc.json (Packing tab).
Needs dash_secret.json (written by the scheduled task) and crypto.py.
"""
import base64, io, json, math, os, re, time
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
import requests

B = "/mnt/files/tlc_courier/"
GH = "github_radii-heir"
OWNER, REPO = "jibranzia1", "tlc-courier-dashboard"
DRIVE = "tlc"                                  # Composio Google Drive account (jibranzia1@gmail.com)
FOLDER = "1cF3m02umYvONkXuPfQ8iKzD3aNsuOdGf"   # "TLC PK - Warehouse Daily Packing Lists"
DIV = 5000.0                                    # volumetric divisor in all three contracts (cm3 / 5000)
REFETCH_DAYS = 6                                # courier weights can change for a few days after pickup
BOXES = {  # code -> (label, L, W, H in inches); a sheet's own "Boxes" tab overrides/extends this
    "BAG-1": ("Mailer bag 15.75x20", None, None, None),
    "CTN-1": ("Carton 14x13x12", 14, 13, 12), "CTN-2": ("Carton 14.5x15x17.5", 14.5, 15, 17.5),
    "CTN-3": ("Carton 14.5x14.5x25", 14.5, 14.5, 25), "CTN-4": ("Carton 21x12.5x23.5", 21, 12.5, 23.5),
    "CTN-5": ("Carton 23x22.5x16", 23, 22.5, 16),
}
T0 = time.time()
exec(open(B + "crypto.py").read())
SEC = json.load(open(B + "dash_secret.json"))
PW = SEC["password"]


# ---------------- GitHub (encrypted output) ----------------
def _gh_file(path):
    r, e = run_composio_tool("GITHUB_GET_REPOSITORY_CONTENT", {"owner": OWNER, "repo": REPO, "path": path}, account=GH)
    if e:
        return None, None
    dd = r.get("data") or {}
    c = dd.get("content") if isinstance(dd.get("content"), dict) else dd
    raw, sha = (c or {}).get("content", ""), (c or {}).get("sha")
    if raw:
        return base64.b64decode(raw.replace("\n", "")).decode(), sha
    if sha:
        t = requests.get("https://raw.githubusercontent.com/%s/%s/main/%s?ts=%d" % (OWNER, REPO, path, time.time()), timeout=60)
        if t.ok:
            return t.text, sha
    return None, sha


def _gh_put(path, text, message):
    _, sha = _gh_file(path)
    a = {"owner": OWNER, "repo": REPO, "path": path, "branch": "main", "message": message,
         "content": base64.b64encode(text.encode()).decode()}
    if sha:
        a["sha"] = sha
    r, e = run_composio_tool("GITHUB_CREATE_OR_UPDATE_FILE_CONTENTS", a, account=GH)
    if e:
        raise RuntimeError("GitHub commit failed for %s: %s" % (path, e))


# ---------------- Drive ----------------
def list_files():
    r, e = run_composio_tool("GOOGLEDRIVE_FIND_FILE", {"folder_id": FOLDER, "q": "trashed = false",
                                                       "fields": "files(id,name,modifiedTime,mimeType)"}, account=DRIVE)
    if e:
        raise RuntimeError("Drive listing failed: %s" % e)
    fs = ((r or {}).get("data") or {}).get("files") or []
    return [f for f in fs if "TEMPLATE" not in f["name"].upper()
            and (f["name"].lower().endswith(".xlsx") or f["mimeType"] == "application/vnd.google-apps.spreadsheet")]


def download(f):
    args = {"fileId": f["id"]}
    if f["mimeType"] == "application/vnd.google-apps.spreadsheet":
        args["mime_type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    r, e = run_composio_tool("GOOGLEDRIVE_DOWNLOAD_FILE", args, account=DRIVE)
    if e:
        raise RuntimeError(str(e)[:200])
    url = (((r or {}).get("data") or {}).get("downloaded_file_content") or {}).get("s3url")
    return requests.get(url, timeout=60).content


# ---------------- sheet parsing ----------------
def _norm(s):
    return re.sub(r"[^a-z]", "", str(s or "").lower())


COLS = [("box", ("dimension", "diemension", "box", "bag")), ("order", ("order",)), ("cn", ("consignment", "tracking", "cn")),
        ("qty", ("quantity", "qty")), ("courier", ("courier",)), ("tw", ("totalweight",)), ("pw", ("perpieceweight", "piece")),
        ("item", ("items", "itemtype")), ("name", ("productname",)), ("size", ("size",)), ("scale", ("scale",))]


def parse_sheet(blob, fname):
    xl = pd.ExcelFile(io.BytesIO(blob))
    boxes = dict(BOXES)
    if "Boxes" in xl.sheet_names:
        bx = xl.parse("Boxes", header=None)
        for _, r in bx.iterrows():
            code = str(r.iloc[0] or "").strip().upper()
            if re.match(r"^(BAG|CTN)-\d+$", code):
                nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(r.iloc[2] if len(r) > 2 else ""))]
                dims = nums[:3] if code.startswith("CTN") and len(nums) >= 3 else [None] * 3
                boxes[code] = (str(r.iloc[1] or "") + " " + str(r.iloc[2] or ""), *dims)
    sheet = next((s for s in xl.sheet_names if s.lower() not in ("boxes", "how to fill")), xl.sheet_names[0])
    raw = xl.parse(sheet, header=None)
    hdr = next((i for i in range(min(10, len(raw))) if any("order" in _norm(v) for v in raw.iloc[i].tolist())), None)
    if hdr is None:
        raise RuntimeError("no header row with 'Order' found")
    names = [_norm(v) for v in raw.iloc[hdr].tolist()]
    pick = {}
    for key, keys in COLS:
        for j, n in enumerate(names):
            if j in pick.values():
                continue
            if any(k in n for k in keys) and not (key == "size" and n.startswith("productname")):
                pick[key] = j
                break
    for need in ("order", "cn", "box"):
        if need not in pick:
            raise RuntimeError("column '%s' not found" % need)
    m = re.search(r"(\d{2})-(\d{2})-(\d{4})", fname)
    day = "%s-%s-%s" % (m.group(3), m.group(2), m.group(1)) if m else None
    if not day:
        for v in raw.iloc[:hdr].values.ravel():
            if isinstance(v, (pd.Timestamp,)) or hasattr(v, "year"):
                day = pd.Timestamp(v).strftime("%Y-%m-%d"); break
    df = raw.iloc[hdr + 1:].reset_index(drop=True)
    get = lambda k: df.iloc[:, pick[k]] if k in pick else pd.Series([None] * len(df))
    t = pd.DataFrame({k: get(k) for k, _ in COLS})
    t = t[t.order.notna() & t.order.astype(str).str.strip().ne("") & ~t.order.astype(str).str.upper().str.contains("TOTAL")]
    t["order"] = t.order.astype(str).str.strip()
    t["cn"] = t.cn.apply(lambda v: str(int(v)) if isinstance(v, float) and not math.isnan(v) else str(v).strip())
    blank_box = int(t.box.isna().sum())
    t["box"] = t.groupby("order").box.transform(lambda s: s.ffill().bfill())
    for k in ("qty", "tw", "pw", "scale"):
        t[k] = pd.to_numeric(t[k], errors="coerce")
    t["tw"] = t.tw.fillna(t.qty * t.pw)
    return day, t, boxes, blank_box


def box_of(txt, boxes):
    """Returns (code, label, cm dims or None, is_bag)."""
    s = str(txt or "").strip()
    u = s.upper()
    if u in boxes:
        lab, l, w, h = boxes[u]
        return u, lab, ([l * 2.54, w * 2.54, h * 2.54] if l else None), u.startswith("BAG")
    if not s or s.lower() == "nan":
        return None, "missing", None, False
    if "bag" in s.lower():
        return "BAG-1", "Mailer bag", None, True
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", s)]
    if len(nums) >= 3:
        for code, (lab, l, w, h) in boxes.items():
            if l and sorted([l, w, h]) == sorted(nums[:3]):
                return code, lab, [l * 2.54, w * 2.54, h * 2.54], False
        return "NEW", "Carton " + "x".join("%g" % n for n in nums[:3]), [n * 2.54 for n in nums[:3]], False
    return "?", s[:40], None, False


# ---------------- courier lookups (read-only) ----------------
import threading as _th
_LP_LOCK, _LP_LAST = _th.Lock(), [0.0]


def _lp_req(method, url, **kw):
    """Leopards allows 1 request per second (bursts up to 30) and answers 429 above that: space calls 1.1 s apart, back off on 429."""
    for wait in (0, 2, 5, 10, 20):
        if wait:
            time.sleep(wait)
        with _LP_LOCK:
            gap = 1.1 - (time.time() - _LP_LAST[0])
            if gap > 0:
                time.sleep(gap)
            _LP_LAST[0] = time.time()
        r = requests.request(method, url, **kw)
        if r.status_code != 429:
            return r
    return r

def _qw(cn):
    r = requests.get("https://qapi.qwqer.pk/api/orders/merchant/detail/%s/" % cn, headers={"QWQER-API-KEY": SEC["qwqer_key"]}, timeout=30)
    if r.status_code != 200:
        return None
    d = r.json().get("data") or {}
    dims = [d.get("length"), d.get("width"), d.get("height")]
    return dict(w=d.get("weight_input"), dims=dims if all(dims) else None, amt=d.get("total_amount"), st=d.get("status_text"))


def _px(cn):
    r = requests.get("https://api.postex.pk/services/integration/api/order/v1/track-order/" + cn, headers={"token": SEC["postex_token"]}, timeout=30)
    if r.status_code != 200:
        return None
    d = r.json().get("dist") or {}
    return dict(w=d.get("actualWeight"), dims=None, amt=None, st=d.get("transactionStatus"))


def _lp(batch):
    r = _lp_req("POST", "https://merchantapi.leopardscourier.com/api/trackBookedPacket/format/json/",
                      data={"api_key": SEC["leopards_key"], "api_password": SEC["leopards_password"], "track_numbers": ",".join(batch)}, timeout=120)
    out = {}
    for p in (r.json() or {}).get("packet_list") or []:
        g = lambda k: float(p.get(k) or 0) / 1000.0   # Leopards weights are in grams
        out[str(p.get("track_number"))] = dict(w=max(g("booked_packet_weight"), g("arival_dispatch_weight")) or None,
                                               wb=g("booked_packet_weight"), dims=None, amt=None, st=p.get("booked_packet_status"))
    return out


def courier_lookup(todo):
    got = {}
    by = {"QWQER": [], "PostEx": [], "Leopards": []}
    for cn, c in todo:
        by.setdefault(c, []).append(cn)
    with ThreadPoolExecutor(12) as ex:
        for cn, v in zip(by["QWQER"], ex.map(_qw, by["QWQER"])):
            if v: got[cn] = v
        for cn, v in zip(by["PostEx"], ex.map(_px, by["PostEx"])):
            if v: got[cn] = v
    lp = by["Leopards"]
    with ThreadPoolExecutor(6) as ex:
        for part in ex.map(_lp, [lp[i:i + 10] for i in range(0, len(lp), 10)]):
            got.update(part)
    return got


def courier_name(s):
    s = str(s or "").lower()
    return "QWQER" if "qw" in s else "PostEx" if "post" in s else "Leopards" if "leop" in s else str(s).title()


# ---------------- run ----------------
old_txt, _ = _gh_file("pack.enc.json")
OLD = decrypt_payload(json.loads(old_txt), PW) if old_txt else {}
files = list_files()
FILES, PARCELS, COUR = OLD.get("files_raw", {}), OLD.get("parcels", {}), OLD.get("cour", {})
errors = []
for f in files:
    seen = FILES.get(f["id"])
    if seen and seen.get("mod") == f["modifiedTime"]:
        continue
    try:
        day, t, boxes, blank_box = parse_sheet(download(f), f["name"])
    except Exception as ex:  # noqa: BLE001
        FILES[f["id"]] = dict(name=f["name"], mod=f["modifiedTime"], err=str(ex)[:200])
        errors.append("%s: %s" % (f["name"], str(ex)[:120]))
        continue
    for k in [k for k, v in PARCELS.items() if v.get("fid") == f["id"]]:
        del PARCELS[k]
    issues = {"blank_box_rows": blank_box, "rows": int(len(t)), "unknown_box": 0, "no_tracking": 0}
    for (o, cn), g in t.groupby(["order", "cn"], sort=False):
        code, lab, dims, bag = box_of(g.box.iloc[0], boxes)
        if code in ("?", None, "NEW"):
            issues["unknown_box"] += 1
        if not cn or cn.lower() == "nan":
            issues["no_tracking"] += 1
            continue
        kg = float(g.tw.sum())
        vol = round(dims[0] * dims[1] * dims[2] / DIV, 2) if dims else None
        PARCELS[cn] = dict(fid=f["id"], d=day, o=o, c=courier_name(g.courier.iloc[0]), box=code, lab=lab, bag=bag,
                           kg=round(kg, 3), vol=vol, scale=(None if pd.isna(g.scale.max()) else float(g.scale.max())),
                           items=(", ".join("%gx %s" % (q, i) for q, i in zip(g.qty.fillna(1), g["item"].fillna(g["name"].astype(str)))))[:120])
    FILES[f["id"]] = dict(name=f["name"], mod=f["modifiedTime"], day=day, **issues)
live = {f["id"] for f in files}
for fid in [k for k in FILES if k not in live]:
    del FILES[fid]
PARCELS = {k: v for k, v in PARCELS.items() if v["fid"] in live}

today = pd.Timestamp.now(tz="Asia/Karachi").normalize().tz_localize(None)
todo = [(cn, p["c"]) for cn, p in PARCELS.items()
        if cn not in COUR or (p["d"] and (today - pd.Timestamp(p["d"])).days <= REFETCH_DAYS)]
budget = 110 - (time.time() - T0)
if todo and budget > 20:
    COUR.update(courier_lookup(todo[:600]))
COUR = {k: v for k, v in COUR.items() if k in PARCELS}

rows = []
for cn, p in PARCELS.items():
    c = COUR.get(cn) or {}
    cw = c.get("w")
    cw = float(cw) if cw not in (None, "") else None
    exp = p["kg"] if p["bag"] else max(p["kg"], p["vol"] or 0)
    flag = ""
    if cw is not None and p["box"] not in ("?", None):
        if p["bag"] and cw > max(p["kg"] * 1.5, p["kg"] + 1.0):
            flag = "bag_over"           # a mailer bag charged far above its weight
        elif not p["bag"] and p["vol"] and cw > max(p["vol"], p["kg"]) * 1.15 + 0.5:
            flag = "box_over"           # a carton charged above its own box size
    light = (not p["bag"]) and p["vol"] and p["kg"] < 3 and p["vol"] >= 6
    rows.append(dict(d=p["d"], o=p["o"], c=p["c"], cn=cn, box=p["box"], lab=p["lab"], bag=p["bag"], kg=p["kg"], vol=p["vol"],
                     exp=round(exp, 2), cw=cw, cdim=c.get("dims"), amt=c.get("amt"), st=c.get("st"), items=p["items"],
                     scale=p["scale"], flag=flag, light=bool(light)))
rows.sort(key=lambda r: (r["d"] or "", r["o"]), reverse=True)
now = pd.Timestamp.now(tz="Asia/Karachi").strftime("%Y-%m-%d %H:%M")
payload = dict(as_of=now, rows=rows, files=sorted(FILES.values(), key=lambda x: x.get("day") or "", reverse=True),
               boxes={k: v[0] for k, v in BOXES.items()}, errors=errors, files_raw=FILES, parcels=PARCELS, cour=COUR)
enc = encrypt_payload(payload, PW)
assert decrypt_payload(enc, PW)["as_of"] == now
_gh_put("pack.enc.json", json.dumps(enc), "Packing check " + now)
print(json.dumps({"pack_ok": True, "files": len(FILES), "parcels": len(rows), "light_in_carton": sum(r["light"] for r in rows),
                  "flags": sum(1 for r in rows if r["flag"]), "file_errors": errors, "seconds": round(time.time() - T0)}))
