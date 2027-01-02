"""Fatura complementar ONTERA: only use payment data returned by the Inter API.

No bank writes, new charges, generated payment identifiers, or changes to
settlement. The visual barcode and QR encode existing bank strings exactly.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO
from binascii import crc_hqx
import re

import ontera_inter as inter


@dataclass(frozen=True)
class InvoiceData:
    ref: str
    contract: str
    installment: str
    payer_name: str
    payer_tax: str
    creditor_name: str
    creditor_tax: str
    receiver_tax: str
    due: date
    nominal: Decimal
    issued: date
    penalty: Decimal
    mora: Decimal
    line: str
    barcode: str
    pix: str
    checked: date


def _bad(message):
    raise inter.InterError(message)


def _mod10(s):
    total=0
    for pos, char in enumerate(reversed(s)):
        n=int(char)*(2 if pos%2==0 else 1)
        total+=n//10+n%10
    return str((-total)%10)


def _barcode_digit(code):
    digits=code[:4]+code[5:]
    total=sum(int(n)*(2+i%8) for i,n in enumerate(reversed(digits)))
    dv=11-total%11
    return str(1 if dv in (0,10,11) else dv)


def _bank_digits(value,length):
    if value is None or value=='':
        return None
    if not isinstance(value,str) or not re.fullmatch(r'[0-9.\s-]+',value):
        _bad('CÓDIGO BANCÁRIO EM FORMATO NÃO RECONHECIDO. USE O BOLETO ORIGINAL.')
    digits=re.sub(r'[.\s-]','',value)
    if len(digits)!=length:
        _bad('CÓDIGO BANCÁRIO INCOMPLETO NO INTER. USE O BOLETO ORIGINAL.')
    return digits


def validate_boleto(boleto,nominal):
    """Validate bank-provided representations, recovering only the equivalent
    representation when a field is absent. Never substitute conflicting codes.
    """
    if not isinstance(boleto,dict):
        _bad('LINHA DIGITÁVEL AINDA NÃO DISPONÍVEL NO INTER.')
    bar=_bank_digits(boleto.get('codigoBarras'),44)
    line=_bank_digits(boleto.get('linhaDigitavel'),47)
    if not bar and not line:
        _bad('CÓDIGO DE BARRAS E LINHA DIGITÁVEL NÃO DISPONÍVEIS NO INTER.')
    if not bar:
        # Exact inverse of the standard field ordering for a 47-digit line.
        bar=line[:4]+line[32]+line[33:]+line[4:9]+line[10:20]+line[21:31]
    if not line:
        fields=(bar[:4]+bar[19:24],bar[24:34],bar[34:])
        line=''.join(part+_mod10(part) for part in fields)+bar[4]+bar[5:19]
    if (bar[3]!='9' or line[:9]!=bar[:4]+bar[19:24] or line[10:20]!=bar[24:34]
            or line[21:31]!=bar[34:] or line[32]!=bar[4]
            or line[33:]!=bar[5:19]
            or line[9]!=_mod10(line[:9]) or line[20]!=_mod10(line[10:20])
            or line[31]!=_mod10(line[21:31]) or bar[4]!=_barcode_digit(bar)):
        _bad('LINHA DIGITÁVEL E CÓDIGO DE BARRAS DIVERGENTES. USE O BOLETO ORIGINAL.')
    value=Decimal(bar[9:19])/100
    if value and value!=inter.amount(nominal):
        _bad('VALOR DO CÓDIGO DE BARRAS DIVERGENTE. USE O BOLETO ORIGINAL.')
    formatted=f'{line[:5]}.{line[5:10]} {line[10:15]}.{line[15:21]} {line[21:26]}.{line[26:32]} {line[32]} {line[33:]}'
    return bar,formatted


def _line_from_official_pdf(pdf,nominal):
    """Text-only fallback from the authenticated original PDF of this same
    charge. Require exactly one distinct, valid, nominal-matching line.
    No OCR, guesswork, or local cached PDF substitution.
    """
    try:
        from pypdf import PdfReader
        if not isinstance(pdf,(bytes,bytearray)) or not pdf.startswith(b'%PDF-'):
            raise ValueError()
        reader=PdfReader(BytesIO(pdf))
        if not 1<=len(reader.pages)<=10:
            raise ValueError()
        text='\n'.join(page.extract_text() or '' for page in reader.pages)
    except Exception:
        _bad('NÃO FOI POSSÍVEL LER A LINHA DIGITÁVEL DO PDF OFICIAL DO INTER.')
    # Raw or standard formatted 47-digit line, including whitespace/newlines
    # between the five fields. All check digits are verified below.
    patterns=(r'(?<![0-9])[0-9]{47}(?![0-9])',
              r'(?<![0-9])[0-9]{5}[.\s-]?[0-9]{5}\s+[0-9]{5}[.\s-]?[0-9]{6}\s+[0-9]{5}[.\s-]?[0-9]{6}\s+[0-9]\s+[0-9]{14}(?![0-9])')
    valid=set()
    for pattern in patterns:
        for match in re.finditer(pattern,text):
            try:
                valid.add(validate_boleto({'linhaDigitavel':match.group()},nominal))
            except inter.InterError:
                continue
    if len(valid)!=1:
        _bad('LINHA DIGITÁVEL NÃO LOCALIZADA DE FORMA INEQUÍVOCA NO BOLETO OFICIAL. USE O BOLETO ORIGINAL.')
    return valid.pop()


def _verified_boleto(api,ch,data):
    boleto=data.get('boleto')
    if boleto is not None and not isinstance(boleto,dict):
        _bad('DADOS DO BOLETO EM FORMATO NÃO RECONHECIDO NO INTER.')
    # The bank sometimes has a PDF before both code fields are returned.
    # Only use the original PDF when neither representation is present.
    # If API fields conflict or are corrupt, stop rather than silently replace.
    if not boleto or all(boleto.get(k) in (None,'') for k in ('codigoBarras','linhaDigitavel')):
        return _line_from_official_pdf(api.pdf(ch['remote_id']),ch['amount'])
    return validate_boleto(boleto,ch['amount'])


def validate_pix(code):
    """Strict integrity check on the exact bank-returned BR Code."""
    if not isinstance(code,str) or not 20<=len(code.encode('utf-8'))<=512:
        _bad('PIX AINDA NÃO DISPONÍVEL OU EXTENSO DEMAIS PARA ESTA FATURA. USE O BOLETO ORIGINAL.')
    if (not code.isascii() or not code.startswith('000201') or 'br.gov.bcb.pix' not in code.lower()
            or not re.search(r'6304[0-9A-Fa-f]{4}$',code)
            or any(ord(c)<32 or ord(c)==127 for c in code)):
        _bad('PIX COPIA E COLA INVÁLIDO NO INTER.')
    expected=f'{crc_hqx(code[:-4].encode("utf-8"),0xffff):04X}'
    if code[-4:].upper()!=expected:
        _bad('INTEGRIDADE DO PIX NÃO CONFIRMADA. USE O BOLETO ORIGINAL.')
    return code


def _is_open(ch):
    return bool(ch and not ch.get('edit_pending') and ch['state'] in ('A_RECEBER','ATRASADO') and ch.get('remote_id'))


def fetch_invoice(db,api,ref,debtor,creditor):
    """Obtain a fresh authenticated GET and re-check the local charge.

    No use of cached payment codes for the custom document.
    """
    ch=inter.read_charge(db,ref)
    if not _is_open(ch) or not inter.receiver_matches(api.s,ch):
        _bad('COBRANÇA NÃO DISPONÍVEL PARA FATURA. ATUALIZE A SITUAÇÃO.')
    if (inter.digits(debtor.get('tax'))!=ch['payer_tax']
            or inter.digits(creditor.get('tax'))!=ch['creditor_tax']
            or (ch.get('creditor_id') is not None and creditor.get('id')!=ch['creditor_id'])):
        _bad('PAGADOR OU CREDOR DIVERGENTE. ATUALIZE A CONSULTA.')
    data=api.get(ch['remote_id'])
    state,_,_,pix=inter.checked_response(data,ch)
    if state not in ('A_RECEBER','ATRASADO'):
        _bad('A COBRANÇA NÃO ESTÁ MAIS EM ABERTO NO INTER. ATUALIZE A SITUAÇÃO.')
    remote=data['cobranca']
    payer=remote.get('pagador')
    if (not isinstance(payer,dict) or inter.digits(payer.get('cpfCnpj'))!=ch['payer_tax']
            or str(remote.get('dataVencimento'))!=str(ch['due'])):
        _bad('PAGADOR OU VENCIMENTO NÃO CONFIRMADO NO INTER.')
    payer_name=str(payer.get('nome') or debtor.get('name') or '').strip()
    creditor_name=str(ch.get('creditor_name') or creditor.get('name') or '').strip()
    if not payer_name or not creditor_name:
        _bad('DADOS DO PAGADOR OU CREDOR INCOMPLETOS.')
    pix=validate_pix(pix)
    if ch.get('edit_revision'):
        from ontera_installment_edit import verified_barcode,validated_updated_pix
        pix=validated_updated_pix(pix,ch['amount'])
        bar,line=verified_barcode(api,ch,data)
    else:
        bar,line=_verified_boleto(api,ch,data)
    emitted=remote.get('dataEmissao')
    try:
        issued=date.fromisoformat(str(emitted)[:10]) if emitted else None
    except ValueError:
        issued=None
    penalty,mora,_=inter.late_terms(ch)
    # A concurrent payment, cancellation, or contract update must not be ignored.
    current=inter.read_charge(db,ref)
    keys=('remote_id','amount','due','loan','number','payer_tax','creditor_tax','receiver_tax',
          'creditor_id','account','late_penalty_pct','late_mora_pct','late_window_days','edit_revision')
    if (not _is_open(current) or not inter.receiver_matches(api.s,current)
            or any(current.get(k)!=ch.get(k) for k in keys)):
        _bad('A COBRANÇA FOI ALTERADA. ATUALIZE A SITUAÇÃO.')
    return InvoiceData(
        ref=ch['ref'],contract=str(ch['loan']),installment=str(ch['number']),
        payer_name=payer_name,payer_tax=ch['payer_tax'],
        creditor_name=creditor_name,creditor_tax=ch['creditor_tax'],
        receiver_tax=ch.get('receiver_tax',ch['creditor_tax']),
        due=ch['due'],nominal=inter.amount(ch['amount']),issued=issued,
        penalty=penalty,mora=mora,line=line,barcode=bar,pix=pix,checked=inter.today())


def make_invoice(d, *, demonstration=False):
    """One-page A4 invoice with exact bank codes and a nonofficial layout."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.lib.utils import simpleSplit
    from reportlab.graphics.barcode.common import I2of5
    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing
    from reportlab.graphics import renderPDF

    if not demonstration:
        # Recheck before rendering. Never substitute a payment code.
        _,line=validate_boleto({'codigoBarras':d.barcode,'linhaDigitavel':d.line},d.nominal)
        pix=validate_pix(d.pix)
    else:
        # For the preview only. Always non-payable values, even if given real data.
        line='00000.00000 00000.000000 00000.000000 0 00000000000000'
        pix='DEMONSTRACAO - SEM PAGAMENTO'
    bar='0'*44 if demonstration else d.barcode
    W,H=A4
    out=BytesIO()
    p=canvas.Canvas(out,pagesize=A4,pageCompression=1)
    p.setTitle('Fatura ONTERA - '+str(d.contract)+' / '+str(d.installment))
    p.setAuthor('ONTERA')
    ink=colors.HexColor('#162b41')
    muted=colors.HexColor('#536576')
    border=colors.HexColor('#c7d1d9')
    bg=colors.HexColor('#f4f7f9')
    blue=colors.HexColor('#176087')
    white=colors.white
    black=colors.black
    # Top-origin layout helpers in points.
    def card(x,y,w,h,fill=white):
        p.setStrokeColor(border); p.setFillColor(fill); p.setLineWidth(.8)
        p.roundRect(x,H-y-h,w,h,9,stroke=1,fill=1)
    def txt(x,y,t,size=10,bold=False,color=ink,font=None,align='left'):
        p.setFillColor(color); p.setFont(font or ('Helvetica-Bold' if bold else 'Helvetica'),size)
        t=str(t)
        if align=='right': p.drawRightString(x,H-y,t)
        elif align=='center': p.drawCentredString(x,H-y,t)
        else: p.drawString(x,H-y,t)
    def rule(x,y,w):
        p.setStrokeColor(border); p.setLineWidth(.65)
        p.line(x,H-y,x+w,H-y)
    def block(x,y,t,w,size=11,bold=False,color=ink,maxlines=3):
        s=' '.join(str(t).split())
        font='Helvetica-Bold' if bold else 'Helvetica'
        while size>=7:
            lines=simpleSplit(s,font,size,w)
            if len(lines)<=maxlines and all(stringWidth(v,font,size)<=w for v in lines): break
            size-=.5
        else:
            _bad('DADOS EXTENSOS DEMAIS PARA A FATURA. UTILIZE O BOLETO ORIGINAL.')
        for i,l in enumerate(lines):
            txt(x,y+i*(size+3),l,size,bold,color)
    def money(v):
        return 'R$ '+f'{v:,.2f}'.replace(',','X').replace('.',',').replace('X','.')
    def doc(t):
        if len(t)==11: return f'{t[:3]}.{t[3:6]}.{t[6:9]}-{t[9:]}'
        if len(t)==14: return f'{t[:2]}.{t[2:5]}.{t[5:8]}/{t[8:12]}-{t[12:]}'
        return t
    def fmt(d): return d.strftime('%d/%m/%Y') if d else 'Não informado'

    # Header, with distinct original branding (not copied from the reference).
    x=42; right=W-42; width=right-x
    txt(x,63,'ONTERA',26,True,blue)
    txt(x,88,'FATURA DE COBRANÇA',17,True)
    card(right-173,42,173,89,bg)
    txt(right-159,61,'VALOR NOMINAL',9,True,muted)
    txt(right-14,86,money(d.nominal),20,True,align='right')
    txt(right-159,113,'VENCIMENTO',9,True,muted)
    txt(right-14,113,fmt(d.due),11,True,align='right')
    if demonstration:
        txt(x,134,'MODELO ILUSTRATIVO - NÃO PAGÁVEL',10,True,colors.HexColor('#8f2731'))
    # Full-width payer card; creditor/receiver remain verified internally.
    card(x,148,width,105)
    txt(x+14,168,'PAGADOR',9,True,muted)
    block(x+14,190,d.payer_name,width-28,13,True,maxlines=3)
    txt(x+14,239,'CPF/CNPJ: '+doc(d.payer_tax),9,False,muted)
    # Two panels retain the visual idea from the reference.
    left=291; gap=12; rx=x+left+gap; rw=right-rx
    top=269; height=341
    card(x,top,left,height)
    card(rx,top,rw,height)
    txt(x+15,291,'RESUMO DA FATURA',12,True)
    rule(x+15,304,left-30)
    txt(x+15,331,'CONTRATO',9,True,muted)
    txt(x+145,331,'PARCELA',9,True,muted)
    txt(x+15,353,d.contract,15,True)
    txt(x+145,353,d.installment,15,True)
    rule(x+15,374,left-30)
    txt(x+15,405,'Valor nominal da parcela',10,False,muted)
    txt(x+15,432,money(d.nominal),22,True)
    rule(x+15,455,left-30)
    txt(x+15,483,'Vencimento original',10,False,muted)
    txt(x+15,509,fmt(d.due),17,True)

    txt(rx+rw/2,292,'PAGUE VIA PIX',12,True,align='center')
    txt(rx+rw/2,307,'Escaneie pelo aplicativo do banco.',8.5,False,muted,align='center')
    qsize=144
    q=QrCodeWidget(pix,barLevel='M',barBorder=4,barFillColor=black)
    qx0,qy0,qx1,qy1=q.getBounds()
    scale=qsize/(qx1-qx0)
    draw=Drawing(qsize,qsize,transform=[scale,0,0,scale,-qx0*scale,-qy0*scale])
    draw.add(q)
    renderPDF.draw(draw,p,rx+(rw-qsize)/2,H-316-qsize)
    txt(rx+13,476,'PIX COPIA E COLA',9,True)
    txt(rx+rw-13,476,'sem quebras',7,False,muted,align='right')
    # Wrap the exact code without changing any character. The system also
    # retains the separate copy-to-clipboard button with the intact BR Code.
    mono='Courier'; fsize=6.6
    cap=int((rw-26)/stringWidth('0',mono,fsize))
    lines=[pix[i:i+cap] for i in range(0,len(pix),cap)]
    if len(lines)>13: _bad('PIX MUITO EXTENSO PARA ESTE MODELO. USE O BOLETO ORIGINAL.')
    for i,chunk in enumerate(lines):
        txt(rx+13,489+i*8.5,chunk,fsize,False,black,font=mono)
    txt(rx+13,600,'Pague somente uma vez.',8.3,True,muted)

    # Bank barcode + readable line. Interleaved 2 of 5 without a second DV.
    card(x,624,width,135)
    txt(x+15,645,'PAGUE COM O CÓDIGO DE BARRAS',10,True)
    bc=I2of5(bar,barWidth=.25*mm,ratio=3,barHeight=13*mm,
            checksum=0,bearers=0,quiet=1,lquiet=5*mm,rquiet=5*mm,humanReadable=False)
    bw=bc.width
    if bw>width-30: _bad('CÓDIGO DE BARRAS NÃO COUBE NO DOCUMENTO.')
    p.setFillColor(black); p.setStrokeColor(black)
    bc.drawOn(p,x+(width-bw)/2,H-701)
    txt(x+15,719,'LINHA DIGITÁVEL',9,True,muted)
    txt(W/2,741,line,10.7,True,black,font='Courier-Bold',align='center')
    # Clear distinction between a supplemental invoice and bank's official PDF.
    txt(x,779,'Fatura complementar. O boleto bancário original está disponível na ONTERA.',8.8,False,muted)
    txt(x,795,'Antes de pagar, confira os dados do beneficiário e o valor no aplicativo do banco.',8.8,False,muted)
    txt(x,810,'Dados consultados em '+fmt(d.checked)+'.',8.3,False,muted)
    if demonstration:
        txt(right,810,'NÃO PAGAR',8.3,True,colors.HexColor('#8f2731'),align='right')
    p.showPage(); p.save()
    return out.getvalue()
