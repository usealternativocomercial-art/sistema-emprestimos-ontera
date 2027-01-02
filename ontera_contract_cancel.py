"""Cancel a contract only after all its Inter charges are confirmed inactive.

No live deletion while a payment, unknown bank status, or cancellation is
pending. Archive banking metadata without keeping payable barcode/Pix/PDF.
"""
import ontera_inter as inter
import ontera_infinitepay as ip

SAFE = ('CANCELADO', 'EXPIRADO', 'FALHA_EMISSAO')
CANCELLABLE = ('A_RECEBER', 'ATRASADO', 'EM_PROCESSAMENTO', 'PROTESTO')
REASON = 'Cancelamento do contrato na ONTERA'
PAID = 'CONTRATO COM PAGAMENTO OU RECEBIMENTO REGISTRADO. CANCELAMENTO BLOQUEADO.'
ARCHIVE = """
CREATE TABLE IF NOT EXISTS ontera_inter_deleted_charges (
    ref text PRIMARY KEY,
    loan integer NOT NULL,
    installment bigint NOT NULL,
    number integer NOT NULL,
    bank_state text NOT NULL CHECK(bank_state IN ('CANCELADO','EXPIRADO','FALHA_EMISSAO')),
    remote_id uuid NOT NULL,
    deleted_at timestamptz NOT NULL DEFAULT now(),
    snapshot jsonb NOT NULL
)
"""

class Pending(inter.InterError):
    """The user can check again without issuing a new cancellation request."""


def _has_inter(conn):
    return bool(conn.execute("SELECT to_regclass('ontera_inter_charges') IS NOT NULL AS ready").fetchone()['ready'])


def _has_payment(ch):
    return (ch['state'] == 'RECEBIDO' or ch.get('payment_id') is not None
            or ch.get('paid_amount') is not None or ch.get('paid_date') is not None
            or ch.get('paid_method') is not None)


def _locked_contract(conn, loan, confirmed_ip):
    # Same lock ordering as the existing deletion routine and financial writers.
    if not conn.execute('SELECT id FROM loans WHERE id=%s FOR UPDATE', (loan,)).fetchone():
        raise inter.InterError('CONTRATO NÃO ENCONTRADO. ATUALIZE A CONSULTA.')
    if conn.execute('SELECT 1 FROM renegotiations WHERE source_loan=%s OR new_loan=%s LIMIT 1',(loan,loan)).fetchone():
        raise inter.InterError('CONTRATO VINCULADO A RENEGOCIAÇÃO. CANCELAMENTO BLOQUEADO.')
    sig=conn.execute('SELECT state FROM signature_requests WHERE loan=%s FOR UPDATE',(loan,)).fetchone()
    if sig and sig['state']=='ENVIANDO':
        raise inter.InterError('AGUARDE A CONCLUSÃO DO ENVIO AO AUTENTIQUE.')
    installments=conn.execute('SELECT id FROM installments WHERE loan=%s ORDER BY id FOR UPDATE',(loan,)).fetchall()
    if conn.execute('''SELECT 1 FROM payments p JOIN installments i ON i.id=p.installment
                         WHERE i.loan=%s AND NOT COALESCE(p.reversed,false) LIMIT 1''',(loan,)).fetchone():
        raise inter.InterError(PAID)
    if ip.has_contract_charges(conn,loan):
        legacy=conn.execute('''SELECT ch.state,ch.payment_id,ch.transaction_nsu
                      FROM ontera_ip_charges ch JOIN installments i ON i.id=ch.installment
                      WHERE i.loan=%s ORDER BY ch.order_nsu FOR UPDATE OF ch''',(loan,)).fetchall()
        if any(ch['state']=='PAGA' or ch.get('payment_id') is not None or
               ch.get('transaction_nsu') is not None for ch in legacy):
            raise inter.InterError(PAID)
        if conn.execute('''SELECT 1 FROM ontera_ip_events e JOIN ontera_ip_charges ch USING(order_nsu)
                      JOIN installments i ON i.id=ch.installment
                      WHERE i.loan=%s AND (e.state='APLICADO' OR e.bank_amount>0) LIMIT 1''',(loan,)).fetchone():
            raise inter.InterError(PAID)
        if not confirmed_ip:
            raise inter.InterError('CONFIRME NO PAINEL INFINITEPAY QUE NÃO HOUVE PAGAMENTO NAS COBRANÇAS ANTERIORES.')
    if not _has_inter(conn):
        return []
    ids={i['id'] for i in installments}
    rows=conn.execute('''SELECT ref,installment,loan,number,creditor_tax,account,payer_tax,amount,
              due,state,remote_id,payment_id,paid_amount,paid_date,paid_method,receiver_tax,
              creditor_id,late_penalty_pct,late_mora_pct,late_window_days,edit_pending,edit_revision
              FROM ontera_inter_charges WHERE loan=%s OR installment=ANY(%s)
              ORDER BY ref FOR UPDATE''',(loan,list(ids))).fetchall()
    if any(ch['installment'] not in ids or ch['loan']!=loan for ch in rows):
        raise inter.InterError('VÍNCULO DA COBRANÇA DIVERGENTE. CONFIRA ANTES DE CANCELAR.')
    if any(ch.get('edit_pending') for ch in rows):
        raise inter.InterError('CONTRATO COM EDIÇÃO DE BOLEPIX PENDENTE. AGUARDE A CONFIRMAÇÃO ANTES DE CANCELAR.')
    if any(_has_payment(ch) for ch in rows):
        raise inter.InterError(PAID)
    return rows


def _identity(ch):
    # No PDF/Pix or user-supplied data is used to select a bank cancellation.
    return (ch['ref'],str(ch.get('remote_id')),ch['installment'],ch['loan'],
            ch['number'],ch['account'],ch.get('receiver_tax',ch['creditor_tax']),
            ch['payer_tax'],ch['creditor_tax'],ch.get('creditor_id'),ch['amount'],ch['due'],
            inter.late_terms(ch),ch.get('edit_revision',0))


def _current(rows, observed):
    current=next((ch for ch in rows if ch['ref']==observed['ref']),None)
    if not current or _identity(current)!=_identity(observed):
        raise inter.InterError('COBRANÇA ALTERADA DURANTE O CANCELAMENTO. ATUALIZE E TENTE NOVAMENTE.')
    return current


def _recover(db, api, loan, confirmed_ip, ch):
    if not inter.receiver_matches(api.s,ch):
        raise inter.InterError('CONTA DE ORIGEM DO BOLEPIX NÃO CONFERE.')
    if ch.get('remote_id'):
        return ch
    # Do not cancel a reservation unless the original issuance is uniquely found.
    remote=api.find(ch)
    with db() as conn:
        current=_current(_locked_contract(conn,loan,confirmed_ip),ch)
        if current.get('remote_id'):
            raise inter.InterError('IDENTIFICADOR ALTERADO. ATUALIZE E TENTE NOVAMENTE.')
        conn.execute('UPDATE ontera_inter_charges SET remote_id=%s WHERE ref=%s AND remote_id IS NULL',
                     (remote,ch['ref']))
    return dict(ch,remote_id=remote)


def _bank_state(db, api, ch):
    if not inter.receiver_matches(api.s,ch):
        raise inter.InterError('CONTA DE ORIGEM DO BOLEPIX NÃO CONFERE.')
    data=api.get(ch['remote_id'])
    state,_,_,_=inter.checked_response(data,ch)
    if state=='RECEBIDO':
        # Use the existing verified financial posting, never delete this debt
        # even if its settlement needs manual review or fails.
        if ch['state'] not in inter.FINAL:
            try:
                inter.sync_one(db,api,ch['ref'])
            except inter.InterError:
                pass
        raise inter.InterError('O INTER CONFIRMOU RECEBIMENTO. CONTRATO PRESERVADO. CONFIRA A CONCILIAÇÃO.')
    if state=='MARCADO_RECEBIDO':
        raise inter.InterError('RECEBIMENTO MARCADO NO INTER. CONFIRA NO BANCO ANTES DE CANCELAR.')
    # Contradictory bank data must not be treated as an unpaid charge.
    received=data['cobranca'].get('valorTotalRecebido')
    if received not in (None,'') and inter.amount(received)!=0:
        raise inter.InterError('VALOR DE RECEBIMENTO INFORMADO PELO INTER. CONFIRA A COBRANÇA ANTES DE CANCELAR.')
    if state not in SAFE+CANCELLABLE:
        raise inter.InterError('SITUAÇÃO BANCÁRIA NÃO PERMITE CANCELAMENTO SEGURO.')
    if state not in SAFE and ch['state'] in inter.FINAL:
        raise inter.InterError('SITUAÇÃO LOCAL E BANCÁRIA DIVERGENTES. CONFIRA NO INTER.')
    return state


def _record_inactive(db,loan,confirmed_ip,ch,state):
    if state not in SAFE:
        raise inter.InterError('ENCERRAMENTO BANCÁRIO NÃO CONFIRMADO.')
    with db() as conn:
        current=_current(_locked_contract(conn,loan,confirmed_ip),ch)
        # Keep the original record and its banking metadata until final archive.
        conn.execute("""UPDATE ontera_inter_charges SET state=%s,message=NULL,checked_at=now(),
                        pix_code=NULL,pdf=NULL WHERE ref=%s""",(state,current['ref']))
    return dict(ch,state=state)


def _request_cancel(db,api,loan,confirmed_ip,ch):
    with db() as conn:
        current=_current(_locked_contract(conn,loan,confirmed_ip),ch)
        if current['state']=='CANCELAMENTO':
            return False
        if current['state'] in inter.FINAL:
            raise inter.InterError('SITUAÇÃO ALTERADA. ATUALIZE O CONTRATO.')
        # Persist before POST. The next click checks GET before any further action.
        conn.execute("""UPDATE ontera_inter_charges SET state='CANCELAMENTO',
                        message='CANCELAMENTO DO CONTRATO: AGUARDANDO CONFIRMAÇÃO DO INTER',
                        checked_at=now() WHERE ref=%s""",(ch['ref'],))
    try:
        api.cancel(ch['remote_id'],REASON)
    except inter.InterError as exc:
        # A timeout is not proof of rejection. Do not automatically repeat POST.
        raise Pending('SOLICITAÇÃO NÃO CONFIRMADA PELO INTER. CONTRATO PRESERVADO; '
                      'CONSULTE O BANCO E UTILIZE O BOTÃO NOVAMENTE APÓS CONFERIR. '+str(exc)) from None
    return True


def _finalize(db,loan,confirmed_ip,verified):
    # The existing deletion transaction repeats the payment/identity checks
    # after acquiring all installment locks, AND archives the Inter journal.
    def verify_and_archive(conn):
        rows=_locked_contract(conn,loan,confirmed_ip)
        if set(verified)!={ch['ref'] for ch in rows}:
            raise inter.InterError('COBRANÇAS ALTERADAS. REPITA A CONFERÊNCIA ANTES DE EXCLUIR.')
        for ch in rows:
            expected=verified[ch['ref']]
            if _identity(ch)!=_identity(expected) or ch['state']!=expected['state'] or ch['state'] not in SAFE:
                raise inter.InterError('ENCERRAMENTO ALTERADO. ATUALIZE ANTES DE EXCLUIR.')
        if rows:
            n=conn.execute("""INSERT INTO ontera_inter_deleted_charges
                (ref,loan,installment,number,bank_state,remote_id,snapshot)
                SELECT ch.ref,ch.loan,ch.installment,ch.number,ch.state,ch.remote_id,
                       to_jsonb(ch)-'pdf'-'pix_code'
                  FROM ontera_inter_charges ch WHERE loan=%s""",(loan,)).rowcount
            if n!=len(rows):
                raise inter.InterError('ARQUIVAMENTO NÃO CONFIRMADO.')
            n=conn.execute('DELETE FROM ontera_inter_charges WHERE loan=%s',(loan,)).rowcount
            if n!=len(rows):
                raise inter.InterError('ARQUIVAMENTO NÃO CONFIRMADO.')
    ip.delete_contract(db,loan,confirmed_ip=confirmed_ip,validate_locked=verify_and_archive)


def cancel_contract(db, config, loan, *, confirmed_ip=False):
    # Preflight: no network call or archival for a paid/linked contract.
    with db() as conn:
        charges=_locked_contract(conn,loan,confirmed_ip)
    if not charges:
        _finalize(db,loan,confirmed_ip,{})
        return 0
    # Separate DDL transaction before any requests/row locks.
    with db() as conn:
        conn.execute('SELECT pg_advisory_xact_lock(2706381)')
        conn.execute(ARCHIVE)
    s=inter.Settings(config)
    verified={}
    unresolved=[]
    with inter.API(s,write=True) as api:
        # Check EVERY charge first, even the locally expired/cancelled ones.
        # If any payment/uncertain status is found, send no new cancellation.
        checked=[]
        for original in charges:
            ch=_recover(db,api,loan,confirmed_ip,original)
            state=_bank_state(db,api,ch)
            checked.append((ch,state))
            inter.time.sleep(0.55)
        for ch,state in checked:
            if state in SAFE:
                verified[ch['ref']]=_record_inactive(db,loan,confirmed_ip,ch,state)
            else:
                _request_cancel(db,api,loan,confirmed_ip,ch)
                unresolved.append(ch)
                inter.time.sleep(0.65)
        # Inter V3 responds asynchronously. A successful POST alone is not proof.
        for ch in unresolved:
            state=_bank_state(db,api,ch)
            if state in SAFE:
                verified[ch['ref']]=_record_inactive(db,loan,confirmed_ip,ch,state)
            inter.time.sleep(0.55)
    pending=len(charges)-len(verified)
    if pending:
        raise Pending(f'{pending} BOLEPIX AINDA SEM ENCERRAMENTO CONFIRMADO. '
                      'O CONTRATO FOI PRESERVADO. AGUARDE O INTER E CLIQUE NOVAMENTE '
                      'EM CANCELAR / EXCLUIR CONTRATO PARA CONCLUIR.')
    _finalize(db,loan,confirmed_ip,verified)
    return len(verified)
