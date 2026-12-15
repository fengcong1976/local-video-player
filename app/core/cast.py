# -*- coding: utf-8 -*-
"""投屏到智能电视：局域网 DLNA 发现、视频推流控制与本地文件流服务。

全部使用 Python 标准库实现，不依赖第三方包：
- SSDP 组播 + 全网段单播两路搜索：部分电视（休眠中、开启了无线隔离）不响应
  组播，但对发到自己 1900 端口的单播探测会应答，两路一起搜覆盖面最大。
- 读取设备描述文件，找出 AVTransport 控制地址（容错解析，适配各家电视）。
- 通过 UPnP AVTransport 把视频地址推给电视播放，支持播放/暂停/停止与
  真实状态轮询（电视端被遥控器停止或断连都能感知）。
- 本地文件通过内置 HTTP 服务（支持 Range 断点）提供给电视拉流，可拖进度。
"""
from __future__ import annotations

import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse

from PySide6.QtCore import QObject, Signal

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
AVT_NS = "urn:schemas-upnp-org:service:AVTransport:1"
SEARCH_TARGETS = (
    "urn:schemas-upnp-org:device:MediaRenderer:1",
    "urn:schemas-upnp-org:service:AVTransport:1",
    "upnp:rootdevice",
    "ssdp:all",
)
DESCRIPTION_TIMEOUT = 3.0
SOAP_TIMEOUT = 5.0

_CONTENT_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
    ".mkv": "video/x-matroska", ".mov": "video/quicktime", ".avi": "video/x-msvideo",
    ".ts": "video/mp2t", ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv",
}


def local_ip() -> str:
    """取本机在局域网的 IPv4 地址（默认路由出口），失败时返回空串。"""
    for probe in ("223.5.5.5", "114.114.114.114", "8.8.8.8"):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect((probe, 80))
                address = sock.getsockname()[0]
            finally:
                sock.close()
        except OSError:
            continue
        if address and not address.startswith("127."):
            return address
    try:
        address = socket.gethostbyname(socket.gethostname())
    except OSError:
        return ""
    return "" if address.startswith("127.") else address


def _header(data: bytes, name: str) -> str:
    for line in data.decode("utf-8", "ignore").splitlines()[1:]:
        key, sep, value = line.partition(":")
        if sep and key.strip().lower() == name:
            return value.strip()
    return ""


def first_tag(xml: str, tag: str) -> str:
    """大小写不敏感地取第一个 <tag>文本</tag>（允许命名空间前缀）。"""
    pattern = (r"<\s*(?:[\w.-]+:)?(?:" + tag + r")\s*>([\s\S]*?)"
               r"<\s*/\s*(?:[\w.-]+:)?(?:" + tag + r")\s*>")
    m = re.search(pattern, xml, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _parse_device(location: str, xml: str) -> dict | None:
    """从描述文件里找出 AVTransport 服务的控制地址。"""
    control = ""
    for block in re.findall(r"<\s*service\s*>([\s\S]*?)<\s*/\s*service\s*>", xml, re.I):
        stype = first_tag(block, "serviceType")
        curl = first_tag(block, "controlURL")
        if stype and "AVTRANSPORT" in stype.upper() and curl:
            control = curl.strip()
            break
    if not control:
        return None
    name = first_tag(xml, "friendlyName") or "电视"
    url_base = first_tag(xml, "URLBase")
    base = url_base if url_base.startswith("http") else location
    host = urlparse(base)
    if not control.lower().startswith("http"):
        path = control if control.startswith("/") else "/" + control
        control = f"{host.scheme}://{host.netloc}{path}"
    if not control.startswith("http"):
        return None
    return {"name": name, "control": control, "location": location}


class CastManager(QObject):
    """投屏管理器：发现、连接、控制、状态轮询。信号均在主线程可安全连接。"""

    devices_found = Signal(list)      # [{id, name}]
    cast_result = Signal(dict)        # {ok, id, name}
    cast_state = Signal(str)          # PLAYING / PAUSED_PLAYBACK
    cast_ended = Signal(str)          # stopped / noplay / lost

    def __init__(self, parent=None):
        super().__init__(parent)
        self._devices: dict[str, dict] = {}
        self._by_location: dict[str, str] = {}
        self._pending: set[str] = set()
        self._scan_stop = threading.Event()
        self._scan_thread: threading.Thread | None = None
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._current: dict | None = None      # {"id","name","control"}
        self._last_state = ""
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._server_port = 0
        self._served_path: str | None = None

    # ---------------- 设备发现 ----------------
    def start_discovery(self) -> None:
        if self._scan_thread and self._scan_thread.is_alive():
            return
        self._scan_stop.clear()
        with self._lock:
            self._devices.clear()
            self._by_location.clear()
            self._pending.clear()
        self._scan_thread = threading.Thread(
            target=self._scan_loop, name="cast-scan", daemon=True)
        self._scan_thread.start()

    def stop_discovery(self) -> None:
        self._scan_stop.set()

    def _scan_loop(self) -> None:
        addr = local_ip()
        if not addr:
            self.devices_found.emit([])
            return
        parts = addr.split(".")
        prefix = ".".join(parts[:3])
        self_ip = int(parts[3]) if len(parts) == 4 else 0
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.4)
        try:
            sock.bind((addr, 0))        # 绑定到局域网网卡，避免组播走错出口
        except OSError:
            pass
        probe = (
            "M-SEARCH * HTTP/1.1\r\n"
            f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
            'MAN: "ssdp:discover"\r\n'
            "MX: 2\r\n"
            f"ST: {SEARCH_TARGETS[0]}\r\n\r\n"
        ).encode("ascii")
        wave_deadline = 0.0
        sweep_deadline = 0.0
        try:
            while not self._scan_stop.is_set():
                now = time.monotonic()
                if now >= wave_deadline:
                    wave_deadline = now + 2.5
                    for target in SEARCH_TARGETS:
                        message = (
                            "M-SEARCH * HTTP/1.1\r\n"
                            f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                            'MAN: "ssdp:discover"\r\n'
                            "MX: 2\r\n"
                            f"ST: {target}\r\n\r\n"
                        )
                        for _ in range(2):
                            try:
                                sock.sendto(message.encode("ascii"), (SSDP_ADDR, SSDP_PORT))
                            except OSError:
                                pass
                if now >= sweep_deadline:
                    sweep_deadline = now + 5.0
                    for n in range(1, 255):
                        if n == self_ip:
                            continue
                        try:
                            sock.sendto(probe, (f"{prefix}.{n}", SSDP_PORT))
                        except OSError:
                            break
                try:
                    data, _ = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._handle_response(data)
        finally:
            sock.close()

    def _handle_response(self, data: bytes) -> None:
        location = _header(data, "location")
        if not location.startswith("http"):
            return
        usn = _header(data, "usn") or location
        with self._lock:
            mapped = self._by_location.get(location)
            if mapped is not None and mapped != usn:
                return
            device = self._devices.get(usn)
            if device is None:
                device = {"id": usn, "name": "", "control": ""}
                self._devices[usn] = device
                self._by_location[location] = usn
            if device["control"] or usn in self._pending:
                return
            self._pending.add(usn)
        threading.Thread(target=self._fetch_device, args=(location, usn),
                         daemon=True).start()

    def _fetch_device(self, location: str, usn: str) -> None:
        device = None
        try:
            request = urllib.request.Request(
                location, headers={"User-Agent": "Windows/10.0 UPnP/1.1 LocalVideoPlayer/1.0"})
            with urllib.request.urlopen(request, timeout=DESCRIPTION_TIMEOUT) as response:
                xml = response.read(1_000_000).decode("utf-8", "ignore")
            device = _parse_device(location, xml)
        except (OSError, ValueError):
            device = None
        with self._lock:
            self._pending.discard(usn)
            target = self._devices.get(usn)
            if target is None:
                return
            if device is None:
                target["failed"] = True
                return
            target["name"] = device["name"]
            target["control"] = device["control"]
        self._emit_devices()

    def _emit_devices(self) -> None:
        with self._lock:
            devices = [
                {"id": d["id"], "name": d["name"]}
                for d in self._devices.values() if d["control"]
            ]
        self.devices_found.emit(devices)

    # ---------------- 连接与控制 ----------------
    def connect_device(self, device_id: str, local_path: str, title: str) -> None:
        """把当前视频投到指定电视。网络操作在工作线程执行，结果经信号回主线程。"""
        threading.Thread(target=self._connect_work, args=(device_id, local_path, title),
                         name="cast-conn", daemon=True).start()

    def _connect_work(self, device_id: str, local_path: str, title: str) -> None:
        with self._lock:
            device = self._devices.get(device_id)
            info = dict(device) if device else None
        if not info or not info.get("control"):
            self.cast_result.emit({"ok": False, "id": device_id, "name": ""})
            return
        try:
            url = self._serve_local(local_path)
        except OSError as exc:
            print(f"[cast] 本地文件服务失败: {exc}")
            self.cast_result.emit({"ok": False, "id": device_id, "name": info["name"]})
            return
        ok = self._set_uri(info["control"], url, title or "本地视频播放器")
        if ok:
            ok = self._action(info["control"], "Play")
        if ok:
            self._current = {"id": info["id"], "name": info["name"],
                             "control": info["control"]}
            self._last_state = ""
            self._start_poll()
        else:
            self._current = None
            self._stop_poll()
        self.cast_result.emit({"ok": ok, "id": info["id"], "name": info["name"]})

    def control(self, cmd: str) -> None:
        device = self._current
        if not device:
            return

        def work():
            control = device["control"]
            if cmd == "play":
                self._action(control, "Play")
            elif cmd == "pause":
                self._action(control, "Pause")
            elif cmd == "stop":
                self._stop_poll()
                self._current = None
                self._action(control, "Stop")
                self._release_server()

        threading.Thread(target=work, name="cast-ctrl", daemon=True).start()

    def shutdown(self) -> None:
        self._scan_stop.set()
        self._stop_poll()
        self._current = None
        self._release_server()

    # ---------------- 状态轮询 ----------------
    def _start_poll(self) -> None:
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._poll_stop.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="cast-poll", daemon=True)
        self._poll_thread.start()

    def _stop_poll(self) -> None:
        self._poll_stop.set()

    def _poll_loop(self) -> None:
        saw_active = False
        bad = 0
        while not self._poll_stop.is_set() and self._current:
            control = self._current["control"]
            state = self._transport_state(control)
            if state is None:
                bad += 1
                if bad >= (3 if saw_active else 5):
                    self._end_cast("lost")
                    return
            else:
                bad = 0
                if state in ("PLAYING", "PAUSED_PLAYBACK"):
                    saw_active = True
                    if state != self._last_state:
                        self._last_state = state
                        self.cast_state.emit(state)
                elif state == "STOPPED":
                    if saw_active:
                        self._end_cast("stopped")
                        return
                    bad += 1
                    if bad >= 4:
                        self._end_cast("noplay")
                        return
                elif not saw_active:
                    bad += 1
                    if bad >= 6:
                        self._end_cast("noplay")
                        return
            time.sleep(2.5)

    def _end_cast(self, reason: str) -> None:
        self._stop_poll()
        self._current = None
        self._release_server()
        self.cast_ended.emit(reason)

    # ---------------- SOAP ----------------
    def _soap(self, control_url: str, action: str, body: str,
              timeout: float = SOAP_TIMEOUT) -> tuple[int, str]:
        envelope = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{action} xmlns:u="{AVT_NS}">{body}</u:{action}>'
            "</s:Body></s:Envelope>"
        )
        request = urllib.request.Request(
            control_url,
            data=envelope.encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPACTION": f'"{AVT_NS}#{action}"',
                "Connection": "close",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read(16384).decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(2048).decode("utf-8", "ignore")
            except OSError:
                detail = ""
            return exc.code, detail
        except OSError as exc:
            return 0, str(exc)

    def _action(self, control: str, action: str) -> bool:
        body = "<InstanceID>0</InstanceID>"
        if action == "Play":
            body += "<Speed>1</Speed>"
        status, _ = self._soap(control, action, body)
        return status == 200

    def _set_uri(self, control: str, url: str, title: str) -> bool:
        escaped_url = (url.replace("&", "&amp;").replace("<", "&lt;")
                       .replace(">", "&gt;").replace('"', "&quot;"))
        escaped_title = (title.replace("&", "&amp;").replace("<", "&lt;")
                         .replace(">", "&gt;").replace('"', "&quot;"))
        didl = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item id="0" parentID="-1" restricted="1">'
            f"<dc:title>{escaped_title}</dc:title>"
            "<upnp:class>object.item.videoItem</upnp:class>"
            "</item></DIDL-Lite>"
        )
        meta = (didl.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))
        body = ("<InstanceID>0</InstanceID>"
                f"<CurrentURI>{escaped_url}</CurrentURI>"
                f"<CurrentURIMetaData>{meta}</CurrentURIMetaData>")
        status, _ = self._soap(control, "SetAVTransportURI", body)
        if status != 200:                    # 有些电视正在播别的内容时会拒绝
            self._action(control, "Stop")
            status, _ = self._soap(control, "SetAVTransportURI", body)
        return status == 200

    def _transport_state(self, control: str) -> str | None:
        body = f'<u:GetTransportInfo xmlns:u="{AVT_NS}"><InstanceID>0</InstanceID></u:GetTransportInfo>'
        status, text = self._soap(control, "GetTransportInfo", body, timeout=4.0)
        if status != 200:
            return None
        m = re.search(r"<CurrentTransportState>\s*([\s\S]*?)\s*</CurrentTransportState>", text)
        state = m.group(1).strip() if m else ""
        return state or None

    # ---------------- 本地文件服务 ----------------
    def _serve_local(self, file_path: str) -> str:
        if not os.path.isfile(file_path):
            raise OSError("文件不存在")
        self._served_path = os.path.abspath(file_path)
        ip = local_ip()
        if not ip:
            raise OSError("没有可用的局域网地址")
        if self._server is None:
            manager = self
            server_cls = ThreadingHTTPServer

            class Handler(BaseHTTPRequestHandler):
                def do_HEAD(self) -> None:
                    manager._handle_range(self, head_only=True)

                def do_GET(self) -> None:
                    manager._handle_range(self, head_only=False)

                def log_message(self, *args) -> None:
                    pass

            self._server = server_cls(("0.0.0.0", 0), Handler)
            self._server.daemon_threads = True
            self._server_port = self._server.server_address[1]
            threading.Thread(target=self._server.serve_forever,
                             name="cast-file", daemon=True).start()
        name = quote(os.path.basename(self._served_path))
        return f"http://{ip}:{self._server_port}/f/{name}"

    def _handle_range(self, handler: BaseHTTPRequestHandler, head_only: bool) -> None:
        path = handler.path.split("?", 1)[0]
        if path != "/f" and not path.startswith("/f/"):
            handler.send_error(404)
            return
        file_path = self._served_path
        if not file_path or not os.path.isfile(file_path):
            handler.send_error(503)
            return
        size = os.path.getsize(file_path)
        ext = os.path.splitext(file_path)[1].lower().lstrip(".")
        content_type = _CONTENT_TYPES.get(ext, "application/octet-stream")
        match = re.match(r"bytes=(\d*)-(\d*)", handler.headers.get("Range", "") or "")
        start, end = 0, size - 1
        partial = False
        if match:
            if match.group(1):
                start = int(match.group(1))
            if match.group(2):
                end = int(match.group(2))
            else:
                end = min(start + 4 * 1024 * 1024 - 1, size - 1)
            end = min(end, size - 1)
            partial = True
        if start >= size:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{size}")
            handler.end_headers()
            return
        handler.send_response(206 if partial else 200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Connection", "close")
        if partial:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            handler.send_header("Content-Length", str(end - start + 1))
        else:
            handler.send_header("Content-Length", str(size))
        handler.end_headers()
        if head_only:
            return
        try:
            with open(file_path, "rb") as fh:
                fh.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = fh.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    handler.wfile.write(chunk)
        except OSError:
            pass

    def _release_server(self) -> None:
        self._served_path = None
