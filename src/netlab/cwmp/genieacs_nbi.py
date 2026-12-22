"""Pure-Python GenieACS Northbound REST API (NBI) client (zero external dependencies)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping, Sequence

from netlab.exceptions import NetlabError

from .models import GenieAcsDevice


def get_device_param(device: GenieAcsDevice, path: str) -> Any:
    """Extract a typed TR-181/TR-098 parameter `_value` from GenieAcsDevice.raw, or None."""
    cur: Any = device.raw
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return None
        cur = cur[part]
    if isinstance(cur, Mapping) and "_value" in cur:
        return cur["_value"]
    return None


def _extract_param_value(raw: Mapping[str, Any], path: str) -> str:
    cur: Any = raw
    for part in path.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return ""
        cur = cur[part]
    if isinstance(cur, Mapping) and "_value" in cur:
        return str(cur["_value"])
    if cur is None:
        return ""
    return str(cur)


def _parse_device(raw: Mapping[str, Any]) -> GenieAcsDevice:
    dev_id = str(raw.get("_id", ""))
    dev_id_block = raw.get("_deviceId", {})
    if not isinstance(dev_id_block, Mapping):
        dev_id_block = {}
    sw_ver = (
        _extract_param_value(raw, "Device.DeviceInfo.SoftwareVersion")
        or _extract_param_value(raw, "InternetGatewayDevice.DeviceInfo.SoftwareVersion")
    )
    cr_url = (
        _extract_param_value(raw, "Device.ManagementServer.ConnectionRequestURL")
        or _extract_param_value(raw, "InternetGatewayDevice.ManagementServer.ConnectionRequestURL")
    )
    return GenieAcsDevice(
        device_id=dev_id,
        manufacturer=str(dev_id_block.get("_Manufacturer", "")),
        oui=str(dev_id_block.get("_OUI", "")),
        product_class=str(dev_id_block.get("_ProductClass", "")),
        serial_number=str(dev_id_block.get("_SerialNumber", "")),
        software_version=sw_ver,
        connection_request_url=cr_url,
        last_inform=str(raw.get("_lastInform", "")),
        raw=dict(raw),
    )


class GenieAcsNbiClient:
    """HTTP JSON client for GenieACS Northbound Interface (default http://127.0.0.1:7557)."""

    def __init__(self, base_url: str = "http://127.0.0.1:7557", *, timeout_s: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        payload: Any = None,
        timeout_s: float | None = None,
    ) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        data: bytes | None = None
        headers: dict[str, str] = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s or self.timeout_s) as resp:
                status = int(resp.status)
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return status, None
                try:
                    return status, json.loads(raw)
                except json.JSONDecodeError:
                    return status, raw
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace").strip()
            raise NetlabError(f"GenieACS NBI {method} {path} failed with HTTP {exc.code}: {body[:200]}") from exc
        except OSError as exc:
            raise NetlabError(f"GenieACS NBI {method} {path} connection error: {exc}") from exc

    def is_ready(self, *, timeout_s: float = 2.0) -> bool:
        try:
            status, _ = self._request_json("GET", "/devices", query={"limit": "1"}, timeout_s=timeout_s)
            return status == 200
        except NetlabError:
            return False

    def list_devices(self, query: Mapping[str, Any] | None = None) -> list[GenieAcsDevice]:
        params = {"query": json.dumps(query)} if query else None
        _, data = self._request_json("GET", "/devices", query=params)
        if not isinstance(data, list):
            return []
        return [_parse_device(item) for item in data if isinstance(item, Mapping)]

    def get_device(self, device_id: str) -> GenieAcsDevice | None:
        devices = self.list_devices({"_id": device_id})
        return devices[0] if devices else None

    def find_device_by_serial(self, serial_number: str) -> GenieAcsDevice | None:
        devices = self.list_devices({"_deviceId._SerialNumber": serial_number})
        return devices[0] if devices else None

    def wait_for_device(
        self,
        *,
        serial_number: str | None = None,
        timeout_s: float = 30.0,
        poll_interval_s: float = 1.0,
        after_inform: str | None = None,
    ) -> GenieAcsDevice:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() <= deadline:
            devices = (
                self.list_devices({"_deviceId._SerialNumber": serial_number})
                if serial_number
                else self.list_devices()
            )
            for dev in devices:
                if after_inform and dev.last_inform <= after_inform:
                    continue
                return dev
            time.sleep(poll_interval_s)
        target = f"serial={serial_number}" if serial_number else "any device"
        raise NetlabError(f"Timed out after {timeout_s}s waiting for GenieACS Inform ({target})")

    def _post_task(
        self,
        device_id: str,
        task_body: Mapping[str, Any],
        *,
        connection_request: bool = True,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        quoted = urllib.parse.quote(device_id, safe="")
        path = f"/devices/{quoted}/tasks"
        if connection_request:
            path = f"{path}?connection_request"
        status, data = self._request_json("POST", path, payload=dict(task_body), timeout_s=timeout_s)
        return {"status": status, "result": data}

    def get_parameter_values(
        self,
        device_id: str,
        parameter_names: Sequence[str],
        *,
        connection_request: bool = True,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        return self._post_task(
            device_id,
            {"name": "getParameterValues", "parameterNames": list(parameter_names)},
            connection_request=connection_request,
            timeout_s=timeout_s,
        )

    def set_parameter_values(
        self,
        device_id: str,
        parameters: Mapping[str, tuple[Any, str] | Any],
        *,
        connection_request: bool = True,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        encoded: list[list[Any]] = []
        for name, spec in parameters.items():
            if isinstance(spec, tuple) and len(spec) == 2:
                val, xsd_type = spec
                encoded.append([name, val, xsd_type])
            elif isinstance(spec, bool):
                encoded.append([name, spec, "xsd:boolean"])
            elif isinstance(spec, int):
                encoded.append([name, spec, "xsd:unsignedInt"])
            else:
                encoded.append([name, str(spec), "xsd:string"])
        return self._post_task(
            device_id,
            {"name": "setParameterValues", "parameterValues": encoded},
            connection_request=connection_request,
            timeout_s=timeout_s,
        )

    def refresh_object(
        self,
        device_id: str,
        object_name: str,
        *,
        connection_request: bool = True,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        return self._post_task(
            device_id,
            {"name": "refreshObject", "objectName": object_name},
            connection_request=connection_request,
            timeout_s=timeout_s,
        )

    def trigger_connection_request(
        self,
        device_id: str,
        *,
        probe_param: str = "Device.DeviceInfo.UpTime",
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        return self.get_parameter_values(
            device_id,
            [probe_param],
            connection_request=True,
            timeout_s=timeout_s,
        )

    def download(
        self,
        device_id: str,
        *,
        file_type: str,
        file_name: str,
        connection_request: bool = True,
    ) -> dict[str, Any]:
        return self._post_task(
            device_id,
            {"name": "download", "fileType": file_type, "fileName": file_name},
            connection_request=connection_request,
        )

    def reboot(self, device_id: str, *, connection_request: bool = True) -> dict[str, Any]:
        return self._post_task(device_id, {"name": "reboot"}, connection_request=connection_request)

    def list_tasks(self, device_id: str | None = None) -> list[dict[str, Any]]:
        query = {"query": json.dumps({"device": device_id})} if device_id else None
        _, data = self._request_json("GET", "/tasks", query=query)
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def delete_task(self, task_id: str) -> None:
        quoted = urllib.parse.quote(task_id, safe="")
        self._request_json("DELETE", f"/tasks/{quoted}")

    def clear_device_tasks(self, device_id: str) -> int:
        tasks = self.list_tasks(device_id)
        deleted = 0
        for item in tasks:
            tid = str(item.get("_id", "")).strip()
            if tid:
                self.delete_task(tid)
                deleted += 1
        return deleted

    def list_faults(self, device_id: str | None = None) -> list[dict[str, Any]]:
        query = {"query": json.dumps({"device": device_id})} if device_id else None
        _, data = self._request_json("GET", "/faults", query=query)
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def delete_fault(self, fault_id: str) -> None:
        quoted = urllib.parse.quote(fault_id, safe="")
        self._request_json("DELETE", f"/faults/{quoted}")

    def clear_device_faults(self, device_id: str) -> int:
        faults = self.list_faults(device_id)
        deleted = 0
        for item in faults:
            fid = str(item.get("_id", "")).strip()
            if fid:
                self.delete_fault(fid)
                deleted += 1
        return deleted

    def delete_device(self, device_id: str) -> None:
        quoted = urllib.parse.quote(device_id, safe="")
        self._request_json("DELETE", f"/devices/{quoted}")

    def list_presets(self) -> list[dict[str, Any]]:
        _, data = self._request_json("GET", "/presets")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def get_preset(self, preset_id: str) -> dict[str, Any] | None:
        for item in self.list_presets():
            if str(item.get("_id", "")) == preset_id:
                return item
        return None

    def put_preset(self, preset_id: str, preset_body: Mapping[str, Any]) -> None:
        quoted = urllib.parse.quote(preset_id, safe="")
        body = {k: v for k, v in preset_body.items() if k != "_id"}
        self._request_json("PUT", f"/presets/{quoted}", payload=body)

    def delete_preset(self, preset_id: str) -> None:
        quoted = urllib.parse.quote(preset_id, safe="")
        self._request_json("DELETE", f"/presets/{quoted}")
