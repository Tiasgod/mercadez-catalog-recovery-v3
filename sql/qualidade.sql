-- Read-only queries. Execute after the first V3 run created the auxiliary tables.
-- Distinct URLs vs. product coverage: never equate a populated URL with a tested image.
WITH urls AS (SELECT DISTINCT trim(imagem_url) AS url FROM produtos WHERE ativo AND nullif(trim(imagem_url),'') IS NOT NULL)
SELECT count(*) AS urls_distintas,
 count(*) FILTER(WHERE a.status='valid' AND a.checked_at>now()-interval '30 days') AS validas_recentes,
 count(*) FILTER(WHERE a.status IN ('missing','invalid_content','invalid_format')) AS quebradas_ou_invalidas,
 count(*) FILTER(WHERE a.status IN ('temporary','blocked','too_large')) AS pendentes_de_revisao,
 count(*) FILTER(WHERE a.url IS NULL) AS nunca_auditadas
FROM urls u LEFT JOIN image_recovery_audit a ON a.url=u.url;

SELECT l.id,l.nome_exibicao,count(p.id) AS registros,
 count(p.id) FILTER(WHERE nullif(trim(p.imagem_url),'') IS NULL) AS sem_imagem,
 count(p.id) FILTER(WHERE a.status='valid' AND a.checked_at>now()-interval '30 days') AS imagens_validadas,
 count(b.produto_id) AS com_gtin_valido,
 count(p.id) FILTER(WHERE q.status='INVALID') AS precos_invalidos,
 count(p.id) FILTER(WHERE q.status='REVIEW') AS precos_em_revisao
FROM lojas_externas l LEFT JOIN produtos p ON p.loja_externa_id=l.id AND p.ativo
LEFT JOIN image_recovery_audit a ON a.url=trim(p.imagem_url)
LEFT JOIN image_recovery_barcodes_valid b ON b.produto_id=p.id
LEFT JOIN image_recovery_price_review q ON q.product_id=p.id
WHERE l.codigo_externo IS NOT NULL GROUP BY l.id,l.nome_exibicao ORDER BY registros;

SELECT store,kind,status,count(*) AS tarefas,sum(attempts) AS tentativas
FROM image_recovery_quality_queue GROUP BY 1,2,3 ORDER BY 1,2,3;
SELECT status,reason,count(*) AS produtos FROM image_recovery_price_audit GROUP BY 1,2 ORDER BY 1,2;
SELECT * FROM image_recovery_price_review WHERE status<>'OK' ORDER BY preco DESC NULLS FIRST;
SELECT store,count(*) AS precos_publicados FROM image_recovery_quality_observations
WHERE kind='price' AND published_at IS NOT NULL GROUP BY store ORDER BY 1;
SELECT store,count(*) AS novos_produtos_com_preco_suspeito FROM image_recovery_discovered
WHERE product_id IS NULL AND (price<=0 OR price>1000 OR price=99999) GROUP BY 1;
SELECT kind,count(*) FROM image_recovery_identity_conflicts GROUP BY 1;
SELECT count(*) AS registros_com_codigo,count(DISTINCT gtin) AS codigos_distintos FROM image_recovery_barcodes_valid;
-- API example: do not use an unreviewed price or conflicted barcode for comparisons.
SELECT p.id,p.nome_produto,p.preco,p.loja_externa_id,p.imagem_url
FROM image_recovery_barcodes_valid b JOIN produtos p ON p.id=b.produto_id
JOIN image_recovery_price_review r ON r.product_id=p.id AND r.status='OK'
WHERE b.gtin=lpad('4006381333931',14,'0') AND p.ativo ORDER BY p.preco;
SELECT store,count(*) AS correcoes FROM image_recovery_price_corrections GROUP BY store ORDER BY 1;
SELECT product_id,store,old_price,new_price,association,corrected_at
FROM image_recovery_price_corrections ORDER BY corrected_at DESC LIMIT 100;
