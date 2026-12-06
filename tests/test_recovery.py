import io
import httpx
from PIL import Image
from recovery import gtin,safe_url,check_image,choose_gtin
URL='https://ngostpubprd001.blob.core.windows.net/catalog/a.png'
def test_gtin():
    assert gtin('4006381333931')=='04006381333931'
    assert gtin('4006381333932') is None
    assert gtin('0000000000000') is None
    assert gtin('036000291452')=='00036000291452'
def test_conflict():
    assert choose_gtin({'ean':'4006381333931','gtin':'036000291452'}) is None
    assert choose_gtin({'ean':'4006381333931','gtin':None})=='04006381333931'
def test_host():
    assert safe_url(URL)
    assert not safe_url('https://ngostpubprd001.blob.core.windows.net.evil.org/a.png')
    assert not safe_url(URL.replace('a.png','placeholder.png'))
def test_image():
    buf=io.BytesIO(); Image.new('RGB',(100,100)).save(buf,format='PNG')
    for status,content,ctype,expected in [(200,buf.getvalue(),'image/png','valid'),(200,b'<html>','image/png','invalid_content'),(404,b'','text/plain','missing'),(429,b'','text/plain','blocked'),(503,b'','text/plain','temporary')]:
        with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status,content=content,headers={'content-type':ctype}))) as c:
            assert check_image(c,URL)==expected

def test_ordered_candidates():
    from recovery import ordered_candidates
    old=URL
    valid=URL.replace('a.png','valid.png')
    broken=URL.replace('a.png','broken.png')
    new=URL.replace('a.png','new.png')
    assert ordered_candidates([old,valid,broken,new,new,'https://evil.test/a.png'],old,{valid:'valid',broken:'missing'})==[valid,new]

def test_audit_unseen_first():
    from recovery import AUDIT
    assert 'NULLS FIRST' in AUDIT
    assert 'SELECT DISTINCT trim(imagem_url)' in AUDIT
