# -*- coding: utf-8 -*-
"""wcdb 读取助手：由插件以改名的 python（vendor/AstrWeChat.exe）启动。

为什么存在：AstrWeChat 的 wcdb_api.dll 有宿主映像名校验——只有叫
AstrWeChat.exe 的进程能 open_account（python.exe 一律 SecurityStatus:2/-1005，
2026-11-13 实测，提权与否、应用是否在跑都不影响）。所以 DB 直读必须跑在一个
改名的 python 里。本脚本只用标准库（密钥由插件解好后经环境变量传入）。

协议：stdin 每行一个 JSON 命令；stdout 每行一个 JSON 事件：
  {"type":"status","ok":bool,...} / {"type":"messages","items":[...]}
  / {"type":"sessions","items":[...]} / {"type":"history","req_id":...}
  / {"type":"pollerr",...}
命令：{"cmd":"sessions"} 读会话列表；
      {"cmd":"history","session":"<username>","limit":30,"req_id":"<唯一串>"}
      只读拉最近 N 条（上限 200，req_id 必填用于配对，见
      docs/HANDOFF-VCHATGO-HISTORY.md）；"stop" 或 stdin 关闭即退出。

基线（2026-11-13 离线修复）：每会话最后一条 server_id/create_time 落盘到
data/wechat-baseline.json，AstrBot/插件重启后不再「只建基线、丢掉停机期间消息」：
backfill_minutes>0 时把窗口内、比基线新的消息补投（item.backfill=True，平台侧
只入上下文不回复）；=0 时保持旧行为（只建基线）。
"""
from __future__ import annotations

import ctypes
import html
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path

# 只有解 appmsg（引用/链接/文件）才需要 zstandard；放在 vendor/pylibs 自包含，
# 免得往系统 Python312 里装包。导入失败不影响文本消息。
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "pylibs"))

DLL_DIR = Path(__file__).resolve().parents[1] / "vendor" / "wcdb" / "win32" / "x64"
APP_DLL_DIR = Path("D:/WeGameApps/Astrwechat/resources/resources/wcdb/win32/x64")
BASELINE_DEFAULT = Path(__file__).resolve().parents[1] / "data" / "wechat-baseline.json"

# 非文本类型的占位符（值 = local_type 的低 32 位）
TYPE_LABELS = {
    "3": "[图片]", "34": "[语音]", "43": "[视频]", "47": "[表情包]",
    "48": "[位置]", "42": "[名片]", "49": "[链接/文件]", "10000": "[系统消息]",
}
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

# 撤回行（微信 4.0 把原文那一行原地改写成系统消息）。形态最早取自
# vendor/wechatauto/recall.py；审计 WF-12 已把 recall 等未引用模块移出插件包
# （备份：外部备份目录），这里是全仓唯一副本，
# 仍保持纯标准库，助手进程不需要拖任何 vendor 依赖。
REVOKE_WHO_RE = re.compile(r'"\s*([^"<>]*?)\s*"\s*撤回了一条消息')
REVOKE_TS_RE = re.compile(r"<revoketime>(\d+)</revoketime>")

# 图片消息 XML 里的 md5（WeChat 4.x：<img ... md5="..." hdmd5="..." />）
_IMG_MD5_RE = re.compile(r'\b(?:hd)?md5\s*=\s*"([0-9a-fA-F]{16,40})"')
# hardlink 接口返回的字段名未公开（DLL 内部 JSON），按「像媒体的字符串且文件真实存在」找
_MEDIA_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".dat", ".mp4", ".mov")


def _find_video_path(obj, account_dir: str = "") -> str:
    """视频 hardlink 接口专用解析（2026-12-13 实机实测定死格式）。

    和图片版不同：wcdb_resolve_video_hardlink_md5 返回的不是完整路径，而是
        {"db_path": "<...>/hardlink/hardlink.db",
         "file_name": "<落盘md5>.mp4",
         "resolved_md5": "<落盘md5>"}
    旧代码用 _find_media_path（只认真实存在的绝对路径）去解它，file_name 是
    光文件名、永远 is_file()==False，于是 35 个已落盘的视频全被报成「没下载」。

    实测：XML 的 md5/newmd5/originsourcemd5 都不等于落盘文件名，唯一可靠映射
    就是这个接口的 file_name；拼到 <account>/msg/video/<月>/ 下即命中。
    返回绝对路径，交给插件侧 wx_video.prepare 抽 9 帧拼图。
    """
    if not account_dir:
        return ""
    name = ""
    if isinstance(obj, dict):
        name = str(obj.get("file_name") or "").strip()
    elif isinstance(obj, str):
        # 兼容旧 DLL 直接给完整路径的情况
        if obj.strip().lower().endswith(_MEDIA_EXT) and Path(obj.strip()).is_file():
            return str(Path(obj.strip()))
        return ""
    if not name or not name.lower().endswith(_MEDIA_EXT):
        return ""
    base = Path(account_dir) / "msg" / "video"
    if not base.is_dir():
        return ""
    # 月份目录不写死，微信按 YYYY-MM 分；同名文件只可能在一个月份里
    for p in sorted(base.glob(f"*/{name}")):
        if p.is_file() and p.stat().st_size > 1024:
            return str(p)
    return ""


def _find_media_path(obj) -> str:
    """从 DLL 返回的 JSON 里递归找真实存在的媒体文件路径；找不到返回空串。"""
    got = _collect_media_paths(obj)
    return got[0] if got else ""


def _collect_media_paths(obj, out=None) -> list:
    """递归收集 DLL JSON 里所有真实存在的媒体路径（2026-11-16：hardlink 接口
    同时返回 原图/_h/_t 多个变体，旧版取第一个命中=常拿中图，模型看糊图）。"""
    if out is None:
        out = []
    if isinstance(obj, str):
        s = obj.strip().strip('"')
        if len(s) > 3 and s.lower().endswith(_MEDIA_EXT):
            try:
                if Path(s).is_file():
                    out.append(str(Path(s)))
            except OSError:
                pass
        return out
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_media_paths(v, out)
        return out
    if isinstance(obj, list):
        for v in obj:
            _collect_media_paths(v, out)
    return out


def _pick_media_path(obj, md5: str) -> str:
    """变体优先级：原图 <md5>.dat > _h > _t > 其他；同级取文件更大者。"""
    cands = _collect_media_paths(obj)
    if not cands:
        return ""
    m = (md5 or "").lower()

    def rank(p: str) -> int:
        stem = Path(p).stem.lower()
        if m and stem == m:
            return 0
        if m and stem == m + "_h":
            return 1
        if m and stem == m + "_t":
            return 2
        return 3

    def size(p: str) -> int:
        try:
            return Path(p).stat().st_size
        except OSError:
            return 0

    return sorted(cands, key=lambda p: (rank(p), -size(p)))[0]


def _decode_media_text(content) -> str:
    """图片/视频消息内容 → XML 文本。

    2026-11-26：群图片的 message_content 可能是 zstd 压缩后的 bytes（
    `b'\\x28\\xb5/\\xfd...'`），旧代码只走 ``str(content)``，aeskey 和 md5
    都会被包在 ``b'...'`` 外层里，后面所有解析都落空。这里先解 bytes 再解
    zstd，最后才交给 appmsg 的 hex 路径。
    """
    if isinstance(content, (bytes, bytearray)):
        raw = bytes(content or b"")
        if raw[:4] == _ZSTD_MAGIC:
            zstd = _zstd_module()
            if zstd is not None:
                try:
                    with zstd.ZstdDecompressor().stream_reader(raw) as rd:
                        return rd.read().decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    pass
        return raw.decode("utf-8", "replace")
    return decompress_appmsg(str(content or "")) or str(content or "")


def _image_aeskey(content) -> str:
    """图片 XML 里的单图密钥；微信 4.x 群图的全图 .dat 常与账号密钥不同。"""
    xml = _decode_media_text(content)
    m = re.search(r'\baeskey\s*=\s*"([0-9a-fA-F]{32})"', xml)
    if not m:
        m = re.search(r'\bcdnthumbaeskey\s*=\s*"([0-9a-fA-F]{32})"', xml)
    return m.group(1).lower() if m else ""


def _image_has_big_cdn(content) -> bool:
    """图片 XML 是否带全图 CDN 地址（cdnbigimgurl）。

    2026-11-26：只有 _t.dat 且 XML 没有 cdnbigimgurl 的，基本是表情/贴纸；
    别让它们也白等 60 秒。带 CDN 全图地址的才继续等原图落盘。
    """
    xml = _decode_media_text(content)
    return bool(re.search(r'\bcdnbigimgurl\s*=\s*"[0-9a-fA-F]{16,}"', xml))


def _media_md5(content: str) -> str:
    """从图片/视频消息内容里取 md5（先尝试解压，再原文匹配）。"""
    if not content:
        return ""
    xml = _decode_media_text(content)
    m = _IMG_MD5_RE.search(xml)
    return m.group(1).lower() if m else ""


def _video_meta(content: str) -> tuple[str, int, int]:
    """视频 XML → (md5, 时长秒, 缩略图字节数)。取不到就给空/0。

    2026-12-13：加第三个返回值 cdnthumblength。实测它是封面 _thumb.jpg 的
    精确大小，全库 10/10 命中；封面文件名（去 _thumb.jpg）就是视频落盘 md5。
    这是不依赖 DLL 时序的兜底：消息到达时 DLL 恒返回 {}，但你点开播放后 mp4
    才落盘——靠这个 md5 才能找到那个晚到的 mp4。
    """
    xml = decompress_appmsg(content) or content
    md5 = ""
    m = _IMG_MD5_RE.search(xml)
    if m:
        md5 = m.group(1).lower()
    sec = 0
    mm = re.search(r'playlength\s*=\s*"(\d+)"', xml)
    if mm:
        sec = int(mm.group(1))
    thumb_len = 0
    tm = re.search(r'cdnthumblength\s*=\s*"(\d+)"', xml)
    if tm:
        thumb_len = int(tm.group(1))
    return md5, sec, thumb_len


def _find_video_by_thumb(thumb_len: int, account_dir: str) -> tuple[str, str]:
    """按 cdnthumblength 找封面 → (封面路径, 落盘md5)。全库实测 10/10 命中。"""
    if not thumb_len or not account_dir:
        return "", ""
    base = Path(account_dir) / "msg" / "video"
    if not base.is_dir():
        return "", ""
    try:
        for p in base.glob("*/*_thumb.jpg"):
            try:
                if p.is_file() and p.stat().st_size == thumb_len:
                    return str(p), p.stem.replace("_thumb", "")
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        pass
    return "", ""

_ZSTD = None


def _zstd_module():
    """惰性加载 zstandard；缺失时返回 None（appmsg 退化为占位符）。"""
    global _ZSTD
    if _ZSTD is None:
        try:
            import zstandard
            _ZSTD = zstandard
        except Exception:  # noqa: BLE001
            _ZSTD = False
    return _ZSTD or None


def decompress_appmsg(content: str) -> str | None:
    """把 message_content 还原成 XML 文本。

    微信 4.x 的 appmsg（引用/链接/文件/小程序）在库里是 **十六进制字符串**，
    hex 解出来是 zstd 帧，帧里才是 XML（2026-11-14 实测：引用消息 local_type
    = 244813135921，即低 32 位 49 + 高 32 位 57）。纯文本消息也可能被压成
    zstd（2026-11-28 实测：只含内置表情的群消息，解出来是
    ``wxid_xxx:\\n[捂脸][捂脸][捂脸]``），所以文本分支现在也走这里。
    """
    s = (content or "").strip()
    if len(s) < 16 or len(s) % 2 or not re.fullmatch(r"[0-9a-fA-F]+", s):
        return None
    try:
        raw = bytes.fromhex(s)
    except ValueError:
        return None
    if raw[:4] != _ZSTD_MAGIC:
        return None
    zstd = _zstd_module()
    if zstd is None:
        return None
    try:
        # 帧头没写 content size，decompress() 会报 Unknown frame descriptor，
        # 必须用 stream_reader 流式读。
        with zstd.ZstdDecompressor().stream_reader(raw) as rd:
            return rd.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None


def _field(xml: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", xml or "", re.S)
    return html.unescape(m.group(1)).strip() if m else ""


def _block(xml: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", xml or "", re.S)
    return m.group(1) if m else ""


def appmsg_parts(xml: str, sender: str = "", subtype: str = "") -> tuple[str, dict | None, str]:
    """appmsg XML → (给人看的正文, 引用元信息, 本条正文)。

    第三个返回值很重要：**点名判定只能看本条正文**。引用别人的消息里可能正好
    写着「@大肥鱼」，那是被引用的旧话，不是这次在叫她；如果拿拼好的整段去判
    @，就会把别人的旧话当成点名，抢着接话。
    """
    text = xml or ""
    if sender and text.startswith(sender + ":"):
        text = text[len(sender) + 1:].lstrip("\r\n")
    title = _field(text, "title")
    refer = _block(text, "refermsg")
    if refer:
        name = _field(refer, "displayname") or _field(refer, "chatusr") or "对方"
        rtype = _field(refer, "type")
        raw_quoted = _field(refer, "content")
        if rtype and rtype != "1":
            quoted = TYPE_LABELS.get(rtype, "[非文本]")
            if rtype == "6":                      # 文件：把文件名留下
                inner = _field(raw_quoted, "title")
                quoted = f"[文件] {inner}" if inner else "[文件]"
            elif rtype == "49":                   # 被转发的链接/卡片
                inner = _field(raw_quoted, "title")
                quoted = f"[链接] {inner}" if inner else "[链接]"
        else:
            quoted = raw_quoted
            if "<msg" in quoted or "<refermsg" in quoted:
                # 引用的是「一条引用」：再往里取一层，别把整段 XML 丢给模型
                inner_refer = _block(quoted, "refermsg")
                if inner_refer:
                    iname = _field(inner_refer, "displayname")
                    itext = _field(inner_refer, "content")
                    quoted = f"（转引 {iname}：{re.sub(r'<[^>]+>', '', itext).strip()}）"
                else:
                    quoted = f"（转引）{_field(quoted, 'title')}"
        quoted = re.sub(r"\s+", " ", quoted).strip()
        if len(quoted) > 280:
            quoted = quoted[:280] + "…"
        quote = {"name": name, "text": quoted or "[空]", "type": rtype or "1"}
        # 2026-12-03：引用的是图片时，上一版只留下「[图片]」占位，模型永远看不到
        # 被引用的原图。这里把 refermsg 里的 img XML 元数据带出去，source 侧按
        # svrid 回读 packed_info_data 拿到真实落盘 md5，再解密成 Image 组件。
        if rtype == "3":
            quote["image_md5"] = _media_md5(raw_quoted)
            quote["image_aeskey"] = _image_aeskey(raw_quoted)
            quote["image_svrid"] = _field(refer, "svrid")
        return f"（引用 {name}：{quoted or '[空]'}）{title}", quote, title
    url = _field(text, "url")
    if url:
        return f"（链接 {title}）{url}".strip(), None, title
    if subtype == "6":
        return (f"[文件] {title}" if title else "[文件]"), None, title
    return (title or "[链接/文件]"), None, title


class _B(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("pb", ctypes.POINTER(ctypes.c_byte))]


def log(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _load_baseline(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        sessions = obj.get("sessions") if isinstance(obj, dict) else None
        return sessions if isinstance(sessions, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_baseline(path: Path, sessions: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({"sessions": sessions, "updated": int(time.time())},
                                  ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 基线丢了也不能停轮询
        pass


def main() -> int:
    cfg = json.loads(sys.stdin.readline())
    key = os.environ.get("WEFLOW_DB_KEY", "")
    sessions = [str(s) for s in (cfg.get("sessions") or [])]
    # 微信账号根目录（db_root/wxid），hardlink 接口的 accountDir 参数；空则传 NULL
    account_dir = ""
    _db_root = str(cfg.get("db_root") or "").strip()
    _my = str(cfg.get("my_wxid") or "").strip()
    if _db_root and _my:
        account_dir = str(Path(_db_root) / _my)
    batch = max(3, min(20, int(cfg.get("batch") or 8)))
    poll_sec = max(1.0, float(cfg.get("poll_sec") or 5))
    # 首字延迟（2026-11-25）：wcdb 轮询是入站延迟的大头 —— 实测「消息 create_time →
    # 插件 recv」中位 6s，扣掉 1.5s 防抢话还剩 4.5s，基本就是一个 poll_sec=5 的等待。
    # 平台配置里的 poll_sec 改不动：dashboard 的 system-config 保存时服务端会把
    # platform 段强制重置回磁盘值（config_service.update_profile），所以在读端封顶。
    # 每轮只读 3 个会话各 8 条，2s 一轮的开销可以忽略。想放慢就调这个上限。
    # 上限仍是显式的：2026-11-26 审计 WF-03 把它从写死的 2.0 改成配置项
    # poll_sec_max（默认 2，行为与旧版一致）；设置页调大 poll_sec 现在真的生效。
    poll_cap = max(1.0, float(cfg.get("poll_sec_max") or 2))
    poll_sec = min(poll_sec, poll_cap)
    backfill_minutes = max(0, min(120, int(cfg.get("backfill_minutes") or 0)))
    state_file = Path(str(cfg.get("state_file") or BASELINE_DEFAULT))
    status_file = Path(str(cfg.get("status_file") or "")) if cfg.get("status_file") else None
    avatar_file = Path(str(cfg.get("avatar_file") or "")) if cfg.get("avatar_file") else (
        status_file.with_name("wechat-avatars.json") if status_file
        else Path(__file__).resolve().parents[1] / "data" / "wechat-avatars.json"
    )
    avatar_refresh_sec = max(30, min(3600, int(cfg.get("avatar_refresh_sec") or 300)))

    dll_dir = DLL_DIR if (DLL_DIR / "wcdb_api.dll").exists() else APP_DLL_DIR
    os.add_dll_directory(str(dll_dir))
    ctypes.CDLL(str(dll_dir / "WCDB.dll"))
    ctypes.CDLL(str(dll_dir / "SDL2.dll"))
    lib = ctypes.CDLL(str(dll_dir / "wcdb_api.dll"))
    lib.InitProtection.argtypes = [ctypes.c_char_p]
    lib.InitProtection.restype = ctypes.c_int32
    lib.wcdb_init.restype = ctypes.c_int32
    lib.wcdb_open_account.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int64)]
    lib.wcdb_open_account.restype = ctypes.c_int32
    lib.wcdb_set_my_wxid.argtypes = [ctypes.c_int64, ctypes.c_char_p]
    lib.wcdb_set_my_wxid.restype = ctypes.c_int32
    lib.wcdb_free_string.argtypes = [ctypes.c_void_p]
    lib.wcdb_get_messages.argtypes = [ctypes.c_int64, ctypes.c_char_p, ctypes.c_int32,
                                      ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)]
    lib.wcdb_get_messages.restype = ctypes.c_int32
    lib.wcdb_get_sessions.argtypes = [ctypes.c_int64, ctypes.POINTER(ctypes.c_void_p)]
    lib.wcdb_get_sessions.restype = ctypes.c_int32
    lib.wcdb_get_contact.argtypes = [ctypes.c_int64, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    # 图片 hardlink 解析（2026-11-15）：把图片消息的 md5 落成磁盘上的真实文件路径，
    # 供适配器挂 Image 组件——此前 wcdb 源对图片只给 Plain("[图片]") 占位，
    # 导致大肥鱼在微信里「看不见图」。accountDir 允许 NULL（DLL 自己找）。
    try:
        lib.wcdb_resolve_image_hardlink.argtypes = [
            ctypes.c_int64, ctypes.c_char_p, ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.wcdb_resolve_image_hardlink.restype = ctypes.c_int32
    except AttributeError:  # 旧 DLL 没有该导出：降级为占位
        pass
    try:
        lib.wcdb_resolve_video_hardlink_md5.argtypes = [
            ctypes.c_int64, ctypes.c_char_p, ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.wcdb_resolve_video_hardlink_md5.restype = ctypes.c_int32
    except AttributeError:
        pass
    lib.wcdb_get_contact.restype = ctypes.c_int32
    lib.wcdb_get_avatar_urls.argtypes = [ctypes.c_int64, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.wcdb_get_avatar_urls.restype = ctypes.c_int32
    lib.wcdb_get_group_members.argtypes = [ctypes.c_int64, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.wcdb_get_group_members.restype = ctypes.c_int32
    lib.wcdb_close_account.argtypes = [ctypes.c_int64]
    lib.wcdb_shutdown.restype = ctypes.c_int32

    def take_json(fn, *args):
        out = ctypes.c_void_p()
        rc = fn(*args, ctypes.byref(out))
        if rc != 0 or not out.value:
            return rc, None
        raw = ctypes.string_at(out.value)
        lib.wcdb_free_string(out)
        try:
            return rc, json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return rc, None

    _name_cache: dict[str, str] = {}

    def contact_name(wxid: str) -> str:
        """wxid → 真昵称（备注优先）。此前适配器把昵称填成 wxid，导致她分不清群里谁是谁。"""
        if not wxid:
            return ""
        hit = _name_cache.get(wxid)
        if hit is not None:
            return hit
        name = ""
        try:
            rc, obj = take_json(lib.wcdb_get_contact, h, wxid.encode())
            if rc == 0 and isinstance(obj, dict):
                name = str(obj.get("remark") or "").strip() or str(obj.get("nickName") or "").strip()
        except Exception:  # noqa: BLE001
            name = ""
        if len(_name_cache) > 4000:
            _name_cache.clear()
        _name_cache[wxid] = name
        return name

    def _fs_image_roots(account_dir: str = "") -> list[Path]:
        """要扫的账号目录：传进来的优先，再加 db_root 下所有 wxid_*（双端互同步）。"""
        roots: list[Path] = []
        if account_dir:
            roots.append(Path(account_dir))
        try:
            db_root = Path(str(cfg.get("db_root") or ""))
            my = str(cfg.get("my_wxid") or "")
            if my:
                roots.append(db_root / my)
            if db_root.is_dir():
                for sub in db_root.iterdir():
                    try:
                        if sub.is_dir() and sub.name.startswith("wxid_"):
                            roots.append(sub)
                    except OSError:
                        continue
        except Exception:  # noqa: BLE001
            pass
        uniq: list[Path] = []
        for r in roots:
            try:
                if r.is_dir() and r not in uniq:
                    uniq.append(r)
            except OSError:
                continue
        return uniq

    def _fs_find_image(md5: str, account_dir: str = "") -> str:
        """DLL hardlink 查不到时，按 md5 文件名直接扫盘。

        微信落盘结构：<account>\\msg\\attach\\<hash>\\<YYYY-MM>\\Img\\<md5>.dat，
        缩略图 <md5>_t.dat、高清 <md5>_h.dat；bubble 缓存在 cache 下 _b.dat。
        2026-11-16 实测：图早在 22:02:06 就落盘了，DLL 仍返回空，白白等满 90s 占位。
        """
        if not md5:
            return ""
        roots = _fs_image_roots(account_dir)
        # 原图优先（无后缀），其次高清、最后缩略图
        for suffix in ("", "_h", "_t"):
            for r in roots:
                for pat in (f"msg/attach/*/*/Img/{md5}{suffix}.dat",
                            f"msg/attach/*/Img/{md5}{suffix}.dat",
                            f"msg/attach/*/*/Img/{md5}{suffix}"):
                    for p in r.glob(pat):
                        try:
                            if p.is_file() and p.stat().st_size > 0:
                                return str(p)
                        except OSError:
                            continue
        for r in roots:
            for p in r.glob(f"cache/*/Message/*/Bubble/{md5}_b.dat"):
                try:
                    if p.is_file() and p.stat().st_size > 0:
                        return str(p)
                except OSError:
                    continue
        return ""

    def resolve_image(md5: str, account_dir: str = "") -> tuple[str, str]:
        """md5 → 磁盘上的图片文件路径。返回 (路径, 诊断信息)。失败不抛。"""
        if not md5:
            return "", "no-md5"
        fn = getattr(lib, "wcdb_resolve_image_hardlink", None)
        why = "no-api"
        path = ""
        if fn is not None:
            out = ctypes.c_void_p()
            try:
                rc = fn(h, md5.encode(), account_dir.encode() if account_dir else None,
                        ctypes.byref(out))
            except Exception as e:  # noqa: BLE001
                rc, why = -1, f"call:{type(e).__name__}"
            if rc == 0 and out.value:
                try:
                    raw = ctypes.string_at(out.value).decode("utf-8", "replace")
                finally:
                    lib.wcdb_free_string(out)
                try:
                    data = json.loads(raw)
                    path = _pick_media_path(data, md5)
                    why = raw[:200]
                except Exception:  # noqa: BLE001
                    why = f"bad-json:{raw[:80]}"
            else:
                why = f"rc={rc}"
        if not path:
            path = _fs_find_image(md5, account_dir)
            if path:
                return path, "fs-fallback"
        return path, why

    # InitProtection 资源路径 = 应用 resources 目录（DLL 自校验用它；vendor 部署后
    # 该路径仍指向应用安装目录——若应用被删，则改用插件 vendor 根）
    res_root = Path("D:/WeGameApps/Astrwechat/resources")
    if not res_root.exists():
        res_root = Path(__file__).resolve().parents[1] / "vendor"
    if lib.InitProtection(str(res_root).encode()) != 0:
        log({"type": "status", "ok": False, "err": "InitProtection failed"})
        return 1
    if lib.wcdb_init() != 0:
        log({"type": "status", "ok": False, "err": "wcdb_init failed"})
        return 1
    dbg = ctypes.create_unicode_buffer(512)
    ctypes.windll.psapi.GetModuleFileNameExW(ctypes.windll.kernel32.GetCurrentProcess(), None, dbg, 512)
    nl = ctypes.c_void_p()
    init_log = ""
    if lib.wcdb_get_logs(ctypes.byref(nl)) == 0 and nl.value:
        init_log = ctypes.string_at(nl.value).decode('utf-8', 'replace'); lib.wcdb_free_string(nl)
    my = str(cfg.get("my_wxid") or "")
    session_db = Path(str(cfg.get("db_root") or "")) / my / "db_storage" / "session" / "session.db"
    handle = ctypes.c_int64(0)
    rc = lib.wcdb_open_account(str(session_db).encode(), key.encode(), ctypes.byref(handle))
    if rc != 0 or handle.value <= 0:
        log({"type": "status", "ok": False, "err": f"open_account rc={rc}",
             "image": dbg.value, "init_log": init_log[:300], "key_len": len(key)})
        return 1
    # 应用日志口径：set_my_wxid 传不带 _XXXX 后缀的 wxid
    bot_wxid = str(cfg.get("bot_wxid") or "")
    if not bot_wxid and my:
        bot_wxid = re.sub(r"_[a-zA-Z0-9]{4}$", "", my)
    if bot_wxid:
        lib.wcdb_set_my_wxid(handle, bot_wxid.encode())
    log({"type": "status", "ok": True, "handle": handle.value, "sessions": sessions,
         "poll_sec": poll_sec})

    seen: dict[str, set[str]] = {}
    # 撤回用：原文快照（local_id → 原文）+ 已报过的撤回，避免同一条反复上报。
    # 微信撤回只留「"某某" 撤回了一条消息」，原文得靠自己镜像下来。
    mirrors: dict[str, dict[str, dict]] = {}
    recalled_sets: dict[str, set[str]] = {}
    baselined: set[str] = set()
    stop = threading.Event()
    cmds: queue.Queue = queue.Queue()
    baseline = _load_baseline(state_file)
    dirty = False
    h = handle.value

    def watch_stdin() -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            if line == "stop":
                stop.set()
                return
            try:
                cmds.put(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        stop.set()  # stdin EOF：宿主已退出

    threading.Thread(target=watch_stdin, daemon=True).start()

    def list_sessions() -> None:
        rc, raw = take_json(lib.wcdb_get_sessions, h)
        items = []
        if rc == 0 and isinstance(raw, list):
            for s in raw:
                if not isinstance(s, dict):
                    continue
                username = str(s.get("username") or "")
                if not username:
                    continue
                items.append({
                    "username": username,
                    "nickname": str(s.get("nickName") or s.get("accountName") or ""),
                    "last": int(s.get("lastTimestamp") or 0),
                })
        items.sort(key=lambda x: x["last"], reverse=True)
        log({"type": "sessions", "items": items[:200], "rc": rc})

    def read_history(session: str, limit: int, req_id: str) -> None:
        """按会话拉最近 N 条历史（只读，不碰轮询状态）。

        2026-12-13：助手需要回头确认「刚才那句原话」「上一条谁发的」时，
        现在只有这一条入口。刻意不写 seen/baseline/mirror/recalled——
        写进去会打乱轮询去重，典型症状是「查过历史后新消息不推了」。
        """
        try:
            n = int(limit or 30)
        except (TypeError, ValueError):
            n = 30
        n = max(1, min(200, n))
        if not req_id:
            log({"type": "history", "req_id": "", "session": str(session or ""),
                 "items": [], "rc": -1, "error": "missing req_id"})
            return
        if not session:
            log({"type": "history", "req_id": req_id, "session": "",
                 "items": [], "rc": -1, "error": "missing session"})
            return
        rc, msgs = take_json(lib.wcdb_get_messages, h, str(session).encode(), n, 0)
        if rc != 0 or not isinstance(msgs, list):
            log({"type": "history", "req_id": req_id, "session": session,
                 "items": [], "rc": rc,
                 "error": str(msgs)[:120] if msgs is not None else "no data"})
            return
        items = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            lt_raw = m.get("local_type")
            try:
                lo = str(int(lt_raw) & 0xFFFFFFFF) if lt_raw is not None else "1"
            except (TypeError, ValueError):
                lo = "1"
            raw_c = str(m.get("message_content") or "")
            # 非文本只给占位；文本要先把 zstd 压缩的十六进制串还原。
            if lo == "1":
                text = decompress_appmsg(raw_c) or raw_c
                kind = "text"
            elif lo == "49":
                xml = decompress_appmsg(raw_c)
                title = _field(xml, "title") if xml else ""
                text = f"[链接/文件] {title}".strip() if title else TYPE_LABELS["49"]
                kind = "quote" if (xml and "<refermsg>" in xml) else "file"
            else:
                text = TYPE_LABELS.get(lo, f"[类型{lo}]")
                kind = {"3": "image", "34": "voice", "43": "video",
                        "10000": "system"}.get(lo, "other")
            items.append({
                "server_id": str(m.get("server_id") or ""),
                "local_id": m.get("local_id"),
                "sender": str(m.get("sender_username") or ""),
                "ts": int(m.get("create_time") or 0),
                "ltype": lo,
                "content": text if isinstance(text, str) else "",
                "kind": kind,
            })
        items.sort(key=lambda x: x["ts"])
        log({"type": "history", "req_id": req_id, "session": session,
             "items": items, "rc": 0})

    def list_contacts(usernames: list[str]) -> None:
        """按 username 取显示名：发送端要用群名搜索会话，不能用 @chatroom id。

        2026-11-13 实测：postmsg 拿 ``123456789@chatroom`` 去搜索框搜，
        WeChat 搜不到，文字落进当前打开的会话——群里 @ 的回复就这样丢了。
        """
        items = []
        for u in usernames:
            u = str(u or "")
            if not u:
                continue
            rc, raw = take_json(lib.wcdb_get_contact, h, u.encode())
            obj = raw if isinstance(raw, dict) else {}
            items.append({
                "username": u,
                "rc": rc,
                "nickName": str(obj.get("nickName") or ""),
                "remark": str(obj.get("remark") or ""),
                "alias": str(obj.get("alias") or ""),
            })
        log({"type": "contacts", "items": items})

    def list_avatars() -> None:
        """把群头像、群成员头像、私聊头像落到看板可读的 JSON 缓存。

        2026-11-13 逆向实测：``wcdb_get_avatar_urls`` 的第二个参数必须是合法
        JSON 数组（不是单个用户名，也不是 Python 列表字面量）；返回
        username -> wx.qlogo.cn URL。群成员头像由 ``wcdb_get_group_members``
        返回，同样带 avatarUrl。看板不直接碰加密库，只读这个缓存。
        """
        users = []
        for s in sessions:
            s = str(s or "")
            if s and s not in users:
                users.append(s)
        for u in (bot_wxid, my):
            if u and u not in users:
                users.append(u)
        avatars: dict[str, str] = {}
        rc, urls = take_json(lib.wcdb_get_avatar_urls, h,
                             json.dumps(users, ensure_ascii=False).encode())
        if isinstance(urls, dict):
            for k, v in urls.items():
                if k and v:
                    avatars[str(k)] = str(v)
        for group in [s for s in sessions if str(s).endswith("@chatroom")]:
            rc, members = take_json(lib.wcdb_get_group_members, h, str(group).encode())
            if not isinstance(members, list):
                continue
            for m in members:
                if not isinstance(m, dict):
                    continue
                username = str(m.get("username") or "")
                url = str(m.get("avatarUrl") or "")
                if username and url:
                    avatars[username] = url
        # 看板出站消息的 userId 固定为 bot；给前端一个稳定别名
        if bot_wxid and avatars.get(bot_wxid):
            avatars["bot"] = avatars[bot_wxid]
        try:
            avatar_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = avatar_file.with_suffix(avatar_file.suffix + ".tmp")
            tmp.write_text(json.dumps({
                "updated": int(time.time()),
                "avatars": avatars,
            }, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, avatar_file)
        except Exception:  # noqa: BLE001 头像缓存失败不能影响收发
            pass

    def refresh_avatars_if_due() -> None:
        nonlocal last_avatar_refresh
        now = time.time()
        if now - last_avatar_refresh < avatar_refresh_sec:
            return
        last_avatar_refresh = now
        try:
            list_avatars()
        except Exception:  # noqa: BLE001
            pass

    last_avatar_refresh = 0.0
    refresh_avatars_if_due()

    pending_images = []   # 图片消息落盘等待队列（微信懒下载 ~14s 后才有文件）
    while not stop.is_set():
        while not cmds.empty():
            cmd = cmds.get()
            if isinstance(cmd, dict) and cmd.get("cmd") == "sessions":
                list_sessions()
            elif isinstance(cmd, dict) and cmd.get("cmd") in ("contact", "contacts"):
                list_contacts([str(x) for x in (cmd.get("usernames") or [])])
            elif isinstance(cmd, dict) and cmd.get("cmd") == "history":
                read_history(str(cmd.get("session") or ""),
                             int(cmd.get("limit") or 30),
                             str(cmd.get("req_id") or ""))

        out_items = []
        now = int(time.time())

        # ── 图片落盘等待重试（先于新消息处理，保持时序）────────────────────
        still_pending = []
        for p_img in pending_images:
            m_p = p_img["message"]
            mts_p = int(m_p.get("create_time") or 0)
            if now - p_img["first_seen"] > 10:
                # 10s 仍没等到 DLL/扫盘命中就交给 source：source 会用消息库
                # packed_info_data 里的真实落盘 md5 再扫一次盘。之前 90s 太久，
                # 主人发图后要等一分半才看到回复。仍拿不到时 source 静默丢弃，
                # 不再把「微信还没下载到本地」的占位文案喂给模型。
                out_items.append({
                    "session": p_img["session"], "id": str(m_p.get("server_id") or ""),
                    "sender": str(m_p.get("sender_username") or ""),
                    "local_id": m_p.get("local_id"),
                    "session_name": p_img.get("session_name") or contact_name(p_img["session"]),
                    "nick": contact_name(str(m_p.get("sender_username") or "")),
                    "ltype": "3", "content": "[图片]",
                    "quote": None, "reply": "[图片]",
                    "ts": mts_p, "backfill": False,
                    "media_path": "", "media_md5": p_img["md5"],
                    "media_aeskey": p_img.get("aeskey") or "",
                    "media_big": p_img.get("big", True),
                    "media_note": p_img["why"],
                })
                log({"type": "media", "session": p_img["session"][:24],
                     "md5": p_img["md5"], "ok": False, "why": "ttl_10s"})
                continue
            mp, wy = resolve_image(p_img["md5"], account_dir)
            if mp:
                out_items.append({
                    "session": p_img["session"], "id": str(m_p.get("server_id") or ""),
                    "sender": str(m_p.get("sender_username") or ""),
                    "local_id": m_p.get("local_id"),
                    "session_name": p_img.get("session_name") or contact_name(p_img["session"]),
                    "nick": contact_name(str(m_p.get("sender_username") or "")),
                    "ltype": "3", "content": "[图片]",
                    "quote": None, "reply": "[图片]",
                    "ts": mts_p, "backfill": False,
                    "media_path": mp, "media_md5": p_img["md5"],
                    "media_aeskey": p_img.get("aeskey") or "",
                    "media_big": p_img.get("big", True),
                    "media_note": "",
                })
                log({"type": "media", "session": p_img["session"][:24],
                     "md5": p_img["md5"], "ok": True, "waited": now - p_img["first_seen"]})
                continue
            still_pending.append(p_img)
        pending_images = still_pending

        for session in sessions:
            is_group = session.endswith("@chatroom")
            base = baseline.get(session) if isinstance(baseline.get(session), dict) else {}
            last_ts = int(base.get("ts") or 0)
            first = session not in baselined
            limit = batch
            if first and backfill_minutes > 0 and last_ts:
                limit = max(batch, 50)  # 补投窗口可能超过一轮批量
            rc, msgs = take_json(lib.wcdb_get_messages, h, session.encode(), limit, 0)
            if (rc != 0 or not isinstance(msgs, list)) and limit != batch:
                rc, msgs = take_json(lib.wcdb_get_messages, h, session.encode(), batch, 0)
            if rc != 0 or not isinstance(msgs, list):
                log({"type": "pollerr", "session": session[:24], "rc": rc,
                     "got": str(msgs)[:120] if msgs is not None else None})
                continue
            seen_set = seen.setdefault(session, set())
            mirror = mirrors.setdefault(session, {})
            recalled = recalled_sets.setdefault(session, set())
            fresh = []
            newest_ts, newest_id = last_ts, str(base.get("id") or "")
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("server_id") or f"{m.get('local_id')}_{m.get('create_time')}")
                mts = int(m.get("create_time") or 0)
                if mts > newest_ts:
                    newest_ts, newest_id = mts, mid
                # 撤回必须在 seen_set 之前判：微信 4.0 的撤回是**原地改写原文那一行**，
                # local_id / sort_seq / server_id 全不变，只有内容变成 revokemsg 系统消息。
                # 按 server_id 去重的话这行永远进不来，撤回就彻底看不见了。
                raw_c = str(m.get("message_content") or "")
                if "revokemsg" in raw_c:
                    key = str(m.get("local_id") or mid)
                    if key not in recalled:
                        recalled.add(key)
                        if len(recalled) > 2000:
                            recalled.clear()
                            recalled.add(key)
                        who = REVOKE_WHO_RE.search(raw_c)
                        rt = REVOKE_TS_RE.search(raw_c)
                        orig = mirror.get(key) or {}
                        log({"type": "recall", "session": session,
                             "local_id": key, "server_id": mid,
                             "revoker": (who.group(1).strip() if who else ""),
                             "revoke_ts": int(rt.group(1)) if rt else now,
                             "orig_text": orig.get("text", ""),
                             "orig_sender": orig.get("sender", ""),
                             "orig_ts": orig.get("ts", 0)})
                    continue
                if not mid or mid in seen_set:
                    continue
                if len(seen_set) > 4000:
                    seen_set.clear()
                seen_set.add(mid)
                fresh.append(m)
            if newest_ts > last_ts:
                baseline[session] = {"id": newest_id, "ts": newest_ts, "updated": now}
                dirty = True
            fresh.sort(key=lambda m: int(m.get("create_time") or 0))
            baselined.add(session)
            for m in fresh:
                sender = str(m.get("sender_username") or "")
                if sender == bot_wxid:
                    continue  # 自己发的
                try:
                    lt_raw = int(str(m.get("local_type") or "1").strip())
                except ValueError:
                    lt_raw = 1
                lo = lt_raw & 0xFFFFFFFF          # 真实类型（1 文本 / 3 图片 / 49 appmsg …）
                hi = lt_raw >> 32                 # appmsg 子类型（57 引用 / 5 链接 / 6 文件 …）
                ltype = str(lt_raw)
                raw_content = m.get("message_content")
                content = str(raw_content or "")
                if lo == 1:
                    # 2026-11-28：微信 4.x 会把「只含内置表情/长 Unicode」的群文本
                    # 也压成 zstd；旧代码直接 str(bytes/hex)，鱼看到的是
                    # 28b52ffd... 一串十六进制。先解压再剥 sender 前缀。
                    content = _decode_media_text(raw_content)
                    if is_group and content.startswith(sender + ":\n"):
                        content = content[len(sender) + 2:]
                    text = content
                    quote, reply = None, content
                elif lo == 49:
                    xml = decompress_appmsg(content)
                    if xml:
                        text, quote, reply = appmsg_parts(xml, sender, str(hi))
                    else:
                        text, quote, reply = TYPE_LABELS["49"], None, ""
                elif lo == 3:
                    # 图片：把 md5 解析成磁盘文件（此前只给占位，等于「看不见图」）。
                    # 2026-11-15 主人报「图糊成一片」真相：微信懒下载，消息到达时
                    # .dat 还没落盘（实测晚 ~14s），立刻占位 = 她只看到文字然后瞎编。
                    # 改：resolve 失败的进 pending_images 等落盘（TTL 10s），拿到真图才发。
                    # 2026-11-26：同时带出 XML 的单图 aeskey；群图全图 .dat 常和账号
                    # 密钥不同，没有它 source 解全图会失败，只能退回 180×95 缩略图。
                    text = TYPE_LABELS["3"]
                    quote, reply = None, text
                    md5 = _media_md5(raw_content)
                    aeskey = _image_aeskey(raw_content)
                    has_big = _image_has_big_cdn(raw_content)
                    media_path, why = resolve_image(md5, account_dir)
                    media_ok = bool(media_path)
                    if not media_ok:
                        # 首轮（重启后第一次扫）以前直接发占位：图还在落盘路上，
                        # 结果「鱼看不见图」。只有确实会被发射的消息才值得等。
                        mts_img = int(m.get("create_time") or 0)
                        should_wait = (not first) or (
                            backfill_minutes > 0 and last_ts
                            and mts_img > last_ts
                            and mts_img >= now - backfill_minutes * 60)
                        log({"type": "media", "session": session[:24], "md5": md5,
                             "ok": False, "why": why, "wait": bool(should_wait)})
                        if should_wait:
                            pending_images.append({
                                "session": session, "message": m, "md5": md5,
                                "aeskey": aeskey, "big": has_big,
                                "local_id": m.get("local_id"),
                                "session_name": contact_name(session),
                                "why": why, "first_seen": time.time(),
                            })
                            continue  # 不发射，等落盘
                elif lo == 43:
                    # 视频：微信只在「播放/下载」后才有明文 mp4（msg/video/<月>/<md5>.mp4）。
                    # 这里只回 md5/时长/是否本地已有，真正的抽帧交给插件（有 ffmpeg）。
                    text = TYPE_LABELS["43"]
                    quote, reply = None, text
                    md5, vsec, thumb_len = _video_meta(content)
                    vpath = ""
                    thumb_path = ""
                    disk_md5 = ""
                    why = "no-api"
                    try:
                        fn = getattr(lib, "wcdb_resolve_video_hardlink_md5", None)
                        if fn is not None and md5:
                            out = ctypes.c_void_p()
                            # 第三参数传 NULL 才能命中（2026-12-13 实机三次重复验证）：
                            # 传 account_dir 或消息分片库路径一律返回 {}。
                            rc = fn(h, md5.encode(), None, ctypes.byref(out))
                            if rc == 0 and out.value:
                                raw = ctypes.string_at(out.value).decode("utf-8", "replace")
                                lib.wcdb_free_string(out)
                                try:
                                    vpath = _find_video_path(json.loads(raw), account_dir)
                                    why = "hardlink-hit" if vpath else f"hardlink-empty:{raw[:100]}"
                                except Exception:  # noqa: BLE001
                                    why = "bad-json"
                            else:
                                why = f"rc={rc}"
                    except Exception as e:  # noqa: BLE001
                        why = f"call:{type(e).__name__}"
                    # 2026-12-13：DLL 拿不到 mp4 时，按封面大小反查落盘 md5。
                    # 封面一到就落、mp4 要点开才落——这是补投链路的钥匙。
                    if not vpath:
                        thumb_path, disk_md5 = _find_video_by_thumb(thumb_len, account_dir)
                        if disk_md5:
                            candidate = _find_video_path(
                                {"file_name": disk_md5 + ".mp4"}, account_dir)
                            if candidate:
                                vpath = candidate
                                why = "thumb-hit"
                            else:
                                why = (why + "+thumb-only") if why != "no-api" else "thumb-only"
                    video_ok = bool(vpath) and Path(vpath).is_file()
                    log({"type": "media", "session": session[:24], "md5": md5,
                         "ok": video_ok, "why": why, "kind": "video"})
                else:
                    text = TYPE_LABELS.get(str(lo), f"[类型{lt_raw}]")
                    quote, reply = None, text
                mts = int(m.get("create_time") or 0)
                backfill = False
                if first:
                    # 首轮：backfill 窗口内、比基线新的才补投；否则只建基线
                    if backfill_minutes <= 0 or not last_ts:
                        continue
                    if mts <= last_ts or mts < now - backfill_minutes * 60:
                        continue
                    backfill = True
                item = {"session": session, "id": mid, "sender": sender,
                        "local_id": m.get("local_id"),
                        "session_name": contact_name(session),
                        "nick": contact_name(sender),
                        "ltype": ltype, "content": text,
                        "quote": quote, "reply": reply,
                        "ts": mts, "backfill": backfill}
                if lo == 3:
                    item["media_path"] = media_path if media_ok else ""
                    item["media_md5"] = md5
                    item["media_aeskey"] = aeskey
                    item["media_big"] = has_big
                    item["media_note"] = why
                elif lo == 43:
                    item["media_path"] = vpath if video_ok else ""
                    item["media_md5"] = md5
                    item["media_sec"] = vsec
                    item["media_thumb"] = thumb_path
                    item["media_disk_md5"] = disk_md5
                out_items.append(item)
                # 原文快照：撤回时微信只留「"某某" 撤回了一条消息」，原文得自己留。
                # 每会话只留最近 120 条，够覆盖 2 分钟撤回窗口。
                mirror[str(m.get("local_id") or mid)] = {
                    "text": text[:300], "sender": sender, "ts": mts,
                }
                if len(mirror) > 120:
                    for k in sorted(mirror, key=lambda k: mirror[k]["ts"])[:40]:
                        mirror.pop(k, None)
        if out_items:
            log({"type": "messages", "items": out_items})
        if dirty:
            _save_baseline(state_file, baseline)
            dirty = False
        refresh_avatars_if_due()
        # 睡 poll_sec，期间响应 stop 与命令
        t0 = time.time()
        while not stop.is_set() and time.time() - t0 < poll_sec:
            time.sleep(0.2)
            if cmds.empty():
                continue
            break
    _save_baseline(state_file, baseline)
    try:
        lib.wcdb_close_account(h)
        lib.wcdb_shutdown()
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
