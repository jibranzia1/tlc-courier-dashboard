
import json, time, datetime as dt, requests, pandas as pd
ACC = "tlc-pk-store"


def _pk_account():
    """The TLC PK store's Composio account. Its connection is sometimes re-created with a new random alias
    (e.g. shopify_levy-keek, shopify_chita-tabule), so: try the alias tlc-pk-store, then the default account, then
    every Shopify account Composio names when it says several are connected. Use one only if it really is the
    PK store (thelinencompany.myshopify.com)."""
    import re as _re
    tried, queue = set(), ["tlc-pk-store", None]
    while queue:
        acc = queue.pop(0)
        if acc in tried:
            continue
        tried.add(acc)
        kw = {"account": acc} if acc else {}
        r, e = run_composio_tool("SHOPIFY_GRAPH_QL_ADMIN_EXECUTE", {"document": "{shop{myshopifyDomain}}"}, **kw)
        if e:
            queue += [a for a in _re.findall(r'"(shopify_[a-z0-9_-]+)"', str(e)) if a not in tried]
            continue
        d = (r or {}).get("data") or {}
        d = d.get("data", d)
        if ((d.get("shop") or {}).get("myshopifyDomain") or "") == "thelinencompany.myshopify.com":
            return acc
    raise RuntimeError("TLC PK Shopify is not connected in Composio (no Shopify account there is pk.thelinen.company). Reconnect it.")


ACC = _pk_account()
def export_orders(run_composio_tool, since):
    q = """
{
  orders(query: "created_at:>=%s") {
    edges { node {
      name createdAt cancelledAt displayFinancialStatus paymentGatewayNames
      currentTotalPriceSet { shopMoney { amount } }
      shippingAddress { city }
      fulfillments(first: 5) { createdAt deliveredAt updatedAt displayStatus trackingInfo(first: 1) { company number } }
    } }
  }
}""" % since
    r, e = run_composio_tool("SHOPIFY_BULK_QUERY_OPERATION", {"query": q, "timeout_seconds": 170, "poll_interval_seconds": 3}, **({"account": ACC} if ACC else {}))
    if e: raise RuntimeError(e)
    return r
def to_df(url):
    rows = []
    txt = requests.get(url, timeout=120).text
    for line in txt.splitlines():
        if not line.strip(): continue
        o = json.loads(line)
        fs = o.get("fulfillments") or [{}]
        base = dict(name=o["name"], created=o["createdAt"], cancelled=o.get("cancelledAt"),
            fin=o.get("displayFinancialStatus"), gw=", ".join(o.get("paymentGatewayNames") or []),
            cur_total=float(((o.get("currentTotalPriceSet") or {}).get("shopMoney") or {}).get("amount") or 0),
            city=(o.get("shippingAddress") or {}).get("city"), n_ful=len(o.get("fulfillments") or []))
        for f0 in fs:
            ti = (f0.get("trackingInfo") or [{}])
            ti = ti[0] if ti else {}
            rows.append(dict(base, f_disp=f0.get("displayStatus"), f_created=f0.get("createdAt"), f_delivered=f0.get("deliveredAt"),
                f_updated=f0.get("updatedAt"), company=ti.get("company"), tracking=ti.get("number")))
    d = pd.DataFrame(rows)
    for c in ["created","cancelled","f_created","f_delivered","f_updated"]:
        d[c] = pd.to_datetime(d[c], utc=True, errors="coerce").dt.tz_convert("Asia/Karachi")
    return d
