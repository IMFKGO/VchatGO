# -*- coding: utf-8 -*-
"""微信 4.x 图片 .dat 解密（AES-128-ECB + 单字节 XOR）。

背景（2026-11-15）：wcdb 源此前对图片只给 `Plain("[图片]")` 占位，大肥鱼在微信里
「看不见图」。DLL 的 `wcdb_resolve_image_hardlink` 能给出 .dat 路径，但 .dat 是
加密的，模型读不了——所以还要解密。

算法不是猜的，逐行对齐 AstrWeChat 主进程 `decryptDatV4WithJs / decryptDatV3WithJs`：
  * 文件头 6 字节 `\\x07\\x08V2\\x08\\x07`（V2）/ `\\x07\\x08V1\\x08\\x07`（V1）；
  * 头 15 字节里 offset 6 = aes_size，offset 10 = xor_size（小端 int32）；
  * body = data[15:]；前 `aes_size` 向上补齐 16 的倍数做 AES-128-ECB 解密（无 padding
    进、出后手工剥 PKCS#7）；
  * 剩下部分：末尾 `xor_size` 字节按单字节 xor_key 异或，中间原样；
  * 拼接 = 明文段 + 中间段 + 异或段。
密钥来自 WeFlow 配置 `imageXorKey / imageAesKey`（DPAPI 的 "safe:" 值，keychain 解得）。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path

log = logging.getLogger("vchatgo.wx_dat")

_MAGIC_V1 = bytes([7, 8, 86, 49, 8, 7])   # \x07\x08V1\x08\x07
_MAGIC_V2 = bytes([7, 8, 86, 50, 8, 7])   # \x07\x08V2\x08\x07
WXGF_MAGIC = b"wxgf"                      # 微信自有容器（内嵌 HEVC）

CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "media-cache"
CACHE_TTL_SEC = 3 * 24 * 3600
_KEYS_TTL = 60.0
_keys_cache: dict = {"at": 0.0, "xor": None, "aes": None}
# 2026-11-27 审计 WF-20：缓存清理原来挂在 int(time.time()) % 50 == 0 上，
# 清理是否发生取决于调用瞬间的秒数；消息稀疏时可能长时间不触发。
# 改成按「距上次清理是否超过 N 秒」计时。
_CLEANUP_EVERY_SEC = 10 * 60
_last_cleanup_at = 0.0


def _sniff(data: bytes) -> str:
    """已解密的图片按魔数判类型；判不出返回空串。"""
    if len(data) < 12:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"\x89PNG":
        return "png"
    if data[:3] == b"GIF":
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return ""


def _load_keys() -> tuple[int | None, str | None]:
    """(xor_key, aes_key_str)。60s 缓存；解不出就返回 None，调用方降级。

    2026-11-16 修：xor 键可能是无前缀十六进制单字符（如 'e'），int(s) 会
    ValueError 把整对密钥拖死；逐字段独立解析，一个坏不拖另一个。
    """
    now = time.time()
    if now - _keys_cache["at"] < _KEYS_TTL:
        return _keys_cache["xor"], _keys_cache["aes"]

    def _px(s: str) -> int | None:
        s = str(s or "").strip()
        if not s:
            return None
        try:
            return int(s, 16) if s.lower().startswith("0x") else int(s)
        except ValueError:
            try:
                return int(s, 16)
            except ValueError:
                return None

    xor_key = aes_key = None
    try:
        cfg_path = Path(os.environ.get("APPDATA", "")) / "weflow" / "WeFlow-config.json"
        cfg = json.loads(cfg_path.read_text("utf-8-sig"))
        wx = cfg.get("wxidConfigs") or {}
        xor_raw = cfg.get("imageXorKey")
        aes_raw = cfg.get("imageAesKey")
        for v in wx.values():
            xor_raw = v.get("imageXorKey") or xor_raw
            aes_raw = v.get("imageAesKey") or aes_raw
        from .keychain import decrypt_safe_value

        if xor_raw not in (None, ""):
            try:
                xor_key = _px(decrypt_safe_value(str(xor_raw)))
            except Exception:  # noqa: BLE001
                xor_key = None
        if aes_raw not in (None, ""):
            try:
                aes_key = decrypt_safe_value(str(aes_raw)).strip() or None
            except Exception:  # noqa: BLE001
                aes_key = None
    except Exception:  # noqa: BLE001 - 缺配置/密钥只降级，不影响文本
        xor_key, aes_key = None, None

    _keys_cache.update({"at": now, "xor": xor_key, "aes": aes_key})
    return xor_key, aes_key


def _i32(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 4], "little")


def decrypt_bytes(data: bytes, keys: tuple[int | None, str | None] | None = None
                  ) -> tuple[bytes | None, str]:
    """→ (明文, 扩展名)。失败返回 (None, "")。

    keys 可显式传入 (xor_key, aes_key) —— 单测用；不传则从 WeFlow 配置读。
    """
    ext = _sniff(data)
    if ext:
        return data, ext                      # 已经是明文图（部分图片不加密）

    # 与 AstrWeChat 一致：只有 V2 头走 AES；其余一律按「整文件单字节 XOR」试
    is_v2 = data[:6] == _MAGIC_V2
    if is_v2 and len(data) < 16:
        return None, ""
    xor_key, aes_key = keys if keys is not None else _load_keys()

    try:
        if is_v2:
            if not aes_key:
                return None, ""
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            header, body = data[:15], data[15:]
            aes_size, xor_size = _i32(header, 6), _i32(header, 10)
            # 与 AstrWeChat `decryptDatV4WithJs` 完全一致：向上补齐 16 的倍数。
            # （曾误改成 ceil(aes_size/16)*16，aes_size 恰好整除时少 16 字节 → 解密错位。）
            padded = aes_size + (16 - (aes_size % 16 + 16) % 16)
            if padded > len(body):
                return None, ""
            key = aes_key.encode("ascii")[:16]
            dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            plain = dec.update(body[:padded]) + dec.finalize()
            pad = plain[-1] if plain else 0
            if 0 < pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
                plain = plain[:-pad]
            rest = body[padded:]
            if xor_size > 0:
                if xor_size > len(rest) or xor_key is None:
                    return None, ""
                rawpart, tail = rest[:-xor_size], rest[-xor_size:]
                tail = bytes(b ^ xor_key for b in tail)
                out = plain + rawpart + tail
            else:
                out = plain + rest
        else:                                  # V1/旧版：整文件单字节 XOR
            if xor_key is None:
                return None, ""
            out = bytes(b ^ xor_key for b in data)
    except Exception:  # noqa: BLE001
        return None, ""

    ext = _sniff(out)
    if ext:
        return out, ext
    if out[:4] == WXGF_MAGIC:
        # 2026-11-16：微信 4.x 新图解密后不是裸图，而是 `wxgf` 自有容器
        # （内嵌 ICC + HEVC 码流，没有 JPEG SOI/SOS）。_sniff 认不出，
        # 以前直接返回空 → 鱼看不见图。交给 _wxgf_to_image 拆容器。
        return out, "wxgf"
    return None, ""


LOW_RES_SIDE = 720


def image_size(path: str) -> tuple:
    """(w,h)；读不出给 (0,0)。PIL 惰性导入，缺依赖不炸链路。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return (0, 0)


def is_low_res(path: str) -> bool:
    """最长边 < 720 视为缩略/中图画质（微信群图不自动下载原图，2026-11-16 实测
    原图 .dat 与 _h.dat 同尺寸 504px）。0,0 不算低清（读不出时不妄下结论）。"""
    w, h = image_size(path)
    return 0 < max(w, h) < LOW_RES_SIDE


def _cleanup_cache() -> None:
    try:
        if not CACHE_DIR.exists():
            return
        cutoff = time.time() - CACHE_TTL_SEC
        for p in CACHE_DIR.glob("*"):
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
    except OSError:
        pass


def _maybe_cleanup_cache() -> None:
    """距上次清理超过 _CLEANUP_EVERY_SEC 才真扫一遍（2026-11-27 审计 WF-20）。

    旧实现是 `int(time.time()) % 50 == 0`：只有材料化恰好落在那个秒才清，
    稀疏消息下 TTL 过期文件可能一直留在盘上。
    """
    global _last_cleanup_at
    now = time.time()
    if now - _last_cleanup_at < _CLEANUP_EVERY_SEC:
        return
    _last_cleanup_at = now
    _cleanup_cache()


def _ffmpeg_bin() -> str:
    """ffmpeg 可执行路径：环境变量 > AstrBot 自带 > PATH。找不到返回空串。"""
    env = (os.environ.get("WEFLOW_FFMPEG") or "").strip()
    if env and Path(env).is_file():
        return env
    for cand in (
        Path(__file__).resolve().parents[1] / "ffmpeg" / "ffmpeg.exe",
    ):
        if cand.is_file():
            return str(cand)
    return shutil.which("ffmpeg") or ""


def _nal_start(blob: bytes) -> int:
    """HEVC 裸流第一个 start code 的偏移；没有返回 -1。"""
    cands = [i for i in (blob.find(b"\x00\x00\x00\x01"),
                         blob.find(b"\x00\x00\x01")) if i >= 0]
    return min(cands) if cands else -1


def _split_hevc_sequences(data: bytes) -> list[bytes]:
    """按 VPS（nal_type=32）起点切分码流。

    2026-11-26 现场（群 123456789 的「一片白」）：微信 wxgf 里装的是**两套**
    码流——第一套 271 字节、`hevc (Rext) gray`，是 alpha 遮罩（像素全 255）；
    第二套 54.8KB、`hevc (Main) yuvj420p`，才是真画面。旧实现从第一个
    start code 整段喂 ffmpeg，解出来就是那张全白图。
    """
    starts = []
    i, n = 0, len(data)
    while i < n - 4:
        if data[i:i + 4] == b"\x00\x00\x00\x01":
            hdr, ln = i + 4, 4
        elif data[i:i + 3] == b"\x00\x00\x01":
            hdr, ln = i + 3, 3
        else:
            i += 1
            continue
        if hdr < n and ((data[hdr] >> 1) & 0x3F) == 32:
            starts.append(i)
        i += ln
    if not starts:
        return [data] if data else []
    return [data[a:b] for a, b in zip(starts, starts[1:] + [n])]


def _decode_hevc_seq(blob: bytes, out: Path) -> bool:
    """单套裸流 → 第一帧 jpg；失败返回 False。"""
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        return False
    tmp = out.with_suffix(".hevc~")
    try:
        tmp.write_bytes(blob)
        r = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(tmp),
                            "-frames:v", "1", "-f", "mjpeg", "-q:v", "3", str(out)],
                           capture_output=True, text=True, timeout=30,
                           encoding="utf-8", errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:  # noqa: BLE001
        log.warning("[wxdat] HEVC 解码异常 %s：%s", out.name, e)
        return False
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return bool(r.returncode == 0 and out.is_file() and out.stat().st_size > 0)


def is_flat(path: str, tol: float = 3.0) -> bool:
    """整图接近纯色（纯白/纯黑占位）；读不出也按 flat。

    只看 64px 缩略的标准差：真截图哪怕有大面积白底，只要有字/边框就不会是 0，
    所以不会把正常白底文档误判成「坏了」。
    """
    try:
        from PIL import Image, ImageStat
        with Image.open(path) as im:
            rgb = im.convert("RGB")
            if min(rgb.size) < 2:
                return True
            rgb.thumbnail((64, 64))
            return max(ImageStat.Stat(rgb).stddev) < tol
    except Exception:  # noqa: BLE001
        return True


def _looks_gray(path: str) -> bool:
    """R==G==B 到底：灰度图才可能是 alpha 遮罩。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((32, 32))
            px = list(rgb.getdata())
            return bool(px) and all(r == g == b for r, g, b in px)
    except Exception:  # noqa: BLE001
        return False


def _apply_alpha(main_path: str, alpha_path: str, out_path: str) -> bool:
    """灰度遮罩 + 白底合成：透明贴纸的 alpha 在第二套码流里。

    全不透明（最小值 >= 250）直接跳过——合成是白干。
    """
    try:
        from PIL import Image
        with Image.open(main_path) as m, Image.open(alpha_path) as a:
            mm = m.convert("RGB")
            aa = a.convert("L").resize(mm.size, Image.NEAREST)
            if aa.getextrema()[0] >= 250:
                return False
            canvas = Image.new("RGB", mm.size, (255, 255, 255))
            canvas.paste(mm, mask=aa)
            canvas.save(out_path, "JPEG", quality=92)
        return True
    except Exception:  # noqa: BLE001
        return False


def _wxgf_to_image(blob: bytes, stem: str, dat_size: int) -> str:
    """微信自有容器 `wxgf` → 可显示图片路径。

    路径：切 VPS → 按体积降序解 → 第一个非纯色的当主画面；再回头解小码流找
    alpha；缓存写 `{stem}-hevc.jpg`（换名即让旧的「白图」缓存失效）。
    """
    cached = CACHE_DIR / f"{stem}-hevc.jpg"
    if cached.is_file() and cached.stat().st_size > 0 and not is_flat(str(cached)):
        return str(cached)

    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        log.warning("[wxdat] wxgf 需要 ffmpeg 解码，但没找到 ffmpeg（设 WEFLOW_FFMPEG）")
        return ""
    start = _nal_start(blob)
    if start < 0:
        log.warning("[wxdat] wxgf 明文里没找到 HEVC start code（%d 字节），放弃", len(blob))
        return ""
    seqs = _split_hevc_sequences(blob[start:])
    if not seqs:
        return ""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    order = sorted(range(len(seqs)), key=lambda k: len(seqs[k]), reverse=True)
    decoded: dict = {}
    main = ""
    for k in order:
        out = CACHE_DIR / f"{stem}-seq{k}.jpg"
        if not _decode_hevc_seq(seqs[k], out):
            continue
        decoded[k] = out
        if not is_flat(str(out)):
            main = str(out)
            break
    if not main:
        # 全纯色：真白底截图/纯色贴纸，认了，别再往回退。
        for k in order:
            if k in decoded:
                main = str(decoded[k])
                break
    if not main:
        log.warning("[wxdat] wxgf 各套码流都没解出图 %s（dat %d 字节）", stem, dat_size)
        return ""

    # 主画面定下后，补解剩下的（只会更小），灰度且非全 255 的按 alpha 用。
    for k in order:
        if k in decoded:
            continue
        out = CACHE_DIR / f"{stem}-seq{k}.jpg"
        if _decode_hevc_seq(seqs[k], out):
            decoded[k] = out

    final = cached
    applied = False
    for k, path in decoded.items():
        if str(path) == main or not _looks_gray(str(path)):
            continue
        if _apply_alpha(main, str(path), str(final)):
            applied = True
            log.info("[wxdat] wxgf 合 alpha %s（%s）", stem, Path(path).name)
            break
    if not applied:
        try:
            if Path(main) != final:
                shutil.copyfile(main, final)
        except OSError:
            return main
    log.info("[wxdat] wxgf 拆包成功 %s（dat %d 字节，%d 套码流，主画面 %s%s）",
             stem, dat_size, len(seqs), Path(main).name,
             "，已合 alpha" if applied else "")
    return str(final)


def materialize(dat_path: str, aeskey: str = "") -> str:
    """.dat → 解密后的缓存图片路径；不是 .dat 或失败则原样/空串返回。调用方只读。

    aeskey 可选：单图密钥覆盖（source_wcdb 以两参调用，2026-11-16 前签名
    漂移成单参导致 live TypeError 全链路断图）。空串=用账号配置密钥。
    """
    if not dat_path:
        return ""
    p = Path(dat_path)
    if not p.is_file():
        return ""
    if p.suffix.lower() != ".dat":
        return str(p) if _sniff(p.read_bytes()[:16]) else ""

    try:
        data = p.read_bytes()
    except OSError:
        return ""
    keys = None
    if aeskey:
        xor, _ = _load_keys()
        keys = (xor, str(aeskey))
    plain, ext = decrypt_bytes(data, keys)
    if not plain:
        return ""
    if ext == "wxgf":
        return _wxgf_to_image(plain, p.stem, len(data))

    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        out = CACHE_DIR / f"{p.stem}.{ext}"
        if not out.exists() or out.stat().st_size != len(plain):
            out.write_bytes(plain)
        _maybe_cleanup_cache()             # 2026-11-27 WF-20：按时间间隔清理，不再看秒数取模
        return str(out)
    except OSError:
        return ""
