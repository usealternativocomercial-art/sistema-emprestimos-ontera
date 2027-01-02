"""Tela de cobrança: não expõe credenciais nem solicita pagamentos sem confirmação."""
import json
import base64
import logging
import re
from decimal import Decimal
import streamlit as st
from streamlit.components.v1 import html
import ontera_inter as inter
import ontera_inter_invoice as invoice

PAGE='Cobranças — Banco Inter'
LABELS={'RESERVADA':'EMISSÃO A CONFIRMAR','EM_PROCESSAMENTO':'EM PROCESSAMENTO',
        'A_RECEBER':'A RECEBER','ATRASADO':'VENCIDA','CANCELAMENTO':'CANCELAMENTO SOLICITADO',
        'REVISAR':'CONFERÊNCIA NECESSÁRIA','PROTESTO':'PROTESTO','RECEBIDO':'PAGA',
        'CANCELADO':'CANCELADA','EXPIRADO':'EXPIRADA','FALHA_EMISSAO':'FALHA NA EMISSÃO'}

def formatted(value):
    return 'R$ '+f'{value:,.2f}'.replace(',','X').replace('.',',').replace('X','.')

def copy_pix(code):
    # Pass JSON text to JS safely, preserving the code exactly as returned.
    literal=json.dumps(code,ensure_ascii=True).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    html("""<style>body{margin:0;font-family:Arial,sans-serif}button{background:#174b78;color:white;border:0;
    border-radius:8px;font-weight:600;padding:12px 15px;cursor:pointer;width:100%;font-size:14px}
    button:hover{background:#23649b}#status{font-size:12px;color:#174b78;margin-top:4px}textarea{width:98%;box-sizing:border-box}</style>
    <button id="copy" type="button">COPIAR PIX COPIA E COLA</button><div id="status" role="status"></div>
    <textarea id="manual" hidden readonly aria-label="Código Pix"></textarea>
    <script>const code="""+literal+""";
    const manual=document.getElementById('manual'),status=document.getElementById('status');
    document.getElementById('copy').addEventListener('click',async()=>{
      let copied=false;
      try{await navigator.clipboard.writeText(code);copied=true;}catch(e){
        manual.hidden=false;manual.value=code;manual.focus();manual.select();
        try{copied=document.execCommand('copy');}catch(e){}
      }
      if(copied){manual.hidden=true;status.textContent='PIX COPIADO!';}
      else{manual.hidden=false;manual.value=code;manual.focus();manual.select();
        status.textContent='PRESSIONE CTRL+C OU COPIE O CAMPO.';}
    });</script>""",height=118,scrolling=False)


@st.fragment(run_every=180)
def page_auto_sync(db,config):
    if not inter.enabled(config('INTER_PAGE_AUTO_SYNC')):
        return
    s=inter.Settings(config)
    try: s.validate()
    except inter.InterError: return
    now=inter.time.monotonic()
    if now-st.session_state.get('_inter_auto_last',float('-inf'))<180: return
    st.session_state['_inter_auto_last']=now
    try:
        with inter.API(s) as api: n,p,e=inter.sync_batch(db,api,limit=10)
        if n:
            st.session_state.pop('inter_invoice_prepared',None)
            st.session_state['inter_message']=f'ATUALIZAÇÃO AUTOMÁTICA: {n} CONSULTADAS • {p} BAIXAS • {e} PENDÊNCIAS DE CONSULTA.'
            st.rerun()
    except Exception:
        st.caption('ATUALIZAÇÃO AUTOMÁTICA INDISPONÍVEL. USE ATUALIZAR COBRANÇAS.')

def open_installments_by_loan(query,view,debtor_id):
    # Reuse the same balance calculation as Financeiro, including partial
    # payments, reversals and effective renegotiations.
    sql=("SELECT * FROM ("+view+" WHERE l.client=%s) AS balances "
         "WHERE balances.saldo>0 AND NOT balances.renegotiated "
         "ORDER BY balances.loan,balances.number")
    grouped={}
    for row in query(sql,(debtor_id,)):
        if row['saldo']>0 and not row.get('renegotiated'):
            grouped.setdefault(row['loan'],[]).append(row)
    return grouped

def render(db,query,config,select_debtor,view,read_client_address):
    st.title('COBRANÇAS — BANCO INTER')
    st.caption('BOLETO E PIX NA MESMA COBRANÇA • UMA COBRANÇA POR PARCELA • BAIXA SOMENTE APÓS CONFIRMAÇÃO DO BANCO')
    try:
        if not st.session_state.get('_inter_schema_ready_3813'):
            inter.initialize(db)
            st.session_state['_inter_schema_ready_3813']=True
    except Exception:
        st.error('NÃO FOI POSSÍVEL PREPARAR AS TABELAS INTER. CONFIRA AS PERMISSÕES DO BANCO.')
        return
    s=inter.Settings(config)
    configured=True
    try: s.validate()
    except inter.InterError as e:
        configured=False
        st.info(str(e))
    if configured:
        st.caption(f'CONTA DE RECEBIMENTO INTER: ••••{s.account[-4:]} — '+('RECEBIMENTO CENTRALIZADO ATIVO' if s.centralized else 'SOMENTE CREDOR TITULAR'))
    if not s.enabled: st.warning('EMISSÃO DESATIVADA. ATIVE INTER_ENABLED SOMENTE APÓS VALIDAR A CONTA E AS TARIFAS.')
    if configured:
        if st.button('TESTAR CONEXÃO (SEM EMITIR)',key='inter_test'):
            try:
                with inter.API(s,write=s.enabled) as api:
                    api.auth()
                    # Read-only account test; no payer information is printed or stored.
                    api.object(api.call('GET','',params={'dataInicial':str(inter.today()),'dataFinal':str(inter.today()),
                               'paginacao.itensPorPagina':1}))
                st.success('AUTENTICAÇÃO E CONSULTA INTER CONFIRMADAS. TESTE NÃO EMITIU NENHUMA COBRANÇA.')
            except inter.InterError as e: st.error(str(e))
        if st.button('ATUALIZAR COBRANÇAS / CONCILIAR',key='inter_scan'):
            st.session_state.pop('inter_invoice_prepared',None)
            with st.spinner('CONSULTANDO O BANCO INTER...'):
                try:
                    with inter.API(s) as api: n,p,e=inter.sync_batch(db,api)
                    st.session_state['inter_message']=f'{n} CONSULTADAS • {p} BAIXAS • {e} PENDÊNCIAS DE CONSULTA.'
                    st.rerun()
                except inter.InterError as e: st.error(str(e))
                except Exception: st.error('CONCILIAÇÃO INTERROMPIDA. CONFIRA O HISTÓRICO E TENTE NOVAMENTE.')
    page_auto_sync(db,config)
    if st.session_state.get('inter_message'):
        st.info(st.session_state.pop('inter_message'))
    st.caption('A ROTINA AGENDADA (INTER_SYNC.PY) PRECISA ESTAR ATIVA PARA CONCILIAR MESMO COM O SISTEMA FECHADO.')
    debtor=select_debtor('inter')
    if debtor is None:
        # Operational review does not expose names/documents before a search.
        rows=query("""SELECT state,count(*) AS n FROM ontera_inter_charges GROUP BY state ORDER BY state""")
        if rows:
            st.subheader('RESUMO DE COBRANÇAS')
            st.dataframe([{'SITUAÇÃO':LABELS.get(x['state'],x['state']),'QUANTIDADE':x['n']} for x in rows],hide_index=True)
        if configured:
            by_creditor=query("""SELECT creditor_id,creditor_tax,creditor_name,
                count(*) AS total, count(*) FILTER (WHERE state='RECEBIDO') AS paid,
                COALESCE(sum(paid_amount) FILTER (WHERE state='RECEBIDO'),0) AS received,
                COALESCE(sum(amount) FILTER (WHERE state IN ('A_RECEBER','ATRASADO')),0) AS open_amount,
                count(*) FILTER (WHERE state='REVISAR') AS review
                FROM ontera_inter_charges WHERE account=%s AND receiver_tax=%s
                GROUP BY creditor_id,creditor_tax,creditor_name ORDER BY creditor_name,creditor_tax""",(s.account,s.tax))
            if by_creditor:
                st.subheader('COBRANÇAS INTER POR CREDOR')
                st.dataframe([{'CREDOR':x['creditor_name'] or 'CREDOR HISTÓRICO',
                    'EMISSÕES':x['total'],'BAIXAS':x['paid'],
                    'RECEBIDO (BRUTO)':formatted(x['received']),
                    'A RECEBER / VENCIDO':formatted(x['open_amount']),
                    'EM CONFERÊNCIA':x['review']} for x in by_creditor],hide_index=True)
        return
    open_by_loan=open_installments_by_loan(query,view,debtor['id'])
    if not open_by_loan:
        st.info('NENHUM CONTRATO COM PARCELAS EM ABERTO PARA ESTE CLIENTE.')
        return
    loans=query("""SELECT l.id,c.id AS creditor_id,c.name AS creditor_name,c.tax AS creditor_tax,c.city AS creditor_city,c.address AS creditor_address FROM loans l
      JOIN people c ON c.id=l.creditor WHERE l.client=%s AND l.id=ANY(%s) ORDER BY l.id DESC""",(debtor['id'],list(open_by_loan)))
    if not loans: st.info('NENHUM CONTRATO COM PARCELAS EM ABERTO PARA ESTE CLIENTE.'); return
    loan=st.selectbox('CONTRATO',loans,index=None,format_func=lambda l:f"{l['id']} — {l['creditor_name']}",key=f'inter_loan_{debtor["id"]}')
    if loan is None or loan['id'] not in open_by_loan: return
    lid=loan['id']
    rows=open_by_loan[lid]
    # Keep bank history in the database, but never include settled
    # installments in the operational issuance list/history below.
    charges=query('SELECT ref,installment,number,loan,creditor_tax,creditor_id,creditor_name,receiver_tax,account,payer_tax,amount,due,state,remote_id,pix_code,payment_id,paid_amount,paid_date,paid_method,message,checked_at,created_at,late_penalty_pct,late_mora_pct,late_window_days,edit_pending,edit_revision,pdf IS NOT NULL AS has_pdf FROM ontera_inter_charges WHERE loan=%s AND installment=ANY(%s) ORDER BY number,created_at DESC',(lid,[r['id'] for r in rows]))
    latest={}
    for ch in charges: latest.setdefault(ch['installment'],ch)
    valid=[]
    st.subheader('PARCELAS EM ABERTO')
    creditor={'id':loan['creditor_id'],'name':loan['creditor_name'],'tax':loan['creditor_tax']}
    third=inter.digits(creditor['tax'])!=s.tax
    can_issue=configured and s.enabled and (not third or s.centralized)
    st.write(f"**CREDOR DO CONTRATO:** {creditor['name']}")
    if configured and third:
        if s.centralized:
            st.info('RECEBIMENTO NA CONTA INTER DO GRUPO. O CREDOR DO CONTRATO É IDENTIFICADO COMO BENEFICIÁRIO FINAL. O VÍNCULO FINANCEIRO NÃO MUDA.')
        else:
            st.warning('PARA EMITIR PARA OUTRO CREDOR DO GRUPO, ATIVE INTER_CENTRALIZED_RECEIPTS NOS SECRETS APÓS AUTORIZAÇÃO DO INTER.')
    for r in rows:
        ch=latest.get(r['id'])
        with st.container(border=True):
            a,b,c=st.columns([2,2,2])
            a.write(f"**PARCELA {r['number']} • {r['due'].strftime('%d/%m/%Y')}**")
            b.write('**SALDO: '+formatted(r['saldo'])+'**')
            c.write(('EDIÇÃO PENDENTE' if ch.get('edit_pending') else LABELS[ch['state']]) if ch else 'SEM BOLEPIX')
            if ch and ch['state'] not in ('CANCELADO','EXPIRADO','FALHA_EMISSAO'):
                show_charge(db,config,s,configured,ch,debtor=debtor,creditor=creditor)
            elif r['saldo']>=Decimal('2.50') and r['due']>=inter.today() and not r.get('renegotiated'):
                valid.append(r)
            elif r['saldo']>0 and r['due']<inter.today():
                st.caption('VENCIMENTO ORIGINAL JÁ PASSOU. NÃO É EMITIDA NOVA COBRANÇA COM DATA ALTERADA.')
    if valid and can_issue:
        st.subheader('GERAR BOLEPIX')
        st.caption('CONFIRA OS DADOS DO PAGADOR. EMISSÃO PELO SALDO ATUAL. O VENCIMENTO ORIGINAL É PRESERVADO.')
        if s.late_fees:
            st.info('ENCARGOS AUTOMÁTICOS APÓS O VENCIMENTO: MULTA ÚNICA DE 20% E JUROS DE MORA DE 20% AO MÊS, CALCULADOS PELO INTER.')
            st.caption('APLIQUE SOMENTE AOS CONTRATOS COBERTOS PELA VALIDAÇÃO JURÍDICA. O VALOR NOMINAL DA PARCELA NÃO É ALTERADO.')
        else:
            st.caption('SEM NOVOS JUROS OU MULTAS AUTOMÁTICOS. ENCARGOS DESATIVADOS NOS SECRETS.')
        person=query('SELECT * FROM people WHERE id=%s',(debtor['id'],))[0]
        address_fields,uncertain=read_client_address(person)
        if uncertain:
            st.caption('ENDEREÇO ANTIGO RECUPERADO DO CADASTRO. CONFIRA OS CAMPOS ANTES DE EMITIR.')
        beneficiary_fields=None
        with st.form('inter_issue_'+str(lid),enter_to_submit=False):
            st.write(f"**PAGADOR:** {person['name']} — {person['tax']}")
            selection=st.multiselect('PARCELAS A EMITIR',valid,format_func=lambda r:f"{r['number']} — {r['due'].strftime('%d/%m/%Y')} — {formatted(r['saldo'])}")
            all_installments=st.checkbox('SELECIONAR TODAS AS PARCELAS ELEGÍVEIS (ATÉ 10)')
            a,b=st.columns([3,1])
            street=a.text_input('LOGRADOURO',value=address_fields['logradouro'])
            number=b.text_input('NÚMERO',value=address_fields['numero'])
            a,b,c,d=st.columns([2,2,1,1])
            district=a.text_input('BAIRRO',value=address_fields['bairro'])
            town=b.text_input('CIDADE',value=address_fields['cidade'])
            uf=c.text_input('UF',value=address_fields['uf'],max_chars=2)
            postal=d.text_input('CEP',value=address_fields['cep'],max_chars=9)
            if third:
                st.divider()
                st.write(f"**BENEFICIÁRIO FINAL (CREDOR DO CONTRATO):** {creditor['name']} — {creditor['tax']}")
                creditor_addr=loan['creditor_address'] or ''
                creditor_city=(loan['creditor_city'] or '').rsplit('/',1)
                creditor_cep=re.search(r'\bCEP\s*(\d{5})-?(\d{3})',creditor_addr,re.I)
                creditor_base=re.split(r'\s+-\s+CEP',creditor_addr,flags=re.I)[0]
                credit_address=st.text_input('ENDEREÇO DO CREDOR (INCLUIR NÚMERO)',value=creditor_base)
                a,b,c,d=st.columns([2,2,1,1])
                credit_district=a.text_input('BAIRRO DO CREDOR',value='BELA VISTA')
                credit_town=b.text_input('CIDADE DO CREDOR',value=creditor_city[0])
                credit_uf=c.text_input('UF DO CREDOR',value=creditor_city[1].strip() if len(creditor_city)==2 else '',max_chars=2)
                credit_postal=d.text_input('CEP DO CREDOR',value=''.join(creditor_cep.groups()) if creditor_cep else '',max_chars=9)
                beneficiary_fields={'endereco':credit_address,'bairro':credit_district,'cidade':credit_town,'uf':credit_uf,'cep':credit_postal}
            days=st.number_input('DIAS PARA RECEBIMENTO APÓS O VENCIMENTO',min_value=0,max_value=60,value=30,step=1)
            st.caption('AO CLICAR EM GERAR, SERÃO EMITIDAS COBRANÇAS REAIS NO BANCO INTER.')
            submitted=st.form_submit_button('GERAR BOLEPIX SELECIONADOS',type='primary')
        if submitted:
            if all_installments: selection=valid
            if not selection: st.warning('SELECIONE AS PARCELAS PARA EMITIR.')
            elif len(selection)>10: st.warning('EMITA EM LOTES DE ATÉ 10 PARCELAS PARA RESPEITAR OS LIMITES DA API.')
            else:
                msg=[]
                try:
                    beneficiary=inter.beneficiary_data(creditor,beneficiary_fields) if third else None
                    payer=inter.payer_data(person,{'endereco':street,'numero':number,'bairro':district,'cidade':town,'uf':uf,'cep':postal})
                    with st.spinner('SOLICITANDO EMISSÃO AO INTER...'):
                        with inter.API(s,write=True) as api:
                            for r in selection:
                                try:
                                    # The configured bank authorization covers the group's authorized creditors.
                                    # The explicit submit button is the issuance confirmation.
                                    ref=inter.issue(db,api,r['id'],r['saldo'],payer,int(days),expected_creditor=creditor,beneficiary=beneficiary,authorized=bool(s.centralized and submitted))
                                    msg.append(f"PARCELA {r['number']}: EMISSÃO SOLICITADA.")
                                    try: inter.sync_one(db,api,ref)
                                    except inter.InterError: pass
                                except inter.InterError as e:
                                    msg.append(f"PARCELA {r['number']}: {e}")
                                    # No further charges after ambiguous emission.
                                    break
                                inter.time.sleep(0.65)
                    st.session_state['inter_message']=' | '.join(msg)
                    st.rerun()
                except inter.InterError as e: st.error(str(e))
                except Exception: st.error('EMISSÃO INTERROMPIDA. CONSULTE O HISTÓRICO ANTES DE REPETIR.')
    if charges:
        st.subheader('HISTÓRICO DAS PARCELAS EM ABERTO')
        st.dataframe([{'PARCELA':ch['number'],'CREDOR':ch['creditor_name'] or 'CREDOR HISTÓRICO','REFERÊNCIA':ch['ref'],'VALOR':formatted(ch['amount']),
                       'VENCIMENTO':ch['due'].strftime('%d/%m/%Y'),'SITUAÇÃO':LABELS[ch['state']],
                       'RECEBIMENTO':ch['paid_date'],'MEIO':ch['paid_method'],'OBSERVAÇÃO':ch['message']} for ch in charges],hide_index=True)

def _attempt_invoice_download(pdf,filename):
    """Try a browser download once after an explicit generation click.
    A native Streamlit download remains available if the browser blocks it.
    No network request, parent-frame access or persistent browser storage.
    """
    content=json.dumps(base64.b64encode(pdf).decode('ascii'))
    safe_name=json.dumps(filename,ensure_ascii=True).replace('<','\\u003c').replace('>','\\u003e')
    html("""<body><script>
    const data=atob("""+content+""");
    const array=new Uint8Array(data.length);
    for(let i=0;i<data.length;i++) array[i]=data.charCodeAt(i);
    const url=URL.createObjectURL(new Blob([array],{type:'application/pdf'}));
    const a=document.createElement('a');
    a.href=url;a.download="""+safe_name+""";document.body.appendChild(a);
    a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);
    </script></body><!--"""+str(inter.time.monotonic())+"""-->""",height=0,scrolling=False)


@st.fragment
def show_invoice(db,s,ch,debtor,creditor):
    """Run the preparation and download in an isolated widget fragment."""
    ref=ch['ref']
    state_key='inter_invoice_prepared'
    # Bind the session result to the exact charge, creditor, account and debtor.
    identity=(ref,str(ch['remote_id']),ch['creditor_tax'],inter.digits(debtor.get('tax')),
              ch['account'],ch['amount'],ch['due'],ch['loan'],ch['number'],
              creditor.get('id'),inter.digits(creditor.get('tax')),ch.get('receiver_tax'),
              ch.get('late_penalty_pct'),ch.get('late_mora_pct'),ch.get('late_window_days'),ch.get('edit_revision'))
    filename=f"fatura_ontera_{ch['loan']}_{ch['number']}.pdf"
    requested=st.button('GERAR E BAIXAR FATURA MINIMALISTA PDF',key='inter_invoice_'+ref,type='primary')
    if requested:
        st.session_state.pop(state_key,None)
        outcome={'identity':identity,'at':inter.time.monotonic(),'ref':ref}
        stage='CONSULTA AO BANCO'
        try:
            with st.spinner('CONFERINDO OS CÓDIGOS OFICIAIS E GERANDO A FATURA...'):
                with inter.API(s) as api:
                    details=invoice.fetch_invoice(db,api,ref,debtor,creditor)
                stage='GERAÇÃO DO PDF'
                pdf=invoice.make_invoice(details)
                if not isinstance(pdf,bytes) or not pdf.startswith(b'%PDF-'):
                    raise inter.InterError('O PDF PERSONALIZADO NÃO FOI GERADO CORRETAMENTE.')
            outcome['pdf']=pdf
        except inter.InterError as e:
            outcome['warning']='FATURA NÃO GERADA: '+str(e)
        except Exception as e:
            # Do not log raw bank responses, credentials or personal data.
            logging.getLogger(__name__).error('Falha na fatura: etapa=%s classe=%s',stage,type(e).__name__)
            outcome['error']=f'FATURA NÃO GERADA — ETAPA: {stage} ({type(e).__name__}). ENVIE ESTA MENSAGEM PARA DIAGNÓSTICO.'
        outcome['at']=inter.time.monotonic()
        st.session_state[state_key]=outcome
    saved=st.session_state.get(state_key)
    if not (saved and saved.get('identity')==identity
            and inter.time.monotonic()-saved.get('at',0)<=300):
        return
    if saved.get('warning'):
        st.warning(saved['warning'])
        return
    if saved.get('error'):
        st.error(saved['error'])
        return
    pdf=saved.get('pdf')
    if not pdf:
        return
    if not requested:
        try:
            current=inter.read_charge(db,ref)
            keys=('remote_id','creditor_tax','receiver_tax','creditor_id','payer_tax','account',
                  'amount','due','loan','number','late_penalty_pct','late_mora_pct','late_window_days','edit_revision')
            if (not current or current.get('edit_pending') or current['state'] not in ('A_RECEBER','ATRASADO')
                    or not inter.receiver_matches(s,current)
                    or any(current.get(k)!=ch.get(k) for k in keys)):
                st.session_state.pop(state_key,None)
                st.warning('COBRANÇA ALTERADA. ATUALIZE A SITUAÇÃO ANTES DE GERAR A FATURA.')
                return
        except Exception:
            st.session_state.pop(state_key,None)
            st.warning('NÃO FOI POSSÍVEL RECONFIRMAR A COBRANÇA. GERE A FATURA NOVAMENTE.')
            return
    # Always present the native download control; no need to click Generate
    # again merely because the browser blocks an automatic download.
    st.success('FATURA PERSONALIZADA GERADA COM SUCESSO.')
    st.download_button('BAIXAR FATURA PDF',pdf,filename,mime='application/pdf',
        key='inter_invoice_pdf_'+ref,type='primary')
    st.caption('SE O DOWNLOAD NÃO INICIAR, CLIQUE EM BAIXAR FATURA PDF. USE APENAS UM DOS MEIOS DE PAGAMENTO.')
    if requested:
        try:
            _attempt_invoice_download(pdf,filename)
        except Exception:
            # The native download remains available on unsupported browsers.
            pass


def show_charge(db,config,s,configured,ch,*,debtor,creditor):
    ref=ch['ref']
    same_account=configured and inter.receiver_matches(s,ch)
    st.caption('REFERÊNCIA '+ref)
    if ch.get('creditor_name'): st.caption('CREDOR: '+ch['creditor_name'])
    if same_account: st.caption('RECEBIMENTO INTER: ••••'+s.account[-4:])
    penalty,mora,_=inter.late_terms(ch)
    if penalty or mora:
        st.caption(f'ENCARGOS DESTA EMISSÃO: MULTA {penalty:.2f}% • MORA MENSAL {mora:.2f}%'.replace('.',','))
    if ch.get('edit_pending'):
        st.warning('ALTERAÇÃO DE VALOR/VENCIMENTO PENDENTE NO INTER. A FATURA, O PIX E O CANCELAMENTO FICAM BLOQUEADOS ATÉ A CONFIRMAÇÃO.')
        if same_account and st.button('ATUALIZAR EDIÇÃO NO INTER',key='inter_edit_sync_'+ref):
            try:
                from ontera_installment_edit import reconcile
                with st.spinner('CONSULTANDO A EDIÇÃO...'):
                    with inter.API(s) as api: outcome,_=reconcile(db,api,ref)
                st.session_state['inter_message']='EDIÇÃO: '+outcome
                st.session_state.pop('inter_invoice_prepared',None)
                st.rerun()
            except inter.InterError as e: st.warning(str(e))
            except Exception: st.error('NÃO FOI POSSÍVEL CONSULTAR A EDIÇÃO. TENTE NOVAMENTE.')
        return
    if ch['message']: st.warning(ch['message'])
    if ch['state']=='RECEBIDO':
        st.success('BAIXA CONFIRMADA: '+str(ch['paid_date'])+' • '+str(ch['paid_method'])+' • '+formatted(ch.get('paid_amount') or ch['amount']))
        return
    if ch['state'] in ('A_RECEBER','ATRASADO') and same_account:
        if ch.get('remote_id'):
            show_invoice(db,s,ch,debtor,creditor)
        a,b=st.columns(2)
        if ch['has_pdf']:
            # Fetch only for the chosen contract and a real payable bank charge.
            data=inter.read_charge(db,ref)
            if data and data['state'] in ('A_RECEBER','ATRASADO') and data['pdf']:
                a.download_button('BAIXAR BOLETO ORIGINAL',bytes(data['pdf']),f"boleto_{ch['loan']}_{ch['number']}.pdf",mime='application/pdf',key='inter_pdf_'+ref)
        else:
            a.info('PDF AINDA NÃO DISPONÍVEL.')
        with b:
            if ch['pix_code']: copy_pix(ch['pix_code'])
            else: st.info('PIX AINDA NÃO DISPONÍVEL. CONFIRA A CHAVE PIX DA CONTA.')
    if same_account and ch['state'] not in inter.FINAL:
        if st.button('ATUALIZAR SITUAÇÃO',key='inter_sync_'+ref):
            st.session_state.pop('inter_invoice_prepared',None)
            try:
                with inter.API(s) as api: inter.sync_one(db,api,ref)
                st.rerun()
            except inter.InterError as e: st.warning(str(e))
            except Exception: st.error('ATUALIZAÇÃO NÃO CONFIRMADA.')
        if s.enabled and ch['state'] in ('A_RECEBER','ATRASADO','EM_PROCESSAMENTO','PROTESTO','CANCELAMENTO'):
            with st.expander('CANCELAR COBRANÇA'):
                with st.form('inter_cancel_form_'+ref):
                    reason=st.text_input('MOTIVO',max_chars=50)
                    ack=st.checkbox('CONFIRMO O CANCELAMENTO NO BANCO (NÃO É ESTORNO).')
                    submit=st.form_submit_button('SOLICITAR CANCELAMENTO')
                if submit:
                    if not ack: st.warning('CONFIRME A SOLICITAÇÃO.')
                    else:
                        st.session_state.pop('inter_invoice_prepared',None)
                        try:
                            with inter.API(s,write=True) as api: inter.cancel_charge(db,api,ref,reason)
                            st.rerun()
                        except inter.InterError as e: st.warning(str(e)+' ATUALIZE A SITUAÇÃO ANTES DE NOVA TENTATIVA.')
                        except Exception: st.error('CANCELAMENTO NÃO CONFIRMADO.')
