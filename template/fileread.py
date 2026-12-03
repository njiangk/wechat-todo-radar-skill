"""微信收到的文件：按通知里的文件名在本机微信目录里找到原文件，提取文字给 AI 判断待办。
只读：不改、不移动微信目录里的任何文件。图片在微信里是加密存的（.dat），这里不处理。"""
import hashlib, json, os, re, subprocess, time, unicodedata, zipfile
from datetime import datetime
from xml.etree import ElementTree as ET

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".wechat-notify-radar")
WX_ROOT = os.path.join(HOME, "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files")
CACHE = os.path.join(BASE, "filecache")
PDFTEXT = os.path.join(BASE, "bin", "pdftext")

FILE_RE = re.compile(r"\[文件\]\s*(.+?)\s*$")
EXCERPT = 1500          # 交给 AI 的节选字数
MAX_BYTES = 30 << 20    # 超过 30MB 的文件不读
TIMEOUT = 40            # 单个文件提取最多多少秒（扫描件 OCR 比较慢）
TEXT_EXT = {".pdf", ".docx", ".doc", ".rtf", ".xlsx", ".pptx", ".txt", ".csv", ".md"}
SKIP_EXT = {".rar", ".zip", ".7z", ".mp4", ".mov", ".jpg", ".jpeg", ".png", ".dwg", ".exe", ".dmg", ".apk"}


def file_name(body):
    """「[文件] xxx.pdf」或群聊「发送人: [文件] xxx.pdf」→ 文件名；不是文件消息返回 None。"""
    s, sep, t = (body or "").partition(": ")
    m = FILE_RE.match((t if sep and t.lstrip().startswith("[文件]") else body or "").strip())
    return m.group(1).strip() if m else None


def _norm(s):
    return unicodedata.normalize("NFC", s)


def _stem_variants(name):
    """微信重名时存成 a(1).pdf、a(2).pdf；通知里的名字也可能已经带了 (1)。"""
    stem, ext = os.path.splitext(_norm(name))
    base = re.sub(r"\(\d+\)$", "", stem)
    return base, ext.lower()


def file_dirs():
    out = []
    try:
        for acct in os.listdir(WX_ROOT):
            d = os.path.join(WX_ROOT, acct, "msg", "file")
            if os.path.isdir(d):
                out.append(d)
    except OSError:
        pass
    return out


def locate(name, ts):
    """找通知时间前后最匹配的那个文件。返回路径或 None（文件还没下载、或微信没有自动下载）。"""
    base, ext = _stem_variants(name)
    month = datetime.fromtimestamp(ts).strftime("%Y-%m")
    best, best_gap = None, None
    for root in file_dirs():
        for sub in dict.fromkeys([month, datetime.fromtimestamp(ts - 86400 * 3).strftime("%Y-%m")]):
            d = os.path.join(root, sub)
            try:
                names = os.listdir(d)
            except OSError:
                continue
            for fn in names:
                b, e = _stem_variants(fn)
                if e != ext or b != base:
                    continue
                p = os.path.join(d, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                t = getattr(st, "st_birthtime", st.st_mtime)
                gap = abs(t - ts)
                if best_gap is None or gap < best_gap:
                    best, best_gap = p, gap
    # 同名旧文件不算：差太久说明这次的还没下载下来
    return best if best is not None and best_gap <= 6 * 3600 else None


def _xml_text(data, tag_suffix):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    return [el.text for el in root.iter() if el.tag.endswith(tag_suffix) and el.text]


def _xlsx(path, limit):
    out = []
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root:
                shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        for n in sheets[:3]:
            root = ET.fromstring(z.read(n))
            out.append(f"--- 工作表 {n.rsplit('/', 1)[-1][:-4]} ---")
            for row in root.iter():
                if not row.tag.endswith("}row"):
                    continue
                cells = []
                for c in row:
                    v = next((x.text for x in c if x.tag.endswith("}v")), None)
                    if v is None:
                        v = "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t")) or None
                    if v is None:
                        continue
                    if c.get("t") == "s":
                        try:
                            v = shared[int(v)]
                        except (ValueError, IndexError):
                            pass
                    cells.append(v.strip())
                if any(cells):
                    out.append(" | ".join(cells))
                if sum(len(x) for x in out) > limit:
                    return "\n".join(out)
    return "\n".join(out)


def _pptx(path, limit):
    out = []
    with zipfile.ZipFile(path) as z:
        slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)))
        for i, n in enumerate(slides, 1):
            t = " ".join(_xml_text(z.read(n), "}t"))
            if t.strip():
                out.append(f"[第{i}页] {t}")
            if sum(len(x) for x in out) > limit:
                break
    return "\n".join(out)


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT)
    return r.stdout.decode("utf-8", "ignore")


def extract(path, limit=EXCERPT * 3):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return _run([PDFTEXT, path, str(limit)]) if os.access(PDFTEXT, os.X_OK) else ""
    if ext in (".docx", ".doc", ".rtf"):
        return _run(["/usr/bin/textutil", "-convert", "txt", "-stdout", path])[:limit]
    if ext == ".xlsx":
        return _xlsx(path, limit)[:limit]
    if ext == ".pptx":
        return _pptx(path, limit)[:limit]
    if ext in (".txt", ".csv", ".md"):
        with open(path, "rb") as f:
            raw = f.read(limit * 3)
        for enc in ("utf-8", "gb18030"):
            try:
                return raw.decode(enc)[:limit]
            except UnicodeDecodeError:
                continue
    return ""


def _clean(text):
    text = re.sub(r"[ \t\u3000\u200f\u2028]+", " ", text)
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    # 水印（下载人+时间、「扫描全能王 创建」）每页都会重复：同一行出现 3 次以上的去掉；表格行不动
    counts = {}
    for l in lines:
        counts[l] = counts.get(l, 0) + 1
    lines = [l for l in lines if " | " in l or counts[l] < 3 or len(l) <= 4]
    lines = [l for l in lines if not re.fullmatch(r"\S{0,20}\s*20\d\d-\d\d-\d\d \d\d:\d\d(:\d\d)?", l)]
    return "\n".join(lines).strip()


def read(name, ts):
    """返回 {"status": ok|missing|skipped|empty|error, "path", "excerpt", "note"}，结果按文件内容缓存。"""
    ext = os.path.splitext(name)[1].lower()
    if ext in SKIP_EXT or ext not in TEXT_EXT:
        return {"status": "skipped", "note": f"{ext or '这种'}文件不读取内容"}
    path = locate(name, ts)
    if not path:
        return {"status": "missing", "note": "本机还没有这个文件（没点开下载，或超过自动下载大小）"}
    try:
        st = os.stat(path)
    except OSError:
        return {"status": "missing", "note": "文件读不到"}
    if st.st_size > MAX_BYTES:
        return {"status": "skipped", "path": path, "note": f"文件 {st.st_size >> 20}MB，太大不读取"}
    os.makedirs(CACHE, mode=0o700, exist_ok=True)
    key = hashlib.sha256(f"{path}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:24]
    cp = os.path.join(CACHE, key + ".json")
    try:
        with open(cp, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    try:
        text = _clean(extract(path))
        res = {"status": "ok" if text else "empty", "path": path, "excerpt": text[:EXCERPT],
               "ocr": text.startswith("[OCR]"), "note": "" if text else "没提取到文字"}
    except subprocess.TimeoutExpired:
        res = {"status": "error", "path": path, "note": "提取超时"}
    except Exception as e:
        res = {"status": "error", "path": path, "note": f"提取失败 {type(e).__name__}"}
    if res["status"] in ("ok", "empty"):
        tmp = cp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, cp)
    return res


def prune_cache(days=30):
    cutoff = time.time() - days * 86400
    try:
        for fn in os.listdir(CACHE):
            p = os.path.join(CACHE, fn)
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
    except OSError:
        pass
