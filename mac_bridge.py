"""Deliver text from the SSH tunnel as an unsent draft in a selected AI app."""
import argparse
import ctypes as c
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
from datetime import datetime
import time
from urllib.parse import parse_qs, quote, urlsplit


AX = c.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
CF = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
APPKIT = c.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
OBJC = c.CDLL("/usr/lib/libobjc.A.dylib")
REF = c.c_void_p
UTF8 = 0x08000100
CODEX_BUNDLE = "com.openai.codex"
TARGETS = {
    "codex": ("Codex", CODEX_BUNDLE),
    "antigravity": ("Antigravity", "com.google.antigravity"),
    "gemini": ("Gemini", "com.google.GeminiMacOS"),
    "vscode": ("VS Code", "com.microsoft.VSCode"),
    "claude": ("Claude", "com.anthropic.claudefordesktop"),
    "cursor": ("Cursor", "com.todesktop.230313mzl4w4u92"),
    "windsurf": ("Windsurf", "com.exafunction.windsurf"),
}


def bind(library, name, result, *arguments):
    fn = getattr(library, name)
    fn.restype = result
    fn.argtypes = arguments
    return fn


trusted = bind(AX, "AXIsProcessTrusted", c.c_bool)
make_app = bind(AX, "AXUIElementCreateApplication", REF, c.c_int)
copy_attr = bind(AX, "AXUIElementCopyAttributeValue", c.c_int, REF, REF, c.POINTER(REF))
release = bind(CF, "CFRelease", None, REF)
equal = bind(CF, "CFEqual", c.c_bool, REF, REF)
make_string = bind(CF, "CFStringCreateWithCString", REF, REF, c.c_char_p, c.c_uint32)
get_string = bind(CF, "CFStringGetCString", c.c_bool, REF, c.c_char_p, c.c_long, c.c_uint32)
type_id = bind(CF, "CFGetTypeID", c.c_ulong, REF)
string_type = bind(CF, "CFStringGetTypeID", c.c_ulong)
string_length = bind(CF, "CFStringGetLength", c.c_long, REF)
make_url = bind(CF, "CFURLCreateWithBytes", REF, REF, c.c_char_p, c.c_long, c.c_uint32, REF)
key_event = bind(AX, "CGEventCreateKeyboardEvent", REF, REF, c.c_ushort, c.c_bool)
set_flags = bind(AX, "CGEventSetFlags", None, REF, c.c_uint64)
post = bind(AX, "CGEventPost", None, c.c_uint32, REF)
objc_class = bind(OBJC, "objc_getClass", REF, c.c_char_p)
selector = bind(OBJC, "sel_registerName", REF, c.c_char_p)
message = c.CFUNCTYPE(REF, REF, REF)(("objc_msgSend", OBJC))
message_int = c.CFUNCTYPE(c.c_int, REF, REF)(("objc_msgSend", OBJC))
message_void = c.CFUNCTYPE(None, REF, REF)(("objc_msgSend", OBJC))
message_ref = c.CFUNCTYPE(REF, REF, REF, REF)(("objc_msgSend", OBJC))
message_bool = c.CFUNCTYPE(c.c_bool, REF, REF, REF)(("objc_msgSend", OBJC))
message_bytes = c.CFUNCTYPE(c.c_char_p, REF, REF)(("objc_msgSend", OBJC))


def attr(element, name):
    if not element:
        return None
    key = make_string(None, name.encode(), UTF8)
    value = REF()
    try:
        if copy_attr(element, key, c.byref(value)) == 0:
            return value.value
    finally:
        release(key)
    return None


def string_attr(element, name, max_length=16384):
    value = attr(element, name)
    if not value:
        return None
    try:
        if type_id(value) != string_type() or string_length(value) > max_length:
            return None
        buffer = c.create_string_buffer(4 * string_length(value) + 1)
        return buffer.value.decode() if get_string(value, buffer, len(buffer), UTF8) else None
    finally:
        release(value)


def bundle_id(obj):
    bundle = message(obj, selector(b"bundleIdentifier")) if obj else None
    ident = message_bytes(bundle, selector(b"UTF8String")) if bundle else None
    return ident.decode() if ident else None


def frontmost_pid(expected_bundle):
    pool = message(objc_class(b"NSAutoreleasePool"), selector(b"new"))
    try:
        workspace = message(objc_class(b"NSWorkspace"), selector(b"sharedWorkspace"))
        app = message(workspace, selector(b"frontmostApplication"))
        if bundle_id(app) == expected_bundle:
            return message_int(app, selector(b"processIdentifier"))
        return 0
    finally:
        message_void(pool, selector(b"drain"))


def available_targets():
    pool = message(objc_class(b"NSAutoreleasePool"), selector(b"new"))
    try:
        workspace = message(objc_class(b"NSWorkspace"), selector(b"sharedWorkspace"))
        found = []
        for target, (label, bundle) in TARGETS.items():
            identifier = make_string(None, bundle.encode(), UTF8)
            try:
                if message_ref(workspace, selector(b"URLForApplicationWithBundleIdentifier:"), identifier):
                    found.append({"id": target, "label": label})
            finally:
                release(identifier)
        return found
    finally:
        message_void(pool, selector(b"drain"))


def activate_running_app(bundle):
    activate = c.CFUNCTYPE(c.c_bool, REF, REF, c.c_ulong)(("objc_msgSend", OBJC))
    first = c.CFUNCTYPE(REF, REF, REF, c.c_ulong)(("objc_msgSend", OBJC))
    pool = message(objc_class(b"NSAutoreleasePool"), selector(b"new"))
    identifier = make_string(None, bundle.encode(), UTF8)
    try:
        apps = message_ref(objc_class(b"NSRunningApplication"),
                           selector(b"runningApplicationsWithBundleIdentifier:"), identifier)
        if not apps or not message_int(apps, selector(b"count")):
            return "not_running"
        app = first(apps, selector(b"objectAtIndex:"), 0)
        activate(app, selector(b"activateWithOptions:"), 2)
        return "not_frontmost"
    finally:
        release(identifier)
        message_void(pool, selector(b"drain"))


def field_description(field):
    return " ".join(
        string_attr(field, name, max_length=256) or ""
        for name in ("AXPlaceholderValue", "AXDescription", "AXTitle", "AXHelp",
                     "AXIdentifier", "AXDOMIdentifier")
    ).lower()


def focus_kind(field):
    if not field:
        return "unknown"
    role = string_attr(field, "AXRole")
    subrole = string_attr(field, "AXSubrole") or ""
    description = field_description(field)
    if ("secure" in subrole.lower() or "search" in subrole.lower()
            or any(label in description for label in ("terminal", "xterm", "console", "search", "终端", "搜索"))):
        return "other"
    if role in ("AXTextArea", "AXTextField") and any(label in description for label in (
        "composer", "prompt-textarea", "prompt input", "ask codex", "message codex",
        "ask anything", "ask or build", "ask a question", "send a message", "give codex",
        "ask gemini", "ask antigravity", "chat input", "chat-input", "message input",
        "add a follow-up", "work with codex", "do anything", "describe your goal",
        "describe your task to generate a plan", "与 codex", "使用 codex", "询问 codex",
        "发消息", "发送消息", "输入消息", "追问", "你想做什么",
    )):
        return "composer"
    if role in (None, "AXTextArea", "AXTextField", "AXWebArea", "AXGroup", "AXWindow"):
        return "unknown"
    return "other"


def focused_field(pid):
    app = make_app(pid)
    try:
        field = attr(app, "AXFocusedUIElement")
        if field and string_attr(field, "AXRole") in ("AXWebArea", "AXGroup", "AXWindow"):
            nested = attr(field, "AXFocusedUIElement")
            if nested:
                release(field)
                field = nested
        return field
    finally:
        release(app)


def post_paste(pid, bundle):
    # Allocate both events before posting either so a failure can't leave a held key.
    down, up = (key_event(None, 9, pressed) for pressed in (True, False))  # ANSI V
    try:
        if not down or not up or frontmost_pid(bundle) != pid:
            return False
        for event in (down, up):
            set_flags(event, 1 << 20)  # Command
            post(0, event)  # Use the normal keyboard route to the verified frontmost app.
        return True
    finally:
        for event in (down, up):
            if event:
                release(event)


def paste_current(text, bundle=CODEX_BUNDLE):
    subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), check=True, timeout=3)
    return paste_at_caret(bundle, text)


def paste_at_caret(bundle, text=None):
    if not trusted():
        return "permission"
    pid = frontmost_pid(bundle)
    if not pid:
        status = activate_running_app(bundle)
        if status == "not_running":
            return status
        deadline = time.monotonic() + 1
        while not pid and time.monotonic() < deadline:
            time.sleep(0.08)
            pid = frontmost_pid(bundle)
        if not pid:
            return status

    field = focused_field(pid)
    try:
        kind = focus_kind(field)
        if kind == "other":
            return "no_composer"
        # A single-line paste to the user's caret does not depend on AX naming.
        # For multiline text require the actual composer, not an unknown editor.
        if kind != "composer" and text is not None and len(text.splitlines()) > 1:
            return "multiline_focus"
        before = string_attr(field, "AXValue") if field else None
        current = focused_field(pid)
        try:
            if field and (not current or not equal(field, current)):
                return "no_composer"
            if current and not field and focus_kind(current) == "other":
                return "no_composer"
            if not post_paste(pid, bundle):
                return "not_frontmost" if frontmost_pid(bundle) != pid else "no_composer"
        finally:
            if current:
                release(current)
        if text is not None and before is not None:
            deadline = time.monotonic() + 0.9
            normalized = text.replace("\r\n", "\n")
            while time.monotonic() < deadline:
                value = string_attr(field, "AXValue")
                if value is not None and value != before and normalized in value.replace("\r\n", "\n"):
                    return "pasted"
                time.sleep(0.07)
        return "unconfirmed"
    finally:
        if field:
            release(field)


def copy_photo(jpeg):
    make_data = bind(CF, "CFDataCreate", REF, REF, c.c_char_p, c.c_long)
    write_type = c.CFUNCTYPE(c.c_bool, REF, REF, REF, REF)(("objc_msgSend", OBJC))
    pool = message(objc_class(b"NSAutoreleasePool"), selector(b"new"))
    data = make_data(None, jpeg, len(jpeg))
    jpeg_type = make_string(None, b"public.jpeg", UTF8)
    tiff_type = make_string(None, b"public.tiff", UTF8)
    photo = None
    try:
        photo = message_ref(message(objc_class(b"NSImage"), selector(b"alloc")),
                            selector(b"initWithData:"), data)
        tiff = message(photo, selector(b"TIFFRepresentation")) if photo else None
        if not tiff:
            raise ValueError("无法读取照片。")
        clipboard = message(objc_class(b"NSPasteboard"), selector(b"generalPasteboard"))
        message_int(clipboard, selector(b"clearContents"))
        if not write_type(clipboard, selector(b"setData:forType:"), tiff, tiff_type):
            raise OSError("Photo clipboard write failed")
        write_type(clipboard, selector(b"setData:forType:"), data, jpeg_type)
    finally:
        if photo:
            message_void(photo, selector(b"release"))
        for ref in (jpeg_type, tiff_type, data):
            release(ref)
        message_void(pool, selector(b"drain"))


def write_photo(jpeg, folder):
    prefix = "Pi-" + datetime.now().strftime("%Y%m%d-%H%M%S-")
    with tempfile.NamedTemporaryFile(mode="wb", dir=folder, prefix=prefix,
                                      suffix=".jpg", delete=False) as file:
        try:
            file.write(jpeg)
        except OSError:
            Path(file.name).unlink(missing_ok=True)
            raise
        return Path(file.name).name


def draft_url(text):
    url = "codex://threads/new"
    return url + "?prompt=" + quote(text, safe="") if text else url


def open_codex_draft(text, *, open_window=True):
    payload = draft_url(text).encode("ascii")
    url = make_url(None, payload, len(payload), UTF8, None)
    if not url:
        return False
    pool = message(objc_class(b"NSAutoreleasePool"), selector(b"new"))
    try:
        workspace = message(objc_class(b"NSWorkspace"), selector(b"sharedWorkspace"))
        target = message_ref(workspace, selector(b"URLForApplicationToOpenURL:"), url)
        bundle = message_ref(objc_class(b"NSBundle"), selector(b"bundleWithURL:"), target) if target else None
        if bundle_id(bundle) != CODEX_BUNDLE:
            return False
        return not open_window or bool(message_bool(workspace, selector(b"openURL:"), url))
    finally:
        message_void(pool, selector(b"drain"))
        release(url)


def deliver(text, new_chat, target="codex"):
    if new_chat:
        return "new_draft" if open_codex_draft(text) else "unavailable"
    return paste_current(text, TARGETS[target][1])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, data):
        blob = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    def authorized(self):
        if hmac.compare_digest(
            self.headers.get("Authorization", "").encode(), ("Bearer " + self.server.key).encode()
        ):
            return True
        self.reply(403, {"error": "配对已失效，请重启 Mac 上的助手。"})
        return False

    def do_GET(self):
        if self.authorized():
            if self.path == "/health":
                self.reply(200, {"ok": True, "accessibility": trusted(), "targets": available_targets()})
            else:
                self.reply(404, {"error": "未知请求。"})

    def receive_photo(self, url):
        target = parse_qs(url.query).get("target", [""])[0]
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if target not in TARGETS and target != "downloads":
                raise ValueError("请选择接收照片的位置。")
            if not 0 < length <= 8*1024*1024 or self.headers.get("Content-Type") != "image/jpeg":
                raise ValueError("请发送不超过 8 MB 的 JPEG 照片。")
            jpeg = self.rfile.read(length)
            if len(jpeg) != length or not jpeg.startswith(bytes.fromhex("ffd8ff")) or not jpeg.endswith(bytes.fromhex("ffd9")):
                raise ValueError("照片不完整，请重拍后再试。")
            if target == "downloads":
                name = write_photo(jpeg, Path.home() / "Downloads")
                self.reply(200, {"result": "photo_saved", "name": name})
                return
            copy_photo(jpeg)
            result = paste_at_caret(TARGETS[target][1])
            self.reply(200, {"result": "photo_sent" if result == "unconfirmed" else result})
        except ValueError as exc:
            self.reply(400, {"error": str(exc)})
        except OSError:
            self.reply(503, {"error": "Mac 无法接收照片，请检查下载文件夹或剪贴板权限。"})


    def do_POST(self):
        if not self.authorized():
            return
        url = urlsplit(self.path)
        if url.path == "/image":
            self.receive_photo(url)
            return
        if self.path != "/paste":
            self.reply(404, {"error": "未知请求。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16000:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            text = body.get("text")
            new_chat = body.get("newChat") is True
            target = body.get("target", "codex")
            if not isinstance(target, str) or target not in TARGETS or (new_chat and target != "codex"):
                self.reply(400, {"error": "目标应用无效，请重新选择。"})
                return
            if not isinstance(text, str):
                raise ValueError
            text = text.strip()
            if len(text) > 2500 or (not text and not new_chat):
                raise ValueError
        except (ValueError, AttributeError):
            self.reply(400, {"error": "草稿最多 2500 个字符。当前对话需要填写文字。"})
            return
        try:
            result = deliver(text, new_chat, target)
        except (OSError, subprocess.SubprocessError):
            self.reply(503, {"error": "Mac 无法填入草稿，请重试。"})
            return
        print("New chat:" if new_chat else "Current chat:", result, flush=True)
        self.reply(200, {"result": result})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-file", type=Path, required=True)
    args = parser.parse_args()
    with HTTPServer(("127.0.0.1", 47630), Handler) as server:
        server.key = args.key_file.read_text().strip()
        print("Paste bridge listening on Mac loopback", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
