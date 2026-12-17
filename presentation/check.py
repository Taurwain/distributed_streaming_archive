"""Verify slide count, rendered text and PDF text boundaries locally."""
from collections import Counter
import unicodedata,sys,subprocess,re,zipfile
from pathlib import Path
from lxml import etree as ET

base=Path(sys.argv[1])
def chars(s):
    return Counter(c for c in unicodedata.normalize("NFKC",s) if c.isalnum())
with zipfile.ZipFile(base/'archive.pptx') as z:
    assert z.testzip() is None
    count=sum(bool(re.fullmatch('ppt/slides/slide[0-9]+.xml',n)) for n in z.namelist())
    out=subprocess.check_output(['pdftotext','-bbox',str(base/'archive.pdf'),'-'])
    pages=ET.fromstring(out).findall('.//{*}page')
    assert len(pages)==count
    for i,page in enumerate(pages,1):
        slide=ET.fromstring(z.read(f'ppt/slides/slide{i}.xml'))
        words=page.findall('.//{*}word')
        assert words
        text=''.join(w.text or '' for w in words)
        ref=''.join(slide.xpath('//*[local-name()="t"]/text()'))
        assert r'\n' not in ref, (i,'line break')
        missing=chars(ref)-chars(text)
        assert not missing, (i,'missing text',missing)
        for word in words:
            for axis,dim in [('x','width'),('y','height')]:
                assert float(word.get(axis+'Min'))>=0 and float(word.get(axis+'Max'))<=float(page.get(dim)),(i,word.text)
    print(f'Проверено страниц: {count}. Текст PPTX найден в PDF в пределах слайдов.')
