from decimal import Decimal
import pytest
from models.product import Product
from models.execution import Page
from discovery import select_matches, children, query_echo
from connectors.base import InvalidSource

def product(sku,name):
    return Product(sku=sku,name=name,price=Decimal('3.50'),available=True)

def test_exact_identity():
    p=Page('41',[product('1','Arroz 5kg'),product('2','Arroz 5kg'),product('3','Arroz 1kg')],None)
    assert [x.sku for x in select_matches(p,'search','1',' ARROZ 5kg ')]==['1']
    assert not select_matches(p,'search','1','Arroz 1kg')
    assert len(select_matches(p,'category','x','x'))==3

def test_children():
    assert children({'productSearch':{'subCategories':[{'id':'abc'},{'id':'root'},{'id':'bad/id'},{'id':'abc'}]}},'root')==['abc']

def test_echo():
    assert query_echo({'queryString':'q=Arroz+5kg'},'Arroz 5kg')
    assert not query_echo({},'Arroz 5kg')
    with pytest.raises(InvalidSource): query_echo({'queryString':'q=Feijao'},'Arroz')
