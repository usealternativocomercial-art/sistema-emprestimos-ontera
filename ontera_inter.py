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
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from zoneinfo import ZoneInfo

BASE = 'https://cdpj.partners.bancointer.com.br'
PATH = '/cobranca/v3/cobrancas'
ACTIVE = ('RESERVADA','EM_PROCESSAMENTO','A_RECEBER','ATRASADO','CANCELAMENTO','REVISAR','PROTESTO')
FINAL = ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')
LATE_PENALTY_PCT = Decimal('20.00')
LATE_MORA_PCT = Decimal('20.00')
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
MIGRATION_381 = """
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS receiver_tax text;
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS creditor_id bigint;
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS creditor_name text;
UPDATE ontera_inter_charges SET receiver_tax=creditor_tax WHERE receiver_tax IS NULL;
UPDATE ontera_inter_charges ch SET creditor_id=l.creditor, creditor_name=p.name
FROM installments i JOIN loans l ON l.id=i.loan JOIN people p ON p.id=l.creditor
WHERE ch.installment=i.id AND ch.creditor_id IS NULL
AND regexp_replace(p.tax,'[^0-9]','','g')=ch.creditor_tax;
ALTER TABLE ontera_inter_charges ALTER COLUMN receiver_tax SET NOT NULL;
CREATE INDEX IF NOT EXISTS ontera_inter_receiver_sync
ON ontera_inter_charges(account,receiver_tax,checked_at,created_at)
WHERE state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO');
"""
MIGRATION_387 = """
-- Snapshot of the terms used at issuance. Existing charges retain zero rates.
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS late_penalty_pct numeric(5,2) NOT NULL DEFAULT 0 CHECK(late_penalty_pct>=0 AND late_penalty_pct<=100);
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS late_mora_pct numeric(5,2) NOT NULL DEFAULT 0 CHECK(late_mora_pct>=0 AND late_mora_pct<=100);
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS late_window_days smallint NOT NULL DEFAULT 0 CHECK(late_window_days BETWEEN 0 AND 60);
"""
BALANCE = """
SELECT i.id,i.loan,i.number,i.due,p.tax AS payer_tax,p.name AS payer_name,
       c.tax AS creditor_tax,c.id AS creditor_id,c.name AS creditor_name,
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

class InterHTTPError(InterError):
    def __init__(self,status_code):
        self.status_code=status_code
        super().__init__(f"INTER RETORNOU HTTP {status_code}. CONFIRA PERMISSÕES, DADOS E DISPONIBILIDADE.")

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
        self.centralized=enabled(get('INTER_CENTRALIZED_RECEIPTS'))
        # One-time opt-in for contracts covered by the legal review.
        self.late_fees=enabled(get('INTER_LATE_FEES_ENABLED'))
    def validate(self):
        if not (self.id and self.secret and self.account and len(self.tax) in (11,14)):
            raise InterError('CONFIGURE CLIENT ID, CLIENT SECRET, CONTA E CPF/CNPJ DO TITULAR DA CONTA INTER.')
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
            raise InterHTTPError(r.status_code)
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
    def edit(self,remote,payload):
        if not self.write or not self.s.enabled:
            raise InterError('EDIÇÃO NÃO PERMITIDA.')
        if not payload or set(payload)-{'dataVencimento','valorNominal'}:
            raise InterError('DADOS DA EDIÇÃO INVÁLIDOS.')
        return self.object(self.call('PATCH','/'+normalize_uuid(remote),json=payload))
    def edit_status(self,code):
        return self.object(self.call('GET','/edicao/'+normalize_uuid(code)))
    def cancel(self,remote,reason):
        self.call('POST','/'+normalize_uuid(remote)+'/cancelar',json={'motivoCancelamento':reason})

def initialize(db):
    with db() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(2706380)')
        # Avoid recompiling triggers on each worker invocation.
        exists=conn.execute("SELECT to_regclass('ontera_inter_charges') AS tbl").fetchone()['tbl']
        if not exists:
            conn.execute(SCHEMA)
        migrated=conn.execute("""SELECT EXISTS(SELECT 1 FROM pg_attribute
            WHERE attrelid=to_regclass('ontera_inter_charges') AND attname='receiver_tax'
            AND attnotnull AND NOT attisdropped) AS ready""").fetchone()['ready']
        if not migrated:
            conn.execute(MIGRATION_381)
        fees_ready=conn.execute("""SELECT count(*)=3 AS ready FROM pg_attribute
            WHERE attrelid=to_regclass('ontera_inter_charges')
            AND attname IN ('late_penalty_pct','late_mora_pct','late_window_days')
            AND attnotnull AND NOT attisdropped""").fetchone()['ready']
        if not fees_ready:
            conn.execute(MIGRATION_387)
        from ontera_installment_edit import initialize_locked
        initialize_locked(conn)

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

def beneficiary_data(creditor,fields):
    """Name/document are taken from the original contract, not free text."""
    tax=digits(creditor['tax'])
    name=str(creditor['name']).strip()
    if len(tax) not in (11,14) or len(set(tax))==1 or not name:
        raise InterError('CPF/CNPJ OU NOME DO CREDOR INVÁLIDO.')
    cep=digits(fields.get('cep'))
    uf=str(fields.get('uf','')).strip().upper()
    if len(cep)!=8 or uf not in 'AC AL AP AM BA CE DF ES GO MA MT MS MG PA PB PR PE PI RJ RN RS RO RR SC SP SE TO'.split():
        raise InterError('PREENCHA CEP E UF VÁLIDOS DO CREDOR BENEFICIÁRIO.')
    out={'nome':name,'cpfCnpj':tax,'tipoPessoa':'FISICA' if len(tax)==11 else 'JURIDICA','cep':cep,'uf':uf}
    for key in ('endereco','bairro','cidade'):
        out[key]=str(fields.get(key,'')).strip()
        if not out[key]: raise InterError('CONFIRME OS DADOS DO CREDOR BENEFICIÁRIO.')
    return out

def receiver_matches(s,ch):
    return ch['account']==s.account and ch.get('receiver_tax',ch['creditor_tax'])==s.tax

def authorized_beneficiary(s,current,expected_creditor=None,beneficiary=None,authorized=False):
    """Validate current creditor identity and the bank-approved centralized mode."""
    tax=digits(current['creditor_tax'])
    if len(tax) not in (11,14): raise InterError('DOCUMENTO DO CREDOR INVÁLIDO.')
    if expected_creditor is not None and (current['creditor_id']!=expected_creditor['id']
          or tax!=digits(expected_creditor['tax'])
          or current['creditor_name'].strip()!=str(expected_creditor['name']).strip()):
        raise InterError('CREDOR DO CONTRATO ALTERADO. ATUALIZE A CONSULTA.')
    if tax==s.tax:
        if beneficiary is not None:
            raise InterError('CREDOR PRÓPRIO NÃO DEVE TER BENEFICIÁRIO TERCEIRO.')
        return None
    if not s.centralized or authorized is not True or expected_creditor is None:
        raise InterError('EMISSÃO CENTRALIZADA REQUER AUTORIZAÇÃO DO INTER E CONFIRMAÇÃO DO CREDOR.')
    if not isinstance(beneficiary,dict):
        raise InterError('INFORME O BENEFICIÁRIO FINAL.')
    # Rebuild from the actual, freshly read creditor, never trust a supplied name/tax.
    actual={'tax':tax,'name':current['creditor_name']}
    canonical=beneficiary_data(actual,beneficiary)
    if canonical!=beneficiary:
        raise InterError('BENEFICIÁRIO FINAL NÃO CORRESPONDE AO CREDOR DO CONTRATO.')
    return canonical

def reserve(db,s,iid,expected,payer,days,*,expected_creditor=None,beneficiary=None,authorized=False):
    if not s.enabled: raise InterError('EMISSÃO INTER DESATIVADA.')
    s.validate()
    if type(days) is not int or not 0<=days<=60:
        raise InterError('DIAS PARA RECEBIMENTO DEVE SER UM INTEIRO DE 0 A 60.')
    penalty,mora=(LATE_PENALTY_PCT,LATE_MORA_PCT) if s.late_fees else (Decimal('0'),Decimal('0'))
    with db() as conn:
        current=balance(conn,iid)
        if current['blocked']: raise InterError('PARCELA VINCULADA A RENEGOCIAÇÃO NÃO ELEGÍVEL.')
        if digits(current['payer_tax'])!=payer['cpfCnpj'] or current['payer_name'].strip()!=payer['nome']:
            raise InterError('CLIENTE ALTERADO. CONFIRA O CONTRATO.')
        final_beneficiary=authorized_beneficiary(s,current,expected_creditor,beneficiary,authorized)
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
        conn.execute("""INSERT INTO ontera_inter_charges(ref,installment,loan,number,creditor_tax,receiver_tax,creditor_id,creditor_name,account,payer_tax,amount,due,late_penalty_pct,late_mora_pct,late_window_days)
          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",(ref,iid,current['loan'],current['number'],digits(current['creditor_tax']),s.tax,current['creditor_id'],current['creditor_name'],s.account,payer['cpfCnpj'],expected,current['due'],penalty,mora,days))
    payload={'seuNumero':ref,'valorNominal':float(expected),'dataVencimento':str(current['due']),
             'numDiasAgenda':days,'pagador':payer}
    if final_beneficiary is not None:
        payload['beneficiarioFinal']=final_beneficiary
    if penalty:
        payload['multa']={'codigo':'PERCENTUAL','taxa':float(penalty)}
    if mora:
        payload['mora']={'codigo':'TAXAMENSAL','taxa':float(mora)}
    return ref,payload

def mark_error(db,ref,message):
    with db() as conn:
        conn.execute("""UPDATE ontera_inter_charges SET message=%s,checked_at=now()
          WHERE ref=%s AND state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')
          AND edit_pending IS NULL""",(message,ref))

def issue(db,api,iid,expected,payer,days,**authorization):
    # Authenticate first: a config failure does not reserve a nonexistent issue.
    api.auth()
    ref,payload=reserve(db,api.s,iid,expected,payer,days,**authorization)
    try:
        remote=api.issue(payload)
        with db() as c:
            c.execute("""UPDATE ontera_inter_charges SET remote_id=%s,state='EM_PROCESSAMENTO'
                WHERE ref=%s AND state='RESERVADA'""",(remote,ref))
    except InterError as e:
        mark_error(db,ref,str(e)+' RESERVA MANTIDA PARA EVITAR DUPLICIDADE.')
        raise InterError('EMISSÃO NÃO CONFIRMADA; RESERVA MANTIDA. ATUALIZE A CONSULTA, NÃO REEMITA.') from None
    return ref

def late_terms(ch):
    """Old charges retain their original zero rates."""
    penalty=amount(ch.get('late_penalty_pct',0))
    mora=amount(ch.get('late_mora_pct',0))
    days=ch.get('late_window_days',0)
    if not (0<=penalty<=100 and 0<=mora<=100 and type(days) is int and 0<=days<=60):
        raise InterError('ENCARGOS ORIGINAIS INVÁLIDOS; CONFIRA A COBRANÇA.')
    return penalty,mora,days

def verify_late_terms(c,ch):
    """Check registered bank terms against the issuance snapshot."""
    penalty,mora,_=late_terms(ch)
    for name,code,rate in (('multa','PERCENTUAL',penalty),('mora','TAXAMENSAL',mora)):
        if not rate:
            continue
        item=c.get(name)
        if not isinstance(item,dict) or item.get('codigo')!=code or amount(item.get('taxa'))!=rate:
            raise InterError('ENCARGOS REGISTRADOS NO INTER NÃO CONFEREM; CONSULTE O BANCO.')
    if (penalty or mora) and str(c.get('dataVencimento'))!=str(ch['due']):
        raise InterError('VENCIMENTO ORIGINAL NÃO CONFIRMADO NO INTER.')

def payment_values(c,ch,d):
    """Return bank-confirmed gross and actual additional amount, not an estimate."""
    gross=amount(c.get('valorTotalRecebido'))
    nominal=amount(ch['amount'])
    extra=gross-nominal
    penalty,mora,days=late_terms(ch)
    if extra<0 or (extra>0 and not (penalty or mora)):
        raise InterError('VALOR RECEBIDO DIVERGENTE; CONFERÊNCIA MANUAL NECESSÁRIA.')
    if penalty or mora:
        verify_late_terms(c,ch)
        if c.get('descontos') or c.get('desconto'):
            raise InterError('DESCONTO NO INTER NÃO PREVISTO; CONFERÊNCIA MANUAL NECESSÁRIA.')
    if extra>0:
        elapsed=(d-ch['due']).days
        if elapsed<=0 or elapsed>days:
            raise InterError('ENCARGOS FORA DO PERÍODO DA COBRANÇA; CONFERÊNCIA MANUAL.')
        # Broad sanity ceiling, not a calculation of what the payer owes.
        # Allow a whole month per 28 days and rounding of each fee separately.
        # Never compute or add a fee locally.
        months=(elapsed+27)//28
        ceiling=(nominal*(penalty+mora*months)/100).quantize(Decimal('0.01'),rounding=ROUND_CEILING)+Decimal('0.02')
        if extra>ceiling:
            raise InterError('ACRÉSCIMO BANCÁRIO FORA DO LIMITE DE CONFERÊNCIA; NÃO LANÇADO.')
    return gross,extra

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
    # Some documented GET payloads omit beneficiarioFinal. If supplied, it must
    # agree with the original creditor. A third-party issuance never omits it in POST.
    if ch.get('receiver_tax',ch['creditor_tax'])!=ch['creditor_tax']:
        benefits=[b for b in (c.get('beneficiarioFinal'),data.get('beneficiarioFinal')) if b is not None]
        if any(not isinstance(b,dict) or digits(b.get('cpfCnpj'))!=ch['creditor_tax'] for b in benefits):
            raise InterError('BENEFICIÁRIO FINAL DIVERGENTE NO INTER.')
    state=c.get('situacao')
    if state not in ('EM_PROCESSAMENTO','A_RECEBER','ATRASADO','PROTESTO','MARCADO_RECEBIDO')+FINAL:
        raise InterError('SITUAÇÃO BANCÁRIA NÃO RECONHECIDA.')
    if state in ('A_RECEBER','ATRASADO'):
        verify_late_terms(c,ch)
    if state=='RECEBIDO':
        if c.get('origemRecebimento') not in ('PIX','BOLETO'):
            raise InterError('FORMA DO RECEBIMENTO NÃO CONFIRMADA.')
        d=paid_day(c.get('dataSituacao') or c.get('dataHoraSituacao'))
        payment_values(c,ch,d)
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
    if ch.get('edit_pending'):
        from ontera_installment_edit import reconcile
        return reconcile(db,api,ref)[1]
    if not receiver_matches(api.s,ch):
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
                WHERE ref=%s AND state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')
                AND edit_pending IS NULL AND edit_revision=%s""",(str(e),ref,ch.get('edit_revision',0)))
        return False
    if state=='RECEBIDO':
        gross,extra=payment_values(data['cobranca'],ch,d)
    if state=='MARCADO_RECEBIDO': state='REVISAR'
    pdf=None
    refreshed=bool(ch.get('edit_revision'))
    if state in ('A_RECEBER','ATRASADO'):
        if refreshed:
            # After an edit the bank may expose nominal/date before its
            # payment instruments propagate. Do not cache an old barcode/PDF.
            from ontera_installment_edit import updated_instruments
            pix,pdf=updated_instruments(api,ch,data,fetch_pdf=not ch.get('pdf'))
        elif not ch['pdf']:
            try: pdf=api.pdf(ch['remote_id'])
            except InterError: pass
    with db() as conn:
        current=balance(conn,ch['installment'])
        locked=conn.execute('SELECT * FROM ontera_inter_charges WHERE ref=%s FOR UPDATE',(ref,)).fetchone()
        if not locked or locked['state'] in FINAL: return False
        if locked.get('edit_pending') or locked.get('edit_revision',0)!=ch.get('edit_revision',0):
            return False
        if state=='RECEBIDO':
            if (current['blocked'] or current['balance']!=locked['amount'] or digits(current['creditor_tax'])!=locked['creditor_tax']
                or digits(current['payer_tax'])!=locked['payer_tax']
                or (locked.get('creditor_id') is not None and current.get('creditor_id')!=locked['creditor_id'])
                or not receiver_matches(api.s,locked) or late_terms(ch)!=late_terms(locked)
                or str(locked['remote_id'])!=str(ch['remote_id']) or locked['due']!=ch['due']
                or locked['amount']!=ch['amount']):
                conn.execute("UPDATE ontera_inter_charges SET state='REVISAR', message=%s,paid_amount=%s,paid_date=%s,paid_method=%s,checked_at=now() WHERE ref=%s",
                             ('PAGAMENTO BANCÁRIO CONFIRMADO, MAS SALDO/CREDOR/PAGADOR OU ENCARGOS ALTERADOS. NÃO LANÇADO.',gross,d,method,ref))
                return False
            conn.execute("SELECT set_config('ontera.inter_settlement_ref',%s,true)",(ref,))
            payment=conn.execute("""INSERT INTO payments(installment,paid,amount,charges,discount,memo)
                VALUES(%s,%s,%s,%s,0,%s) RETURNING id""",(locked['installment'],d,gross,extra,'BANCO INTER — '+method+' — '+ref)).fetchone()['id']
            conn.execute("""UPDATE ontera_inter_charges SET state='RECEBIDO',payment_id=%s,
                paid_amount=%s,paid_date=%s,paid_method=%s,message=NULL,checked_at=now() WHERE ref=%s""",(payment,gross,d,method,ref))
            return True
        # Do not return a cancelled-request charge to payable display while the bank processes.
        if locked['state']=='CANCELAMENTO' and state not in FINAL: state='CANCELAMENTO'
        conn.execute("""UPDATE ontera_inter_charges SET state=%s,pix_code=COALESCE(%s,pix_code),
           pdf=COALESCE(%s,pdf),message=%s,checked_at=now() WHERE ref=%s""",
           (state,pix,pdf,'MARCADO COMO RECEBIDO NÃO É COMPROVANTE BANCÁRIO.' if state=='REVISAR' else None,ref))
    return False

def sync_batch(db,api,limit=30):
    with db() as conn:
        refs=conn.execute("""SELECT ch.ref,ch.edit_pending FROM ontera_inter_charges ch
            LEFT JOIN ontera_installment_edits e ON e.id=ch.edit_pending
            WHERE ch.account=%s AND ch.receiver_tax=%s
            AND ch.state NOT IN ('RECEBIDO','CANCELADO','EXPIRADO','FALHA_EMISSAO')
            ORDER BY COALESCE(e.checked_at,ch.checked_at) NULLS FIRST,ch.created_at LIMIT %s""",(api.s.account,api.s.tax,limit)).fetchall()
    total=errors=processed=edit_checks=0
    for row in refs:
        if row.get('edit_pending'):
            if edit_checks>=5: continue
            edit_checks+=1
        processed+=1
        try: total+=int(sync_one(db,api,row['ref']))
        except InterError as e:
            mark_error(db,row['ref'],str(e)); errors+=1
        # Moderate API request rate.
        time.sleep(0.35)
    return processed,total,errors

def cancel_charge(db,api,ref,reason):
    ch=read_charge(db,ref)
    if not ch or ch.get('edit_pending') or ch['state'] not in ('A_RECEBER','ATRASADO','EM_PROCESSAMENTO','PROTESTO','CANCELAMENTO') or not ch['remote_id']:
        raise InterError('COBRANÇA NÃO DISPONÍVEL PARA CANCELAMENTO.')
    if not receiver_matches(api.s,ch): raise InterError('CONTA INTER NÃO CONFERE.')
    if not reason.strip() or len(reason)>50: raise InterError('INFORME O MOTIVO (ATÉ 50 CARACTERES).')
    api.auth()
    with db() as conn:
        n=conn.execute("""UPDATE ontera_inter_charges SET state='CANCELAMENTO',message='AGUARDANDO CONFIRMAÇÃO DO BANCO'
          WHERE ref=%s AND edit_pending IS NULL AND state IN ('A_RECEBER','ATRASADO','EM_PROCESSAMENTO','PROTESTO','CANCELAMENTO')""",(ref,)).rowcount
        if n!=1: raise InterError('SITUAÇÃO ALTERADA; ATUALIZE ANTES DE CANCELAR.')
    api.cancel(ch['remote_id'],reason.strip())
