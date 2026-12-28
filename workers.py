"""后台 Worker 线程与轨道 / 试压对话框。依赖 ffmpeg_core 与 PyQt5，不依赖主窗口。"""
import os
import re
import json
import time
import shutil
import tempfile
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import psutil
from PyQt5.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QCheckBox, QGroupBox, QMessageBox, QScrollArea, QTableWidget,
    QTableWidgetItem, QMenu, QComboBox, QProgressBar,
)
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QColor
from ffmpeg_core import (
    CREATE_NO_WINDOW, hidden_startupinfo, run_capture, ffprobe_json, norm_key,
    file_meta, inspect_streams, probe_stream_info, parse_hdr, even_pad_filter,
    subtitle_codec_allowed, parse_frame_rate, is_progress_line, seconds_to_hms,
    normalize_progress_line, smart_thresholds, supports_fps_mode, is_vfr,
    reveal_in_explorer, is_dovi, dovi_label,
    is_crash_code, describe_return_code, CRASH_RETRY_TIMES, CRASH_RETRY_DELAY,
    TASK_INTERVAL, SMART_BPP_SKIP, SMART_BPP_REVIEW, SMART_TRIAL_SECONDS,
    SMART_TRIAL_POINTS, SMART_TRIAL_SAVING, _FPS_MODE_SUPPORT,
)


def style_menu(menu):
    """让 QMenu 跟随全局 QSS：去掉系统边框并开透明底，圆角才会生效

    不调用的话菜单会沿用 Windows 原生样式，和界面里的卡片风格对不上。
    """
    menu.setWindowFlags(
        menu.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint
    )
    menu.setAttribute(Qt.WA_TranslucentBackground, True)


class FFmpegWorker(QThread):
    progress_signal = pyqtSignal(int, int)  # 当前进度, 总数
    log_signal = pyqtSignal(str)  # 日志输出
    finished_signal = pyqtSignal(list)  # 完成信号，携带每个任务的执行结果

    def __init__(self, tasks, output_notes=None):
        super().__init__()
        self.tasks = tasks  # 包含 (cmd, output_file) 的列表
        # 输出路径 -> 成功后要补打的一行说明（如关键帧对齐信息）
        self.output_notes = output_notes or {}
        self.process = None
        self._proc_lock = threading.Lock()   # 保护 process 的启动与停止，消除竞态
        self.is_paused = False
        self.is_stopped = False
        self.results = []   # 每个任务的执行台账

    def pause_process(self):
        """挂起当前 ffmpeg；返回是否真的暂停成功（任务间隔 / 未启动时返回 False）"""
        with self._proc_lock:
            proc = self.process
            if not proc or self.is_stopped or self.is_paused:
                return False
            try:
                psutil.Process(proc.pid).suspend()
                self.is_paused = True
                return True
            except Exception as e:
                self.log_signal.emit(f"⚠️ 暂停失败: {e}")
                return False

    def resume_process(self):
        """恢复已挂起的 ffmpeg；返回是否真的恢复成功"""
        with self._proc_lock:
            proc = self.process
            if not proc or self.is_stopped or not self.is_paused:
                return False
            try:
                psutil.Process(proc.pid).resume()
                self.is_paused = False
                return True
            except Exception as e:
                self.log_signal.emit(f"⚠️ 恢复失败: {e}")
                return False

    def stop_process(self):
        self.is_stopped = True
        with self._proc_lock:
            self.is_paused = False
            proc = self.process
            if not proc:
                return
            try:
                psutil.Process(proc.pid).resume()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass

    @staticmethod
    def _input_from_cmd(cmd):
        """从命令里取出第一个 -i 的输入路径（合并模式拿到的是临时列表文件）"""
        try:
            return cmd[cmd.index("-i") + 1]
        except (ValueError, IndexError):
            return ""

    @staticmethod
    def _file_meta(path):
        return file_meta(path)

    @classmethod
    def _cleanup_partial(cls, output_file, source_file, before_meta):
        """删除失败/中止产生的半成品。

        两条保护：不删源文件；执行前就存在且本次未被改动的文件（可能是上一次的成品）也不删。
        """
        try:
            if not output_file or not os.path.exists(output_file):
                return False
            if source_file and norm_key(output_file) == norm_key(source_file):
                return False
            after_meta = cls._file_meta(output_file)
            if after_meta is None:
                return False
            if before_meta is not None and after_meta == before_meta:
                return False
            os.remove(output_file)
            return True
        except OSError:
            return False

    def _wait_interruptible(self, seconds):
        """重试前的等待，期间可被停止操作打断"""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.is_stopped:
                return False
            time.sleep(0.2)
        return True

    def _run_attempt(self, cmd, output_file):
        """执行一次 ffmpeg，返回 (返回码, 是否被用户停止)"""
        # 智能音频占位符处理（用副本，避免重试时占位符已被清掉）
        if "__SMART_AUDIO__" in cmd:
            cmd = list(cmd)
            cmd.remove("__SMART_AUDIO__")
            input_file = self._input_from_cmd(cmd)
            audio_params = []
            if input_file:
                rates = self.get_audio_bitrates(input_file)
                if rates:
                    parts = []
                    for i, rate in enumerate(rates):
                        if rate > 192000:
                            audio_params.extend(
                                [f"-c:a:{i}", "aac", f"-b:a:{i}", "192k"]
                            )
                            parts.append("音轨{} {:.0f}k → AAC 192k".format(
                                i + 1, rate / 1000))
                        else:
                            audio_params.extend([f"-c:a:{i}", "copy"])
                            label = "码率未知" if rate <= 0 else "{:.0f}k".format(
                                rate / 1000)
                            parts.append("音轨{} {} → 直接复制".format(i + 1, label))
                    self.log_signal.emit("   🔊 音频智能控制: " + "；".join(parts))
                else:
                    self.log_signal.emit("   🔊 未读取到音轨码率，音频原样复制")
                    audio_params = ["-c:a", "copy"]
            else:
                audio_params = ["-c:a", "copy"]
            out_file = cmd[-1]
            cmd = cmd[:-1] + audio_params + [out_file]

        self.log_signal.emit(f"💻 执行命令: {subprocess.list2cmdline(cmd)}")

        # 启动进程与 stop_process 共用锁：若停止已先发生，这里不再拉起新进程；
        # 若这里先拉起，随后的 stop_process 一定能看到 process 并终止它
        with self._proc_lock:
            if self.is_stopped:
                return None, True
            self.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="ignore",
                startupinfo=hidden_startupinfo(),
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            self.is_paused = False
        proc = self.process

        last_emit = 0
        last_emitted = ""
        last_progress = ""
        try:
            for line in proc.stdout:
                # 如果中途被强制停止，直接跳出读取循环
                if self.is_stopped:
                    break

                line = line.strip()
                if not line:
                    continue

                if "error" in line.lower() or "warning" in line.lower():
                    self.log_signal.emit(line)
                    continue

                if is_progress_line(line):
                    # 进度行密度高，2 秒才显示一条，避免刷屏
                    text = normalize_progress_line(line)
                    last_progress = text
                    now = time.monotonic()
                    if now - last_emit >= 2.0:
                        self.log_signal.emit(text)
                        last_emit = now
                        last_emitted = text
                else:
                    self.log_signal.emit(line)
        except Exception as read_err:
            self.log_signal.emit(f"⚠️ 读取日志时发生中断: {read_err}")
        finally:
            # 安全地等待并关闭
            try:
                proc.wait()
            finally:
                if proc.stdout:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                with self._proc_lock:
                    if self.process is proc:
                        self.process = None

        # 补发最后一条进度（例如收尾的 Lsize 行），已经显示过的不重复打印
        if last_progress and last_progress != last_emitted:
            self.log_signal.emit(last_progress)

        return proc.returncode, self.is_stopped

    def run(self):
        total = len(self.tasks)
        self.results = []
        max_attempts = 1 + CRASH_RETRY_TIMES

        for idx, (cmd, output_file) in enumerate(self.tasks):
            if self.is_stopped:
                break

            # 上一个进程刚退出就立刻拉起下一个时，句柄/显存可能还没回收完，
            # 留一点间隔更稳；等待期间点「停止」可以立刻退出
            if idx > 0 and TASK_INTERVAL > 0:
                if not self._wait_interruptible(TASK_INTERVAL):
                    break

            self.log_signal.emit(f"\n[{idx+1}/{total}] 开始处理: {os.path.basename(output_file)}")

            # 本任务执行台账：成功/失败、返回码、尝试次数
            record = {
                "output": output_file,
                "code": None,
                "ok": False,
                "stopped": False,
                "error": "",
                "attempts": 0,
                "retried": False,
            }
            source_file = self._input_from_cmd(cmd)
            attempt = 0

            while attempt < max_attempts:
                attempt += 1
                record["attempts"] = attempt
                if attempt > 1:
                    self.log_signal.emit(
                        f"🔄 第 {attempt}/{max_attempts} 次尝试: {os.path.basename(output_file)}"
                    )

                before_meta = self._file_meta(output_file)
                try:
                    return_code, aborted = self._run_attempt(cmd, output_file)
                except Exception as e:
                    record["error"] = str(e)
                    self.log_signal.emit(f"❌ 发生严重异常: {str(e)}")
                    with self._proc_lock:
                        self.process = None
                    if self._cleanup_partial(output_file, source_file, before_meta):
                        self.log_signal.emit(f"🧹 已清理半成品: {os.path.basename(output_file)}")
                    break

                # 用户中途点了停止
                if aborted:
                    cleaned = self._cleanup_partial(output_file, source_file, before_meta)
                    self.log_signal.emit(
                        "⏹ 任务被终止"
                        + (f"，已清理半成品: {os.path.basename(output_file)}" if cleaned else "")
                    )
                    record["stopped"] = True
                    record["error"] = "任务被手动停止"
                    break

                record["code"] = return_code

                if return_code == 0:
                    record["ok"] = True
                    record["retried"] = attempt > 1
                    prefix = "✅ 重试后成功" if attempt > 1 else "✅ 成功"
                    self.log_signal.emit(f"{prefix}: {os.path.basename(output_file)}")
                    note = self.output_notes.get(norm_key(output_file))
                    if note:
                        self.log_signal.emit("   🎯 关键帧：" + note)
                    break

                # 失败：一律清理半成品
                cleaned = self._cleanup_partial(output_file, source_file, before_meta)

                # 仅进程级崩溃才自动重试，普通报错直接失败
                if is_crash_code(return_code) and attempt < max_attempts:
                    self.log_signal.emit(
                        f"⚠️ 异常退出: {os.path.basename(output_file)} "
                        f"返回码 {describe_return_code(return_code)}"
                        + ("，已清理半成品" if cleaned else "")
                    )
                    self.log_signal.emit(
                        f"⏳ {int(CRASH_RETRY_DELAY)} 秒后自动重试"
                        f"（第 {attempt + 1}/{max_attempts} 次）"
                    )
                    if not self._wait_interruptible(CRASH_RETRY_DELAY):
                        record["stopped"] = True
                        record["error"] = "重试等待期间被停止"
                        break
                    continue

                self.log_signal.emit(
                    f"❌ 失败: {os.path.basename(output_file)} "
                    f"返回码 {describe_return_code(return_code)}"
                    + ("，已清理半成品" if cleaned else "")
                )
                break

            self.results.append(record)
            self.progress_signal.emit(idx + 1, total)

        self.finished_signal.emit(self.results)

    def get_audio_bitrates(self, file_path):
        """按顺序获取所有音频流的码率(bps)，读不到的单条记为 0"""
        try:
            ffprobe_path = shutil.which("ffprobe")
            if not ffprobe_path:
                return []
            data = ffprobe_json(
                ffprobe_path, file_path,
                ["-select_streams", "a", "-show_streams",
                 "-show_entries", "stream=bit_rate"],
                timeout=5,
            )
            rates = []
            for stream in data.get("streams") or []:
                try:
                    rates.append(int(float(stream.get("bit_rate") or 0)))
                except (TypeError, ValueError):
                    rates.append(0)
            return rates
        except Exception:
            return []

class DurationWorker(QThread):
    """后台读取媒体时长和文件大小，避免阻塞 UI"""
    result_signal = pyqtSignal(str, float, float)   # file_path, duration, size_mb

    def __init__(self, ffprobe_path, file_path):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.file_path = file_path

    def run(self):
        if not self.ffprobe_path:
            return
        try:
            result = run_capture(
                [self.ffprobe_path, "-v", "quiet",
                 "-show_entries", "format=duration",
                 "-of", "csv=p=0", self.file_path],
                timeout=10,
            )
            duration = float(result.stdout.strip())

            # 取文件大小（MB）
            try:
                size_mb = os.path.getsize(self.file_path) / 1024 / 1024
            except OSError:
                size_mb = 0.0

            self.result_signal.emit(self.file_path, duration, size_mb)
        except Exception:
            pass

class MediaInfoWorker(QThread):
    """后台批量读取媒体信息，避免阻塞 UI"""
    info_signal = pyqtSignal(str)       # 每行日志
    finished_signal = pyqtSignal()      # 全部完成

    def __init__(self, ffprobe_path, files):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.files = files

    def probe_one(self, file_path):
        """用 ffprobe 获取完整媒体信息，返回字典"""
        if not self.ffprobe_path:
            return {"error": "未找到 ffprobe，请检查 FFmpeg 环境"}
        try:
            return ffprobe_json(
                self.ffprobe_path, file_path,
                ["-show_format", "-show_streams"], timeout=15,
            )
        except Exception as e:
            return {"error": str(e)}

    def run(self):
        self.info_signal.emit("=" * 60)
        self.info_signal.emit(f"📽️ 媒体信息查询（共 {len(self.files)} 个文件）")
        self.info_signal.emit("=" * 60)

        for file_path in self.files:
            info = self.probe_one(file_path)
            if "error" in info:
                self.info_signal.emit(f"\n❌ {os.path.basename(file_path)}")
                self.info_signal.emit(f"   错误: {info['error']}")
                continue

            self.info_signal.emit(f"\n📁 文件: {os.path.basename(file_path)}")
            self.info_signal.emit(f"   路径: {file_path}")

            fmt = info.get("format", {})

            try:
                duration = float(fmt.get("duration", 0))
                duration_str = "{} ({:.2f} 秒)".format(
                    seconds_to_hms(duration, with_ms=False), duration
                )
            except (ValueError, TypeError):
                duration_str = "未知"

            try:
                size_str = f"{int(fmt.get('size', 0)) / 1024 / 1024:.2f} MB"
            except (ValueError, TypeError):
                size_str = "未知"

            try:
                bit_rate_str = f"{int(fmt.get('bit_rate', 0)) / 1000:.0f} kbps"
            except (ValueError, TypeError):
                bit_rate_str = "未知"

            self.info_signal.emit(f"   格式: {fmt.get('format_long_name', '未知')}")
            self.info_signal.emit(f"   时长: {duration_str}")
            self.info_signal.emit(f"   大小: {size_str}")
            self.info_signal.emit(f"   总码率: {bit_rate_str}")

            for stream in info.get("streams", []):
                codec_type = stream.get("codec_type", "")
                index = stream.get("index", "?")
                codec = stream.get("codec_name", "未知")

                if codec_type == "video":
                    self.info_signal.emit(f"   🎬 视频流 #{index}:")
                    self.info_signal.emit(f"      编码: {codec}")
                    self.info_signal.emit(f"      分辨率: {stream.get('width')}x{stream.get('height')}")
                    self.info_signal.emit(f"      帧率: {stream.get('r_frame_rate', '未知')}")
                    self.info_signal.emit(f"      像素格式: {stream.get('pix_fmt', '未知')}")
                elif codec_type == "audio":
                    self.info_signal.emit(f"   🔊 音频流 #{index}:")
                    self.info_signal.emit(f"      编码: {codec}")
                    self.info_signal.emit(f"      采样率: {stream.get('sample_rate', '未知')} Hz")
                    self.info_signal.emit(f"      声道数: {stream.get('channels', '未知')}")
                elif codec_type == "subtitle":
                    self.info_signal.emit(f"   📝 字幕流 #{index}:")
                    self.info_signal.emit(f"      编码: {codec}")

        self.info_signal.emit("\n" + "=" * 60 + "\n")
        self.finished_signal.emit()

class OverheadScannerWorker(QThread):
    """后台扫描文件冗余度"""
    log_signal = pyqtSignal(str)
    finished_signal = pyqtSignal()

    def __init__(self, ffprobe_path, files):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.files = files

    def run(self):
        self.log_signal.emit("=" * 60)
        self.log_signal.emit(f"🔍 开始扫描文件冗余度（共 {len(self.files)} 个文件）")
        self.log_signal.emit("=" * 60)

        for file_path in self.files:
            filename = os.path.basename(file_path)
            try:
                result = run_capture(
                    [self.ffprobe_path, "-v", "error",
                     "-show_entries", "format=bit_rate,size,duration",
                     "-show_entries", "stream=codec_type,bit_rate",
                     "-of", "json", file_path],
                    timeout=15, check=True,
                )
                d = json.loads(result.stdout)

                # 计算容器总码率
                fmt = d.get("format", {})
                fmt_rate_str = fmt.get("bit_rate", "0")

                # 兼容某些容器没有 bit_rate 的情况，用大小和时长反推
                if fmt_rate_str in ("0", "N/A") and "size" in fmt and "duration" in fmt:
                    try:
                        size = int(fmt["size"])
                        duration = float(fmt["duration"])
                        fmt_rate = (size * 8) / duration if duration > 0 else 0
                    except (TypeError, ValueError, ZeroDivisionError):
                        fmt_rate = 0
                else:
                    try:
                        fmt_rate = int(float(fmt_rate_str))
                    except (TypeError, ValueError):
                        fmt_rate = 0

                # 计算音视频流码率之和
                stream_rate = 0
                for s in d.get("streams", []):
                    if s.get("codec_type") in ("video", "audio"):
                        br = s.get("bit_rate", "0")
                        try:
                            stream_rate += int(float(br))
                        except (TypeError, ValueError):
                            pass

                # 判断冗余度
                if fmt_rate > 0 and stream_rate > 0:
                    overhead = (fmt_rate - stream_rate) / fmt_rate * 100
                    
                    # 防止某些 VBR 流码率虚高导致负数
                    if overhead < 0:
                        overhead = 0.0
                        
                    if overhead > 15:
                        status = "⚠️ 存在明显封装冗余或垃圾数据"
                    else:
                        status = "✅ 码率匹配正常"
                        
                    self.log_signal.emit(f"📄 {filename}")
                    self.log_signal.emit(f"   容器总码率: {fmt_rate/1e6:.2f} Mbps | 流码率之和: {stream_rate/1e6:.2f} Mbps")
                    self.log_signal.emit(f"   冗余占比: {overhead:.1f}% - {status}")
                else:
                    self.log_signal.emit(f"📄 {filename}")
                    self.log_signal.emit("   ❓ 无法计算（可能缺少元数据或流码率信息）")
                    
            except Exception as e:
                self.log_signal.emit(f"📄 {filename}")
                self.log_signal.emit(f"   ❌ 扫描失败: {str(e)}")
                
            self.log_signal.emit("")  # 空行分隔

        self.log_signal.emit("=" * 60 + "\n")
        self.finished_signal.emit()

class TrackProbeWorker(QThread):
    """后台读取单个文件的轨道列表（视频/音频/字幕/附件）"""
    result_signal = pyqtSignal(dict)

    def __init__(self, ffprobe_path, file_path):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.file_path = file_path
        self.is_stopped = False
        self._proc = None
        self._proc_lock = threading.Lock()

    def stop_process(self):
        self.is_stopped = True
        with self._proc_lock:
            proc = self._proc
            if proc:
                try:
                    proc.terminate()
                except Exception:
                    pass

    def run(self):
        if not self.ffprobe_path:
            self.result_signal.emit({"error": "未找到 ffprobe，无法读取轨道信息"})
            return
        with self._proc_lock:
            if self.is_stopped:
                return
            try:
                proc = subprocess.Popen(
                    [self.ffprobe_path, "-v", "error",
                     "-print_format", "json",
                     "-show_streams", "-show_format",
                     self.file_path],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, encoding="utf-8", errors="ignore",
                    startupinfo=hidden_startupinfo(),
                    creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                self._proc = proc
            except Exception as e:
                self.result_signal.emit({"error": str(e)})
                return
        try:
            out, _ = proc.communicate(timeout=20)
            if self.is_stopped:
                return
            if proc.returncode != 0:
                self.result_signal.emit({
                    "error": "ffprobe 退出码 {}".format(proc.returncode)
                })
                return
            self.result_signal.emit(self._parse(json.loads(out or "{}")))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            if not self.is_stopped:
                self.result_signal.emit({"error": "读取轨道信息超时"})
        except Exception as e:
            if not self.is_stopped:
                self.result_signal.emit({"error": str(e)})
        finally:
            with self._proc_lock:
                if self._proc is proc:
                    self._proc = None

    def _parse(self, data):
        tracks = []
        counters = {}
        for s in data.get("streams", []):
            kind = s.get("codec_type", "")
            if kind not in ("video", "audio", "subtitle", "attachment"):
                continue

            disp = s.get("disposition", {}) or {}
            # 封面图在 mp4 里是 video 流，归到附件，避免显示成"第二条视频轨"
            if kind == "video" and disp.get("attached_pic"):
                kind = "attachment"

            counters[kind] = counters.get(kind, 0) + 1
            tags = s.get("tags", {}) or {}
            tracks.append({
                "index": s.get("index", -1),
                "kind": kind,
                "ordinal": counters[kind],
                "codec": s.get("codec_name", "未知"),
                "lang": (tags.get("language") or "").strip(),
                "title": (tags.get("title") or "").strip(),
                "channels": s.get("channels", 0),
                "sample_rate": s.get("sample_rate", ""),
                "bitrate": self._kbps(s.get("bit_rate")),
                "width": s.get("width", 0),
                "height": s.get("height", 0),
                "fps": self._fps(s.get("r_frame_rate")),
                "default": bool(disp.get("default", 0)),
                "forced": bool(disp.get("forced", 0)),
            })

        fmt = data.get("format", {}) or {}
        return {
            "path": self.file_path,
            "tracks": tracks,
            "format": fmt,
            "error": "",
        }

    @staticmethod
    def _kbps(value):
        try:
            v = int(float(value))
            return f"{v // 1000} kbps" if v > 0 else ""
        except (TypeError, ValueError):
            return ""

    @staticmethod
    def _fps(value):
        try:
            num, den = str(value).split("/")
            fps = float(num) / float(den)
            return f"{fps:.0f} fps" if fps > 0 else ""
        except (ValueError, ZeroDivisionError, AttributeError):
            return ""


class TrackDialog(QDialog):
    """轨道管理：勾选要保留的音轨/字幕轨，确定后由主窗口执行无编码重封装"""

    def __init__(self, parent=None, file_path="", ffprobe_path=None):
        super().__init__(parent)
        self.setWindowTitle("轨道管理")
        self.resize(720, 540)
        self.setMinimumSize(620, 420)

        self.file_path = file_path
        self.ffprobe_path = ffprobe_path
        self.ext = os.path.splitext(file_path)[1].lower()
        self.plan = None          # 确定后写回主窗口
        self.info = None
        self.checks = {}          # 绝对流索引 -> (QCheckBox, track)
        self._worker = None

        outer = QVBoxLayout(self)
        outer.setSpacing(8)

        self.lbl_title = QLabel(f"文件：{os.path.basename(file_path)}")
        self.lbl_title.setStyleSheet("font-weight: bold;")
        outer.addWidget(self.lbl_title)

        self.lbl_meta = QLabel("正在读取轨道信息…")
        self.lbl_meta.setStyleSheet("color: #666;")
        outer.addWidget(self.lbl_meta)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.inner = QWidget()
        self.tracks_layout = QVBoxLayout(self.inner)
        self.tracks_layout.setSpacing(8)
        self.scroll.setWidget(self.inner)
        outer.addWidget(self.scroll, 1)

        self.lbl_hint = QLabel(
            "勾选 = 保留，取消 = 删除。全程 -c copy，不重新编码，画面与原片完全一致。"
        )
        self.lbl_hint.setStyleSheet("color: #666;")
        outer.addWidget(self.lbl_hint)

        btn_row = QHBoxLayout()
        self.btn_all = QPushButton("全选")
        self.btn_none = QPushButton("全不选")
        self.btn_ok = QPushButton("确定")
        self.btn_ok.setObjectName("primaryButton")
        self.btn_ok.setEnabled(False)
        self.btn_cancel = QPushButton("取消")
        btn_row.addWidget(self.btn_all)
        btn_row.addWidget(self.btn_none)
        btn_row.addStretch()
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_ok)
        outer.addLayout(btn_row)

        self.btn_all.clicked.connect(lambda: self._set_all(True))
        self.btn_none.clicked.connect(lambda: self._set_all(False))
        self.btn_ok.clicked.connect(self._on_ok)
        self.btn_cancel.clicked.connect(self.reject)

        self._start_probe()

    def _start_probe(self):
        self._worker = TrackProbeWorker(self.ffprobe_path, self.file_path)
        self._worker.result_signal.connect(self._on_probed)
        self._worker.start()

    def _on_probed(self, info):
        self.info = info
        if info.get("error"):
            self.lbl_meta.setText(f"❌ 读取失败：{info['error']}")
            return

        self.lbl_meta.setText(self._meta_text(info))
        self._build_rows(info)
        self.btn_ok.setEnabled(True)

    def _meta_text(self, info):
        fmt = info.get("format", {}) or {}
        try:
            total = int(float(fmt.get("duration", 0) or 0))
            duration = f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"
        except (TypeError, ValueError):
            duration = "未知时长"

        counts = {}
        for t in info.get("tracks", []):
            counts[t["kind"]] = counts.get(t["kind"], 0) + 1

        parts = [self.ext.lstrip(".").upper() or "未知容器", duration]
        if counts.get("video"):
            parts.append(f"视频 {counts['video']} 条")
        if counts.get("audio"):
            parts.append(f"音频 {counts['audio']} 条")
        if counts.get("subtitle"):
            parts.append(f"字幕 {counts['subtitle']} 条")
        if counts.get("attachment"):
            parts.append(f"附件 {counts['attachment']} 个")
        return " · ".join(parts) + "　（索引按文件内流序号）"

    def _build_rows(self, info):
        tracks = info.get("tracks", [])

        video = [t for t in tracks if t["kind"] == "video"]
        if video:
            box = QGroupBox(f"视频轨（{len(video)} 条，不可删除）")
            lay = QVBoxLayout(box)
            for t in video:
                lay.addWidget(QLabel(self._row_text(t, "V")))
            for i in range(lay.count()):
                lay.itemAt(i).widget().setStyleSheet("color: #888;")
            self.tracks_layout.addWidget(box)

        audio = [t for t in tracks if t["kind"] == "audio"]
        box = QGroupBox(f"音频轨（{len(audio)} 条）")
        lay = QVBoxLayout(box)
        if not audio:
            empty = QLabel("此文件没有音频轨")
            empty.setStyleSheet("color: #888;")
            lay.addWidget(empty)
        for t in audio:
            cb = QCheckBox(self._row_text(t, "A"))
            cb.setChecked(True)
            lay.addWidget(cb)
            self.checks[t["index"]] = (cb, t)
        self.tracks_layout.addWidget(box)

        subs = [t for t in tracks if t["kind"] == "subtitle"]
        box = QGroupBox(f"字幕轨（{len(subs)} 条）")
        lay = QVBoxLayout(box)
        if not subs:
            empty = QLabel("此文件没有字幕轨")
            empty.setStyleSheet("color: #888;")
            lay.addWidget(empty)
        for t in subs:
            cb = QCheckBox(self._row_text(t, "S"))
            if subtitle_codec_allowed(self.ext, t["codec"]):
                cb.setChecked(True)
            else:
                # 容器装不下这种字幕编码，只能删除，避免执行时报错
                cb.setChecked(False)
                cb.setEnabled(False)
                cb.setText(cb.text() + "　—— 当前容器不支持该编码，只能删除")
                cb.setStyleSheet("color: #999;")
            lay.addWidget(cb)
            self.checks[t["index"]] = (cb, t)
        self.tracks_layout.addWidget(box)

        attachments = [t for t in tracks if t["kind"] == "attachment"]
        if attachments:
            note = QLabel(
                f"附件 {len(attachments)} 个（字体、封面等），"
                + ("输出 MKV 时自动原样保留" if self.ext == ".mkv" else "当前容器不保留附件")
            )
            note.setStyleSheet("color: #888;")
            self.tracks_layout.addWidget(note)

        self.tracks_layout.addStretch()

    @staticmethod
    def _row_text(t, prefix):
        parts = [f"{prefix}{t['ordinal']}", t["codec"]]
        if t.get("lang"):
            parts.append(t["lang"])
        if t.get("title"):
            parts.append(t["title"])
        if t["kind"] == "video":
            if t.get("width") and t.get("height"):
                parts.append(f"{t['width']}×{t['height']}")
            if t.get("fps"):
                parts.append(t["fps"])
        if t["kind"] == "audio":
            if t.get("channels"):
                parts.append(f"{t['channels']} 声道")
        if t.get("bitrate"):
            parts.append(t["bitrate"])
        if t.get("default"):
            parts.append("default")
        if t.get("forced"):
            parts.append("forced")
        return "   ".join(parts)

    def _set_all(self, checked):
        for cb, _ in self.checks.values():
            if cb.isEnabled():
                cb.setChecked(checked)

    def _on_ok(self):
        keep = [t["index"] for t in self.info.get("tracks", []) if t["kind"] == "video"]
        keep_audio, keep_sub = [], []
        default_audio, default_sub = None, None

        for idx, (cb, t) in self.checks.items():
            if t["kind"] == "audio" and t.get("default"):
                default_audio = idx
            if t["kind"] == "subtitle" and t.get("default"):
                default_sub = idx
            if cb.isChecked():
                keep.append(idx)
                if t["kind"] == "audio":
                    keep_audio.append(idx)
                elif t["kind"] == "subtitle":
                    keep_sub.append(idx)

        if not keep_audio:
            res = QMessageBox.question(
                self, "确认删除音频",
                "没有保留任何音频轨，输出的视频将没有声音。\n\n确定继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if res != QMessageBox.Yes:
                return

        try:
            size = os.path.getsize(self.file_path)
            mtime = os.path.getmtime(self.file_path)
        except OSError as e:
            QMessageBox.warning(self, "提示", f"无法读取源文件信息：{e}")
            return

        self.plan = {
            "path": self.file_path,
            "size": size,
            "mtime": mtime,
            "keep": sorted(keep),
            "keep_audio": keep_audio,
            "keep_sub": keep_sub,
            # 原默认轨被删掉时，把剩下的第一条同类型轨设为默认
            "fix_default_audio": bool(keep_audio) and default_audio is not None
                                 and default_audio not in keep_audio,
            "fix_default_sub": bool(keep_sub) and default_sub is not None
                               and default_sub not in keep_sub,
        }
        self.accept()

    def _stop_worker(self):
        worker = self._worker
        if worker is None:
            return
        if worker.isRunning():
            worker.stop_process()
            if not worker.wait(3000):
                worker.terminate()
                worker.wait(1000)
        self._worker = None

    def reject(self):
        self._stop_worker()
        super().reject()

    def closeEvent(self, event):
        # 先终止探测进程并等线程退出，避免 QThread 在运行中被销毁
        self._stop_worker()
        super().closeEvent(event)


SCAN_CONCURRENCY = 4      # 批量 ffprobe 探测的有限并发（保持顺序无关，结果仍按原顺序归档）


class SmartScanWorker(QThread):
    """后台计算 bpp。接口与 FFmpegWorker 对齐，便于复用暂停 / 停止按钮。"""
    progress_signal = pyqtSignal(int, int)     # 已检测数, 总数
    finished_signal = pyqtSignal(list, bool)   # 结果列表, 是否被取消

    def __init__(self, ffprobe_path, files):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.files = files
        self.is_paused = False
        self.is_stopped = False
        self.results = []

    def pause_process(self):
        if self.is_stopped:
            return False
        self.is_paused = True
        return True

    def resume_process(self):
        if not self.is_paused:
            return False
        self.is_paused = False
        return True

    def stop_process(self):
        self.is_stopped = True
        self.is_paused = False

    def _paused_gate(self):
        while self.is_paused and not self.is_stopped:
            time.sleep(0.1)
        return not self.is_stopped

    def run(self):
        total = len(self.files)
        ordered = []
        pending = {}
        iterator = iter(enumerate(self.files))
        exhausted = False
        pool = ThreadPoolExecutor(
            max_workers=SCAN_CONCURRENCY, thread_name_prefix="smart-scan"
        )

        def collect(futures):
            for fut in futures:
                idx, path = pending.pop(fut)
                try:
                    item = fut.result()
                except Exception as e:
                    item = self._base_item(path)
                    item["reason"] = "检测异常：{}".format(e)
                ordered.append((idx, item))
                self.progress_signal.emit(len(ordered), total)

        try:
            while True:
                while (not exhausted and not self.is_stopped
                       and len(pending) < SCAN_CONCURRENCY):
                    if not self._paused_gate():
                        break
                    try:
                        idx, path = next(iterator)
                    except StopIteration:
                        exhausted = True
                        break
                    pending[pool.submit(self.scan_one, path)] = (idx, path)
                if not pending:
                    if self.is_stopped or exhausted:
                        break
                    continue
                done, _ = wait(
                    list(pending.keys()), timeout=0.1,
                    return_when=FIRST_COMPLETED,
                )
                if done:
                    collect(done)
                if self.is_stopped:
                    for fut in list(pending):
                        if fut.cancel():
                            pending.pop(fut)
                    break
            while pending and not self.is_stopped:
                done, _ = wait(
                    list(pending.keys()), timeout=0.1,
                    return_when=FIRST_COMPLETED,
                )
                if done:
                    collect(done)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            ordered.sort(key=lambda pair: pair[0])
            results = [item for _idx, item in ordered]
            self.results = results
            self.finished_signal.emit(results, self.is_stopped)

    def _base_item(self, path):
        return {
            "path": path,
            "name": os.path.basename(path),
            "ok": False,
            "reason": "",
            "codec": "",
            "encoder": "",
            "width": 0,
            "height": 0,
            "fps": 0.0,
            "r_fps": 0.0,
            "avg_fps": 0.0,
            "vfr": False,
            "duration": 0.0,
            "size": 0,
            "audio_bitrate": 0,
            "trial": None,
            "bitrate": 0,
            "bitrate_source": "",
            "bpp": 0.0,
            "factor": 1.0,
            "skip": SMART_BPP_SKIP,
            "review": SMART_BPP_REVIEW,
            "verdict": "error",
            "hdr": parse_hdr({}),
            "audio_ok": True,        # 所有音轨都能 -c:a copy 进 MP4
            "audio_bad": [],         # 不兼容的音轨描述，用于改 MKV 时提示
            "subs": [],              # 字幕流列表：[{index, codec}]，压缩时决定字幕策略
        }

    def scan_one(self, path):
        item = self._base_item(path)

        if not self.ffprobe_path:
            item["reason"] = "未找到 ffprobe"
            return item

        try:
            data = ffprobe_json(
                self.ffprobe_path, path, ["-show_streams", "-show_format"]
            )
        except subprocess.CalledProcessError:
            item["reason"] = "无法读取（损坏/不支持）"
            return item
        except Exception as e:
            item["reason"] = f"读取失败：{e}"
            return item

        video = None
        for s in data.get("streams", []):
            disp = s.get("disposition", {}) or {}
            if s.get("codec_type") == "video" and not disp.get("attached_pic"):
                video = s
                break
        if video is None:
            item["reason"] = "没有视频流"
            return item

        fmt = data.get("format", {}) or {}
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        # bpp 用平均帧率算更贴近真实内容；名义帧率只用来判断 VFR
        r_fps = parse_frame_rate(video.get("r_frame_rate"))
        avg_fps = parse_frame_rate(video.get("avg_frame_rate"))
        fps = avg_fps or r_fps
        vfr = is_vfr(r_fps, avg_fps)

        duration = self._float(fmt.get("duration"))
        size = self._int(fmt.get("size"))
        if size <= 0:
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
        audio_rate = 0
        for s in data.get("streams", []):
            if s.get("codec_type") == "audio":
                audio_rate += self._int(s.get("bit_rate"))

        # 与 probe_stream_info 共用同一套 HDR / 音轨兼容 / 字幕判断，避免口径漂移
        inspected = inspect_streams(self.ffprobe_path, path, data)
        hdr = inspected["hdr"]
        audio_ok = inspected["audio_ok"]
        audio_bad = inspected["audio_bad"]

        vbitrate = self._int(video.get("bit_rate"))
        source = "视频流码率"
        if vbitrate <= 0:
            total_rate = self._int(fmt.get("bit_rate"))
            if total_rate <= 0:
                if size > 0 and duration > 0:
                    total_rate = int(size * 8 / duration)
            if total_rate > 0:
                if 0 < audio_rate < total_rate:
                    vbitrate = total_rate - audio_rate
                    source = "总码率减音频"
                else:
                    vbitrate = total_rate
                    source = "总码率估算"

        item.update({
            "codec": video.get("codec_name", "未知"),
            "encoder": (video.get("tags", {}) or {}).get("encoder", ""),
            "width": width,
            "height": height,
            "fps": fps,
            "r_fps": r_fps,
            "avg_fps": avg_fps,
            "vfr": vfr,
            "duration": duration,
            "size": size,
            "audio_bitrate": audio_rate,
            "audio_ok": audio_ok,
            "audio_bad": audio_bad,
            "subs": inspected["subs"],
            "bitrate": vbitrate,
            "bitrate_source": source,
            "hdr": hdr,
        })

        if width <= 0 or height <= 0:
            item["reason"] = "分辨率无效"
            return item
        if fps <= 0:
            item["reason"] = "帧率无效"
            return item
        if vbitrate <= 0:
            item["reason"] = "无法获取视频码率"
            return item

        bpp = vbitrate / (width * height * fps)
        factor, skip, review = smart_thresholds(item["codec"], item["encoder"])
        if is_dovi(hdr):
            # 杜比视界重编码会丢掉 DOVI 配置与 RPU，不管 bpp 多少一律跳过
            verdict = "dovi"
        elif vfr and bpp < review:
            # VFR 的 bpp 不可靠（帧率口径不一致 + 帧间冗余高），交给试压判断
            verdict = "vfr"
        elif bpp < skip:
            verdict = "skip"
        elif bpp < review:
            verdict = "review"
        else:
            verdict = "ok"

        item.update({
            "ok": True,
            "bpp": bpp,
            "factor": factor,
            "skip": skip,
            "review": review,
            "verdict": verdict,
        })
        return item

    @staticmethod
    def _int(value):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _float(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0


class KeyframeAlignWorker(QThread):
    """批量查询关键帧，把截取起点对齐到不超过该时间的前一个关键帧"""

    progress_signal = pyqtSignal(int, int)      # 已完成, 总数
    finished_signal = pyqtSignal(dict)          # 路径 -> {requested, actual, ok, reason}

    def __init__(self, ffprobe_path, files, request_seconds):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.files = files
        self.request = request_seconds
        self.is_stopped = False
        self._proc = None

    def stop_process(self):
        self.is_stopped = True
        proc = self._proc
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass

    def run(self):
        total = len(self.files)
        results = {}
        try:
            for idx, path in enumerate(self.files):
                if self.is_stopped:
                    break
                try:
                    results[path] = self._align_one(path)
                except Exception as e:
                    results[path] = {
                        "requested": self.request, "actual": None, "ok": False,
                        "reason": "关键帧查询异常：{}".format(e),
                    }
                self.progress_signal.emit(idx + 1, total)
        finally:
            self.finished_signal.emit(results)

    def _align_one(self, path):
        times, error = self._keyframes(path)
        if not times:
            return {
                "requested": self.request, "actual": None, "ok": False,
                "reason": error or "没有读到关键帧信息",
            }
        limit = self.request + 0.001
        chosen = None
        for value in sorted(times):
            if value <= limit:
                chosen = value
            else:
                break
        if chosen is None:          # 起点早于第一个关键帧，用第一个
            chosen = min(times)
        return {"requested": self.request, "actual": chosen, "ok": True, "reason": ""}

    def _keyframes(self, path):
        if not self.ffprobe_path:
            return [], "未找到 ffprobe"
        if self.is_stopped:
            return [], ""
        try:
            proc = subprocess.Popen(
                [self.ffprobe_path, "-v", "error", "-select_streams", "v:0",
                 "-skip_frame", "nokey", "-show_entries", "frame=pts_time",
                 "-of", "csv=p=0", path],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="ignore",
                startupinfo=hidden_startupinfo(),
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:
            return [], str(e)

        self._proc = proc
        if self.is_stopped:
            # stop_process 可能在 Popen 之前就执行过了，这里补一刀
            try:
                proc.terminate()
            except Exception:
                pass
        times = []
        try:
            for line in proc.stdout:
                if self.is_stopped:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    break
                text = line.strip().rstrip(",")
                if not text:
                    continue
                try:
                    times.append(float(text))
                except ValueError:
                    continue
            proc.wait()
        finally:
            self._proc = None
        if self.is_stopped:
            return [], ""
        return times, ""


class HDRScanWorker(QThread):
    """重编码前读动态范围

    HDR 与 SDR 的位深、色彩标记、x265 参数都不同，一批文件里可能混着两种，
    所以必须逐文件判断，不能整批套一套参数。
    """

    progress_signal = pyqtSignal(int, int)      # 已完成, 总数
    finished_signal = pyqtSignal(dict)          # normpath -> hdr 信息
    log_signal = pyqtSignal(str)                # 逐文件判定结果

    def __init__(self, ffprobe_path, files):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.files = files
        self.is_stopped = False
        self.is_paused = False
        self.audio_compat = {}      # norm_key -> (能否直拷进 MP4, 不兼容音轨描述)
        self.dims = {}              # norm_key -> (宽, 高)，给奇数尺寸补边用
        self.sub_info = {}          # norm_key -> 字幕流列表，压缩时决定字幕策略
        self.meta = {}              # norm_key -> (size, mtime)，缓存签名

    def pause_process(self):
        if self.is_stopped:
            return False
        self.is_paused = True
        return True

    def resume_process(self):
        if not self.is_paused:
            return False
        self.is_paused = False
        return True

    def stop_process(self):
        self.is_stopped = True
        self.is_paused = False

    def _probe_one(self, path):
        try:
            return probe_stream_info(self.ffprobe_path, path), ""
        except Exception as e:
            return {
                "hdr": parse_hdr({}), "audio_ok": True, "audio_bad": [],
                "width": 0, "height": 0, "subs": [],
            }, "探测异常，按 SDR 处理（{}）".format(e)

    def run(self):
        total = len(self.files)
        results = {}
        done_count = 0
        pending = {}
        iterator = iter(enumerate(self.files))
        exhausted = False
        pool = ThreadPoolExecutor(
            max_workers=SCAN_CONCURRENCY, thread_name_prefix="hdr-scan"
        )

        def collect(futures):
            nonlocal done_count
            for fut in futures:
                idx, path = pending.pop(fut)
                try:
                    info, err = fut.result()
                except Exception as e:
                    info = {
                        "hdr": parse_hdr({}), "audio_ok": True, "audio_bad": [],
                        "width": 0, "height": 0, "subs": [],
                    }
                    err = "探测异常，按 SDR 处理（{}）".format(e)
                if err:
                    self.log_signal.emit(
                        "  ⚠️ {}：{}".format(os.path.basename(path), err)
                    )
                hdr = info["hdr"]
                key = norm_key(path)
                results[key] = hdr
                self.audio_compat[key] = (info["audio_ok"], info["audio_bad"])
                self.dims[key] = (info.get("width", 0), info.get("height", 0))
                self.sub_info[key] = info.get("subs", [])
                meta = file_meta(path)
                if meta is not None:
                    self.meta[key] = meta
                self.log_signal.emit(self._fmt(path, hdr))
                done_count += 1
                self.progress_signal.emit(done_count, total)

        try:
            while True:
                while (not exhausted and not self.is_stopped
                       and len(pending) < SCAN_CONCURRENCY):
                    if self.is_paused:
                        while self.is_paused and not self.is_stopped:
                            time.sleep(0.1)
                    if self.is_stopped:
                        break
                    try:
                        idx, path = next(iterator)
                    except StopIteration:
                        exhausted = True
                        break
                    pending[pool.submit(self._probe_one, path)] = (idx, path)
                if not pending:
                    if self.is_stopped or exhausted:
                        break
                    continue
                done, _ = wait(
                    list(pending.keys()), timeout=0.1,
                    return_when=FIRST_COMPLETED,
                )
                if done:
                    collect(done)
                if self.is_stopped:
                    for fut in list(pending):
                        if fut.cancel():
                            pending.pop(fut)
                    break
            while pending and not self.is_stopped:
                done, _ = wait(
                    list(pending.keys()), timeout=0.1,
                    return_when=FIRST_COMPLETED,
                )
                if done:
                    collect(done)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            self.finished_signal.emit(results)

    @staticmethod
    def _fmt(path, info):
        name = os.path.basename(path)
        if is_dovi(info):
            return "  • {}：{} → 跳过（重编码会丢失杜比效果）".format(
                name, dovi_label(info)
            )
        if info.get("hdr"):
            tag = "（含亮度元数据）" if info.get("master_display") else ""
            return "  • {}：{}（源 {}bit）→ 10bit{}".format(
                name, info.get("label", "HDR"), info.get("depth", 10), tag
            )
        return "  • {}：SDR（源 {}bit）".format(name, info.get("depth", 8))


class SmartTrialWorker(QThread):
    """抽样试压：用与正式压缩相同的参数压两段短片，按比例估算全片体积

    只对 VFR 或用户手动勾选的文件跑，避免批量时每个文件都多花十几秒。
    """

    progress_signal = pyqtSignal(int, int, str)   # 已完成, 总数, 当前文件名
    file_signal = pyqtSignal(int, dict)           # 行号, 试压结果
    finished_signal = pyqtSignal(bool)            # 是否被取消
    log_signal = pyqtSignal(str)                  # 命令行与过程输出（转到主日志）

    def __init__(self, ffmpeg_path, ffprobe_path, jobs):
        super().__init__()
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.jobs = jobs            # [{row, path, name, crf, fps, duration, size, audio_bitrate}]
        self.is_stopped = False
        self._proc = None

    def stop_process(self):
        self.is_stopped = True
        proc = self._proc
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass

    def run(self):
        total = len(self.jobs)
        try:
            for idx, job in enumerate(self.jobs):
                if self.is_stopped:
                    break
                self.log_signal.emit(
                    "🧪 试压 {}/{}：{}".format(idx + 1, total, job["name"])
                )
                self.progress_signal.emit(idx, total, job["name"])
                try:
                    result = self._trial_one(job)
                except Exception as e:
                    # 单文件异常不能拖垮整个试压线程，否则 finished_signal 不会发出
                    self.log_signal.emit(
                        "   ❌ 试压异常：{}（{}）".format(job.get("name", ""), e)
                    )
                    result = {
                        "ok": False, "error": "试压异常：{}".format(e),
                        "saving": 0.0, "est_bytes": 0,
                    }
                self.file_signal.emit(job["row"], result)
                self.progress_signal.emit(idx + 1, total, job["name"])
        finally:
            self.finished_signal.emit(self.is_stopped)

    def _trial_one(self, job):
        duration = job.get("duration") or 0
        if duration <= 0:
            return {"ok": False, "error": "时长未知", "saving": 0.0, "est_bytes": 0}

        window = min(SMART_TRIAL_SECONDS, max(duration / 3.0, 0.5))
        tmpdir = tempfile.mkdtemp(prefix="ffmpeg-gui-trial-")
        total_bytes = 0
        total_secs = 0.0
        ok_samples = 0
        try:
            for idx, ratio in enumerate(SMART_TRIAL_POINTS):
                if self.is_stopped:
                    break
                start = duration * ratio - window / 2.0
                start = max(0.0, min(start, max(duration - window, 0.0)))
                out = os.path.join(tmpdir, "t%d.mp4" % idx)
                cmd = [
                    self.ffmpeg_path, "-y",
                    "-ss", "{:.3f}".format(start), "-t", "{:.3f}".format(window),
                    "-i", job["path"],
                    "-an", "-sn", "-dn",
                ]
                if job.get("pad"):
                    cmd.extend(["-vf", job["pad"]])
                # 试压必须和正式压缩用同一个编码器，否则估算体积会失真
                cmd.extend(job["video_params"])
                if job.get("passthrough") and supports_fps_mode(self.ffmpeg_path):
                    # 保留源时间戳，不补帧也不丢帧
                    cmd.extend(["-fps_mode", "passthrough"])
                cmd.append(out)

                self.log_signal.emit(
                    "🧪 试压片段 {}/{}：{:.2f}s 起，长 {:.1f}s".format(
                        idx + 1, len(SMART_TRIAL_POINTS), start, window
                    )
                )
                self.log_signal.emit("   💻 " + subprocess.list2cmdline(cmd))

                code, detail = self._run(cmd)
                if code != 0 or not os.path.exists(out):
                    self.log_signal.emit(
                        "   ❌ 片段 {} 失败（返回码 {}）{}".format(
                            idx + 1, code, ("　" + detail) if detail else ""
                        )
                    )
                    continue
                secs = self._probe_duration(out) or window
                total_bytes += os.path.getsize(out)
                total_secs += secs
                ok_samples += 1
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        if ok_samples == 0 or total_secs <= 0:
            self.log_signal.emit("   ⚠️ 试压没有成功的片段，无法估算")
            return {"ok": False, "error": "试压失败", "saving": 0.0, "est_bytes": 0}

        video_bps = total_bytes * 8.0 / total_secs
        est_bytes = video_bps / 8.0 * duration + (job.get("audio_bitrate") or 0) / 8.0 * duration
        source_size = job.get("size") or 0
        saving = (1.0 - est_bytes / source_size) if source_size > 0 else 0.0

        change = ("省 {:.0%}".format(saving) if saving >= 0
                  else "反而增大 {:.0%}".format(-saving))
        self.log_signal.emit(
            "   📊 试压估算：{:.2f} MB（源 {:.2f} MB，{}）".format(
                est_bytes / 1e6, source_size / 1e6, change
            )
        )
        return {
            "ok": True,
            "samples": ok_samples,
            "est_bytes": int(est_bytes),
            "saving": saving,
            "error": "",
        }

    def _run(self, cmd):
        """执行一次片段试压，返回 (返回码, 出错时的最后一行输出)

        输出用后台线程读取：主循环要留着轮询"停止"，不能阻塞在 readline 上。
        """
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="ignore",
                startupinfo=hidden_startupinfo(),
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:
            self._proc = None
            return -1, str(e)

        proc = self._proc
        stats = {"line": "", "err": ""}

        def reader():
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                if is_progress_line(line):
                    stats["line"] = normalize_progress_line(line)
                elif "error" in line.lower():
                    stats["err"] = line

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            while True:
                code = proc.poll()
                if code is not None:
                    break
                if self.is_stopped:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=1)
                        except Exception:
                            pass
                    break
                time.sleep(0.05)
            thread.join(2.0)
            if self.is_stopped:
                return -1, "已停止"
            if stats["line"]:
                self.log_signal.emit("   " + stats["line"])
            return proc.returncode, stats["err"]
        finally:
            self._proc = None

    def _probe_duration(self, path):
        if not self.ffprobe_path:
            return 0.0
        try:
            out = run_capture(
                [self.ffprobe_path, "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", path],
                timeout=15,
            ).stdout.strip()
            return float(out) if out else 0.0
        except Exception:
            return 0.0


class SmartScanDialog(QDialog):
    """bpp 检测结果：勾选要送去压缩的文件；VFR 文件可抽样试压后再决定"""

    VERDICT_TEXT = {
        "ok": "可压", "review": "边缘", "vfr": "待试压",
        "dovi": "杜比视界", "skip": "跳过", "error": "检测失败",
    }
    VERDICT_COLOR = {
        "ok": "#1D9E75", "review": "#BA7517", "vfr": "#7A5AF8",
        "dovi": "#C2410C", "skip": "#888780", "error": "#A32D2D",
    }
    ORDER = {"ok": 0, "review": 1, "vfr": 2, "dovi": 3, "skip": 4, "error": 5}

    def __init__(self, results, parent=None, ffmpeg_path=None, ffprobe_path=None,
                 crf=22, log_sink=None, video_params=None, encoder_label=None,
                 params_factory=None):
        super().__init__(parent)
        self.setWindowTitle("bpp 检测结果")
        self.resize(1190, 640)
        self.setMinimumSize(1160, 500)

        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.crf = crf
        self._video_params = video_params or [
            "-c:v", "libx265", "-preset", "medium", "-crf", str(crf),
            "-x265-params", "log-level=error",
            "-pix_fmt", "yuv420p", "-tag:v", "hvc1",
        ]
        self._trial = None
        self._trial_active = False
        self.encoder_label = encoder_label or "CPU (libx265)"
        self._log = log_sink or (lambda text: None)
        # 试压必须用与正式压缩一致的参数；HDR 文件位深不同，按文件现算
        self._params_factory = params_factory

        self.results = sorted(
            results, key=lambda r: (self.ORDER[r["verdict"]], -r["bpp"])
        )
        self._loading = True
        self.check_boxes = {}      # 行号 -> QCheckBox

        outer = QVBoxLayout(self)
        outer.setSpacing(8)

        title = QLabel(
            "共检测 {} 个文件：可压 {} ｜ 边缘 {} ｜ 待试压 {} ｜ 跳过 {} ｜ 杜比视界 {} ｜ 失败 {}".format(
                len(results), self._count("ok"), self._count("review"),
                self._count("vfr"), self._count("skip"), self._count("dovi"),
                self._count("error"),
            )
        )
        title.setStyleSheet("font-weight: bold;")
        outer.addWidget(title)

        hint = QLabel(
            "bpp = 视频码率 ÷ (宽 × 高 × 帧率)，数值越低说明源片压得越充分。\n"
            "跳过阈值按编码器折算：H.264 < {:.3f}、HEVC < {:.3f}、AV1 < {:.3f}；"
            "边缘区为阈值至 {:.3f}（H.264）。\n"
            "VFR（可变帧率）视频的 bpp 参考性较差，会标为「待试压」；勾选后点「试压」可实测压缩比。\n"
            "杜比视界（Dolby Vision）视频重编码会丢失杜比效果，统一标为「杜比视界」并跳过。\n"
            "在任意文件行上点右键，可直接打开该文件或定位到它所在的文件夹。".format(
                SMART_BPP_SKIP, SMART_BPP_SKIP * 1.10,
                SMART_BPP_SKIP * 1.15, SMART_BPP_REVIEW,
            )
        )
        hint.setStyleSheet("color: #666;")
        outer.addWidget(hint)

        self.table = QTableWidget(len(self.results), 7)
        self.table.setHorizontalHeaderLabels(
            ["选择", "文件", "编码 / 分辨率 / 帧率", "视频码率", "bpp", "判定", "说明"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        self.table.setWordWrap(True)
        # 表格只用于勾选，不需要焦点框（否则单元格会套一圈虚线）
        self.table.setFocusPolicy(Qt.NoFocus)
        # 右键某一行可以直接打开源文件或定位到它的目录
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_row_menu)
        # 说明列固定宽度，避免拉伸后随窗口变化
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.setColumnWidth(0, 52)
        self.table.setColumnWidth(1, 360)     # 文件名 + 目录（两行显示）
        self.table.setColumnWidth(2, 250)     # 编码 · 分辨率 · 帧率 · VFR
        self.table.setColumnWidth(3, 110)     # 视频码率
        self.table.setColumnWidth(4, 78)      # bpp
        self.table.setColumnWidth(5, 88)      # 判定
        self.table.setColumnWidth(6, 220)     # 说明

        for row, r in enumerate(self.results):
            self._add_row(row, r)
        self._loading = False
        outer.addWidget(self.table, 1)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("显示："))
        self.combo_filter = QComboBox()
        for text, verdict in (
            ("全部", None), ("仅建议压缩", "ok"), ("仅边缘", "review"),
            ("仅待试压", "vfr"), ("仅杜比视界", "dovi"), ("仅跳过", "skip"),
            ("仅检测失败", "error"),
        ):
            self.combo_filter.addItem(text, verdict)
        self.combo_filter.currentIndexChanged.connect(self._apply_filter)
        filter_row.addWidget(self.combo_filter)
        filter_row.addStretch()
        self.lbl_count = QLabel()
        filter_row.addWidget(self.lbl_count)
        outer.addLayout(filter_row)

        trial_row = QHBoxLayout()
        self.trial_bar = QProgressBar()
        self.trial_bar.setTextVisible(True)
        self.trial_bar.setVisible(False)
        self.lbl_trial = QLabel("")
        self.lbl_trial.setVisible(False)
        trial_row.addWidget(self.trial_bar, 1)
        trial_row.addWidget(self.lbl_trial)
        outer.addLayout(trial_row)

        btn_row = QHBoxLayout()
        self.btn_all = QPushButton("全选")
        self.btn_none = QPushButton("全不选")
        self.btn_suggest = QPushButton("仅选建议压缩")
        self.btn_trial = QPushButton("🧪 试压")
        self.btn_trial.setToolTip(
            "对已勾选的文件做抽样试压：\n"
            "按正式压缩参数各压两段 6 秒短片，估算全片体积。\n"
            "VFR 文件默认不勾选，勾上需要验证的条目再点这里。"
        )
        self.btn_cancel = QPushButton("取消")
        self.btn_add = QPushButton("一键添加")
        self.btn_add.setObjectName("primaryButton")
        btn_row.addWidget(self.btn_all)
        btn_row.addWidget(self.btn_none)
        btn_row.addWidget(self.btn_suggest)
        btn_row.addWidget(self.btn_trial)
        btn_row.addStretch()
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_add)
        outer.addLayout(btn_row)

        self.btn_all.clicked.connect(lambda: self._set_all(True))
        self.btn_none.clicked.connect(lambda: self._set_all(False))
        self.btn_suggest.clicked.connect(self._set_suggest)
        self.btn_trial.clicked.connect(self._toggle_trial)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_add.clicked.connect(self.accept)

        self._update_count()

    def _count(self, verdict):
        return sum(1 for r in self.results if r["verdict"] == verdict)

    def _add_row(self, row, r):
        # 用真实的 QCheckBox 而非表格项自带的勾选框：表格项勾选框一旦加样式，
        # Qt 会把同行文本按单行截断（路径显示不全），改用控件可以两者兼得
        check = QCheckBox()
        check.setChecked(bool(r["ok"]) and r["verdict"] == "ok")
        # 杜比视界会被直接跳过，不允许手动勾选
        check.setEnabled(bool(r["ok"]) and r["verdict"] != "dovi")
        check.stateChanged.connect(self._update_count)
        holder = QWidget()
        holder_layout = QHBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setAlignment(Qt.AlignCenter)
        holder_layout.addWidget(check)
        self.table.setCellWidget(row, 0, holder)
        self.check_boxes[row] = check

        name = QTableWidgetItem("{}\n{}".format(r["name"], os.path.dirname(r["path"])))
        name.setToolTip(r["path"])
        self.table.setItem(row, 1, name)

        if r["ok"]:
            codec = r["codec"]
            tech = "{} · {}×{} · {:.2f}fps".format(
                codec, r["width"], r["height"], r["fps"]
            )
            if r.get("vfr"):
                tech += " · VFR"
            if r["verdict"] == "dovi":
                tech += " · DOVI"
            elif (r.get("hdr") or {}).get("hdr"):
                tech += " · HDR"
            if r["verdict"] == "review":
                note = "阈值区间 {:.3f}–{:.3f}，可手动勾选".format(r["skip"], r["review"])
            elif r["verdict"] == "vfr":
                note = "VFR 帧率不稳，bpp 仅供参考"
            elif r["verdict"] == "dovi":
                note = "{}，重编码会丢失杜比效果，已跳过".format(
                    dovi_label(r.get("hdr") or {})
                )
            elif r["verdict"] == "skip":
                note = "低于 {:.3f}，压缩收益小".format(r["skip"])
            else:
                note = "高于 {:.3f}，推荐压缩".format(r["review"])
        else:
            tech = "—"
            note = r["reason"]
        hdr_info = r.get("hdr") or {}
        if hdr_info.get("hdr") and r["verdict"] != "dovi":
            note = "{} 10bit · {}".format(hdr_info.get("label", "HDR"), note)
        self.table.setItem(row, 2, QTableWidgetItem(tech))

        rate = "{:.2f} Mbps".format(r["bitrate"] / 1e6) if r["bitrate"] else "—"
        rate_item = QTableWidgetItem(rate)
        rate_item.setTextAlignment(Qt.AlignCenter)
        rate_item.setToolTip("码率来源：" + (r["bitrate_source"] or "未知"))
        self.table.setItem(row, 3, rate_item)

        bpp_item = QTableWidgetItem("{:.4f}".format(r["bpp"]) if r["ok"] else "—")
        bpp_item.setTextAlignment(Qt.AlignCenter)
        self.table.setItem(row, 4, bpp_item)

        verdict = QTableWidgetItem(self.VERDICT_TEXT[r["verdict"]])
        verdict.setTextAlignment(Qt.AlignCenter)
        verdict.setForeground(QColor(self.VERDICT_COLOR[r["verdict"]]))
        verdict.setToolTip(self._tip_for(r, note))
        self.table.setItem(row, 5, verdict)

        note_item = QTableWidgetItem(note)
        note_item.setToolTip(note)
        if not r["ok"]:
            note_item.setForeground(QColor(self.VERDICT_COLOR["error"]))
        self.table.setItem(row, 6, note_item)

        self.table.setRowHeight(row, 44)

    def _show_row_menu(self, pos):
        """右键某一行：打开源文件，或在资源管理器里定位它

        文件被移动或删除时，对应菜单项置灰而不是点了才报错。
        """
        row = self.table.rowAt(pos.y())
        if row < 0 or row >= len(self.results):
            return
        path = self.results[row].get("path") or ""
        if not path:
            return

        menu = QMenu(self.table)
        style_menu(menu)
        act_open = menu.addAction("打开文件")
        act_dir = menu.addAction("打开文件所在文件夹")

        exists = os.path.isfile(path)
        act_open.setEnabled(exists)
        folder = os.path.dirname(path)
        act_dir.setEnabled(bool(folder) and os.path.isdir(folder))
        if not exists:
            menu.addSeparator()
            menu.addAction("源文件不存在").setEnabled(False)

        chosen = menu.exec_(self.table.viewport().mapToGlobal(pos))
        if chosen is act_open:
            try:
                os.startfile(path)
            except OSError as e:
                QMessageBox.warning(self, "无法打开文件", "{}".format(e))
        elif chosen is act_dir:
            reveal_in_explorer(path)

    @staticmethod
    def _tip_for(r, note):
        """判定列/说明列的悬停提示：补上列里放不下的细节"""
        if not r.get("ok"):
            return note
        if r.get("vfr"):
            return ("{}（名义 {:.2f}fps / 平均 {:.2f}fps，压缩时保留原始时间戳，不改帧率）"
                    "\n勾选后可点「试压」实测压缩比").format(
                note, r["r_fps"], r["avg_fps"]
            )
        return note

    def _apply_filter(self):
        wanted = self.combo_filter.currentData()
        for row, r in enumerate(self.results):
            self.table.setRowHidden(row, wanted is not None and r["verdict"] != wanted)

    @staticmethod
    def _selectable(r):
        """可勾选 / 可试压的行：检测成功、且不是被强制跳过的杜比视界"""
        return bool(r.get("ok")) and r.get("verdict") != "dovi"

    def _set_all(self, checked):
        """只处理当前筛选下可见的行，隐藏的不动"""
        for row, r in enumerate(self.results):
            if not self._selectable(r) or self.table.isRowHidden(row):
                continue
            self.check_boxes[row].setChecked(checked)
        self._update_count()

    def _set_suggest(self):
        for row, r in enumerate(self.results):
            if not self._selectable(r) or self.table.isRowHidden(row):
                continue
            self.check_boxes[row].setChecked(r["verdict"] == "ok")
        self._update_count()

    def selected_results(self):
        chosen = []
        for row, r in enumerate(self.results):
            if self._selectable(r) and self.check_boxes[row].isChecked():
                chosen.append(r)
        return chosen

    def selected_files(self):
        return [r["path"] for r in self.selected_results()]

    def _update_count(self, *_):
        n = len(self.selected_results())
        hidden = sum(
            1 for row, r in enumerate(self.results)
            if self._selectable(r) and self.check_boxes[row].isChecked()
            and self.table.isRowHidden(row)
        )
        text = "已选 {} 个".format(n)
        if hidden:
            text += "（含 {} 个被筛选隐藏）".format(hidden)
        self.lbl_count.setText(text)
        self.btn_add.setEnabled(n > 0 and not self._trial_running())
        self._update_trial_button()

    # ---------- 抽样试压 ----------
    def _trial_running(self):
        return bool(self._trial is not None and self._trial_active)

    def _trial_targets(self):
        """试压对象 = 用户勾选的文件，未勾选的一律不动"""
        rows = []
        for row, r in enumerate(self.results):
            if self._selectable(r) and not r.get("trial") and self.check_boxes[row].isChecked():
                rows.append(row)
        return rows

    def _update_trial_button(self):
        if self._trial_running():
            return
        n = len(self._trial_targets())
        self.btn_trial.setEnabled(n > 0)
        self.btn_trial.setText("🧪 试压（{}）".format(n) if n else "🧪 试压")

    def _toggle_trial(self):
        if self._trial_running():
            self._trial.stop_process()
            self.btn_trial.setEnabled(False)
            self.lbl_trial.setText("正在停止…")
            return
        self._start_trial()

    def _start_trial(self):
        rows = self._trial_targets()
        if not rows:
            return
        jobs = []
        for row in rows:
            r = self.results[row]
            jobs.append({
                "row": row,
                "path": r["path"],
                "name": r["name"],
                "crf": self.crf,
                "video_params": (self._params_factory(r.get("hdr") or {})
                                 if self._params_factory
                                 else list(self._video_params)),
                # 正式压缩对 VFR 文件保留原始时间戳，试压必须用同样的参数
                "passthrough": bool(r.get("vfr")),
                "duration": r["duration"],
                "size": r["size"],
                "audio_bitrate": r["audio_bitrate"],
                "pad": even_pad_filter(r.get("width"), r.get("height")),
            })

        self._set_trial_running(True, len(jobs))
        self._log(
            "\n🧪 开始试压 {} 个文件（每个 2 段 × {:.0f} 秒，CRF {}，编码器 {}）".format(
                len(jobs), SMART_TRIAL_SECONDS, self.crf, self.encoder_label
            )
        )
        self._trial = SmartTrialWorker(self.ffmpeg_path, self.ffprobe_path, jobs)
        self._trial_active = True
        self._trial.progress_signal.connect(self._on_trial_progress)
        self._trial.file_signal.connect(self._on_trial_file)
        self._trial.finished_signal.connect(self._on_trial_finished)
        self._trial.log_signal.connect(self._on_trial_log)   # 经对话框转发到主日志
        self._trial.start()

    def _on_trial_log(self, text):
        self._log(text)

    def _set_trial_running(self, running, total=0):
        for w in (self.btn_all, self.btn_none, self.btn_suggest,
                  self.btn_cancel, self.btn_add):
            w.setEnabled(not running)
        self.combo_filter.setEnabled(not running)
        # 试压期间锁住勾选框，避免跑到一半改了对象导致数字对不上
        for row, cb in self.check_boxes.items():
            cb.setEnabled(self._selectable(self.results[row]) and not running)
        self.trial_bar.setVisible(running)
        self.lbl_trial.setVisible(running)
        if running:
            self.trial_bar.setRange(0, max(total, 1))
            self.trial_bar.setValue(0)
            self.btn_trial.setEnabled(True)
            self.btn_trial.setText("⏹ 停止试压")
            self.lbl_trial.setText("准备中…")
        else:
            self.btn_trial.setText("🧪 试压")
            self.lbl_trial.setText("")

    def _on_trial_progress(self, done, total, name):
        self.trial_bar.setRange(0, max(total, 1))
        self.trial_bar.setValue(done)
        self.lbl_trial.setText("试压 {}/{}：{}".format(min(done + 1, total), total, name))

    def _on_trial_file(self, row, data):
        r = self.results[row]
        r["trial"] = data
        note_item = self.table.item(row, 6)
        verdict_item = self.table.item(row, 5)
        if not data.get("ok"):
            text = "试压失败：{}".format(data.get("error") or "未知原因")
            note_item.setText(text)
            note_item.setToolTip(text)
            return

        saving = data["saving"]
        est_mb = data["est_bytes"] / 1e6
        if saving >= SMART_TRIAL_SAVING:
            r["verdict"] = "ok"
            text = "试压：预计 {:.2f} MB（省 {:.0%}）".format(est_mb, saving)
            self.check_boxes[row].setChecked(True)
        else:
            r["verdict"] = "skip"
            if saving >= 0:
                text = "试压：预计 {:.2f} MB（省 {:.0%}），收益不足".format(est_mb, saving)
            else:
                text = "试压：预计 {:.2f} MB，比源文件还大，建议跳过".format(est_mb)
            self.check_boxes[row].setChecked(False)

        verdict_item.setText(self.VERDICT_TEXT[r["verdict"]])
        verdict_item.setForeground(QColor(self.VERDICT_COLOR[r["verdict"]]))
        verdict_item.setToolTip(text)
        note_item.setText(text)
        note_item.setToolTip(text)
        self._update_count()

    def _on_trial_finished(self, cancelled):
        self._trial_active = False
        self._set_trial_running(False)
        if cancelled:
            self.lbl_trial.setText("试压已停止")
            self._log("⏹ 试压已停止")
        else:
            self._log("🧪 试压结束，命令行与过程输出见上方日志。")
        self._update_count()

    def _stop_trial_worker(self):
        worker = self._trial
        if worker is not None and worker.isRunning():
            worker.stop_process()
            if not worker.wait(5000):
                # 兜底：强制结束线程前先确保进程已退出、读取线程能收尾
                worker.terminate()
                worker.wait(1000)
        self._trial_active = False

    def reject(self):
        self._stop_trial_worker()
        super().reject()

    def closeEvent(self, event):
        self._stop_trial_worker()
        super().closeEvent(event)


class HardwareDetectWorker(QThread):
    """后台检测硬件编码器，避免启动时同步起 ffmpeg 卡住界面"""
    result_signal = pyqtSignal(bool, bool, str)   # 有 NVENC, 有 QSV, 错误信息

    def __init__(self, ffmpeg_path):
        super().__init__()
        self.ffmpeg_path = ffmpeg_path

    def run(self):
        try:
            result = run_capture(
                [self.ffmpeg_path, "-encoders"],
                timeout=15, check=True, merge_stderr=True,
            )
            encoders = result.stdout or ""
            # 顺手把 -fps_mode 支持情况记进缓存，后面生成任务时不必再起进程
            m = re.search(r"ffmpeg version\s+(?:n)?(\d+)", encoders)
            if m:
                _FPS_MODE_SUPPORT[self.ffmpeg_path] = int(m.group(1)) >= 5
            self.result_signal.emit(
                "hevc_nvenc" in encoders, "hevc_qsv" in encoders, ""
            )
        except Exception as e:
            if not self.isInterruptionRequested():
                self.result_signal.emit(False, False, str(e))
