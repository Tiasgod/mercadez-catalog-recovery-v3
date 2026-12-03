"""Busca complementar experimental em endpoint publico ja utilizado pelo V5.2.
O parametro q precisa ser validado em producao. Nenhum SKU e tratado como EAN.
"""
import time
from collections import defaultdict
from urllib.parse import urlsplit
import httpx

BASE='https://www.nagumo.com.br/on/demandware.store/Sites-Nagumo-Site/pt_BR/Search-UpdateGrid'

def candidates(item):
    def walk(x, depth=0):
        if depth>8: return
        if isinstance(x,str):
            if x.startswith('https://'): yield x
        elif isinstance(x,list):
            for v in x: yield from walk(v,depth+1)
        elif isinstance(x,dict):
            for v in x.values(): yield from walk(v,depth+1)
    for k,v in item.items():
        if 'image' in k.lower() or 'thumbnail' in k.lower(): yield from walk(v)

def search(client,name):
    r=client.get(BASE,params={'q':name,'start':0,'sz':40})
    if r.status_code in (401,403,429): return 'blocked',[]
    if r.status_code!=200: return 'unavailable',[]
    try: data=r.json(); items=data.get('productsSearchResult')
    except (ValueError,AttributeError): return 'unsupported',[]
    if not isinstance(items,list): return 'unsupported',[]
    norm=name.strip().lower()
    matches=[x for x in items if isinstance(x,dict) and str(x.get('productName','')).strip().lower()==norm]
    return 'ok',matches
