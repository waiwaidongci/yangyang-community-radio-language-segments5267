"""Small JSON HTTP API, intended for private deployment or local operation."""
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from urllib.parse import parse_qs, unquote, urlsplit

from .codec import MAX_BODY, decode, encode
from .errors import ServiceError

LOGGER = logging.getLogger(__name__)


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, app):
        self.app = app
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, message, *args):
        LOGGER.info(message, *args)

    def log_request(self, code="-", size="-"):
        # Do not log query strings or bodies that may contain search terms.
        LOGGER.info("%s %s %s", self.command, urlsplit(self.path).path, code)

    def write_json(self, code, value):
        raw = encode(value).encode("utf-8")
        self.send_response(code, HTTPStatus(code).phrase)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def handle_route(self, route):
        try:
            status, result = route()
        except ServiceError as exc:
            status, result = exc.status, exc.response()
        except TimeoutError:
            status, result = 408, ServiceError(408, "timeout", "Timed out reading request").response()
        except Exception:
            LOGGER.exception("Unhandled request")
            status = 500
            result = ServiceError(500, "internal_error", "Unexpected service failure").response()
        try:
            self.write_json(status, result)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self.handle_route(self.get_route)

    def do_POST(self):
        self.handle_route(self.post_route)

    def get_route(self):
        app = self.server.app
        target = urlsplit(self.path)
        if target.path == "/health":
            if not app.storage.ready():
                raise ServiceError(503, "not_ready", "Database did not respond")
            return 200, {"status": "ok", "journal": "wal"}
        if target.path == "/v1/actions":
            return 200, {"actions": sorted(app.actions)}
        if target.path == "/v1/audit":
            try:
                values = parse_qs(target.query, max_num_fields=4, keep_blank_values=True)
                if set(values) - {"limit"} or len(values.get("limit", [])) > 1:
                    raise ValueError("unexpected query")
                limit = int(values.get("limit", ["25"])[0])
                if not 1 <= limit <= 100:
                    raise ValueError("out of range")
            except ValueError as exc:
                raise ServiceError(400, "invalid_limit", "Use one limit between 1 and 100") from exc
            return 200, {"events": app.recent_actions(limit)}
        rest = self.rest_get_route(target)
        if rest is not None:
            return rest
        raise ServiceError(404, "not_found", "Unknown endpoint")

    def rest_get_route(self, target):
        """Convenience REST read routes for joint checkout bills."""
        app = self.server.app
        parts = [unquote(part) for part in target.path.split("/") if part != ""]
        if len(parts) >= 2 and parts[0] == "v1" and parts[1] == "joint-checkouts":
            if len(parts) == 2:
                values = parse_qs(target.query, max_num_fields=2, keep_blank_values=True)
                try:
                    limit = int(values.get("limit", ["50"])[0]) if values else 50
                    if not 1 <= limit <= 200:
                        raise ValueError
                except ValueError as exc:
                    raise ServiceError(400, "invalid_limit", "Use one limit between 1 and 200") from exc
                result = app.dispatch("list-joint-bills", {"limit": limit})[0]
                return 200, {"result": result, "replayed": False}
            bill_id = parts[2]
            if len(parts) == 3:
                result = app.dispatch("read-joint-bill", {"checkout_id": bill_id})[0]
                return 200, {"result": result, "replayed": False}
            if len(parts) == 4 and parts[3] == "coverage":
                result = app.dispatch("verify-broadcast-coverage",
                                      {"checkout_id": bill_id})[0]
                return 200, {"result": result, "replayed": False}
            if len(parts) == 4 and parts[3] == "entitlement":
                values = parse_qs(target.query, max_num_fields=2, keep_blank_values=True)
                station = values.get("station", values.get("station_id", [""]))[0]
                result = app.dispatch("read-broadcast-entitlement",
                                      {"checkout_id": bill_id, "station_id": station})[0]
                return 200, {"result": result, "replayed": False}
        if len(parts) == 3 and parts[0] == "v1" and parts[1] in {"bills", "joint-bills"}:
            result = app.dispatch("read-joint-bill", {"bill_id": parts[2]})[0]
            return 200, {"result": result, "replayed": False}
        return None

    def read_json_body(self):
        if self.headers.get_content_type() != "application/json":
            raise ServiceError(415, "unsupported_media_type", "Use application/json")
        if self.headers.get("Transfer-Encoding"):
            raise ServiceError(400, "invalid_framing", "Use a fixed Content-Length")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise ServiceError(400, "invalid_length", "Supply one nonnegative Content-Length")
        if len(lengths[0]) > 8 or int(lengths[0]) > MAX_BODY:
            raise ServiceError(413, "payload_too_large", "JSON input exceeds 256 KiB")
        length = int(lengths[0])
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ServiceError(400, "incomplete_body", "Body did not match Content-Length")
        identifiers = self.headers.get_all("Idempotency-Key", [])
        if len(identifiers) > 1:
            raise ServiceError(400, "invalid_request_id", "Provide one Idempotency-Key")
        return decode(raw), identifiers[0] if identifiers else None

    def dispatch_envelope(self, action, data, request_id):
        result, replayed = self.server.app.dispatch(action, data, request_id)
        return 200, {"result": result, "replayed": replayed}

    def post_route(self):
        target = urlsplit(self.path)
        parts = target.path.split("/")
        # Generic action contract: /v1/actions/{action} (query strings are rejected).
        if len(parts) == 4 and parts[1:3] == ["v1", "actions"] and parts[3] and not target.query:
            data, request_id = self.read_json_body()
            return self.dispatch_envelope(unquote(parts[3]), data, request_id)
        rest = self.rest_post_route(target)
        if rest is not None:
            return rest
        raise ServiceError(404, "not_found", "Unknown endpoint")

    def rest_post_route(self, target):
        parts = [unquote(part) for part in target.path.split("/") if part != ""]
        if len(parts) == 2 and parts == ["v1", "joint-checkouts"] and not target.query:
            data, request_id = self.read_json_body()
            return self.dispatch_envelope("joint-checkout", data, request_id)
        if (len(parts) == 4 and parts[0] == "v1" and parts[1] == "joint-checkouts"
                and parts[3] == "issue" and not target.query):
            bill_id = parts[2]
            data, request_id = self.read_json_body()
            if not isinstance(data, dict):
                raise ServiceError(400, "invalid_json", "Expected a JSON object")
            data = dict(data)
            data.setdefault("checkout_id", bill_id)
            return self.dispatch_envelope("issue-broadcast-program", data, request_id)
        return None


def serve(app, host, port):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with ApiServer((host, port), app) as server:
        LOGGER.info("Listening on %s:%s", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            LOGGER.info("Server stopped")
