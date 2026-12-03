# Mercadez Catalog Recovery V3

Projeto separado do `mercadez-scraper` V5.2. Esta versão substitui somente o Image Recovery V1/V2. Não contém credenciais e não modifica os arquivos, workflows ou tabelas auxiliares do V5.2. Requer PostgreSQL Neon com o schema já usado pelo Mercadez (backend migração 0008, inclusive `lojas_externas.codigo_externo`) e as tabelas V5.2.

## Objetivos

- Imagens: 297.678 registros, 42.632 URLs distintas, 641 registros sem URL na última auditoria. Validar cada URL distinta, não cada registro. Recuperar fotos por SKU associado e nome completo, reaproveitar alternativas, tentar busca complementar quando necessário. Meta de 100% de imagens reais, não garantia de disponibilidade.
- GTIN/EAN: aproveitar campos explícitos dos dados já coletados e resultados novos. Validar checksum e preservar zeros à esquerda (GTIN-14). Não transformar SKU em EAN. Rejeitar códigos de circulação restrita reconhecidos, conflitos entre códigos/SKUs e associações ambíguas. Nem todo produto possui GTIN universal.
- Descoberta: 15 filiais, Guarulhos prioritário; reutilizar observações frescas da V5.2 não publicadas, procurar SKUs ausentes por filial e subcategorias conhecidas ainda não concluídas. Não confundir catálogo de outra filial com disponibilidade local. Não ultrapassar offset 999. Nenhum cadastro fictício.
- Preços: investigar 110 registros de R$ 99.999 e outros 15 acima de R$ 1.000 (valores da auditoria do usuário); detectar preços não positivos e valores acima de 5 vezes a mediana, com diferença de pelo menos R$ 50 e pelo menos quatro filiais de referência com nomes exatos. A estatística apenas indica candidatos. R$ 99.999 é tratado como suspeito não publicável até revisão da regra, e preços caros podem ser legítimos.

## Arquivos e responsabilidades

`quality.py`: fila persistente de preços e enriquecimento de imagens/GTIN, novas consultas por produto, reaproveitamento de observações recentes da V5.2 com evidência da filial, correção transacional e log de preços corrigidos.

`discovery.py`: filas de busca e categorias por filial; importa candidatos frescos não publicados pelo V5.2, coleta adicional e publica novos produtos com histórico inicial. Não altera o preço de produtos já existentes. Novos preços acima de R$ 1.000 ficam retidos para investigação (não são considerados falsos automaticamente). A imagem principal de novos produtos somente entra na publicação se já validada; caso contrário, o módulo de imagens tenta preencher depois.

`recovery.py`: validação de URLs (HTTP + tipo de conteúdo + decodificação de imagem) com cache persistente e orçamento; consulta todos os registros sem foto/confirmadamente quebrados, incluindo registros não mapeados, e recupera imagens de fontes conhecidas quando houver associação segura. Publica códigos sem conflitos em tabela auxiliar. O resultado de cada URL é compartilhado por todos os produtos que a usam.

`sql/auditoria.sql`, `sql/descoberta.sql` e `sql/qualidade.sql`: consultas de acompanhamento. Os arquivos JSON de relatório também são enviados como artifacts no GitHub Actions.

## Instalação local no Windows

1. Extraia o ZIP para uma nova pasta `mercadez-catalog-recovery` (ou substitua os arquivos da pasta do Image Recovery V2, mantendo `.git` e `.env`). Não substitua a pasta do V5.2.
2. Preferencialmente crie uma branch de teste no Neon, copie `.env.example` para `.env` e configure `DATABASE_URL` usando a URL real dessa branch. Não envie a URL ao GitHub nem cole em logs.
3. Execute na pasta do projeto:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m pytest -q
```

Primeira auditoria sem publicação em `produtos` ou `historico_precos`:

```powershell
python quality.py --search --requests 20 --minutes 10
python discovery.py --search --requests 40 --minutes 15
python recovery.py --audit-limit 100
```

Mesmo sem `--apply`, o projeto cria e atualiza tabelas auxiliares e guarda observações, bloqueios e resultados. Revise os JSON e execute `sql/qualidade.sql` no Neon. Se a fonte responder com formato inesperado ou ignorar `q`, não habilite busca automática antes de ajustar o conector. O endpoint e o contrato de categoria foram aproveitados do V5.2, mas o parâmetro `q` ainda exige validação ao vivo.

Para publicar em uma branch validada, acrescente `--apply` aos comandos. O modo padrão exige evidência explícita da filial para preços e novos produtos. O modo `--allow-session` permite a mesma associação provisória por sessão usada pelo V5.2 (não é evidência independente); só ative após conferir amostras de preços nas filiais. Para correção de preço, sessão provisória exige também SKU conhecido. Produtos sem SKU conhecido só podem ser ligados a uma observação verificada com nome completo único e busca explicitamente correspondente, sem página cheia.

## GitHub Actions

Crie um repositório separado `mercadez-catalog-recovery` (ou reutilize o do Image Recovery V2, nunca o V5.2). Inclua a pasta oculta `.github`. Configure `Settings > Secrets and variables > Actions > Secrets > New repository secret`, nome `DATABASE_URL`. Confirme o banco alvo antes de usar o secret. O workflow está em `.github/workflows/recovery.yml` e executa às 12:17 BRT (15:17 UTC), na branch padrão, sujeito a atrasos e limites do GitHub.

No primeiro `Run workflow`: `apply=false`, `search=true`, `allow_session=false`, `requests=40`, `audit_limit=100`. Após validar o contrato de busca, crie em **Variables** `DISCOVERY_SEARCH=true` para a busca dirigida diária. Se optar conscientemente pela associação provisória V5.2, configure também `DISCOVERY_ALLOW_SESSION=true`. Nas execuções agendadas, a publicação é habilitada automaticamente; para evitar publicação antes da validação, use secret de branch de teste ou desative o agendamento na interface até concluir a verificação.

O cron usa até 80 páginas na auditoria direcionada (25 min), 160 páginas na descoberta (30 min) e 1.000 URLs na auditoria de imagens (50 min), com até 30 mil vínculos GTIN novos por execução. Limite total do job 150 min. A primeira auditoria de 42.632 URLs, a 1.000/dia, exige pelo menos 43 execuções e pode levar mais por candidatos alternativos e falhas. URLs nunca auditadas têm prioridade; cache válido de 30 dias, falhas temporárias reavaliadas após um dia. A rotina não baixa nem hospeda fotos próprias. Respeite termos de uso e autorização do fornecedor; não contorna bloqueios HTTP ou limites de paginação.

## Proteções e persistência

- Mesmo advisory lock `724193801` do V5.2 durante publicação. Se ocupado, a publicação é adiada. A sondagem do lock antes de cada consulta reduz sobreposição, mas não garante exclusão mútua de rede entre os repositórios; evite dispará-los juntos. O projeto não altera `scraper_v4_*` nem `scraper_v5*`.
- Preço: exige informação real da mesma filial, disponibilidade explícita, identidade única e valor positivo diferente de 99999. Comparação e troca verificam preço antigo e `atualizado_em`. Não copia preço de outra filial e não inventa médias. A correção insere um novo registro de histórico e um log em `image_recovery_price_corrections`; preserva históricos anteriores.
- Imagem: somente host CDN observado `ngostpubprd001.blob.core.windows.net`, HTTPS, sem redirecionamentos, máximo 5 MB/25 MP. Validação não comprova visualmente a embalagem; a correspondência se baseia na identidade observada. Não substitui foto existente válida. 403/429 interrompem novas consultas e persistem cooldown de um dia; no Nagumo também respeita o bloqueio persistente do V5.2.
- GTIN: códigos conflitantes persistem na tabela `image_recovery_identity_conflicts`; a view `image_recovery_barcodes_valid` exclui esses vínculos até revisão. A validação matemática não prova, sozinha, que o código representa o produto.
- Checkpoints em tabelas próprias. Observações e auditorias são gravadas durante o trabalho; finalização tenta publicar dados elegíveis mesmo após falhas recuperáveis. Interrupção abrupta pode impedir o `finally`; na próxima execução, observações persistidas e resultados de validação são reaproveitados, com nova consulta quando o preço estiver vencido. Preço e descoberta exigem observações de até 24h.
- Sem criar dados artificiais. Não desativa produtos nem apaga registros de produção. A meta de cobertura completa depende do catálogo realmente disponibilizado pela fonte. Produtos inéditos não encontrados em categorias acessíveis ou na busca não são descobríveis automaticamente.

## Integração com a API (separada)

A V3 cria a view `image_recovery_price_review`: `OK`, `REVIEW` ou `INVALID`. **Ela não altera automaticamente as respostas do FastAPI.** Para excluir preços suspeitos de ofertas/comparações antes de corrigir sua origem, é preciso integrar o filtro à API e tratar itens não cotáveis nas listas. Consulte `backend/INTEGRACAO.md`. Não instale trigger ou constraint que rejeite atualizações do V5.2: isso poderia derrubar o scraper principal. O valor 99999 que o V5.2 ainda gravar será reconhecido pela view imediatamente.

Para o leitor de código de barras, consultar `image_recovery_barcodes_valid` e comparar somente preços publicáveis; exemplo em `sql/qualidade.sql`. O endpoint FastAPI e a câmera Android não estão implementados neste ZIP. Não há alteração no mobile/web.

## Validação desta versão

25 testes unitários locais passaram (GTIN, conflitos, preço, identidade, parser, imagens e verificação da filial), além de compilação Python. Não foram realizados testes de integração com o Neon PostgreSQL real, execução no Nagumo ao vivo nem validação do workflow em GitHub Actions. O primeiro teste deve ser na branch de teste. A coleta por `q` e a cobertura de GTIN dependem de campos efetivamente retornados. Nenhum produto ou preço foi alterado no seu banco por este trabalho.
