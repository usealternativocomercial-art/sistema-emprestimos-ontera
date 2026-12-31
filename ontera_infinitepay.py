"""ONTERA - InfinitePay Checkout, server-side only.
No API call is made on import. All financial writes are transactional.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo
import json
import re
import secrets

API = "https://api.checkout.infinitepay.io"
SCHEMA = """
CREATE TABLE IF NOT EXISTS ontera_ip_installation (singleton boolean PRIMARY KEY CHECK(singleton), marker text NOT NULL);
CREATE TABLE IF NOT EXISTS ontera_ip_charges (
    order_nsu text PRIMARY KEY,
    installment bigint NOT NULL REFERENCES installments(id),
    creditor_tax text NOT NULL,
    handle text NOT NULL,
    amount_cents bigint NOT NULL CHECK(amount_cents>=100),
    state text NOT NULL CHECK(state IN ('EMISSAO','ABERTA','REVISAR','PAGA','ENCERRADA')),
    url text,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    transaction_nsu text UNIQUE,
    payment_id bigint UNIQUE REFERENCES payments(id),
    message text
);
CREATE UNIQUE INDEX IF NOT EXISTS ontera_ip_one_active
ON ontera_ip_charges(installment)
WHERE state IN ('EMISSAO','ABERTA','REVISAR','PAGA');
CREATE TABLE IF NOT EXISTS ontera_ip_events (
    order_nsu text NOT NULL REFERENCES ontera_ip_charges(order_nsu),
    transaction_nsu text NOT NULL,
    slug text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    state text NOT NULL DEFAULT 'PENDENTE'
      CHECK(state IN ('PENDENTE','REVISAR','APLICADO')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt timestamptz NOT NULL DEFAULT now(),
    checked_at timestamptz,
    capture_method text,
    bank_amount bigint,
    message text,
    PRIMARY KEY(order_nsu,transaction_nsu,slug)
);
CREATE INDEX IF NOT EXISTS ontera_ip_events_pending
ON ontera_ip_events(next_attempt) WHERE state='PENDENTE';
"""
# Keep the bank journal independent of contracts deleted in ONTERA.
# The foreign keys remain in place for all live charges.
ARCHIVE_SCHEMA = """
ALTER TABLE ontera_ip_charges
    ALTER COLUMN installment DROP NOT NULL,
    ADD COLUMN deleted_at timestamptz,
    ADD COLUMN deleted_loan integer,
    ADD COLUMN deleted_installment bigint,
    ADD COLUMN deleted_number integer,
    ADD COLUMN deleted_client_id bigint,
    ADD COLUMN deleted_payment_id bigint,
    ADD COLUMN deleted_payment_reversed boolean,
    ADD COLUMN deleted_state text,
    ADD CONSTRAINT ontera_ip_archive_integrity CHECK (
        (installment IS NOT NULL AND deleted_at IS NULL) OR
        (installment IS NULL AND payment_id IS NULL AND deleted_at IS NOT NULL
         AND deleted_loan IS NOT NULL AND deleted_installment IS NOT NULL
         AND deleted_state IS NOT NULL)
    );
"""
# Recomputed under an installment lock, using exactly the legacy balance formula.
BALANCE_SQL = """
SELECT i.id,i.loan,i.number,i.due,c.tax AS creditor_tax,
 i.capital+i.interest-COALESCE(s.paid,0)+COALESCE(s.charges,0)-COALESCE(s.discount,0) AS balance,
 EXISTS(SELECT 1 FROM renegotiations r WHERE
    (r.source_loan=i.loan AND r.state<>'CANCELADA') OR
    (r.new_loan=i.loan AND r.state<>'ATIVADA')) AS blocked
FROM installments i JOIN loans l ON l.id=i.loan JOIN people c ON c.id=l.creditor
LEFT JOIN (SELECT SUM(amount) paid,SUM(charges) charges,SUM(discount) discount
    FROM payments WHERE installment=%s AND NOT reversed) s ON true
WHERE i.id=%s
"""

class IntegrationError(Exception):
    pass

def digits(value):
    return re.sub(r'[^0-9]', '', str(value or ''))

def now():
    return datetime.now(timezone.utc)

def today_br():
    return datetime.now(ZoneInfo("America/Sao_Paulo")).date()

def cents(value):
    n = Decimal(value) * 100
    if not n.is_finite() or n != n.to_integral_value():
        raise IntegrationError("VALOR INVÁLIDO.")
    return int(n)

def secure_base(value):
    try:
        x=urlsplit(str(value).strip())
        if x.scheme=="https" and x.hostname and x.username is None and x.password is None and not x.query and not x.fragment and x.path in ('','/') and x.port in (None,443):
            return f"https://{x.hostname}"
    except ValueError:
        pass
    return ""

CHECKOUT_HOSTS = frozenset(("checkout.infinitepay.io","buy.infinitepay.io"))

def checkout_url(value):
    if not isinstance(value,str) or not 1<=len(value)<=4096 or any(ord(c)<=32 or ord(c)==127 for c in value) or "\\" in value:
        return False
    try:
        x=urlsplit(value)
        return (x.scheme=="https" and x.hostname in CHECKOUT_HOSTS
                and x.username is None and x.password is None
                and x.port in (None,443) and bool(x.path.strip('/')))
    except ValueError:
        return False

def api_error_detail(data, code=None):
    """Diagnostic with fixed safe labels only. Never expose bank response,
    credentials, URL, webhook secret, customer data, or echoed request."""
    text=" ".join(str(data.get(k,""))[:800] for k in ("message","error","code","error_code","detail","errors")).lower() if isinstance(data,dict) else ""
    prefix=f"HTTP {code} — " if code else "API — "
    if "external_checkout_not_enabled" in text or "external checkout is not enabled" in text:
        return prefix+"CHECKOUT INTEGRADO NÃO HABILITADO NA CONTA."
    if code==401:
        return prefix+"AUTENTICAÇÃO RECUSADA. CONFIRA A API KEY."
    if code==403:
        return prefix+"ACESSO RECUSADO. CONFIRA SE A INFINITETAG E A API KEY PERTENCEM À MESMA CONTA E SE O CHECKOUT ESTÁ HABILITADO."
    if "api_key" in text or "api key" in text or "x-api-key" in text:
        return prefix+"CONFIRA A CHAVE E AS PERMISSÕES DA API."
    fields={"handle":"INFINITETAG","valid_until":"VALIDADE DO LINK","payment_methods_enabled":"MEIOS DE PAGAMENTO","single_payment":"PAGAMENTO ÚNICO","require_delivery_address":"ENDEREÇO DE ENTREGA","order_nsu":"REFERÊNCIA DA COBRANÇA","webhook":"ENDEREÇO DO RECEPTOR","price":"VALOR DA COBRANÇA","description":"DESCRIÇÃO","items":"ITENS"}
    for key, label in fields.items():
        if key in text:
            return prefix+"A API INDICOU O CAMPO "+label+". CONFIRA A VALIDAÇÃO COM O SUPORTE."
    if code==429:
        return prefix+"LIMITE DE REQUISIÇÕES. NÃO REPITA SEM CONFERIR."
    if code and 500<=code<=599:
        return prefix+"INSTABILIDADE DO SERVIÇO; CRIAÇÃO NÃO CONFIRMADA."
    if code in (400,422):
        return prefix+"DADOS DA EMISSÃO RECUSADOS OU INVÁLIDOS. CONFERIR COM O SUPORTE."
    return prefix+"RESPOSTA NÃO CONFIRMADA. CONFIRA O PAINEL."

def extract_checkout_link(response):
    if not isinstance(response,dict):
        raise IntegrationError("RESPOSTA INESPERADA DA API.")
    if response.get("success") is False:
        raise IntegrationError(api_error_detail(response))
    links={response[k] for k in ("checkout_url","link","url") if isinstance(response.get(k),str) and checkout_url(response[k])}
    if len(links)==1:
        return links.pop()
    if len(links)>1:
        raise IntegrationError("A API DEVOLVEU LINKS DIFERENTES; CONFERÊNCIA NECESSÁRIA.")
    if any(k in response for k in ("checkout_url","link","url")):
        raise IntegrationError("A API DEVOLVEU UM LINK COM FORMATO OU DOMÍNIO NÃO RECONHECIDO.")
    raise IntegrationError("A API NÃO DEVOLVEU CHECKOUT_URL, LINK OU URL.")
    
class Settings:
    def __init__(self, cfg):
        # V3.7.3: integration retired. Even a stale true secret cannot
        # re-enable issuing links. Receiver readiness remains independent
        # for reconciling already issued charges before service suspension.
        self.enabled = False
        self.handle = str(cfg("INFINITEPAY_HANDLE") or "").strip().lstrip("$")
        self.key = str(cfg("INFINITEPAY_API_KEY") or "").strip()
        self.tax = digits(cfg("INFINITEPAY_CREDITOR_TAX"))
        self.secret = str(cfg("INFINITEPAY_WEBHOOK_SECRET") or "").strip()
        self.base = secure_base(cfg("INFINITEPAY_WEBHOOK_BASE_URL") or "")
        self.ready = bool(re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',self.handle) and self.key and len(self.tax) in (11,14) and re.fullmatch(r'[A-Za-z0-9_-]{32,128}',self.secret))
    @property
    def webhook_url(self):
        return self.base + "/webhook/" + self.secret
    @property
    def can_issue(self):
        return False  # Emission and link recovery disabled in V3.7.3.

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def http_json(url, *, payload=None, headers=None, timeout=15):
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    req = Request(url, data=data, headers={"Accept":"application/json","Content-Type":"application/json",**(headers or {})})
    try:
        with build_opener(NoRedirect()).open(req,timeout=timeout) as res:
            raw=res.read(262145)
            if len(raw)>262144:
                raise IntegrationError("RESPOSTA ACIMA DO LIMITE.")
            value=json.loads(raw)
            if not isinstance(value,dict):
                raise IntegrationError("RESPOSTA INESPERADA.")
            return value
    except HTTPError as e:
        try:
            raw=e.read(16385)
            detail=json.loads(raw) if len(raw)<=16384 else {}
        except (OSError,ValueError):
            detail={}
        finally:
            e.close()
        raise IntegrationError(api_error_detail(detail,e.code)) from None
    except (URLError,TimeoutError,OSError,ValueError):
        raise IntegrationError("COMUNICAÇÃO NÃO CONFIRMADA. NÃO REPITA A EMISSÃO SEM CONFERIR O PAINEL.") from None

def initialize(db):
    with db() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(2707370)")
        conn.execute(SCHEMA)
        migrate_archive(conn)
        conn.execute("INSERT INTO ontera_ip_installation(singleton,marker) VALUES(true,%s) ON CONFLICT DO NOTHING",(secrets.token_hex(32),))

def has_charge_table(conn):
    return conn.execute("SELECT to_regclass('ontera_ip_charges') IS NOT NULL AS ready").fetchone()["ready"]

def migrate_archive(conn):
    # Caller holds the schema advisory lock, in a separate transaction
    # from the contract/financial row locks.
    ready=conn.execute("""SELECT EXISTS(SELECT 1 FROM pg_attribute
        WHERE attrelid=to_regclass('ontera_ip_charges')
          AND attname='deleted_at' AND NOT attisdropped) AS ready""").fetchone()["ready"]
    if not ready:
        conn.execute(ARCHIVE_SCHEMA)

def has_contract_charges(conn, loan):
    return has_charge_table(conn) and bool(conn.execute("""SELECT 1
        FROM ontera_ip_charges ch JOIN installments i ON i.id=ch.installment
        WHERE i.loan=%s LIMIT 1""",(loan,)).fetchone())

def delete_contract(db, loan, *, confirmed_ip=False, validate_locked=None):
    # Prepare the migration BEFORE locking any contract, payment or charge.
    # If migration fails, no financial data is deleted.
    with db() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(2707370)")
        if has_charge_table(conn):
            migrate_archive(conn)
    with db() as conn:
        if not conn.execute("SELECT id FROM loans WHERE id=%s FOR UPDATE",(loan,)).fetchone():
            raise IntegrationError("CONTRATO NÃO ENCONTRADO. ATUALIZE A CONSULTA.")
        if conn.execute("SELECT new_loan FROM renegotiations WHERE source_loan=%s OR new_loan=%s LIMIT 1",(loan,loan)).fetchone():
            raise IntegrationError("CONTRATO VINCULADO A RENEGOCIAÇÃO. EXCLUSÃO BLOQUEADA.")
        sig=conn.execute("SELECT state FROM signature_requests WHERE loan=%s FOR UPDATE",(loan,)).fetchone()
        if sig and sig["state"]=="ENVIANDO":
            raise IntegrationError("AGUARDE A CONCLUSÃO DO ENVIO AO AUTENTIQUE ANTES DE EXCLUIR.")
        # Same order as emission and payment worker: installments then charges.
        conn.execute("SELECT id FROM installments WHERE loan=%s ORDER BY id FOR UPDATE",(loan,)).fetchall()
        # WEB supplies its final no-payment check and Inter archive in this same
        # transaction; any later failure rolls everything back.
        if validate_locked is not None:
            validate_locked(conn)
        archived=0
        if has_contract_charges(conn,loan):
            if not confirmed_ip:
                raise IntegrationError("HÁ COBRANÇAS ANTERIORES. CONFIRME O AVISO DE EXCLUSÃO E REPITA.")
            # Keep all bank orders and events, including unknown/late payments.
            # The old payment ID and reversal flag are informational snapshots,
            # not references to financial records that will be removed.
            archived=conn.execute("""UPDATE ontera_ip_charges ch SET
                deleted_at=now(),deleted_loan=i.loan,deleted_installment=i.id,
                deleted_number=i.number,deleted_client_id=l.client,
                deleted_payment_id=ch.payment_id,
                deleted_payment_reversed=(SELECT p.reversed FROM payments p WHERE p.id=ch.payment_id),
                deleted_state=ch.state,
                installment=NULL,payment_id=NULL,updated_at=now()
                FROM installments i JOIN loans l ON l.id=i.loan
                WHERE ch.installment=i.id AND i.loan=%s""",(loan,)).rowcount
        conn.execute("DELETE FROM signature_requests WHERE loan=%s",(loan,))
        conn.execute("DELETE FROM payments WHERE installment IN (SELECT id FROM installments WHERE loan=%s)",(loan,))
        conn.execute("DELETE FROM installments WHERE loan=%s",(loan,))
        conn.execute("DELETE FROM loans WHERE id=%s",(loan,))
        return archived

def verify_receiver(db, settings):
    if not settings.can_issue:
        return False
    # Only the configured service receives a shared credential. Redirects are disabled.
    try:
        with db() as conn:
            marker=conn.execute("SELECT marker FROM ontera_ip_installation WHERE singleton").fetchone()["marker"]
        r=http_json(settings.base+"/ready",headers={"Authorization":"Bearer "+settings.secret},timeout=75)
        return r.get("ready") is True and r.get("handle")==settings.handle and r.get("creditor_tax")==settings.tax and r.get("marker")==marker
    except IntegrationError:
        return False

def locked_balance(conn, installment):
    if installment is None:
        return None
    i=conn.execute("SELECT id FROM installments WHERE id=%s FOR UPDATE",(installment,)).fetchone()
    return conn.execute(BALANCE_SQL,(installment,installment)).fetchone() if i else None

def payload_for_charge(charge, settings, loan, number):
    # Public Checkout always leaves credit_card enabled. The text is a clear
    # instruction, NOT a technical prohibition; we never disguise a loan.
    return {"handle":settings.handle,"order_nsu":charge["order_nsu"],
        "items":[{"quantity":1,"price":charge["amount_cents"],
            "description":f"PARCELA {number} DO CONTRATO {loan} - PAGAMENTO EXCLUSIVAMENTE VIA PIX"}],
        "webhook_url":settings.webhook_url,
        "options":{"single_payment":True,"valid_until":charge["expires_at"].isoformat(),
            "require_delivery_address":False,"payment_methods_enabled":["credit_card","pix"]}}

def create_charge(db, settings, installment, expected_cents):
    if not settings.can_issue:
        raise IntegrationError("EMISSÃO DESATIVADA OU CONFIGURAÇÃO INCOMPLETA.")
    if not verify_receiver(db,settings):
        raise IntegrationError("RECEPTOR WEBHOOK NÃO ESTÁ PRONTO. CONFIRA O RENDER E OS SECRETS.")
    with db() as conn:
        r=locked_balance(conn,installment)
        if not r or r["blocked"] or digits(r["creditor_tax"])!=settings.tax:
            raise IntegrationError("PARCELA INDISPONÍVEL OU CREDOR NÃO AUTORIZADO PARA ESTA CONTA.")
        value=cents(r["balance"])
        if value<100 or value!=expected_cents:
            raise IntegrationError("SALDO ALTERADO OU ABAIXO DE R$ 1,00. ATUALIZE A CONSULTA.")
        existing=conn.execute("SELECT order_nsu FROM ontera_ip_charges WHERE installment=%s AND state<>'ENCERRADA'",(installment,)).fetchone()
        if existing:
            raise IntegrationError("JÁ EXISTE UMA COBRANÇA. CONSULTE O HISTÓRICO E O PAINEL ANTES DE REEMITIR.")
        order="ONTERA-"+secrets.token_hex(16)
        charge=conn.execute("""INSERT INTO ontera_ip_charges(order_nsu,installment,creditor_tax,handle,amount_cents,state,expires_at)
          VALUES(%s,%s,%s,%s,%s,'EMISSAO',%s) RETURNING *""",
          (order,installment,settings.tax,settings.handle,value,now()+timedelta(hours=24))).fetchone()
    try:
        out=http_json(API+"/links",payload=payload_for_charge(charge,settings,r["loan"],r["number"]),headers={"X-Api-Key":settings.key})
        url=extract_checkout_link(out)
    except IntegrationError as exc:
        detail=str(exc)
        with db() as conn:
            conn.execute("""UPDATE ontera_ip_charges SET state='REVISAR',message=%s,updated_at=now()
              WHERE order_nsu=%s AND state='EMISSAO'""",("EMISSÃO INCERTA. "+detail+" CONFERIR O PAINEL; NÃO REEMITIR.",order))
        raise IntegrationError("EMISSÃO NÃO CONFIRMADA. "+detail+" A RESERVA FOI MANTIDA PARA EVITAR DUPLICIDADE.") from None
    with db() as conn:
        row=conn.execute("""UPDATE ontera_ip_charges SET url=%s,
           state=CASE WHEN state='EMISSAO' AND installment IS NOT NULL THEN 'ABERTA' ELSE state END,
           updated_at=now() WHERE order_nsu=%s RETURNING installment""",(url,order)).fetchone()
    if not row or row["installment"] is None:
        raise IntegrationError("O CONTRATO FOI EXCLUÍDO DURANTE A EMISSÃO. CONFIRA A COBRANÇA NO PAINEL; NÃO ENVIE O LINK.")
    return order

def parse_event(body):
    if not isinstance(body,dict):
        raise IntegrationError("AVISO INVÁLIDO.")
    order=body.get("order_nsu")
    tx=body.get("transaction_nsu")
    slug=body.get("invoice_slug") or body.get("slug")
    if not isinstance(order,str) or not re.fullmatch(r'ONTERA-[a-f0-9]{32}',order):
        raise IntegrationError("REFERÊNCIA INVÁLIDA.")
    if not all(isinstance(x,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,180}',x) for x in (tx,slug)):
        raise IntegrationError("IDENTIFICADORES INVÁLIDOS.")
    return order,tx,slug

def enqueue_event(db, body, *, retry=False):
    order,tx,slug=parse_event(body)
    with db() as conn:
        # Serialize with closure and payment application; unknown orders get no row.
        r=conn.execute("SELECT order_nsu FROM ontera_ip_charges WHERE order_nsu=%s FOR UPDATE",(order,)).fetchone()
        if not r:
            return False
        conn.execute("""INSERT INTO ontera_ip_events(order_nsu,transaction_nsu,slug)
            VALUES(%s,%s,%s) ON CONFLICT DO NOTHING""",(order,tx,slug))
        if retry:
            conn.execute("""UPDATE ontera_ip_events SET state='PENDENTE',next_attempt=now(),attempts=0
                WHERE order_nsu=%s AND transaction_nsu=%s AND slug=%s AND state<>'APLICADO'""",(order,tx,slug))
    return True

def verified_result(response, expected):
    """Independently confirmed by /payment_check; do not trust event fields."""
    if response.get("success") is not True or response.get("paid") is not True:
        return "AGUARDAR","PAGAMENTO AINDA NÃO CONFIRMADO PELA API."
    if response.get("capture_method")!="pix":
        return "REVISAR","PAGAMENTO NÃO PIX. NÃO HOUVE BAIXA AUTOMÁTICA. CONFIRA A INFINITEPAY."
    if type(response.get("amount")) is not int or type(response.get("paid_amount")) is not int or response["amount"]!=expected or response["paid_amount"]!=expected:
        return "REVISAR","VALORES DIVERGENTES. NÃO HOUVE BAIXA AUTOMÁTICA."
    return "APLICAR","PIX CONFIRMADO PELA API."

def process_one(db, settings):
    # Durable queue. Claim and commit prior to network I/O. Crashed workers
    # become eligible again after 2 minutes; final row locks prevent duplicates.
    if not settings.ready:
        return False
    with db() as conn:
        event=conn.execute("""SELECT e.*,c.handle,c.creditor_tax,c.amount_cents,c.installment
            FROM ontera_ip_events e JOIN ontera_ip_charges c USING(order_nsu)
            WHERE e.state='PENDENTE' AND e.next_attempt<=now()
            ORDER BY e.next_attempt,e.received_at LIMIT 1 FOR UPDATE OF e SKIP LOCKED""").fetchone()
        if not event:
            return False
        ids=(event["order_nsu"],event["transaction_nsu"],event["slug"])
        conn.execute("""UPDATE ontera_ip_events SET attempts=attempts+1,next_attempt=now()+interval '2 minutes'
           WHERE order_nsu=%s AND transaction_nsu=%s AND slug=%s""",ids)
    bank={}
    if event["handle"]!=settings.handle or event["creditor_tax"]!=settings.tax:
        decision,message="REVISAR","CONTA CONFIGURADA NÃO CORRESPONDE À COBRANÇA."
    else:
        try:
            bank=http_json(API+"/payment_check",payload={"handle":event["handle"],"order_nsu":ids[0],"transaction_nsu":ids[1],"slug":ids[2]},headers={"X-Api-Key":settings.key})
            decision,message=verified_result(bank,event["amount_cents"])
        except IntegrationError:
            decision,message="AGUARDAR","FALHA TEMPORÁRIA DE CONSULTA À API."
    with db() as conn:
        # Match old ONTERA lock ordering: installment first, then charge, event.
        r=locked_balance(conn,event["installment"])
        charge=conn.execute("SELECT * FROM ontera_ip_charges WHERE order_nsu=%s FOR UPDATE",(ids[0],)).fetchone()
        e=conn.execute("SELECT * FROM ontera_ip_events WHERE order_nsu=%s AND transaction_nsu=%s AND slug=%s FOR UPDATE",ids).fetchone()
        if not charge or not e or e["state"]!="PENDENTE":
            return True
        if decision=="AGUARDAR" and e["attempts"]<12:
            conn.execute("""UPDATE ontera_ip_events SET checked_at=now(),message=%s,next_attempt=now()+interval '5 minutes'
               WHERE order_nsu=%s AND transaction_nsu=%s AND slug=%s""",(message,*ids))
            return True
        if decision=="AGUARDAR":
            decision="REVISAR"; message="PAGAMENTO NÃO CONFIRMADO APÓS TENTATIVAS. CONFIRA O PAINEL."
        archived=charge["installment"] is None
        if archived:
            # Keep original charge state and history. The independently checked
            # bank result stays in the event journal, never in local payments.
            if decision=="APLICAR":
                message="PIX CONFIRMADO PARA CONTRATO EXCLUÍDO. NÃO HOUVE BAIXA; CONCILIE OU DEVOLVA PELO PAINEL."
            else:
                message="CONTRATO EXCLUÍDO. "+message
            decision="REVISAR"
        if decision=="APLICAR":
            if charge["payment_id"] and charge["transaction_nsu"]==ids[1]:
                # Duplicate notification, even after a manual reversal. Never recreate.
                decision="JA_APLICADO"; message="PAGAMENTO JÁ REGISTRADO."
            elif charge["payment_id"] or charge["state"] not in ("ABERTA","EMISSAO"):
                decision="REVISAR"; message="COBRANÇA ENCERRADA, INCERTA OU JÁ UTILIZADA. CONFERÊNCIA MANUAL."
            elif not r or r["blocked"] or digits(r["creditor_tax"])!=charge["creditor_tax"] or cents(r["balance"])!=charge["amount_cents"]:
                decision="REVISAR"; message="SALDO, CREDOR OU RENEGOCIAÇÃO ALTERADOS. NÃO HOUVE BAIXA."
            elif conn.execute("SELECT order_nsu FROM ontera_ip_charges WHERE transaction_nsu=%s",(ids[1],)).fetchone():
                decision="REVISAR"; message="TRANSAÇÃO JÁ VINCULADA A OUTRA COBRANÇA."
            else:
                # Lock transaction ID even across different installments. Unique
                # constraint is the final guarantee and rolls back the payment.
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 7370))",(ids[1],))
                if conn.execute("SELECT order_nsu FROM ontera_ip_charges WHERE transaction_nsu=%s",(ids[1],)).fetchone():
                    decision="REVISAR"; message="TRANSAÇÃO JÁ VINCULADA A OUTRA COBRANÇA."
                else:
                    payment=conn.execute("""INSERT INTO payments(installment,paid,amount,charges,discount,memo)
                        VALUES(%s,%s,%s,0,0,%s) RETURNING id""",
                        (r["id"],today_br(),Decimal(charge["amount_cents"])/100,"PIX INFINITEPAY | "+ids[0]+" | "+ids[1])).fetchone()
                    conn.execute("""UPDATE ontera_ip_charges SET state='PAGA',payment_id=%s,transaction_nsu=%s,
                        message='PIX CONFIRMADO E BAIXADO',updated_at=now() WHERE order_nsu=%s""",(payment["id"],ids[1],ids[0]))
        if decision=="REVISAR" and not archived:
            conn.execute("""UPDATE ontera_ip_charges SET state=CASE WHEN payment_id IS NULL AND state<>'ENCERRADA' THEN 'REVISAR' ELSE state END,
              message=%s,updated_at=now() WHERE order_nsu=%s""",(message,ids[0]))
        method=bank.get("capture_method")
        method=method[:40] if isinstance(method,str) else None
        amt=bank.get("paid_amount")
        amt=amt if type(amt) is int and 0<=amt<10**18 else None
        conn.execute("""UPDATE ontera_ip_events SET state=%s,message=%s,checked_at=now(),capture_method=%s,bank_amount=%s
           WHERE order_nsu=%s AND transaction_nsu=%s AND slug=%s""",
           ("APLICADO" if decision in ("APLICAR","JA_APLICADO") else "REVISAR",message,method,amt,*ids))
    return True

def recover_existing_link(db, settings, order, url, confirmed_reference):
    """Manual attachment of an already issued link confirmed by InfinitePay.
    Does not issue a new charge and does not confirm payment.
    """
    if confirmed_reference.strip()!=order:
        raise IntegrationError("A REFERÊNCIA INFORMADA NÃO CORRESPONDE À COBRANÇA.")
    if not settings.can_issue or not checkout_url(url):
        raise IntegrationError("LINK DE CHECKOUT INVÁLIDO OU INTEGRAÇÃO DESATIVADA.")
    if not verify_receiver(db,settings):
        raise IntegrationError("RECEPTOR WEBHOOK NÃO CONFIRMADO.")
    # Same ordering as worker and create: installment, then charge, then events.
    with db() as conn:
        selected=conn.execute("SELECT installment FROM ontera_ip_charges WHERE order_nsu=%s",(order,)).fetchone()
        if not selected:
            raise IntegrationError("COBRANÇA NÃO ENCONTRADA.")
        r=locked_balance(conn,selected["installment"])
        row=conn.execute("SELECT * FROM ontera_ip_charges WHERE order_nsu=%s FOR UPDATE",(order,)).fetchone()
        if not row or row["installment"] is None or row["state"]!="REVISAR" or row["url"] or row["payment_id"] or row["expires_at"]<=now():
            raise IntegrationError("APENAS EMISSÃO INCERTA, SEM LINK, NÃO EXPIRADA E SEM BAIXA PODE SER RECUPERADA.")
        if not r or r["blocked"] or cents(r["balance"])!=row["amount_cents"] or row["handle"]!=settings.handle or row["creditor_tax"]!=settings.tax or digits(r["creditor_tax"])!=settings.tax:
            raise IntegrationError("SALDO, CREDOR OU RENEGOCIAÇÃO ALTERADOS. RECUPERAÇÃO BLOQUEADA.")
        if conn.execute("SELECT 1 FROM ontera_ip_events WHERE order_nsu=%s LIMIT 1",(order,)).fetchone():
            raise IntegrationError("HÁ AVISO DE PAGAMENTO. CONFERÊNCIA MANUAL NECESSÁRIA.")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,7371))",(url,))
        if conn.execute("SELECT 1 FROM ontera_ip_charges WHERE url=%s AND order_nsu<>%s LIMIT 1",(url,order)).fetchone():
            raise IntegrationError("LINK JÁ VINCULADO A OUTRA COBRANÇA.")
        # Do not try to derive a link or independently infer bank ownership.
        # The operator's confirmation of the existing exact reference is required.
        conn.execute("""UPDATE ontera_ip_charges SET url=%s,state='ABERTA',
            message='LINK EXISTENTE RECUPERADO APÓS CONFIRMAÇÃO DA REFERÊNCIA NO SUPORTE INFINITEPAY',
            updated_at=now() WHERE order_nsu=%s""",(url,order))

def close_unpaid_charge(db, order):
    # No remote cancellation endpoint. Require expiry plus operator confirmation
    # outside this function. Preserve all history and disallow late auto-posting.
    with db() as conn:
        row=conn.execute("SELECT * FROM ontera_ip_charges WHERE order_nsu=%s FOR UPDATE",(order,)).fetchone()
        if not row or row["installment"] is None or row["payment_id"] or row["state"]=="ENCERRADA" or row["expires_at"]>now():
            raise IntegrationError("SÓ COBRANÇAS EXPIRADAS E SEM BAIXA PODEM SER ENCERRADAS.")
        if conn.execute("SELECT 1 FROM ontera_ip_events WHERE order_nsu=%s LIMIT 1",(order,)).fetchone():
            raise IntegrationError("HÁ AVISO DE PAGAMENTO. CONFERIR MANUALMENTE; ENCERRAMENTO BLOQUEADO.")
        conn.execute("""UPDATE ontera_ip_charges SET state='ENCERRADA',message='OPERADOR CONFIRMOU NO PAINEL QUE NÃO HOUVE PAGAMENTO',
           updated_at=now() WHERE order_nsu=%s""",(order,))
