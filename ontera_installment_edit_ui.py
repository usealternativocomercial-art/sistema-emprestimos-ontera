"""Streamlit UI for financial schedule changes; no API write on polling."""
from datetime import timedelta
from decimal import Decimal
import streamlit as st
import ontera_inter as inter
import ontera_installment_edit as edit

def _money(v): return 'R$ '+f'{v:,.2f}'.replace(',','X').replace('.',',').replace('X','.')
def _date(v): return v.strftime('%d/%m/%Y')

def _checked(db,config,ref):
    s=inter.Settings(config)
    with inter.API(s) as api:
        return edit.reconcile(db,api,ref)[0]

def _notice(status):
    return {'APLICADA':'ALTERAÇÃO CONFIRMADA. FINANCEIRO ATUALIZADO. QUANDO HOUVER BOLEPIX, CONFIRA OS NOVOS CÓDIGOS DE PAGAMENTO.',
            'PENDENTE':'EDIÇÃO REGISTRADA. AGUARDE A CONFIRMAÇÃO DO BANCO INTER.',
            'REJEITADA':'O INTER NÃO ACEITOU A EDIÇÃO. OS DADOS ANTERIORES FORAM PRESERVADOS.'}.get(status,status)

@st.fragment(run_every=60)
def poll_edits(db,query,config,debtor_id):
    pending=query("""SELECT e.ref FROM ontera_installment_edits e JOIN loans l ON l.id=e.loan
        WHERE e.state='PENDENTE' AND l.client=%s
        ORDER BY e.checked_at NULLS FIRST,e.created_at LIMIT 5""",(debtor_id,))
    if not pending: return
    key='_edit_poll_'+str(debtor_id)
    if inter.time.monotonic()-st.session_state.get(key,float('-inf'))<60: return
    st.session_state[key]=inter.time.monotonic()
    # Do not leave old payment documents in the session after changes.
    for row in pending:
        try:
            status=_checked(db,config,row['ref'])
            if status!='PENDENTE':
                st.session_state['edit_notice']=_notice(status)
                st.session_state.pop('inter_invoice_prepared',None)
                st.rerun()
        except Exception:
            # The persistent history and manual button remain available.
            pass
    st.caption('EDIÇÕES PENDENTES: ACOMPANHAMENTO AUTOMÁTICO A CADA MINUTO NESTA TELA.')

def render(db,query,config,loan,rows,edits):
    lid=loan['id']
    pending=[e for e in edits if e['state']=='PENDENTE']
    if edits:
        st.write('**HISTÓRICO DE ALTERAÇÕES DE PARCELAS**')
        st.dataframe([{'PARCELA':e['number'],'VENCIMENTO ANTERIOR':_date(e['old_due']),
          'NOVO VENCIMENTO':_date(e['new_due']),'VALOR ANTERIOR':_money(e['old_capital']+e['old_interest']),
          'NOVO VALOR':_money(e['new_amount']),'SITUAÇÃO':e['state'],
          'MOTIVO':e['reason'],'DATA DO PEDIDO':e['created_at'].astimezone(inter.ZoneInfo('America/Sao_Paulo')).strftime('%d/%m/%Y %H:%M'),
          'OBSERVAÇÃO':e['message'] or ''} for e in reversed(edits)],hide_index=True)
    for e in pending:
        st.warning(f"PARCELA {e['number']}: ALTERAÇÃO PENDENTE. O FINANCEIRO MANTÉM OS DADOS ANTERIORES ATÉ CONFIRMAÇÃO. NÃO ENVIE A FATURA ANTIGA.")
        if e.get('bank_code'):
            st.caption('PROTOCOLO DA EDIÇÃO: '+str(e['bank_code']))
        else:
            st.caption('PROTOCOLO NÃO CONFIRMADO. NÃO REPITA O PEDIDO; CONSULTE O BANCO SE A PENDÊNCIA PERSISTIR.')
        if st.button(f"ATUALIZAR SITUAÇÃO DA EDIÇÃO — PARCELA {e['number']}",key='edit_refresh_'+str(e['id'])):
            try:
                with st.spinner('CONSULTANDO O BANCO INTER...'):
                    status=_checked(db,config,e['ref'])
                st.session_state['edit_notice']=_notice(status)
                st.session_state.pop('inter_invoice_prepared',None)
                st.rerun()
            except inter.InterError as exc: st.warning(str(exc))
            except Exception: st.error('CONSULTA NÃO CONFIRMADA. TENTE NOVAMENTE.')
    if loan.get('replacement_id') or (loan.get('agreement_state') not in (None,'ATIVADA')):
        return
    # All recorded payments, even reversed ones, make this installment ineligible.
    paid={x['installment'] for x in query("""SELECT DISTINCT p.installment FROM payments p
      JOIN installments i ON i.id=p.installment WHERE i.loan=%s""",(lid,))}
    pend_ids={e['installment'] for e in pending}
    eligible=[r for r in rows if r.get('saldo',0)>0 and r['id'] not in paid|pend_ids and not r.get('renegotiated')]
    if not eligible: return
    key='edit_open_'+str(lid)
    if st.button('ALTERAR PARCELA',key=key+'_button',type='primary'):
        st.session_state[key]=not st.session_state.get(key,False)
    if not st.session_state.get(key): return
    with st.container(border=True):
        st.subheader('ALTERAR PARCELA')
        r=st.selectbox('PARCELA EM ABERTO',eligible,format_func=lambda x:f"{x['number']} — {_date(x['due'])} — {_money(edit.total(x))}",key=key+'_installment')
        prefix=key+'_'+str(r['id'])+'_'+str(r['due'])+'_'+str(edit.total(r))
        st.caption('VALOR ATUAL: '+_money(edit.total(r))+' • VENCIMENTO ATUAL: '+_date(r['due']))
        st.caption('O CAPITAL EMPRESTADO NÃO MUDA. A DIFERENÇA DE VALOR ALTERA O RESULTADO FINANCEIRO PROJETADO. O DOCUMENTO ORIGINAL NÃO SERÁ MODIFICADO.')
        st.info('SE HOUVER BOLEPIX ATIVO, A ONTERA SOLICITARÁ A EDIÇÃO AO INTER AUTOMATICAMENTE. AGUARDE A CONFIRMAÇÃO (PODE LEVAR ATÉ 30 MINUTOS).')
        with st.form(prefix+'_form',enter_to_submit=False):
            a,b=st.columns(2)
            due=a.date_input('NOVO VENCIMENTO',value=r['due'],min_value=min(r['due'],max(loan['issued'],inter.today())),
                             max_value=max(r['due'],inter.today()+timedelta(days=3650)),format='DD/MM/YYYY')
            value=b.number_input('NOVO VALOR (R$)',min_value=0.01,max_value=float(edit.LIMIT),value=float(edit.total(r)),step=0.01,format='%.2f')
            reason=st.text_area('MOTIVO DA ALTERAÇÃO',max_chars=500)
            confirmed=st.checkbox('CONFIRMO OS NOVOS DADOS E QUE A ALTERAÇÃO FOI AUTORIZADA PELAS PARTES.')
            submit=st.form_submit_button('SALVAR ALTERAÇÃO',type='primary')
        if submit:
            if not confirmed: st.warning('CONFIRME A ALTERAÇÃO ANTES DE SALVAR.'); return
            try:
                with st.spinner('SALVANDO E ATUALIZANDO O BOLEPIX, QUANDO EXISTENTE...'):
                    status=edit.request_edit(db,config,lid,r['id'],r['due'],edit.total(r),due,Decimal(str(value)),reason)
                st.session_state['edit_notice']=_notice(status)
                st.session_state[key]=False
                st.session_state.pop('inter_invoice_prepared',None)
                st.rerun()
            except inter.InterError as exc: st.error(str(exc))
            except Exception: st.error('ALTERAÇÃO NÃO CONFIRMADA. ATUALIZE A CONSULTA E CONFIRA O HISTÓRICO ANTES DE TENTAR DE NOVO.')
