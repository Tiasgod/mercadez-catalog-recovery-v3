-- Fila e progresso por filial; somente leitura.
SELECT store,kind,status,count(*) AS tarefas,sum(attempts) AS tentativas
FROM image_recovery_discovery_queue GROUP BY 1,2,3 ORDER BY 1,2,3;
SELECT store,count(*) AS observados,count(*) FILTER(WHERE product_id IS NOT NULL) AS publicados,
count(*) FILTER(WHERE association='VERIFIED') AS evidencia_explicita,
count(*) FILTER(WHERE association='SESSION') AS associacao_por_sessao,
count(*) FILTER(WHERE conflict) AS conflitos
FROM image_recovery_discovered GROUP BY store ORDER BY store;
SELECT l.nome_exibicao,count(p.id) AS registros
FROM lojas_externas l LEFT JOIN produtos p ON p.loja_externa_id=l.id AND p.ativo
GROUP BY l.id,l.nome_exibicao ORDER BY registros;
