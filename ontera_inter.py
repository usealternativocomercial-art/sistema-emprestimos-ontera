"""Integração exclusiva de cobrança Inter V3. Nenhum endpoint de pagamento/transferência."""
import base64
import json
import os
import re
import secrets
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

BASE = 'https://cdpj.partners.bancointer.com.br'
PATH = '/cobranca/v3/cobrancas'
ACTIVE = ('RESERVADA','EM_PROCESSAMENTO','A_RECEBER','ATRASADO','CANCELAMENTO','REVISAR','PROTESTO')
FINAL = ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')
SCHEMA = """
CREATE TABLE IF NOT EXISTS ontera_inter_charges (
    ref text PRIMARY KEY,
    installment bigint NOT NULL REFERENCES installments(id),
    loan integer NOT NULL,
    number integer NOT NULL,
    creditor_tax text NOT NULL,
    account text NOT NULL,
    payer_tax text NOT NULL,
    amount numeric(18,2) NOT NULL CHECK(amount>=2.50),
    due date NOT NULL,
    state text NOT NULL DEFAULT 'RESERVADA' CHECK(state IN
       ('RESERVADA','EM_PROCESSAMENTO','A_RECEBER','ATRASADO','CANCELAMENTO','REVISAR','PROTESTO',
        'RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')),
    remote_id uuid UNIQUE,
    pix_code text,
    pdf bytea,
    payment_id bigint UNIQUE REFERENCES payments(id),
    paid_amount numeric(18,2),
    paid_date date,
    paid_method text,
    message text,
    created_at timestamptz NOT NULL DEFAULT now(),
    checked_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS ontera_inter_active_installment
ON ontera_inter_charges(installment) WHERE state NOT IN ('CANCELADO','EXPIRADO','FALHA_EMISSAO');
CREATE INDEX IF NOT EXISTS ontera_inter_sync ON ontera_inter_charges(checked_at,created_at)
WHERE state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO');

-- Protege também Classic e Mobile que compartilham a base.
CREATE OR REPLACE FUNCTION ontera_inter_guard_payment() RETURNS trigger LANGUAGE plpgsql AS $f$
DECLARE iid bigint; pid bigint; allowed_ref text;
BEGIN
    IF TG_OP='UPDATE' THEN
        IF NEW.installment IS DISTINCT FROM OLD.installment THEN
            RAISE EXCEPTION 'ONTERA: nao altere a parcela de um pagamento';
        END IF;
    END IF;
    IF TG_OP='DELETE' THEN iid:=OLD.installment; pid:=OLD.id;
    ELSE iid:=NEW.installment; pid:=NEW.id; END IF;
    PERFORM id FROM installments WHERE id=iid FOR UPDATE;
    allowed_ref:=current_setting('ontera.inter_settlement_ref',true);
    IF EXISTS(SELECT 1 FROM ontera_inter_charges WHERE payment_id=pid) THEN
        RAISE EXCEPTION 'ONTERA: recebimento bancario Inter protegido; consulte a conciliacao';
    END IF;
    IF EXISTS(SELECT 1 FROM ontera_inter_charges WHERE installment=iid
       AND state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')
       AND NOT (TG_OP='INSERT' AND ref=COALESCE(allowed_ref,''))) THEN
        RAISE EXCEPTION 'ONTERA: BolePix em aberto; cancele e confirme no banco antes da baixa manual';
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;$f$;
DROP TRIGGER IF EXISTS ontera_inter_guard_payment ON payments;
CREATE TRIGGER ontera_inter_guard_payment BEFORE INSERT OR UPDATE OR DELETE ON payments
FOR EACH ROW EXECUTE FUNCTION ontera_inter_guard_payment();

CREATE OR REPLACE FUNCTION ontera_inter_guard_agreement() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
    IF NEW.state NOT IN ('PENDENTE','ATIVADA') THEN RETURN NEW; END IF;
    PERFORM id FROM installments WHERE loan=NEW.source_loan ORDER BY id FOR UPDATE;
    IF EXISTS(SELECT 1 FROM ontera_inter_charges c JOIN installments i ON i.id=c.installment
       WHERE i.loan=NEW.source_loan AND c.state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')) THEN
       RAISE EXCEPTION 'ONTERA: cancele BolePix em aberto antes de renegociar';
    END IF;
    RETURN NEW;
END;$f$;
DROP TRIGGER IF EXISTS ontera_inter_guard_agreement ON renegotiations;
CREATE TRIGGER ontera_inter_guard_agreement BEFORE INSERT OR UPDATE ON renegotiations
FOR EACH ROW EXECUTE FUNCTION ontera_inter_guard_agreement();
"""
BALANCE = """
SELECT i.id,i.loan,i.number,i.due,p.tax AS payer_tax,p.name AS payer_name,
       c.tax AS creditor_tax,
       i.capital+i.interest-COALESCE(s.paid,0)+COALESCE(s.charges,0)-COALESCE(s.discount,0) AS balance,
       EXISTS(SELECT 1 FROM renegotiations r WHERE
         (r.source_loan=i.loan AND r.state<>'CANCELADA') OR
         (r.new_loan=i.loan AND r.state<>'ATIVADA')) AS blocked
FROM installments i JOIN loans l ON l.id=i.loan
JOIN people p ON p.id=l.client JOIN people c ON c.id=l.creditor
LEFT JOIN (SELECT SUM(amount) paid,SUM(charges) charges,SUM(discount) discount
 FROM payments WHERE installment=%s AND NOT reversed) s ON true WHERE i.id=%s
"""

class InterError(Exception):
    pass

def digits(x):
    return re.sub(r'[^0-9]','',str(x or ''))

def enabled(value):
    return str(value).strip().lower() in ('true','1','sim','yes')

def today():
    return datetime.now(ZoneInfo('America/Sao_Paulo')).date()

def amount(value):
    try:
        v=Decimal(str(value))
        if not v.is_finite() or v != v.quantize(Decimal('0.01')):
            raise ValueError()
        return v
    except (InvalidOperation, ValueError, TypeError):
        raise InterError('VALOR BANCÁRIO INVÁLIDO.')

def normalize_uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise InterError('IDENTIFICADOR BANCÁRIO INVÁLIDO.')

def paid_day(value):
    try:
        value=str(value)
        if 'T' in value:
            dt=datetime.fromisoformat(value.replace('Z','+00:00'))
            if dt.tzinfo is None:
                raise ValueError()
            d=dt.astimezone(ZoneInfo('America/Sao_Paulo')).date()
        else:
            d=date.fromisoformat(value)
        if d>today(): raise ValueError()
        return d
    except (ValueError, TypeError):
        raise InterError('DATA DE RECEBIMENTO NÃO CONFIRMADA.')

class Settings:
    def __init__(self,get):
        self.id=str(get('INTER_CLIENT_ID') or '').strip()
        self.secret=str(get('INTER_CLIENT_SECRET') or '').strip()
        self.cert=str(get('INTER_CERT_PEM') or '').strip().replace('\\n','\n')
        self.key=str(get('INTER_KEY_PEM') or '').strip().replace('\\n','\n')
        self.account=digits(get('INTER_ACCOUNT')).lstrip('0')
        self.tax=digits(get('INTER_CREDITOR_TAX'))
        self.enabled=enabled(get('INTER_ENABLED'))
    def validate(self):
        if not (self.id and self.secret and self.account and len(self.tax) in (11,14)):
            raise InterError('CONFIGURE CLIENT ID, CLIENT SECRET, CONTA E CPF/CNPJ DO CREDOR INTER.')
        if '-----BEGIN CERTIFICATE-----' not in self.cert or not re.search(r'-----BEGIN (?:RSA |EC )?PRIVATE KEY-----',self.key):
            raise InterError('CONFIGURE O CERTIFICADO E A CHAVE PRIVADA PEM DO INTER.')

class API:
    """mTLS com verificação TLS normal, sem redirecionamento nem repetição de POST."""
    def __init__(self,settings,write=False):
        settings.validate()
        self.s=settings
        self.scope='boleto-cobranca.read'+(' boleto-cobranca.write' if write else '')
        self.write=write
        self.token=''
        self.until=0
    def __enter__(self):
        import requests
        self.tmp=tempfile.TemporaryDirectory(prefix='ontera-inter-')
        self.session=requests.Session()
        self.session.trust_env=False
        try:
            paths=[]
            for fname,content in (('cert.pem',self.s.cert),('key.pem',self.s.key)):
                path=os.path.join(self.tmp.name,fname)
                fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
                with os.fdopen(fd,'w') as f: f.write(content+'\n')
                paths.append(path)
            self.session.cert=tuple(paths)
            return self
        except Exception:
            self.__exit__(None,None,None)
            raise
    def __exit__(self,*args):
        self.session.close()
        self.tmp.cleanup()
    def request(self,method,path,**kwargs):
        import requests
        try:
            r=self.session.request(method,BASE+path,timeout=(5,15),allow_redirects=False,**kwargs)
        except (requests.RequestException,OSError,ValueError):
            raise InterError('NÃO FOI POSSÍVEL CONFIRMAR A RESPOSTA DO INTER. CONFIRA CERTIFICADO, CONEXÃO E PERMISSÕES.') from None
        if not 200<=r.status_code<300:
            raise InterError(f'INTER RETORNOU HTTP {r.status_code}. CONFIRA PERMISSÕES, DADOS E DISPONIBILIDADE.')
        return r
    def auth(self):
        if self.token and time.monotonic()<self.until:
            return self.token
        r=self.request('POST','/oauth/v2/token',data={
            'client_id':self.s.id,'client_secret':self.s.secret,'grant_type':'client_credentials','scope':self.scope})
        try:
            d=r.json()
            token=d['access_token']
            if not isinstance(token,str) or not token: raise ValueError()
            self.token=token
            self.until=time.monotonic()+max(0,min(int(d.get('expires_in',3600)),3600)-60)
        except (ValueError,TypeError,KeyError):
            raise InterError('AUTENTICAÇÃO DO INTER SEM TOKEN VÁLIDO.') from None
        return self.token
    def call(self,method,path,**kwargs):
        if method!='GET' and not self.write:
            raise InterError('OPERAÇÃO NÃO PERMITIDA NO MODO DE CONSULTA.')
        return self.request(method,PATH+path,headers={'Authorization':'Bearer '+self.auth(),
              'x-conta-corrente':self.s.account,'Accept':'application/json'},**kwargs)
    @staticmethod
    def object(response):
        try:
            data=response.json()
            if not isinstance(data,dict): raise ValueError()
            return data
        except (ValueError,TypeError):
            raise InterError('RESPOSTA DO INTER EM FORMATO NÃO RECONHECIDO.') from None
    def issue(self,payload):
        return normalize_uuid(self.object(self.call('POST','',json=payload)).get('codigoSolicitacao'))
    def get(self,remote):
        return self.object(self.call('GET','/'+normalize_uuid(remote)))
    def find(self,charge):
        data=self.object(self.call('GET','',params={'dataInicial':str(charge['due']),
            'dataFinal':str(charge['due']),'filtrarDataPor':'VENCIMENTO','seuNumero':charge['ref'],
            'paginacao.itensPorPagina':100}))
        records=data.get('cobrancas')
        if not isinstance(records,list): raise InterError('CONSULTA DE RECUPERAÇÃO NÃO CONFIRMADA.')
        matches=[x for x in records if isinstance(x,dict) and (x.get('cobranca') or x).get('seuNumero')==charge['ref']]
        if len(matches)!=1 or data.get('totalPaginas',1)>1:
            raise InterError('EMISSÃO NÃO LOCALIZADA DE FORMA INEQUÍVOCA. NÃO REEMITA; CONFIRA NO INTER.')
        return normalize_uuid((matches[0].get('cobranca') or matches[0]).get('codigoSolicitacao'))
    def pdf(self,remote):
        r=self.call('GET','/'+normalize_uuid(remote)+'/pdf')
        try:
            data=r.content if r.content.startswith(b'%PDF-') else base64.b64decode(self.object(r)['pdf'],validate=True)
        except (KeyError,TypeError,ValueError):
            raise InterError('PDF DO INTER AINDA INDISPONÍVEL.') from None
        if not data.startswith(b'%PDF-') or len(data)>5_000_000:
            raise InterError('PDF DO INTER INVÁLIDO.')
        return data
    def cancel(self,remote,reason):
        self.call('POST','/'+normalize_uuid(remote)+'/cancelar',json={'motivoCancelamento':reason})

def initialize(db):
    with db() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(2706380)')
        # Avoid recompiling triggers on each worker invocation.
        exists=conn.execute("SELECT to_regclass('ontera_inter_charges') AS tbl").fetchone()['tbl']
        if not exists:
            conn.execute(SCHEMA)

def balance(conn,iid):
    if not conn.execute('SELECT id FROM installments WHERE id=%s FOR UPDATE',(iid,)).fetchone():
        raise InterError('PARCELA NÃO LOCALIZADA.')
    return conn.execute(BALANCE,(iid,iid)).fetchone()

def has_ip(conn,iid):
    if not conn.execute("SELECT to_regclass('ontera_ip_charges') AS tbl").fetchone()['tbl']:
        return False
    return bool(conn.execute("""SELECT 1 FROM ontera_ip_charges WHERE installment=%s
      AND state IN ('EMISSAO','ABERTA','REVISAR') LIMIT 1""",(iid,)).fetchone())

def payer_data(person,fields):
    tax=digits(person['tax'])
    if len(tax) not in (11,14) or len(set(tax))==1:
        raise InterError('CPF/CNPJ DO CLIENTE INVÁLIDO.')
    cep=digits(fields.get('cep'))
    uf=str(fields.get('uf','')).strip().upper()
    if len(cep)!=8 or uf not in 'AC AL AP AM BA CE DF ES GO MA MT MS MG PA PB PR PE PI RJ RN RS RO RR SC SP SE TO'.split():
        raise InterError('PREENCHA CEP E UF VÁLIDOS.')
    d={'nome':str(person['name']).strip(),'cpfCnpj':tax,'tipoPessoa':'FISICA' if len(tax)==11 else 'JURIDICA',
       'cep':cep,'uf':uf}
    for field in ('endereco','numero','bairro','cidade'):
        d[field]=str(fields.get(field,'')).strip()
        if not d[field]: raise InterError('CONFIRME TODOS OS CAMPOS DO ENDEREÇO DO PAGADOR.')
    return d

def reserve(db,s,iid,expected,payer,days):
    if not s.enabled: raise InterError('EMISSÃO INTER DESATIVADA.')
    s.validate()
    with db() as conn:
        current=balance(conn,iid)
        if current['blocked']: raise InterError('PARCELA VINCULADA A RENEGOCIAÇÃO NÃO ELEGÍVEL.')
        if digits(current['creditor_tax'])!=s.tax or digits(current['payer_tax'])!=payer['cpfCnpj'] or current['payer_name'].strip()!=payer['nome']:
            raise InterError('CREDOR OU CLIENTE ALTERADO. CONFIRA O CONTRATO.')
        if amount(current['balance'])!=amount(expected) or not Decimal('2.50')<=amount(expected)<=Decimal('99999999.99'):
            raise InterError('SALDO ALTERADO OU VALOR FORA DO LIMITE DO INTER (R$ 2,50 A R$ 99.999.999,99).')
        if current['due']<today(): raise InterError('PARCELA VENCIDA: NÃO ALTERAMOS O VENCIMENTO ORIGINAL NEM EMITIMOS NOVA DÍVIDA.')
        if current['due']==today() and datetime.now(ZoneInfo('America/Sao_Paulo')).hour>=20:
            raise InterError('HORÁRIO DE EMISSÃO PARA VENCIMENTO HOJE ENCERRADO.')
        if has_ip(conn,iid): raise InterError('EXISTE COBRANÇA INFINITEPAY EM ABERTO. CONCILIE PRIMEIRO.')
        if conn.execute("""SELECT 1 FROM ontera_inter_charges WHERE installment=%s AND
          state NOT IN ('CANCELADO','EXPIRADO','FALHA_EMISSAO')""",(iid,)).fetchone():
            raise InterError('JÁ EXISTE UMA COBRANÇA PARA ESTA PARCELA.')
        ref='O'+secrets.token_hex(7).upper()
        conn.execute("""INSERT INTO ontera_inter_charges(ref,installment,loan,number,creditor_tax,account,payer_tax,amount,due)
          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",(ref,iid,current['loan'],current['number'],s.tax,s.account,payer['cpfCnpj'],expected,current['due']))
    return ref,{'seuNumero':ref,'valorNominal':float(expected),'dataVencimento':str(current['due']),
                'numDiasAgenda':days,'pagador':payer}

def mark_error(db,ref,message):
    with db() as conn:
        conn.execute("""UPDATE ontera_inter_charges SET message=%s,checked_at=now()
          WHERE ref=%s AND state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')""",(message,ref))

def issue(db,api,iid,expected,payer,days):
    # Authenticate first: a config failure does not reserve a nonexistent issue.
    api.auth()
    ref,payload=reserve(db,api.s,iid,expected,payer,days)
    try:
        remote=api.issue(payload)
        with db() as c:
            c.execute("""UPDATE ontera_inter_charges SET remote_id=%s,state='EM_PROCESSAMENTO'
                WHERE ref=%s AND state='RESERVADA'""",(remote,ref))
    except InterError as e:
        mark_error(db,ref,str(e)+' RESERVA MANTIDA PARA EVITAR DUPLICIDADE.')
        raise InterError('EMISSÃO NÃO CONFIRMADA; RESERVA MANTIDA. ATUALIZE A CONSULTA, NÃO REEMITA.') from None
    return ref

def checked_response(data,ch):
    """Trust only an authenticated GET to the known bank account, never user/webhook JSON."""
    c=data.get('cobranca')
    if not isinstance(c,dict): raise InterError('RESPOSTA SEM DADOS DA COBRANÇA.')
    if (normalize_uuid(c.get('codigoSolicitacao'))!=str(ch['remote_id'])
        or c.get('seuNumero')!=ch['ref'] or amount(c.get('valorNominal'))!=ch['amount']):
        raise InterError('IDENTIDADE OU VALOR DIVERGENTE NO INTER.')
    if c.get('dataVencimento') is not None and str(c['dataVencimento'])!=str(ch['due']):
        raise InterError('VENCIMENTO ALTERADO NO INTER.')
    p=c.get('pagador')
    if isinstance(p,dict) and p.get('cpfCnpj') and digits(p['cpfCnpj'])!=ch['payer_tax']:
        raise InterError('PAGADOR DIVERGENTE NO INTER.')
    state=c.get('situacao')
    if state not in ('EM_PROCESSAMENTO','A_RECEBER','ATRASADO','PROTESTO','MARCADO_RECEBIDO')+FINAL:
        raise InterError('SITUAÇÃO BANCÁRIA NÃO RECONHECIDA.')
    if state=='RECEBIDO':
        if c.get('origemRecebimento') not in ('PIX','BOLETO'):
            raise InterError('FORMA DO RECEBIMENTO NÃO CONFIRMADA.')
        if amount(c.get('valorTotalRecebido'))!=ch['amount']:
            raise InterError('VALOR RECEBIDO DIVERGENTE; CONFERÊNCIA MANUAL NECESSÁRIA.')
        d=paid_day(c.get('dataSituacao') or c.get('dataHoraSituacao'))
        return state,d,c['origemRecebimento'],None
    pix=data.get('pix') or {}
    code=pix.get('pixCopiaECola') if isinstance(pix,dict) else None
    if not isinstance(code,str) or not code.startswith('000201') or not 20<=len(code)<=4096:
        code=None
    return state,None,None,code

def read_charge(db,ref):
    with db() as conn:
        return conn.execute('SELECT * FROM ontera_inter_charges WHERE ref=%s',(ref,)).fetchone()

def sync_one(db,api,ref):
    ch=read_charge(db,ref)
    if not ch or ch['state'] in FINAL: return False
    if ch['account']!=api.s.account or ch['creditor_tax']!=api.s.tax:
        raise InterError('CONTA DE ORIGEM DA COBRANÇA NÃO CONFERE.')
    if not ch['remote_id']:
        remote=api.find(ch)
        with db() as conn:
            conn.execute('UPDATE ontera_inter_charges SET remote_id=%s WHERE ref=%s AND remote_id IS NULL',(remote,ref))
        ch=read_charge(db,ref)
    data=api.get(ch['remote_id'])
    try:
        state,d,method,pix=checked_response(data,ch)
    except InterError as e:
        with db() as conn:
            conn.execute("""UPDATE ontera_inter_charges SET state='REVISAR',message=%s,checked_at=now()
                WHERE ref=%s AND state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')""",(str(e),ref))
        return False
    if state=='MARCADO_RECEBIDO': state='REVISAR'
    pdf=None
    if state in ('A_RECEBER','ATRASADO') and not ch['pdf']:
        try: pdf=api.pdf(ch['remote_id'])
        except InterError: pass
    with db() as conn:
        current=balance(conn,ch['installment'])
        locked=conn.execute('SELECT * FROM ontera_inter_charges WHERE ref=%s FOR UPDATE',(ref,)).fetchone()
        if locked['state'] in FINAL: return False
        if state=='RECEBIDO':
            if (current['blocked'] or current['balance']!=locked['amount'] or digits(current['creditor_tax'])!=locked['creditor_tax']
                or digits(current['payer_tax'])!=locked['payer_tax']):
                conn.execute("UPDATE ontera_inter_charges SET state='REVISAR', message=%s,paid_amount=%s,paid_date=%s,paid_method=%s,checked_at=now() WHERE ref=%s",
                             ('PAGAMENTO BANCÁRIO CONFIRMADO, MAS SALDO/CREDOR/PAGADOR ALTERADO. NÃO LANÇADO.',locked['amount'],d,method,ref))
                return False
            conn.execute("SELECT set_config('ontera.inter_settlement_ref',%s,true)",(ref,))
            payment=conn.execute("""INSERT INTO payments(installment,paid,amount,charges,discount,memo)
                VALUES(%s,%s,%s,0,0,%s) RETURNING id""",(locked['installment'],d,locked['amount'],'BANCO INTER — '+method+' — '+ref)).fetchone()['id']
            conn.execute("""UPDATE ontera_inter_charges SET state='RECEBIDO',payment_id=%s,
                paid_amount=amount,paid_date=%s,paid_method=%s,message=NULL,checked_at=now() WHERE ref=%s""",(payment,d,method,ref))
            return True
        # Do not return a cancelled-request charge to payable display while the bank processes.
        if locked['state']=='CANCELAMENTO' and state not in FINAL: state='CANCELAMENTO'
        conn.execute("""UPDATE ontera_inter_charges SET state=%s,pix_code=COALESCE(%s,pix_code),
           pdf=COALESCE(%s,pdf),message=%s,checked_at=now() WHERE ref=%s""",
           (state,pix,pdf,'MARCADO COMO RECEBIDO NÃO É COMPROVANTE BANCÁRIO.' if state=='REVISAR' else None,ref))
    return False

def sync_batch(db,api,limit=30):
    with db() as conn:
        refs=conn.execute("""SELECT ref FROM ontera_inter_charges WHERE account=%s AND creditor_tax=%s
            AND state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')
            ORDER BY checked_at NULLS FIRST,created_at LIMIT %s""",(api.s.account,api.s.tax,limit)).fetchall()
    total=errors=0
    for row in refs:
        try: total+=int(sync_one(db,api,row['ref']))
        except InterError as e:
            mark_error(db,row['ref'],str(e)); errors+=1
        # Moderate API request rate.
        time.sleep(0.35)
    return len(refs),total,errors

def cancel_charge(db,api,ref,reason):
    ch=read_charge(db,ref)
    if not ch or ch['state'] not in ('A_RECEBER','ATRASADO','EM_PROCESSAMENTO','PROTESTO','CANCELAMENTO') or not ch['remote_id']:
        raise InterError('COBRANÇA NÃO DISPONÍVEL PARA CANCELAMENTO.')
    if ch['account']!=api.s.account or ch['creditor_tax']!=api.s.tax: raise InterError('CONTA INTER NÃO CONFERE.')
    if not reason.strip() or len(reason)>50: raise InterError('INFORME O MOTIVO (ATÉ 50 CARACTERES).')
    api.auth()
    with db() as conn:
        n=conn.execute("""UPDATE ontera_inter_charges SET state='CANCELAMENTO',message='AGUARDANDO CONFIRMAÇÃO DO BANCO'
          WHERE ref=%s AND state IN ('A_RECEBER','ATRASADO','EM_PROCESSAMENTO','PROTESTO','CANCELAMENTO')""",(ref,)).rowcount
        if n!=1: raise InterError('SITUAÇÃO ALTERADA; ATUALIZE ANTES DE CANCELAR.')
    api.cancel(ch['remote_id'],reason.strip())
