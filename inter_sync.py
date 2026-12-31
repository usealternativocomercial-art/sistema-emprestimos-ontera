"""Execute de forma programada (Render Cron Job). Não emite ou cancela cobranças."""
import os
import sys
import ontera_inter as inter

def main():
    if not inter.enabled(os.getenv('INTER_SYNC_ENABLED')):
        print('Sincronização Inter desativada.')
        return 0
    import psycopg
    from psycopg.rows import dict_row
    def db():
        return psycopg.connect(os.environ['DATABASE_URL'],row_factory=dict_row,
                  sslmode='require',connect_timeout=15,prepare_threshold=None)
    try:
        s=inter.Settings(os.getenv)
        s.validate()
        inter.initialize(db)
        with inter.API(s) as api: n,p,e=inter.sync_batch(db,api,limit=50)
        print(f'Consultadas: {n}; baixas: {p}; pendências de consulta: {e}.')
        return 0 if not e else 1
    except Exception:
        # Never log tokens, certificates, DSN, remote response or customer info.
        print('Conciliação não concluída. Confira a configuração e as permissões.')
        return 1

if __name__=='__main__':
    sys.exit(main())
