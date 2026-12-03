"""Independent catalog gap discovery. Does not write any V5.2 scraper table."""
import argparse, json, time, os, re
from collections import defaultdict
from urllib.parse import parse_qs
from sqlalchemy import text
from recovery import engine_from_env, safe_url, gtin, LOCK, DDL as RECOVERY_DDL
from core.source_plan import load_plan
from core.budget import Budget, BudgetExpired
from connectors.nagumo import NagumoConnector, PREFIX
from connectors.base import AccessDenied, InvalidSource, TemporaryFailure
from parsers.nagumo import parse_page
from validators.store import catalog_store_evidence

GUARULHOS=['41','42','49','51','55','56','57','61']
ALL_STORES=GUARULHOS+['22','45','27','23','30','39','52']
DDL=[
'''CREATE TABLE IF NOT EXISTS image_recovery_discovery_queue (
 store text NOT NULL, kind text NOT NULL, target text NOT NULL, name text NOT NULL,
 priority integer NOT NULL DEFAULT 0, cursor integer NOT NULL DEFAULT 0,
 status text NOT NULL DEFAULT 'PENDING', attempts integer NOT NULL DEFAULT 0,
 next_at timestamptz NOT NULL DEFAULT now(), last_error text,
 PRIMARY KEY(store,kind,target))''',
'''CREATE INDEX IF NOT EXISTS ix_ir_discovery_queue ON image_recovery_discovery_queue(store,kind,status,next_at)''',
'''CREATE TABLE IF NOT EXISTS image_recovery_discovered (
 store text NOT NULL, sku text NOT NULL, name text NOT NULL, price numeric(12,2) NOT NULL,
 ean text, image_url text, association text NOT NULL, observed_at timestamptz NOT NULL DEFAULT now(),
 product_id integer, conflict boolean NOT NULL DEFAULT false,
 PRIMARY KEY(store,sku))''',
'''CREATE TABLE IF NOT EXISTS image_recovery_discovery_control (key text PRIMARY KEY, until_at timestamptz NOT NULL)'''
]
# Seed from SKU identity observed in other branches; skip names already in production.
# Ambiguous names / SKUs are deliberately not used as search targets.
SEED='''WITH refs AS (
 SELECT sku,min(name) AS name,lower(trim(min(name))) AS norm,count(DISTINCT store) AS priority
 FROM scraper_v4_prices WHERE source='nagumo' AND name IS NOT NULL AND trim(name)<>''
 GROUP BY sku HAVING count(DISTINCT lower(trim(name)))=1
), unique_names AS (
 SELECT *,count(*) OVER(PARTITION BY norm) AS n FROM refs
), existing AS (
 SELECT lower(trim(nome_produto)) AS norm FROM produtos WHERE loja_externa_id=:sid
), staged AS (
 SELECT sku FROM scraper_v4_prices WHERE source='nagumo' AND store=:store
 AND available IS TRUE AND checked_at>=now()-interval '24 hours'
)
INSERT INTO image_recovery_discovery_queue(store,kind,target,name,priority)
 SELECT :store,'search',r.sku,r.name,r.priority FROM unique_names r
 WHERE r.n=1 AND length(r.name)<=500
 AND NOT EXISTS(SELECT 1 FROM existing p WHERE p.norm=r.norm)
 AND NOT EXISTS(SELECT 1 FROM staged s WHERE s.sku=r.sku)
 AND NOT EXISTS(SELECT 1 FROM image_recovery_discovery_queue q WHERE q.store=:store AND q.kind='search' AND q.target=r.sku)
 ORDER BY priority DESC,r.sku LIMIT :limit ON CONFLICT DO NOTHING'''
# Only identifiers explicitly discovered by V5.2. Never retry an offset-limit category.
SEED_CATS='''INSERT INTO image_recovery_discovery_queue(store,kind,target,name,priority)
 SELECT :store,'category',r.category_id,min(r.path),100 FROM scraper_v52_categories r
 WHERE r.source='nagumo' AND NOT EXISTS(
 SELECT 1 FROM scraper_v52_categories x JOIN scraper_v4_tasks t
 ON t.source=x.source AND t.store=x.store AND t.category=x.path
 WHERE x.source='nagumo' AND x.store=:store AND x.category_id=r.category_id
 AND (t.status IN ('DONE','LIMIT')))
 GROUP BY r.category_id ON CONFLICT DO NOTHING'''
SAVE='''INSERT INTO image_recovery_discovered(store,sku,name,price,ean,image_url,association)
 VALUES(:store,:sku,:name,:price,:ean,:image,:association)
 ON CONFLICT(store,sku) DO UPDATE SET
 conflict=image_recovery_discovered.conflict OR lower(trim(image_recovery_discovered.name))<>lower(trim(excluded.name))
 OR (image_recovery_discovered.ean IS NOT NULL AND excluded.ean IS NOT NULL AND image_recovery_discovered.ean<>excluded.ean),
 price=excluded.price,ean=coalesce(image_recovery_discovered.ean,excluded.ean),
 image_url=coalesce(excluded.image_url,image_recovery_discovered.image_url),association=excluded.association,observed_at=now()
 WHERE image_recovery_discovered.product_id IS NULL'''

def norm(s): return s.strip().lower()

def select_matches(page,kind,target,name):
    if kind=='category': return page.products
    return [p for p in page.products if p.sku==target and norm(p.name)==norm(name)]

def children(data, parent):
    s=data.get('productSearch')
    if not isinstance(s,dict): return []
    out=set()
    for k in ('subCategories','subcategories'):
        for child in s.get(k,[]) if isinstance(s.get(k),list) else []:
            if not isinstance(child,dict): continue
            v=child.get('cgid') or child.get('categoryId') or child.get('id')
            if isinstance(v,str) and v!=parent and re.fullmatch(r'[A-Za-z0-9_-]{1,100}',v): out.add(v)
    return sorted(out)[:128]

def query_echo(data, name):
    q=parse_qs(str(data.get('queryString','')).lstrip('?')).get('q',[None])[0]
    if q is not None and norm(q)!=norm(name): raise InvalidSource('Busca retornou termo divergente')
    return q is not None

def busy(engine):
    # Probe and release immediately, never hold the main scraper lock across requests.
    with engine.begin() as c:
        return not c.execute(text('SELECT pg_try_advisory_xact_lock(:k)'),{'k':LOCK}).scalar_one()

def set_status(c,t,status,cursor=0,days=0,error=None):
    c.execute(text('''UPDATE image_recovery_discovery_queue SET status=:status,cursor=:cursor,
    next_at=now()+make_interval(days=>:days),last_error=:error,attempts=attempts+1
    WHERE store=:store AND kind=:kind AND target=:target'''),dict(store=t['store'],kind=t['kind'],target=t['target'],status=status,cursor=cursor,days=days,error=error))

def publication(engine,allow_session,stats):
    # New rows only. No changes to existing price, image, name or timestamp.
    with engine.begin() as c:
        if not c.execute(text('SELECT pg_try_advisory_xact_lock(:k)'),{'k':LOCK}).scalar_one():
            stats['publication_deferred']=True; return
        c.execute(text("SET LOCAL lock_timeout='5s'"))
        c.execute(text("SET LOCAL statement_timeout='90s'"))
        c.execute(text('LOCK TABLE produtos IN SHARE ROW EXCLUSIVE MODE'))
        rows=c.execute(text('''SELECT d.*,l.id AS sid, CASE WHEN EXISTS(SELECT 1 FROM image_recovery_audit a WHERE a.url=d.image_url AND a.status='valid' AND a.checked_at>now()-interval '30 days') THEN d.image_url END AS validated_image FROM image_recovery_discovered d
        JOIN lojas_externas l ON l.codigo_externo::text=d.store AND l.ativo IS TRUE
        WHERE d.product_id IS NULL AND NOT d.conflict AND d.price>0 AND d.price<=1000 AND d.price<>99999 AND d.observed_at BETWEEN now()-interval '24 hours' AND now()
        AND (d.association='VERIFIED' OR (:session AND d.association='SESSION'))
        AND (SELECT count(*) FROM lojas_externas x WHERE x.codigo_externo::text=d.store AND x.ativo IS TRUE)=1
        AND NOT EXISTS(SELECT 1 FROM image_recovery_discovered x WHERE x.store=d.store AND x.sku<>d.sku AND lower(trim(x.name))=lower(trim(d.name)))
        AND NOT EXISTS(SELECT 1 FROM scraper_v4_prices s WHERE s.source='nagumo' AND s.sku=d.sku AND lower(trim(s.name))<>lower(trim(d.name)))
        AND NOT EXISTS(SELECT 1 FROM scraper_v5_aliases a JOIN scraper_v5_catalog g ON g.catalog_key=a.catalog_key WHERE a.source='nagumo' AND a.sku=d.sku AND g.gtin IS NOT NULL AND d.ean IS NOT NULL AND lpad(trim(g.gtin),14,'0')<>d.ean)
        AND NOT EXISTS(SELECT 1 FROM scraper_v52_publication p WHERE p.source='nagumo' AND p.store=d.store AND p.sku=d.sku)
        ORDER BY d.observed_at DESC LIMIT 1000'''),{'session':allow_session}).mappings().all()
        for row in rows:
            r=dict(row)
            r['image_url']=r['validated_image']
            existing=c.execute(text('SELECT id FROM produtos WHERE loja_externa_id=:sid AND lower(trim(nome_produto))=lower(trim(:name)) LIMIT 2'),r).scalars().all()
            if existing:
                stats['already_exists']+=1; continue
            pid=c.execute(text('''INSERT INTO produtos(nome_produto,preco,imagem_url,imagens_urls,quantidade,afiliado_id,loja_externa_id,origem,ativo,criado_em,atualizado_em)
            VALUES(:name,:price,:image_url,CASE WHEN CAST(:image_url AS text) IS NULL THEN '[]'::json ELSE json_build_array(CAST(:image_url AS text)) END,0,NULL,:sid,'EXTERNO',true,now(),now()) RETURNING id'''),r).scalar_one()
            c.execute(text('INSERT INTO historico_precos(produto_id,preco,registrado_em) VALUES(:pid,:price,now())'),{'pid':pid,'price':r['price']})
            c.execute(text('UPDATE image_recovery_discovered SET product_id=:pid WHERE store=:store AND sku=:sku'),dict(pid=pid,store=r['store'],sku=r['sku']))
            stats['inserted']+=1
            stats['inserted_'+r['store']]+=1

def run(a):
    eng=engine_from_env(); stats=defaultdict(int)
    plan,stores,_=load_plan('data/nagumo_config.json',selected_stores=a.stores.split(','))
    stores.sort(key=lambda s:(s.code not in GUARULHOS,ALL_STORES.index(s.code)))
    budget=Budget(a.minutes*60); connector=NagumoConnector(plan); connector.budget=budget; ready=False
    try:
        with eng.begin() as c:
            for ddl in RECOVERY_DDL+DDL: c.execute(text(ddl))
            ready=True
            # Respect a persistent circuit breaker from the primary scraper too.
            if c.execute(text("SELECT EXISTS(SELECT 1 FROM scraper_v4_blocks WHERE source='nagumo') OR EXISTS(SELECT 1 FROM image_recovery_discovery_control WHERE key='nagumo' AND until_at>now())")).scalar_one():
                stats['blocked']=True; return
            for store in stores:
                ids=c.execute(text('SELECT id FROM lojas_externas WHERE codigo_externo::text=:store AND ativo IS TRUE'),{'store':store.code}).scalars().all()
                if len(ids)!=1: stats['unmapped_store']+=1; continue
                params=dict(store=store.code,sid=ids[0],limit=a.seed_limit)
                stats['queued_search']+=c.execute(text(SEED),params).rowcount
                stats['queued_category']+=c.execute(text(SEED_CATS),params).rowcount
                # Import only fresh, unambiguous observations that the primary did not publish.
                stage=c.execute(text('''WITH candidates AS (SELECT s.*,count(*) OVER(PARTITION BY lower(trim(s.name))) AS n,
                  count(*) OVER(PARTITION BY coalesce(a.catalog_key,'sku:'||s.sku)) AS canonical_n,
                  CASE WHEN e.checked_at IS NOT NULL THEN 'VERIFIED' WHEN o.checked_at IS NOT NULL THEN 'SESSION' END AS assoc
                  FROM scraper_v4_prices s LEFT JOIN scraper_v5_aliases a ON a.source=s.source AND a.sku=s.sku
                  LEFT JOIN scraper_v51_price_evidence e ON e.source=s.source AND e.store=s.store AND e.sku=s.sku AND e.checked_at=s.checked_at
                  LEFT JOIN scraper_v52_session_observations o ON o.source=s.source AND o.store=s.store AND o.sku=s.sku AND o.checked_at=s.checked_at
                  WHERE s.source='nagumo' AND s.store=:store)
                  SELECT s.* FROM candidates s WHERE s.n=1 AND s.canonical_n=1 AND s.available AND s.price>0
                  AND s.checked_at BETWEEN now()-interval '24 hours' AND now() AND s.assoc IS NOT NULL
                  AND length(trim(s.name)) BETWEEN 1 AND 500
                  AND NOT EXISTS(SELECT 1 FROM produtos p WHERE p.loja_externa_id=:sid AND lower(trim(p.nome_produto))=lower(trim(s.name)))
                  AND NOT EXISTS(SELECT 1 FROM scraper_v52_publication p WHERE p.source=s.source AND p.store=s.store AND p.sku=s.sku)
                  AND NOT EXISTS(SELECT 1 FROM image_recovery_discovered d WHERE d.store=s.store AND d.sku=s.sku AND d.observed_at>=s.checked_at)
                  ORDER BY s.checked_at DESC LIMIT 1000'''),params).mappings().all()
                for x in stage:
                    c.execute(text(SAVE),dict(store=store.code,sku=x['sku'],name=x['name'],price=x['price'],ean=gtin(x['ean']),image=x['image_url'] if safe_url(x['image_url']) else None,association=x['assoc']))
                    c.execute(text("UPDATE image_recovery_discovered SET observed_at=:at WHERE store=:store AND sku=:sku AND product_id IS NULL"),dict(at=x['checked_at'],store=store.code,sku=x['sku']))
                stats['reused_staging']+=len(stage)
        if busy(eng): stats['primary_busy']=True; return
        # Round robin across branches; category pages are efficient (up to 40 items).
        # Work in per-store batches to avoid opening a new browser for every product.
        count=0; per_store=max(1,a.requests//len(stores)); previous_pages={}
        for store in stores:
            if count>=a.requests or budget.expired(): break
            if busy(eng): stats['primary_busy']=True; break
            with eng.connect() as c:
                tasks=c.execute(text('''SELECT * FROM image_recovery_discovery_queue WHERE store=:store AND next_at<=now()
                AND (status IN ('PENDING','PARTIAL','NOT_FOUND','UNCONFIRMED','UNAVAILABLE','RETRY','DONE') OR (status='FOUND' AND NOT EXISTS(SELECT 1 FROM image_recovery_discovered d WHERE d.store=image_recovery_discovery_queue.store AND d.sku=image_recovery_discovery_queue.target AND (d.product_id IS NOT NULL OR d.observed_at>now()-interval '24 hours'))))
                AND (kind='category' OR :search)
                ORDER BY CASE WHEN kind='category' THEN 0 ELSE 1 END,attempts ASC,priority DESC,target LIMIT :n'''),dict(store=store.code,n=per_store,search=a.search)).mappings().all()
            for t in tasks:
                if count>=a.requests or budget.expired(): break
                if busy(eng): stats['primary_busy']=True; break
                # Avoid repeated name lookups once the main scraper has filled the gap.
                with eng.connect() as c:
                    exists=c.execute(text('''SELECT EXISTS(SELECT 1 FROM produtos p JOIN lojas_externas l ON l.id=p.loja_externa_id
                    WHERE l.codigo_externo::text=:store AND lower(trim(p.nome_produto))=lower(trim(:name)))'''),dict(store=t['store'],name=t['name'])).scalar_one() if t['kind']=='search' else False
                if exists:
                    with eng.begin() as c: set_status(c,t,'EXISTS')
                    continue
                try:
                    if connector.selected!=store.code: connector._select(store)
                    offset=t['cursor']; params={'start':offset,'sz':40}
                    params['q' if t['kind']=='search' else 'cgid']=t['name'] if t['kind']=='search' else t['target']
                    count+=1; stats['requests']+=1
                    data=connector._get(PREFIX+'Search-UpdateGrid',params)
                    evidence=catalog_store_evidence(data,store.code)
                    category=t['target'] if t['kind']=='category' else (data.get('cgid') or (data.get('productSearch') or {}).get('cgid') or parse_qs(str(data.get('queryString','')).lstrip('?')).get('cgid',[''])[0])
                    echoed=query_echo(data,t['name']) if t['kind']=='search' else True
                    page=parse_page(data,store.code,category,offset,40)
                    matches=select_matches(page,t['kind'],t['target'],t['name'])
                    if t['kind']=='search' and not echoed and not matches:
                        # Repeated identical result sets for distinct terms indicate ignored q.
                        fingerprint=tuple(p.sku for p in page.products)
                        key=(store.code,offset)
                        if fingerprint and previous_pages.get(key)==fingerprint: raise InvalidSource('Possivel busca q ignorada; coleta suspensa')
                        previous_pages[key]=fingerprint
                    association='VERIFIED' if evidence else 'SESSION'
                    with eng.begin() as c:
                        for p in matches:
                            if not p.available: continue
                            if p.price==99999 or p.price>1000: stats['new_suspect_prices']+=1
                            c.execute(text(SAVE),dict(store=store.code,sku=p.sku,name=p.name,price=p.price,ean=gtin(p.ean),image=p.image_url if safe_url(p.image_url) else None,association=association))
                            stats['observations']+=1
                        if t['kind']=='category':
                            for child in children(data,t['target']):
                                c.execute(text('''INSERT INTO image_recovery_discovery_queue(store,kind,target,name,priority) SELECT :store,'category',:id,:id,100 WHERE (SELECT count(*) FROM image_recovery_discovery_queue q WHERE q.store=:store AND q.kind='category')<512 AND NOT EXISTS(SELECT 1 FROM scraper_v52_categories x JOIN scraper_v4_tasks t ON t.source=x.source AND t.store=x.store AND t.category=x.path WHERE x.source='nagumo' AND x.store=:store AND x.category_id=:id AND (t.status IN ('DONE','LIMIT'))) ON CONFLICT DO NOTHING'''),dict(store=store.code,id=child))
                        if t['kind']=='search' and matches:
                            status='FOUND' if any(p.available for p in matches) else 'UNAVAILABLE'
                            set_status(c,t,status,days=7 if status=='UNAVAILABLE' else 1)
                        elif page.next_cursor is None:
                            set_status(c,t,'DONE' if t['kind']=='category' else ('NOT_FOUND' if echoed else 'UNCONFIRMED'),days=30)
                        elif int(page.next_cursor)>999 or int(page.next_cursor)<=offset:
                            set_status(c,t,'LIMIT')
                        else: set_status(c,t,'PARTIAL',cursor=int(page.next_cursor))
                    stats['pages_'+store.code]+=1
                except AccessDenied:
                    with eng.begin() as c:
                        c.execute(text("INSERT INTO image_recovery_discovery_control(key,until_at) VALUES('nagumo',now()+interval '1 day') ON CONFLICT(key) DO UPDATE SET until_at=excluded.until_at"))
                        set_status(c,t,'RETRY',cursor=t['cursor'],days=1,error='HTTP access denied/rate limited')
                    stats['blocked']=True; break
                except InvalidSource as exc:
                    with eng.begin() as c: set_status(c,t,'RETRY',cursor=t['cursor'],days=1,error=str(exc)[:300])
                    stats['unsupported']=True; break
                except TemporaryFailure:
                    with eng.begin() as c: set_status(c,t,'RETRY',cursor=t['cursor'],days=1,error='Temporary failure')
                    stats['temporary_failure']=True; break
            if any(stats[k] for k in ('blocked','unsupported','temporary_failure','primary_busy')): break
    except BudgetExpired: stats['time_budget']=True
    finally:
        try:
            try: connector.close()
            finally:
                if a.apply and ready: publication(eng,a.allow_session,stats)
        finally:
            with open('discovery-report.json','w') as f: json.dump(stats,f,indent=2)
            print(json.dumps(stats,indent=2)); eng.dispose()

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--stores',default=','.join(ALL_STORES)); p.add_argument('--requests',type=int,default=160); p.add_argument('--seed-limit',type=int,default=1000); p.add_argument('--minutes',type=int,default=30); p.add_argument('--search',action='store_true'); p.add_argument('--apply',action='store_true'); p.add_argument('--allow-session',action='store_true'); a=p.parse_args(); a.requests=max(0,min(a.requests,1000)); a.seed_limit=max(0,min(a.seed_limit,5000)); a.minutes=max(1,min(a.minutes,60)); run(a)
