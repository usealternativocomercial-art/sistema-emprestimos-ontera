"""Auditable installment changes; Inter PATCH is asynchronous, not a payment.
Keep the original local schedule while bank confirmation is outstanding.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal
import uuid
import ontera_inter as inter

PENDING='PENDENTE'
OPEN=('A_RECEBER','ATRASADO')
SAFE=('CANCELADO','EXPIRADO','FALHA_EMISSAO')
LIMIT=Decimal('99999999.99')
SCHEMA="""
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS edit_pending uuid;
ALTER TABLE ontera_inter_charges ADD COLUMN IF NOT EXISTS edit_revision bigint NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS ontera_installment_edits (
    id uuid PRIMARY KEY,
    installment bigint NOT NULL,
    loan integer NOT NULL,
    number integer NOT NULL,
    old_due date NOT NULL, new_due date NOT NULL,
    old_capital numeric(18,2) NOT NULL, old_interest numeric(18,2) NOT NULL,
    new_amount numeric(18,2) NOT NULL CHECK(new_amount>0),
    ref text, remote_id uuid, bank_code uuid,
    state text NOT NULL CHECK(state IN ('PENDENTE','APLICADA','REJEITADA')),
    bank_status text, message text,
    reason text NOT NULL, actor text NOT NULL DEFAULT 'admin',
    created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
    checked_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS ontera_one_pending_edit
ON ontera_installment_edits(installment) WHERE state='PENDENTE';
CREATE INDEX IF NOT EXISTS ontera_edit_loan
ON ontera_installment_edits(loan,created_at);
-- Pending edits must survive old clients, crashes and ambiguous HTTP responses.
CREATE OR REPLACE FUNCTION ontera_guard_pending_edit_charge() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
    IF OLD.edit_pending IS NOT NULL AND
       COALESCE(current_setting('ontera.edit_authorized',true),'')<>OLD.edit_pending::text THEN
        RAISE EXCEPTION 'ONTERA: edicao BolePix pendente; consulte o status primeiro';
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;$f$;
DROP TRIGGER IF EXISTS ontera_guard_pending_edit_charge ON ontera_inter_charges;
CREATE TRIGGER ontera_guard_pending_edit_charge BEFORE UPDATE OR DELETE ON ontera_inter_charges
FOR EACH ROW EXECUTE FUNCTION ontera_guard_pending_edit_charge();
CREATE OR REPLACE FUNCTION ontera_guard_pending_edit_installment() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
    IF EXISTS(SELECT 1 FROM ontera_installment_edits e WHERE e.installment=OLD.id
       AND e.state='PENDENTE' AND COALESCE(current_setting('ontera.edit_authorized',true),'')<>e.id::text) THEN
        RAISE EXCEPTION 'ONTERA: parcela com edicao BolePix pendente';
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;$f$;
DROP TRIGGER IF EXISTS ontera_guard_pending_edit_installment ON installments;
CREATE TRIGGER ontera_guard_pending_edit_installment BEFORE UPDATE OR DELETE ON installments
FOR EACH ROW EXECUTE FUNCTION ontera_guard_pending_edit_installment();
CREATE OR REPLACE FUNCTION ontera_guard_pending_edit_payment() RETURNS trigger LANGUAGE plpgsql AS $f$
DECLARE iid bigint;
BEGIN
    IF TG_OP='DELETE' THEN iid:=OLD.installment; ELSE iid:=NEW.installment; END IF;
    PERFORM id FROM installments WHERE id=iid FOR UPDATE;
    IF EXISTS(SELECT 1 FROM ontera_installment_edits e WHERE e.installment=iid AND e.state='PENDENTE') THEN
        RAISE EXCEPTION 'ONTERA: edicao BolePix pendente; pagamento exige conciliacao';
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;$f$;
DROP TRIGGER IF EXISTS ontera_guard_pending_edit_payment ON payments;
CREATE TRIGGER ontera_guard_pending_edit_payment BEFORE INSERT OR UPDATE OR DELETE ON payments
FOR EACH ROW EXECUTE FUNCTION ontera_guard_pending_edit_payment();
"""
def initialize_locked(conn):
    # Called inside inter.initialize's schema advisory lock.
    ready=conn.execute("""SELECT to_regclass('ontera_installment_edits') IS NOT NULL
       AND EXISTS(SELECT 1 FROM pg_trigger WHERE tgname='ontera_guard_pending_edit_charge'
         AND tgrelid=to_regclass('ontera_inter_charges') AND NOT tgisinternal) AS ready""").fetchone()['ready']
    if not ready:
        conn.execute(SCHEMA)

def total(row):
    return inter.amount(row['capital']+row['interest'])

def _fail(message):
    raise inter.InterError(message)

def _paid(ch):
    return ch['state']=='RECEBIDO' or any(ch.get(k) is not None for k in ('payment_id','paid_amount','paid_date','paid_method'))

def _lock(conn,loan,iid):
    # Loan then installment then charge; same order as contract deletion.
    l=conn.execute('SELECT id,issued,creditor,client FROM loans WHERE id=%s FOR UPDATE',(loan,)).fetchone()
    if not l: _fail('CONTRATO NÃO LOCALIZADO.')
    r=conn.execute('SELECT * FROM installments WHERE id=%s AND loan=%s FOR UPDATE',(iid,loan)).fetchone()
    if not r: _fail('PARCELA NÃO LOCALIZADA.')
    if conn.execute("""SELECT 1 FROM renegotiations WHERE
       (source_loan=%s AND state<>'CANCELADA') OR (new_loan=%s AND state<>'ATIVADA') LIMIT 1""",(loan,loan)).fetchone():
        _fail('PARCELA VINCULADA A RENEGOCIAÇÃO NÃO ELEGÍVEL.')
    if conn.execute("SELECT 1 FROM signature_requests WHERE loan=%s AND state='ENVIANDO'",(loan,)).fetchone():
        _fail('AGUARDE A CONCLUSÃO DO ENVIO AO AUTENTIQUE.')
    # Also protect reversals: an already paid installment is not rewritten.
    if conn.execute('SELECT 1 FROM payments WHERE installment=%s LIMIT 1',(iid,)).fetchone():
        _fail('PARCELA COM HISTÓRICO DE PAGAMENTO OU ESTORNO. ALTERAÇÃO BLOQUEADA.')
    if conn.execute("SELECT to_regclass('ontera_ip_charges') IS NOT NULL AS ready").fetchone()['ready']:
        if conn.execute('SELECT 1 FROM ontera_ip_charges WHERE installment=%s LIMIT 1',(iid,)).fetchone():
            _fail('PARCELA COM HISTÓRICO INFINITEPAY. CONFIRA A COBRANÇA ANTIGA ANTES DE ALTERAR.')
    charges=conn.execute('SELECT * FROM ontera_inter_charges WHERE installment=%s ORDER BY created_at,ref FOR UPDATE',(iid,)).fetchall()
    if any(_paid(ch) for ch in charges):
        _fail('RECEBIMENTO BANCÁRIO REGISTRADO. ALTERAÇÃO BLOQUEADA.')
    active=[ch for ch in charges if ch['state'] not in SAFE]
    if len(active)>1: _fail('MAIS DE UMA COBRANÇA ATIVA. CONFIRA NO BANCO.')
    return l,r,active[0] if active else None

def _validate_inputs(l,r,new_due,new_amount,reason):
    value=inter.amount(new_amount)
    if not Decimal('0.01')<=value<=LIMIT:
        _fail('INFORME VALOR ENTRE R$ 0,01 E R$ 99.999.999,99.')
    if not isinstance(new_due,date) or isinstance(new_due,datetime):
        _fail('INFORME UM VENCIMENTO VÁLIDO.')
    if new_due!=r['due'] and (new_due<max(l['issued'],inter.today()) or new_due>inter.today()+timedelta(days=3650)):
        _fail('NOVO VENCIMENTO DEVE SER DE HOJE EM DIANTE, ATÉ 10 ANOS E NÃO ANTERIOR À EMISSÃO.')
    reason=str(reason or '').strip()
    if not reason or len(reason)>500: _fail('INFORME O MOTIVO DA ALTERAÇÃO (ATÉ 500 CARACTERES).')
    if new_due==r['due'] and value==total(r):
        _fail('NENHUMA ALTERAÇÃO INFORMADA.')
    return value,reason

def _identity(ch):
    return (ch['ref'],str(ch['remote_id']),ch['installment'],ch['loan'],ch['number'],ch['amount'],ch['due'],
        ch['account'],ch.get('receiver_tax'),ch['payer_tax'],ch['creditor_tax'],ch.get('creditor_id'),
        ch.get('edit_revision',0),inter.late_terms(ch))

def _validate_charge(ch,l,r,settings):
    if not ch: return
    if ch.get('edit_pending') or ch['state'] not in OPEN or not ch.get('remote_id'):
        _fail('COBRANÇA NÃO ESTÁ DISPONÍVEL PARA EDIÇÃO. ATUALIZE A SITUAÇÃO NO INTER.')
    if not settings.enabled or not inter.receiver_matches(settings,ch):
        _fail('INTEGRAÇÃO DE COBRANÇA INTER DESATIVADA OU CONTA DIVERGENTE.')
    if (ch['amount']!=total(r) or ch['due']!=r['due'] or ch['loan']!=l['id']
            or ch['number']!=r['number'] or ch.get('creditor_id')!=l['creditor']):
        _fail('PARCELA E COBRANÇA INTER DIVERGENTES. NÃO ALTERADA.')
    settings.validate()

def _same_bank_terms(data,ch):
    c=data.get('cobranca')
    if not isinstance(c,dict): _fail('BANCO NÃO RETORNOU OS DADOS DA COBRANÇA.')
    state,d,method,pix=inter.checked_response(data,ch)
    if str(c.get('dataVencimento'))!=str(ch['due']):
        _fail('VENCIMENTO NÃO CONFIRMADO PELO BANCO.')
    p=c.get('pagador')
    if not isinstance(p,dict) or inter.digits(p.get('cpfCnpj'))!=ch['payer_tax']:
        _fail('PAGADOR NÃO CONFIRMADO PELO BANCO.')
    if state!='RECEBIDO' and c.get('valorTotalRecebido') not in (None,'') and inter.amount(c['valorTotalRecebido'])!=0:
        _fail('RECEBIMENTO INFORMADO NO INTER. CONFIRA A CONCILIAÇÃO.')
    return state,d,method,pix

def _authorize(conn,edit_id):
    conn.execute("SELECT set_config('ontera.edit_authorized',%s,true)",(str(edit_id),))

def _update_installment(conn,r,due,value):
    # Keep the actual capital disbursed. A concession below capital becomes
    # negative projected interest (loss), not a fictitious new disbursement.
    n=conn.execute('UPDATE installments SET due=%s,interest=%s WHERE id=%s AND due=%s AND capital=%s AND interest=%s',
        (due,value-r['capital'],r['id'],r['due'],r['capital'],r['interest'])).rowcount
    if n!=1: _fail('PARCELA ALTERADA EM OUTRO ACESSO.')

def _journal(conn,edit_id,l,r,due,value,reason,ch):
    conn.execute("""INSERT INTO ontera_installment_edits
      (id,installment,loan,number,old_due,new_due,old_capital,old_interest,new_amount,ref,remote_id,state,reason,finished_at)
      VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s='APLICADA' THEN now() ELSE NULL END)""",
      (edit_id,r['id'],l['id'],r['number'],r['due'],due,r['capital'],r['interest'],value,
       ch['ref'] if ch else None,ch['remote_id'] if ch else None,'PENDENTE' if ch else 'APLICADA',reason,'PENDENTE' if ch else 'APLICADA'))

def _recheck_people(conn,l,ch):
    p=conn.execute('SELECT tax FROM people WHERE id=%s',(l['client'],)).fetchone()
    c=conn.execute('SELECT tax FROM people WHERE id=%s',(l['creditor'],)).fetchone()
    if not p or not c or inter.digits(p['tax'])!=ch['payer_tax'] or inter.digits(c['tax'])!=ch['creditor_tax']:
        _fail('CADASTRO DO PAGADOR OU CREDOR ALTERADO. CONFIRA ANTES DE EDITAR.')

def request_edit(db,config,loan,iid,expected_due,expected_value,new_due,new_amount,reason):
    edit_id=str(uuid.uuid4())
    s=inter.Settings(config)
    with db() as conn:
        l,r,ch=_lock(conn,loan,iid)
        if (r['due'],total(r))!=(expected_due,inter.amount(expected_value)):
            _fail('PARCELA ALTERADA. ATUALIZE A CONSULTA.')
        value,reason=_validate_inputs(l,r,new_due,new_amount,reason)
        _validate_charge(ch,l,r,s)
        if not ch:
            _journal(conn,edit_id,l,r,new_due,value,reason,None)
            _update_installment(conn,r,new_due,value)
            return 'APLICADA'
        _recheck_people(conn,l,ch)
        if value<Decimal('2.50'): _fail('VALOR MÍNIMO DE BOLEPIX É R$ 2,50.')
    # Bank preflight outside row locks. Recheck every local identity immediately
    # before reserving; no PATCH can happen until the reservation commits.
    with inter.API(s,write=True) as api:
        api.auth()
        remote=api.get(ch['remote_id'])
        state,_,_,_=_same_bank_terms(remote,ch)
        if state not in OPEN:
            if state=='RECEBIDO':
                try: inter.sync_one(db,api,ch['ref'])
                except inter.InterError: pass
            _fail('COBRANÇA NÃO ESTÁ EM ABERTO NO INTER. ATUALIZE A SITUAÇÃO.')
        with db() as conn:
            l2,r2,c2=_lock(conn,loan,iid)
            if not c2 or _identity(c2)!=_identity(ch) or r2['due']!=r['due'] or r2['capital']!=r['capital'] or r2['interest']!=r['interest']:
                _fail('COBRANÇA OU PARCELA ALTERADA. ATUALIZE A CONSULTA.')
            _validate_charge(c2,l2,r2,s)
            _recheck_people(conn,l2,c2)
            _journal(conn,edit_id,l2,r2,new_due,value,reason,c2)
            conn.execute("""UPDATE ontera_inter_charges SET edit_pending=%s,edit_revision=edit_revision+1,
              state='REVISAR',pdf=NULL,pix_code=NULL,message='EDIÇÃO SOLICITADA; AGUARDANDO CONFIRMAÇÃO DO INTER',
              checked_at=now() WHERE ref=%s""",(edit_id,ch['ref']))
        payload={}
        if new_due!=ch['due']: payload['dataVencimento']=str(new_due)
        if value!=ch['amount']: payload['valorNominal']=float(value)
        try:
            result=api.edit(ch['remote_id'],payload)
            bank_status=str(result.get('status') or '').upper()
            code=inter.normalize_uuid(result.get('codigoEdicao')) if result.get('codigoEdicao') else None
            if code is None and bank_status!='FALHA':
                raise inter.InterError('PROTOCOLO DE EDIÇÃO NÃO CONFIRMADO.')
            if bank_status not in ('PROCESSANDO','CONCLUIDO','FALHA'): bank_status='INDEFINIDO'
            _record_status(db,edit_id,bank_status,code)
        except inter.InterHTTPError as exc:
            if exc.status_code in (400,403,404):
                _record_status(db,edit_id,'REJEITADO',None,'INTER RECUSOU A SOLICITAÇÃO (HTTP %s).'%exc.status_code)
            else:
                _record_status(db,edit_id,'INDEFINIDO',None,'RESPOSTA NÃO CONFIRMADA. NÃO REPITA A EDIÇÃO.')
        except inter.InterError:
            _record_status(db,edit_id,'INDEFINIDO',None,'RESPOSTA NÃO CONFIRMADA. NÃO REPITA A EDIÇÃO.')
        # Consultation, not a second PATCH.
        try:
            status,paid=reconcile(db,api,ch['ref'])
            return status
        except inter.InterError:
            return PENDING

def _record_status(db,edit_id,bank_status,code=None,message=None):
    with db() as conn:
        conn.execute("""UPDATE ontera_installment_edits SET bank_status=%s,
            bank_code=COALESCE(%s,bank_code),message=%s,checked_at=now()
            WHERE id=%s AND state='PENDENTE'""",(bank_status,code,message,edit_id))

def _get_edit(db,edit_id):
    with db() as conn:
        return conn.execute('SELECT * FROM ontera_installment_edits WHERE id=%s',(edit_id,)).fetchone()

def _candidate(ch,e):
    return dict(ch,amount=e['new_amount'],due=e['new_due'])

def classify(data,ch,e,status):
    """Only confirmed old/new bank terms are eligible for a transition.
    An unknown PATCH outcome stays reserved until the exact requested terms
    are visible; no repeated write, cancellation or replacement issuance.
    """
    if status in ('FALHA','REJEITADO'):
        target=dict(ch)
        outcome='REJEITADA'
    elif status=='CONCLUIDO' or not e.get('bank_code'):
        target=_candidate(ch,e)
        outcome='APLICADA'
    else:
        return PENDING,None
    try: state,_,_,_=_same_bank_terms(data,target)
    except inter.InterError: return PENDING,None
    if state not in OPEN+SAFE+('RECEBIDO',):
        return PENDING,None
    return outcome,state

def reconcile(db,api,ref):
    """Read-only bank reconciliation; returns (edit status, payment posted)."""
    ch=inter.read_charge(db,ref)
    if not ch or not ch.get('edit_pending'): return 'SEM PENDÊNCIA',False
    e=_get_edit(db,ch['edit_pending'])
    if not e or e['state']!=PENDING or e['ref']!=ref or str(e['remote_id'])!=str(ch['remote_id']):
        _fail('HISTÓRICO DE EDIÇÃO DIVERGENTE. NÃO CONCILIADO.')
    if not inter.receiver_matches(api.s,ch): _fail('CONTA INTER DIVERGENTE.')
    status=e.get('bank_status')
    if e.get('bank_code'):
        result=api.edit_status(e['bank_code'])
        if result.get('codigoEdicao') and inter.normalize_uuid(result['codigoEdicao'])!=str(e['bank_code']):
            _fail('PROTOCOLO DE EDIÇÃO DIVERGENTE.')
        status=str(result.get('status') or '').upper()
    # No code yet while the initiating request is running: don't finalize.
    if not e.get('bank_code') and status is None:
        # Do not race the initial PATCH. If its process crashed, only a later
        # authenticated read matching the entire requested terms may recover.
        if not e.get('created_at') or (datetime.now(e['created_at'].tzinfo)-e['created_at']).total_seconds()<120:
            return PENDING,False
        status='INDEFINIDO'
    data=api.get(ch['remote_id'])
    outcome,state=classify(data,ch,e,status)
    if outcome==PENDING:
        msg='AGUARDANDO CONFIRMAÇÃO DOS NOVOS DADOS PELO INTER. NÃO EMITA OUTRA COBRANÇA.'
        if status not in ('PROCESSANDO','CONCLUIDO','FALHA','REJEITADO'):
            msg='RESPOSTA AMBÍGUA. CONFIRA O INTER E NÃO REPITA A SOLICITAÇÃO.'
        c=data.get('cobranca')
        if isinstance(c,dict) and c.get('situacao') in ('RECEBIDO','MARCADO_RECEBIDO'):
            msg='RECEBIMENTO DURANTE A EDIÇÃO. AGUARDE CONFIRMAÇÃO DO BANCO; NÃO FAÇA BAIXA MANUAL.'
        with db() as conn:
            conn.execute("""UPDATE ontera_installment_edits SET bank_status=%s,message=%s,checked_at=now()
                WHERE id=%s AND state='PENDENTE' AND bank_code IS NOT DISTINCT FROM %s
                AND bank_status IS NOT DISTINCT FROM %s""",
                (status or 'INDEFINIDO',msg,e['id'],e.get('bank_code'),e.get('bank_status')))
        return PENDING,False
    with db() as conn:
        # _lock accepts REVISAR for an existing reserved edit.
        l,r,locked=_lock(conn,e['loan'],e['installment'])
        actual=conn.execute('SELECT * FROM ontera_installment_edits WHERE id=%s FOR UPDATE',(e['id'],)).fetchone()
        if not actual or actual['state']!=PENDING or not locked or str(locked.get('edit_pending'))!=str(e['id']):
            return 'SEM PENDÊNCIA',False
        if actual.get('bank_code')!=e.get('bank_code') or actual.get('bank_status')!=e.get('bank_status'):
            return PENDING,False
        if _identity(locked)!=_identity(ch) or r['due']!=e['old_due'] or r['capital']!=e['old_capital'] or r['interest']!=e['old_interest']:
            _fail('PARCELA ALTERADA DURANTE A EDIÇÃO. CONFERÊNCIA NECESSÁRIA.')
        _recheck_people(conn,l,locked)
        _authorize(conn,e['id'])
        target=_candidate(locked,e) if outcome=='APLICADA' else locked
        if outcome=='APLICADA':
            _update_installment(conn,r,e['new_due'],e['new_amount'])
        # Even if the bank reports received, then use the established normal
        # settlement flow with the confirmed terms; never post a second receipt.
        local_state='REVISAR' if state=='RECEBIDO' else state
        conn.execute("""UPDATE ontera_inter_charges SET amount=%s,due=%s,state=%s,edit_pending=NULL,
          edit_revision=edit_revision+1,pdf=NULL,pix_code=NULL,
          message=%s,checked_at=NULL WHERE ref=%s""",
          (target['amount'],target['due'],local_state,
           'EDIÇÃO CONFIRMADA; ATUALIZE OS CÓDIGOS DE PAGAMENTO.' if outcome=='APLICADA'
           else 'EDIÇÃO RECUSADA; DADOS ANTERIORES PRESERVADOS.',ref))
        conn.execute("""UPDATE ontera_installment_edits SET state=%s,bank_status=%s,
          message=%s,finished_at=now(),checked_at=now() WHERE id=%s""",
          (outcome,status,'NOVOS DADOS CONFIRMADOS NO INTER.' if outcome=='APLICADA' else 'DADOS ANTERIORES CONFIRMADOS NO INTER.',e['id']))
    posted=False
    if state in OPEN+('RECEBIDO',):
        try: posted=inter.sync_one(db,api,ref)
        except inter.InterError: pass
    return outcome,posted

def history(query,loan):
    return query('SELECT e.* FROM ontera_installment_edits e JOIN installments i ON i.id=e.installment AND i.loan=e.loan WHERE e.loan=%s ORDER BY e.created_at,e.id',(loan,))

def due_factor(due):
    if due>=date(2025,2,22):
        return 1000+(due-date(2025,2,22)).days%9000
    return (due-date(1997,10,7)).days

def verified_barcode(api,ch,data):
    # The barcode (unlike dynamic Pix) contains the nominal amount and
    # due-date factor. Require both after editing; no zero/variable barcode.
    from ontera_inter_invoice import _verified_boleto
    bar,line=_verified_boleto(api,ch,data)
    if Decimal(bar[9:19])/100!=ch['amount'] or int(bar[5:9])!=due_factor(ch['due']):
        _fail('CÓDIGOS DE PAGAMENTO AINDA NÃO ATUALIZADOS PELO INTER. AGUARDE E CONSULTE NOVAMENTE.')
    return bar,line

def validated_updated_pix(code,nominal):
    from ontera_inter_invoice import validate_pix
    code=validate_pix(code)
    remaining=code
    seen=set()
    while remaining:
        if len(remaining)<4 or not remaining[:4].isdigit():
            _fail('PIX DO INTER EM FORMATO INVÁLIDO.')
        field,n=remaining[:2],int(remaining[2:4])
        if field in seen or n<=0 or len(remaining)<4+n:
            _fail('PIX DO INTER EM FORMATO INVÁLIDO.')
        seen.add(field)
        value=remaining[4:4+n]
        if field=='54' and inter.amount(value)!=nominal:
            _fail('VALOR DO PIX AINDA NÃO CONFERE COM A COBRANÇA ATUALIZADA.')
        remaining=remaining[4+n:]
    return code

def updated_instruments(api,ch,data,*,fetch_pdf=True):
    from ontera_inter_invoice import _line_from_official_pdf
    try: bar,line=verified_barcode(api,ch,data)
    except inter.InterError: return None,None
    pix=None
    try:
        details=data.get('pix')
        if isinstance(details,dict): pix=validated_updated_pix(details.get('pixCopiaECola'),ch['amount'])
    except inter.InterError: pass
    pdf=None
    if fetch_pdf:
        try:
            candidate=api.pdf(ch['remote_id'])
            pbar,pline=_line_from_official_pdf(candidate,ch['amount'])
            if pbar==bar and pline==line: pdf=candidate
        except inter.InterError: pass
    return pix,pdf
