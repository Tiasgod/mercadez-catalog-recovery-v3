import argparse, io, json, os, time
from collections import defaultdict
from urllib.parse import urlsplit
import httpx
from PIL import Image
from sqlalchemy import create_engine, text
from dotenv import load_dotenv

HOST = 'ngostpubprd001.blob.core.windows.net'
LOCK = 724193801

def gtin(value):
    s = str(value or '').strip()
    if len(s) not in (8,12,13,14) or not s.isascii() or not s.isdigit() or len(set(s)) == 1:
        return None
    return s.zfill(14) if (sum(int(c)*(3 if i%2==0 else 1) for i,c in enumerate(reversed(s[:-1])))+int(s[-1]))%10==0 else None

def safe_url(value):
    try:
        u = urlsplit((value or '').strip())
        return isinstance(value,str) and value==value.strip() and not any(x.isspace() for x in value) and u.scheme=='https' and u.hostname==HOST and u.port in (None,443) and not u.username and not u.password and len(value)<=2048 and not any(x in u.path.lower() for x in ('placeholder','noimage','no-image','meunagumo.png'))
    except (ValueError, TypeError, AttributeError):
        return False

def check_image(client, url):
    if not safe_url(url): return 'invalid_format'
    try:
        with client.stream('GET',url) as r:
            if r.status_code in (404,410): return 'missing'
            if r.status_code in (401,403,429): return 'blocked'
            if r.status_code != 200: return 'temporary'
            if not r.headers.get('content-type','').lower().startswith('image/'): return 'invalid_content'
            data=bytearray()
            for chunk in r.iter_bytes():
                data.extend(chunk)
                if len(data)>5_000_000: return 'too_large'
        with Image.open(io.BytesIO(data)) as im:
            if im.width<50 or im.height<50 or im.width*im.height>25_000_000: return 'invalid_content'
            im.verify()
        with Image.open(io.BytesIO(data)) as im: im.load()
        return 'valid'
    except httpx.HTTPError: return 'temporary'
    except (OSError,ValueError,Image.DecompressionBombError): return 'invalid_content'

DDL = [
'''CREATE TABLE IF NOT EXISTS image_recovery_image_candidates (product_id integer NOT NULL, sku text NOT NULL, name text NOT NULL, store text NOT NULL, url text NOT NULL, observed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(product_id,sku,url))''',
'''CREATE TABLE IF NOT EXISTS image_recovery_image_corrections (id bigserial PRIMARY KEY, product_id integer NOT NULL, old_url text, new_url text NOT NULL, corrected_at timestamptz NOT NULL DEFAULT now())''',
'''CREATE TABLE IF NOT EXISTS image_recovery_audit (url text PRIMARY KEY, status text NOT NULL, checked_at timestamptz NOT NULL DEFAULT now())''',
'''CREATE TABLE IF NOT EXISTS image_recovery_barcodes (produto_id integer PRIMARY KEY REFERENCES produtos(id) ON DELETE CASCADE, gtin varchar(14) NOT NULL, source text NOT NULL, sku text NOT NULL, checked_at timestamptz NOT NULL DEFAULT now())''',
'''CREATE INDEX IF NOT EXISTS ix_image_recovery_gtin ON image_recovery_barcodes(gtin)''',
'''CREATE TABLE IF NOT EXISTS image_recovery_identity_conflicts (kind text NOT NULL, value text NOT NULL, detected_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(kind,value))''',
'''CREATE OR REPLACE VIEW image_recovery_barcodes_valid AS SELECT b.* FROM image_recovery_barcodes b
 WHERE NOT EXISTS(SELECT 1 FROM image_recovery_identity_conflicts x WHERE (x.kind='sku' AND x.value=b.sku) OR (x.kind='gtin' AND x.value=b.gtin))''',
'''CREATE TABLE IF NOT EXISTS image_recovery_network_control (key text PRIMARY KEY, until_at timestamptz NOT NULL)''',
]
# Mapping from V5.2 publication or exact unique name within a known branch.
MAP = '''WITH staged AS (
 SELECT s.*, l.id AS loja_id, lower(trim(s.name)) AS norm,
 count(*) OVER(PARTITION BY l.id,lower(trim(s.name))) AS n
 FROM scraper_v4_prices s JOIN lojas_externas l ON l.codigo_externo::text=s.store
 WHERE s.source='nagumo' AND l.ativo IS TRUE
), prod AS (
 SELECT p.*, lower(trim(nome_produto)) AS norm,
 count(*) OVER(PARTITION BY loja_externa_id,lower(trim(nome_produto))) AS n
 FROM produtos p WHERE origem='EXTERNO' AND ativo IS TRUE
)
SELECT p.id,p.nome_produto,p.imagem_url,p.imagens_urls,s.store,s.sku,s.ean,c.gtin,s.image_url AS staging_image,CASE WHEN lower(trim(c.name))=s.norm THEN c.image_url END AS catalog_image
FROM prod p JOIN staged s ON s.loja_id=p.loja_externa_id AND s.norm=p.norm AND s.n=1 AND p.n=1
LEFT JOIN scraper_v5_aliases a ON a.source=s.source AND a.sku=s.sku
LEFT JOIN scraper_v5_catalog c ON c.catalog_key=a.catalog_key
LEFT JOIN scraper_v52_publication pub ON pub.source=s.source AND pub.store=s.store AND pub.sku=s.sku
WHERE (pub.product_id IS NULL OR pub.product_id=p.id)
AND NOT EXISTS(SELECT 1 FROM scraper_v52_publication other WHERE other.product_id=p.id AND (other.store<>s.store OR other.sku<>s.sku))
ORDER BY (p.imagem_url IS NULL OR trim(p.imagem_url)='') DESC,p.id'''

AUDIT = '''SELECT u.url FROM (SELECT DISTINCT trim(imagem_url) AS url FROM produtos WHERE ativo IS TRUE AND imagem_url IS NOT NULL AND trim(imagem_url)<> '') u LEFT JOIN image_recovery_audit a ON a.url=u.url WHERE a.url IS NULL OR a.checked_at < now()-CASE WHEN a.status IN ('temporary','blocked','too_large') THEN interval '1 day' ELSE interval '30 days' END ORDER BY a.checked_at NULLS FIRST,u.url LIMIT :n'''

def ordered_candidates(pool, old, states):
    return sorted((u for u in set(pool) if u != old and safe_url(u) and states.get(u) not in ('missing','invalid_content','invalid_format')), key=lambda u:(states.get(u)!='valid',u))


def choose_gtin(row):
    codes={x for v in (row['ean'],row['gtin']) if (x:=gtin(v))}
    return next(iter(codes)) if len(codes)==1 else None

def engine_from_env():
    load_dotenv(); url=os.environ['DATABASE_URL']
    if url.startswith('postgres://'): url='postgresql+psycopg://'+url[len('postgres://'):]
    elif url.startswith('postgresql://'): url='postgresql+psycopg://'+url[len('postgresql://'):]
    elif url.startswith('postgresql+psycopg2://'): url='postgresql+psycopg://'+url[len('postgresql+psycopg2://'):]
    return create_engine(url, pool_pre_ping=True)

def restricted_gtin(code):
    # GS1 restricted circulation prefix for EAN-13 (20-29) and UPC-A (number system 2).
    # Avoid publishing variable-weight/local-label codes as universal product IDs.
    return bool(code and ((code.startswith('0') and code[1] == '2') or code.startswith('002')))


def consistent_codes(pairs):
    by_sku=defaultdict(set); by_code=defaultdict(set)
    for sku,raw in pairs:
        code=gtin(raw)
        if sku and code and not restricted_gtin(code):
            by_sku[sku].add(code); by_code[code].add(sku)
    bad_sku={k for k,v in by_sku.items() if len(v)>1}
    bad_code={k for k,v in by_code.items() if len(v)>1}
    return {sku:next(iter(codes)) for sku,codes in by_sku.items() if sku not in bad_sku and next(iter(codes)) not in bad_code},bad_sku,bad_code


def run(args):
    eng=engine_from_env(); stats=defaultdict(int); stop=False; budget=args.audit_limit; last=0.0; ready=False
    deadline=time.monotonic()+args.minutes*60
    candidates=[]; barcodes=[]; bad_sku=set(); bad_code=set()
    try:
        with eng.begin() as c:
            for stmt in DDL: c.execute(text(stmt))
        ready=True
        with eng.connect() as c:
            rows=[dict(r) for r in c.execute(text(MAP)).mappings()]
            mapped={r['id']:r for r in rows}
            if c.execute(text("SELECT to_regclass('image_recovery_discovered') IS NOT NULL")).scalar():
                extra=c.execute(text('''SELECT p.id,p.nome_produto,p.imagem_url,p.imagens_urls,d.store,d.sku,d.ean,
                    g.gtin,d.image_url AS staging_image,g.image_url AS catalog_image
                    FROM image_recovery_discovered d JOIN produtos p ON p.id=d.product_id
                    LEFT JOIN scraper_v5_aliases a ON a.source='nagumo' AND a.sku=d.sku
                    LEFT JOIN scraper_v5_catalog g ON g.catalog_key=a.catalog_key
                    WHERE p.ativo IS TRUE AND NOT d.conflict AND lower(trim(p.nome_produto))=lower(trim(d.name))''')).mappings()
                for r in extra:
                    if r['id'] not in mapped: mapped[r['id']]=dict(r)
            # All explicit codes, including historical associations, participate in conflict checks.
            pairs=list(c.execute(text("SELECT DISTINCT sku,ean FROM scraper_v4_prices WHERE source='nagumo' AND ean IS NOT NULL")))
            pairs+=list(c.execute(text("SELECT DISTINCT a.sku,g.gtin FROM scraper_v5_aliases a JOIN scraper_v5_catalog g ON g.catalog_key=a.catalog_key WHERE a.source='nagumo' AND g.gtin IS NOT NULL")))
            pairs+=list(c.execute(text('SELECT DISTINCT sku,gtin FROM image_recovery_barcodes')))
            if c.execute(text("SELECT to_regclass('image_recovery_discovered') IS NOT NULL")).scalar():
                pairs+=list(c.execute(text('SELECT DISTINCT sku,ean FROM image_recovery_discovered WHERE ean IS NOT NULL AND NOT conflict')))
            by_sku_images=defaultdict(set); by_pid_images=defaultdict(set)
            if c.execute(text("SELECT to_regclass('image_recovery_quality_observations') IS NOT NULL")).scalar():
                obs=c.execute(text('''SELECT o.*,p.nome_produto FROM image_recovery_quality_observations o
                  JOIN produtos p ON p.id=o.product_id JOIN lojas_externas l ON l.id=p.loja_externa_id
                  WHERE p.ativo AND l.codigo_externo::text=o.store AND lower(trim(p.nome_produto))=lower(trim(o.name))''')).mappings()
                for r in obs:
                    known=mapped.get(r['product_id'])
                    if known and (known['sku']!=r['sku'] or known['store']!=r['store']):
                        stats['observation_conflicts']+=1; continue
                    # Name-only matches without SKU need verified branch evidence for direct linkage.
                    if not known and r['association']!='VERIFIED': continue
                    if r['gtin']: pairs.append((r['sku'],r['gtin']))
                    if safe_url(r['image_url']):
                        by_pid_images[r['product_id']].add(r['image_url'])
                        by_sku_images[(r['sku'],r['name'].strip().lower())].add(r['image_url'])
                    if not known:
                        mapped[r['product_id']]=dict(id=r['product_id'],nome_produto=r['nome_produto'],store=r['store'],sku=r['sku'],ean=r['gtin'],gtin=None,staging_image=r['image_url'],catalog_image=None)
            # Store every image candidate from a matching supplier observation.
            for r in c.execute(text('''SELECT x.*, p.nome_produto FROM image_recovery_image_candidates x
                JOIN produtos p ON p.id=x.product_id JOIN lojas_externas l ON l.id=p.loja_externa_id
                WHERE p.ativo AND l.codigo_externo::text=x.store AND lower(trim(p.nome_produto))=lower(trim(x.name))''')).mappings():
                known=mapped.get(r['product_id'])
                if known and known['sku']==r['sku'] and str(known['store'])==r['store'] and safe_url(r['url']):
                    by_pid_images[r['product_id']].add(r['url'])
                    by_sku_images[(r['sku'],r['nome_produto'].strip().lower())].add(r['url'])
            for r in mapped.values():
                for u in (r['catalog_image'],r['staging_image'],r.get('imagem_url'), *(r.get('imagens_urls') if isinstance(r.get('imagens_urls'),list) else [])):
                    if safe_url(u): by_sku_images[(r['sku'],r['nome_produto'].strip().lower())].add(u)
            codes,bad_sku,bad_code=consistent_codes(pairs)
            for sku in c.execute(text("SELECT sku FROM scraper_v4_prices WHERE source='nagumo' GROUP BY sku HAVING count(DISTINCT lower(trim(name)))>1")).scalars(): bad_sku.add(sku)
            existing_conflicts=c.execute(text('SELECT kind,value FROM image_recovery_identity_conflicts')).all()
            for kind,value in existing_conflicts:
                (bad_sku if kind=='sku' else bad_code).add(value)
            existing_barcodes={r[0]:(r[1],r[2]) for r in c.execute(text('SELECT produto_id,gtin,sku FROM image_recovery_barcodes'))}
            # Inspect every URL once per cycle, not every product row.
            urls=c.execute(text(AUDIT),{'n':args.audit_limit}).scalars().all()
            states=dict(c.execute(text("SELECT url,status FROM image_recovery_audit WHERE checked_at>now()-CASE WHEN status IN ('temporary','blocked','too_large') THEN interval '1 day' ELSE interval '30 days' END")).all())
            # Include production records without a staged SKU, and alternatives already present.
            targets=[dict(r) for r in c.execute(text('''SELECT p.id,p.nome_produto,p.imagem_url,p.imagens_urls
                FROM produtos p LEFT JOIN image_recovery_audit a ON a.url=trim(p.imagem_url)
                WHERE p.ativo IS TRUE AND p.origem='EXTERNO' AND
                (nullif(trim(p.imagem_url),'') IS NULL OR p.imagem_url NOT LIKE 'https://ngostpubprd001.blob.core.windows.net/%'
                 OR a.status IN ('missing','invalid_content','invalid_format')) ORDER BY p.id''')).mappings()]
            stop=c.execute(text("SELECT EXISTS(SELECT 1 FROM image_recovery_network_control WHERE key='cdn' AND until_at>now())")).scalar_one()
        stats['mapped_records']=len(mapped); stats['image_targets']=len(targets); stats['images_updated']=0
        for pid,r in mapped.items():
            code=codes.get(r['sku'])
            if not code or r['sku'] in bad_sku or code in bad_code: continue
            previous=existing_barcodes.get(pid)
            if previous and previous!=(code,r['sku']):
                bad_sku.add(r['sku']); bad_sku.add(previous[1]); bad_code.add(code); bad_code.add(previous[0]); continue
            if not previous: barcodes.append(dict(pid=pid,code=code,sku=r['sku']))
        with httpx.Client(timeout=15,follow_redirects=False,headers={'User-Agent':'MercadezCatalogRecovery/4.0'}) as client:
            def validate(url):
                nonlocal stop,budget,last
                if not safe_url(url): return 'invalid_format'
                if url in states: return states[url]
                if stop or budget<=0 or time.monotonic()>=deadline: return 'pending'
                time.sleep(max(0,args.interval-(time.monotonic()-last)))
                result=check_image(client,url); last=time.monotonic(); budget-=1
                states[url]=result; stats['checked_'+result]+=1
                with eng.begin() as c:
                    c.execute(text('INSERT INTO image_recovery_audit(url,status) VALUES(:u,:s) ON CONFLICT(url) DO UPDATE SET status=excluded.status,checked_at=now()'),{'u':url,'s':result})
                    if result=='blocked':
                        c.execute(text("INSERT INTO image_recovery_network_control(key,until_at) VALUES('cdn',now()+interval '1 day') ON CONFLICT(key) DO UPDATE SET until_at=excluded.until_at"))
                        stop=True
                return result
            # Audit first so new broken URLs are eligible immediately.
            audit_quota = args.audit_limit * 3 // 4
            if args.audit_only: audit_quota=args.audit_limit
            if args.repair_first: audit_quota=0
            for url in urls:
                if stop or budget<=0 or time.monotonic()>=deadline or args.audit_limit-budget>=audit_quota: break
                if not safe_url(url):
                    with eng.begin() as c:
                        c.execute(text("INSERT INTO image_recovery_audit(url,status) VALUES(:u,'invalid_format') ON CONFLICT(url) DO UPDATE SET status=excluded.status,checked_at=now()"),{'u':url})
                    states[url]='invalid_format'
                else: validate(url)
            with eng.connect() as c:
                targets=[dict(r) for r in c.execute(text("""SELECT p.id,p.nome_produto,p.imagem_url,p.imagens_urls
                    FROM produtos p LEFT JOIN image_recovery_audit a ON a.url=trim(p.imagem_url)
                    WHERE p.ativo AND p.origem='EXTERNO' AND (nullif(trim(p.imagem_url),'') IS NULL
                    OR a.status IN ('missing','invalid_content','invalid_format')) ORDER BY p.id""")).mappings()]
            stats['image_targets']=len(targets)
            candidate_budget=args.audit_limit
            for r in ([] if args.audit_only else targets):
                old=r['imagem_url']; identity=mapped.get(r['id']); alts=r['imagens_urls'] if isinstance(r['imagens_urls'],list) else []
                pool=set(); pool.update(x for x in alts if isinstance(x,str))
                if identity and identity['sku'] not in bad_sku: pool.update(by_pid_images[r['id']])
                if identity and identity['sku'] not in bad_sku:
                    pool.update(by_sku_images[(identity['sku'],r['nome_produto'].strip().lower())])
                for u in ordered_candidates(pool,old,states):
                    if u not in states and args.audit_limit-budget>=candidate_budget: continue
                    if validate(u)=='valid':
                        candidates.append(dict(pid=r['id'],old=old,new=u,name=r['nome_produto'])); break
            for url in urls:
                if stop or budget<=0 or time.monotonic()>=deadline: break
                # Invalid formats can be recorded without a network call.
                if not safe_url(url):
                    with eng.begin() as c:
                        c.execute(text("INSERT INTO image_recovery_audit(url,status) VALUES(:u,'invalid_format') ON CONFLICT(url) DO UPDATE SET status=excluded.status,checked_at=now()"),{'u':url})
                    continue
                validate(url)
        stats['blocked']=stop
    finally:
        # Preserve validated candidates even when the network phase is interrupted by a recoverable error.
        barcodes=[b for b in barcodes if b['sku'] not in bad_sku and b['code'] not in bad_code]
        stats['barcode_pending']=max(0,len(barcodes)-args.barcode_limit)
        barcodes=barcodes[:args.barcode_limit]
        stats['image_candidates']=len(candidates); stats['barcode_candidates']=len(barcodes); stats['applied']=args.apply
        try:
            if args.apply and ready:
                with eng.begin() as c:
                    if not c.execute(text('SELECT pg_try_advisory_xact_lock(:k)'),{'k':LOCK}).scalar_one(): stats['publication_deferred']=True
                    else:
                        c.execute(text("SET LOCAL lock_timeout='5s'")); c.execute(text("SET LOCAL statement_timeout='120s'"))
                        conflicts=[dict(k=k,v=v) for k,values in [('sku',bad_sku),('gtin',bad_code)] for v in values]
                        if conflicts: c.execute(text('INSERT INTO image_recovery_identity_conflicts(kind,value) VALUES(:k,:v) ON CONFLICT DO NOTHING'),conflicts)
                        if candidates:
                            for candidate in candidates:
                                res = c.execute(
                                    text("""
                                        UPDATE produtos
                                        SET
                                            imagem_url = CAST(:new AS TEXT),

                                            imagens_urls = CASE
                                                WHEN json_typeof(imagens_urls) = 'array'
                                                THEN (
                                                    jsonb_build_array(
                                                        CAST(:new AS TEXT)
                                                    )
                                                    ||
                                                    (
                                                        imagens_urls::jsonb
                                                        - CAST(:new AS TEXT)
                                                        - COALESCE(
                                                            CAST(:old AS TEXT),
                                                            ''
                                                        )
                                                    )
                                                )::json

                                                ELSE json_build_array(
                                                    CAST(:new AS TEXT)
                                                )
                                            END

                                        WHERE id = :pid

                                        AND CAST(imagem_url AS TEXT)
                                            IS NOT DISTINCT FROM
                                            CAST(:old AS TEXT)

                                        AND ativo IS TRUE
                                        AND origem = 'EXTERNO'
                                        AND nome_produto = :name

                                        RETURNING id
                                    """),
                                    candidate
                                )

                                if res.first():
                                    c.execute(
                                        text("""
                                            INSERT INTO
                                                image_recovery_image_corrections (
                                                    product_id,
                                                    old_url,
                                                    new_url
                                                )
                                            VALUES (
                                                :pid,
                                                :old,
                                                :new
                                            )
                                        """),
                                        candidate
                                    )

                                    stats['images_updated'] += 1
                        if barcodes:
                            for i in range(0,len(barcodes),2000):
                                c.execute(text('''INSERT INTO image_recovery_barcodes(produto_id,gtin,source,sku) VALUES(:pid,:code,'nagumo',:sku) ON CONFLICT(produto_id) DO NOTHING'''),barcodes[i:i+2000])
                        stats['barcode_total']=c.execute(text('SELECT count(*) FROM image_recovery_barcodes_valid')).scalar_one()
        finally:
            stats['identity_conflicts']=len(bad_sku)+len(bad_code)
            with open('report.json','w',encoding='utf-8') as f: json.dump(stats,f,indent=2)
            print(json.dumps(stats,indent=2)); eng.dispose()

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--apply',action='store_true'); p.add_argument('--audit-only',action='store_true'); p.add_argument('--repair-first',action='store_true'); p.add_argument('--audit-limit',type=int,default=1000); p.add_argument('--interval',type=float,default=1.0); p.add_argument('--minutes',type=int,default=50); p.add_argument('--barcode-limit',type=int,default=30000)
    a=p.parse_args(); a.interval=max(1.0,a.interval); a.audit_limit=max(0,min(a.audit_limit,5000)); a.minutes=max(1,min(a.minutes,90)); a.barcode_limit=max(0,min(a.barcode_limit,100000)); run(a)
