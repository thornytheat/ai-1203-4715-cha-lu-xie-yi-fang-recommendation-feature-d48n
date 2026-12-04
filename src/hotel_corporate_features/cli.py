from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from hotel_corporate_features.config_loader import load_runtime_config
from hotel_corporate_features.http_server import create_http_server
from hotel_corporate_features.pipeline import CorporateHotelRecommendationPipeline
from hotel_corporate_features.team_room_rebalance import TeamRoomPlan


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hotel-corporate-features",
        description="Corporate travel hotel feature compatibility, fallback, calibration, and ranking CLI.",
    )
    parser.add_argument("--config-dir", default=None, help="Directory containing policy_rules.json and codec registry")
    parser.add_argument("--data-dir", default=None, help="Directory for SQLite WAL databases and snapshots")

    subparsers = parser.add_subparsers(dest="command", required=True)

    rec_parser = subparsers.add_parser("recommend", help="Run end-to-end hotel recommendation from a JSON request file")
    rec_parser.add_argument("--input", required=True, help="Path to booking request JSON file")
    rec_parser.add_argument("--history", default=None, help="Optional JSONL path with historical stay observations")
    rec_parser.add_argument("--export-audit", default=None, help="Optional output path for atomic audit JSON snapshot")
    rec_parser.add_argument("--disable-ips", action="store_true", help="Disable IPS exposure position debiasing")
    rec_parser.add_argument("--output", default=None, help="Optional file path to save recommendation JSON")

    policy_parser = subparsers.add_parser("validate-policy", help="Validate policy windows and detect overlaps")
    policy_parser.add_argument("--input", required=True, help="Path to policy request JSON file")

    audit_parser = subparsers.add_parser("audit-export", help="Atomically export persisted audit ledger to JSON")
    audit_parser.add_argument("--output", required=True, help="Destination snapshot JSON path")
    audit_parser.add_argument("--request-id", default=None, help="Optional filter by request_id")
    audit_parser.add_argument("--limit", type=int, default=500, help="Maximum audit entries to export")

    serve_parser = subparsers.add_parser("serve", help="Start standard-library ThreadingHTTPServer API")
    serve_parser.add_argument("--host", default=None, help="Bind host address")
    serve_parser.add_argument("--port", type=int, default=None, help="Bind TCP port")
    serve_parser.add_argument("--history", default=None, help="Optional JSONL historical events to preload")

    team_inventory_parser = subparsers.add_parser(
        "team-inventory-sync", help="Upsert team room inventory snapshots (version guarded)"
    )
    team_inventory_parser.add_argument("--input", required=True, help="JSON file with an 'inventory' list")

    team_withdrawal_parser = subparsers.add_parser(
        "team-withdrawal", help="Record an effective supplier room withdrawal event"
    )
    team_withdrawal_parser.add_argument("--input", required=True, help="JSON file describing the withdrawal")

    team_plan_parser = subparsers.add_parser(
        "team-plan", help="Build a bookable per-cap team room plan (kept/swapped/refilled)"
    )
    team_plan_parser.add_argument("--input", required=True, help="Team rebalance request JSON file")
    team_plan_parser.add_argument("--output", default=None, help="Optional path to save the plan JSON")

    team_confirm_parser = subparsers.add_parser(
        "team-confirm", help="Atomically confirm a team room plan with idempotency key"
    )
    team_confirm_parser.add_argument("--plan", required=True, help="Plan JSON file returned by team-plan")
    team_confirm_parser.add_argument("--idempotency-key", required=True, help="Client-generated idempotency key")

    subparsers.add_parser("health", help="Print runtime health, WAL journal modes, and active codec hash")
    return parser


def _load_json_file(path: str | Path) -> dict[str, object]:
    resolved = Path(path)
    if not resolved.is_file():
        raise FileNotFoundError(f"Input file not found: {resolved}")
    with resolved.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Input JSON must be an object: {resolved}")
    return data


def _emit_json(payload: dict[str, object], output_path: str | None = None) -> None:
    formatted = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if output_path:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(formatted + "\n", encoding="utf-8")
    print(formatted)


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    runtime_cfg = load_runtime_config(
        config_dir=args.config_dir,
        data_dir=args.data_dir,
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
    )
    pipeline = CorporateHotelRecommendationPipeline(runtime_cfg)

    if args.command == "health":
        _emit_json(pipeline.health_summary())
        return 0

    if args.command == "validate-policy":
        payload = _load_json_file(args.input)
        result = pipeline.validate_policy_payload(payload)
        _emit_json(result)
        return 0

    if args.command == "audit-export":
        exported = pipeline.export_audit_snapshot(
            output_path=args.output,
            request_id=args.request_id,
            limit=args.limit,
        )
        _emit_json(exported.to_dict())
        return 0

    if args.command == "recommend":
        if args.history:
            pipeline.ingest_jsonl_historical_events(args.history)
        payload = _load_json_file(args.input)
        response = pipeline.run_recommendation(
            payload,
            enable_ips_debias=not args.disable_ips,
        )
        result_dict = response.to_dict()
        if args.export_audit:
            exported = pipeline.export_audit_snapshot(
                output_path=args.export_audit,
                request_id=response.policy_resolution.context.request_id,
            )
            result_dict["audit_snapshot_export"] = exported.to_dict()
        _emit_json(result_dict, output_path=args.output)
        return 0

    if args.command == "team-inventory-sync":
        payload = _load_json_file(args.input)
        inventory = payload.get("inventory") or payload.get("records")
        if not isinstance(inventory, list):
            raise ValueError("Input JSON must contain an 'inventory' list")
        pipeline.sync_team_room_inventory(inventory)
        _emit_json({"synced_count": len(inventory)})
        return 0

    if args.command == "team-withdrawal":
        payload = _load_json_file(args.input)
        withdrawal = pipeline.record_supplier_withdrawal(payload)
        _emit_json(withdrawal)
        return 0

    if args.command == "team-plan":
        payload = _load_json_file(args.input)
        plan = pipeline.plan_team_rooms(payload)
        _emit_json(plan.to_dict(), output_path=args.output)
        return 0

    if args.command == "team-confirm":
        plan_payload = _load_json_file(args.plan)
        plan = TeamRoomPlan.from_dict(plan_payload)
        confirmation = pipeline.confirm_team_room_plan(plan, args.idempotency_key)
        _emit_json(confirmation.to_dict())
        return 0

    if args.command == "serve":
        if args.history:
            pipeline.ingest_jsonl_historical_events(args.history)
        server = create_http_server(
            pipeline,
            host=args.host,
            port=args.port,
        )
        bound_host, bound_port = server.server_address[:2]
        sys.stderr.write(
            f"hotel_corporate_features listening on http://{bound_host}:{bound_port}\n"
        )
        sys.stderr.flush()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    parser.error(f"Unsupported command: {args.command}")
    return 2


def main() -> None:
    raise SystemExit(run_cli())
