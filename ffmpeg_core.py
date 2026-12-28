"""FFmpeg 探测、参数构建、模式定义与通用工具（不依赖 Qt，可单独测试）。"""
import sys
import os
import re
import subprocess
import json


CREATE_NO_WINDOW = 0x08000000


def app_dir():
    """程序所在目录：打包后为 exe 目录，源码运行时为 main.py 所在目录"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(relative_path):
    """获取资源的绝对路径，兼容 PyInstaller 单文件打包，不依赖当前工作目录"""
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, relative_path)


def norm_key(path):
    """统一缓存键：normpath + normcase（Windows 盘符 / 路径大小写不敏感）"""
    if not path:
        return ""
    return os.path.normcase(os.path.normpath(str(path)))


def file_meta(path):
    """返回 (size, mtime)，用于校验缓存对应的源文件是否已被替换"""
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime)
    except OSError:
        return None


def hidden_startupinfo():
    """Windows 下隐藏子进程控制台窗口；其它平台返回 None"""
    if os.name != "nt":
        return None
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return startupinfo


def run_capture(cmd, timeout=20, check=False, merge_stderr=False):
    """统一的后台命令捕获：UTF-8 + 忽略解码错误 + 隐藏窗口"""
    kwargs = dict(
        capture_output=True, text=True, encoding="utf-8", errors="ignore",
        timeout=timeout, check=check, startupinfo=hidden_startupinfo(),
    )
    if merge_stderr:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.STDOUT
        kwargs.pop("capture_output", None)
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


def ffprobe_json(ffprobe_path, path, extra_args=(), timeout=20):
    """运行一次 ffprobe 并解析 JSON（失败抛异常，由调用方决定如何兜底）"""
    if not ffprobe_path:
        raise FileNotFoundError("未找到 ffprobe")
    cmd = [ffprobe_path, "-v", "error", "-print_format", "json"]
    cmd.extend(extra_args)
    cmd.append(path)
    result = run_capture(cmd, timeout=timeout, check=True)
    return json.loads(result.stdout or "{}")




VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts", ".webm",
    ".m4v", ".wmv", ".mpg", ".mpeg", ".rmvb",
}
AUDIO_EXTS = {
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma",
}
MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS
SUB_EXTS = {".srt", ".ass", ".vtt", ".ssa", ".sub"}

# 处理模式：稳定的内部 key 与界面显示名一一对应，逻辑判断只看 key，不再靠中文子串
MODE_SPECS = [
    ("cut", "无编码截取视频 (极速)"),
    ("merge", "无编码合并视频 (极速)"),
    ("subtitle", "将字幕封装进视频 (无编码)"),
    ("extract", "提取视频中的音频 (无编码)"),
    ("repair", "修复视频索引 (无编码 Remux)"),
    ("track", "轨道管理 (删除音轨/字幕轨)"),
    ("compress", "极简压缩 (H.265)"),
    ("smart", "智能压缩 (bpp 预筛)"),
    ("rotate", "视频旋转 / 镜像 (转码)"),
]
MODE_KEY_BY_NAME = {name: key for key, name in MODE_SPECS}
MODE_CRF_DEFAULTS = {"compress": 23, "smart": 22, "rotate": 22}
# 重编码模式：压缩（极简 / 智能）与旋转
REENCODE_MODES = {"compress", "smart", "rotate"}

# 各输出容器能承载的字幕编码器（查不到即表示该容器不支持文字字幕）
SUB_CODEC_BY_EXT = {
    ".mp4": "mov_text",
    ".m4v": "mov_text",
    ".mov": "mov_text",
    ".mkv": "copy",        # 保留 ASS/SSA 特效、字体与定位
    ".webm": "webvtt",
}

# 位图字幕：只能 copy 进 MKV，无法转成文字字幕
BITMAP_SUB_EXTS = {".sub", ".sup", ".idx"}

# 轨道管理用：各容器允许原样复制的字幕编码（None 表示全部支持）
CONTAINER_SUB_CODECS = {
    ".mp4": {"mov_text"},
    ".m4v": {"mov_text"},
    ".mov": {"mov_text"},
    ".mkv": None,
    ".webm": {"webvtt"},
}


def subtitle_codec_allowed(container_ext, codec):
    """判断某个字幕编码能否原样复制进指定容器"""
    if container_ext not in CONTAINER_SUB_CODECS:
        return False
    allowed = CONTAINER_SUB_CODECS[container_ext]
    return True if allowed is None else codec in allowed


# ==========================================
# 智能压缩：bpp 预筛
# ==========================================
SMART_BPP_SKIP = 0.090      # H.264 基准：低于此值视为已压得足够
SMART_BPP_REVIEW = 0.100    # H.264 基准：边缘区上限

# 编码效率系数（相对 H.264）。>1 表示更高效：同 bpp 画质更好，门槛上调、更倾向跳过
SMART_CODEC_FACTORS = {
    "h264": 1.00, "avc": 1.00,
    "hevc": 1.10, "h265": 1.10,
    "av1": 1.15,
    "vp9": 1.10,
    "vp8": 1.05,
    "mpeg4": 0.85,
    "mpeg2video": 0.75,
    "mpeg1video": 0.70,
    "h263": 0.70,
    "wmv2": 0.70, "wmv3": 0.70,
    "prores": 0.0, "dnxhd": 0.0, "ffv1": 0.0, "rawvideo": 0.0, "v210": 0.0,
}

# 音频轨直拷进 MP4 的白名单：MP4 规范只接受这些编码 / 采样率，其余一律不改音频、
# 改输出 MKV 兜底（MKV 什么音频都能装）。MP3 的 8k / 11.025k / 12k 属于
# MPEG-2.5，ffmpeg 的 mp4 muxer 会直接拒写。
MP4_COPY_AUDIO_CODECS = {"aac", "ac3", "eac3", "alac"}
MP4_MP3_RATES = {16000, 22050, 24000, 32000, 44100, 48000}


def audio_stream_fits_mp4(stream):
    """判断一条音频流能否 -c:a copy 进 MP4，返回 (是否兼容, 音轨描述)"""
    codec = (stream.get("codec_name") or "").lower() or "未知"
    try:
        rate = int(float(stream.get("sample_rate") or 0))
    except (TypeError, ValueError):
        rate = 0
    label = "{}@{}Hz".format(codec, rate) if rate else codec
    if codec == "mp3":
        return rate in MP4_MP3_RATES, label
    return codec in MP4_COPY_AUDIO_CODECS, label


def parse_frame_rate(value):
    """把 30000/1001、29.97 这类帧率写法转成浮点，失败返回 0"""
    try:
        text = str(value).strip()
        if not text or text in ("0/0", "N/A"):
            return 0.0
        if "/" in text:
            num, den = text.split("/", 1)
            den = float(den)
            fps = float(num) / den if den else 0.0
        else:
            fps = float(text)
        return fps if fps > 0 else 0.0
    except (ValueError, ZeroDivisionError, AttributeError):
        return 0.0


PROGRESS_LINE_RE = re.compile(r"^(frame|size|Lsize)\s*=")


def is_progress_line(line):
    """ffmpeg 的统计行总是以 frame= / size= / Lsize= 开头

    不能用 "size=" in line 判断：`Input #0 ... testsrc2=size=640x480` 这类
    流信息行也含 size=，会被误当成进度行而被节流吞掉。
    """
    return bool(PROGRESS_LINE_RE.match(line.lstrip()))


def normalize_progress_line(line):
    """规整 ffmpeg 进度行的空格：等号后不留空白，连续空白压成一个

    frame=   11 fps=0.0 q=30.0 size=       0KiB
    → frame=11 fps=0.0 q=30.0 size=0KiB

    只处理进度行，普通日志（含缩进、路径里的空格）原样返回。
    """
    if not is_progress_line(line):
        return line
    text = " ".join(line.split())
    return re.sub(r"=\s+", "=", text)


TIME_INPUT_RE = r"^(\d{1,3}):([0-5]?\d):([0-5]?\d(?:\.\d{1,3})?)$"


def hms_to_seconds(text):
    """HH:MM:SS(.mmm) 或 MM:SS(.mmm) → 秒；格式不对返回 None"""
    try:
        parts = str(text).strip().split(":")
        if len(parts) == 2:
            m, s = (float(part) for part in parts)
            return m * 60 + s
        if len(parts) == 3:
            h, m, s = (float(part) for part in parts)
            return h * 3600 + m * 60 + s
        return None
    except (TypeError, ValueError):
        return None


def seconds_to_hms(seconds, with_ms=None):
    """秒 → HH:MM:SS 或 HH:MM:SS.mmm；with_ms=None 时按是否有小数位自动判断"""
    if seconds is None:
        return "--:--:--"
    seconds = max(float(seconds), 0.0)
    if with_ms is None:
        with_ms = abs(seconds - round(seconds)) > 0.0005
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    if with_ms:
        return "{:02d}:{:02d}:{:06.3f}".format(hours, minutes, secs)
    return "{:02d}:{:02d}:{:02d}".format(hours, minutes, int(secs))


def reveal_in_explorer(path):
    """在资源管理器里打开所在目录并选中该文件；失败时退回只打开目录"""
    path = os.path.normpath(path)
    if not path:
        return False
    folder = os.path.dirname(path)
    # explorer 的 /select, 解析特殊，绕过 shell 时路径里又不能出现双引号
    # （Windows 文件名本身也不允许 "），这里显式兜底，避免拼接畸形命令
    if os.name == "nt" and '"' not in path and "\x00" not in path:
        try:
            subprocess.Popen(
                'explorer /select,"{}"'.format(path),
                creationflags=CREATE_NO_WINDOW,
            )
            return True
        except Exception:
            pass
    if folder and os.path.isdir(folder):
        try:
            os.startfile(folder)
            return True
        except Exception:
            pass
    return False


def smart_thresholds(codec_name, encoder_tag=""):
    """返回 (系数, 跳过阈值, 边缘上限)；x265 源再上调一档，避免同参重压"""
    factor = SMART_CODEC_FACTORS.get((codec_name or "").lower(), 1.0)
    if "x265" in (encoder_tag or "").lower():
        factor *= 1.15
    return factor, SMART_BPP_SKIP * factor, SMART_BPP_REVIEW * factor


# ==========================================
# HDR 判定与编码参数
# ==========================================
HDR_TRANSFERS = ("smpte2084", "arib-std-b67")
HDR_TRANSFER_LABEL = {
    "smpte2084": "HDR10 (PQ)",
    "arib-std-b67": "HLG",
}

# ---- Dolby Vision（DOVI）检测 ----
# 重编码链路（libx265 / hevc_nvenc / hevc_qsv）没有保留 DOVI 配置与 RPU 的通道，
# 重编码会静默丢掉杜比效果，所以检测到就跳过，不再按普通 HDR 去重编。
DOVI_CODEC_TAGS = {"dvhe", "dvh1", "dva1", "dvav", "dav1"}
DOVI_COMPAT_LABELS = {
    1: "兼容 HDR10",
    2: "兼容 SDR",
    4: "兼容 HLG",
}


def _opt_int(value):
    """可缺失的整数字段：解析不了返回 None（区分于合法的 0）"""
    if value is None:
        return None
    try:
        return int(float(str(value).split("/", 1)[0]))
    except (TypeError, ValueError):
        return None


def parse_dovi(stream):
    """从 ffprobe 的视频流字典里识别 Dolby Vision

    能命中的 side_data 有三类：
    - 流级 "DOVI configuration record"（MP4/MOV 的 dvcC / dvvC 盒），字段最全
    - 帧级 "Dolby Vision RPU Data" / "Dolby Vision Metadata"（解码帧才带）
    老容器还会用 dvhe / dvh1 之类的 codec tag 标记。任一命中即视为含杜比效果。
    """
    info = {
        "detected": False,
        "profile": None,
        "level": None,
        "rpu": False,
        "el": False,
        "compat": None,
    }
    stream = stream or {}
    for side in stream.get("side_data_list") or []:
        kind = str(side.get("side_data_type") or "").lower()
        if "dovi" not in kind and "dolby vision" not in kind:
            continue
        info["detected"] = True
        if info["profile"] is None:
            info["profile"] = _opt_int(side.get("dv_profile"))
        if info["level"] is None:
            info["level"] = _opt_int(side.get("dv_level"))
        if info["compat"] is None:
            info["compat"] = _opt_int(side.get("dv_bl_signal_compatibility_id"))
        if _side_num(side.get("rpu_present_flag")) or "rpu" in kind:
            info["rpu"] = True
        if _side_num(side.get("el_present_flag")):
            info["el"] = True
    tag = str(stream.get("codec_tag_string") or "").strip().lower()
    if tag in DOVI_CODEC_TAGS:
        info["detected"] = True
    return info


def is_dovi(hdr_info):
    """hdr 信息里是否带 Dolby Vision 标记"""
    return bool(((hdr_info or {}).get("dovi") or {}).get("detected"))


def dovi_label(hdr_info):
    """DOVI 的可读描述，如 Dolby Vision P8（兼容 HLG）；不是 DOVI 返回空串"""
    if not is_dovi(hdr_info):
        return ""
    dovi = hdr_info["dovi"]
    label = "Dolby Vision"
    profile = dovi.get("profile")
    if profile is not None:
        label += " P{}".format(profile)
    compat = dovi.get("compat")
    if compat in DOVI_COMPAT_LABELS:
        label += "（{}）".format(DOVI_COMPAT_LABELS[compat])
    elif compat == 0:
        label += "（无兼容层）"
    return label


def pix_fmt_depth(pix_fmt):
    """从像素格式推断位深，认不出来的按 8bit 处理"""
    name = (pix_fmt or "").lower()
    if name.startswith("p010"):
        return 10
    if name.startswith("p016"):
        return 16
    m = re.search(r"(10|12|16)(?:le|be)?$", name)
    if m:
        return int(m.group(1))
    return 8


def _side_num(value):
    """ffprobe 的 side_data 数值可能是 "34000/50000"，取分子即可

    x265 的 master-display 色坐标以 1/50000 为单位、亮度以 1/10000 为单位，
    与 ffprobe 输出的分母一致，所以分子可以直接拿来用。
    """
    text = str(value or "0")
    if "/" in text:
        text = text.split("/", 1)[0]
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def parse_hdr(stream):
    """从 ffprobe 的一条视频流字典判断动态范围，并抽出 HDR 静态元数据

    判定条件：PQ / HLG 传输特性，或 bt2020 且位深 ≥10（应对元数据缺失的导出文件）。
    标了 bt2020 却只有 8bit 的一律按 SDR，误判成 HDR 只会让体积变大，不会毁画面。
    """
    stream = stream or {}
    pix_fmt = stream.get("pix_fmt") or ""
    transfer = (stream.get("color_transfer") or "").lower()
    primaries = (stream.get("color_primaries") or "").lower()
    depth = pix_fmt_depth(pix_fmt)

    info = {
        "hdr": False,
        "label": "SDR",
        "transfer": "",
        "primaries": "",
        "depth": depth,
        "pix_fmt": pix_fmt,
        "master_display": "",
        "max_cll": None,
        "max_fall": None,
        # DOVI 独立于 HDR 判定：即使色彩标记不全，也要能识别出杜比视界
        "dovi": parse_dovi(stream),
    }

    if not (transfer in HDR_TRANSFERS or (primaries == "bt2020" and depth >= 10)):
        return info

    info["hdr"] = True
    info["label"] = HDR_TRANSFER_LABEL.get(transfer, "HDR")
    # 传输特性缺失时按 PQ 兜底，至少让色彩标记自洽
    info["transfer"] = transfer if transfer in HDR_TRANSFERS else "smpte2084"
    info["primaries"] = "bt2020"

    master = {}
    for side in stream.get("side_data_list") or []:
        kind = side.get("side_data_type") or ""
        if "Mastering display" in kind:
            master = side
        elif "Content light level" in kind:
            info["max_cll"] = _side_num(side.get("max_content"))
            info["max_fall"] = _side_num(side.get("max_average"))

    if master:
        coords = [
            _side_num(master.get(k)) for k in (
                "green_x", "green_y", "blue_x", "blue_y",
                "red_x", "red_y", "white_point_x", "white_point_y",
                "max_luminance", "min_luminance",
            )
        ]
        if coords[8] > 0:      # 没有峰值亮度等于没有这条元数据
            info["master_display"] = (
                "G({},{})B({},{})R({},{})WP({},{})L({},{})".format(*coords)
            )
    return info


def _probe_frame_side_data(ffprobe_path, path):
    """读首帧的 side_data

    MP4 里的 mastering display / content light level 只存在于帧级 SEI，
    流级别的 side_data_list 是空的（MKV 才有 Colour element）。所以要解码一帧补读。
    """
    try:
        data = ffprobe_json(
            ffprobe_path, path,
            ["-select_streams", "v:0", "-read_intervals", "%+#1", "-show_frames"],
            timeout=20,
        )
    except Exception:
        return []
    for frame in data.get("frames") or []:
        if frame.get("side_data_list"):
            return frame["side_data_list"]
    return []


# 可转换为 MP4 mov_text 的文字字幕编码；位图字幕（PGS / DVD 等）无法转入 MP4
MOV_TEXT_SOURCE_CODECS = {
    "subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text",
    "microdvd", "subviewer", "subviewer1", "vplayer", "sami", "jacosub",
    "mpl2", "pjs", "realtext", "stl", "eia_608",
}
BITMAP_SUB_CODECS = {
    "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub",
}


def inspect_streams(ffprobe_path, path, data):
    """从一次 -show_streams 的结果里统一提取重编码所需信息

    probe_stream_info（HDR 扫描）与 SmartScanWorker（bpp 扫描）共用，避免两边
    对 HDR / 音轨兼容 / 字幕类型判断口径不一致。
    返回 {"hdr", "audio_ok", "audio_bad", "width", "height", "subs"}
    """
    result = {
        "hdr": parse_hdr({}),
        "audio_ok": True,
        "audio_bad": [],
        "width": 0,
        "height": 0,
        "subs": [],
    }
    hdr_done = False
    for stream in data.get("streams") or []:
        kind = stream.get("codec_type")
        if kind == "audio":
            fits, label = audio_stream_fits_mp4(stream)
            if not fits:
                result["audio_ok"] = False
                result["audio_bad"].append(label)
        elif kind == "subtitle":
            result["subs"].append({
                "index": stream.get("index"),
                "codec": (stream.get("codec_name") or "").lower(),
            })
        elif kind == "video" and not hdr_done:
            disp = stream.get("disposition", {}) or {}
            if disp.get("attached_pic"):
                continue
            hdr_done = True
            result["width"] = int(stream.get("width") or 0)
            result["height"] = int(stream.get("height") or 0)
            info = parse_hdr(stream)
            # 判定是 HDR 却没有静态元数据：大概率是 MP4，去首帧 SEI 里补。
            # 流级没检出杜比视界时也补读一次：有的文件流级只有 DOVI 配置，
            # 真正的 RPU 标记只在帧级（"Dolby Vision RPU Data"）。
            if info["hdr"] and (not info["master_display"] or not is_dovi(info)):
                extra = _probe_frame_side_data(ffprobe_path, path)
                if extra:
                    merged = dict(stream)
                    # 必须拼接而不是替换：流级 side_data 里还有 DOVI configuration
                    # record 等关键信息，直接覆盖会把已检出的杜比视界冲掉
                    merged["side_data_list"] = (
                        list(stream.get("side_data_list") or []) + list(extra)
                    )
                    info = parse_hdr(merged)
            result["hdr"] = info
    return result


def probe_stream_info(ffprobe_path, path):
    """起一次 ffprobe 拿全重编码需要的信息：动态范围 + 音轨能否直拷进 MP4 + 宽高 + 字幕

    只有重编码模式才需要调用；无编码模式全程 -c copy，元数据原样带走。
    """
    if not ffprobe_path:
        return inspect_streams("", path, {})
    try:
        data = ffprobe_json(ffprobe_path, path, ["-show_streams"])
    except Exception:
        return inspect_streams("", path, {})
    return inspect_streams(ffprobe_path, path, data)


def even_pad_filter(width, height):
    """yuv420p 的 H.265 编码要求宽高都是偶数：奇数维度补 1px 黑边（不裁不缩）

    尺寸已经是偶数时返回 None（不挂滤镜）；宽高未知（探测失败）时照样返回
    pad，它在偶数尺寸下输出同尺寸，等于 no-op，留着兜底。
    """
    w = int(width or 0)
    h = int(height or 0)
    if w > 0 and h > 0 and w % 2 == 0 and h % 2 == 0:
        return None
    return "pad=ceil(iw/2)*2:ceil(ih/2)*2:0:0:black"


def build_hevc_params(crf, hdr=None, hw="cpu", apple_tag=True):
    """H.265 编码参数：按动态范围决定位深与色彩标记

    hw: "cpu" / "nvenc" / "qsv"
    apple_tag: 输出 MP4 家族容器（MP4/MOV/M4V）时写 hvc1；封进 MKV 没有意义
    """
    hdr = hdr or {}
    is_hdr = bool(hdr.get("hdr"))
    crf = str(crf)

    if hw == "nvenc":
        # NVENC 用 cq + vbr，必须加 -b:v 0 解除码率上限
        params = ["-c:v", "hevc_nvenc", "-preset", "p4",
                  "-rc", "vbr", "-cq", crf, "-b:v", "0"]
    elif hw == "qsv":
        params = ["-c:v", "hevc_qsv", "-preset", "medium",
                  "-global_quality", crf, "-b:v", "0"]
    else:
        x265 = ["log-level=error"]
        if is_hdr:
            # 光靠 ffmpeg 的 -color_primaries 写不进 H.265 的 VUI（实测输出仍是
            # unknown，播放器会按 SDR 渲染成灰蒙），必须在 x265 参数里显式声明。
            # master-display / max-cll 同样是 x265 私有参数，硬编分支传不进去。
            x265 += [
                "hdr-opt=1", "repeat-headers=1",
                "colorprim=bt2020", "colormatrix=bt2020nc",
                "transfer=" + (hdr.get("transfer") or "smpte2084"),
            ]
            if hdr.get("master_display"):
                x265.append("master-display=" + hdr["master_display"])
            if hdr.get("max_cll"):
                x265.append("max-cll={},{}".format(
                    hdr.get("max_cll") or 0, hdr.get("max_fall") or 0))
        params = ["-c:v", "libx265", "-preset", "medium", "-crf", crf,
                  "-x265-params", ":".join(x265)]

    if is_hdr:
        # 硬编的 10bit 输入格式是 p010le，CPU 走 yuv420p10le
        pix = "p010le" if hw in ("nvenc", "qsv") else "yuv420p10le"
        params += ["-pix_fmt", pix, "-profile:v", "main10",
                   "-color_primaries", "bt2020", "-colorspace", "bt2020nc",
                   "-color_trc", hdr.get("transfer") or "smpte2084"]
    else:
        params += ["-pix_fmt", "yuv420p"]

    if apple_tag:
        params += ["-tag:v", "hvc1"]
    return params


# ---- VFR（可变帧率）判定与试压 ----
SMART_VFR_TOLERANCE = 0.02      # 名义帧率与平均帧率相差超过 2% 视为 VFR
SMART_TRIAL_SAVING = 0.25       # 试压后预计省下 25% 以上才算"值得压"
SMART_TRIAL_SECONDS = 6.0       # 单段试压时长
SMART_TRIAL_POINTS = (0.25, 0.75)   # 采样位置（片长的百分比），避开片头静止画面

_FPS_MODE_SUPPORT = {}


def is_vfr(r_fps, avg_fps):
    """名义帧率与平均帧率明显不一致 → VFR"""
    if r_fps <= 0 or avg_fps <= 0:
        return False
    return abs(r_fps - avg_fps) > max(r_fps, avg_fps) * SMART_VFR_TOLERANCE


def supports_fps_mode(ffmpeg_path):
    """-fps_mode 是 ffmpeg 5.0 才有的参数，旧版不加这个参数（默认同样保留时间戳）

    注意：这个函数会起一个子进程，不要在界面线程上临时调用（杀软扫 ffmpeg.exe
    时可能卡上一两秒）。启动时由 warm_up_fps_mode() 在后台预热，结果缓存复用。
    """
    if not ffmpeg_path:
        return False
    cached = _FPS_MODE_SUPPORT.get(ffmpeg_path)
    if cached is not None:
        return cached
    ok = False
    try:
        out = run_capture([ffmpeg_path, "-version"], timeout=15).stdout
        m = re.search(r"ffmpeg version\s+(?:n)?(\d+)", out)
        if m:
            ok = int(m.group(1)) >= 5
    except Exception:
        ok = False
    _FPS_MODE_SUPPORT[ffmpeg_path] = ok
    return ok


def warm_up_fps_mode(ffmpeg_path):
    """启动后在后台把 -fps_mode 支持情况查好，避免生成任务时卡界面"""
    if not ffmpeg_path:
        return
    try:
        supports_fps_mode(ffmpeg_path)
    except Exception:
        pass


def build_ext_filter(name, exts):
    """把扩展名集合转换成 QFileDialog 可用的过滤器字符串"""
    return "{} ({})".format(name, " ".join("*" + ext for ext in sorted(exts)))


# Windows 进程异常终止码（NTSTATUS）：说明进程被系统直接终止，而非 ffmpeg 逻辑报错
NTSTATUS_HINTS = {
    3221225477: "进程崩溃：访问冲突，常见于内存或驱动异常",
    3221225501: "进程崩溃：非法指令，通常是编码器指令集或 CPU 稳定性问题",
    3221225725: "进程崩溃：栈溢出",
    3221226505: "进程崩溃：栈缓冲区越界",
    3221225786: "进程被外部中断",
}

# ffmpeg 在 Windows 下常把负的 AVERROR(errno) 当退出码，按无符号 32 位呈现
ERRNO_HINTS = {
    -2: "找不到文件或路径（ENOENT），请检查文件是否被移动/删除",
    -5: "读写出错（EIO），可能是磁盘问题或文件损坏",
    -13: "没有访问权限（EACCES）",
    -22: "参数无效（EINVAL），请检查输入文件或命令参数",
    -28: "磁盘空间不足（ENOSPC）",
}


def describe_return_code(code):
    """把 ffmpeg 返回码翻译成可读说明"""
    if code is None:
        return "未取得返回码"

    # 0) 非 Windows 平台被信号强制结束时为负数
    if code < 0:
        return "{}（进程被信号 {} 终止）".format(code, -code)

    # 1) 系统级异常终止（崩溃）
    if 0xC0000000 <= code <= 0xC0000FFF:
        hint = NTSTATUS_HINTS.get(code, "进程被系统异常终止")
        return "{}（0x{:08X}：{}）".format(code, code, hint)

    # 2) 负 errno / 负的 AVERROR 被当成无符号数
    if code >= 0x80000000:
        signed = code - 0x100000000
        hint = ERRNO_HINTS.get(signed, "FFmpeg 内部错误码")
        return "{}（0x{:08X}，即 {}：{}）".format(code, code, signed, hint)

    # 3) 普通退出码
    if code == 1:
        return "1（FFmpeg 执行失败：参数、编码或输入文件问题）"
    return "{}（0x{:08X}）".format(code, code)


# 崩溃自动重试：仅针对进程级崩溃，普通报错重试也没有意义
CRASH_RETRY_TIMES = 1
CRASH_RETRY_DELAY = 3.0
TASK_INTERVAL = 0.2      # 任务之间的间隔（秒）：给系统一点时间回收句柄 / 显存，避免连续拉起进程时偶发崩溃


def is_crash_code(code):
    """返回码是否属于进程级崩溃（0xC0000000 ~ 0xC0000FFF）"""
    return isinstance(code, int) and 0xC0000000 <= code <= 0xC0000FFF


def suppress_windows_error_dialogs():
    """关闭 WER 崩溃弹窗。否则 ffmpeg 崩溃时进程会被对话框挂住，重试无从触发。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        SEM_FAILCRITICALERRORS = 0x0001
        SEM_NOGPFAULTERRORBOX = 0x0002
        SEM_NOOPENFILEERRORBOX = 0x8000
        ctypes.windll.kernel32.SetErrorMode(
            SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        )
    except Exception:
        pass

