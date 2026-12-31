"""Small macOS client for the authorized PLM document-download protocol.

No browser credentials are read. The browser explicitly hands a k3cloud URL to
the app, and only that request's server-issued session and task are used.
"""
from __future__ import annotations

import base64
import ctypes
import datetime as dt
import hashlib
import gzip
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile
import traceback
import socket
import ssl
import struct
import zlib
import zipfile
import certifi
import olefile
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, HTTPSHandler, ProxyHandler
import uuid

API_ROOT = "https://k3cloud.seeed.cc/K3Cloud/"
WAREHOUSE_ROOTS = {
    "http://192.168.1.88/CloudPLMWarehouse",
    "http://plmdoc.seeed.cc:9005/cloudplmwarehouse",
}
DESTINATION = Path.home() / "Downloads" / "K3Cloud"
MAX_BYTES = 1024 * 1024 * 1024
SUPPORTED_EXTENSIONS = {".pdf", ".zip", ".xlsx", ".ppt", ".pptx"}
OLE_MAGIC = bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1")
DIAGNOSTIC_PATH = Path.home() / "Library" / "Logs" / "K3CloudMacBridge" / "latest-error.json"


class BridgeError(Exception):
    pass


def publish_file(source: Path, target: Path):
    """Atomically publish a verified file without replacing an existing path."""
    if sys.platform == "darwin":
        # Hard-link creation can stall in macOS file providers. Both paths are
        # on the same volume; RENAME_EXCL gives rename atomicity without clobber.
        library = ctypes.CDLL(None, use_errno=True)
        rename = library.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(os.fsencode(source), os.fsencode(target), 4) != 0:
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number), str(target))
    else:
        os.link(source, target)
        source.unlink()


def failure_message(exc: Exception, stage: str) -> str:
    if isinstance(exc, BridgeError):
        return str(exc)
    reason = exc.reason if isinstance(exc, URLError) and not isinstance(exc, HTTPError) else exc
    if isinstance(exc, HTTPError):
        if exc.code in (401, 403):
            detail = "服务器拒绝访问，请确认账号权限或重新登录。"
        else:
            detail = f"服务器返回 HTTP {exc.code}，请稍后重试。"
    elif isinstance(reason, (TimeoutError, socket.timeout)):
        detail = "连接超时，请检查公司网络后重试。"
    elif isinstance(reason, socket.gaierror):
        detail = "无法解析服务器地址，请检查公司网络。"
    elif isinstance(reason, ssl.SSLCertVerificationError):
        detail = "服务器证书校验失败，请检查公司网络或证书配置后重试。"
    elif isinstance(reason, ConnectionRefusedError):
        detail = "服务器拒绝连接，请检查公司网络后重试。"
    elif isinstance(reason, PermissionError):
        detail = "没有访问或保存文件的权限，请检查下载目录权限。"
    elif isinstance(exc, URLError):
        detail = "无法连接服务器，请检查公司网络后重试。"
    elif isinstance(exc, (KeyError, TypeError, ValueError)):
        detail = f"服务器返回的数据格式不受支持（{type(exc).__name__}）。"
    else:
        detail = f"程序遇到 {type(exc).__name__} 错误。"
    return f"{stage}失败：{detail}"


def record_failure(exc: Exception, stage: str, path: Path = DIAGNOSTIC_PATH):
    # Record code locations, never URLs, cookies, task data, exception text or locals.
    chain = []
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        item = {"type": type(current).__name__, "frames": [
            {"file": Path(f.filename).name, "line": f.lineno, "function": f.name}
            for f in traceback.extract_tb(current.__traceback__)]}
        if isinstance(current, HTTPError):
            item["http_status"] = current.code
        if isinstance(current, ssl.SSLCertVerificationError):
            item["verify_code"] = current.verify_code
            item["verify_message"] = current.verify_message
        if isinstance(current, OSError) and isinstance(current.errno, int):
            item["errno"] = current.errno
        chain.append(item)
        current = current.__cause__ or current.__context__
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(prefix=".error-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as out:
                json.dump({"time": dt.datetime.now().astimezone().isoformat(),
                           "stage": stage, "errors": chain}, out, ensure_ascii=False, indent=2)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
    except OSError:
        pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # Never forward a session or document token to a redirected destination.
        return None


def encoded(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_object(value: str):
    # Kingdee emits a small JS object literal for PLMData, not strict JSON.
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        match = re.fullmatch(r"\{\s*TaskId\s*:\s*'([0-9a-fA-F-]{36})'\s*\}", value)
        if not match:
            raise BridgeError("下载任务参数格式不支持，请重新点击下载。")
        return {"TaskId": str(uuid.UUID(match.group(1)))}


def parse_link(link: str) -> dict:
    if len(link) > 32768:
        raise BridgeError("客户端链接过长。")
    u = urlsplit(link.strip())
    # The launch URI identifies a manifest. Only API_ROOT and the warehouse
    # allowlist are used as network destinations, never the launch URI port.
    if (u.scheme.lower() != "k3cloud" or u.hostname != "k3cloud.seeed.cc"
            or u.username is not None or u.password is not None
            or u.path.lower() != "/k3cloud/clientbin/k3cloudclient/kingdeeplmoyster.manifest"):
        raise BridgeError("链接未指向公司金蝶 PLM 文档模块，请点击引导窗口第 2 步的链接。")
    pairs = parse_qsl(u.query, keep_blank_values=True)
    q = dict(pairs)
    if len(q) != len(pairs):
        raise BridgeError("客户端链接包含重复参数。")
    if q.get("LoginUrl", "").rstrip("/").lower() != API_ROOT.rstrip("/").lower():
        def site_label(value):
            try:
                parsed = urlsplit(value)
                if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                    return "（地址格式无效）"
                host = parsed.hostname
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                port = f":{parsed.port}" if parsed.port else ""
                return f"{parsed.scheme.lower()}://{host}{port}{parsed.path}"[:160]
            except ValueError:
                return "（地址格式无效）"
        received = site_label(q.get("LoginUrl", ""))
        configured = site_label(API_ROOT)
        raise BridgeError(f"登录站点不匹配。网页传入：{received}；应用配置：{configured}。此提示不含会话令牌。")
    if q.get("PLMCommand") not in {"Browser_Document", "Download_Files", "Directory_NoBiz_Selection", "Directory_Selection"}:
        raise BridgeError("请使用“下载文档”或“浏览文档”。")
    for field in ("SessionId", "UserToken", "KDServiceSessionId", "CtxKey"):
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", q.get(field, "")):
            raise BridgeError("客户端登录信息缺失或格式不正确。")
    q["_task"] = parse_object(q.get("PLMData") or "{}")
    if not isinstance(q["_task"], dict) or (q["PLMCommand"] != "Directory_NoBiz_Selection"
                                            and not isinstance(q["_task"].get("TaskId"), str)):
        raise BridgeError("链接缺少下载任务编号。")
    q["_input"] = u.query
    return q


def select_file_record(files, file_id: str) -> dict:
    """Locate the requested document; a browse task may also include related files."""
    if not isinstance(files, list) or any(not isinstance(item, dict) for item in files):
        raise BridgeError("下载任务的文件列表格式不支持，请重新点击浏览文档。")
    if not files:
        raise BridgeError("下载任务的文件列表为空，请重新点击浏览文档。")
    matches = []
    for item in files:
        try:
            item_id = str(uuid.UUID(item.get("Id")))
        except (ValueError, TypeError, AttributeError):
            continue
        if item_id == file_id:
            matches.append(item)
    if not matches:
        raise BridgeError("下载任务中未找到编号匹配的目标文件，请重新点击浏览文档。")
    if len(matches) > 1:
        raise BridgeError("下载任务中存在重复的目标文件记录，无法确定下载来源，请重新点击浏览文档。")
    return matches[0]


def check_pdf_watermark(settings, file_id):
    fields = {key.lower(): value for key, value in settings.items()}
    if not fields.get("watermark"):
        return
    exempt = fields.get("nowatermarkpdfids") or []
    if isinstance(exempt, str):
        exempt = json.loads(exempt)
    if not isinstance(exempt, list) or file_id not in exempt:
        raise BridgeError("该 PDF 要求添加金蝶水印，请使用金蝶客户端。")


def legacy_aes(data: bytes, decrypt: bool) -> bytes:
    # Fixed format key: RIPEMD-128 of PLM's legacy transport password.
    # This is an encoding parameter, not a user credential.
    command = ["/usr/bin/openssl", "enc", "-aes-128-ecb", "-nopad",
               "-K", "efcdcd640aeaada4446ca2a468c065b4"]
    if decrypt:
        command.append("-d")
    result = subprocess.run(command, input=data, capture_output=True, timeout=10)
    if result.returncode or len(result.stdout) != len(data):
        raise BridgeError("旧版传输包解码失败。")
    return result.stdout


def decode_legacy_block(data: bytes) -> bytes:
    """PLM feedback mode: AES blocks XOR a running XOR of prior ciphertext."""
    complete = len(data) // 16 * 16
    plain = bytearray(legacy_aes(data[:complete], True))
    feedback = (1 << 128) - 1
    for offset in range(0, complete, 16):
        value = int.from_bytes(plain[offset:offset + 16], "big") ^ feedback
        plain[offset:offset + 16] = value.to_bytes(16, "big")
        feedback ^= int.from_bytes(data[offset:offset + 16], "big")
    if complete < len(data):
        mask = legacy_aes(feedback.to_bytes(16, "big"), False)
        plain.extend(a ^ b for a, b in zip(data[complete:], mask))
    return bytes(plain)


def legacy_file_blocks(packed, expected_hash: str):
    packed.seek(0)
    magic = packed.read(8)
    long_sizes = magic == b"LD_C_PLM"
    header_size = 74 if long_sizes else 62
    header = magic + packed.read(header_size - 8)
    if len(header) != header_size or magic not in (b"KD_C_PLM", b"LD_C_PLM"):
        raise BridgeError("旧版传输包头不完整。")
    size_format = "<iqqq" if long_sizes else "<iiii"
    block_size, compressed_size, original_size, position = struct.unpack_from(size_format, header, 8)
    metadata = 36 if long_sizes else 24
    _, _, count, mode, crypto, encryption, file_type, status = struct.unpack_from("<IIiBHBBB", header, metadata)
    if not (0 < block_size <= 16 * 1024 * 1024 and 0 < original_size <= MAX_BYTES
            and position == original_size and count == (original_size + block_size - 1) // block_size):
        raise BridgeError("旧版传输包的大小或分块信息无效。")
    if (mode, crypto, encryption, file_type) != (1, 0, 1, 1) or status not in (0, 1):
        raise BridgeError("此旧版传输包的压缩或加密方式尚未支持。")
    digest = header[-20:]
    if any(digest) and digest.hex().upper() != expected_hash:
        raise BridgeError("传输包与当前文档校验值不一致。")
    actual_size = os.fstat(packed.fileno()).st_size
    # Older writers count an entire block header but store only its size field.
    if compressed_size not in (actual_size, actual_size + count * (28 if long_sizes else 20)):
        raise BridgeError("旧版传输包长度与包头不一致。")
    for index in range(count):
        length_bytes = packed.read(4)
        if len(length_bytes) != 4:
            raise BridgeError("旧版传输包分块不完整。")
        length = struct.unpack("<i", length_bytes)[0]
        if not 0 < length <= block_size + block_size // 1000 + 1024:
            raise BridgeError("旧版传输包的分块长度无效。")
        encrypted = packed.read(length)
        if len(encrypted) != length:
            raise BridgeError("旧版传输包分块不完整。")
        expected_size = min(block_size, original_size - index * block_size)
        try:
            inflater = zlib.decompressobj()
            plain = inflater.decompress(decode_legacy_block(encrypted), expected_size + 1)
        except zlib.error:
            raise BridgeError("旧版传输包解压失败。") from None
        if len(plain) != expected_size or not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
            raise BridgeError("旧版传输包解压后的分块长度不一致。")
        yield plain
    if packed.read(1):
        raise BridgeError("旧版传输包存在多余数据。")


def validate_document(path: Path, extension: str):
    """Check the selected document type without extracting or opening its content."""
    if extension == ".pdf":
        with path.open("rb") as source:
            if not source.read(8).startswith(b"%PDF-"):
                raise BridgeError("服务器返回的文件不是 PDF。")
        return
    if extension == ".ppt":
        try:
            with olefile.OleFileIO(str(path)) as doc:
                if doc.get_type("PowerPoint Document") != olefile.STGTY_STREAM:
                    raise BridgeError("文件缺少 PPT 演示文稿数据。")
        except (OSError, ValueError, struct.error):
            raise BridgeError("服务器返回的 PPT 文件结构不完整。") from None
        return
    if extension not in {".zip", ".xlsx", ".pptx"}:
        raise BridgeError("当前版本支持 PDF、ZIP、XLSX、PPT 和 PPTX 文档。")
    try:
        with zipfile.ZipFile(path) as archive:
            if extension == ".pptx":
                if not {"[Content_Types].xml", "_rels/.rels", "ppt/presentation.xml"} <= set(archive.namelist()):
                    raise BridgeError("文件缺少 PPTX 演示文稿结构。")
            elif extension == ".xlsx":
                names = set(archive.namelist())
                if not {"[Content_Types].xml", "_rels/.rels", "xl/workbook.xml"} <= names:
                    raise BridgeError("服务器返回的文件缺少 XLSX 工作簿结构。")
    except zipfile.BadZipFile:
        raise BridgeError(f"服务器返回的 {extension[1:].upper()} 文件结构不完整。") from None


def unpack_file(source: Path, target: Path, expected_hash: str, extension: str = ".pdf"):
    """Decode PLM's outer transport, preserving the original document bytes."""
    process = None
    try:
        # The raw descriptor is inherited by openssl; avoid buffered read-ahead.
        with source.open("rb", buffering=0) as packed, target.open("wb") as output:
            header = packed.read(1024)
            chunks = None
            if (extension == ".ppt" and header.startswith(OLE_MAGIC)) or header.startswith((b"%PDF-", b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
                packed.seek(0)
                decoded = packed
            elif header[:8] in (b"KD_C_PLM", b"LD_C_PLM"):
                chunks = legacy_file_blocks(packed, expected_hash)
            elif len(header) == 1024 and header[:8] == b"KD_0_PLM":
                digest = header[192:212]
                if digest.hex().upper() != expected_hash:
                    raise BridgeError("传输包与当前文档校验值不一致。")
                # This is the documented-on-wire transform in PLMCompressor:
                # AES-256-CBC(PKCS7) over gzip; key/IV derive from its SHA-1 header.
                key = (digest * 2)[:32]
                iv = digest[:16][::-1]
                process = subprocess.Popen(
                    ["/usr/bin/openssl", "enc", "-d", "-aes-256-cbc", "-K", key.hex(), "-iv", iv.hex()],
                    stdin=packed, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                decoded = gzip.GzipFile(fileobj=process.stdout)
            else:
                raise BridgeError("此文件使用尚未支持的金蝶封装格式。")
            sha = hashlib.sha1()
            total = 0
            if chunks is None:
                chunks = iter(lambda: decoded.read(1024 * 1024), b"")
            for block in chunks:
                total += len(block)
                if total > MAX_BYTES:
                    raise BridgeError("解包后的文件超过 1 GB 限制。")
                sha.update(block)
                output.write(block)
            if process and process.wait(timeout=10) != 0:
                raise BridgeError("传输包解码失败。")
            if sha.hexdigest().upper() != expected_hash:
                raise BridgeError("还原的文件校验失败，请重新下载。")
        validate_document(target, extension)
    finally:
        if process:
            if process.poll() is None:
                process.kill()
            process.communicate()


class Client:
    def __init__(self, link: str):
        self.stage = "读取下载链接"
        self.q = parse_link(link)
        # All destinations are explicitly restricted to this company's services.
        # A long-running GUI app can inherit a defunct local proxy at launch;
        # do not route these company requests through ambient proxy settings.
        tls = ssl.create_default_context(cafile=certifi.where())
        self.opener = build_opener(ProxyHandler({}), NoRedirect, HTTPSHandler(context=tls))

    def api(self, service: str, method: str, parameters: list):
        allowed = {("WarehouseBusinessService", "GetTask"),
                   ("CallbackService", "Callback")}
        if (service, method) not in allowed:
            raise BridgeError("不支持此服务器操作。")
        url = API_ROOT + "Kingdee.K3.PLM.WebApi.ServiceFacade.ServicesStub." + service + "." + method + ".common.kdsvc"
        body = compact({"format": 1, "useragent": "ApiClient", "rid": str(uuid.uuid4()),
                        "parameters": compact(parameters),
                        "timestamp": dt.datetime.now().astimezone().isoformat(), "v": "1.0"})
        cookies = "; ".join(k + "=" + self.q[v] for k, v in (
            ("ASP.NET_SessionId", "SessionId"), ("UserToken", "UserToken"),
            ("kdservice-sessionid", "KDServiceSessionId")))
        request = Request(url, data=body.encode("utf-8"), headers={"Content-Type": "application/json", "Cookie": cookies})
        with self.opener.open(request, timeout=40) as response:
            data = response.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise BridgeError("服务器返回的任务过大。")
        text = data.decode("utf-8-sig")
        if text.startswith("response_error:") or "ctx == null" in text:
            raise BridgeError("服务器拒绝了请求，请重新登录或重新点击浏览文档。")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

    def context(self, token: str) -> str:
        q = self.q
        ctx = {k: q.get(k, "") for k in ("SessionId", "AWSELB", "UserId", "UserToken", "AcctID", "ExeType", "LoginUrl", "TimeStamp", "KDServiceSessionId", "PLMCommand", "CtxKey")}
        ctx.update(OrignalInput=q["_input"], Identity=f"{q['SessionId']}\n{q.get('AcctID', '')}\n{q.get('LoginType', '1')}",
                   IsClientCommand=False, PLMData={**q["_task"], "TokenKey": token},
                   LanguageId=int(q.get("LanguageId", "2052")), IsMultiOrg=q.get("IsMultiOrg", "true").lower() == "true",
                   ClientType=int(q.get("ClientType", "16")), LoginType=int(q.get("LoginType", "1")),
                   Signature=q.get("Sign", ""), LoginParam={"Action": 0, "BillParam": {}, "Console": ""})
        return compact(ctx)

    def warehouse(self, root: str, command: str, file_id: str, token: str):
        if root.rstrip("/") not in WAREHOUSE_ROOTS or command not in {"GetHash", "GetLength", "Download"}:
            raise BridgeError("电子仓地址或下载操作不在支持范围。")
        token_value, sep, link = token.rpartition("$-$")
        if not sep:
            token_value, link = token, ""
        headers = {"CTX": encoded(self.context(token)), "token": token_value, "link": link,
                   "FileID": encoded(file_id), "Cache-Control": "no-store"}
        return self.opener.open(Request(root.rstrip("/") + "/" + command, data=b"", headers=headers), timeout=35)

    def callback(self, success: bool, message: str = "", data=None):
        result = {"ReturnCode": "1" if success else "0", "Message": message, "ReturnData": compact(data) if data is not None else message}
        return self.api("CallbackService", "Callback", [self.q["CtxKey"], encoded(compact(result))])

    def task(self) -> dict:
        task = self.api("WarehouseBusinessService", "GetTask", [self.q["_task"]["TaskId"]])
        if not isinstance(task, dict) or not task:
            raise BridgeError("下载任务已过期，请在网页重新发起下载。")
        return task

    def download(self, destination: Path = DESTINATION) -> Path:
        self.stage = "读取下载任务"
        task = self.task()
        self.stage = "解析下载任务"
        try:
            file_id = str(uuid.UUID(task["FileId"]))
        except (ValueError, TypeError, AttributeError):
            raise BridgeError("下载任务的目标文件编号无效，请重新点击浏览文档。") from None
        data = json.loads(json.loads(task["DownDicData"])["DataStructs"])
        files = data.get("CadDataStructs", [])
        document = select_file_record(files, file_id)
        return self.download_file(destination, task["FileName"], task.get("FileHash"), task["TokenKey"], document, data)

    def download_file(self, destination, name, expected_hash, token, document, data):
        if not isinstance(name, str) or not name or any(c in name for c in "/\\") or any(ord(c) < 32 for c in name) or name.startswith("."):
            raise BridgeError("下载任务的文件名无效。")
        extension = Path(name).suffix.lower()
        if extension not in SUPPORTED_EXTENSIONS:
            raise BridgeError("当前版本支持 PDF、ZIP、XLSX、PPT 和 PPTX 文档。")
        file_id = document["Id"]
        uuid.UUID(file_id)  # Validate identity while retaining the warehouse's spelling.
        roots = []
        for value in (document.get("WarehouseInfo") or {}, data, *(data.get("WareHouseParams") or [])):
            for key in ("InnerUrl", "WarehouseUrl", "OuterUrl"):
                root = (value.get(key) or "").rstrip("/")
                if root in WAREHOUSE_ROOTS and root not in roots:
                    roots.append(root)
        if not roots:
            raise BridgeError("任务中未提供支持的电子仓地址。")
        expected_hash = (expected_hash or "").upper()
        if not re.fullmatch(r"[0-9A-F]{40}", expected_hash):
            raise BridgeError("任务缺少文件完整性校验值。")
        self.stage = "创建下载目录"
        destination.mkdir(parents=True, exist_ok=True)
        error = None
        error_stage = self.stage
        for root in roots:
            try:
                self.stage = "读取文件校验信息"
                with self.warehouse(root, "GetHash", file_id, token) as response:
                    remote_hash = response.read(1024).decode("utf-8-sig").strip().upper()
                if not re.fullmatch(r"[0-9A-F]{40}", remote_hash):
                    raise BridgeError("电子仓未返回有效的传输包校验值。")
                self.stage = "读取文件大小"
                with self.warehouse(root, "GetLength", file_id, token) as response:
                    expected_size = int(response.read(128).decode("utf-8-sig").strip())
                if not 0 < expected_size <= MAX_BYTES:
                    raise BridgeError("文件大小不在支持范围（1 GB 以内）。")
                fd, temp_name = tempfile.mkstemp(prefix=".k3cloud-", suffix=".part", dir=destination)
                temp = Path(temp_name)
                decoded = None
                try:
                    self.stage = "下载文件"
                    sha = hashlib.sha1()
                    total = 0
                    with os.fdopen(fd, "wb") as out, self.warehouse(root, "Download", file_id, token) as response:
                        while block := response.read(1024 * 1024):
                            total += len(block)
                            if total > expected_size:
                                raise BridgeError("下载数据超过服务器声明的大小。")
                            sha.update(block)
                            out.write(block)
                    if total != expected_size or sha.hexdigest().upper() != remote_hash:
                        raise BridgeError("下载文件校验失败，请重试。")
                    decoded_fd, decoded_name = tempfile.mkstemp(prefix=".k3cloud-", suffix=extension + ".part", dir=destination)
                    os.close(decoded_fd)
                    decoded = Path(decoded_name)
                    self.stage = "解包并校验文件"
                    unpack_file(temp, decoded, expected_hash, extension)
                    # Publish atomically into an unused filename.
                    target = destination / name
                    self.stage = "保存文件"
                    counter = 1
                    while True:
                        try:
                            publish_file(decoded, target)
                            break
                        except FileExistsError:
                            target = destination / f"{Path(name).stem} ({counter}){Path(name).suffix}"
                            counter += 1
                        except OSError as exc:
                            raise BridgeError(failure_message(exc, self.stage)) from exc
                    return target
                finally:
                    temp.unlink(missing_ok=True)
                    if decoded:
                        decoded.unlink(missing_ok=True)
            except BridgeError:
                # A reachable server returned a definite file/format failure;
                # trying another address would obscure it with network errors.
                raise
            except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
                # Keep the first address's network error if fallback also fails.
                if error is None:
                    error, error_stage = exc, self.stage
        self.stage = error_stage
        raise BridgeError(failure_message(error, self.stage)) from error

    def batch(self, destination):
        self.stage = "读取批量任务"
        task = self.task()
        token = task.get("TokenKey")
        if not isinstance(token, str) or not token:
            raise BridgeError("批量任务缺少下载令牌，请重新发起下载。")
        data = json.loads(task["DataStructs"])
        files = data["CadDataStructs"]
        if not isinstance(files, list) or not files or any(not isinstance(f, dict) for f in files):
            raise BridgeError("批量任务缺少有效的文档清单。")
        self.stage = "识别已选文档"
        if any("IsRoot" in f for f in files):
            selected = [f for f in files if str(f.get("IsRoot")).strip().lower() in {"true", "1"}]
            if selected:
                files = selected
            elif task.get("FileId"):
                try:
                    target = str(uuid.UUID(task["FileId"]))
                except (ValueError, TypeError, AttributeError):
                    raise BridgeError("任务文件编号无效，请单独勾选目标文件并点击“浏览文档”。") from None
                files = [select_file_record(files, target)]
            elif len(files) == 1 and getattr(self, "interactive", False):
                name = files[0].get("FileName")
                if not isinstance(name, str) or not name or not name.isprintable() or len(name) > 255:
                    raise BridgeError("无法确认文件名，请单独勾选目标文件并点击“浏览文档”。")
                print(compact({"confirm": name}), flush=True)
                if sys.stdin.readline(8).strip() != "yes":
                    raise BridgeError("已取消下载，请在网页核对勾选的文档。")
            else:
                raise BridgeError(f"任务返回 {len(files)} 条记录，无法区分所选文件和关联文件。请只勾选一份并点击“浏览文档”。")
        paths, failures = [], []
        for index, document in enumerate(files, 1):
            self.stage = "解析批量文档"
            try:
                name = document["FileName"]
                if isinstance(name, str) and name.lower().endswith(".pdf"):
                    for settings in (self.q["_task"], task):
                        check_pdf_watermark(settings, document["Id"])
                path = self.download_file(destination, name, document.get("FileHash"), token, document, data)
                paths.append(str(path))
            except Exception as exc:
                record_failure(exc, self.stage)
                failures.append(f"第 {index} 项：{failure_message(exc, self.stage)}")
        summary = f"已保存 {len(paths)}/{len(files)} 份"
        message = summary if not failures else summary + "。共失败 " + str(len(failures)) + " 份。首次失败：" + failures[0]
        return {"ok": not failures, "paths": paths, "message": message}

    def run(self, destination=None):
        destination = destination or DESTINATION
        command = self.q["PLMCommand"]
        data = None
        if command in {"Directory_NoBiz_Selection", "Directory_Selection"}:
            self.stage = "确认下载目录"
            destination.mkdir(parents=True, exist_ok=True)
            data = {"Directory": str(destination)}
            if command == "Directory_Selection":
                if str(self.task().get("SingleFolder")).lower() not in {"true", "1"}:
                    raise BridgeError("此目录任务要求读取本地文件清单，超出了下载文档的范围。")
                stat = destination.stat()
                def timestamp(value):
                    return dt.datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
                data = [{"Id": str(uuid.uuid4()), "Name": destination.name, "Path": str(destination.parent),
                         "LastWriteTime": timestamp(stat.st_mtime), "CreationTime": timestamp(stat.st_birthtime),
                         "Thumbnail": "", "ParentId": "", "Size": "", "FileHash": "", "IsDirectory": "1"}]
            self.stage = "向网页确认目录"
            self.callback(True, data=data)
            return {"ok": True, "directory": True, "message": "保存位置已确认为下载/K3Cloud。请回到金蝶网页，再点击“请选择文件夹”继续下载。"}
        if command == "Download_Files":
            result = self.batch(destination)
            data = {"CheckoutPath": str(destination)} if result["paths"] else {}
        else:
            path = str(self.download(destination))
            result = {"ok": True, "path": path, "paths": [path], "message": ""}
        try:
            self.callback(result["ok"], "" if result["ok"] else result["message"], data)
        except Exception:
            result["warning"] = "网页未确认结果，等待窗口可能需要手动关闭。"
        return result


def main():
    os.umask(0o077)
    client = None
    try:
        interactive = sys.argv[1:] == ["--interactive"]
        link = sys.stdin.readline(32770).strip() if interactive else sys.stdin.read(32769).strip()
        client = Client(link)
        client.interactive = interactive
        result = client.run()
        print(compact(result), flush=True)
        return 0 if result["ok"] else 1
    except Exception as exc:
        stage = client.stage if client else "读取下载链接"
        message = failure_message(exc, stage)
        record_failure(exc, stage)
        if client and stage != "向网页确认目录":
            try:
                client.callback(False, message)
            except Exception:
                pass
        print(compact({"ok": False, "message": message}), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
