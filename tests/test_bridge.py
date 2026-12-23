import base64
import copy
import gzip
import hashlib
import io
import json
import struct
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from bridge import BridgeError, Client, NoRedirect, parse_link, unpack_file, failure_message, record_failure, publish_file

PDF = b"%PDF-1.4\nverified sample\n%%EOF\n"
SHA = hashlib.sha1(PDF).hexdigest().upper()
FILE_ID = "11111111-1111-4111-8111-111111111111"
PARAMS = {"LoginUrl": "http://k3cloud.seeed.cc:9000/K3Cloud/", "PLMCommand": "Browser_Document",
          "SessionId": "session01234567", "UserToken": "token0123456789", "KDServiceSessionId": "kdsvc0123456789",
          "CtxKey": "context01234567", "PLMData": "{TaskId:'22222222-2222-4222-8222-222222222222'}"}
LINK = "k3cloud://k3cloud.seeed.cc:9000/K3Cloud/ClientBin/K3CloudClient/KingdeePLMOyster.manifest?" + urlencode(PARAMS)
TASK = {"FileName": "example.pdf", "FileId": FILE_ID, "FileHash": SHA, "TokenKey": "file-token",
        "DownDicData": json.dumps({"DataStructs": json.dumps({"CadDataStructs": [{"Id": FILE_ID, "WarehouseInfo": {"InnerUrl": "http://192.168.1.88/CloudPLMWarehouse"}}]})})}


def sample_archive(workbook=False):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        if workbook:
            archive.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
            archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
            archive.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Test" sheetId="1" r:id="rId1"/></sheets></workbook>')
            archive.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
            archive.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1"><v>42</v></c></row></sheetData></worksheet>')
        else:
            archive.writestr("报告/sample.pdf", PDF)
    return output.getvalue()


def gzip_transport(document):
    digest = hashlib.sha1(document).digest()
    header = bytearray(1024)
    header[:8], header[192:212] = b"KD_0_PLM", digest
    encrypted = subprocess.run(["/usr/bin/openssl", "enc", "-aes-256-cbc", "-K", (digest * 2)[:32].hex(), "-iv", digest[:16][::-1].hex()], input=gzip.compress(document), capture_output=True, check=True).stdout
    return header + encrypted


class FakeClient(Client):
    def __init__(self):
        super().__init__(LINK)
        self.document = PDF
        self.transfer_hash = SHA
        self.task_value = copy.deepcopy(TASK)
    def task(self):
        return self.task_value
    def warehouse(self, root, command, file_id, token):
        return io.BytesIO({"GetHash": self.transfer_hash.encode(), "GetLength": str(len(self.document)).encode(), "Download": self.document}[command])

    def set_files(self, files):
        self.task_value["DownDicData"] = json.dumps({"DataStructs": json.dumps({"CadDataStructs": files})})

    def set_document(self, name, content, wrap=False):
        self.task_value.update(FileName=name, FileHash=hashlib.sha1(content).hexdigest().upper())
        self.document = gzip_transport(content) if wrap else content
        self.transfer_hash = hashlib.sha1(self.document).hexdigest().upper()


class BridgeTests(unittest.TestCase):
    def test_zip_and_xlsx_direct_and_plm_transports_preserve_document_bytes(self):
        for extension in (".zip", ".xlsx"):
            content = sample_archive(extension == ".xlsx")
            for wrap in (False, True):
                with self.subTest(extension=extension, wrap=wrap), tempfile.TemporaryDirectory() as folder:
                    client = FakeClient()
                    client.set_document("测试报告" + extension, content, wrap)
                    result = client.download(Path(folder))
                    self.assertEqual(result.name, "测试报告" + extension)
                    self.assertEqual(result.read_bytes(), content)
                    self.assertEqual(list(Path(folder).iterdir()), [result])
                    with zipfile.ZipFile(result) as archive:
                        self.assertIsNone(archive.testzip())

    def test_archive_collision_keeps_original_extension_and_user_content(self):
        for extension in (".zip", ".XLSX"):
            with self.subTest(extension=extension), tempfile.TemporaryDirectory() as folder:
                client = FakeClient()
                content = sample_archive(extension == ".XLSX")
                client.set_document("报告" + extension, content)
                existing = Path(folder) / ("报告" + extension)
                existing.write_bytes(b"existing user content")
                result = client.download(Path(folder))
                self.assertEqual(result.name, "报告 (1)" + extension)
                self.assertEqual(result.read_bytes(), content)
                self.assertEqual(existing.read_bytes(), b"existing user content")

    def test_invalid_archive_or_wrong_document_type_is_not_published(self):
        samples = [("broken.zip", b"PK\x03\x04truncated"),
                   ("wrong.xlsx", sample_archive()),
                   ("wrong.zip", PDF), ("wrong.pdf", sample_archive(True))]
        for name, content in samples:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                client = FakeClient()
                client.set_document(name, content)
                with self.assertRaises(BridgeError):
                    client.download(Path(folder))
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_archive_original_hash_mismatch_is_not_published(self):
        for extension in (".zip", ".xlsx"):
            with self.subTest(extension=extension), tempfile.TemporaryDirectory() as folder:
                client = FakeClient()
                client.set_document("report" + extension, sample_archive(extension == ".xlsx"))
                client.task_value["FileHash"] = "0" * 40
                with self.assertRaisesRegex(BridgeError, "校验失败"):
                    client.download(Path(folder))
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_unsupported_and_unsafe_names_rejected_before_network(self):
        for name in ("program.app", "report.xlsx.exe", "../report.zip", "dir\\report.xlsx", ".hidden.zip", "bad\x00.xlsx"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                client = FakeClient()
                client.task_value["FileName"] = name
                with patch.object(client, "warehouse") as calls, self.assertRaises(BridgeError):
                    client.download(Path(folder))
                calls.assert_not_called()

    def test_atomic_publication_preserves_existing_destination_and_source(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / "verified.part", Path(folder) / "saved.pdf"
            source.write_bytes(PDF)
            target.write_bytes(b"existing user content")
            with self.assertRaises(FileExistsError):
                publish_file(source, target)
            self.assertEqual(source.read_bytes(), PDF)
            self.assertEqual(target.read_bytes(), b"existing user content")
            target.unlink()
            publish_file(source, target)
            self.assertFalse(source.exists())
            self.assertEqual(target.read_bytes(), PDF)

    def test_save_failure_cleans_up_without_retrying_another_warehouse(self):
        client = FakeClient()
        client.set_files([{"Id": FILE_ID, "WarehouseInfo": {
            "InnerUrl": "http://192.168.1.88/CloudPLMWarehouse",
            "OuterUrl": "http://plmdoc.seeed.cc:9005/cloudplmwarehouse"}}])
        with tempfile.TemporaryDirectory() as folder, \
                patch("bridge.publish_file", side_effect=PermissionError(13, "denied")), \
                patch.object(client, "warehouse", wraps=client.warehouse) as calls:
            with self.assertRaisesRegex(BridgeError, "保存文件.*权限"):
                client.download(Path(folder))
            self.assertEqual(len(calls.call_args_list), 3)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_fallback_network_error_does_not_hide_file_error(self):
        client = FakeClient()
        inner = "http://192.168.1.88/CloudPLMWarehouse"
        client.set_files([{"Id": FILE_ID, "WarehouseInfo": {
            "InnerUrl": inner, "OuterUrl": "http://plmdoc.seeed.cc:9005/cloudplmwarehouse"}}])
        def response(root, command, file_id, token):
            if root == inner:
                return io.BytesIO(b"")
            raise URLError("unresolvable fallback")
        with tempfile.TemporaryDirectory() as folder, patch.object(client, "warehouse", side_effect=response):
            with self.assertRaisesRegex(BridgeError, "未返回有效.*校验值"):
                client.download(Path(folder))

    def test_legacy_32_and_64_bit_multi_block_transport(self):
        fixtures = Path(__file__).parent / "fixtures"
        pdf = (fixtures / "legacy.pdf.txt").read_bytes()
        digest = hashlib.sha1(pdf).hexdigest().upper()
        for name in ("legacy32.hex", "legacy64.hex"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                source, target = Path(folder) / "transport", Path(folder) / "out.pdf"
                source.write_bytes(bytes.fromhex((fixtures / name).read_text()))
                unpack_file(source, target, digest)
                self.assertEqual(target.read_bytes(), pdf)
                with self.assertRaises(BridgeError):
                    unpack_file(source, target, "0" * 40)

    def test_legacy_invalid_headers_truncated_and_corrupt_data_rejected(self):
        fixtures = Path(__file__).parent / "fixtures"
        pdf = (fixtures / "legacy.pdf.txt").read_bytes()
        digest = hashlib.sha1(pdf).hexdigest().upper()
        original = bytes.fromhex((fixtures / "legacy64.hex").read_text())
        oversized = bytearray(original)
        struct.pack_into("<q", oversized, 20, 2 ** 40)
        huge_block = bytearray(original)
        struct.pack_into("<i", huge_block, 74, 2 ** 30)
        corrupt = bytearray(original)
        corrupt[85] ^= 128
        for data in (original[:20], original[:-3], original + b"extra", oversized, huge_block, corrupt):
            with self.subTest(length=len(data)), tempfile.TemporaryDirectory() as folder:
                source, target = Path(folder) / "transport", Path(folder) / "out.pdf"
                source.write_bytes(data)
                with self.assertRaises(BridgeError):
                    unpack_file(source, target, digest)

    def test_related_records_do_not_block_the_selected_pdf(self):
        client = FakeClient()
        root = "http://192.168.1.88/CloudPLMWarehouse"
        client.set_files([
            {"Id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "FileName": "related.pdf", "WarehouseInfo": {"InnerUrl": "http://example.invalid"}},
            {"Id": FILE_ID, "FileName": "example.pdf", "WarehouseInfo": {"InnerUrl": root}},
        ])
        with tempfile.TemporaryDirectory() as folder, patch.object(client, "warehouse", wraps=client.warehouse) as calls:
            result = client.download(Path(folder))
            self.assertEqual(result.read_bytes(), PDF)
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["example.pdf"])
            self.assertEqual([c.args[1] for c in calls.call_args_list], ["GetHash", "GetLength", "Download"])
            self.assertTrue(all(c.args[0] == root and c.args[2] == FILE_ID for c in calls.call_args_list))

    def test_equivalent_uuid_formats_identify_the_same_file(self):
        identifier = "abcdef01-abcd-4abc-8abc-abcdef012345"
        variants = [identifier.upper(), "{" + identifier.upper() + "}", identifier.replace("-", "")]
        for value in variants:
            for task_id, record_id in [(identifier, value), (value, identifier)]:
                with self.subTest(task_id=task_id, record_id=record_id), tempfile.TemporaryDirectory() as folder:
                    client = FakeClient()
                    client.task_value["FileId"] = task_id
                    client.set_files([{"Id": record_id, "WarehouseInfo": {"InnerUrl": "http://192.168.1.88/CloudPLMWarehouse"}}])
                    with patch.object(client, "warehouse", wraps=client.warehouse) as calls:
                        self.assertEqual(client.download(Path(folder)).read_bytes(), PDF)
                        self.assertTrue(all(c.args[2] == record_id for c in calls.call_args_list))

    def test_missing_target_does_not_download_a_same_named_file(self):
        client = FakeClient()
        client.set_files([{"Id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "FileName": "example.pdf"}])
        with tempfile.TemporaryDirectory() as folder, patch.object(client, "warehouse") as calls:
            with self.assertRaisesRegex(BridgeError, "未找到.*目标文件"):
                client.download(Path(folder))
            calls.assert_not_called()
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_duplicate_target_records_are_not_guessed(self):
        client = FakeClient()
        client.set_files([{"Id": FILE_ID}, {"Id": "{" + FILE_ID + "}"}])
        with tempfile.TemporaryDirectory() as folder, patch.object(client, "warehouse") as calls:
            with self.assertRaisesRegex(BridgeError, "重复.*目标文件"):
                client.download(Path(folder))
            calls.assert_not_called()

    def test_empty_and_malformed_file_lists_have_specific_errors(self):
        for records in ([], None, {}, [None]):
            with self.subTest(records=records), tempfile.TemporaryDirectory() as folder:
                client = FakeClient()
                client.set_files(records)
                with patch.object(client, "warehouse") as calls:
                    with self.assertRaisesRegex(BridgeError, "文件列表"):
                        client.download(Path(folder))
                    calls.assert_not_called()

    def test_company_requests_ignore_stale_inherited_proxy(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(SHA.encode() if self.path.endswith("/GetHash") else json.dumps(TASK).encode())
            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            root = f"http://127.0.0.1:{server.server_port}"
            try:
                # Disable localhost's usual proxy exemption, so the old code fails.
                with patch.dict("os.environ", {"http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1", "no_proxy": "", "NO_PROXY": ""}), patch("urllib.request.proxy_bypass", return_value=False):
                    client = Client(LINK)
                    with patch("bridge.API_ROOT", root + "/K3Cloud/"):
                        self.assertEqual(client.task()["FileHash"], SHA)
                        client.callback(True)
                    with patch("bridge.WAREHOUSE_ROOTS", {root}):
                        with client.warehouse(root, "GetHash", FILE_ID, "file-token") as response:
                            self.assertEqual(response.read().decode(), SHA)
            finally:
                server.shutdown()
                worker.join()

    def test_error_reports_cause_without_leaking_request_data(self):
        secret = "private-session-token"
        error = URLError(ConnectionRefusedError(61, secret))
        message = failure_message(error, "读取下载任务")
        self.assertIn("拒绝连接", message)
        self.assertNotIn("重新登录", message)
        self.assertNotIn(secret, message)
        http_error = HTTPError("http://example.test/?token=" + secret, 502, secret, {}, None)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "log" / "error.json"
            record_failure(http_error, "读取下载任务", path)
            raw = path.read_text()
            self.assertNotIn(secret, raw)
            self.assertEqual(json.loads(raw)["errors"][0]["http_status"], 502)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        http_error.close()

    def test_link_bound_to_company_and_document_module(self):
        self.assertEqual(parse_link(LINK)["_task"]["TaskId"], "22222222-2222-4222-8222-222222222222")
        for bad in (LINK.replace("k3cloud.seeed.cc", "example.com", 1), LINK.replace("KingdeePLMOyster.manifest", "another.manifest"), LINK + "&SessionId=duplicate"):
            with self.assertRaises(BridgeError):
                parse_link(bad)

    def test_launch_port_independent_of_authenticated_site(self):
        for authority in ("k3cloud.seeed.cc", "k3cloud.seeed.cc:80", "k3cloud.seeed.cc:443"):
            launch = LINK.replace("k3cloud.seeed.cc:9000", authority, 1)
            self.assertEqual(parse_link(launch)["PLMCommand"], "Browser_Document")
            with self.assertRaises(BridgeError):
                parse_link(launch.replace("9000%2FK3Cloud", "8000%2FK3Cloud"))
        with self.assertRaises(BridgeError):
            parse_link(LINK.replace("://k3cloud.", "://user@k3cloud.", 1))

    def test_batch_from_link_through_callback(self):
        client = Client(LINK.replace("Browser_Document", "Download_Files"))
        other_id = "1234567812344234a234123456789012"
        payloads = {FILE_ID: PDF, other_id: sample_archive()}
        records = [{"Id": key, "FileName": name, "IsRoot": True,
                    "FileHash": hashlib.sha1(payloads[key]).hexdigest()}
                   for key, name in zip(payloads, ("设计.pdf", "附件.zip"))]
        records.insert(0, {"Id": "reference", "IsRoot": False})
        collection = {"CadDataStructs": records, "WarehouseUrl": "http://192.168.1.88/CloudPLMWarehouse"}
        task = {"DataStructs": json.dumps(collection), "TokenKey": "batch-token"}
        def warehouse(root, command, file_id, token):
            self.assertEqual(token, task["TokenKey"])
            content = payloads[file_id]
            reply = {"GetHash": hashlib.sha1(content).hexdigest().encode(),
                     "GetLength": str(len(content)).encode(), "Download": content}
            return io.BytesIO(reply[command])
        with tempfile.TemporaryDirectory() as folder, patch.object(client, "api", side_effect=[task, "OK"]) as api, patch.object(client, "warehouse", warehouse):
            result = client.run(Path(folder))
            self.assertTrue(result["ok"])
            self.assertEqual([Path(p).read_bytes() for p in result["paths"]], list(payloads.values()))
            self.assertEqual(api.call_count, 2)
            cb = json.loads(base64.b64decode(api.call_args.args[2][1]))
            self.assertEqual(cb["ReturnCode"], "1")
            self.assertEqual(json.loads(cb["ReturnData"]), {"CheckoutPath": folder})

    def test_batch_failure_preserves_completed_files_and_continues(self):
        client = FakeClient()
        client.q["PLMCommand"] = "Download_Files"
        client.q["_task"]["watermark"] = "required"
        other_id = "1234567812344234a234123456789012"
        client.q["_task"]["noWaterMarkPdfIds"] = [other_id]
        files = [{"Id": key, "FileName": "file.pdf", "FileHash": SHA} for key in (FILE_ID, other_id)]
        client.task_value = {"TokenKey": "token", "DataStructs": json.dumps(
            {"CadDataStructs": files, "WarehouseUrl": "http://192.168.1.88/CloudPLMWarehouse"})}
        with tempfile.TemporaryDirectory() as folder, patch("bridge.record_failure"), patch.object(client, "callback") as callback:
            result = client.run(Path(folder))
            self.assertFalse(result["ok"])
            self.assertIn("已保存 1/2", result["message"])
            self.assertIn("水印", result["message"])
            self.assertEqual(list(Path(folder).iterdir()), [Path(result["paths"][0])])
            callback.assert_called_once_with(False, result["message"], {"CheckoutPath": folder})

    def test_directory_handoff_without_document_task(self):
        params = {**PARAMS, "PLMCommand": "Directory_NoBiz_Selection", "PLMData": ""}
        client = Client(LINK.partition("?")[0] + "?" + urlencode(params))
        with tempfile.TemporaryDirectory() as folder, patch.object(client, "api", return_value="OK") as api:
            self.assertTrue(client.run(Path(folder))["directory"])
            api.assert_called_once()
            cb = json.loads(base64.b64decode(api.call_args.args[2][1]))
            self.assertEqual(json.loads(cb["ReturnData"]), {"Directory": folder})

    def test_other_operations_rejected(self):
        with self.assertRaises(BridgeError):
            parse_link(LINK.replace("Browser_Document", "Upload_Files"))

    def test_redirects_do_not_forward_tokens(self):
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))

    def test_arbitrary_warehouse_rejected_before_network(self):
        with self.assertRaises(BridgeError):
            Client(LINK).warehouse("http://example.com", "Download", FILE_ID, "token")

    def test_existing_file_is_preserved(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "example.pdf").write_bytes(b"existing user content")
            result = FakeClient().download(folder)
            self.assertEqual(result.name, "example (1).pdf")
            self.assertEqual(result.read_bytes(), PDF)
            self.assertEqual((folder / "example.pdf").read_bytes(), b"existing user content")
            self.assertEqual(len(list(folder.glob(".*.part"))), 0)

    def test_corrupt_transfer_is_not_published(self):
        with tempfile.TemporaryDirectory() as name:
            client = FakeClient()
            client.document = PDF + b"corrupt"
            with self.assertRaises(BridgeError):
                client.download(Path(name))
            self.assertEqual(list(Path(name).iterdir()), [])

    def test_path_traversal_is_rejected(self):
        client = FakeClient()
        client.task_value["FileName"] = "../escape.pdf"
        with tempfile.TemporaryDirectory() as name, self.assertRaises(BridgeError):
            client.download(Path(name))

    def test_plm_aes_gzip_transport(self):
        digest = bytes.fromhex(SHA)
        header = bytearray(1024)
        header[:8] = b"KD_0_PLM"
        header[192:212] = digest
        encrypted = subprocess.run(["/usr/bin/openssl", "enc", "-aes-256-cbc", "-K", (digest * 2)[:32].hex(), "-iv", digest[:16][::-1].hex()], input=gzip.compress(PDF), capture_output=True, check=True).stdout
        with tempfile.TemporaryDirectory() as name:
            source, target = Path(name) / "in.pdm", Path(name) / "out.pdf"
            source.write_bytes(header + encrypted)
            unpack_file(source, target, SHA)
            self.assertEqual(target.read_bytes(), PDF)
            with self.assertRaises(BridgeError):
                unpack_file(source, target, "0" * 40)


if __name__ == "__main__":
    unittest.main()
