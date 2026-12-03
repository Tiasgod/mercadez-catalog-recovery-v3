from decimal import Decimal
import pytest
from quality import valid_price, exact_match, extract_barcode, price_from_item
from recovery import consistent_codes, restricted_gtin, gtin, safe_url
from parsers.nagumo import parse_page
from validators.store import catalog_store_evidence
from connectors.base import InvalidSource

@pytest.mark.parametrize('value',[None,'NaN','Infinity','-1','0','99999','99999.00','2.001','9999999999'])
def test_invalid_price(value):
    assert valid_price(value) is None

def test_high_is_not_automatically_false():
    assert valid_price('1500.00')==Decimal('1500.00')
    assert valid_price('24.90')==Decimal('24.90')

def test_price_requires_explicit_availability():
    data={'price':{'sales':{'value':'24.90'}}}
    assert price_from_item(data) is None
    data['available']=False
    assert price_from_item(data) is None
    data['available']=True
    assert price_from_item(data)==Decimal('24.90')
    data['price']['sales']['value']='99999'
    assert price_from_item(data) is None

def test_match_requires_exact_variant_and_sku():
    a={'productID':'a','productName':'Arroz 5kg'}; b={'productID':'b','productName':'Arroz 5kg'}
    assert exact_match([a,b],'Arroz 5kg','a')==a
    assert exact_match([a,b],'Arroz 5kg',None) is None
    assert exact_match([a],'Arroz 1kg','a') is None
    assert exact_match([a,a],'Arroz 5kg','a') is None

def test_barcode_explicit_fields_only():
    assert extract_barcode({'productID':'4006381333931'}) is None
    assert extract_barcode({'gtin13':'4006381333931'})=='04006381333931'
    assert extract_barcode({'gtin':'4006381333931','ean':'036000291452'}) is None

def test_conflicts_cross_run():
    ok,s,c=consistent_codes([('a','4006381333931'),('b','4006381333931'),('a','036000291452')])
    assert ok=={} and s=={'a'} and c=={'04006381333931'}
    ok,s,c=consistent_codes([('a','4006381333931'),('a','04006381333931')])
    assert ok=={'a':'04006381333931'} and not s and not c

def test_restricted_circulation():
    assert restricted_gtin('02000000000000')
    assert restricted_gtin('00200000000000')
    assert not restricted_gtin('04006381333931')

def test_store_identity():
    assert catalog_store_evidence({'storeId':'M_41'},'41')
    assert catalog_store_evidence({},'41') is None
    with pytest.raises(InvalidSource): catalog_store_evidence({'storeId':'42'},'41')

def test_parser_explicit_gtin():
    result=parse_page({'storeId':'41','productsSearchResult':[{'productID':'a','productName':'Arroz 5kg','price':{'sales':{'value':'24.90'}},'available':True,'gtin13':'4006381333931'}]},'41','',0)
    assert result.products[0].ean=='04006381333931'

def test_url_whitespace():
    assert not safe_url('https://ngostpubprd001.blob.core.windows.net/a.png ')
