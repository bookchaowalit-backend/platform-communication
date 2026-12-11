"""Explicit service lifecycle; migrations never run at API startup."""
import argparse
import os

from platform_backend_core import Database, MigrationRunner, TokenVerifier

from .app import create_app
from .migrations import MIGRATIONS


def _worker(*,until_empty):
    import logging
    import signal
    from uuid import UUID

    from psycopg import Error

    from . import _heartbeat
    from ._drain import drain, retention_days, scheduled_run
    from .adapters import configured_adapters
    from .store import OutboxStore
    from .worker import DeliveryWorker
    workspace=UUID(os.environ['COMMUNICATION_WORKSPACE_ID'])
    adapters=configured_adapters()
    if not any(a.configured for a in adapters.values()):raise ValueError('No delivery adapters')
    keep_days=retention_days(os.environ)  # a bad value fails before any message is sent
    database=Database(os.environ['DATABASE_URL'])
    store=OutboxStore(database)
    worker=DeliveryWorker(store,adapters)
    running=True
    def stop(*args):
        nonlocal running
        running=False
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    try:
        if until_empty:
            handled = scheduled_run(worker,store,workspace,keep_days=keep_days,running=lambda:running)
            uncertain, dead = store.delivery_alerts(workspace)
            if _heartbeat.send(True, handled, uncertain=uncertain, unreported_dead=len(dead)) and dead:
                try:
                    store.acknowledge_dead_alerts(workspace, dead)
                except Error:
                    logging.getLogger(__name__).warning("Could not acknowledge delivery alerts")
            return handled
        return drain(worker,workspace,until_empty=False,running=lambda:running)
    finally:database.close()


def main():
    p=argparse.ArgumentParser();p.add_argument('command',choices=['serve','migrate','worker'])
    p.add_argument('--until-empty',action='store_true',help='worker: drain due messages, then exit (for a scheduled job)')
    args=p.parse_args()
    try:
        if args.command=='migrate':
            MigrationRunner(os.environ['DATABASE_URL'],namespace='communication').apply(MIGRATIONS)
            return
        if args.command=='worker':
            from . import _heartbeat
            try:_worker(until_empty=args.until_empty)
            except BaseException:
                if args.until_empty:_heartbeat.send(False,0)  # a failed cron run alerts now
                raise
            return
        verifier=TokenVerifier(issuer=os.environ['JWT_ISSUER'],audience=os.environ['JWT_AUDIENCE'],public_key=os.environ.get('JWT_PUBLIC_KEY'),jwks_url=os.environ.get('JWT_JWKS_URL'))
        app=create_app(Database(os.environ['DATABASE_URL']),verifier)
        from . import gateway

        # SPEC-002 (platform-api-gateway): only calls that came through the edge gateway.
        gateway.install(app, gateway.GatewayCheck.from_env('platform-communication'))
        import uvicorn
        uvicorn.run(app,host='0.0.0.0',port=int(os.environ.get('PORT','8080')),access_log=False,limit_concurrency=100)
    except Exception:  # noqa: BLE001 - startup errors are reported without configuration values
        raise SystemExit('Service configuration or dependency unavailable') from None
if __name__=='__main__':main()
