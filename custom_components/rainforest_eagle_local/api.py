"""Local XML API client for Rainforest Automation EAGLE gateways."""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import time
import xml.etree.ElementTree as ET
from base64 import b64encode
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from weakref import WeakValueDictionary

from aiohttp import (
    ClientConnectorDNSError,
    ClientConnectorError,
    ClientError,
    ClientPayloadError,
    ClientSession,
    ClientSSLError,
    ClientTimeout,
    ConnectionTimeoutError,
    SocketTimeoutError,
)

_LOGGER = logging.getLogger(__name__)
# Weak values keep configuration probes and unloaded entries out of this registry.
_GATEWAY_LOCKS: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, str], asyncio.Lock
] = WeakValueDictionary()
_MAX_RESPONSE_SIZE = 1024 * 1024
_UNSAFE_XML = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)
_QUANTITY = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([^\s]+)?\s*$")


class EagleError(Exception):
    """Base EAGLE API error."""

    def __init__(self, message: str, *, category: str = "response") -> None:
        super().__init__(message)
        self.category = category


class EagleAuthenticationError(EagleError):
    """Credentials were rejected."""


class EagleConnectionError(EagleError):
    """The gateway could not be reached."""


class EagleTimeoutError(EagleConnectionError):
    """The gateway did not answer in time."""


class EagleBusyError(EagleConnectionError):
    """Another caller is already talking to this gateway; do not queue work."""


class EagleResponseError(EagleError):
    """The gateway returned an invalid or unsupported response."""


@dataclass(frozen=True, slots=True)
class Meter:
    """Metadata for an attached electric meter."""

    name: str
    hardware_address: str
    manufacturer: str
    model_id: str
    protocol: str
    connection_status: str
    last_contact: str
    network_address: str

    def as_dict(self) -> dict[str, str]:
        """Return serializable metadata."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class MeterReading:
    """A value and its API-provided unit."""

    value: Decimal | str
    unit: str | None = None


def _child_text(element: ET.Element, name: str, default: str = "") -> str:
    child = element.find(name)
    return default if child is None or child.text is None else child.text.strip()


def _parse_xml(payload: bytes) -> ET.Element:
    if len(payload) > _MAX_RESPONSE_SIZE:
        raise EagleResponseError("Response is too large")
    if _UNSAFE_XML.search(payload):
        raise EagleResponseError("Unsafe XML declaration")
    try:
        return ET.fromstring(payload)
    except ET.ParseError as err:
        raise EagleResponseError("Invalid XML response") from err


def _parse_reading(value: str) -> MeterReading:
    match = _QUANTITY.match(value)
    if not match:
        return MeterReading(value=value)
    try:
        number = Decimal(match.group(1))
    except InvalidOperation:
        return MeterReading(value=value)
    return MeterReading(value=number, unit=match.group(2))


class EagleLocalApi:
    """Talk to an EAGLE exclusively through its LAN API."""

    def __init__(
        self,
        session: ClientSession,
        host: str,
        cloud_id: str,
        install_code: str,
        *,
        protocol: str = "https",
        verify_ssl: bool = False,
        timeout: float = 15,
    ) -> None:
        self._session = session
        self._host = host.strip().rstrip("/")
        token = b64encode(f"{cloud_id}:{install_code}".encode("latin1")).decode("ascii")
        self._authorization = f"Basic {token}"
        self._protocol = protocol
        self._verify_ssl = verify_ssl
        self._timeout = timeout
        key = (asyncio.get_running_loop(), self._host.lower())
        self._request_lock = _GATEWAY_LOCKS.setdefault(key, asyncio.Lock())
        self._request_task: asyncio.Task[Any] | None = None
        self._closed = False
        self.last_request_duration: float | None = None
        self.last_error_category: str | None = None
        self.last_response_root: str | None = None
        self.last_response_bytes: int | None = None

    @property
    def endpoint(self) -> str:
        """Return the local endpoint without credentials."""
        return f"{self._protocol}://{self._host}/cgi-bin/post_manager"

    async def async_command(self, command_name: str, **params: Any) -> ET.Element:
        """Execute a generic XML command."""
        if self._closed:
            raise EagleConnectionError("Gateway client unloaded", category="unloaded")
        if self._request_lock.locked():
            raise EagleBusyError("Gateway request already in progress", category="busy")
        async with self._request_lock:
            self._request_task = asyncio.current_task()
            started = time.monotonic()
            try:
                root = await self._async_command(command_name, **params)
            except EagleError as err:
                self.last_error_category = err.category
                raise
            else:
                self.last_error_category = None
                return root
            finally:
                self._request_task = None
                self.last_request_duration = time.monotonic() - started
                _LOGGER.debug(
                    "EAGLE %s completed in %.3fs (error category: %s)",
                    command_name,
                    self.last_request_duration,
                    self.last_error_category,
                )

    async def async_shutdown(self) -> None:
        """Cancel this client's in-flight request without closing HA's session."""
        self._closed = True
        task = self._request_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _async_command(self, command_name: str, **params: Any) -> ET.Element:
        command = ET.Element("Command")
        ET.SubElement(command, "Name").text = command_name
        self._append_params(command, params)
        body = ET.tostring(command, encoding="utf-8", xml_declaration=False)
        try:
            async with asyncio.timeout(self._timeout):
                async with self._session.post(
                    self.endpoint,
                    data=body,
                    headers={
                        "Authorization": self._authorization,
                        "Content-Type": "text/xml",
                    },
                    ssl=self._verify_ssl,
                    allow_redirects=False,
                    timeout=ClientTimeout(
                        total=self._timeout,
                        connect=min(10, self._timeout),
                        sock_connect=min(10, self._timeout),
                        sock_read=self._timeout,
                    ),
                ) as response:
                    if response.status in (401, 403):
                        raise EagleAuthenticationError(
                            "Authentication failed", category="authentication"
                        )
                    if response.status < 200 or response.status >= 300:
                        raise EagleConnectionError(
                            f"Gateway returned HTTP {response.status}",
                            category="http_status",
                        )
                    payload = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        payload.extend(chunk)
                        if len(payload) > _MAX_RESPONSE_SIZE:
                            raise EagleResponseError("Response is too large")
        except ConnectionTimeoutError as err:
            raise EagleTimeoutError(
                "Gateway connection timed out (TCP connection or TLS handshake)",
                category="connection_timeout",
            ) from err
        except SocketTimeoutError as err:
            raise EagleTimeoutError(
                "Gateway HTTP response timed out", category="response_timeout"
            ) from err
        except TimeoutError as err:
            raise EagleTimeoutError(
                "Gateway overall request timed out", category="request_timeout"
            ) from err
        except ClientSSLError as err:
            raise EagleConnectionError(
                "Gateway TLS negotiation or certificate failure", category="tls"
            ) from err
        except ClientConnectorError as err:
            dns = isinstance(err, ClientConnectorDNSError) or isinstance(
                err.os_error, socket.gaierror
            )
            raise EagleConnectionError(
                "Gateway address resolution failed"
                if dns
                else "Gateway TCP connection failed",
                category="dns" if dns else "tcp",
            ) from err
        except ClientPayloadError as err:
            raise EagleResponseError(
                "Incomplete HTTP response", category="payload"
            ) from err
        except (ClientError, OSError) as err:
            raise EagleConnectionError(
                "Gateway connection failed", category="connection"
            ) from err

        root = _parse_xml(bytes(payload))
        self.last_response_root = (
            root.tag if root.tag in {"DeviceList", "Device"} else "unexpected"
        )
        self.last_response_bytes = len(payload)
        return root

    def _append_params(self, parent: ET.Element, params: Mapping[str, Any]) -> None:
        for key, value in params.items():
            node = ET.SubElement(parent, key)
            if isinstance(value, Mapping):
                self._append_params(node, value)
            elif isinstance(value, list):
                parent.remove(node)
                for item in value:
                    repeated = ET.SubElement(parent, key)
                    if isinstance(item, Mapping):
                        self._append_params(repeated, item)
                    else:
                        repeated.text = str(item)
            else:
                node.text = str(value)

    async def async_get_devices(self) -> list[Meter]:
        """Return attached electric meters."""
        root = await self.async_command("device_list")
        if root.tag != "DeviceList":
            raise EagleResponseError("Expected DeviceList response")
        meters: list[Meter] = []
        for device in root.findall("Device"):
            if _child_text(device, "ModelId") != "electric_meter":
                continue
            address = _child_text(device, "HardwareAddress")
            if not address:
                raise EagleResponseError("Electric meter has no hardware address")
            meters.append(
                Meter(
                    name=_child_text(device, "Name", "Power Meter"),
                    hardware_address=address,
                    manufacturer=_child_text(device, "Manufacturer"),
                    model_id=_child_text(device, "ModelId"),
                    protocol=_child_text(device, "Protocol"),
                    connection_status=_child_text(device, "ConnectionStatus"),
                    last_contact=_child_text(device, "LastContact"),
                    network_address=_child_text(device, "NetworkAddress"),
                )
            )
        if not meters:
            raise EagleResponseError("No supported electric meter found")
        return meters

    async def async_get_meter_data(
        self, meter: Meter
    ) -> tuple[Meter, dict[str, MeterReading]]:
        """Query all locally buffered variables for one meter."""
        root = await self.async_command(
            "device_query",
            DeviceDetails={"HardwareAddress": meter.hardware_address},
            Components={"All": "Y"},
        )
        if root.tag != "Device":
            raise EagleResponseError("Expected Device response")
        details = root.find("DeviceDetails")
        if details is None:
            raise EagleResponseError("Device response has no metadata")
        updated = Meter(
            name=_child_text(details, "Name", meter.name),
            hardware_address=_child_text(
                details, "HardwareAddress", meter.hardware_address
            ),
            manufacturer=_child_text(details, "Manufacturer", meter.manufacturer),
            model_id=_child_text(details, "ModelId", meter.model_id),
            protocol=_child_text(details, "Protocol", meter.protocol),
            connection_status=_child_text(
                details, "ConnectionStatus", meter.connection_status
            ),
            last_contact=_child_text(details, "LastContact", meter.last_contact),
            network_address=_child_text(
                details, "NetworkAddress", meter.network_address
            ),
        )
        readings: dict[str, MeterReading] = {}
        for variable in root.findall("./Components/Component/Variables/Variable"):
            name = _child_text(variable, "Name")
            value = _child_text(variable, "Value")
            if name and value:
                readings[name] = _parse_reading(value)
        if not readings or updated.connection_status.lower() == "disconnected":
            raise EagleResponseError(
                "Meter is disconnected or has no readings", category="meter_data"
            )
        return updated, readings
