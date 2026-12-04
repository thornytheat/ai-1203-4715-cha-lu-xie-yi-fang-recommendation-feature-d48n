from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

from hotel_corporate_features.pipeline import CorporateHotelRecommendationPipeline

API_ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness check with WAL and codec hash status"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "POST", "path": "/api/v1/policies/validate", "summary": "Validate travel policy windows and overlaps"},
    {"method": "POST", "path": "/api/v1/features/store", "summary": "Upsert v1/v2 hotel room features into WAL vault"},
    {"method": "POST", "path": "/api/v1/recommendations/rank", "summary": "Run full 7-module corporate hotel recommendation"},
    {"method": "GET", "path": "/api/v1/audit/records", "summary": "Query persisted booking feature audit ledger"},
    {"method": "POST", "path": "/api/v1/audit/export", "summary": "Atomically export audit snapshot JSON"},
]


class CorporateHotelHTTPServer(ThreadingHTTPServer):
    """Threaded standard-library HTTP server holding pipeline state and lock."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: CorporateHotelRecommendationPipeline,
    ) -> None:
        self.pipeline = pipeline
        self.pipeline_lock = threading.RLock()
        super().__init__(server_address, CorporateHotelRequestHandler)


class CorporateHotelRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler for corporate hotel recommendation and audit APIs."""

    server: CorporateHotelHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length <= 0:
            return {}
        raw_bytes = self.rfile.read(content_length)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request body must be a JSON object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if route == "/healthz":
                with self.server.pipeline_lock:
                    summary = self.server.pipeline.health_summary()
                self._send_json(HTTPStatus.OK, summary)
                return

            if route == "/routes":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "service": "hotel_corporate_features",
                        "routes": API_ROUTE_CATALOG,
                    },
                )
                return

            if route == "/api/v1/audit/records":
                request_id = query.get("request_id", [None])[0]
                limit = int(query.get("limit", ["50"])[0])
                with self.server.pipeline_lock:
                    entries = self.server.pipeline.audit_service.list_audit_entries(
                        request_id=request_id,
                        limit=limit,
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "count": len(entries),
                        "records": [entry.to_dict() for entry in entries],
                    },
                )
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "not_found", "path": route},
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": str(exc)})
        except Exception as exc:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "internal_error", "detail": str(exc)},
            )

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        try:
            body = self._read_json_body()
            if route == "/api/v1/policies/validate":
                with self.server.pipeline_lock:
                    result = self.server.pipeline.validate_policy_payload(body)
                self._send_json(HTTPStatus.OK, result)
                return

            if route == "/api/v1/features/store":
                raw_records = body.get("records")
                if not isinstance(raw_records, list):
                    raise ValueError("Payload must provide a 'records' list")
                with self.server.pipeline_lock:
                    stored = self.server.pipeline.store_hotel_features(raw_records)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "stored_count": len(stored),
                        "records": [item.to_dict() for item in stored],
                    },
                )
                return

            if route == "/api/v1/recommendations/rank":
                enable_ips = bool(body.get("enable_ips_debias", True))
                with self.server.pipeline_lock:
                    response = self.server.pipeline.run_recommendation(
                        body,
                        enable_ips_debias=enable_ips,
                    )
                self._send_json(HTTPStatus.OK, response.to_dict())
                return

            if route == "/api/v1/audit/export":
                default_out = self.server.pipeline.runtime_config.data_dir / "audit_snapshot.json"
                output_path = Path(body.get("output_path") or default_out)
                request_id = body.get("request_id")
                limit = int(body.get("limit", 500))
                with self.server.pipeline_lock:
                    exported = self.server.pipeline.export_audit_snapshot(
                        output_path=output_path,
                        request_id=request_id,
                        limit=limit,
                    )
                self._send_json(HTTPStatus.OK, exported.to_dict())
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": "not_found", "path": route},
            )
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": str(exc)})
        except Exception as exc:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "internal_error", "detail": str(exc)},
            )


def create_http_server(
    pipeline: CorporateHotelRecommendationPipeline,
    *,
    host: str | None = None,
    port: int | None = None,
) -> CorporateHotelHTTPServer:
    bind_host = host if host is not None else pipeline.runtime_config.host
    bind_port = port if port is not None else pipeline.runtime_config.port
    return CorporateHotelHTTPServer((bind_host, bind_port), pipeline)
