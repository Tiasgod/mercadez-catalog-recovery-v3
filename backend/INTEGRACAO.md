# Proteção de preços no FastAPI — integração futura

O scraper não modifica o backend implantado. A view `image_recovery_price_review` será criada por `quality.py`. Ela reflete os valores atuais e marca R$ 99.999, valores não positivos, preços elevados não confirmados e valores pendentes de auditoria. Não apaga preços nem bloqueia escritas do V5.2.

Consulta SQL de exemplo para produtos públicos:

```sql
SELECT p.* FROM produtos p
JOIN image_recovery_price_review r ON r.product_id=p.id
WHERE p.ativo IS TRUE AND r.status='OK';
```

Para integração SQLAlchemy (PostgreSQL após criação da view):

```python
from sqlalchemy import table, column, Integer, String, select, exists
from app.models.produto import Produto

review = table('image_recovery_price_review',
               column('product_id', Integer), column('status', String))

def preco_publicavel():
    return exists(select(1).select_from(review).where(
        review.c.product_id == Produto.id,
        review.c.status == 'OK'))
```

Aplicar esse predicado nas consultas públicas de `produto_service.py`, `comparacao_service.py` e `oferta_service.py` (inclusive candidatos do cache); considerar consultas por ID e sugestões. Em `lista_compras_service.py` e `lista_service.py`, itens com preço suspeito precisam ficar na lista mas não participar de um total apresentado como compra completa; alterar o contrato e o mobile para exibir “Preço em revisão”. No `dashboard_service.py`, excluir preços em revisão das médias de preços, sem esconder registros do indicador de contagem de catálogo. Fazer deploy separado após testes; não é um patch instalado automaticamente.

A consulta de códigos de barras deve usar `image_recovery_barcodes_valid`, normalizando GTIN com o mesmo checksum de `recovery.gtin`, retornando preços apenas das filiais associadas. O cliente Android deverá tratar código não encontrado ou conflitante. Não tratar SKU como código de barras nem associar produtos de peso variável sem evidência específica.
