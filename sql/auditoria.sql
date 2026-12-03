-- Antes de instalar: cobertura de GTIN na coleta existente.
SELECT count(*) AS registros, count(*) FILTER (WHERE nullif(trim(ean),'') IS NOT NULL) AS com_ean, count(DISTINCT nullif(trim(ean),'')) AS eans_distintos FROM scraper_v4_prices WHERE source='nagumo';
SELECT count(*) AS catalogo, count(*) FILTER (WHERE gtin IS NOT NULL) AS com_gtin, count(DISTINCT gtin) AS gtins_distintos FROM scraper_v5_catalog;
-- Depois da primeira execução:
SELECT status,count(*) FROM image_recovery_audit GROUP BY status ORDER BY status;
SELECT count(*) AS registros_com_codigo,count(DISTINCT gtin) AS codigos_distintos FROM image_recovery_barcodes;
SELECT count(*) AS total,count(*) FILTER (WHERE nullif(trim(p.imagem_url),'') IS NULL) AS sem_url,count(*) FILTER (WHERE a.status='valid') AS imagem_validada,count(*) FILTER (WHERE a.status IN ('missing','invalid_content','invalid_format')) AS imagem_invalida,count(*) FILTER (WHERE a.status IS NULL AND nullif(trim(p.imagem_url),'') IS NOT NULL) AS nao_auditada FROM produtos p LEFT JOIN image_recovery_audit a ON a.url=p.imagem_url WHERE p.ativo IS TRUE;
-- Consulta de exemplo para integração futura: código é texto, preserve zeros.
SELECT p.id,p.nome_produto,p.preco,p.loja_externa_id,p.imagem_url FROM image_recovery_barcodes_valid b JOIN produtos p ON p.id=b.produto_id WHERE b.gtin=lpad('4006381333931',14,'0') AND p.ativo IS TRUE ORDER BY p.preco;
