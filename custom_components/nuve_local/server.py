"""Local endpoint used by a Nuve Samo thermostat."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hmac
import json
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, TypeGuard
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import web
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .auth import extract_bearer_token, is_allowed_source, is_expected_host, token_sha256
from .certificate import ReloadableCertificate, async_load_certificate
from .commissioning import (
    deployment_profile,
    pairing_window_is_open,
    thermostat_https_authority,
)
from .const import (
    CERTIFICATE_RELOAD_INTERVAL_SECONDS,
    CERTIFICATE_RELOAD_RETRY_SECONDS,
    CONF_API_HOSTNAME,
    CONF_CERTIFICATE,
    CONF_CONTRACTOR_BRAND,
    CONF_CONTRACTOR_PHONE,
    CONF_LISTEN_HOST,
    CONF_LISTEN_PORT,
    CONF_PAIRING_DEADLINE,
    CONF_PRIVATE_KEY,
    CONF_SERIAL,
    CONF_THERMOSTAT_IP,
    CONF_TOKEN_SHA256,
    CONF_TRUSTED_PROXY_IP,
    DEPLOYMENT_PROFILE_DIRECT_TLS,
    EVENT_DEVICE_ALERT,
    EVENT_THERMOSTAT_STARTUP,
    MAX_ALERT_TYPE_LENGTH,
    MAX_ALERTS_PER_PUSH,
    MAX_CONCURRENT_REQUESTS,
    MAX_REQUEST_SIZE,
    MAX_UNKNOWN_ENDPOINT_KEYS,
    REQUEST_TIMEOUT_SECONDS,
    UNKNOWN_ENDPOINT_OVERFLOW_PATH,
)
from .contractor import contractor_logo_signature
from .errors import ControlNotReadyError, PersistenceUnavailableError
from .protobuf import ProtobufDecodeError, decode_event_payload, decode_monitor_records
from .protocol import (
    NuveProtocolError,
    parse_auto_mode_upload,
    parse_current_sensors_upload,
    parse_current_stages_upload,
    parse_device_settings_upload,
    parse_settings_upload,
    parse_system_settings_upload,
    render_current_sensors_ack,
    render_device_settings_ack,
    render_revision_ack,
    render_settings_ack,
)
from .runtime import NuveRuntime
from .weather import firmware_empty_forecast_payload, firmware_forecast_payload

if TYPE_CHECKING:
    from .storage import NuveBaselineStore

_LOGGER = logging.getLogger(__name__)
_REQUEST_TOKEN_FINGERPRINT = web.RequestKey("nuve_token_fingerprint", str)
_REQUEST_PREPARED_RESPONSE = web.RequestKey("nuve_prepared_response", web.StreamResponse)
# Firmware route literals without a ``?sn=`` template; the serial travels in the
# JSON body and is validated by each handler (a query serial must still match).
_BODY_SERIAL_PATHS = frozenset(
    {"/api/sync/update", "/api/device/settings", "/api/device/system", "/api/sync/alerts"}
)
_WEATHER_UNITS = "metric"


def _alert_types(body: dict[str, Any]) -> tuple[str, ...]:
    """Return the validated alert types of one firmware alert push.

    Firmware 1.5.8 sends ``{"alerts": [{"type": "<name>"}], "sn": "<serial>"}``.
    Any bounded, printable type is accepted, including names this release does
    not know, so a newer alert can never start the uncapped 6 s retry loop;
    anything else is rejected so garbage can neither pair nor be recorded.
    """

    alerts = body.get("alerts")
    if not isinstance(alerts, list) or not 1 <= len(alerts) <= MAX_ALERTS_PER_PUSH:
        raise web.HTTPBadRequest(text="alerts must be a non-empty bounded list")
    types: list[str] = []
    for alert in alerts:
        alert_type = alert.get("type") if isinstance(alert, dict) else None
        if (
            not isinstance(alert_type, str)
            or not 1 <= len(alert_type) <= MAX_ALERT_TYPE_LENGTH
            or not alert_type.isprintable()
        ):
            raise web.HTTPBadRequest(text="each alert needs a bounded printable type")
        types.append(alert_type)
    return tuple(types)


async def _async_listener_certificate(
    hass: HomeAssistant, config: dict[str, Any]
) -> ReloadableCertificate | None:
    """Return TLS only when Home Assistant is the thermostat-facing endpoint."""

    if deployment_profile(config) != DEPLOYMENT_PROFILE_DIRECT_TLS:
        return None
    return await async_load_certificate(
        hass,
        config.get(CONF_CERTIFICATE, ""),
        config.get(CONF_PRIVATE_KEY, ""),
    )


def _devapi_success_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Wrap one callback body in the wire envelope required by DevApiExecutor."""

    return {"success": True, "status": "ok", "data": data}


def _finite_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _forecast_today_bounds(
    forecast: Any, *, zone: ZoneInfo | None, now: datetime
) -> tuple[float, float] | None:
    """Return the low/high of the forecast row dated local today, if any.

    Today is usually the first row, but between local midnight and the next
    refresh the first row is yesterday's, so every row is checked.
    """

    rows = forecast.get("list") if isinstance(forecast, dict) else None
    if not isinstance(rows, list) or zone is None:
        return None
    today = now.astimezone(zone).date()
    for row in rows:
        if not isinstance(row, dict) or not _finite_number(row_timestamp := row.get("dt")):
            continue
        try:
            row_date = datetime.fromtimestamp(row_timestamp, UTC).astimezone(zone).date()
        except OSError, OverflowError, ValueError:
            continue
        if row_date != today:
            continue
        row_temp = row.get("temp")
        low = row_temp.get("min") if isinstance(row_temp, dict) else None
        high = row_temp.get("max") if isinstance(row_temp, dict) else None
        if _finite_number(low) and _finite_number(high):
            return float(min(low, high)), float(max(low, high))
        return None
    return None


class NuveApiServer:
    """A narrowly authenticated HTTPS listener for one thermostat."""

    def __init__(
        self,
        *,
        hass: HomeAssistant,
        entry: ConfigEntry,
        runtime: NuveRuntime,
        config: dict[str, Any],
        baseline_store: NuveBaselineStore,
        contractor_logo_bytes: bytes | None = None,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._runtime = runtime
        self._config = config
        self._baseline_store = baseline_store
        self._runner: web.AppRunner | None = None
        self._certificate: ReloadableCertificate | None = None
        self._certificate_watch: asyncio.Task[None] | None = None
        self._certificate_reload_failed = False
        self._token_lock = asyncio.Lock()
        self._request_slots = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        self._logged_first_settings_upload = False
        self._counted_unknown_endpoints: set[str] = set()
        self._contractor_logo_bytes = contractor_logo_bytes
        configured_hostname = str(config[CONF_API_HOSTNAME]).lower().rstrip(".")
        self._expected_hosts = {configured_hostname}
        # Reverse-proxy mode is authoritative when a proxy is configured; a
        # direct-TLS listener never honours a stale proxy option.
        self._trusted_proxy_ip: str | None = (
            config.get(CONF_TRUSTED_PROXY_IP) or None
            if deployment_profile(config) != DEPLOYMENT_PROFILE_DIRECT_TLS
            else None
        )
        self._zone_name: str | None = None
        self._zone: ZoneInfo | None = None
        runtime.async_set_persistence_listener(self.async_save_candidate)

    @property
    def is_running(self) -> bool:
        """Return whether the dedicated listener owns an active app runner."""

        return self._runner is not None

    async def async_start(self) -> None:
        """Start the profile-specific dedicated listener."""

        certificate = await _async_listener_certificate(self._hass, self._config)

        app = self._create_app()

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(
            self._runner,
            self._config[CONF_LISTEN_HOST],
            self._config[CONF_LISTEN_PORT],
            ssl_context=certificate.context if certificate is not None else None,
        )
        try:
            await site.start()
        except Exception:
            await self._runner.cleanup()
            self._runner = None
            raise
        if certificate is not None:
            self._certificate = certificate
            self._certificate_watch = asyncio.create_task(
                self._async_watch_certificate(), name="nuve_local certificate reload"
            )
        _LOGGER.info(
            "Nuve local listener started on %s:%s",
            self._config[CONF_LISTEN_HOST],
            self._config[CONF_LISTEN_PORT],
        )

    def _create_app(self) -> web.Application:
        """Build the isolated HTTP application for this entry."""

        app = web.Application(client_max_size=MAX_REQUEST_SIZE, middlewares=[self._security])
        app.router.add_get("/", self._root)
        app.router.add_get("/api/sync/getSettings", self._get_settings)
        app.router.add_post("/api/sync/update", self._update_settings)
        app.router.add_get("/api/sync/autoMode", self._get_auto_mode)
        app.router.add_post("/api/sync/autoMode", self._update_auto_mode)
        app.router.add_post("/api/sync/alerts", self._sync_alerts)
        app.router.add_get("/api/sync/getContractorInfo", self._get_contractor_info)
        app.router.add_get("/api/contractor-logo", self._contractor_logo)
        app.router.add_get("/api/weather-current", self._weather_current)
        app.router.add_get("/api/weather-forecast", self._weather_forecast)
        app.router.add_get("/api/designTemperature", self._design_temperature)
        app.router.add_post("/api/device/settings", self._update_device_settings)
        app.router.add_post("/api/device/system", self._update_system_settings)
        app.router.add_post("/api/device/current-sensors", self._update_current_sensors)
        app.router.add_post("/api/device/current-stages", self._update_current_stages)
        app.router.add_post("/api/device/wifi-off", self._wifi_off)
        app.router.add_post("/api/device/recovery-image", self._recovery_image)
        app.router.add_post("/api/monitor/data", self._monitor_data)
        app.router.add_post("/api/monitor/event", self._monitor_event)
        app.router.add_post("/api/monitor/report", self._monitor_report)
        app.router.add_route("*", "/{tail:.*}", self._unknown)
        return app

    async def _async_watch_certificate(self) -> None:
        """Pick up a renewed direct-TLS certificate without restarting the listener."""

        while True:
            await asyncio.sleep(
                CERTIFICATE_RELOAD_RETRY_SECONDS
                if self._certificate_reload_failed
                else CERTIFICATE_RELOAD_INTERVAL_SECONDS
            )
            try:
                await self.async_reload_certificate_if_changed()
            except Exception:
                # Keep watching: a dead watcher would silently stop renewals.
                self._certificate_reload_failed = True
                _LOGGER.exception("Nuve local listener could not check its TLS certificate")

    async def async_reload_certificate_if_changed(self) -> bool:
        """Serve changed certificate files to new connections; keep the current pair on error."""

        certificate = self._certificate
        if certificate is None:
            return False
        try:
            loaded = await self._hass.async_add_executor_job(certificate.load_if_changed)
        except OSError as err:  # includes ssl.SSLError
            self._certificate_reload_failed = True
            _LOGGER.warning(
                "Nuve local listener kept its current TLS certificate because the "
                "configured certificate files could not be loaded: %s",
                err,
            )
            return False
        self._certificate_reload_failed = False
        if loaded is None:
            return False
        certificate.publish(*loaded)
        _LOGGER.info("Nuve local listener loaded a renewed TLS certificate")
        return True

    async def async_stop(self) -> None:
        """Stop the listener and release its socket."""

        if self._certificate_watch is not None:
            self._certificate_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._certificate_watch
            self._certificate_watch = None
        self._certificate = None

        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        await self._runtime.async_shutdown()

    @web.middleware
    async def _security(self, request: web.Request, handler: Any) -> web.StreamResponse:
        peername = request.transport.get_extra_info("peername") if request.transport else None
        peer_ip = peername[0] if peername else None
        if not is_allowed_source(
            peer_ip=peer_ip,
            thermostat_ip=self._config[CONF_THERMOSTAT_IP],
            trusted_proxy_ip=self._trusted_proxy_ip,
            forwarded_for=request.headers.getall("X-Forwarded-For", []),
        ):
            self._runtime.rejected_requests += 1
            raise web.HTTPForbidden(text="source not allowed")

        if not is_expected_host(request.host, self._expected_hosts):
            self._runtime.rejected_requests += 1
            raise web.HTTPBadRequest(text="unexpected host")

        self._runtime.count_endpoint(request.method, self._endpoint_count_path(request))
        if request.method == "GET" and request.path == "/":
            # The unauthenticated connectivity probe; every other method on
            # "/" falls through to the normal serial and token gates.
            return await handler(request)

        query_serial = request.query.get("sn")
        # Body-serial routes may omit ?sn= (their handlers require and check the
        # JSON-body serial instead); a serial that is present must always match.
        serial_in_body = (
            query_serial is None and request.method == "POST" and request.path in _BODY_SERIAL_PATHS
        )
        if not serial_in_body and query_serial != self._config[CONF_SERIAL]:
            self._runtime.rejected_requests += 1
            raise web.HTTPNotFound(text="unknown thermostat")

        if request.path == "/api/contractor-logo":
            expected_fingerprint = self._entry.data.get(CONF_TOKEN_SHA256)
            expected_signature = (
                contractor_logo_signature(
                    token_fingerprint=expected_fingerprint,
                    serial=self._config[CONF_SERIAL],
                )
                if expected_fingerprint is not None
                else None
            )
            presented_signature = request.query.get("sig", "")
            if expected_signature is None or not hmac.compare_digest(
                expected_signature, presented_signature
            ):
                self._runtime.rejected_requests += 1
                raise web.HTTPUnauthorized(text="invalid contractor logo signature")
            return await self._call_handler(request, handler)

        token = extract_bearer_token(request.headers.get("Authorization", ""))
        if token is None:
            self._runtime.rejected_requests += 1
            raise web.HTTPUnauthorized(text="invalid bearer token")

        presented_sha256 = token_sha256(token)
        request[_REQUEST_TOKEN_FINGERPRINT] = presented_sha256
        expected_sha256 = self._entry.data.get(CONF_TOKEN_SHA256)
        if expected_sha256 is None:
            if not pairing_window_is_open(self._config):
                self._runtime.rejected_requests += 1
                raise web.HTTPUnauthorized(text="pairing window is closed")
            async with self._token_lock:
                expected_sha256 = self._entry.data.get(CONF_TOKEN_SHA256)
                if expected_sha256 is None:
                    response = await self._call_handler(request, handler)
                    if response.status < 400:
                        data = {**self._entry.data, CONF_TOKEN_SHA256: presented_sha256}
                        data.pop(CONF_PAIRING_DEADLINE, None)
                        options = dict(self._entry.options)
                        options.pop(CONF_PAIRING_DEADLINE, None)
                        self._hass.config_entries.async_update_entry(
                            self._entry,
                            data=data,
                            options=options,
                        )
                        self._config[CONF_TOKEN_SHA256] = presented_sha256
                        self._config.pop(CONF_PAIRING_DEADLINE, None)
                        self._runtime.async_set_paired()
                        _LOGGER.info("Learned the Nuve thermostat bearer-token fingerprint")
                        self._runtime.async_note_authenticated_contact(datetime.now(UTC))
                    return response

        if not hmac.compare_digest(expected_sha256, presented_sha256):
            self._runtime.rejected_requests += 1
            raise web.HTTPUnauthorized(text="bearer token does not match")

        # The source, serial/route, and persisted token all match. Record the
        # authenticated contact before the handler so a current device poll can
        # participate in the delivery-time safety check.
        self._runtime.async_note_authenticated_contact(datetime.now(UTC))
        return await self._call_handler(request, handler)

    def _endpoint_count_path(self, request: web.Request) -> str:
        """Count routed paths as-is and bound the distinct unsupported ones."""

        if request.match_info.handler != self._unknown:
            return request.path
        key = f"{request.method} {request.path}"
        if key in self._counted_unknown_endpoints:
            return request.path
        if len(self._counted_unknown_endpoints) < MAX_UNKNOWN_ENDPOINT_KEYS:
            self._counted_unknown_endpoints.add(key)
            return request.path
        return UNKNOWN_ENDPOINT_OVERFLOW_PATH

    async def _call_handler(self, request: web.Request, handler: Any) -> web.StreamResponse:
        """Run a validated route within the listener's resource limits."""

        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                async with self._request_slots:
                    return await handler(request)
        except TimeoutError:
            prepared = request.get(_REQUEST_PREPARED_RESPONSE)
            if prepared is not None and prepared.prepared:
                # A command body was already written; its write-ahead journal
                # and the runtime's send-failure handling own the outcome.
                return prepared
            _LOGGER.warning("Nuve request %s %s timed out", request.method, request.path)
            return web.json_response(
                {"success": False, "status": "unavailable"},
                status=503,
            )

    async def _root(self, request: web.Request) -> web.Response:
        return web.json_response({"success": True, "status": "ok", "connected": True})

    async def _get_contractor_info(self, request: web.Request) -> web.Response:
        """Return the exact stock metadata/download contract when explicitly configured."""

        authority = thermostat_https_authority(self._config)
        if (
            not self._runtime.contractor_info_ready
            or self._contractor_logo_bytes is None
            or authority is None
        ):
            return web.json_response(
                {"success": False, "status": "unsupported"},
                status=404,
            )
        token_fingerprint = request[_REQUEST_TOKEN_FINGERPRINT]
        logo_query = urlencode(
            {
                "sn": self._config[CONF_SERIAL],
                "sig": contractor_logo_signature(
                    token_fingerprint=token_fingerprint,
                    serial=self._config[CONF_SERIAL],
                ),
            }
        )
        logo_url = f"https://{authority}/api/contractor-logo?{logo_query}"
        return web.json_response(
            _devapi_success_payload(
                {
                    "brand": self._config[CONF_CONTRACTOR_BRAND],
                    "phone": self._config[CONF_CONTRACTOR_PHONE],
                    "logo": logo_url,
                }
            )
        )

    async def _contractor_logo(self, request: web.Request) -> web.Response:
        """Serve the setup-validated PNG through the signed firmware flow."""

        if not self._runtime.contractor_info_ready or self._contractor_logo_bytes is None:
            raise web.HTTPNotFound(text="contractor logo is not configured")
        return web.Response(
            body=self._contractor_logo_bytes,
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    async def _get_settings(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_command(
            request, self._runtime.async_get_settings_response, label="settings"
        )

    async def _get_auto_mode(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_command(
            request, self._runtime.async_get_auto_mode_response, label="Auto"
        )

    async def _serve_command(
        self,
        request: web.Request,
        get_response: Callable[..., Awaitable[dict[str, Any]]],
        *,
        label: str,
    ) -> web.StreamResponse:
        response: web.StreamResponse | None = None

        async def send_command(body: dict[str, Any]) -> None:
            nonlocal response
            response = await self._write_json_response(request, body)

        try:
            body = await get_response(requested_at=datetime.now(UTC), response_sender=send_command)
        except PersistenceUnavailableError as err:
            if response is not None and response.prepared:
                _LOGGER.error(
                    "Nuve %s command was sent but its final delivery boundary "
                    "could not be persisted; control is latched off",
                    label,
                )
                return response
            raise web.HTTPServiceUnavailable(text="canonical persistence unavailable") from err
        if response is not None:
            return response
        return web.json_response(_devapi_success_payload(body))

    async def _update_settings(self, request: web.Request) -> web.Response:
        if not self._logged_first_settings_upload:
            _LOGGER.info(
                "Received authenticated Nuve full settings upload (%s bytes declared)",
                request.content_length,
            )
            self._logged_first_settings_upload = True
        body = await self._json_object(request)
        try:
            snapshot = parse_settings_upload(body, serial=self._runtime.serial)
        except NuveProtocolError as err:
            _LOGGER.warning("Rejected Nuve full settings upload: %s", err)
            raise web.HTTPBadRequest(text=str(err)) from err
        received_at = datetime.now(UTC)
        async with self._runtime.persistence_lock:
            revision, candidate = self._runtime.prepare_settings_snapshot(
                snapshot, received_at=received_at
            )
            await self._persist_and_commit(
                candidate,
                lambda: self._runtime.async_accept_settings_snapshot(
                    snapshot,
                    received_at=received_at,
                    prepared_revision=revision,
                ),
                family="settings",
            )
        return web.json_response(_devapi_success_payload(render_settings_ack(revision)))

    @staticmethod
    async def _write_json_response(
        request: web.Request, body: dict[str, Any]
    ) -> web.StreamResponse:
        """Write one command body before its confirmation boundary is finalized."""

        payload = json.dumps(
            _devapi_success_payload(body),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        response = web.StreamResponse(status=200)
        response.content_type = "application/json"
        response.content_length = len(payload)
        request[_REQUEST_PREPARED_RESPONSE] = response
        await response.prepare(request)
        await response.write(payload)
        await response.write_eof()
        return response

    async def _update_auto_mode(self, request: web.Request) -> web.Response:
        body = await self._json_object(request)
        try:
            snapshot = parse_auto_mode_upload(body, serial=self._runtime.serial)
        except NuveProtocolError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        received_at = datetime.now(UTC)
        async with self._runtime.persistence_lock:
            revision, candidate = self._runtime.prepare_auto_mode_snapshot(
                snapshot, received_at=received_at
            )
            await self._persist_and_commit(
                candidate,
                lambda: self._runtime.async_accept_auto_mode_snapshot(
                    snapshot,
                    received_at=received_at,
                    prepared_revision=revision,
                ),
                family="auto",
            )
        return web.json_response(_devapi_success_payload(render_revision_ack(revision)))

    async def _update_device_settings(self, request: web.Request) -> web.Response:
        return await self._update_partial_settings(
            request,
            "settings",
            lambda body: parse_device_settings_upload(body, serial=self._runtime.serial),
            render_ack=render_device_settings_ack,
        )

    async def _update_system_settings(self, request: web.Request) -> web.Response:
        # The complete system object always carries (and validates) its own sn.
        return await self._update_partial_settings(
            request,
            "system",
            lambda body: parse_system_settings_upload(body, serial=self._runtime.serial),
            render_ack=render_revision_ack,
        )

    async def _update_partial_settings(
        self,
        request: web.Request,
        section: Literal["settings", "system"],
        parse: Callable[[Any], dict[str, Any]],
        *,
        render_ack: Callable[[str], dict[str, Any]],
    ) -> web.Response:
        body = await self._json_object(request)
        try:
            snapshot = parse(body)
        except NuveProtocolError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        if "sn" not in request.query and "sn" not in snapshot:
            # Neither the query nor the body identifies this thermostat.
            self._runtime.rejected_requests += 1
            raise web.HTTPNotFound(text="unknown thermostat")
        async with self._runtime.persistence_lock:
            received_at = datetime.now(UTC)
            try:
                revision, candidate, full = self._runtime.prepare_partial_settings(
                    section, snapshot, received_at=received_at
                )
            except ControlNotReadyError as err:
                raise web.HTTPConflict(text="full settings baseline is not available") from err
            await self._persist_and_commit(
                candidate,
                lambda: self._runtime.async_accept_partial_settings(
                    full, prepared_revision=revision, received_at=received_at
                ),
                family="settings",
            )
        return web.json_response(_devapi_success_payload(render_ack(revision)))

    async def _update_current_sensors(self, request: web.Request) -> web.Response:
        body = await self._json_object(request)
        try:
            snapshot = parse_current_sensors_upload(body)
        except NuveProtocolError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        async with self._runtime.persistence_lock:
            self._runtime.async_accept_current_sensors(snapshot, received_at=datetime.now(UTC))
        return web.json_response(_devapi_success_payload(render_current_sensors_ack(snapshot)))

    async def _update_current_stages(self, request: web.Request) -> web.Response:
        body = await self._json_object(request)
        try:
            snapshot = parse_current_stages_upload(body)
        except NuveProtocolError as err:
            raise web.HTTPBadRequest(text=str(err)) from err
        async with self._runtime.persistence_lock:
            self._runtime.async_accept_current_stages(snapshot)
        return web.json_response(_devapi_success_payload(snapshot))

    @staticmethod
    async def _json_object(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError, TypeError:
            raise web.HTTPBadRequest(text="invalid JSON") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="JSON body must be an object")
        return body

    async def _wifi_off(self, request: web.Request) -> web.Response:
        # Firmware reports {"manual_off": true|false}; it does not toggle the
        # radio and its callback ignores the response. Accept only a real JSON
        # boolean (never 0/1) and acknowledge without retaining it.
        body = await self._json_object(request)
        if set(body) != {"manual_off"} or type(body["manual_off"]) is not bool:
            raise web.HTTPBadRequest(text="unexpected wifi-off request")
        return web.json_response(_devapi_success_payload({}))

    async def _recovery_image(self, request: web.Request) -> web.Response:
        """Acknowledge and discard recovery-image reports to stop 10 s retries.

        ``appStherm`` calls ``reportRecoveryInfomation`` from two native paths:
        ``RecoveryUpdater::initialize()`` during application startup, and
        ``recoveryDownloadingFinished`` after a recovery-image download completes.
        Either report is retried every 10 s without a cap until an acknowledgement
        arrives, so a lost reply also produces repeats. The body is the raw
        ``/mnt/recovery/filesInfo.json``, which can be corrupt on the device, and
        nothing in it is retained, so any authenticated body (already bounded by
        the request-size limit) is read, discarded and acknowledged. Only the
        receipt time and a count are kept, as thermostat-startup evidence.
        """

        await request.read()
        received_at = datetime.now(UTC)
        count = self._runtime.async_record_startup_report(received_at=received_at)
        self._hass.bus.async_fire(
            EVENT_THERMOSTAT_STARTUP,
            {
                "entry_id": self._entry.entry_id,
                "received_at": received_at.isoformat(),
                "count": count,
            },
        )
        _LOGGER.debug("Acknowledged and discarded Nuve recovery-image report")
        return web.json_response(_devapi_success_payload({}))

    async def _sync_alerts(self, request: web.Request) -> web.Response:
        """Acknowledge one firmware alert push with the exact reply 1.5.8 accepts.

        ``NUVE::Sync`` inherits ``DevApiExecutor``, whose ``prepareJsonResponse``
        unwraps an object-typed ``data`` member and hands the callback that inner
        object. Only when ``data`` is a JSON array does the callback receive the
        raw root object instead. The alert lambda needs that root: success means
        ``errors`` is absent (or an empty array) and ``data`` is a non-empty array
        whose first element is an object carrying a positive 32-bit ``alert_id``,
        i.e. ``{"data": [{"alert_id": n}]}``.

        Do not switch this reply to ``_devapi_success_payload({"alert_id": n})``:
        that wraps an object, the lambda then sees no ``data`` array, treats the
        push as failed and ``appStherm`` retries it every 6 s without a cap.
        """

        body = await self._json_object(request)
        if body.get("sn") != self._config[CONF_SERIAL]:
            self._runtime.rejected_requests += 1
            raise web.HTTPNotFound(text="unknown thermostat")
        alert_types = _alert_types(body)
        received_at = datetime.now(UTC)
        alert_id = self._runtime.async_record_alert(alert_types, received_at=received_at)
        self._hass.bus.async_fire(
            EVENT_DEVICE_ALERT,
            {
                "entry_id": self._entry.entry_id,
                "alert_type": alert_types[0],
                "alert_types": list(alert_types),
                "alert_id": alert_id,
                "received_at": received_at.isoformat(),
            },
        )
        _LOGGER.debug("Acknowledged Nuve device alert push with %d alert(s)", len(alert_types))
        return web.json_response(
            {"success": True, "status": "ok", "data": [{"alert_id": alert_id}]}
        )

    async def _monitor_data(self, request: web.Request) -> web.Response:
        payload = await request.read()
        try:
            states = decode_monitor_records(payload, received_at=datetime.now(UTC))
        except ProtobufDecodeError as err:
            _LOGGER.warning("Rejected malformed Nuve monitor payload: %s", err)
            raise web.HTTPBadRequest(text="malformed monitor payload") from err
        try:
            await self._runtime.async_process_monitor_states(states)
        except PersistenceUnavailableError as err:
            raise web.HTTPServiceUnavailable(text="canonical persistence unavailable") from err
        return web.json_response(_devapi_success_payload({}))

    async def _monitor_event(self, request: web.Request) -> web.Response:
        """Acknowledge a validated UI-event batch without retaining its targets."""

        payload = await request.read()
        try:
            decode_event_payload(payload)
        except ProtobufDecodeError as err:
            _LOGGER.warning("Rejected malformed Nuve event payload: %s", err)
            raise web.HTTPBadRequest(text="malformed event payload") from err
        return web.json_response(_devapi_success_payload({}))

    async def _persist_and_commit(
        self,
        candidate: dict[str, Any],
        commit: Callable[[], object],
        *,
        family: Literal["settings", "auto"],
    ) -> None:
        """Finish an exact durable write before exposing its runtime commit."""

        try:
            await self._runtime.async_persist_and_commit(candidate, commit, family=family)
        except PersistenceUnavailableError as err:
            raise web.HTTPServiceUnavailable(text="canonical persistence unavailable") from err

    async def async_save_candidate(self, candidate: dict[str, Any]) -> None:
        """Persist one coordinator-locked candidate for the runtime."""

        await self._baseline_store.async_save(candidate)

    async def _monitor_report(self, request: web.Request) -> web.Response:
        body = await self._json_object(request)
        if "data" not in body:
            raise web.HTTPBadRequest(text="monitor report is missing data")
        return web.json_response(_devapi_success_payload({}))

    @staticmethod
    def _metric_units_requested(request: web.Request) -> bool:
        """Return whether the firmware asked for the only units we can serve.

        Every value is Celsius/metric. Firmware sends ``units=%1``; serving
        Celsius numbers to any other units request would be silently wrong, so
        anything except an omitted or exact ``metric`` value fails closed.
        """

        units = request.query.getall("units", [])
        return not units or units == [_WEATHER_UNITS]

    async def _async_local_zone(self) -> ZoneInfo | None:
        """Return the HA time zone, resolving it off the event loop once per name."""

        name = self._hass.config.time_zone
        if name != self._zone_name:

            def load() -> ZoneInfo | None:
                try:
                    return ZoneInfo(name)
                except KeyError, ValueError, ZoneInfoNotFoundError:
                    return None

            self._zone = await self._hass.async_add_executor_job(load)
            self._zone_name = name
        return self._zone

    async def _weather_current(self, request: web.Request) -> web.Response:
        temperature_c = self._runtime.outdoor_temperature_c
        observed_at = self._runtime.outdoor_observed_at
        if (
            not self._metric_units_requested(request)
            or not self._runtime.outdoor_is_fresh
            or temperature_c is None
            or observed_at is None
        ):
            return web.json_response({"success": False, "status": "unavailable"}, status=503)

        now = datetime.now(UTC)
        zone = await self._async_local_zone()
        local_offset = now.astimezone(zone).utcoffset() if zone is not None else None
        # WeatherService consumes OpenWeather-compatible current conditions.
        # Missing numeric members silently convert to zero in Qt, so always
        # provide current-observation fallbacks for today's bounds.
        minimum = maximum = temperature_c
        bounds = (
            _forecast_today_bounds(self._runtime.forecast_payload, zone=zone, now=now)
            if self._runtime.forecast_servable
            else None
        )
        if bounds is not None:
            # The cached forecast is refreshed every 45 minutes; widen today's
            # labelled range at serve time so it always contains the live value.
            minimum = min(bounds[0], temperature_c)
            maximum = max(bounds[1], temperature_c)
        main: dict[str, Any] = {
            "temp": temperature_c,
            "temp_min": minimum,
            "temp_max": maximum,
        }
        if self._runtime.outdoor_humidity_percent is not None:
            main["humidity"] = self._runtime.outdoor_humidity_percent
        data: dict[str, Any] = {
            "dt": int(observed_at.timestamp()),
            "name": self._runtime.outdoor_location_name,
            "main": main,
            "timezone": int(local_offset.total_seconds()) if local_offset else 0,
        }
        country = getattr(self._hass.config, "country", None)
        if isinstance(country, str) and country:
            data["sys"] = {"country": country}
        if self._runtime.outdoor_weather is not None:
            data["weather"] = [copy.deepcopy(self._runtime.outdoor_weather)]
        return web.json_response(_devapi_success_payload(data))

    async def _design_temperature(self, request: web.Request) -> web.Response:
        # These values drive HVAC design logic and are Fahrenheit even on a
        # metric thermostat.  An empty DevApi data object is the firmware-proven
        # non-applying success response and avoids its ten-second retry loop.
        return web.json_response(_devapi_success_payload({}))

    async def _weather_forecast(self, request: web.Request) -> web.Response:
        # DevApiExecutor unwraps the outer data object before the recovered
        # forecast parser sees this list. The parser never clears a slot it is
        # not sent, so every response covers all slots: real rows first, then
        # reset rows that show the firmware's unset card instead of a stale day.
        # Before the first refresh nothing is known yet, so an empty list leaves
        # every slot untouched. A brief outage keeps serving the last good
        # forecast; once no forecast is usable every slot is reset.
        payload = self._runtime.forecast_payload
        if not self._metric_units_requested(request):
            payload = firmware_empty_forecast_payload()
        elif self._runtime.forecast_pending:
            payload = {"list": []}
        elif self._runtime.forecast_servable and payload is not None:
            payload = firmware_forecast_payload(payload)
        else:
            payload = firmware_empty_forecast_payload()
        # Both projections above return fresh copies of the cache.
        return web.json_response(_devapi_success_payload(payload))

    async def _unknown(self, request: web.Request) -> web.Response:
        if request.method == "GET" and request.path == "/api/sync/client":
            _LOGGER.debug(
                "Nuve thermostat requested the intentionally unsupported private "
                "client-identity endpoint"
            )
        elif request.method == "GET" and request.path == "/api/sync/perftest/schedule":
            _LOGGER.debug(
                "Nuve thermostat requested the intentionally unsupported "
                "performance-test schedule endpoint"
            )
        else:
            _LOGGER.warning(
                "Nuve thermostat requested unsupported endpoint %s %s",
                request.method,
                request.path,
            )
        return web.json_response({"success": False, "status": "unsupported"}, status=404)
