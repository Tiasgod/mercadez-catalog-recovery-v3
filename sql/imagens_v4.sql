-- Correções reais, gravadas na mesma transação da atualização do produto.
SELECT count(*) AS correcoes, count(DISTINCT product_id) AS registros_corrigidos,
       count(DISTINCT new_url) AS novas_urls_utilizadas
FROM image_recovery_image_corrections;

SELECT c.product_id, p.nome_produto, c.old_url, c.new_url, c.corrected_at,
       p.imagem_url IS NOT DISTINCT FROM c.new_url AS continua_publicada
FROM image_recovery_image_corrections c LEFT JOIN produtos p ON p.id=c.product_id
ORDER BY c.corrected_at DESC LIMIT 50;

SELECT status,count(*) AS urls FROM image_recovery_audit GROUP BY status;
SELECT count(*) AS candidatos, count(DISTINCT url) AS urls_distintas FROM image_recovery_image_candidates;
SELECT status,count(*) AS tarefas FROM image_recovery_quality_queue WHERE kind='enrich' AND reason='image' GROUP BY status;
