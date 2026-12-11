"""Opt-in Goal Review runner for an isolated v1.1 database."""

import argparse
import json
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from runtime.__main__ import tick
from runtime.ai_research import AIResearchCapability, ResearchConnection
from runtime.conversation import WeComAPI, WeComConfig
from runtime.conversation.model_settings import load_model_settings
from runtime.conversation.wecom_api import _NoRedirect
from runtime.conversation.wecom_dev import (_research_transport, model_client,
                                            local_wecom_startup_config)
from runtime.database.connection import connect, require_schema
from runtime.database.repositories import Repository
from runtime.harness import Harness, HarnessGateway, HarnessStore, LLMPlanner
from runtime.notifications.channels.wecom import wecom_channel_registry
from runtime.release.instance import single_instance


def run_once(db_path: Path, research_grant_id: str, *, now: datetime | None = None,
             planner=None, transport=None, outbound=None,
             models_path: Path | None = None,
             wecom_config: WeComConfig | None = None) -> dict:
    if not research_grant_id:
        raise ValueError("explicit AI Research Grant required")
    if not db_path.is_file():
        raise ValueError("existing isolated v1.1 database required")
    config = wecom_config if wecom_config is not None else WeComConfig.from_environment()
    if len(config.sender_users) != 1:
        raise ValueError("Goal Review requires exactly one bound WeCom member")
    user_ref = next(iter(config.sender_users.values()))
    with closing(connect(db_path)) as db:
        require_schema(db)
        if (db.execute("SELECT 1 FROM schedules WHERE workflow_id!='goal-review' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM workflow_runs WHERE workflow_id!='goal-review' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM event_inbox e LEFT JOIN schedules s "
                              "ON s.schedule_id=e.schedule_id "
                              "WHERE s.workflow_id IS NOT 'goal-review' LIMIT 1").fetchone()):
            raise ValueError("Goal Review runner requires an isolated v1.1 database")
        if db.execute(
                "SELECT 1 FROM schedules s JOIN automation_grants g "
                "ON g.grant_id=s.automation_grant_id "
                "WHERE s.workflow_id='goal-review' AND g.user_ref!=? LIMIT 1",
                (user_ref,)).fetchone():
            raise ValueError("Goal Review schedule belongs to another user")
        repository = Repository(db)
        connection = ResearchConnection(user_ref, research_grant_id, "Asia/Shanghai")
        response_model = None
        if planner is None:
            settings = load_model_settings(models_path)
            response_model = model_client(settings.get("RESPONSE_MODEL"), settings=settings)
            planner = LLMPlanner(model_client(settings.get("PLANNER_MODEL"), settings=settings),
                                 response_model=response_model)
        research = AIResearchCapability(
            repository, connection,
            transport=transport if transport is not None else _research_transport(
                db, user_ref, research_grant_id), synthesizer=response_model)
        if not research.grants.active():
            raise ValueError("active AI Research Grant for bound user required")
        if outbound is None:
            outbound_open = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), _NoRedirect()).open
            outbound = WeComAPI(config, open_request=outbound_open)
        agent = HarnessGateway(Harness(planner, ai_research=research, store=HarnessStore(db)))
        return tick(repository, now or datetime.now(timezone.utc), agent=agent,
                    channels=wecom_channel_registry(config, outbound))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one authorized Goal Review cycle")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--research-grant-id", required=True)
    parser.add_argument("--models-env", type=Path,
                        help="explicit model settings file; defaults to LocalAppData")
    parser.add_argument("--wecom-startup-config", action="store_true",
                        help="read current Windows user DPAPI startup config, instead of WeCom environment")
    parser.add_argument("--serve", action="store_true", help="run in the foreground until Ctrl+C")
    parser.add_argument("--interval", type=float, help="seconds between foreground checks (default 30)")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error("existing isolated v1.1 database required")
    if args.interval is not None and (not args.serve or not 0 < args.interval <= 3600):
        parser.error("--interval requires --serve and must be between 0 and 3600 seconds")
    with single_instance(args.db.parent / ".release" / "goal-review.lock"):
        config = local_wecom_startup_config() if args.wecom_startup_config else None
        if not args.serve:
            print(json.dumps(run_once(args.db, args.research_grant_id, models_path=args.models_env,
                                      wecom_config=config), ensure_ascii=False))
            return
        first = True
        while True:
            result = run_once(args.db, args.research_grant_id, models_path=args.models_env,
                              wecom_config=config)
            if first or result["created_events"] or result["processed"]:
                print(json.dumps(result, ensure_ascii=False), flush=True)
            first = False
            try:
                time.sleep(args.interval if args.interval is not None else 30)
            except KeyboardInterrupt:
                return


if __name__ == "__main__":
    main()