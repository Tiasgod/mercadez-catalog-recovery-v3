"""Persistent targeted catalog enrichment and price repair, separate from V5.2."""
import argparse
import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs
from sqlalchemy import text, bindparam
from recovery import engine_from_env, gtin, safe_url, LOCK, MAP, DDL as RECOVERY_DDL
from discovery import busy, query_echo, DDL as DISCOVERY_DDL
from connectors.nagumo import NagumoConnector, PREFIX
from connectors.base import AccessDenied, InvalidSource, TemporaryFailure
from core.source_plan import load_plan
from core.budget import Budget, BudgetExpired
from validators.store import catalog_store_evidence
from parsers.nagumo import extract_images

DDL = [
    '''CREATE TABLE IF NOT EXISTS image_recovery_quality_queue (
        kind text NOT NULL, target text NOT NULL, product_id integer NOT NULL,
        store text NOT NULL, sku text, name text NOT NULL, old_price numeric(12,2),
        old_updated timestamptz, status text NOT NULL DEFAULT 'PENDING',
        cursor integer NOT NULL DEFAULT 0, attempts integer NOT NULL DEFAULT 0,
        next_at timestamptz NOT NULL DEFAULT now(), reason text,
        PRIMARY KEY(kind,target))''',
    '''CREATE TABLE IF NOT EXISTS image_recovery_quality_observations (
        kind text NOT NULL,target text NOT NULL,product_id integer NOT NULL,
        store text NOT NULL,sku text NOT NULL,name text NOT NULL,price numeric(12,2),
        image_url text,gtin varchar(14),association text NOT NULL,
        old_price numeric(12,2),old_updated timestamptz,observed_at timestamptz NOT NULL DEFAULT now(),
        published_at timestamptz,PRIMARY KEY(kind,target))''',
    '''CREATE TABLE IF NOT EXISTS image_recovery_price_audit (
        product_id integer PRIMARY KEY REFERENCES produtos(id) ON DELETE CASCADE,
        suspected_price numeric(12,2),status text NOT NULL,reason text NOT NULL,
        checked_at timestamptz NOT NULL DEFAULT now(),confirmed_price numeric(12,2),
        association text)''',
    '''CREATE TABLE IF NOT EXISTS image_recovery_price_corrections (id bigserial PRIMARY KEY,product_id integer NOT NULL,store text NOT NULL,sku text NOT NULL,old_price numeric(12,2),new_price numeric(12,2) NOT NULL,association text NOT NULL,observed_at timestamptz NOT NULL,corrected_at timestamptz NOT NULL DEFAULT now())''',
    '''CREATE INDEX IF NOT EXISTS ix_ir_quality_due ON image_recovery_quality_queue(kind,next_at,status)''',
    '''CREATE OR REPLACE VIEW image_recovery_price_review AS
        SELECT p.id AS product_id,p.loja_externa_id,p.nome_produto,p.preco,
        CASE WHEN p.preco IS NULL OR p.preco<=0 OR p.preco=99999 THEN 'INVALID'
             WHEN a.suspected_price IS NOT DISTINCT FROM p.preco AND a.status IN ('PENDING','UNCONFIRMED','UNAVAILABLE','CONFLICT') THEN 'REVIEW'
             WHEN p.preco>1000 AND NOT (coalesce(a.status,'')='CONFIRMED' AND a.confirmed_price=p.preco AND a.checked_at>now()-interval '7 days') THEN 'REVIEW'
             ELSE 'OK' END AS status
        FROM produtos p LEFT JOIN image_recovery_price_audit a ON a.product_id=p.id'''
]

# Compare prices only across exact names, with unique records in each branch.
# A statistical outlier is a candidate for investigation, never a replacement price.
SUSPECTS = '''WITH per_store AS (
 SELECT lower(trim(nome_produto)) AS norm,loja_externa_id,min(preco) AS price
 FROM produtos WHERE ativo IS TRUE AND origem='EXTERNO' AND preco>0 AND preco<=1000
 GROUP BY 1,2 HAVING count(*)=1
), reference AS (
 SELECT norm,percentile_cont(0.5) WITHIN GROUP(ORDER BY price) AS median,count(*) AS branches
 FROM per_store GROUP BY norm HAVING count(*)>=4
)
SELECT p.id,p.nome_produto,p.preco,p.atualizado_em,l.codigo_externo::text AS store,
 CASE WHEN p.preco IS NULL OR p.preco<=0 THEN 'invalid'
 WHEN p.preco=99999 THEN 'sentinel' WHEN p.preco>1000 THEN 'high' ELSE 'outlier' END AS reason
FROM produtos p JOIN lojas_externas l ON l.id=p.loja_externa_id AND l.ativo IS TRUE
LEFT JOIN reference r ON r.norm=lower(trim(p.nome_produto))
WHERE p.ativo IS TRUE AND p.origem='EXTERNO' AND l.codigo_externo IS NOT NULL
AND (p.preco IS NULL OR p.preco<=0 OR p.preco>1000 OR
(r.branches>=4 AND p.preco>r.median*5 AND p.preco-r.median>=50))
ORDER BY CASE WHEN p.preco=99999 THEN 0 WHEN p.preco IS NULL OR p.preco<=0 THEN 1 WHEN p.preco>1000 THEN 2 ELSE 3 END,p.id'''

SEED = '''INSERT INTO image_recovery_quality_queue(kind,target,product_id,store,sku,name,old_price,old_updated,reason)
 VALUES(:kind,:target,:pid,:store,:sku,:name,:old,:updated,:reason)
 ON CONFLICT(kind,target) DO UPDATE SET product_id=excluded.product_id,store=excluded.store,sku=excluded.sku,
 name=excluded.name,old_price=excluded.old_price,old_updated=excluded.old_updated,reason=excluded.reason,
 status='PENDING',cursor=0,next_at=now()
 WHERE (image_recovery_quality_queue.kind='price' AND
 (image_recovery_quality_queue.old_price IS DISTINCT FROM excluded.old_price
 OR image_recovery_quality_queue.sku IS DISTINCT FROM excluded.sku OR image_recovery_quality_queue.status='STALE'))
 OR (image_recovery_quality_queue.kind='enrich' AND excluded.reason='image' AND (image_recovery_quality_queue.reason<>'image' OR image_recovery_quality_queue.status='CONFIRMED'))'''

OBSERVE = '''INSERT INTO image_recovery_quality_observations(kind,target,product_id,store,sku,name,price,image_url,gtin,association,old_price,old_updated)
 VALUES(:kind,:target,:pid,:store,:sku,:name,:price,:image,:gtin,:association,:old,:updated)
 ON CONFLICT(kind,target) DO UPDATE SET product_id=excluded.product_id,store=excluded.store,sku=excluded.sku,name=excluded.name,
 price=excluded.price,image_url=excluded.image_url,gtin=excluded.gtin,association=excluded.association,
 old_price=excluded.old_price,old_updated=excluded.old_updated,observed_at=now(),published_at=NULL'''


def norm(s):
    return str(s or '').strip().lower()


def valid_price(value):
    try:
        p=Decimal(str(value))
        return p if p.is_finite() and 0<p<=Decimal('99999999.99') and p!=Decimal('99999') and p==p.quantize(Decimal('.01')) else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def identity(item):
    return str(item.get('productID') or item.get('productId') or item.get('id') or '').strip()


def exact_match(items, name, sku):
    matches=[x for x in items if isinstance(x,dict) and norm(x.get('productName'))==norm(name) and identity(x)]
    if sku:
        matches=[x for x in matches if identity(x)==sku]
    # Multiple rows even with the same SKU may have conflicting prices/images.
    return matches[0] if len(matches)==1 else None


def extract_barcode(item):
    codes={g for k in ('ean','EAN','gtin','GTIN','upc','UPC','gtin8','gtin12','gtin13','gtin14') if (g:=gtin(item.get(k)))}
    return next(iter(codes)) if len(codes)==1 else None


def price_from_item(item):
    available=item.get('available')
    if not isinstance(available,bool): available=item.get('isAvailable')
    if available is not True: return None
    try: return valid_price(item['price']['sales']['value'])
    except (KeyError,TypeError): return None


def mark(c,t,status,cursor=0,days=1):
    c.execute(text('''UPDATE image_recovery_quality_queue SET status=:s,cursor=:cursor,
     attempts=attempts+1,next_at=now()+make_interval(days=>:days) WHERE kind=:kind AND target=:target'''),
              dict(s=status,cursor=cursor,days=days,kind=t['kind'],target=t['target']))


def seed(engine,stats,limit,allow_session=False):
    with engine.begin() as c:
        for ddl in RECOVERY_DDL+DISCOVERY_DDL+DDL: c.execute(text(ddl))
        # Known mappings by publication or unique full name in the same branch.
        mapped=c.execute(text(MAP)).mappings().all()
        by_id={r['id']:r for r in mapped}
        # Products discovered by this independent scraper have their own SKU link.
        for r in c.execute(text('''SELECT p.id,d.sku,d.store,d.name,d.ean,p.imagem_url,
          d.image_url AS staging_image,NULL AS catalog_image,NULL AS gtin
          FROM image_recovery_discovered d JOIN produtos p ON p.id=d.product_id
          WHERE NOT d.conflict AND p.ativo IS TRUE AND lower(trim(p.nome_produto))=lower(trim(d.name))''')).mappings():
            by_id.setdefault(r['id'],r)
        suspects=c.execute(text(SUSPECTS)).mappings().all()
        stats['suspects']=len(suspects)
        active_ids={str(r['id']) for r in suspects}
        obsolete=[{'target':k} for k in c.execute(text("SELECT target FROM image_recovery_quality_queue WHERE kind='price' AND status<>'STALE'")).scalars() if k not in active_ids]
        if obsolete: c.execute(text("UPDATE image_recovery_quality_queue SET status='STALE' WHERE kind='price' AND target=:target"),obsolete)
        # Set-based seed and audit. Do not reset a still-valid confirmed high price.
        price_rows=[]
        for r in suspects:
            m=by_id.get(r['id'])
            sku=m['sku'] if m and str(m['store'])==r['store'] else None
            price_rows.append(dict(kind='price',target=str(r['id']),pid=r['id'],store=r['store'],sku=sku,name=r['nome_produto'],old=r['preco'],updated=r['atualizado_em'],reason=r['reason']))
        if price_rows:
            c.execute(text(SEED),price_rows)
            c.execute(text('''INSERT INTO image_recovery_price_audit(product_id,suspected_price,status,reason)
            VALUES(:pid,:old,'PENDING',:reason) ON CONFLICT(product_id) DO UPDATE SET suspected_price=excluded.suspected_price,
            status='PENDING',reason=excluded.reason,checked_at=now(),confirmed_price=NULL,association=NULL
            WHERE image_recovery_price_audit.suspected_price IS DISTINCT FROM excluded.suspected_price'''),price_rows)
        # Reuse fresh observations of the primary scraper with evidence tied to the exact timestamp.
        # Do not call the source again when the needed correction is already known.
        staged=c.execute(text('''INSERT INTO image_recovery_quality_observations(kind,target,product_id,store,sku,name,price,image_url,gtin,association,old_price,old_updated,observed_at)
         SELECT q.kind,q.target,q.product_id,q.store,q.sku,q.name,s.price,s.image_url,NULL,
          CASE WHEN e.checked_at IS NOT NULL THEN 'VERIFIED' ELSE 'SESSION' END,p.preco,p.atualizado_em,s.checked_at
         FROM image_recovery_quality_queue q JOIN produtos p ON p.id=q.product_id
         JOIN lojas_externas l ON l.id=p.loja_externa_id AND l.codigo_externo::text=q.store AND l.ativo
         JOIN scraper_v4_prices s ON s.source='nagumo' AND s.store=q.store AND s.sku=q.sku
         LEFT JOIN scraper_v51_price_evidence e ON e.source=s.source AND e.store=s.store AND e.sku=s.sku AND e.checked_at=s.checked_at
         LEFT JOIN scraper_v52_session_observations x ON x.source=s.source AND x.store=s.store AND x.sku=s.sku AND x.checked_at=s.checked_at
         WHERE q.kind='price' AND q.status<>'STALE' AND q.next_at<=now() AND p.ativo AND p.origem='EXTERNO'
         AND p.preco IS NOT DISTINCT FROM q.old_price AND lower(trim(s.name))=lower(trim(p.nome_produto))
         AND s.available IS TRUE AND s.price>0 AND s.price<>99999
         AND s.checked_at BETWEEN now()-interval '24 hours' AND now()
         AND (s.price=p.preco OR p.atualizado_em IS NULL OR s.checked_at>=p.atualizado_em)
         AND (e.checked_at IS NOT NULL OR (:session AND x.checked_at IS NOT NULL))
         ON CONFLICT(kind,target) DO UPDATE SET price=excluded.price,image_url=excluded.image_url,association=excluded.association,
          old_price=excluded.old_price,old_updated=excluded.old_updated,observed_at=excluded.observed_at,published_at=NULL,
          sku=excluded.sku,name=excluded.name,store=excluded.store,product_id=excluded.product_id
         WHERE excluded.observed_at>image_recovery_quality_observations.observed_at'''),{'session':allow_session})
        stats['reused_price_observations']=staged.rowcount
        # Prioritize missing/broken pictures, then enrich one representative per known SKU.
        missing=c.execute(text('''SELECT p.id,p.nome_produto,p.preco,p.atualizado_em,l.codigo_externo::text AS store
         FROM produtos p JOIN lojas_externas l ON l.id=p.loja_externa_id AND l.ativo IS TRUE
         LEFT JOIN image_recovery_audit a ON a.url=trim(p.imagem_url)
         WHERE p.ativo IS TRUE AND p.origem='EXTERNO' AND l.codigo_externo IS NOT NULL
         AND (nullif(trim(p.imagem_url),'') IS NULL OR p.imagem_url NOT LIKE 'https://ngostpubprd001.blob.core.windows.net/%' OR a.status IN ('missing','invalid_content','invalid_format'))
         ORDER BY p.id''')).mappings().all()
        tasks={}
        # If a known SKU exists, use it once across branches. Otherwise do not invent one;
        # keep per-product candidates so only the exact observed name/branch is linked.
        for r in missing:
            m=by_id.get(r['id']); sku=m['sku'] if m else None
            key='sku:'+sku if sku else 'product:'+str(r['id'])
            tasks.setdefault(key,dict(kind='enrich',target=key,pid=r['id'],store=r['store'],sku=sku,name=r['nome_produto'],old=r['preco'],updated=r['atualizado_em'],reason='image'))
        have=set(c.execute(text('SELECT sku FROM image_recovery_barcodes_valid')).scalars())
        queued=set(c.execute(text("SELECT target FROM image_recovery_quality_queue WHERE kind='enrich'")).scalars())
        fresh_count=0
        for r in by_id.values():
            if fresh_count>=limit: break
            if r['sku'] in have or gtin(r['ean']) or gtin(r['gtin']): continue
            key='sku:'+r['sku']
            if key in queued or key in tasks: continue
            fresh_count+=1
            tasks.setdefault(key,dict(kind='enrich',target=key,pid=r['id'],store=r['store'],sku=r['sku'],name=r.get('nome_produto') or r['name'],old=None,updated=None,reason='barcode'))
        if tasks: c.execute(text(SEED),list(tasks.values()))
        stats['enrichment_candidates']=len(tasks)


def publish(engine, allow_session, stats):
    # Fresh observations only, price snapshot compare-and-swap and shared lock.
    # Price correction never changes name, images, stock or existing historical rows.
    with engine.begin() as c:
        if not c.execute(text('SELECT pg_try_advisory_xact_lock(:k)'),{'k':LOCK}).scalar_one():
            stats['publication_deferred']=True; return
        c.execute(text("SET LOCAL lock_timeout='5s'"))
        c.execute(text("SET LOCAL statement_timeout='90s'"))
        rows=c.execute(text('''SELECT * FROM image_recovery_quality_observations
          WHERE kind='price' AND published_at IS NULL AND price IS NOT NULL
          AND observed_at BETWEEN now()-interval '24 hours' AND now()
          AND (association='VERIFIED' OR (:session AND association='SESSION')) ORDER BY observed_at LIMIT 1000'''),{'session':allow_session}).mappings().all()
        for row in rows:
            r=dict(row)
            if not valid_price(r['price']): continue
            # A specific SKU is required for session-only evidence. Verified name-only
            # lookups still require a unique exact production name in that store.
            result=c.execute(text('''SELECT p.id,p.preco FROM produtos p JOIN lojas_externas l ON l.id=p.loja_externa_id
              WHERE p.id=:product_id AND l.codigo_externo::text=:store AND p.ativo IS TRUE AND l.ativo IS TRUE
              AND p.origem='EXTERNO' AND lower(trim(p.nome_produto))=lower(trim(:name))
              AND (SELECT count(*) FROM lojas_externas z WHERE z.codigo_externo::text=:store AND z.ativo)=1
              AND NOT EXISTS(SELECT 1 FROM scraper_v52_publication z WHERE z.source='nagumo' AND z.product_id=p.id AND (z.store<>:store OR z.sku<>:sku))
              AND p.preco IS NOT DISTINCT FROM :old_price AND p.atualizado_em IS NOT DISTINCT FROM :old_updated
              AND (SELECT count(*) FROM produtos x WHERE x.loja_externa_id=p.loja_externa_id AND lower(trim(x.nome_produto))=lower(trim(p.nome_produto)))=1
              FOR UPDATE OF p'''),r).mappings().first()
            if not result:
                stats['stale_or_ambiguous']+=1; continue
            if result['preco']!=r['price']:
                c.execute(text('UPDATE produtos SET preco=:price,atualizado_em=now() WHERE id=:product_id'),r)
                c.execute(text('INSERT INTO historico_precos(produto_id,preco,registrado_em) VALUES(:product_id,:price,now())'),r)
                c.execute(text('''INSERT INTO image_recovery_price_corrections(product_id,store,sku,old_price,new_price,association,observed_at) VALUES(:product_id,:store,:sku,:old_price,:price,:association,:observed_at)'''),r)
                stats['prices_corrected']+=1; stats['corrected_'+r['store']]+=1
            else: stats['prices_confirmed']+=1
            c.execute(text('''UPDATE image_recovery_price_audit SET suspected_price=:price,confirmed_price=:price,
             status='CONFIRMED',association=:association,checked_at=now() WHERE product_id=:product_id'''),r)
            c.execute(text('UPDATE image_recovery_quality_observations SET published_at=now() WHERE kind=:kind AND target=:target'),r)
            # Legitimately expensive values revalidated weekly. A corrected outlier may be requeued if it returns.
            c.execute(text('''UPDATE image_recovery_quality_queue SET status='CONFIRMED',cursor=0,next_at=now()+interval '7 days',
             old_price=:price,old_updated=(SELECT atualizado_em FROM produtos WHERE id=:product_id) WHERE kind=:kind AND target=:target'''),r)


def run(args):
    eng=engine_from_env(); stats=defaultdict(int); budget=Budget(args.minutes*60); connector=None; ready=False
    try:
        seed(eng,stats,args.enrich_seed,args.allow_session); ready=True
        if not args.search: return
        plan,stores,_=load_plan('data/nagumo_config.json',selected_stores=args.stores.split(','))
        stores={s.code:s for s in stores}; connector=NagumoConnector(plan); connector.budget=budget
        with eng.connect() as c:
            blocked=c.execute(text("SELECT EXISTS(SELECT 1 FROM scraper_v4_blocks WHERE source='nagumo') OR EXISTS(SELECT 1 FROM image_recovery_discovery_control WHERE key='nagumo' AND until_at>now())")).scalar_one()
            tasks=c.execute(text('''SELECT * FROM image_recovery_quality_queue WHERE next_at<=now()
              AND status<>'STALE' AND (status<>'CONFIRMED' OR kind='price')
              AND NOT EXISTS(SELECT 1 FROM image_recovery_quality_observations o WHERE o.kind=image_recovery_quality_queue.kind AND o.target=image_recovery_quality_queue.target AND o.kind='price' AND o.published_at IS NULL AND o.observed_at>now()-interval '24 hours' AND o.old_price IS NOT DISTINCT FROM image_recovery_quality_queue.old_price)
              AND store IN :stores AND (NOT :images_only OR (kind='enrich' AND reason='image')) ORDER BY CASE WHEN kind='price' AND reason='sentinel' THEN 0 WHEN kind='price' THEN 1 WHEN reason='image' THEN 2 ELSE 3 END,
              attempts,store,target LIMIT :n''').bindparams(bindparam('stores',expanding=True)),{'stores':list(stores),'n':args.requests,'images_only':args.images_only}).mappings().all()
        if blocked: stats['blocked']=True; return
        previous_pages={}
        for t in tasks:
            if budget.expired() or busy(eng): stats['deferred']=True; break
            # A previously flagged product might have been repaired by V5.2 already.
            if t['kind']=='price':
                with eng.connect() as c:
                    snapshot=c.execute(text('SELECT preco,atualizado_em FROM produtos WHERE id=:pid AND ativo IS TRUE'),{'pid':t['product_id']}).first()
                if not snapshot or snapshot[0]!=t['old_price']:
                    with eng.begin() as c: mark(c,t,'STALE',days=1)
                    continue
            else:
                snapshot=None
                with eng.connect() as c:
                    needed=c.execute(text("SELECT EXISTS(SELECT 1 FROM produtos p LEFT JOIN image_recovery_audit a ON a.url=trim(p.imagem_url) WHERE p.id=:pid AND p.ativo AND ((:reason='image' AND (nullif(trim(p.imagem_url),'') IS NULL OR a.status IN ('missing','invalid_content','invalid_format'))) OR (:reason='barcode' AND NOT EXISTS(SELECT 1 FROM image_recovery_barcodes_valid b WHERE b.produto_id=p.id))))"),{'pid':t['product_id'],'reason':t['reason']}).scalar_one()
                if not needed:
                    with eng.begin() as c: mark(c,t,'CONFIRMED',days=30)
                    continue
            try:
                if connector.selected!=t['store']: connector._select(stores[t['store']])
                offset=t['cursor']; data=connector._get(PREFIX+'Search-UpdateGrid',{'q':t['name'],'start':offset,'sz':40})
                stats['requests']+=1; stats['requests_'+t['store']]+=1
                evidence=catalog_store_evidence(data,t['store']); echoed=query_echo(data,t['name'])
                items=data.get('productsSearchResult')
                if not isinstance(items,list) or len(items)>40: raise InvalidSource('Formato de busca inesperado')
                match=exact_match(items,t['name'],t['sku'])
                if not echoed and not match:
                    fp=tuple(identity(x) for x in items if isinstance(x,dict))
                    key=(t['store'],offset)
                    if fp and previous_pages.get(key)==fp: raise InvalidSource('Busca q possivelmente ignorada')
                    previous_pages[key]=fp
                # Without known SKU require explicit echoed search and a complete single page.
                if match and not t['sku'] and (not echoed or offset!=0 or len(items)==40): match=None
                if not match:
                    with eng.begin() as c:
                        if t['sku'] and len(items)==40 and offset+40<=999: mark(c,t,'PARTIAL',offset+40,0)
                        else:
                            mark(c,t,'UNCONFIRMED',days=7)
                            if t['kind']=='price': c.execute(text("UPDATE image_recovery_price_audit SET status='UNCONFIRMED',checked_at=now() WHERE product_id=:pid AND suspected_price IS NOT DISTINCT FROM :old"),{'pid':t['product_id'],'old':t['old_price']})
                    continue
                association='VERIFIED' if evidence else 'SESSION'
                price=price_from_item(match); images=[u for u in extract_images(match) if safe_url(u)]; image=next(iter(images),None); code=extract_barcode(match)
                # Price can only be repaired with explicit branch evidence or opt-in session + known SKU.
                if t['kind']=='price' and (not price or (association=='SESSION' and (not args.allow_session or not t['sku']))):
                    with eng.begin() as c:
                        mark(c,t,'UNCONFIRMED',days=1)
                        c.execute(text("UPDATE image_recovery_price_audit SET status='UNCONFIRMED',checked_at=now() WHERE product_id=:pid AND suspected_price IS NOT DISTINCT FROM :old"),{'pid':t['product_id'],'old':t['old_price']})
                    stats['price_unconfirmed']+=1; continue
                if t['kind']=='enrich' and not image and not code:
                    with eng.begin() as c: mark(c,t,'UNCONFIRMED',days=7)
                    continue
                params=dict(kind=t['kind'],target=t['target'],pid=t['product_id'],store=t['store'],sku=identity(match),name=t['name'],price=price,image=image,gtin=code,association=association,old=t['old_price'],updated=snapshot[1] if snapshot else None)
                with eng.begin() as c:
                    c.execute(text(OBSERVE),params)
                    if images and (t['sku'] or association=='VERIFIED'):
                        c.execute(text('''INSERT INTO image_recovery_image_candidates(product_id,sku,name,store,url) VALUES(:pid,:sku,:name,:store,:url) ON CONFLICT(product_id,sku,url) DO UPDATE SET observed_at=now()'''),[dict(pid=t['product_id'],sku=identity(match),name=t['name'],store=t['store'],url=u) for u in images])
                        stats['image_urls_found']+=len(images)
                    mark(c,t,'FOUND',days=1 if t['kind']=='price' or t['reason']=='image' else 30)
                stats['observations']+=1
            except AccessDenied:
                with eng.begin() as c:
                    c.execute(text("INSERT INTO image_recovery_discovery_control(key,until_at) VALUES('nagumo',now()+interval '1 day') ON CONFLICT(key) DO UPDATE SET until_at=excluded.until_at")); mark(c,t,'RETRY',t['cursor'])
                stats['blocked']=True; break
            except (InvalidSource,TemporaryFailure):
                with eng.begin() as c: mark(c,t,'RETRY',t['cursor'])
                stats['source_error']=True; break
    except BudgetExpired: stats['time_budget']=True
    finally:
        try:
            try:
                if connector: connector.close()
            finally:
                if args.apply and ready: publish(eng,args.allow_session,stats)
        finally:
            with open('quality-report.json','w') as f: json.dump(stats,f,indent=2)
            print(json.dumps(stats,indent=2)); eng.dispose()

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--apply',action='store_true'); p.add_argument('--images-only',action='store_true'); p.add_argument('--search',action='store_true'); p.add_argument('--allow-session',action='store_true'); p.add_argument('--requests',type=int,default=80); p.add_argument('--minutes',type=int,default=25); p.add_argument('--enrich-seed',type=int,default=2000); p.add_argument('--stores',default='22,45,27,23,30,39,52,41,42,49,51,55,56,57,61'); a=p.parse_args(); a.requests=max(0,min(500,a.requests)); a.minutes=max(1,min(60,a.minutes)); a.enrich_seed=max(0,min(10000,a.enrich_seed)); run(a)
