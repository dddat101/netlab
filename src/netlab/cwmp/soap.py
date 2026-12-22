"""Pure-Python CWMP (TR-069) SOAP builder/parser, HTTP Digest auth, and URI encoding."""

from __future__ import annotations

import hashlib
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Mapping, Sequence
from xml.sax.saxutils import escape as xml_escape

CWMP_NS = "urn:dslforum-org:cwmp-1-3"
SOAP_ENV_NS = "http://schemas.xmlsoap.org/soap/envelope/"
SOAP_ENC_NS = "http://schemas.xmlsoap.org/soap/encoding/"

_DIGEST_FIELD_RE = re.compile(r'(\w+)=(?:"([^"]*)"|([^,\s]+))')


def encode_cwmp_param_value(value: str) -> str:
    """URI-encode TR-069 parameter values containing special characters (+, #, &, @, !, %, etc.)."""
    return urllib.parse.quote(value, safe="._-")


def decode_cwmp_param_value(value: str) -> str:
    """Decode a URI-encoded TR-069 parameter value."""
    return urllib.parse.unquote(value)


def parse_digest_header(header_value: str) -> dict[str, str]:
    """Parse HTTP Digest Authorization or WWW-Authenticate header fields."""
    if not header_value:
        return {}
    stripped = header_value.strip()
    if stripped.lower().startswith("digest "):
        stripped = stripped[7:]
    fields: dict[str, str] = {}
    for key, quoted, bare in _DIGEST_FIELD_RE.findall(stripped):
        fields[key] = quoted if quoted != "" else bare
    return fields


def build_digest_challenge(
    *,
    realm: str = "LAB_CWMP",
    nonce: str,
    opaque: str = "lab_cwmp_opaque",
    qop: str = "auth",
) -> str:
    return (
        f'Digest realm="{realm}", qop="{qop}", nonce="{nonce}", '
        f'opaque="{opaque}", algorithm=MD5'
    )


def compute_digest_response(
    *,
    username: str,
    password: str,
    realm: str,
    method: str,
    uri: str,
    nonce: str,
    qop: str = "",
    nc: str = "",
    cnonce: str = "",
) -> str:
    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()
    if qop == "auth":
        raw = f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}"
    else:
        raw = f"{ha1}:{nonce}:{ha2}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def verify_digest_auth(
    auth_header: str | None,
    *,
    method: str,
    expected_username: str,
    expected_password: str,
    default_realm: str = "LAB_CWMP",
    expected_nonce: str | None = None,
) -> bool:
    """Verify an incoming HTTP Digest Authorization header."""
    if not auth_header or not auth_header.strip().lower().startswith("digest "):
        return False
    fields = parse_digest_header(auth_header)
    username = fields.get("username", "")
    if username != expected_username:
        return False
    nonce = fields.get("nonce", "")
    if expected_nonce is not None and nonce != expected_nonce:
        return False
    realm = fields.get("realm", default_realm)
    uri = fields.get("uri", "/")
    qop = fields.get("qop", "")
    nc = fields.get("nc", "")
    cnonce = fields.get("cnonce", "")
    response = fields.get("response", "")
    if not response:
        return False
    expected = compute_digest_response(
        username=username,
        password=expected_password,
        realm=realm,
        method=method,
        uri=uri,
        nonce=nonce,
        qop=qop,
        nc=nc,
        cnonce=cnonce,
    )
    return response == expected


def build_digest_authorization(
    challenge_header: str,
    *,
    method: str,
    uri: str,
    username: str,
    password: str,
    nc: str = "00000001",
    cnonce: str = "0a4f113b",
) -> str:
    """Build an HTTP Digest Authorization header from a server WWW-Authenticate challenge."""
    fields = parse_digest_header(challenge_header)
    realm = fields.get("realm", "LAB_CWMP")
    nonce = fields.get("nonce", "")
    opaque = fields.get("opaque", "")
    qop_raw = fields.get("qop", "")
    qop = "auth" if "auth" in qop_raw.split(",") else ""
    response = compute_digest_response(
        username=username,
        password=password,
        realm=realm,
        method=method,
        uri=uri,
        nonce=nonce,
        qop=qop,
        nc=nc,
        cnonce=cnonce,
    )
    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{response}"',
    ]
    if qop:
        parts.extend([f"qop={qop}", f"nc={nc}", f'cnonce="{cnonce}"'])
    if opaque:
        parts.append(f'opaque="{opaque}"')
    return "Digest " + ", ".join(parts)


def build_soap_envelope(
    body_xml: str,
    *,
    cwmp_id: str = "1",
    hold_requests: bool = False,
) -> str:
    header_extra = ""
    if hold_requests:
        header_extra = '    <cwmp:HoldRequests SOAP-ENV:mustUnderstand="1">1</cwmp:HoldRequests>\n'
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<SOAP-ENV:Envelope xmlns:SOAP-ENV="{SOAP_ENV_NS}"\n'
        f'                   xmlns:SOAP-ENC="{SOAP_ENC_NS}"\n'
        '                   xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"\n'
        '                   xmlns:xsd="http://www.w3.org/2001/XMLSchema"\n'
        f'                   xmlns:cwmp="{CWMP_NS}">\n'
        "  <SOAP-ENV:Header>\n"
        f'    <cwmp:ID SOAP-ENV:mustUnderstand="1">{xml_escape(cwmp_id)}</cwmp:ID>\n'
        f"{header_extra}"
        "  </SOAP-ENV:Header>\n"
        "  <SOAP-ENV:Body>\n"
        f"    {body_xml}\n"
        "  </SOAP-ENV:Body>\n"
        "</SOAP-ENV:Envelope>"
    )


def build_soap_fault(fault_code: int, fault_string: str, *, cwmp_id: str = "1") -> str:
    body = (
        "<SOAP-ENV:Fault>\n"
        "      <faultcode>Server</faultcode>\n"
        "      <faultstring>CWMP fault</faultstring>\n"
        "      <detail>\n"
        "        <cwmp:Fault>\n"
        f"          <FaultCode>{int(fault_code)}</FaultCode>\n"
        f"          <FaultString>{xml_escape(fault_string)}</FaultString>\n"
        "        </cwmp:Fault>\n"
        "      </detail>\n"
        "    </SOAP-ENV:Fault>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_inform_xml(
    *,
    events: Sequence[str],
    parameters: Mapping[str, str],
    manufacturer: str = "LAB_GATEWAY",
    oui: str = "001122",
    product_class: str = "GATEWAY",
    serial_number: str = "001122334455",
    cwmp_id: str = "1",
    current_time: str = "2026-01-01T00:00:00Z",
) -> str:
    ev_items = "\n".join(
        f"        <EventStruct><EventCode>{xml_escape(ev)}</EventCode><CommandKey></CommandKey></EventStruct>"
        for ev in events
    )
    param_items = "\n".join(
        "        <ParameterValueStruct>\n"
        f"          <Name>{xml_escape(name)}</Name>\n"
        f'          <Value xsi:type="xsd:string">{xml_escape(val)}</Value>\n'
        "        </ParameterValueStruct>"
        for name, val in parameters.items()
    )
    body = (
        "<cwmp:Inform>\n"
        "      <DeviceId>\n"
        f"        <Manufacturer>{xml_escape(manufacturer)}</Manufacturer>\n"
        f"        <OUI>{xml_escape(oui)}</OUI>\n"
        f"        <ProductClass>{xml_escape(product_class)}</ProductClass>\n"
        f"        <SerialNumber>{xml_escape(serial_number)}</SerialNumber>\n"
        "      </DeviceId>\n"
        f'      <Event SOAP-ENC:arrayType="cwmp:EventStruct[{len(events)}]">\n'
        f"{ev_items}\n"
        "      </Event>\n"
        "      <MaxEnvelopes>1</MaxEnvelopes>\n"
        f"      <CurrentTime>{xml_escape(current_time)}</CurrentTime>\n"
        "      <RetryCount>0</RetryCount>\n"
        f'      <ParameterList SOAP-ENC:arrayType="cwmp:ParameterValueStruct[{len(parameters)}]">\n'
        f"{param_items}\n"
        "      </ParameterList>\n"
        "    </cwmp:Inform>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_inform_response_xml(*, cwmp_id: str = "1", hold_requests: bool = False) -> str:
    return build_soap_envelope(
        "<cwmp:InformResponse><MaxEnvelopes>1</MaxEnvelopes></cwmp:InformResponse>",
        cwmp_id=cwmp_id,
        hold_requests=hold_requests,
    )


def build_download_xml(
    *,
    url: str,
    file_type: str = "3 Vendor Configuration File",
    command_key: str = "cmd_dl_1",
    file_size: int = 0,
    target_filename: str = "config.xml",
    cwmp_id: str = "2",
) -> str:
    body = (
        "<cwmp:Download>\n"
        f"      <CommandKey>{xml_escape(command_key)}</CommandKey>\n"
        f"      <FileType>{xml_escape(file_type)}</FileType>\n"
        f"      <URL>{xml_escape(url)}</URL>\n"
        "      <Username></Username>\n"
        "      <Password></Password>\n"
        f"      <FileSize>{int(file_size)}</FileSize>\n"
        f"      <TargetFileName>{xml_escape(target_filename)}</TargetFileName>\n"
        "      <DelaySeconds>0</DelaySeconds>\n"
        "      <SuccessURL></SuccessURL>\n"
        "      <FailureURL></FailureURL>\n"
        "    </cwmp:Download>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_download_response_xml(*, status: int = 0, cwmp_id: str = "2") -> str:
    body = (
        "<cwmp:DownloadResponse>\n"
        f"      <Status>{int(status)}</Status>\n"
        "      <StartTime>0001-01-01T00:00:00Z</StartTime>\n"
        "      <CompleteTime>0001-01-01T00:00:00Z</CompleteTime>\n"
        "    </cwmp:DownloadResponse>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_transfer_complete_xml(*, command_key: str = "cmd_dl_1", fault_code: int = 0, cwmp_id: str = "3") -> str:
    body = (
        "<cwmp:TransferComplete>\n"
        f"      <CommandKey>{xml_escape(command_key)}</CommandKey>\n"
        "      <FaultStruct>\n"
        f"        <FaultCode>{int(fault_code)}</FaultCode>\n"
        "        <FaultString></FaultString>\n"
        "      </FaultStruct>\n"
        "      <StartTime>0001-01-01T00:00:00Z</StartTime>\n"
        "      <CompleteTime>0001-01-01T00:00:00Z</CompleteTime>\n"
        "    </cwmp:TransferComplete>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_transfer_complete_response_xml(*, cwmp_id: str = "3") -> str:
    return build_soap_envelope("<cwmp:TransferCompleteResponse/>", cwmp_id=cwmp_id)


def build_get_parameter_values_xml(names: Sequence[str], *, cwmp_id: str = "2") -> str:
    items = "\n".join(f"        <string>{xml_escape(n)}</string>" for n in names)
    body = (
        "<cwmp:GetParameterValues>\n"
        f'      <ParameterNames SOAP-ENC:arrayType="xsd:string[{len(names)}]">\n'
        f"{items}\n"
        "      </ParameterNames>\n"
        "    </cwmp:GetParameterValues>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_get_parameter_values_response_xml(parameters: Mapping[str, str], *, cwmp_id: str = "2") -> str:
    items = "\n".join(
        "        <ParameterValueStruct>\n"
        f"          <Name>{xml_escape(k)}</Name>\n"
        f'          <Value xsi:type="xsd:string">{xml_escape(v)}</Value>\n'
        "        </ParameterValueStruct>"
        for k, v in parameters.items()
    )
    body = (
        "<cwmp:GetParameterValuesResponse>\n"
        f'      <ParameterList SOAP-ENC:arrayType="cwmp:ParameterValueStruct[{len(parameters)}]">\n'
        f"{items}\n"
        "      </ParameterList>\n"
        "    </cwmp:GetParameterValuesResponse>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_set_parameter_values_xml(
    parameters: Mapping[str, str],
    *,
    parameter_key: str = "lab_set_1",
    cwmp_id: str = "2",
) -> str:
    items = "\n".join(
        "        <ParameterValueStruct>\n"
        f"          <Name>{xml_escape(k)}</Name>\n"
        f'          <Value xsi:type="xsd:string">{xml_escape(v)}</Value>\n'
        "        </ParameterValueStruct>"
        for k, v in parameters.items()
    )
    body = (
        "<cwmp:SetParameterValues>\n"
        f'      <ParameterList SOAP-ENC:arrayType="cwmp:ParameterValueStruct[{len(parameters)}]">\n'
        f"{items}\n"
        "      </ParameterList>\n"
        f"      <ParameterKey>{xml_escape(parameter_key)}</ParameterKey>\n"
        "    </cwmp:SetParameterValues>"
    )
    return build_soap_envelope(body, cwmp_id=cwmp_id)


def build_set_parameter_values_response_xml(*, status: int = 0, cwmp_id: str = "2") -> str:
    return build_soap_envelope(
        f"<cwmp:SetParameterValuesResponse><Status>{int(status)}</Status></cwmp:SetParameterValuesResponse>",
        cwmp_id=cwmp_id,
    )


def build_reboot_xml(*, command_key: str = "cmd_reboot_1", cwmp_id: str = "2") -> str:
    return build_soap_envelope(
        f"<cwmp:Reboot><CommandKey>{xml_escape(command_key)}</CommandKey></cwmp:Reboot>",
        cwmp_id=cwmp_id,
    )


def build_reboot_response_xml(*, cwmp_id: str = "2") -> str:
    return build_soap_envelope("<cwmp:RebootResponse/>", cwmp_id=cwmp_id)


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


@dataclass(frozen=True)
class ParsedCwmpMessage:
    rpc_name: str
    cwmp_id: str = "1"
    hold_requests: bool = False
    events: tuple[str, ...] = ()
    parameters: Mapping[str, str] = field(default_factory=dict)
    parameter_names: tuple[str, ...] = ()
    download_url: str = ""
    command_key: str = ""
    fault_code: int | None = None
    fault_string: str = ""
    serial_number: str = ""


def parse_cwmp_message(xml_text: str) -> ParsedCwmpMessage | None:
    """Parse a CWMP SOAP XML payload into a structured ParsedCwmpMessage."""
    text = xml_text.strip()
    if not text:
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None

    cwmp_id = "1"
    hold_requests = False
    body_el: ET.Element | None = None

    for child in root:
        lname = _local_name(child.tag)
        if lname == "Header":
            for h_el in child:
                hl = _local_name(h_el.tag)
                if hl == "ID" and h_el.text:
                    cwmp_id = h_el.text.strip()
                elif hl == "HoldRequests" and h_el.text:
                    hold_requests = h_el.text.strip().lower() in {"1", "true"}
        elif lname == "Body":
            body_el = child

    if body_el is None or len(body_el) == 0:
        return None

    rpc_el = body_el[0]
    rpc_name = _local_name(rpc_el.tag)

    events: list[str] = []
    params: dict[str, str] = {}
    param_names: list[str] = []
    download_url = ""
    command_key = ""
    fault_code: int | None = None
    fault_string = ""
    serial_number = ""

    for el in rpc_el.iter():
        tag = _local_name(el.tag)
        if tag == "EventCode" and el.text:
            events.append(el.text.strip())
        elif tag == "ParameterValueStruct":
            name_val = ""
            val_val = ""
            for sub in el:
                sl = _local_name(sub.tag)
                if sl == "Name" and sub.text is not None:
                    name_val = sub.text.strip()
                elif sl == "Value" and sub.text is not None:
                    val_val = sub.text
            if name_val:
                params[name_val] = val_val
        elif tag == "ParameterNames":
            for sub in el:
                if _local_name(sub.tag) == "string" and sub.text:
                    param_names.append(sub.text.strip())
        elif tag == "URL" and el.text and not download_url:
            download_url = el.text.strip()
        elif tag == "CommandKey" and el.text and not command_key:
            command_key = el.text.strip()
        elif tag == "SerialNumber" and el.text and not serial_number:
            serial_number = el.text.strip()
        elif tag == "FaultCode" and el.text:
            try:
                fault_code = int(el.text.strip())
            except ValueError:
                pass
        elif tag == "FaultString" and el.text and not fault_string:
            fault_string = el.text.strip()

    return ParsedCwmpMessage(
        rpc_name=rpc_name,
        cwmp_id=cwmp_id,
        hold_requests=hold_requests,
        events=tuple(events),
        parameters=params,
        parameter_names=tuple(param_names),
        download_url=download_url,
        command_key=command_key,
        fault_code=fault_code,
        fault_string=fault_string,
        serial_number=serial_number,
    )
