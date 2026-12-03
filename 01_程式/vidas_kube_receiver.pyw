"""VIDAS KUBE FTP interface utility (BCI Connect 063182-04)."""
from __future__ import annotations

import ftplib
import hashlib
import json
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import xml.etree.ElementTree as ET
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tkinter import messagebox, ttk


APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
DATA_DIR = APP_DIR.parent / "資料"
INBOX = DATA_DIR / "結果"
PENDING = DATA_DIR / "待送檢驗要求"
SENT = DATA_DIR / "已送出"
UNCONFIRMED = DATA_DIR / "待確認"
CONFIRMED = DATA_DIR / "待封存"
LOG_PATH = DATA_DIR / "連線紀錄.log"
JSONL_PATH = DATA_DIR / "結果資料.jsonl"
ASSAY_CATALOG_PATH = RESOURCE_DIR / "assay_catalog.json"
POLL_SECONDS = 30
RESULT_RECHECKS_PER_POLL = 5


def tag(element: ET.Element | None, name: str) -> ET.Element | None:
    return None if element is None else element.find(f"{{*}}{name}")


def value(element: ET.Element, name: str, default: str = "") -> str:
    child = tag(element, name)
    return (child.text or "").strip() if child is not None else default


def descendant_value(element: ET.Element, name: str) -> str:
    if element is None:
        return ""
    child = next((e for e in element.iter() if e.tag.rsplit("}", 1)[-1] == name and (e.text or "").strip()), None)
    if child is not None:
        return (child.text or "").strip()
    child = next((e for e in element.iter() if e.tag.rsplit("}", 1)[-1] == name), None)
    if child is None:
        return ""
    nested = next((e for e in child.iter() if e is not child and (e.text or "").strip()), None)
    return (nested.text or "").strip() if nested is not None else ""


def parse_result(xml_bytes: bytes, filename: str) -> dict:
    root = ET.fromstring(xml_bytes)
    parent_map = {child: parent for parent in root.iter() for child in parent}
    header = tag(root, "header")
    message: dict = {
        "received_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "filename": filename,
        "header": {k: value(header, k) for k in ("senderName", "dateTime", "instrumentName", "serialNumber", "processingIdentifier")} if header is not None else {},
        "specimens": [],
    }
    # Classic AI messages use aiMessage/requestResult/testOrder.
    request_orders = [e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "testOrder"]
    if request_orders:
        for test_order in request_orders:
            specimen = tag(test_order, "specimen")
            sid = value(specimen, "specimenIdentifier") or value(specimen, "specimenID")
            test_node = tag(test_order, "test") or test_order
            universal = tag(test_node, "universalIdentifier") or tag(test_node, "universalTestID")
            result = tag(test_node, "result") or tag(test_node, "testResult")
            request_result = parent_map.get(test_order)
            patient_scope = request_result if request_result is not None else test_order
            patient = next((e for e in patient_scope.iter() if e.tag.rsplit("}", 1)[-1] in ("patientInformation", "patient")), None)
            test_data = {
                "test_identifier": value(universal, "testIdentifier") or value(universal, "code"),
                "test_name": value(universal, "testName") or value(universal, "name"),
                "dilution": value(test_node, "dilution"),
                "value": value(result, "value"),
                "unit": value(result, "unit"),
                "abnormal_flags": value(result, "abnormalFlags"),
                "result_status": value(result, "resultStatus"),
                "operator": value(result, "operatorName"),
                "result_datetime": value(result, "resultDateTime"),
            }
            # Newer BCI result XML nests values inside result/commonPart/simple structures.
            if result is not None and not test_data["value"]:
                for sub in result.iter():
                    if sub.tag.rsplit("}", 1)[-1] == "value" and (sub.text or "").strip():
                        test_data["value"] = sub.text.strip(); break
                if not test_data["test_name"]:
                    test_data["test_name"] = next(((x.text or "").strip() for x in result.iter() if x.tag.rsplit("}", 1)[-1] == "name" and x.text), "")
            message["specimens"].append({"specimen_id": sid, "patient_id": value(patient, "patientIdentifier"), "tests": [test_data]})
    else:
        # Newer BCI schema groups results by specimenResult.
        for group in (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "specimenResult"):
            specimen = tag(group, "specimen")
            if specimen is None:
                continue
            sid = value(specimen, "specimenIdentifier") or value(specimen, "specimenID")
            specimen_data = {"specimen_id": sid, "patient_id": descendant_value(group, "patientIdentifier"), "tests": []}
            for result in (e for e in group.iter() if e.tag.rsplit("}", 1)[-1] == "result"):
                order = next((e for e in result.iter() if e.tag.rsplit("}", 1)[-1] == "modifiedTestOrder"), None)
                universal = next((e for e in order.iter() if e.tag.rsplit("}", 1)[-1] == "universalTestID"), None) if order is not None else None
                assay = next((e for e in universal.iter() if e.tag.rsplit("}", 1)[-1] == "test"), None) if universal is not None else None
                result_values = [((e.text or "").strip()) for e in result.iter() if e.tag.rsplit("}", 1)[-1] in ("value", "num1") and (e.text or "").strip()]
                interpretation = descendant_value(result, "interpretation")
                result_value = " | ".join(result_values)
                if interpretation and interpretation not in result_values:
                    result_value = f"{result_value} | {interpretation}" if result_value else interpretation
                specimen_data["tests"].append({
                    "test_identifier": value(assay, "code"),
                    "test_name": value(assay, "name"),
                    "dilution": value(order, "dilution"),
                    "value": result_value,
                    "unit": descendant_value(result, "unit"),
                    "abnormal_flags": descendant_value(result, "resultFlags"),
                    "result_status": descendant_value(result, "resultStatus"),
                    "operator": descendant_value(result, "operatorName"),
                    "result_datetime": descendant_value(result, "resultDateTime") or descendant_value(result, "completedDateTime"),
                })
            if specimen_data["tests"] or sid:
                message["specimens"].append(specimen_data)
    message["xml"] = xml_bytes.decode("utf-8", errors="replace")
    return message


def validate_request(xml_bytes: bytes, filename: str) -> None:
    """Check LIS request fields against the VIDAS KUBE 063182-04 manual."""
    try:
        root = ET.fromstring(xml_bytes)
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise ValueError(f"{filename}：XML 格式錯誤（{exc}）") from exc
    if root.tag.rsplit("}", 1)[-1] != "lisMessage":
        raise ValueError(f"{filename}：根元素必須是 <lisMessage>。")
    try:
        catalog = json.loads(ASSAY_CATALOG_PATH.read_text(encoding="utf-8"))["assays"]
    except (OSError, KeyError, json.JSONDecodeError) as exc:
        raise ValueError(f"無法讀取 VIDAS assay code 清單：{exc}") from exc

    header = tag(root, "header")
    if header is not None:
        processing = value(header, "processingIdentifier")
        if processing and processing not in {"P", "Q", "T", "D"}:
            raise ValueError(f"{filename}：processingIdentifier 僅可為 P、Q、T 或 D。")
        sender = value(header, "senderName")
        if len(sender) > 20:
            raise ValueError(f"{filename}：senderName 不可超過 20 字元。")
        version = value(header, "version")
        if version and version != "1394-97":
            raise ValueError(f"{filename}：version 必須為 1394-97。")

    orders = [e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "testOrder"]
    if not orders:
        raise ValueError(f"{filename}：至少要有一個 <testOrder>。")
    for index, order in enumerate(orders, 1):
        specimen = tag(order, "specimen")
        specimen_id = value(specimen, "specimenIdentifier")
        if not specimen_id:
            raise ValueError(f"{filename}：第 {index} 筆檢驗要求缺少必要欄位 specimenIdentifier。")
        if len(specimen_id) > 17:
            raise ValueError(f"{filename}：specimenIdentifier 最多 17 字元（第 {index} 筆）。")

        tests = [e for e in list(order) if e.tag.rsplit("}", 1)[-1] == "test"]
        if not tests:
            raise ValueError(f"{filename}：第 {index} 筆檢驗要求缺少 test assay 項目。")
        for assay_index, test in enumerate(tests, 1):
            universal = tag(test, "universalIdentifier")
            test_id = value(universal, "testIdentifier")
            item = f"第 {index} 筆檢驗要求的第 {assay_index} 個 assay"
            if not test_id:
                raise ValueError(f"{filename}：{item}缺少必要欄位 testIdentifier。")
            if len(test_id) > 4:
                raise ValueError(f"{filename}：{item}的 testIdentifier 最多 4 字元。")
            assay = catalog.get(test_id)
            if assay is None:
                raise ValueError(f"{filename}：assay code「{test_id}」不在 VIDAS_Protocols 清單中；請核對 code 或更新 assay_catalog.json。")

            action = value(test, "actionCode")
            if action and action != "N":
                raise ValueError(f"{filename}：{item}的 actionCode 若提供，值必須為 N。")
            dilution = value(universal, "dilution")
            if dilution:
                parts = dilution.split("/")
                if len(parts) not in (1, 2) or any(not part.isdigit() or not 1 <= int(part) <= 999 for part in parts):
                    raise ValueError(f"{filename}：{item}的 dilution 必須為 1–999 的整數，或 x/y（x、y 皆為 1–999）。")
                if len(parts) == 2 and int(parts[0]) > int(parts[1]):
                    raise ValueError(f"{filename}：{item}的 dilution 為 x/y 時，x 不可大於 y。")
            if assay["mode"] in {"qualitative", "dual"} and dilution not in ("", "1"):
                raise ValueError(f"{filename}：assay {test_id}（{assay['name']}）為定性／雙試條項目，dilution 僅可省略或設為 1。")

    for patient in (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "patientInformation"):
        for field, maximum in (("patientIdentifier", 17), ("lastName", 40), ("location", 40)):
            text = value(patient, field)
            if len(text) > maximum:
                raise ValueError(f"{filename}：{field} 不可超過 {maximum} 字元。")
        sex = value(patient, "sex")
        if sex and sex not in {"U", "M", "F"}:
            raise ValueError(f"{filename}：sex 僅可為 U、M 或 F。")
        birthdate = value(patient, "birthdate")
        if birthdate and (len(birthdate) != 8 or not birthdate.isdigit()):
            raise ValueError(f"{filename}：birthdate 格式須為 yyyyMMdd。")

    for specimen in (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "specimen"):
        for field, maximum in (("specimenType", 40),):
            if len(value(specimen, field)) > maximum:
                raise ValueError(f"{filename}：{field} 不可超過 {maximum} 字元。")
    for comment in (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "comment"):
        if len(value(comment, "text")) > 280:
            raise ValueError(f"{filename}：comment 文字不可超過 280 字元。")


def ftp_connect(host: str, port: int, username: str, password: str, passive: bool) -> ftplib.FTP:
    ftp = ftplib.FTP()
    ftp.connect(host, port, timeout=15)
    ftp.login(username, password)
    ftp.set_pasv(passive)
    ftp.voidcmd("TYPE I")
    return ftp


def unique_name(name: str) -> str:
    safe = Path(name.replace("\\", "/")).name
    if not safe or safe in (".", ".."):
        raise ValueError("FTP 伺服器回傳無效檔名")
    return safe


def write_atomically(path: Path, content: bytes, *, mtime_ns: int | None = None) -> tuple[int, int, int]:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if mtime_ns is not None:
            os.utime(temporary, ns=(mtime_ns, mtime_ns))
        # Cache the file we published, even if another program replaces it immediately.
        stat = temporary.stat()
        temporary.replace(path)
        return stat.st_ino, stat.st_size, stat.st_mtime_ns
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


@contextmanager
def storage_lock():
    # Closing the handle releases the lock even if the process exits.
    with (DATA_DIR / ".receiver.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


class Receiver:
    def __init__(self, settings: dict, events: queue.Queue[str], stop: threading.Event):
        self.settings, self.events, self.stop = settings, events, stop
        self.index_signature = None
        self.bad_local_results: set[str] = set()
        self.last_rechecked_result = ""
        self.notified_jobs: set[Path] = set()
        for folder in (INBOX, PENDING, SENT, UNCONFIRMED, CONFIRMED):
            folder.mkdir(parents=True, exist_ok=True)

    def log(self, text: str) -> None:
        self.events.put(text)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {text}\n")

    def run(self) -> None:
        self.recover_result_index()
        while not self.stop.is_set():
            ftp = None
            try:
                s = self.settings
                self.log("正在連線至 KUBE／BCI Connect…")
                ftp = ftp_connect(s["host"], s["port"], s["username"], s["password"], s["passive"])
                self.log("FTP 連線成功，開始檢查結果與待送檢驗要求。")
                while not self.stop.is_set():
                    self.retrieve_results(ftp)
                    self.send_requests(ftp)
                    self.stop.wait(s["poll_seconds"])
            except (*ftplib.all_errors, ValueError) as exc:
                self.log(f"連線或傳輸錯誤：{exc}；5 秒後重試。")
            finally:
                if ftp is not None:
                    try: ftp.quit()
                    except ftplib.all_errors: pass
            if not self.stop.is_set(): self.stop.wait(5)
        self.log("連線已停止。")

    def retrieve_results(self, ftp: ftplib.FTP) -> None:
        try:
            names = ftp.nlst("/upload")
        except ftplib.error_perm as exc:
            if not str(exc).startswith("550"):
                raise
            names = []
        result_names = {}
        for raw_name in names:
            try:
                name = unique_name(raw_name)
            except ValueError as exc:
                self.log(f"已略過結果檔名：{exc}。")
                continue
            if not name.lower().endswith(".xml"):
                continue
            result_names[name] = INBOX / name
        cached = sorted(name for name, local in result_names.items()
                        if local.exists() and name not in self.bad_local_results)
        cached_names = set(cached)
        start = bisect_right(cached, self.last_rechecked_result)
        recheck = (cached[start:] + cached[:start])[:RESULT_RECHECKS_PER_POLL]
        fresh = [name for name in result_names if name not in cached_names]
        for name in fresh + recheck:
            if name in cached_names:
                self.last_rechecked_result = name
            local = result_names[name]
            content = BytesIO()
            try:
                ftp.retrbinary(f"RETR /upload/{name}", content.write)
            except ftplib.error_perm as exc:
                if not str(exc).startswith("550"):
                    raise
                self.log(f"無法下載結果 {name}：{exc}；後續輪詢再試。")
                continue
            try:
                xml = content.getvalue()
                # Keep a broken remote XML eligible for retry if the instrument corrects it.
                ET.fromstring(xml)
                with storage_lock():
                    if local.exists():
                        old_stat = local.stat()
                        old_content = local.read_bytes()
                        if old_content == xml:
                            continue
                        try:
                            ET.fromstring(old_content)
                        except (ET.ParseError, LookupError, ValueError):
                            pass
                        else:
                            digest = hashlib.sha256(old_content).hexdigest()
                            previous = INBOX / "歷史版本" / digest / name
                            if not previous.exists():
                                previous.parent.mkdir(parents=True, exist_ok=True)
                                write_atomically(previous, old_content, mtime_ns=old_stat.st_mtime_ns)
                    write_atomically(local, xml)
            except (ET.ParseError, LookupError, ValueError, OSError) as exc:
                self.log(f"無法儲存結果 {name}：{exc}；後續輪詢再試。")
        self.recover_result_index()

    def recover_result_index(self) -> None:
        try:
            self.index_local_results()
        except OSError as exc:
            self.log(f"無法更新結果索引：{exc}；已保留原始 XML，下一輪重試。")

    def index_local_results(self) -> None:
        added = []
        with storage_lock():
            result_paths = [*INBOX.iterdir(), *(INBOX / "歷史版本").glob("*/*")]
            signatures = [
                (path, file_signature(path))
                for path in result_paths if path.suffix.lower() == ".xml"
            ]
            raw_files = tuple(sorted(signatures, key=lambda item: (
                item[1][2] if item[1] is not None else 0, item[0].parent == INBOX, item[0],
            )))
            index_file = file_signature(JSONL_PATH)
            # An unchanged poll only stats files. A failed commit keeps the old signature.
            if self.index_signature == (index_file, raw_files):
                return
            records = {}
            repair = False
            retry = False
            if index_file is not None:
                with JSONL_PATH.open("rb") as index:
                    for line in index:
                        if not line.strip():
                            continue
                        try:
                            record = json.loads(line)
                            name = record["filename"]
                            if not isinstance(name, str) or not name:
                                raise ValueError("缺少結果檔名")
                        except (UnicodeError, ValueError, KeyError, TypeError):
                            repair = True
                            continue
                        key = (name, str(record.get("xml", "")))
                        if key in records:
                            repair = True
                            continue
                        records[key] = record
            for path, _ in raw_files:
                try:
                    content = path.read_bytes()
                    key = (path.name, content.decode("utf-8", errors="replace"))
                    if key in records:
                        self.bad_local_results.discard(path.name)
                        continue
                    record = parse_result(content, path.name)
                    record["received_at"] = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
                except (ET.ParseError, LookupError, ValueError, OSError) as exc:
                    retry |= isinstance(exc, OSError)
                    self.bad_local_results.add(path.name)
                    self.log(f"無法建立結果索引 {path.name}：{exc}；下一輪重試。")
                    continue
                self.bad_local_results.discard(path.name)
                records[key] = record
                added.append(record)
            if repair or added:
                lines = (json.dumps(record, ensure_ascii=False) + "\n" for record in records.values())
                index_file = write_atomically(JSONL_PATH, "".join(lines).encode("utf-8"))
            self.index_signature = None if retry else (index_file, raw_files)
        if repair:
            self.log("已整理損壞或重複的結果索引列，並從可用的原始 XML 補建。")
        for parsed in added:
            count = sum(len(x["tests"]) for x in parsed["specimens"])
            self.log(f"已接收 {parsed['filename']}（{len(parsed['specimens'])} 個檢體，{count} 筆檢驗結果）。")

    def archive_request(self, job: Path) -> None:
        try:
            original = next(job.iterdir(), None)
            if original is not None:
                target = SENT / original.name
                if target.exists():
                    target = SENT / f"{original.stem}_{job.name}{original.suffix}"
                if target.exists():
                    raise FileExistsError(f"封存目標已存在：{target.name}")
                original.rename(target)
                self.log(f"已封存 FTP 上傳成功的檢驗要求 {original.name}。")
            job.rmdir()
        except OSError as exc:
            self.log(f"FTP 已回覆上傳成功，暫時無法封存 {job.name}：{exc}；下一輪只重試封存。")

    def send_requests(self, ftp: ftplib.FTP) -> None:
        with storage_lock():
            for job in CONFIRMED.glob("request-*"):
                self.archive_request(job)
            for job in UNCONFIRMED.glob("request-*"):
                original = next(job.iterdir(), None)
                if original is not None and job not in self.notified_jobs:
                    self.log(f"檢驗要求 {original.name} 待確認；請核對 FTP 與儀器紀錄後再處理。")
                    self.notified_jobs.add(job)

        for path in sorted(PENDING.glob("*.xml")):
            try:
                content = path.read_bytes()
                validate_request(content, path.name)
            except (OSError, ValueError) as exc:
                self.log(f"檢驗要求未送出：{exc}")
                continue

            # Move the only queued copy out of the automatic-send directory before FTP.
            with storage_lock():
                earlier = (job / path.name for folder in (UNCONFIRMED, CONFIRMED) for job in folder.glob("request-*"))
                if any(previous.exists() for previous in earlier):
                    self.log(f"檢驗要求 {path.name} 有同名檔案待確認或封存，暫停上傳。")
                    continue
                if not path.exists():
                    continue
                job = Path(tempfile.mkdtemp(dir=UNCONFIRMED, prefix="request-"))
                staged = job / path.name
                try:
                    path.rename(staged)
                except OSError as exc:
                    job.rmdir()
                    self.log(f"無法暫存檢驗要求 {path.name}：{exc}；下一輪重試。")
                    continue

            try:
                if staged.read_bytes() != content:
                    self.log(f"檢驗要求 {path.name} 在驗證後被更動，尚未上傳；請檢查待確認檔案。")
                    continue
                ftp.storbinary(f"STOR /download/{path.name}", BytesIO(content))
            except ftplib.all_errors as exc:
                self.log(f"檢驗要求 {path.name} 送出結果待確認：{exc}。")
                raise

            # A crash before this rename leaves the request pending manual confirmation.
            try:
                with storage_lock():
                    delivered = job.rename(CONFIRMED / job.name)
                    self.archive_request(delivered)
            except OSError as exc:
                self.log(f"FTP 已回覆 {path.name} 上傳成功，但無法更新本機狀態：{exc}；請檢查待確認檔案。")


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("VIDAS KUBE")
        root.geometry("1080x740"); root.minsize(820, 600); root.configure(bg="#f4f7fb")
        self.events: queue.Queue[str] = queue.Queue(); self.stop = threading.Event(); self.worker = None
        self.settings = None
        self.status = tk.StringVar(value="尚未連線")
        self.report_signature = None
        self.next_report_refresh = 0.0
        style = ttk.Style(); style.theme_use("clam")
        style.configure("TFrame", background="#f4f7fb")
        style.configure("Card.TFrame", background="white")
        style.configure("TLabel", background="white", foreground="#26354a", font=("Microsoft JhengHei UI", 10))
        style.configure("Status.TLabel", background="white", foreground="#53647a", font=("Microsoft JhengHei UI", 10, "bold"))
        style.configure("Count.TLabel", background="white", foreground="#53647a", font=("Microsoft JhengHei UI", 10))
        style.configure("Title.TLabel", background="#f4f7fb", foreground="#172b4d", font=("Microsoft JhengHei UI", 16, "bold"))
        style.configure("TButton", font=("Microsoft JhengHei UI", 10), padding=(12, 8), borderwidth=0)
        style.configure("Accent.TButton", background="#176b54", foreground="white")
        style.map("Accent.TButton", background=[("active", "#10553f"), ("disabled", "#b8c8c1")])
        style.configure("Treeview", background="white", fieldbackground="white", foreground="#26354a", font=("Microsoft JhengHei UI", 10), rowheight=34, borderwidth=0)
        style.map("Treeview", background=[("selected", "#dceee8")], foreground=[("selected", "#173c32")])
        style.configure("Treeview.Heading", background="#edf2f7", foreground="#42536a", font=("Microsoft JhengHei UI", 10, "bold"), padding=(10, 11), relief="flat")
        style.map("Treeview.Heading", background=[("active", "#e3eaf2")])
        style.configure("TNotebook", background="#f4f7fb", borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", background="#e9eef4", foreground="#53647a", font=("Microsoft JhengHei UI", 10, "bold"), padding=(16, 10))
        style.map("TNotebook.Tab", background=[("selected", "white")], foreground=[("selected", "#176b54")])
        outer = ttk.Frame(root, padding=(22, 18)); outer.pack(fill="both", expand=True)
        toolbar = ttk.Frame(outer); toolbar.pack(fill="x", pady=(0, 14))
        self.settings_button = ttk.Button(toolbar, text="連線設定", command=self.open_settings)
        self.settings_button.pack(side="right", padx=(8, 0))
        self.start = ttk.Button(toolbar, text="開始連線", style="Accent.TButton", command=self.begin)
        self.start.pack(side="right", padx=(8, 0))
        self.stop_button = ttk.Button(toolbar, text="停止", command=self.end, state="disabled")
        self.stop_button.pack(side="right")
        status = ttk.Frame(outer, style="Card.TFrame", padding=(16, 13)); status.pack(fill="x", pady=(0, 14))
        ttk.Label(status, text="連線狀態", style="Status.TLabel").pack(side="left")
        ttk.Label(status, textvariable=self.status, style="Status.TLabel").pack(side="left", padx=(12, 0))
        tabs = ttk.Notebook(outer); tabs.pack(fill="both", expand=True)
        report_tab = ttk.Frame(tabs, padding=14); log_tab = ttk.Frame(tabs, padding=14)
        tabs.add(report_tab, text="檢體報告"); tabs.add(log_tab, text="連線紀錄")
        report_tab.columnconfigure(0, weight=1); report_tab.rowconfigure(1, weight=1)
        report_bar = ttk.Frame(report_tab, style="Card.TFrame", padding=(4, 2, 4, 12)); report_bar.grid(row=0, column=0, sticky="ew")
        self.report_count = tk.StringVar(value="尚無報告資料")
        ttk.Label(report_bar, textvariable=self.report_count, style="Count.TLabel").pack(side="left")
        ttk.Button(report_bar, text="重新整理", command=self.refresh_reports).pack(side="right")
        table_frame = ttk.Frame(report_tab, style="Card.TFrame", padding=1); table_frame.grid(row=1, column=0, sticky="nsew")
        table_frame.columnconfigure(0, weight=1); table_frame.rowconfigure(0, weight=1)
        columns = ("specimen", "patient", "item", "value", "status", "received")
        self.report_table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        headings = {"specimen": "檢體條碼號", "patient": "病歷號", "item": "報告項目", "value": "數值", "status": "狀態／旗標", "received": "接收時間"}
        widths = {"specimen": 170, "patient": 150, "item": 230, "value": 210, "status": 140, "received": 160}
        for column in columns:
            self.report_table.heading(column, text=headings[column])
            self.report_table.column(column, width=widths[column], minwidth=90, anchor="w")
        self.report_table.grid(row=0, column=0, sticky="nsew")
        self.report_table.tag_configure("alternate", background="#f7f9fc")
        yscroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.report_table.yview)
        yscroll.grid(row=0, column=1, sticky="ns"); self.report_table.configure(yscrollcommand=yscroll.set)
        xscroll = ttk.Scrollbar(report_tab, orient="horizontal", command=self.report_table.xview)
        xscroll.grid(row=2, column=0, sticky="ew"); self.report_table.configure(xscrollcommand=xscroll.set)
        log_tab.columnconfigure(0, weight=1); log_tab.rowconfigure(0, weight=1)
        self.log = tk.Text(log_tab, height=10, wrap="word", bg="white", fg="#35445b", relief="flat", padx=14, pady=12, font=("Microsoft JhengHei UI", 10), state="disabled")
        self.log.grid(row=0, column=0, sticky="nsew")
        logscroll = ttk.Scrollbar(log_tab, orient="vertical", command=self.log.yview)
        logscroll.grid(row=0, column=1, sticky="ns"); self.log.configure(yscrollcommand=logscroll.set)
        self.refresh_reports()
        self.root.after(150, self.poll); root.protocol("WM_DELETE_WINDOW", self.close)

    def begin(self):
        if self.settings is None:
            self.open_settings()
            return
        self.stop.clear(); self.start.configure(state="disabled"); self.stop_button.configure(state="normal"); self.settings_button.configure(state="disabled"); self.status.set("連線中…")
        self.worker = threading.Thread(target=Receiver(self.settings, self.events, self.stop).run, daemon=True); self.worker.start()

    def open_settings(self):
        if self.worker and self.worker.is_alive() and not self.stop.is_set():
            messagebox.showinfo("連線設定", "請先停止連線，再修改設定。", parent=self.root)
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("連線設定")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.configure(bg="#f3f6fa")
        body = ttk.Frame(dialog, padding=20); body.pack(fill="both", expand=True)
        ttk.Label(body, text="KUBE／BCI Connect", style="Title.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 14))
        settings = self.settings or {}
        values = {
            "host": tk.StringVar(value=settings.get("host", "")),
            "port": tk.StringVar(value=settings.get("port", 21)),
            "username": tk.StringVar(value=settings.get("username", "")),
            "password": tk.StringVar(value=settings.get("password", "")),
            "interval": tk.StringVar(value=settings.get("poll_seconds", POLL_SECONDS)),
            "passive": tk.BooleanVar(value=settings.get("passive", True)),
        }
        fields = [("KUBE／BCI Connect IP 位址", "host"), ("FTP 埠號", "port"), ("FTP 帳號", "username"), ("FTP 密碼", "password"), ("檢查間隔（秒）", "interval")]
        for index, (label, key) in enumerate(fields, 1):
            ttk.Label(body, text=label).grid(row=index * 2 - 1, column=0, columnspan=2, sticky="w", pady=(0, 3))
            ttk.Entry(body, textvariable=values[key], width=38, show="*" if key == "password" else "").grid(row=index * 2, column=0, columnspan=2, sticky="ew", pady=(0, 9))
        ttk.Checkbutton(body, text="使用被動模式（PASV，建議）", variable=values["passive"]).grid(row=11, column=0, columnspan=2, sticky="w", pady=(0, 12))

        def save_settings():
            try:
                host = values["host"].get().strip()
                username = values["username"].get().strip()
                port, interval = int(values["port"].get()), int(values["interval"].get())
                password = values["password"].get()
                if not host or not username or not password:
                    raise ValueError("請填寫 IP 位址、FTP 帳號與密碼。")
                if not 1 <= port <= 65535 or not 10 <= interval <= 3600:
                    raise ValueError("埠號須為 1–65535，檢查間隔須為 10–3600 秒。")
            except ValueError as exc:
                messagebox.showerror("設定有誤", str(exc), parent=dialog)
                return
            self.settings = {
                "host": host, "port": port, "username": username, "password": password,
                "poll_seconds": interval, "passive": values["passive"].get(),
            }
            dialog.destroy()

        buttons = ttk.Frame(body); buttons.grid(row=12, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="儲存設定", command=save_settings).pack(side="right")
        body.columnconfigure(0, weight=1)
        dialog.grab_set()
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)

    def end(self):
        self.stop.set(); self.status.set("正在停止…"); self.stop_button.configure(state="disabled")

    def poll(self):
        while True:
            try: line = self.events.get_nowait()
            except queue.Empty: break
            if line.startswith("FTP 連線成功"):
                self.status.set("連線中"); self.start.configure(state="disabled"); self.stop_button.configure(state="normal")
            if line == "連線已停止。":
                self.status.set("已停止"); self.start.configure(state="normal"); self.stop_button.configure(state="disabled"); self.settings_button.configure(state="normal")
            self.log.configure(state="normal"); self.log.insert("end", line + "\n"); self.log.see("end"); self.log.configure(state="disabled")
            if line.startswith("已接收 "):
                self.report_signature = None
                self.refresh_reports()
        if time.monotonic() >= self.next_report_refresh:
            self.refresh_reports()
            self.next_report_refresh = time.monotonic() + 2
        self.root.after(150, self.poll)

    def refresh_reports(self):
        try:
            stat = JSONL_PATH.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        if signature == self.report_signature:
            return
        self.report_signature = signature
        self.report_table.delete(*self.report_table.get_children())
        count = 0
        if signature is not None:
            try:
                messages = [json.loads(line) for line in JSONL_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
                rows = []
                for message in messages:
                    received = str(message.get("received_at", "")).replace("T", " ")[:19]
                    for specimen in message.get("specimens", []):
                        specimen_id = specimen.get("specimen_id") or "（未提供）"
                        patient_id = specimen.get("patient_id") or "（未提供）"
                        for test in specimen.get("tests", []):
                            item = test.get("test_name") or test.get("test_identifier") or "（未提供）"
                            code = test.get("test_identifier", "")
                            if code and code not in item:
                                item = f"{item} ({code})"
                            result = test.get("value") or "（無數值）"
                            unit = test.get("unit", "")
                            if unit:
                                result = f"{result} {unit}"
                            status = " / ".join(x for x in (test.get("result_status", ""), test.get("abnormal_flags", "")) if x) or "-"
                            rows.append((specimen_id, patient_id, item, result, status, received or "-"))
                for row_index, row in enumerate(reversed(rows[-5000:])):
                    self.report_table.insert("", "end", values=row, tags=("alternate",) if row_index % 2 else ())
                count = len(rows)
            except (OSError, ValueError, TypeError) as exc:
                self.report_count.set(f"讀取結果失敗：{exc}")
                return
        self.report_count.set(f"共 {count} 筆報告" if count else "尚無報告資料")

    def close(self):
        self.stop.set(); self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk(); App(root); root.mainloop()

