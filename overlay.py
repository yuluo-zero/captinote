"""Live classroom interpreter — 麦克风 -> Whisper -> 翻译 -> 悬浮字幕窗。

运行：
    D:\\asr-lab\\venv\\Scripts\\python.exe D:\\asr-lab\\overlay.py
    D:\\asr-lab\\venv\\Scripts\\python.exe D:\\asr-lab\\overlay.py --model small
    D:\\asr-lab\\venv\\Scripts\\python.exe D:\\asr-lab\\overlay.py --file D:\\asr-lab\\work\\test_en.wav

窗口操作：
    拖边缘 / 拖四角   自由缩放（八方向）
    拖窗口内部       移动
    Ctrl+滚轮        字体大小
    顶部按钮         ‖ 暂停   ◌ 点击穿透   ✕ 关闭
    窗口大小和位置会记住，下次打开还原
"""
from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel
from faster_whisper.audio import decode_audio

from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, QObject, QPoint, QRect, QRectF, Qt, QTimer, Signal, QSize
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QSlider,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

DARK_QSS = """
QDialog { background: #171A20; }
QLabel { color: #D5DCE8; background: transparent; }
QComboBox, QLineEdit {
    background: #22262E; color: #E8EDF5;
    border: 1px solid #2E3440; border-radius: 8px; padding: 6px 9px;
}
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView {
    background: #22262E; color: #E8EDF5;
    selection-background-color: #2F3947; border: 1px solid #2E3440;
}
QCheckBox { color: #C7D0DD; }
QPushButton {
    background: #232833; color: #DCE3EE;
    border: 1px solid #303743; border-radius: 8px; padding: 6px 18px;
}
QPushButton:hover { background: #2A313D; }
QPushButton:default { background: #2563EB; border-color: #2563EB; color: white; }
"""

if getattr(sys, "frozen", False):
    ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    ROOT = os.path.dirname(os.path.abspath(__file__))

# 让 Windows 把这个进程当成独立应用，任务栏才认窗口图标而不是 pythonw.exe 的
if sys.platform == "win32":
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "CaptiNote.Desktop.1"
        )
    except Exception:
        pass
MODEL_DIR = os.path.join(ROOT, "models")
UI_STATE = os.path.join(ROOT, "ui.json")
SR = 16000
BLOCK = 1600  # 100 ms

EDGE = 9           # 边缘感应宽度
MIN_W, MIN_H = 340, 220
APP_VERSION = "0.2.0"
GITHUB_REPO = "yuluo-zero/captinote"

# 提示词会被 Whisper 漏进输出（听不清时拿它填空），所以这里不塞术语表。
# 术语只能靠翻译层，或识别后纠正。
DEFAULT_PROMPT = "English lecture."

# 低于这个电平一律当静音，防止自适应底噪一路探底、把噪声当说话
ABS_FLOOR_DB = -52.0


# --------------------------------------------------------------------------- #
# 翻译
# --------------------------------------------------------------------------- #
class Translator:
    name = "off"

    def translate(self, text: str, context: str = "") -> str:
        return ""


class PassthroughTranslator(Translator):
    """中文课纯离线模式：直接透传 SenseVoice 带标点文本，不走英译中。"""

    name = "passthrough"
    source_lang = "zh"

    def translate(self, text: str, context: str = "") -> str:
        return (text or "").strip()


def _load_config() -> dict:
    """读 D:\\asr-lab\\config.json，改完重启生效。"""
    try:
        with open(os.path.join(ROOT, "config.json"), "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return {}


def _load_glossary() -> dict[str, str]:
    """翻完之后按术语表纠错。文件是 D:\\asr-lab\\glossary.json。"""
    try:
        with open(os.path.join(ROOT, "glossary.json"), "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return {str(k): str(v) for k, v in data.items() if k and v}
    except Exception:
        return {}


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_PROXY_OPENER = urllib.request.build_opener()
_ORIG_OPENER_OPEN = urllib.request.OpenerDirector.open
_TLS_LOCAL = threading.local()


class _KeepAliveResp:
    """让 requests.Response 兼容 urllib 的 with resp / resp.read() / json.load(resp)。"""

    def __init__(self, content: bytes):
        import io

        self._data = content
        self._buf = io.BytesIO(content)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _get_ka_session(direct: bool):
    import requests

    attr = "direct_sess" if direct else "proxy_sess"
    sess = getattr(_TLS_LOCAL, attr, None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = not direct
        setattr(_TLS_LOCAL, attr, sess)
    return sess


def _ka_post(req: urllib.request.Request, direct: bool, timeout: float):
    sess = _get_ka_session(direct)
    hdrs = {k: v for k, v in req.header_items()}
    r = sess.post(req.full_url, data=req.data, headers=hdrs, timeout=timeout)
    if r.status_code >= 400:
        import io

        raise urllib.error.HTTPError(
            req.full_url, r.status_code, r.reason or "HTTP Error", r.headers, io.BytesIO(r.content)
        )
    return _KeepAliveResp(r.content)


def _deepseek_urlopen(req: urllib.request.Request, timeout: float = 20):
    """DeepSeek 是国内服务：优先 Keep-Alive 直连（复用 TLS，~300ms），异常再回退系统代理。"""
    # 若单测 monkeypatch 了 _DIRECT_OPENER.open，直接走 opener 兼容测试替身
    patched = getattr(_DIRECT_OPENER.open, "__func__", None) is not _ORIG_OPENER_OPEN
    if not patched and req.data is not None:
        try:
            return _ka_post(req, direct=True, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except Exception:
            try:
                return _ka_post(req, direct=False, timeout=timeout)
            except urllib.error.HTTPError:
                raise
            except Exception:
                pass
    try:
        return _DIRECT_OPENER.open(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except Exception:
        return _PROXY_OPENER.open(req, timeout=timeout)


def _proxy_then_direct_urlopen(req: urllib.request.Request, timeout: float = 8):
    """海外服务优先走系统代理，本地代理挂掉时回退直连。"""
    try:
        return _PROXY_OPENER.open(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except Exception:
        return _DIRECT_OPENER.open(req, timeout=timeout)


class MyMemory(Translator):
    """免费、无 key，有每日额度，只适合测试。"""

    name = "mymemory"

    def translate(self, text: str, context: str = "") -> str:
        if not text.strip():
            return ""
        q = urllib.parse.quote(text[:480])
        url = f"https://api.mymemory.translated.net/get?q={q}&langpair=en|zh-CN"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with _proxy_then_direct_urlopen(req, timeout=8) as resp:
                data = json.load(resp)
            out = (data.get("responseData") or {}).get("translatedText") or ""
            return out.strip()
        except Exception as exc:
            return f"[翻译失败] {exc.__class__.__name__}"


def _clean_draft_zh(text: str) -> str:
    """过滤 Marian 解码死循环或无法渲染的私有区/替换字符，避免草稿出现 □□□ 或刷屏复读。"""
    s = "".join(
        ch for ch in (text or "")
        if (
            "\x20" <= ch <= "\x7e"
            or "\u4e00" <= ch <= "\u9fff"
            or "\u3000" <= ch <= "\u303f"
            or "\uff00" <= ch <= "\uffef"
            or ch in "—…·“”‘’《》【】（）"
        )
    )
    s = " ".join(s.split()).strip()
    if re.search(r"(.)\1{5,}", s):
        return ""
    m = re.search(r"(.{1,16}?)(?:[\s,，。、·]*\1){3,}", s)
    if m:
        prefix = s[:m.start()].strip(" ,，。、·")
        if len(prefix) >= 4:
            s = prefix
        else:
            return ""
    if len(s) >= 24:
        toks = s.split()
        if len(toks) >= 6:
            counts: dict[str, int] = {}
            for tok in toks:
                counts[tok] = counts.get(tok, 0) + 1
            if max(counts.values()) / len(toks) >= 0.60:
                return ""
    return s


class LocalMarian(Translator):
    """本地英中翻译：ONNX 版 Marian，不需要 torch，约 160MB。"""

    name = "local"

    def __init__(self, model_dir: str | None = None):
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        import onnxruntime as ort
        from transformers import MarianTokenizer

        d = model_dir or os.path.join(ROOT, "models", "opus-onnx")
        self.tok = MarianTokenizer.from_pretrained(d)
        cfg = json.load(open(os.path.join(d, "config.json"), encoding="utf-8"))
        self.pad = int(cfg.get("pad_token_id", 65000))
        self.eos = int(cfg.get("eos_token_id", 0))

        so = ort.SessionOptions()
        so.intra_op_num_threads = 4
        so.log_severity_level = 4
        prov = ["CPUExecutionProvider"]
        self.enc = ort.InferenceSession(
            os.path.join(d, "onnx", "encoder_model_quantized.onnx"), so, providers=prov
        )
        self.dec = ort.InferenceSession(
            os.path.join(d, "onnx", "decoder_model_quantized.onnx"), so, providers=prov
        )
        self.dwp = ort.InferenceSession(
            os.path.join(d, "onnx", "decoder_with_past_model_quantized.onnx"), so, providers=prov
        )
        self._dec_out = [o.name for o in self.dec.get_outputs()][1:]
        self._dwp_out = [o.name for o in self.dwp.get_outputs()][1:]
        self._dwp_in = {i.name for i in self.dwp.get_inputs()}
        self.gloss = _load_glossary()

    def _run(self, text: str) -> str:
        import numpy as np

        ids = self.tok.encode(text)[:480]
        input_ids = np.array([ids], dtype=np.int64)
        mask = np.ones_like(input_ids, dtype=np.int64)
        hidden = self.enc.run(None, {"input_ids": input_ids, "attention_mask": mask})[0]

        out = self.dec.run(
            None,
            {
                "input_ids": np.array([[self.pad]], dtype=np.int64),
                "encoder_attention_mask": mask,
                "encoder_hidden_states": hidden,
            },
        )
        logits = out[0]
        past = dict(zip(self._dec_out, out[1:]))

        got: list[int] = []
        max_steps = min(96, max(24, len(ids) * 3))
        nxt = int(np.argmax(logits[0, -1]))
        for _ in range(max_steps):
            if nxt == self.eos:
                break
            cand = got + [nxt]
            if len(cand) >= 3 and cand[-1] == cand[-2] == cand[-3]:
                got = got[:-2]
                break
            dup_n = 0
            for n in range(2, 9):
                if len(cand) >= 3 * n and cand[-n:] == cand[-2 * n:-n] == cand[-3 * n:-2 * n]:
                    dup_n = n
                    break
            if dup_n:
                got = cand[:-2 * dup_n]
                break
            got.append(nxt)
            feed = {
                "input_ids": np.array([[nxt]], dtype=np.int64),
                "encoder_attention_mask": mask,
            }
            for k, v in past.items():
                nm = k.replace("present", "past_key_values")
                if nm in self._dwp_in:
                    feed[nm] = v
            out = self.dwp.run(None, feed)
            logits = out[0]
            for k, v in zip(self._dwp_out, out[1:]):
                past[k] = v
            nxt = int(np.argmax(logits[0, -1]))
        return _clean_draft_zh(self.tok.decode(got, skip_special_tokens=True).strip())

    def translate(self, text: str, context: str = "") -> str:
        if len((text or "").strip()) < 3:
            return ""
        out = self._run(text)
        for bad, good in self.gloss.items():
            out = out.replace(bad, good)
        return _clean_draft_zh(out)


class DeepSeek(Translator):
    """留好的接口：填 key 就自动切过来。"""

    name = "deepseek"

    def __init__(self, key: str, model: str = "deepseek-chat", glossary: str = "",
                 target: str = "zh", source_lang: str = "en"):
        self.key = key
        self.model = model
        self.glossary = (glossary or "").strip()
        self.target = target
        self.source_lang = source_lang or "en"

    def _lang_word(self) -> str:
        return {"en": "英文", "zh": "中文"}.get(self.target, "中文")

    def _gloss_block(self) -> str:
        if not self.glossary:
            return ""
        return (
            "\n本课已知背景与词表（识别可能听错，纠错时优先往这些词上靠）：\n"
            + self.glossary[:1800]
        )

    def translate_rich(self, text: str, context: str = "") -> tuple[str, str]:
        """一次调用返回校对后的文本与译文；中文课模式下做中文同音词/专业词纠错。"""
        if self.source_lang == "zh":
            sys_prompt = (
                "你是中文课堂字幕校对助手。老师讲的是中文（可能是高数、理工或专业课），"
                "语音识别可能把数学/专业术语或人名听成同音错字。\n"
                '只输出 JSON：{"fix": "校对后的中文"}\n'
                "规则：\n"
                "1. 只纠明显听错的同音词、数学/专业术语（如「落必达→洛必达」「太乐→泰勒」「极线→极限」「倒数→导数」视语境而定），"
                "不要改写句式、不要删减、不要翻译成英文。\n"
                "2. 补全标点符号，让句子清晰易读。\n"
                "3. 拿不准就原样保留，宁可不改。"
                + self._gloss_block()
            )
        else:
            sys_prompt = (
                f"你是课堂同传。把老师说的英文翻成简洁、口语化的{self._lang_word()}。\n"
                '只输出 JSON：{"fix": "纠正后的英文", "zh": "译文"}\n'
                "规则：\n"
                "1. 只改明显听错的词（同音词、术语、数字、周次），不要改写句式、不要补内容\n"
                "2. 拿不准就原样保留，宁可不改\n"
                "2a. 参考上文语境理解本句；若上文明显译错，本句按语境译对，别跟着错\n"
                "2b. fix 字段要补全标点和大小写：该断句的地方加逗号句号问号，"
                "首字母大写；原文没有标点时也要补上\n"
                f"3. {self._lang_word()}简洁口语化，术语首次出现写「译名（English）」\n"
                "4. 这是课堂口语：AI 指人工智能，class 指课不指班级\n"
                "5. 省略句、代词结合前文补全"
                + self._gloss_block()
            )
        body = json.dumps(
            {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {
                        "role": "user",
                        "content": (f"前文：{context}\n\n本句：{text}" if context else text),
                    },
                ],
                "temperature": 0,
                "stream": False,
                "response_format": {"type": "json_object"},
            }
        ).encode()
        req = urllib.request.Request(
            "https://api.deepseek.com/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"},
        )
        with _deepseek_urlopen(req, timeout=20) as resp:
            data = json.load(resp)
        obj = json.loads(data["choices"][0]["message"]["content"])
        fixed = str(obj.get("fix") or text).strip()
        if self.source_lang == "zh":
            return fixed, fixed
        zh = str(obj.get("zh") or "").strip()
        if not zh:
            raise ValueError("empty zh")
        return fixed, zh

    def translate(self, text: str, context: str = "") -> str:
        if self.source_lang == "zh":
            sys_prompt = (
                "你是中文课堂字幕校对助手。只纠正明显听错的同音词、数学/专业术语和标点，"
                "不要改写句式、不要翻译、不要总结。拿不准就原样保留。"
                + self._gloss_block()
            )
        else:
            sys_prompt = (
                f"你是课堂同传。把老师说的英文翻成简洁、口语化的{self._lang_word()}。"
                f"术语首次出现写「译名（English）」；拿不准的词保留英文；"
                "不要总结、不要省略、不要补充。"
                "这是课堂口语：AI 指人工智能，class 指课不是班级。"
                "遇到省略句、代词、半句话，结合前文补全，不要逐词硬译。"
                + self._gloss_block()
            )
        body = json.dumps(
            {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {
                        "role": "user",
                        "content": (f"前文：{context}\n\n本句：{text}" if context else text),
                    },
                ],
                "temperature": 0,
                "stream": False,
            }
        ).encode()
        req = urllib.request.Request(
            "https://api.deepseek.com/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"},
        )
        try:
            with _deepseek_urlopen(req, timeout=15) as resp:
                data = json.load(resp)
            return data["choices"][0]["message"]["content"].strip()
        except Exception as exc:
            return f"[翻译失败] {exc.__class__.__name__}"


class SessionTopicTracker:
    """课中自动认课 + 动态术语提取：零手动切换，同时隔离无关旧词表防止串课。"""

    def __init__(
        self,
        key: str,
        courses: list[dict] | None = None,
        enabled: bool = True,
        model: str = "deepseek-chat",
        on_update=None,
    ):
        self.key = (key or "").strip()
        self.courses = [dict(c) for c in (courses or []) if isinstance(c, dict)]
        self.enabled = bool(enabled)
        self.model = model
        self.on_update = on_update
        self._lock = threading.Lock()
        self._gen = 0
        self._busy = False
        self._utterances: list[tuple[str, str]] = []
        self.topic = ""
        self.matched_course = ""
        self.dynamic_terms: list[str] = []
        self._refreshes = 0
        self._next_trigger = 3

    def configure(
        self,
        *,
        key: str | None = None,
        courses: list[dict] | None = None,
        enabled: bool | None = None,
    ):
        with self._lock:
            if key is not None:
                self.key = (key or "").strip()
            if courses is not None:
                self.courses = [dict(c) for c in courses if isinstance(c, dict)]
            if enabled is not None:
                self.enabled = bool(enabled)

    def reset(
        self,
        *,
        courses: list[dict] | None = None,
        enabled: bool | None = None,
    ):
        with self._lock:
            self._gen += 1
            self._busy = False
            self._utterances.clear()
            self.topic = ""
            self.matched_course = ""
            self.dynamic_terms = []
            self._refreshes = 0
            self._next_trigger = 3
            if courses is not None:
                self.courses = [dict(c) for c in courses if isinstance(c, dict)]
            if enabled is not None:
                self.enabled = bool(enabled)

    def observe(self, en: str, zh: str = ""):
        en = (en or "").strip()
        zh = (zh or "").strip()
        if not en and not zh:
            return
        with self._lock:
            if not self.enabled or not self.key:
                return
            self._utterances.append((en, zh))
            if len(self._utterances) > 40:
                self._utterances = self._utterances[-40:]
            if (
                len(self._utterances) < self._next_trigger
                or self._refreshes >= 6
                or self._busy
            ):
                return
            self._busy = True
            self._next_trigger = len(self._utterances) + 12
            gen = self._gen
            snap_utts = list(self._utterances[-12:])
            snap_courses = [dict(c) for c in self.courses]
            snap_topic = self.topic
            snap_terms = list(self.dynamic_terms)
            snap_key = self.key
        threading.Thread(
            target=self._run_detect,
            args=(gen, snap_key, snap_utts, snap_courses, snap_topic, snap_terms),
            daemon=True,
        ).start()

    @staticmethod
    def _merge_terms(existing: list[str], incoming: list[str], cap: int = 24) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in list(existing) + list(incoming):
            s = " ".join(str(raw or "").split()).strip()
            if not s or len(s) < 2:
                continue
            head = re.split(r"\s*[—\-:|/（(]\s*", s, maxsplit=1)[0].strip().lower()
            k = head or s.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append(s)
            if len(out) >= cap:
                break
        return out

    @staticmethod
    def compose_glossary(
        topic: str,
        dynamic_terms: list[str],
        matched_course: str,
        courses: list[dict],
    ) -> str:
        parts: list[str] = []
        if topic:
            parts.append(f"本节自动识别主题：{topic}")
        if dynamic_terms:
            parts.append("本节动态术语：\n" + "\n".join(dynamic_terms))
        if matched_course:
            for c in courses:
                if (c.get("name") or "").strip() == matched_course:
                    cg = (c.get("glossary") or "").strip()
                    if cg:
                        parts.append(f"匹配历史课程「{matched_course}」词表：\n{cg}")
                    break
        return "\n\n".join(parts)[:1800].strip()

    def detect_now(
        self,
        utterances: list[tuple[str, str]],
        *,
        courses: list[dict] | None = None,
        prev_topic: str = "",
        prev_terms: list[str] | None = None,
        key: str | None = None,
    ) -> tuple[str, str, str]:
        use_key = (key if key is not None else self.key).strip()
        if not use_key or not utterances:
            return "", "", ""
        use_courses = [dict(c) for c in (courses if courses is not None else self.courses)]
        catalog_lines: list[str] = []
        valid_names: set[str] = set()
        for c in use_courses:
            nm = (c.get("name") or "").strip()
            if not nm:
                continue
            valid_names.add(nm)
            preview = " / ".join(
                ln.strip() for ln in (c.get("glossary") or "").splitlines() if ln.strip()
            )[:140]
            catalog_lines.append(f"- {nm}: {preview}")
        catalog_txt = "\n".join(catalog_lines) if catalog_lines else "（暂无已存课程）"
        lines_txt = "\n".join(
            (f"- EN: {en} | ZH: {zh}" if (en and zh) else (f"- EN: {en}" if en else f"- ZH: {zh}"))
            for en, zh in utterances[-12:]
        )
        prev_block = ""
        if prev_topic or prev_terms:
            prev_block = (
                f"\n已有判断：{prev_topic}"
                + (f"\n已有动态术语：{', '.join((prev_terms or [])[:12])}" if prev_terms else "")
            )
        body = json.dumps(
            {
                "model": self.model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "你是课堂同传后台的课程识别助手。根据刚录到的几句课堂发言，判断本节课主题、老师姓名/口音、关键专有名词，并判断是否匹配已存课程。\n"
                            '只输出 JSON：{"matched_course": "精确匹配的课程名或空字符串", '
                            '"topic": "一句简明中文概括学科、课程内容和老师姓名(如有)", '
                            '"terms": ["English — 中文", ...]}\n'
                            "严格规则：\n"
                            "1. 只有当发言内容明确属于某个已存课程时，matched_course 才填该课程的精确名称；"
                            "学科不同或拿不准时必须返回空字符串 \"\"，严禁勉强匹配导致串课！\n"
                            "2. terms 提取 4-15 个本节课最关键的专有名词、人名、课程缩写或容易听错的词"
                            "（英文课提英文术语，中文高数/理工课提中文术语及常见同音词如 洛必达法则、泰勒展开、偏导数、特征值）。\n"
                            "3. topic 简明扼要，不超过 45 个汉字。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"已存课程列表：\n{catalog_txt}"
                            f"{prev_block}\n\n"
                            f"最近课堂发言：\n{lines_txt}"
                        ),
                    },
                ],
                "temperature": 0,
                "stream": False,
                "response_format": {"type": "json_object"},
            }
        ).encode()
        req = urllib.request.Request(
            "https://api.deepseek.com/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {use_key}"},
        )
        with _deepseek_urlopen(req, timeout=15) as resp:
            data = json.load(resp)
        obj = json.loads(data["choices"][0]["message"]["content"])
        matched = str(obj.get("matched_course") or "").strip()
        if matched not in valid_names:
            matched = ""
        topic = str(obj.get("topic") or prev_topic or "").strip()
        raw_terms = [str(x).strip() for x in (obj.get("terms") or []) if str(x).strip()]
        merged_terms = self._merge_terms(prev_terms or [], raw_terms)
        combined = self.compose_glossary(topic, merged_terms, matched, use_courses)
        with self._lock:
            self.topic = topic
            self.matched_course = matched
            self.dynamic_terms = merged_terms
        return combined, matched, topic

    def _run_detect(
        self,
        gen: int,
        key: str,
        utts: list[tuple[str, str]],
        courses: list[dict],
        prev_topic: str,
        prev_terms: list[str],
    ):
        combined = ""
        matched = ""
        topic = ""
        terms_count = 0
        ok = False
        try:
            combined, matched, topic = self.detect_now(
                utts, courses=courses, prev_topic=prev_topic, prev_terms=prev_terms, key=key
            )
            ok = True
        except Exception as exc:
            _log(f"自动认课失败 {exc.__class__.__name__}")
        with self._lock:
            stale = self._gen != gen
            self._busy = False
            if ok and not stale:
                self._refreshes += 1
                terms_count = len(self.dynamic_terms)
        if ok and not stale:
            _log(f"自动认课：{matched or '动态新课'} | {topic}（术语 {terms_count} 条）")
            if self.on_update:
                self.on_update(combined, matched, topic)


# --------------------------------------------------------------------------- #
# 断句
# --------------------------------------------------------------------------- #
VAD_PRESETS: dict[str, dict[str, float]] = {
    "fast": {"silence_ms": 450, "min_s": 2.5, "max_s": 7.0, "hard_max_s": 10.0},
    "balanced": {"silence_ms": 550, "min_s": 3.0, "max_s": 9.0, "hard_max_s": 13.0},
    "accurate": {"silence_ms": 750, "min_s": 5.0, "max_s": 11.0, "hard_max_s": 15.0},
}


def _dedupe_boundary(prev: str, cur: str) -> str:
    """去除因强制切段 200ms 尾音重叠导致的句首重复（中英文通用）。"""
    p = (prev or "").strip().rstrip("。，！？、,.!? ")
    c = (cur or "").strip()
    if not p or not c:
        return c
    # 中文 / 无空格重叠（1..4 字）
    for k in (4, 3, 2):
        if len(p) >= k and len(c) > k and p.endswith(c[:k]):
            return c[k:].lstrip(" ，。！？、,.!?")
    # 英文词级重叠（1..2 词）
    pw = p.split()
    cw = c.split()
    if len(pw) >= 2 and len(cw) >= 2:
        for k in (2, 1):
            if [w.lower().strip(",.?!") for w in pw[-k:]] == [w.lower().strip(",.?!") for w in cw[:k]]:
                rest = " ".join(cw[k:]).lstrip(" ,.?!")
                return rest if rest else c
    return c


class VadSegmenter:
    """Silero VAD 断句：按语音概率切，比能量阈值稳得多。

    每 200ms 对最近 512ms 音频算一次语音概率，用滞回判断起止。
    参数可在 config.json 里调：vad_pace / seg_silence_ms / seg_min_s / seg_max_s / seg_hard_max_s
    """

    FRAME = 512
    WINDOW = 8192

    def __init__(self, silence_ms=None, max_ms=None, pre_roll_ms=300, pace: str | None = None):
        _cfg = _load_config()
        explicit_pace = pace or _cfg.get("vad_pace")
        eff_pace = explicit_pace or ("fast" if _cfg.get("language") == "zh" else "balanced")
        preset = VAD_PRESETS.get(eff_pace, VAD_PRESETS["balanced"])
        use_preset = bool(explicit_pace)
        if silence_ms is None:
            silence_ms = int(preset["silence_ms"] if use_preset else _cfg.get("seg_silence_ms", preset["silence_ms"]))
        if max_ms is None:
            max_ms = int(float(preset["max_s"] if use_preset else _cfg.get("seg_max_s", preset["max_s"])) * 1000)
        self.min_n = int(float(preset["min_s"] if use_preset else _cfg.get("seg_min_s", preset["min_s"])) * SR)
        from faster_whisper.vad import get_vad_model

        self.model = get_vad_model()
        self.acc = np.zeros(0, dtype=np.float32)
        self.pend = np.zeros(0, dtype=np.float32)
        self.pre = np.zeros(0, dtype=np.float32)
        self.pre_n = SR * pre_roll_ms // 1000
        self.silence_n = SR * silence_ms // 1000
        self.max_n = SR * max_ms // 1000
        hard_s = preset["hard_max_s"] if use_preset else _cfg.get("seg_hard_max_s", preset["hard_max_s"])
        self.hard_max_n = max(self.max_n, int(float(hard_s) * SR))
        self.speaking = False
        self.seg: list[np.ndarray] = []
        self.seg_len = 0
        self.silence = 0

    def _prob(self) -> float:
        w = self.acc[-self.WINDOW:]
        n = (len(w) // self.FRAME) * self.FRAME
        if n < self.FRAME * 6:
            return 0.0
        p = self.model(np.ascontiguousarray(w[-n:], dtype=np.float32))
        return float(np.mean(p[-4:]))

    def _emit(self, carry_tail: bool = False):
        if not self.seg:
            self.speaking = False
            return None
        audio = np.concatenate(self.seg).astype(np.float32)
        if carry_tail:
            tail_n = int(0.20 * SR)
            self.pre = audio[-tail_n:].copy() if len(audio) > tail_n else audio.copy()
        self.seg = []
        self.seg_len = 0
        self.silence = 0
        self.speaking = False
        return audio

    def feed(self, chunk: np.ndarray):
        chunk = chunk.astype(np.float32, copy=False)
        self.acc = np.concatenate((self.acc, chunk))[-SR * 2:]
        self.pend = np.concatenate((self.pend, chunk))
        if len(self.pend) < SR // 5:  # 200 ms
            return None
        block = self.pend
        self.pend = np.zeros(0, dtype=np.float32)

        prob = self._prob()

        if not self.speaking:
            self.pre = np.concatenate((self.pre, block))[-self.pre_n:]
            if prob > 0.45:
                self.speaking = True
                self.seg = [self.pre.copy()]
                self.seg_len = len(self.pre)
                self.silence = 0
            return None

        self.seg.append(block)
        self.seg_len += len(block)
        self.silence = 0 if prob > 0.30 else self.silence + len(block)

        if self.seg_len >= self.min_n and self.silence >= self.silence_n:
            return self._emit()
        if self.seg_len >= self.max_n:
            if self.seg_len >= self.hard_max_n:
                return self._emit(carry_tail=(prob > 0.35))
            if self.silence >= SR // 5 or prob <= 0.35:
                return self._emit()
        elif self.silence >= self.silence_n:
            self.silence = 0
        return None


class Segmenter:
    """能量 VAD：自适应底噪 + 静音切分 + 超长强制切段。"""

    def __init__(self, silence_ms=600, max_ms=6000, pre_roll=3, margin_db=7.0):
        self.silence_frames = max(1, silence_ms // 100)
        self.max_frames = max(2, max_ms // 100)
        self.pre_roll = pre_roll
        self.margin_db = margin_db
        self.noise_db = -55.0
        self.speaking = False
        self.buf: list[np.ndarray] = []
        self.pre: list[np.ndarray] = []
        self.quiet = 0
        self.hits = 0

    @staticmethod
    def _db(chunk: np.ndarray) -> float:
        return float(20.0 * np.log10(np.sqrt(np.mean(chunk**2)) + 1e-9))

    def feed(self, chunk: np.ndarray):
        db = self._db(chunk)
        thresh = max(self.noise_db + self.margin_db, ABS_FLOOR_DB)

        if not self.speaking:
            # 安静时持续更新底噪，但不许探到无声以下
            if db < thresh:
                self.noise_db = max(-75.0, 0.97 * self.noise_db + 0.03 * db)
            self.pre.append(chunk)
            if len(self.pre) > self.pre_roll:
                self.pre.pop(0)
            if db > thresh:
                self.hits += 1
                if self.hits >= 2:
                    self.speaking = True
                    self.buf = list(self.pre)
                    self.quiet = 0
            else:
                self.hits = 0
            return None

        self.buf.append(chunk)
        self.quiet = self.quiet + 1 if db < thresh else 0
        if self.quiet >= self.silence_frames or len(self.buf) >= self.max_frames:
            audio = np.concatenate(self.buf).astype(np.float32)
            self.speaking = False
            self.buf = []
            self.pre = []
            self.quiet = 0
            self.hits = 0
            return audio
        return None


# --------------------------------------------------------------------------- #
# 识别 / 翻译线程
# --------------------------------------------------------------------------- #
INT8_DIR = os.path.join(ROOT, "models", "turbo-int8")


def _resolve_model(name: str) -> str:
    """有 int8 量化版就用它，体积减半、加载更快，输出一致。"""
    if name == "large-v3-turbo" and os.path.isdir(INT8_DIR):
        return INT8_DIR
    return name


BRIDGE = None

_GLOSS_STOP = {
    "the", "and", "for", "with", "ai", "lab", "week", "two", "six",
    "one", "yes", "ok", "okay", "you", "are", "this", "that", "from",
    "not", "our", "his", "her", "they", "can",
}

_FILLER_CHARS = "呃啊嗯额哦唔唉哎噢喔"
_FILLER_WORDS = {"uh", "um", "ah", "er", "mm", "hmm", "oh", "eh", "erm", "hm"}


def _is_filler_only(s: str) -> bool:
    """整句只有语气词（uh/呃…）时返回 True，这种不该单独上屏。"""
    t = re.sub(f"[{_FILLER_CHARS}]", " ", (s or "").lower())
    t = re.sub(r"[^\w\s']", " ", t)
    words = [w for w in t.split() if w]
    return not words or all(w in _FILLER_WORDS for w in words)


_FILLER_MAP = {
    "呃": "uh", "额": "uh", "啊": "ah", "嗯": "um",
    "哦": "oh", "噢": "oh", "喔": "oh", "唔": "mm",
    "唉": "ah", "哎": "ah",
}


LOG_DIR = os.path.join(ROOT, "logs")


def _log(msg: str) -> None:
    """写一行运行日志，出问题时靠它定位。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, "latest.log")
        if os.path.exists(path) and os.path.getsize(path) > 2 * 1024 * 1024:
            os.replace(path, os.path.join(LOG_DIR, "prev.log"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except Exception:
        pass



def _sentence_case(s: str) -> str:
    # 双语模型把 uh/ah/um 写成了汉字，这里映射回英文而不是删掉，
    # 老师真说的中文词保留原样（那是信息，不该丢）
    for k, v in _FILLER_MAP.items():
        if k in s:
            s = s.replace(k, f" {v} ")
    s = " ".join(s.split()).lower()
    return s[:1].upper() + s[1:] if s else s


_SHERPA_MODELS: dict[str, dict] = {
    "sense-voice": {
        "label": "中文识别模型 SenseVoice",
        "repo": "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
        "files": ["model.int8.onnx", "tokens.txt"],
        "size_mb": 228,
    },
    "parakeet-v2-int8": {
        "label": "英语识别模型 Parakeet",
        "repo": "csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8",
        "files": ["encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"],
        "size_mb": 630,
    },
    "stream-zip-bi": {
        "label": "实时草稿模型",
        "repo": "csukuangfj/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20",
        "files": [
            "encoder-epoch-99-avg-1.int8.onnx",
            "decoder-epoch-99-avg-1.int8.onnx",
            "joiner-epoch-99-avg-1.int8.onnx",
            "tokens.txt",
        ],
        "size_mb": 190,
    },
}
_MODEL_DL_STATUS: dict[str, str] = {"text": ""}
_MODEL_DL_LOCKS_GUARD = threading.Lock()
_MODEL_DL_LOCKS: dict[str, threading.Lock] = {}


def _has_sherpa_model(key: str, base_dir: str | None = None) -> bool:
    meta = _SHERPA_MODELS.get(key)
    if not meta:
        return False
    d = os.path.join(base_dir or MODEL_DIR, key)
    try:
        return all(
            os.path.isfile(os.path.join(d, fn))
            and os.path.getsize(os.path.join(d, fn)) > 0
            for fn in meta["files"]
        )
    except OSError:
        return False


def _download_file_resumable(
    urls_and_env: list[tuple[str, bool]],
    dst: str,
    label: str,
    prev_bytes: int,
    total_est_bytes: int,
) -> int:
    import requests

    part = dst + ".part"
    last_exc: Exception | None = None
    for url, use_env in urls_and_env:
        for _retry in range(2):
            try:
                with requests.Session() as s:
                    s.trust_env = use_env
                    existing = os.path.getsize(part) if os.path.isfile(part) else 0
                    headers = {"Range": f"bytes={existing}-"} if existing > 0 else {}
                    with s.get(url, headers=headers, stream=True, timeout=(10, 30), allow_redirects=True) as r:
                        if r.status_code == 416 and existing > 0:
                            cr = r.headers.get("Content-Range", "")
                            remote_total = None
                            if "/" in cr:
                                tot_s = cr.rsplit("/", 1)[-1].strip()
                                if tot_s.isdigit():
                                    remote_total = int(tot_s)
                            if remote_total is not None and existing == remote_total:
                                os.replace(part, dst)
                                return existing
                            _log(f"断点续传范围异常 {existing}/{remote_total}，删除 .part 重下")
                            try:
                                os.remove(part)
                            except OSError:
                                pass
                            continue
                        if r.status_code not in (200, 206):
                            raise RuntimeError(f"HTTP {r.status_code}")
                        resume = (r.status_code == 206 and existing > 0)
                        mode = "ab" if resume else "wb"
                        start = existing if resume else 0
                        expected = None
                        if resume:
                            cr = r.headers.get("Content-Range", "")
                            if "/" in cr:
                                tot_s = cr.rsplit("/", 1)[-1].strip()
                                if tot_s.isdigit():
                                    expected = int(tot_s)
                        if expected is None:
                            cl = r.headers.get("Content-Length", "").strip()
                            if cl.isdigit():
                                expected = start + int(cl)
                        written = start
                        last_ui = 0.0
                        with open(part, mode) as f:
                            for chunk in r.iter_content(chunk_size=256 * 1024):
                                if not chunk:
                                    continue
                                f.write(chunk)
                                written += len(chunk)
                                now = time.time()
                                if now - last_ui >= 0.3:
                                    last_ui = now
                                    done_mb = (prev_bytes + written) / (1024 * 1024)
                                    tot_b = max(total_est_bytes, prev_bytes + (expected or written))
                                    tot_mb = max(1.0, tot_b / (1024 * 1024))
                                    _MODEL_DL_STATUS["text"] = f"首次下载 {label}（{done_mb:.0f} / {tot_mb:.0f} MB）…"
                        if written <= 0 or (expected is not None and written != expected):
                            raise RuntimeError(f"大小不完整 {written}/{expected}")
                        os.replace(part, dst)
                        return written
            except Exception as exc:
                last_exc = exc
                _log(f"下载重试 {os.path.basename(dst)} ({'代理' if use_env else '直连'}): {exc.__class__.__name__}: {exc}")
                break
    raise last_exc or RuntimeError(f"下载失败: {os.path.basename(dst)}")


def _ensure_sherpa_model(key: str, base_dir: str | None = None) -> str:
    meta = _SHERPA_MODELS[key]
    dest_dir = os.path.join(base_dir or MODEL_DIR, key)
    if _has_sherpa_model(key, base_dir):
        return dest_dir
    with _MODEL_DL_LOCKS_GUARD:
        lock = _MODEL_DL_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if _has_sherpa_model(key, base_dir):
            return dest_dir
        os.makedirs(dest_dir, exist_ok=True)
        label = meta["label"]
        repo = meta["repo"]
        size_mb = meta["size_mb"]
        total_est = int(size_mb * 1024 * 1024)
        ep = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com").rstrip("/")
        candidates = [
            (ep, False),
            (ep, True),
            ("https://huggingface.co", True),
            ("https://huggingface.co", False),
        ]
        mirrors: list[tuple[str, bool]] = []
        seen: set[tuple[str, bool]] = set()
        for item in candidates:
            if item not in seen:
                seen.add(item)
                mirrors.append(item)
        _log(f"首次下载 {label}（约 {size_mb} MB），来源 {ep}…")
        _MODEL_DL_STATUS["text"] = f"首次下载 {label}（0 / {size_mb} MB）…"
        try:
            done_bytes = 0
            for fn in meta["files"]:
                dst = os.path.join(dest_dir, fn)
                if os.path.isfile(dst) and os.path.getsize(dst) > 0:
                    done_bytes += os.path.getsize(dst)
                    continue
                urls_and_env = [
                    (f"{base}/" f"{repo}/resolve/main/{fn}", use_env)
                    for base, use_env in mirrors
                ]
                done_bytes += _download_file_resumable(urls_and_env, dst, label, done_bytes, total_est)
            _log(f"模型下载完成: {label} → {dest_dir}")
        finally:
            _MODEL_DL_STATUS["text"] = ""
    return dest_dir


class DraftStreamer:
    """流式草稿：边说边出，攒够一定长度或停顿够久才输出，避免碎成一片。"""

    def __init__(self, model_dir: str | None = None, source_lang: str = "en"):
        import sherpa_onnx

        self.source_lang = source_lang or "en"
        d = model_dir or _ensure_sherpa_model("stream-zip-bi")
        self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=os.path.join(d, "tokens.txt"),
            encoder=os.path.join(d, "encoder-epoch-99-avg-1.int8.onnx"),
            decoder=os.path.join(d, "decoder-epoch-99-avg-1.int8.onnx"),
            joiner=os.path.join(d, "joiner-epoch-99-avg-1.int8.onnx"),
            num_threads=2,
            sample_rate=SR,
            feature_dim=80,
            enable_endpoint_detection=True,
            rule1_min_trailing_silence=1.6,
            rule2_min_trailing_silence=1.0,
            decoding_method="greedy_search",
            provider="cpu",
        )
        self.stream = self.rec.create_stream()
        self.on_draft = None       # callable(str en)
        self._last_text = ""
        self._last_change = time.time()
        self._last_tx = 0.0

    def reset(self):
        try:
            self.rec.reset(self.stream)
        except Exception:
            pass
        self._last_text = ""
        self._last_change = time.time()

    def feed(self, chunk: np.ndarray):
        self.stream.accept_waveform(SR, chunk)
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)

        cur = self.rec.get_result(self.stream).strip()
        now = time.time()

        # 句末：交给定稿，然后清空重新攒下一句
        if self.rec.is_endpoint(self.stream) and cur:
            text = " ".join(cur.split()) if self.source_lang == "zh" else _sentence_case(cur)
            if text and not _is_filler_only(text) and self.on_draft:
                self.on_draft(text)
            self.reset()
            return

        # 说话中：约每 160ms 把当前 partial 整块刷新一次（逐词更跟手）
        if cur and cur != self._last_text and (now - self._last_tx) > 0.16:
            self._last_text = cur
            self._last_tx = now
            text = " ".join(cur.split()) if self.source_lang == "zh" else _sentence_case(cur)
            if text and not _is_filler_only(text) and self.on_draft:
                self.on_draft(text)


class SenseVoiceDraftStreamer:
    """中文课实时草稿：复用 Recognizer.sv 滚动解码，自带标点且零叠字、零额外内存。"""

    def __init__(self, rec: "Recognizer", refresh_s: float = 0.45, max_s: float = 12.0):
        self.rec = rec
        self.on_draft = None
        self.refresh_s = refresh_s
        self.max_samples = int(max_s * SR)
        self.min_samples = int(0.6 * SR)
        self.min_new_samples = int(0.35 * SR)
        self._lock = threading.Lock()
        self._chunks: list[np.ndarray] = []
        self._total_samples = 0
        self._new_samples = 0
        self._gen = 0
        self._last_text = ""
        self._last_decode_t = 0.0
        self._closed = False
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def feed(self, chunk: np.ndarray):
        if chunk is None or len(chunk) == 0:
            return
        c = np.asarray(chunk, dtype=np.float32).copy()
        should_wake = False
        with self._lock:
            if self._closed:
                return
            self._chunks.append(c)
            n = len(c)
            self._total_samples += n
            self._new_samples += n
            while self._total_samples > self.max_samples and self._chunks:
                old = self._chunks.pop(0)
                self._total_samples -= len(old)
            if (
                self._total_samples >= self.min_samples
                and self._new_samples >= self.min_new_samples
                and (time.time() - self._last_decode_t) >= self.refresh_s
                and float(np.max(np.abs(c))) > 0.004
            ):
                should_wake = True
        if should_wake:
            self._wake.set()

    def reset(self):
        with self._lock:
            self._chunks.clear()
            self._total_samples = 0
            self._new_samples = 0
            self._last_text = ""
            self._gen += 1
            self._last_decode_t = 0.0

    def close(self):
        with self._lock:
            self._closed = True
            self._gen += 1
            self._chunks.clear()
            self._total_samples = 0
            self._new_samples = 0
        self._wake.set()

    def _loop(self):
        while True:
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            with self._lock:
                if self._closed:
                    break
                if (
                    self.rec.sv is None
                    or self._total_samples < self.min_samples
                    or self._new_samples == 0
                ):
                    continue
                gen = self._gen
                audio = np.concatenate(self._chunks)
                self._new_samples = 0
                self._last_decode_t = time.time()
            text = self.rec.decode_sv_draft(audio)
            if not text:
                continue
            text = text.strip()
            if len(re.sub(r"[\s，。！？、,.!?]", "", text)) < 2 or _is_filler_only(text):
                continue
            with self._lock:
                if self._closed or gen != self._gen or text == self._last_text:
                    continue
                self._last_text = text
                cb = self.on_draft
            if cb:
                cb(text)


class Recognizer:
    def __init__(self, model_name: str, threads: int, prompt: str,
                 language: str | None = "en", engine: str = "parakeet"):
        self.model_name = model_name
        self.threads = threads
        self.prompt = prompt
        self.language = None if language is None else (language or "en")
        self.engine = engine
        if self.engine == "parakeet" and self.language == "zh":
            self.engine = "sensevoice"
        self.para = None
        self.sv = None
        self._sv_lock = threading.Lock()
        self.model: WhisperModel | None = None
        self.jobs: queue.Queue = queue.Queue()
        self.on_text = None
        threading.Thread(target=self._load, daemon=True).start()
        threading.Thread(target=self._work, daemon=True).start()

    @property
    def ready(self) -> bool:
        return self.model is not None or self.para is not None or self.sv is not None

    def _load(self):
        if self.engine == "sensevoice" and self.language == "zh":
            _log("中文课模式，自动使用 SenseVoice")
        elif self.engine == "parakeet" and self.language not in ("en", None):
            _log("非英语课程，自动使用 Whisper")
            self.engine = "whisper"
        if self.engine == "sensevoice":
            try:
                import sherpa_onnx

                d = _ensure_sherpa_model("sense-voice")
                self.sv = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=os.path.join(d, "model.int8.onnx"),
                    tokens=os.path.join(d, "tokens.txt"),
                    num_threads=self.threads,
                    sample_rate=SR,
                    use_itn=True,
                    language=("zh" if self.language == "zh" else "auto"),
                    provider="cpu",
                )
                _log("识别引擎 SenseVoice 已加载")
                return
            except Exception as exc:
                _log(f"SenseVoice 加载失败 {exc.__class__.__name__}: {exc}，退回 Whisper")
                self.engine = "whisper"
        if self.engine == "parakeet":
            try:
                import sherpa_onnx

                d = _ensure_sherpa_model("parakeet-v2-int8")
                self.para = sherpa_onnx.OfflineRecognizer.from_transducer(
                    encoder=os.path.join(d, "encoder.int8.onnx"),
                    decoder=os.path.join(d, "decoder.int8.onnx"),
                    joiner=os.path.join(d, "joiner.int8.onnx"),
                    tokens=os.path.join(d, "tokens.txt"),
                    num_threads=self.threads,
                    sample_rate=SR,
                    feature_dim=80,
                    decoding_method="greedy_search",
                    model_type="nemo_transducer",
                    provider="cpu",
                )
                _log("识别引擎 Parakeet 已加载")
                return
            except Exception as exc:
                _log(f"Parakeet 加载失败 {exc.__class__.__name__}: {exc}，退回 Whisper")
                self.engine = "whisper"
        try:
            self.model = WhisperModel(
                self.model_name,
                device="cpu",
                compute_type="int8",
                download_root=MODEL_DIR,
                cpu_threads=self.threads,
            )
            self.load_error = None
        except Exception as exc:
            import traceback

            self.load_error = f"{exc.__class__.__name__}: {exc}"
            traceback.print_exc()
            print(f"[ASR] 模型加载失败: {self.load_error}", flush=True)

    def submit(self, audio: np.ndarray, ctx: np.ndarray | None = None,
               skip: float = 0.0):
        """skip: 窗口内早于这个秒数的词已经输出过，不再重复。"""
        if self.jobs.qsize() < 4:
            self.jobs.put((audio, ctx, skip))

    def decode_sv_draft(self, audio: np.ndarray) -> str | None:
        if self.sv is None or audio is None or len(audio) < int(SR * 0.4):
            return None
        if not self._sv_lock.acquire(timeout=0.05):
            return None
        try:
            st = self.sv.create_stream()
            st.accept_waveform(SR, audio)
            self.sv.decode_stream(st)
            return st.result.text.strip()
        except Exception:
            return None
        finally:
            self._sv_lock.release()

    def _work(self):
        while True:
            audio, ctx, skip = self.jobs.get()
            while self.model is None and self.para is None and self.sv is None:
                time.sleep(0.2)
            ctx_n = 0 if ctx is None else len(ctx)
            feed = audio if not ctx_n else np.concatenate([ctx, audio])
            if self.engine == "sensevoice" and self.sv is not None:
                try:
                    with self._sv_lock:
                        st = self.sv.create_stream()
                        st.accept_waveform(SR, audio)
                        self.sv.decode_stream(st)
                    text = _dedupe_boundary(getattr(self, "_last_out", ""), st.result.text.strip())
                    if len(re.sub(r"[\s，。！？、,.!?]", "", text)) >= 2 and self.on_text:
                        self._last_out = text
                        self.on_text(text)
                        _log(f"ASR(sv) ok {len(audio)/SR:.1f}s → {len(text)} 字")
                    continue
                except Exception as exc:
                    _log(f"SenseVoice 识别失败 {exc.__class__.__name__}")
                    continue
            if self.engine == "parakeet" and self.para is not None:
                try:
                    st = self.para.create_stream()
                    st.accept_waveform(SR, audio)  # Parakeet 不用上下文，避免重复
                    self.para.decode_stream(st)
                    text = _dedupe_boundary(getattr(self, "_last_out", ""), st.result.text.strip())
                    if text and self.on_text:
                        self._last_out = text
                        self.on_text(text)
                        _log(f"ASR(par) ok {len(audio)/SR:.1f}s → {len(text)} 字")
                    continue
                except Exception as exc:
                    _log(f"Parakeet 识别失败 {exc.__class__.__name__}")
                    continue
            try:
                segs, _ = self.model.transcribe(
                    feed,
                    language=self.language,
                    beam_size=1,
                    vad_filter=True,
                    condition_on_previous_text=False,
                    initial_prompt=self.prompt or None,
                    word_timestamps=bool(ctx_n),
                )
                # 低置信度的段直接丢：Whisper 在没人说话时会编台词
                kept = [
                    s for s in segs
                    if s.no_speech_prob < 0.8 and s.avg_logprob > -1.5
                ]
                if ctx_n:
                    # 按绝对时间切：早于 skip 的词已经输出过
                    cut = max(0.0, skip)
                    words = [w.word for s in kept for w in (s.words or [])
                             if w.start >= cut]
                    text = " ".join(" ".join(words).split())
                    if not text:  # 没有词级时间戳就退回整段
                        text = " ".join(s.text.strip() for s in kept).strip()
                else:
                    text = " ".join(s.text.strip() for s in kept).strip()
                text = _dedupe(text)
                if text.strip().lower() in _HALLUCINATIONS:
                    text = ""
            except Exception as exc:
                import traceback

                traceback.print_exc()
                print(f"[ASR] 识别失败: {exc.__class__.__name__}: {exc}", flush=True)
                _log(f"ASR 失败 {exc.__class__.__name__}: {exc}")
                text = ""
            if text and self.on_text:
                self.on_text(text)
                _log(f"ASR ok {len(audio)/SR:.1f}s → {len(text)} 字")


class TranslatorWorker:
    def __init__(self, factory, *, allow_fallback: bool = True,
                 latest_only: bool = False, max_queue: int = 16):
        self.factory = factory
        self.allow_fallback = allow_fallback
        self.latest_only = latest_only
        self.max_queue = max(1, int(max_queue))
        self.tr = None
        self.error: str | None = None
        self.ready = threading.Event()
        self.jobs: queue.Queue = queue.Queue()
        self.history: list[tuple[str, str]] = []
        self.on_text = None
        self.on_entry = None
        threading.Thread(target=self._work, daemon=True).start()

    def submit(self, text: str, entry_id: int = 0) -> bool:
        item = (text, int(entry_id or 0))
        if self.latest_only:
            while True:
                try:
                    self.jobs.get_nowait()
                except queue.Empty:
                    break
            self.jobs.put(item)
            return True
        if self.jobs.qsize() < self.max_queue:
            self.jobs.put(item)
            return True
        return False

    def reload(self, factory):
        self.factory = factory
        self.tr = None
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        try:
            self.tr = self.factory()
        except Exception as exc:
            self.error = f"{exc.__class__.__name__}"

    def _work(self):
        self._load()
        self.ready.set()
        while True:
            item = self.jobs.get()
            if isinstance(item, tuple):
                text, eid = item
            else:
                text, eid = item, 0

            def _emit(o: str, t: str, _eid: int = eid):
                if self.on_entry is not None:
                    self.on_entry(o, t, _eid)
                elif self.on_text is not None:
                    self.on_text(o, t)

            if self.tr is None:
                _emit(text, f"[翻译不可用] {self.error or ''}")
                continue
            ctx = " | ".join(f"{e} → {z}" for e, z in self.history[-6:])
            fixed, out, last_err = text, "", ""
            rich = getattr(self.tr, "translate_rich", None)
            attempts = 2 if (self.allow_fallback and rich is not None) else 1
            for attempt in range(attempts):
                try:
                    if rich is not None:
                        fixed, out = rich(text, ctx)
                    else:
                        out = self.tr.translate(text, ctx)
                    if out and not out.startswith("[翻译失败"):
                        break
                except Exception as exc:
                    out = ""
                    fixed = text
                    last_err = f"{exc.__class__.__name__}: {exc}"
                if attempt + 1 < attempts:
                    time.sleep(0.4)
            # 主引擎挂了或者返回失败串：中文课直接保留原中文；英文课再试 MyMemory / LocalMarian
            if self.allow_fallback and ((not out) or out.startswith("[翻译失败")):
                if getattr(self.tr, "source_lang", "en") == "zh":
                    _log(f"中文校对跳过，保留原句：{last_err or out or 'empty'}")
                    out = text
                else:
                    _log(f"主翻译失败 {last_err or out or 'empty'}")
                    try:
                        if getattr(self, "_fb", None) is None:
                            self._fb = MyMemory()
                        alt = self._fb.translate(text, ctx)
                        if alt and not alt.startswith("[翻译失败"):
                            out = alt
                            _log("翻译兜底 MyMemory 生效")
                        else:
                            _log(f"MyMemory 兜底失败 {alt or 'empty'}")
                    except Exception as exc:
                        _log(f"翻译兜底也失败 {exc.__class__.__name__}")
                    if ((not out) or out.startswith("[翻译失败")) and not isinstance(self.tr, LocalMarian):
                        try:
                            loc = getattr(self, "_local_fb", None)
                            if loc is None:
                                try:
                                    loc = LocalMarian()
                                except Exception as exc:
                                    _log(f"离线兜底加载失败 {exc.__class__.__name__}")
                                    loc = False
                                self._local_fb = loc
                            if loc:
                                alt_loc = loc.translate(text, ctx)
                                if alt_loc:
                                    out = alt_loc
                                    _log("联网翻译均失败，已切本地 LocalMarian 兜底")
                        except Exception as exc:
                            _log(f"离线兜底失败 {exc.__class__.__name__}")
            if out and not out.startswith("[翻译失败"):
                self.history.append((fixed, out))
                if len(self.history) > 12:
                    self.history.pop(0)
                _emit(fixed, out)
            elif out:
                _emit(fixed, out)
            elif (not out) and (not self.allow_fallback):
                _emit(fixed, "")


class FadeOut(QWidget):
    """顶部渐隐，避免被切一半的句子硬生生露出来。"""

    def __init__(self, color: QColor, parent=None):
        super().__init__(parent)
        self._c = QColor(color)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def set_color(self, color: QColor):
        self._c = QColor(color)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        g = QLinearGradient(0, 0, 0, self.height())
        a = QColor(self._c)
        b = QColor(self._c)
        b.setAlpha(0)
        g.setColorAt(0.0, a)
        g.setColorAt(0.55, QColor(b.red(), b.green(), b.blue(), int(a.alpha() * 0.62)))
        g.setColorAt(1.0, b)
        p.fillRect(self.rect(), g)
        p.end()


class LevelMeter(QWidget):
    """一排小竖条，显示麦克风进来的音量。"""

    def __init__(self, n: int = 20, parent=None):
        super().__init__(parent)
        self.n = n
        self.vals = [0.0] * n
        self.setFixedSize(104, 14)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._color = QColor("#4ade80")

    def push(self, v: float):
        self.vals = self.vals[1:] + [max(0.0, min(1.0, float(v)))]
        self.update()

    def set_color(self, c: str):
        self._color = QColor(c)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        gap = 2.0
        bw = max(1.6, (w - gap * (self.n - 1)) / self.n)

        track = QColor(self._color)
        track.setAlphaF(0.16)
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(0, h - 2.0, w, 2.0), 1, 1)

        for i, v in enumerate(self.vals):
            bh = max(3.0, h * (0.18 + 0.82 * v))
            col = QColor(self._color)
            col.setAlphaF(0.30 + 0.70 * v)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(i * (bw + gap), h - bh, bw, bh), bw / 2, bw / 2)
        p.end()


# --------------------------------------------------------------------------- #
# 录音 / 记录落盘
# --------------------------------------------------------------------------- #
class Session:
    """一边跑一边把原始录音写成 wav，把双语字幕追加进 md。"""

    def __init__(self, sr: int = SR):
        self._t0 = time.time()
        stamp = datetime.datetime.now().strftime("%m%d_%H%M")
        base = os.path.join(ROOT, "recordings")
        self.dir = os.path.join(base, stamp)
        os.makedirs(self.dir, exist_ok=True)
        self.wav = os.path.join(self.dir, "audio.wav")
        self.md = os.path.join(self.dir, "transcript.md")
        self._w = wave.open(self.wav, "wb")
        self._w.setnchannels(1)
        self._w.setsampwidth(2)
        self._w.setframerate(sr)
        with open(self.md, "w", encoding="utf-8") as f:
            f.write(f"# 课堂记录 {stamp}\n\n")

    def write_audio(self, chunk: np.ndarray) -> None:
        pcm = (np.clip(chunk, -1.0, 1.0) * 32767).astype(np.int16)
        try:
            self._w.writeframes(pcm.tobytes())
        except Exception:
            pass

    def write_line(self, orig: str, trans: str) -> None:
        try:
            import time as _t

            el = int(_t.time() - self._t0)
            stamp = f"{el // 60:02d}:{el % 60:02d}"
            with open(self.md, "a", encoding="utf-8") as f:
                o_s, t_s = (orig or "").strip(), (trans or "").strip()
                if not o_s or o_s == t_s:
                    f.write(f"[{stamp}] **{t_s or o_s}**\n\n")
                else:
                    f.write(f"[{stamp}] **{orig}**\n\n{trans}\n\n")
        except Exception:
            pass

    def read_text(self) -> str:
        try:
            with open(self.md, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            return ""

    def close(self) -> None:
        try:
            self._w.close()
        except Exception:
            pass

    def compress(self) -> None:
        """wav 转 opus（体积约 1/5），成功后删掉 wav。"""
        try:
            import av

            dst = self.wav[:-4] + ".opus"
            inp = av.open(self.wav)
            ist = inp.streams.audio[0]
            out = av.open(dst, "w")
            ost = out.add_stream("libopus", rate=16000)
            ost.layout = "mono"
            res = av.audio.resampler.AudioResampler(
                format="s16", layout="mono", rate=16000
            )
            for frame in inp.decode(ist):
                for f in res.resample(frame):
                    for pkt in ost.encode(f):
                        out.mux(pkt)
            for pkt in ost.encode(None):
                out.mux(pkt)
            out.close()
            inp.close()
            os.remove(self.wav)
        except Exception:
            pass

    def discard(self) -> None:
        """丢弃这次录音：关文件、删掉 wav 和 md。"""
        self.close()
        for p in (self.wav, self.md):
            try:
                os.remove(p)
            except Exception:
                pass


def llm_translate_batch(lines: list[str], key: str, glossary: str = "") -> list[str]:
    """一次翻一批句子，返回等长中文列表；失败抛异常。"""
    import urllib.request

    payload = json.dumps(lines, ensure_ascii=False)
    sys_p = (
        "你是课堂同传译者。输入是英文句子数组，按顺序译成简体中文，"
        "输出同长度的 JSON 数组，只输出数组。上下文是同一节课的连续讲授，"
        "注意术语一致、指代明确。\n"
    )
    if glossary:
        sys_p += "本课术语（优先采用）：\n" + glossary[:1200] + "\n"
    body = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": sys_p},
            {"role": "user", "content": payload},
        ],
        "temperature": 0.2,
        "max_tokens": 2600,
    }
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"},
    )
    with _deepseek_urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    txt = data["choices"][0]["message"]["content"].strip()
    if txt.startswith("```"):
        txt = txt.strip("`")
        txt = txt[txt.find("["):]
    arr = json.loads(txt)
    if not isinstance(arr, list) or len(arr) != len(lines):
        raise ValueError("数量对不上")
    return [str(x) for x in arr]


def _compact_transcript(text: str, max_chars: int = 45000) -> str:
    """长课记录压缩：保留全部时间戳与英文原文，避免 90 分钟课程后半截被截断。"""
    if len(text) <= 14000:
        return text
    lines = []
    for raw in text.splitlines():
        m = re.match(r"^(\[\d{1,2}:\d{2}\])\s*\*\*(.+?)\*\*\s*$", raw.strip())
        if m:
            lines.append(f"{m.group(1)} {m.group(2).strip()}")
    if len(lines) >= 3:
        compact = "\n".join(lines)
        return compact[:max_chars]
    return text[:max_chars]


def llm_summary(text: str, key: str, target: str = "zh") -> dict:
    lang = "中文" if target == "zh" else "English"
    body = json.dumps(
        {
            "model": "deepseek-chat",
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "messages": [
                {
                    "role": "system",
                    "content": "你是课堂笔记助手。只依据给定记录整理，不要编造。只输出 JSON。",
                },
                {
                    "role": "user",
                    "content": (
                        f"下面是一节课的双语记录，每段前有 [mm:ss] 时间戳。用{lang}输出 JSON：\n"
                        '{"title": "不超过16字", "tldr": "一句话概括", '
                        '"timeline": [{"start": "mm:ss", "end": "mm:ss", "title": "小标题", '
                        '"points": ["要点"]}], '
                        '"sections": [{"heading": "分栏标题", "bullets": ["要点"]}], '
                        '"todos": [{"who": "谁", "task": "做什么", "when": "时限"}], '
                        '"terms": [{"en": "English term", "zh": "中文"}]}\n'
                        "时间轴按内容分 3-5 段，用记录里的时间戳；sections 2-4 栏；"
                        "todos 没有就空数组；terms 抽 10-20 个本节课的关键术语/生词。\n\n"
                        + _compact_transcript(text, 45000)
                    ),
                },
            ],
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    with _deepseek_urlopen(req, timeout=60) as resp:
        data = json.load(resp)
    return json.loads(data["choices"][0]["message"]["content"])


def llm_qa(key: str, transcript: str, summary: str, question: str) -> str:
    body = json.dumps(
        {
            "model": "deepseek-chat",
            "temperature": 0.2,
            "messages": [
                {
                    "role": "system",
                    "content": "你是助教。只依据给定的课堂记录回答，记录里没有就直说没提到，不要编。回答简洁。",
                },
                {
                    "role": "user",
                    "content": (
                        f"纪要：\n{summary[:6000]}\n\n课堂记录：\n{_compact_transcript(transcript, 36000)}\n\n"
                        f"问题：{question}"
                    ),
                },
            ],
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    with _deepseek_urlopen(req, timeout=35) as resp:
        data = json.load(resp)
    return data["choices"][0]["message"]["content"].strip()


def _strip_md(s: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1", s)
    return s.replace("`", "")


def summary_md(obj: dict) -> str:
    out = []
    tldr = obj.get("tldr")
    if tldr:
        out += [f"> {tldr}", ""]
    tl = obj.get("timeline") or []
    if tl:
        out += ["### 时间轴", ""]
        for it in tl:
            st = it.get("start", "")
            head = f"[**{st} – {it.get('end', '')}**](play:{_mmss(st)})　{it.get('title', '')}"
            out.append(head)
            for p in it.get("points") or []:
                out.append(f"- {p}")
            out.append("")
    for s in obj.get("sections") or []:
        out += [f"### {s.get('heading', '')}", ""]
        for b in s.get("bullets") or []:
            out.append(f"- {b}")
        out.append("")
    todos = obj.get("todos") or []
    if todos:
        out += ["### 待办", ""]
        for t in todos:
            who = t.get("who", "")
            task = t.get("task", "")
            when = t.get("when", "")
            line = f"- **{who}**：{task}" if who else f"- {task}"
            if when:
                line += f"（{when}）"
            out.append(line)
        out.append("")
    terms = obj.get("terms") or []
    if terms:
        out += ["### 本节课术语", ""]
        for t in terms:
            en = (t.get("en") or "").strip()
            zh = (t.get("zh") or "").strip()
            if en or zh:
                out.append(f"- **{en}** — {zh}")
        out.append("")
    return "\n".join(out)


GLOBAL_QSS = """
QDialog { font-family: "Microsoft YaHei UI", "Segoe UI", "PingFang SC", sans-serif;
          background: #FFFFFF; }
QDialog QLabel, QDialog QCheckBox { color: #111827; font-size: 13px; }
QDialog QToolTip { background: #111827; color: #FFFFFF; border: none;
                   border-radius: 6px; padding: 6px 8px; font-size: 12px; }
QDialog QScrollBar:vertical { background: transparent; width: 10px; margin: 4px 2px; }
QDialog QScrollBar::handle:vertical { background: #D1D5DB; border-radius: 4px; min-height: 32px; }
QDialog QScrollBar::handle:vertical:hover { background: #9CA3AF; }
QDialog QScrollBar::add-line, QDialog QScrollBar::sub-line { height: 0; }
QDialog QScrollBar:horizontal { height: 10px; background: transparent; }
QDialog QScrollBar::handle:horizontal { background: #D1D5DB; border-radius: 4px; }
QDialog QTextBrowser { border: none; background: #FFFFFF; font-size: 14px;
                       selection-background-color: #DBEAFE; }
QDialog QTabWidget::pane { border: 1px solid #E5E7EB; border-radius: 12px;
                           top: -1px; background: #FFFFFF; }
QDialog QTabBar::tab { background: transparent; padding: 8px 20px; color: #6B7280;
                       font-size: 13px; border: none; }
QDialog QTabBar::tab:selected { color: #111827; font-weight: 600;
                                border-bottom: 2px solid #2563EB; }
QDialog QPushButton { border: 1px solid #D1D5DB; border-radius: 8px;
                      padding: 6px 16px; background: #FFFFFF; font-size: 13px;
                      min-height: 20px; }
QDialog QPushButton:hover { background: #F9FAFB; border-color: #9CA3AF; }
QDialog QPushButton:pressed { background: #F3F4F6; }
QDialog QLineEdit { border: 1px solid #D1D5DB; border-radius: 8px;
                     padding: 6px 10px; background: #FFFFFF;
                     font-size: 13px; }
QDialog QLineEdit:focus { border-color: #2563EB; }
"""


MENU_QSS = """
QMenu {
    background: #FFFFFF;
    border: 1px solid #E5E7EB;
    border-radius: 10px;
    padding: 6px;
    font-family: "Microsoft YaHei UI", "Segoe UI", "PingFang SC", sans-serif;
    font-size: 13px;
    color: #1F2937;
}
QMenu::item {
    padding: 7px 14px 7px 12px;
    border-radius: 6px;
    margin: 1px 0;
}
QMenu::item:selected {
    background: #EFF6FF;
    color: #2563EB;
}
QMenu::separator {
    height: 1px;
    background: #F1F5F9;
    margin: 5px 8px;
}
QMenu::indicator {
    width: 14px;
    height: 14px;
    margin-left: 4px;
}
"""


def _style_menu(m: QMenu) -> QMenu:
    m.setWindowFlags(m.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
    m.setAttribute(Qt.WA_TranslucentBackground, True)
    m.setStyleSheet(MENU_QSS)
    return m


SLIDER_QSS = """
QSlider::groove:horizontal {
    height: 5px;
    background: #E5E7EB;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: #2563EB;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #FFFFFF;
    border: 2px solid #2563EB;
    width: 12px;
    height: 12px;
    margin: -5px 0;
    border-radius: 7px;
}
QSlider::handle:horizontal:hover {
    background: #EFF6FF;
}
"""



def _fmt_time(sec) -> str:
    sec = max(0, int(sec))
    return "%02d:%02d" % (sec // 60, sec % 60)


def _mmss(stamp: str) -> int:
    try:
        parts = [int(x) for x in str(stamp).replace("：", ":").split(":")]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
    except Exception:
        pass
    return 0


# --------------------------------------------------------------------------- #
# 悬浮窗
# --------------------------------------------------------------------------- #
class Bridge(QObject):
    asr_done = Signal(str)
    mt_done = Signal(str, str, int)
    zh_raw = Signal(str)
    quit_now = Signal()
    shot = Signal()
    summary_done = Signal(str)
    feed_done = Signal()
    level = Signal(float)
    speaking = Signal(bool)
    draft = Signal(str, str)
    silence = Signal(bool)


class Overlay(QWidget):
    def __init__(self):
        super().__init__(
            None,
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMinimumSize(MIN_W, MIN_H)
        self.setMouseTracking(True)
        self.setWindowTitle("课堂同传")

        self._drag: QPoint | None = None
        self._mode: set[str] = set()
        self._start_geo: QRect | None = None
        self._start_pos: QPoint | None = None
        self._clickthrough = False
        self.size_locked = False
        self.font_scale = 1.0
        self.max_lines = 0
        self.opacity = 100
        self.draft_zh = True
        self.scale = 1.0
        self.theme = "dark"
        self.before_close = None
        self._speaking = False
        self._pulse_dim = False
        self._last_draft: tuple[str, str] = ("", "")
        self._follow_bottom = True
        self._prog_scroll = False
        self._pulse_timer = QTimer(self)
        self._pulse_timer.timeout.connect(self._on_pulse)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.card = QFrame(self)
        self.card.setObjectName("card")
        self.card.setMouseTracking(True)   # 没这个，悬停边缘不会触发鼠标样式变化
        outer.addWidget(self.card)

        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(16, 10, 14, 12)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(2)
        bar.setContentsMargins(0, 0, 0, 0)
        self.status = QLabel(self.card)
        self.status.setObjectName("status")
        self.status.setMouseTracking(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status.setMinimumWidth(40)
        self.status.setTextFormat(Qt.RichText)
        bar.addWidget(self.status, 1)

        self.meter = LevelMeter(parent=self.card)
        bar.addWidget(self.meter, 0)

        self.btnbox = QWidget(self.card)
        bhb = QHBoxLayout(self.btnbox)
        bhb.setContentsMargins(8, 0, 0, 0)
        bhb.setSpacing(4)

        self.btn_main = QPushButton("▶ 开始", self.btnbox)
        self.btn_main.setObjectName("main")
        self.btn_main.setMinimumWidth(68)
        self.btn_main.setFixedHeight(24)
        self.btn_pause2 = QPushButton("暂停", self.btnbox)
        self.btn_pause2.setObjectName("tool")
        self.btn_pause2.setFixedHeight(24)
        self.btn_pause2.setMinimumWidth(42)
        self.btn_pause2.setVisible(False)
        self.btn_hist = QPushButton("历史", self.btnbox)
        self.btn_hist.setObjectName("tool")
        self.btn_hist.setFixedHeight(24)
        self.btn_hist.setMinimumWidth(42)
        self.btn_gear = QPushButton("设置", self.btnbox)
        self.btn_gear.setObjectName("tool")
        self.btn_gear.setFixedHeight(24)
        self.btn_gear.setMinimumWidth(42)
        self.btn_close = QPushButton("✕", self.btnbox)
        self.btn_close.setObjectName("tool")
        self.btn_close.setFixedSize(26, 24)
        for b in (self.btn_main, self.btn_pause2, self.btn_hist, self.btn_gear, self.btn_close):
            b.setCursor(Qt.PointingHandCursor)
            bhb.addWidget(b)
        bar.addWidget(self.btnbox, 0)
        self.btnbox.setVisible(True)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(lambda: self.btnbox.setVisible(False))

        lay.addLayout(bar)

        line = QFrame(self.card)
        line.setObjectName("sep")
        line.setFixedHeight(1)
        lay.addWidget(line)

        self._entries: list[tuple[QLabel, str, str]] = []

        self.scroll = QScrollArea(self.card)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll.setMinimumHeight(32)
        self.scroll.viewport().setStyleSheet("background:transparent;")

        self.holder = QWidget()
        self.holder.setStyleSheet("background:transparent;")
        self.vbox = QVBoxLayout(self.holder)
        self.vbox.setContentsMargins(0, 2, 0, 2)
        self.vbox.setSpacing(12)
        self.vbox.addStretch(1)
        self.scroll.setWidget(self.holder)
        lay.addWidget(self.scroll, 1)

        self._draft_follow = True
        self._draft_prog_scroll = False

        self.draft_box = QScrollArea(self.card)
        self.draft_box.setObjectName("draft_box")
        self.draft_box.setWidgetResizable(True)
        self.draft_box.setFrameShape(QFrame.NoFrame)
        self.draft_box.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.draft_box.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.draft_box.setVisible(False)
        self.draft_box.setFixedHeight(0)
        self.draft_box.viewport().setStyleSheet("background:transparent;")

        self._draft_holder = QWidget()
        self._draft_holder.setStyleSheet("background:transparent;")
        dlay = QVBoxLayout(self._draft_holder)
        dlay.setContentsMargins(9, 5, 6, 5)
        dlay.setSpacing(0)

        self.draft = QLabel(self._draft_holder)
        self.draft.setObjectName("draft")
        self.draft.setWordWrap(True)
        self.draft.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.draft.setTextFormat(Qt.RichText)
        self.draft.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        dlay.addWidget(self.draft)
        self.draft_box.setWidget(self._draft_holder)
        lay.addWidget(self.draft_box)

        dsb = self.draft_box.verticalScrollBar()
        dsb.rangeChanged.connect(self._on_draft_scroll_range)
        dsb.sliderMoved.connect(self._on_draft_user_scroll)
        dsb.sliderReleased.connect(self._on_draft_user_scroll_end)
        dsb.valueChanged.connect(self._on_draft_scroll_value)

        sb = self.scroll.verticalScrollBar()
        sb.rangeChanged.connect(self._on_scroll_range)
        sb.sliderMoved.connect(self._on_user_scroll)
        sb.sliderReleased.connect(self._on_user_scroll_end)
        sb.valueChanged.connect(self._on_scroll_value)

        self.btn_bottom = QPushButton("↓ 最新", self.scroll.viewport())
        self.btn_bottom.setObjectName("jump")
        self.btn_bottom.setCursor(Qt.PointingHandCursor)
        self.btn_bottom.setVisible(False)
        self.btn_bottom.clicked.connect(self._jump_bottom)

        self.fade = FadeOut(QColor(22, 24, 30), self.scroll.viewport())

        self._placeholder: QLabel | None = QLabel(self.holder)
        self._placeholder.setTextFormat(Qt.RichText)
        self._placeholder.setText('<span style="color:#5E6B80">等待声音…</span>')
        self._placeholder.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.vbox.addWidget(self._placeholder)

        self._restyle()
        self.set_status("正在加载模型…", "#94a3b8")
        self._load_geometry()
        for w in (self.card, self.status, self.scroll.viewport(), self.draft_box.viewport()):
            w.installEventFilter(self)
        self.btn_close.clicked.connect(self.close)

    # -- 拖动 / 缩放 --------------------------------------------------------
    def eventFilter(self, obj, ev):
        et = ev.type()
        if et == QEvent.Resize and obj is self.scroll.viewport():
            self._place_fade()
            self._place_jump()
            if getattr(self, "_follow_bottom", True):
                self._scroll_bottom()
                QTimer.singleShot(0, self._scroll_bottom)
            return False

        if et == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            gp = ev.globalPosition().toPoint()
            edges = self._edges_at(self.mapFromGlobal(gp))
            if edges:
                self._mode = edges
                self._start_geo = self.geometry()
                self._start_pos = gp
                self._drag = None
            else:
                self._mode = set()
                self._start_geo = None
                self._drag = gp - self.frameGeometry().topLeft()
            return True

        if et == QEvent.MouseMove:
            self._poke()
            gp = ev.globalPosition().toPoint()
            if self._mode:
                self._resize_to(gp)
                return True
            if self._drag is not None and (ev.buttons() & Qt.LeftButton):
                self.move(gp - self._drag)
                return True
            self.setCursor(self._cursor_for(self._edges_at(self.mapFromGlobal(gp))))
            return False

        if et == QEvent.Wheel:
            if ev.modifiers() & Qt.ControlModifier:
                self.scale = max(0.7, min(2.2, self.scale + (0.08 if ev.angleDelta().y() > 0 else -0.08)))
                self._restyle()
                self._save_geometry()
                return True
            if obj is self.scroll.viewport():
                if ev.angleDelta().y() > 0:
                    self._follow_bottom = False
                elif ev.angleDelta().y() < 0:
                    QTimer.singleShot(0, self._on_user_scroll_end)
                return False
            if obj is self.draft_box.viewport():
                if ev.angleDelta().y() > 0:
                    self._draft_follow = False
                elif ev.angleDelta().y() < 0:
                    QTimer.singleShot(0, self._on_draft_user_scroll_end)
                return False

        if et == QEvent.MouseButtonRelease:
            self._mode = set()
            self._drag = None
            self._start_geo = None
            self._start_pos = None
            self._save_geometry()
            return True

        return super().eventFilter(obj, ev)

    # -- 外观 ---------------------------------------------------------------
    def _fade_qcolor(self) -> "QColor":
        op = max(40, min(100, int(getattr(self, "opacity", 100))))
        a = int(255 * op / 100)
        if os.environ.get("DSH_PALETTE") == "navy":
            return QColor(23, 30, 43, a)
        if self.theme == "light":
            return QColor(255, 255, 255, a)
        return QColor(22, 24, 30, a)

    def _palette(self) -> dict[str, str]:
        if os.environ.get("DSH_PALETTE") == "navy":
            return {
                "card": "rgba(23,30,43,251)",
                "border": "rgba(255,255,255,24)",
                "status": "#8FA6C2",
                "en": "#8CA3C0",
                "zh": "#F2F6FC",
                "tool": "rgba(198,212,230,165)",
                "hover": "rgba(255,255,255,26)",
                "accent": "#4ade80",
                "sep": "rgba(255,255,255,18)",
                "shadow": "26,32,48",
                "shadow_a": "110",
                "primary": "#3B6BF0",
                "primary_hover": "#2F5CDE",
                "draft": "#7E91AC",
            }
        if self.theme == "light":
            return {
                "card": "rgba(255,255,255,253)",
                "border": "rgba(229,232,239,255)",
                "status": "#98A0AF",
                "en": "#5F6878",
                "zh": "#161A22",
                "tool": "#98A0AF",
                "hover": "rgba(22,26,34,14)",
                "accent": "#0F9D58",
                "sep": "rgba(229,232,239,255)",
                "shadow": "26,32,48",
                "shadow_a": "60",
                "primary": "#3B6BF0",
                "primary_hover": "#2F5CDE",
                "draft": "#9AA3B2",
            }
        return {
            "card": "rgba(22,24,30,251)",
            "border": "rgba(255,255,255,22)",
            "status": "#8FA0B8",
            "en": "#8C9CB4",
            "zh": "#F2F5FA",
            "tool": "rgba(200,210,225,160)",
            "hover": "rgba(255,255,255,26)",
            "accent": "#4ade80",
            "sep": "rgba(255,255,255,16)",
            "shadow": "0,0,0",
            "shadow_a": "110",
            "primary": "#3B6BF0",
            "primary_hover": "#2F5CDE",
            "draft": "#7C8CA3",
        }

    def _restyle(self):
        s = self.scale
        c = self._palette()
        op = max(40, min(100, int(getattr(self, "opacity", 100))))
        alpha = int(255 * op / 100)
        c["card"] = re.sub(r",\s*\d+\)$", f",{alpha})", c["card"])
        draft_bg = "#F8FAFC" if self.theme == "light" else "rgba(255,255,255,10)"
        draft_bd = "#E5EAF2" if self.theme == "light" else "rgba(255,255,255,18)"
        sb_col = "rgba(15,23,42,36)" if self.theme == "light" else "rgba(255,255,255,50)"
        sb_hov = "rgba(15,23,42,72)" if self.theme == "light" else "rgba(255,255,255,95)"
        self.setStyleSheet(
            f"""
            #card {{
                background-color: {c['card']};
                border: 1px solid {c['border']};
                border-radius: 16px;
            }}
            QLabel {{ font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; }}
            #status {{ color: {c['status']}; font-size: {11*s:.0f}px; }}
            #sep    {{ background-color: {c['sep']}; }}
            #draft  {{
                color: {c['draft']};
                font-size: {14*s:.0f}px;
                background: transparent;
                border: none;
                padding: 0;
            }}
            #jump   {{
                background: #2563EB;
                color: #FFFFFF;
                border: none;
                border-radius: 10px;
                font-size: 11px;
                padding: 2px 8px;
            }}
            #jump:hover {{ background: #1D4ED8; }}
            #tool   {{
                color: {c['tool']};
                background: transparent;
                border: none;
                font-size: 12px;
                padding: 0 7px;
                border-radius: 6px;
            }}
            #tool:hover {{ color: {c['zh']}; background: {c['hover']}; border-radius: 6px; }}
            #main {{
                color: #ffffff;
                background: {c['primary']};
                border: none;
                border-radius: 12px;
                font-size: 12px;
                font-weight: 600;
                padding: 0 12px;
            }}
            #main:hover {{ background: {c['primary_hover']}; }}
            #main[running="true"] {{ background: #EF4444; }}
            #main[running="true"]:hover {{ background: #DC2626; }}
            """
        )
        if getattr(self, "scroll", None) is not None:
            self.scroll.setStyleSheet(
                "QScrollArea{background:transparent;border:none;}"
                "QScrollBar:vertical{width:5px;background:transparent;margin:2px 0;}"
                f"QScrollBar::handle:vertical{{background:{sb_col};"
                "border-radius:2px;min-height:24px;}"
                f"QScrollBar::handle:vertical:hover{{background:{sb_hov};}}"
                "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
                "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}"
            )
        if getattr(self, "draft_box", None) is not None:
            self.draft_box.setStyleSheet(
                f"QScrollArea#draft_box{{background:{draft_bg};border:1px solid {draft_bd};border-radius:8px;}}"
                "QScrollBar:vertical{width:4px;background:transparent;margin:4px 2px 4px 0;}"
                f"QScrollBar::handle:vertical{{background:{sb_col};"
                "border-radius:2px;min-height:18px;}"
                f"QScrollBar::handle:vertical:hover{{background:{sb_hov};}}"
                "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
                "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}"
            )
        if getattr(self, "_shadow", None) is not None:
            r, g, b = (int(x) for x in c["shadow"].split(","))
            self._shadow.setColor(QColor(r, g, b, int(c["shadow_a"])))
        if getattr(self, "meter", None) is not None:
            self.meter.set_color(c["accent"])
        if getattr(self, "fade", None) is not None:
            self.fade.set_color(self._fade_qcolor())
        if getattr(self, "_entries", None):
            self._refresh_depths(force=True)
        if getattr(self, "_last_draft", ("", "")) != ("", "") and getattr(self, "draft_box", None) is not None and self.draft_box.isVisible():
            self.set_draft(*self._last_draft)

    def set_theme(self, theme: str):
        self.theme = "light" if theme == "light" else "dark"
        self._restyle()

    # -- 布局 ---------------------------------------------------------------
    def resizeEvent(self, e):
        super().resizeEvent(e)
        if getattr(self, "_last_draft", ("", "")) != ("", "") and getattr(self, "draft_box", None) is not None and self.draft_box.isVisible():
            self.set_draft(*self._last_draft)
        self._place_fade()
        # 窗口窄了就把音量条收起来、状态文字换短版，避免控件挤在一起
        if getattr(self, "meter", None) is not None:
            self.meter.setVisible(self.width() >= 620)
        self._render_status()
        if getattr(self, "_follow_bottom", True):
            QTimer.singleShot(0, self._scroll_bottom)

    def _place_fade(self):
        if getattr(self, "fade", None) is None or getattr(self, "scroll", None) is None:
            return
        vp = self.scroll.viewport()
        sb = self.scroll.verticalScrollBar()
        show = sb.maximum() > 0 and vp.height() >= 70
        self.fade.setVisible(show)
        if show:
            self.fade.setGeometry(0, 0, vp.width(), 18)
            self.fade.raise_()

    # -- 位置记忆 -----------------------------------------------------------
    def _load_geometry(self):
        try:
            with open(UI_STATE, "r", encoding="utf-8-sig") as f:
                st = json.load(f)
            w = max(MIN_W, int(st["w"]))
            h = max(MIN_H, int(st["h"]))
            self.setGeometry(int(st["x"]), int(st["y"]), w, h)
            self.scale = float(st.get("scale", 1.0))
            self._restyle()
        except Exception:
            g = QApplication.primaryScreen().availableGeometry()
            self.setGeometry(g.center().x() - 380, g.bottom() - 230, 760, 190)

    def _save_geometry(self, force: bool = False):
        if getattr(self, "size_locked", False) and not force:
            return
        g = self.geometry()
        try:
            with open(UI_STATE, "w", encoding="utf-8") as f:
                json.dump({"x": g.x(), "y": g.y(), "w": g.width(), "h": g.height(),
                           "scale": self.scale}, f)
        except Exception:
            pass

    def closeEvent(self, e):
        self._save_geometry()
        if self.before_close is not None and not self.before_close():
            e.ignore()
            return
        super().closeEvent(e)
        QApplication.quit()

    # -- 边缘缩放 -----------------------------------------------------------
    def _edges_at(self, p: QPoint) -> set[str]:
        if getattr(self, "size_locked", False):
            return set()
        x, y, w, h = p.x(), p.y(), self.width(), self.height()
        e: set[str] = set()
        if x <= EDGE:
            e.add("l")
        elif x >= w - EDGE:
            e.add("r")
        if y <= EDGE:
            e.add("t")
        elif y >= h - EDGE:
            e.add("b")
        return e

    @staticmethod
    def _cursor_for(e: set[str]) -> Qt.CursorShape:
        if e == {"l"} or e == {"r"}:
            return Qt.SizeHorCursor
        if e == {"t"} or e == {"b"}:
            return Qt.SizeVerCursor
        if e in ({"l", "t"}, {"r", "b"}):
            return Qt.SizeFDiagCursor
        if e in ({"r", "t"}, {"l", "b"}):
            return Qt.SizeBDiagCursor
        return Qt.ArrowCursor

    def _resize_to(self, gp: QPoint):
        if not self._start_geo or not self._start_pos:
            return
        dx = gp.x() - self._start_pos.x()
        dy = gp.y() - self._start_pos.y()
        g = QRect(self._start_geo)

        if "l" in self._mode:
            g.setLeft(min(g.left() + dx, g.right() - MIN_W))
        if "r" in self._mode:
            g.setRight(max(g.right() + dx, g.left() + MIN_W))
        if "t" in self._mode:
            g.setTop(min(g.top() + dy, g.bottom() - MIN_H))
        if "b" in self._mode:
            g.setBottom(max(g.bottom() + dy, g.top() + MIN_H))
        self.setGeometry(g)

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        pos = e.position().toPoint()
        edges = self._edges_at(pos)
        if edges:
            self._mode = edges
            self._start_geo = self.geometry()
            self._start_pos = e.globalPosition().toPoint()
        else:
            self._mode = set()
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        gp = e.globalPosition().toPoint()
        if self._mode:
            self._resize_to(gp)
            return
        if self._drag is not None and e.buttons() & Qt.LeftButton:
            self.move(gp - self._drag)
            return
        self.setCursor(self._cursor_for(self._edges_at(e.position().toPoint())))

    def mouseReleaseEvent(self, e):
        self._mode = set()
        self._drag = None
        self._start_geo = None
        self._start_pos = None
        self._save_geometry()

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            self.scale = max(0.7, min(2.2, self.scale + (0.08 if e.angleDelta().y() > 0 else -0.08)))
            self._restyle()
            self._save_geometry()

    # -- 按钮 ---------------------------------------------------------------
    def _poke(self):
        pass

    def set_running(self, running: bool):
        self._running = running
        self.btn_main.setText("■ 停止" if running else "▶ 开始")
        self.btn_main.setProperty("running", running)
        self.btn_main.style().unpolish(self.btn_main)
        self.btn_main.style().polish(self.btn_main)
        self.btn_pause2.setVisible(running)
        if not running:
            self.btn_pause2.setText("暂停")

    def toggle_clickthrough(self):
        flags = self.windowFlags()
        if self._clickthrough:
            self.setWindowFlags(flags & ~Qt.WindowTransparentForInput)
        else:
            self.setWindowFlags(flags | Qt.WindowTransparentForInput)
        self._clickthrough = not self._clickthrough
        self.show()

    def set_status(self, text: str, color: str = "#4ade80"):
        self._status_full = text
        self._status_color = color
        self._render_status()

    def _render_status(self):
        full = getattr(self, "_status_full", "")
        color = getattr(self, "_status_color", "#4ade80")
        short = full.split(" · ")[-1] if " · " in full else full
        text = full if self.width() >= 560 else short
        if getattr(self, "_speaking", False) and getattr(self, "_pulse_dim", False):
            c = QColor(color)
            color = QColor(c.red(), c.green(), c.blue(), 90).name(QColor.HexArgb)
        self.status.setText(
            f'<span style="color:{color}">&#9679;</span>&nbsp;&nbsp;{text}'
        )

    def set_clickthrough(self, on: bool):
        """锁定鼠标穿透：点不到窗口，只能用托盘菜单解除。"""
        self._clickthrough = on
        self.setWindowFlag(Qt.WindowTransparentForInput, on)
        self.show()

    def set_silence(self, on: bool):
        """长时间没有声音时给出明确提示，别让人以为程序卡了。"""
        if not getattr(self, "_running", False):
            return
        if on:
            self.set_status("麦克风几乎没声音，检查设备或换个麦克风", "#f87171")
        else:
            self.set_status("正在录音 · 已恢复", "#f87171")

    def set_speaking(self, on: bool):
        """有人说话时让状态点呼吸，表示"在听，字还在路上"。"""
        self._speaking = on
        if on:
            if not self._pulse_timer.isActive():
                self._pulse_timer.start(420)
        else:
            self._pulse_timer.stop()
            self._pulse_dim = False
            self._render_status()

    def _on_pulse(self):
        self._pulse_dim = not self._pulse_dim
        self._render_status()

    def _html(self, en: str, zh: str, depth: int = 0) -> str:
        s = self.scale * self.font_scale
        if depth <= 0:
            es, zs = 12.0, 16.0
        elif depth == 1:
            es, zs = 11.5, 15.0
        else:
            es, zs = 11.5, 14.5
        if self.theme == "light":
            if depth <= 0:
                ec, zc = "#525B6B", "#0F172A"
            elif depth == 1:
                ec, zc = "#8892A2", "#475569"
            else:
                ec, zc = "#9CA3AF", "#64748B"
        else:
            if depth <= 0:
                ec, zc = "#94A3B8", "#F8FAFC"
            elif depth == 1:
                ec, zc = "#74849B", "#CBD5E1"
            else:
                ec, zc = "#5B6B82", "#94A3B8"
        en_s, zh_s = (en or "").strip(), (zh or "").strip()
        if not en_s or en_s == zh_s:
            return (
                f'<div style="color:{zc};font-size:{zs*s:.0f}px;'
                f'line-height:150%;">{html.escape(zh_s or en_s)}</div>'
            )
        return (
            f'<div style="color:{ec};font-size:{es*s:.0f}px;'
            f'line-height:145%;">{html.escape(en)}</div>'
            f'<div style="color:{zc};font-size:{zs*s:.0f}px;'
            f'line-height:145%;margin-top:3px;">{html.escape(zh)}</div>'
        )

    def _refresh_depths(self, force: bool = False):
        keep = int(getattr(self, "max_lines", 0))
        tail = self._entries if keep <= 0 else self._entries[-keep:]
        tail_set = {t[0] for t in tail}
        for lbl, _, _ in self._entries:
            if lbl not in tail_set and lbl.isVisible():
                lbl.setVisible(False)
        n = len(tail)
        for k, (lbl, en, zh) in enumerate(tail):
            if not lbl.isVisible():
                lbl.setVisible(True)
            depth = n - 1 - k
            bucket = min(depth, 2)
            if force or getattr(lbl, "_depth_bucket", None) != bucket:
                lbl.setText(self._html(en, zh, depth))
                lbl._depth_bucket = bucket
        QTimer.singleShot(90, self._place_fade)

    def set_draft(self, en: str = "", zh: str = ""):
        """正在说的那一句：动态按窗宽折行测高并在独立滚动框内显示，说完升格成定稿。"""
        en = (en or "").strip().lstrip("…·⋯. ")
        zh = (_clean_draft_zh(zh) if (getattr(self, "draft_zh", False) or not en) else "").lstrip("…·⋯. ")
        self._last_draft = (en, zh)
        if not en and not zh:
            self.draft.setText("")
            self.draft_box.setVisible(False)
            self.draft_box.setFixedHeight(0)
            self._draft_follow = True
            if getattr(self, "_follow_bottom", True):
                QTimer.singleShot(0, self._scroll_bottom)
            return
        from PySide6.QtGui import QTextDocument

        s = self.scale * self.font_scale
        c = self._palette()
        en_px = max(10, round(11.0 * s))
        zh_px = max(12, round(13.5 * s))
        vp_w = self.draft_box.viewport().width()
        box_w = vp_w if vp_w > 80 else max(180, self.card.width() - 32)
        text_w = max(140, box_w - 22)
        lim_en = 280
        if len(en) > lim_en:
            en = "…" + en[-lim_en:].lstrip()
        elif en:
            en = "· " + en
        lim_zh = 180
        if len(zh) > lim_zh:
            zh = "…" + zh[-lim_zh:].lstrip()
        elif zh:
            zh = "· " + zh
        parts = []
        if en:
            parts.append(f'<span style="font-size:{en_px}px;color:{c["draft"]}">{html.escape(en)}</span>')
        if zh:
            parts.append(f'<span style="font-size:{zh_px}px;color:{c["en"]}">{html.escape(zh)}</span>')
        body_html = (
            '<div style="font-family:\'Microsoft YaHei UI\',\'Segoe UI\',sans-serif;line-height:135%;">'
            + "<br>".join(parts)
            + "</div>"
        )
        self.draft.setText(body_html)
        self.draft.setTextFormat(Qt.RichText)
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(self.draft.font())
        doc.setHtml(body_html)
        doc.setTextWidth(text_w)
        text_h = int(doc.size().height() + 0.999)
        max_h = min(88, max(44, int(self.height() * 0.32)))
        self.draft_box.setFixedHeight(min(max_h, max(30, text_h + 12)))
        self.draft_box.setVisible(True)
        if getattr(self, "_draft_follow", True):
            QTimer.singleShot(0, self._scroll_draft_bottom)
            QTimer.singleShot(40, self._scroll_draft_bottom)
        if getattr(self, "_follow_bottom", True):
            QTimer.singleShot(0, self._scroll_bottom)
            QTimer.singleShot(40, self._scroll_bottom)

    def show_text(self, orig: str, trans: str) -> int:
        self.set_draft()

        if self._placeholder is not None:
            self._placeholder.setParent(None)
            self._placeholder.deleteLater()
            self._placeholder = None

        eid = getattr(self, "_next_eid", 0) + 1
        self._next_eid = eid
        lbl = QLabel(self.holder)
        lbl.setTextFormat(Qt.RichText)
        lbl.setWordWrap(True)
        lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        lbl.setText(self._html(orig, trans, 0))
        lbl._depth_bucket = 0
        lbl._entry_id = eid
        self.vbox.addWidget(lbl)
        self._entries.append((lbl, orig, trans))
        self._refresh_depths()

        while len(self._entries) > 500:
            old, _, _ = self._entries.pop(0)
            old.setParent(None)
            old.deleteLater()

        if getattr(self, "_follow_bottom", True):
            QTimer.singleShot(0, self._scroll_bottom)
            QTimer.singleShot(60, self._scroll_bottom)
        else:
            QTimer.singleShot(90, self._place_fade)
        return eid

    def update_entry(self, entry_id: int, orig: str, trans: str) -> bool:
        """原地更新指定字幕条目（中文课模式先出原字、后静默纠错，零等待不跳滚）。"""
        for i in range(len(self._entries) - 1, -1, -1):
            lbl, _, _ = self._entries[i]
            if getattr(lbl, "_entry_id", None) == entry_id:
                self._entries[i] = (lbl, orig, trans)
                depth = max(0, len(self._entries) - 1 - i)
                lbl.setText(self._html(orig, trans, depth))
                lbl._depth_bucket = min(depth, 2)
                if getattr(self, "_follow_bottom", True):
                    QTimer.singleShot(0, self._scroll_bottom)
                return True
        return False

    def _place_jump(self):
        if getattr(self, "btn_bottom", None) is None or getattr(self, "scroll", None) is None:
            return
        sb = self.scroll.verticalScrollBar()
        show = (not getattr(self, "_follow_bottom", True)) and (sb.maximum() - sb.value() > 48)
        self.btn_bottom.setVisible(show)
        if show:
            vp = self.scroll.viewport()
            self.btn_bottom.adjustSize()
            self.btn_bottom.move(
                max(4, vp.width() - self.btn_bottom.width() - 8),
                max(4, vp.height() - self.btn_bottom.height() - 6),
            )
            self.btn_bottom.raise_()

    def _jump_bottom(self):
        self._follow_bottom = True
        self._scroll_bottom()

    def _on_scroll_value(self, val: int):
        if getattr(self, "_prog_scroll", False):
            return
        sb = self.scroll.verticalScrollBar()
        if (sb.maximum() - val) <= 48:
            self._follow_bottom = True
        self._place_jump()

    def _on_user_scroll(self, val: int):
        if getattr(self, "_prog_scroll", False):
            return
        sb = self.scroll.verticalScrollBar()
        self._follow_bottom = (sb.maximum() - val) <= 48
        self._place_jump()

    def _on_user_scroll_end(self):
        if getattr(self, "_prog_scroll", False):
            return
        sb = self.scroll.verticalScrollBar()
        self._follow_bottom = (sb.maximum() - sb.value()) <= 48
        self._place_jump()

    def _on_scroll_range(self, _mn: int, _mx: int):
        if getattr(self, "_follow_bottom", True):
            self._scroll_bottom()

    def _scroll_bottom(self):
        sb = self.scroll.verticalScrollBar()
        self._prog_scroll = True
        try:
            sb.setValue(sb.maximum())
        finally:
            self._prog_scroll = False
        self._place_fade()

    def _scroll_draft_bottom(self):
        dsb = self.draft_box.verticalScrollBar()
        self._draft_prog_scroll = True
        try:
            dsb.setValue(dsb.maximum())
        finally:
            self._draft_prog_scroll = False

    def _on_draft_scroll_range(self, _mn: int, _mx: int):
        if getattr(self, "_draft_follow", True):
            self._scroll_draft_bottom()

    def _on_draft_scroll_value(self, val: int):
        if getattr(self, "_draft_prog_scroll", False):
            return
        dsb = self.draft_box.verticalScrollBar()
        if (dsb.maximum() - val) <= 16:
            self._draft_follow = True

    def _on_draft_user_scroll(self, val: int):
        if getattr(self, "_draft_prog_scroll", False):
            return
        dsb = self.draft_box.verticalScrollBar()
        self._draft_follow = (dsb.maximum() - val) <= 16

    def _on_draft_user_scroll_end(self):
        if getattr(self, "_draft_prog_scroll", False):
            return
        dsb = self.draft_box.verticalScrollBar()
        self._draft_follow = (dsb.maximum() - dsb.value()) <= 16
        self._place_jump()


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# 设置窗口
# --------------------------------------------------------------------------- #
def _save_config(cfg: dict) -> None:
    with open(os.path.join(ROOT, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _active_glossary(cfg: dict) -> str:
    """当前课程那一份词表。没有分类时退回旧的单份 glossary。"""
    courses = cfg.get("courses") or []
    act = cfg.get("active_course") or ""
    for c in courses:
        if c.get("name") == act:
            return (c.get("glossary") or "").strip()
    return (cfg.get("glossary") or "").strip()


def _input_devices() -> list[tuple[object, str]]:
    out: list[tuple[object, str]] = [(None, "系统默认麦克风")]
    try:
        for i, d in enumerate(sd.query_devices()):
            if d.get("max_input_channels", 0) > 0:
                out.append((i, d["name"]))
    except Exception:
        pass
    return out


def _parse_ver(v: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(x) for x in nums[:4]) if nums else (0,)


def _git_blob_sha(path: str) -> str:
    import hashlib

    with open(path, "rb") as f:
        data = f.read()
    hdr = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(hdr + data).hexdigest()


def _check_update_info(target_file: str | None = None) -> dict:
    """检查 GitHub 最新 Release（便携版）与 main 分支 overlay.py（源码版）。"""
    frozen = bool(getattr(sys, "frozen", False))
    mode = "portable" if frozen else "source"
    info = {
        "mode": mode,
        "current_ver": APP_VERSION,
        "release_tag": "",
        "release_url": f"https://github.com/{GITHUB_REPO}/releases/latest",
        "release_notes": "",
        "zip_url": "",
        "latest_label": f"v{APP_VERSION}",
        "notes": "",
        "download_url": "",
        "has_update": False,
    }
    headers = {"User-Agent": "CaptiNote-Updater", "Accept": "application/vnd.github+json"}

    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest", headers=headers
        )
        with _proxy_then_direct_urlopen(req, timeout=10) as resp:
            rel = json.load(resp)
        info["release_tag"] = str(rel.get("tag_name") or "").strip()
        if rel.get("html_url"):
            info["release_url"] = str(rel["html_url"])
        info["release_notes"] = str(rel.get("body") or "").strip()
        for asset in rel.get("assets") or []:
            nm = str(asset.get("name") or "")
            if nm.lower().endswith(".zip") and asset.get("browser_download_url"):
                info["zip_url"] = str(asset["browser_download_url"])
                break
    except Exception as exc:
        _log(f"检查 Release 失败 {exc.__class__.__name__}: {exc}")

    if frozen:
        tag = info["release_tag"]
        info["latest_label"] = tag or f"v{APP_VERSION}"
        info["download_url"] = info["zip_url"]
        info["notes"] = info["release_notes"] or "暂无更新说明。"
        info["has_update"] = bool(tag) and (_parse_ver(tag) > _parse_ver(APP_VERSION))
        return info

    # 源码模式：同时比对 GitHub main 上的 overlay.py blob SHA 和最新提交说明
    local_file = target_file or os.path.abspath(__file__)
    local_sha = _git_blob_sha(local_file) if os.path.isfile(local_file) else ""
    remote_blob_sha = ""
    raw_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/overlay.py"
    commit_line = ""
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/contents/overlay.py?ref=main",
            headers=headers,
        )
        with _proxy_then_direct_urlopen(req, timeout=10) as resp:
            cobj = json.load(resp)
        remote_blob_sha = str(cobj.get("sha") or "").strip()
        if cobj.get("download_url"):
            raw_url = str(cobj["download_url"])
    except Exception as exc:
        _log(f"检查源码版本失败 {exc.__class__.__name__}: {exc}")
        raise

    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/commits/main",
            headers=headers,
        )
        with _proxy_then_direct_urlopen(req, timeout=10) as resp:
            cm = json.load(resp)
        sha8 = str(cm.get("sha") or "")[:7]
        msg = (str((cm.get("commit") or {}).get("message") or "").splitlines() or [""])[0]
        dt = str(((cm.get("commit") or {}).get("committer") or {}).get("date") or "")[:10]
        commit_line = f"main · {sha8}（{dt}）\n{msg}"
    except Exception:
        pass

    tag = info["release_tag"]
    has_new_rel = bool(tag) and (_parse_ver(tag) > _parse_ver(APP_VERSION))
    has_new_blob = bool(remote_blob_sha) and (remote_blob_sha != local_sha)
    info["has_update"] = has_new_rel or has_new_blob
    info["download_url"] = raw_url
    if has_new_blob and commit_line:
        info["latest_label"] = commit_line.splitlines()[0]
    elif tag:
        info["latest_label"] = tag
    note_parts = [p for p in (commit_line, info["release_notes"]) if p]
    info["notes"] = "\n\n".join(note_parts) if note_parts else "已连接 GitHub，暂无更多说明。"
    return info


def _apply_source_update(
    download_url: str,
    target_file: str | None = None,
    progress_cb=None,
) -> str:
    """下载并校验新版 overlay.py，备份旧版后原子替换。"""
    import py_compile

    target = target_file or os.path.abspath(__file__)
    tmp_path = target + ".new"
    req = urllib.request.Request(download_url, headers={"User-Agent": "CaptiNote-Updater"})
    if progress_cb:
        progress_cb(20)
    with _proxy_then_direct_urlopen(req, timeout=30) as resp:
        data = resp.read()
    if progress_cb:
        progress_cb(60)
    text = data.decode("utf-8")
    if len(text.strip()) < 1000:
        raise ValueError("下载的文件内容异常（过短）")
    with open(tmp_path, "wb") as f:
        f.write(data)
    try:
        py_compile.compile(tmp_path, doraise=True)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    if progress_cb:
        progress_cb(85)
    bdir = os.path.join(os.path.dirname(target), "backups")
    os.makedirs(bdir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = os.path.join(bdir, f"overlay_pre_update_{ts}.py")
    shutil.copy2(target, bak)
    os.replace(tmp_path, target)
    if progress_cb:
        progress_cb(100)
    _log(f"源码更新成功，旧版已备份至 {bak}")
    return bak


def _safe_extract_zip(zf, stage: str) -> None:
    """校验压缩包成员路径防止 Zip-Slip 穿越后再解压。"""
    stage_real = os.path.realpath(stage)
    for info in zf.infolist():
        dest = os.path.realpath(os.path.join(stage_real, info.filename))
        if os.path.commonpath([stage_real, dest]) != stage_real:
            raise ValueError(f"不安全的压缩包路径: {info.filename}")
    zf.extractall(stage)


def _apply_portable_update(zip_url: str, progress_cb=None) -> str:
    """下载便携版 zip 并生成独立更新脚本（保留配置/录音/模型/词表）。"""
    import zipfile

    bdir = os.path.join(ROOT, "backups")
    os.makedirs(bdir, exist_ok=True)
    zpath = os.path.join(bdir, "update_pkg.zip")
    req = urllib.request.Request(zip_url, headers={"User-Agent": "CaptiNote-Updater"})
    if progress_cb:
        progress_cb(15)
    with _proxy_then_direct_urlopen(req, timeout=120) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        with open(zpath, "wb") as f:
            while True:
                ch = resp.read(65536)
                if not ch:
                    break
                f.write(ch)
                got += len(ch)
                if progress_cb and total > 0:
                    progress_cb(15 + int(70 * got / total))
    stage = os.path.join(bdir, "_update_stage")
    if os.path.isdir(stage):
        shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    with zipfile.ZipFile(zpath, "r") as zf:
        _safe_extract_zip(zf, stage)
    # 如果压缩包多套了一层目录，自动下钻
    entries = os.listdir(stage)
    src_root = stage
    if len(entries) == 1 and os.path.isdir(os.path.join(stage, entries[0])):
        src_root = os.path.join(stage, entries[0])
    cmd_path = os.path.join(bdir, "apply_update.cmd")
    exe_path = sys.executable
    _cmd_esc = lambda p: p.replace("%", "%%")
    with open(cmd_path, "w", encoding="utf-8") as f:
        f.write(
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            "timeout /t 2 /nobreak >nul\r\n"
            f'robocopy "{_cmd_esc(src_root)}" "{_cmd_esc(ROOT)}" /E /R:5 /W:1 '
            "/XF config.json glossary.json ui_state.json "
            "/XD recordings models logs backups >nul\r\n"
            "if %errorlevel% lss 8 (\r\n"
            f'  rmdir /s /q "{_cmd_esc(stage)}" >nul 2>nul\r\n'
            f'  del /f /q "{_cmd_esc(zpath)}" >nul 2>nul\r\n'
            ")\r\n"
            f'start "" "{_cmd_esc(exe_path)}"\r\n'
        )
    if progress_cb:
        progress_cb(100)
    _log(f"便携版更新包已就绪：{cmd_path}")
    return cmd_path


class UpdateDialog(QDialog):
    """检查更新与一键更新弹窗（兼容源码模式与便携版 exe）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.resize(480, 340)
        self.setWindowIcon(QIcon(os.path.join(ROOT, "app.png")))
        self.setStyleSheet(
            "QDialog { background: #F5F7FA; }"
            "#ucard { background: #FFFFFF; border: 1px solid #E6EAF0; border-radius: 12px; }"
            "QLabel { color: #1F2937; font-size: 13px; background: transparent; }"
            "#utitle { font-size: 16px; font-weight: 700; color: #111827; }"
            "#ubadge { background: #EFF6FF; color: #1D4ED8; border-radius: 9px; "
            "padding: 2px 10px; font-size: 11px; font-weight: 600; }"
            "QPlainTextEdit { background: #F9FAFB; border: 1px solid #E5E7EB; "
            "border-radius: 8px; padding: 8px 10px; color: #374151; font-size: 12px; }"
            "QProgressBar { border: 1px solid #E5E7EB; border-radius: 6px; "
            "background: #F3F4F6; height: 8px; text-align: center; font-size: 10px; }"
            "QProgressBar::chunk { background: #2563EB; border-radius: 5px; }"
            "QPushButton { background: #FFFFFF; color: #374151; border: 1px solid #D1D5DB; "
            "border-radius: 8px; padding: 6px 14px; font-size: 13px; }"
            "QPushButton:hover { background: #F9FAFB; }"
            "QPushButton:disabled { color: #9CA3AF; background: #F3F4F6; }"
            "#btn_up { background: #2563EB; color: #FFFFFF; border: none; font-weight: 600; }"
            "#btn_up:hover { background: #1D4ED8; }"
            "#btn_up:disabled { background: #BFDBFE; color: #EFF6FF; }"
        )
        self._info: dict | None = None
        self._q: queue.Queue = queue.Queue()
        self._busy = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        card = QFrame()
        card.setObjectName("ucard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        hrow = QHBoxLayout()
        t = QLabel("检查更新")
        t.setObjectName("utitle")
        mode_lbl = "便携版" if getattr(sys, "frozen", False) else "源码模式"
        badge = QLabel(f"当前 v{APP_VERSION} · {mode_lbl}")
        badge.setObjectName("ubadge")
        hrow.addWidget(t)
        hrow.addStretch(1)
        hrow.addWidget(badge)
        lay.addLayout(hrow)

        self.lab_status = QLabel("正在连接 GitHub 检查更新…")
        self.lab_status.setWordWrap(True)
        lay.addWidget(self.lab_status)

        self.txt_notes = QPlainTextEdit()
        self.txt_notes.setReadOnly(True)
        self.txt_notes.setPlaceholderText("更新说明将显示在这里…")
        lay.addWidget(self.txt_notes, 1)

        self.pbar = QProgressBar()
        self.pbar.setRange(0, 100)
        self.pbar.setTextVisible(False)
        self.pbar.setVisible(False)
        lay.addWidget(self.pbar)

        brow = QHBoxLayout()
        brow.setSpacing(8)
        self.btn_recheck = QPushButton("重新检查")
        self.btn_open = QPushButton("打开 GitHub")
        self.btn_update = QPushButton("立即更新")
        self.btn_update.setObjectName("btn_up")
        self.btn_update.setEnabled(False)
        self.btn_close = QPushButton("关闭")
        for b in (self.btn_recheck, self.btn_open, self.btn_update, self.btn_close):
            b.setCursor(Qt.PointingHandCursor)
        brow.addWidget(self.btn_recheck)
        brow.addWidget(self.btn_open)
        brow.addStretch(1)
        brow.addWidget(self.btn_update)
        brow.addWidget(self.btn_close)
        lay.addLayout(brow)
        outer.addWidget(card)

        self.btn_recheck.clicked.connect(self.start_check)
        self.btn_open.clicked.connect(self._open_github)
        self.btn_update.clicked.connect(self._start_update)
        self.btn_close.clicked.connect(self.reject)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(120)
        QTimer.singleShot(80, self.start_check)

    def _open_github(self):
        import webbrowser

        url = (self._info or {}).get("release_url") or f"https://github.com/{GITHUB_REPO}/releases"
        webbrowser.open(url)

    def start_check(self):
        if self._busy:
            return
        self._busy = True
        self.btn_recheck.setEnabled(False)
        self.btn_update.setEnabled(False)
        self.pbar.setVisible(False)
        self.lab_status.setText("正在连接 GitHub 检查更新…")

        def _work():
            try:
                info = _check_update_info()
                self._q.put(("check_ok", info))
            except Exception as exc:
                self._q.put(("check_err", f"{exc.__class__.__name__}: {exc}"))

        threading.Thread(target=_work, daemon=True).start()

    def _apply_info(self, info: dict):
        self._info = info
        self.txt_notes.setPlainText(info.get("notes") or "暂无更新说明。")
        if info.get("has_update"):
            self.lab_status.setText(
                f"发现新版本：{info.get('latest_label') or '可用更新'}（点击「立即更新」会自动备份旧版）"
            )
            self.btn_update.setEnabled(bool(info.get("download_url")))
        else:
            self.lab_status.setText("当前已是最新版本，无需更新。")
            self.btn_update.setEnabled(False)

    def _start_update(self):
        if self._busy or not self._info or not self._info.get("download_url"):
            return
        self._busy = True
        self.btn_recheck.setEnabled(False)
        self.btn_update.setEnabled(False)
        self.btn_update.setText("更新中…")
        self.pbar.setValue(5)
        self.pbar.setVisible(True)
        self.lab_status.setText("正在下载并校验更新…")
        info = self._info

        def _work():
            try:
                cb = lambda v: self._q.put(("prog", int(v)))
                if info.get("mode") == "portable":
                    res = _apply_portable_update(info["download_url"], progress_cb=cb)
                else:
                    res = _apply_source_update(info["download_url"], progress_cb=cb)
                self._q.put(("upd_ok", (info.get("mode"), res)))
            except Exception as exc:
                self._q.put(("upd_err", f"{exc.__class__.__name__}: {exc}"))

        threading.Thread(target=_work, daemon=True).start()

    def _poll(self):
        while not self._q.empty():
            tag, payload = self._q.get()
            if tag == "check_ok":
                self._busy = False
                self.btn_recheck.setEnabled(True)
                self._apply_info(payload)
            elif tag == "check_err":
                self._busy = False
                self.btn_recheck.setEnabled(True)
                self.btn_update.setEnabled(False)
                self.lab_status.setText(f"检查失败：{payload}")
            elif tag == "prog":
                self.pbar.setValue(payload)
            elif tag == "upd_err":
                self._busy = False
                self.btn_recheck.setEnabled(True)
                self.btn_update.setEnabled(True)
                self.btn_update.setText("立即更新")
                self.pbar.setVisible(False)
                self.lab_status.setText(f"更新失败：{payload}")
            elif tag == "upd_ok":
                self._busy = False
                mode, res = payload
                self.btn_update.setText("已完成")
                self.lab_status.setText("更新已就绪，重启 CaptiNote 即可生效。")
                if _ask(self, "更新完成", "已备份旧版并完成更新，现在重启 CaptiNote 生效吗？", "立即重启", "稍后"):
                    par = self.parent()
                    if par is not None and hasattr(par, "_save_geometry"):
                        try:
                            par._save_geometry()
                        except Exception:
                            pass
                    _release_single_instance()
                    if mode == "portable":
                        import subprocess

                        subprocess.Popen(["cmd", "/c", res], creationflags=0x08000000)
                        QApplication.quit()
                    else:
                        os.execl(sys.executable, sys.executable, *sys.argv)

    def done(self, r: int):
        if getattr(self, "_timer", None) is not None:
            self._timer.stop()
        super().done(r)


class SettingsDialog(QDialog):
    TR_LABELS = ["DeepSeek（用 key，质量最好）", "MyMemory（免费，不用 key）",
                 "本地翻译（不用 key，离线）", "不翻译，只出英文"]
    TR_VALUES = ["deepseek", "mymemory", "local", "off"]
    MODELS = ["small", "medium", "large-v3-turbo"]

    def __init__(self, parent, cfg: dict):
        super().__init__(parent)
        self._light_qss = """
            QDialog { background: #F5F7FA; }
            #sidebar { background: #FFFFFF; border-right: 1px solid #E5E7EB; }
            #content { background: #F5F7FA; }
            #sec { background: #FFFFFF; border: 1px solid #E6EAF0; border-radius: 12px; }
            #footer { background: #FFFFFF; border-top: 1px solid #E5E7EB; }
            #brand { font-size: 15px; font-weight: 700; color: #111827; }
            #brand_sub { font-size: 11px; color: #6B7280; }
            #page_title { font-size: 16px; font-weight: 700; color: #111827; }
            #sec_title { font-size: 12px; font-weight: 600; color: #6B7280; }
            #hint { font-size: 12px; color: #6B7280; }
            #nav {
                text-align: left; border: none; border-radius: 8px;
                padding: 0 12px; font-size: 13px; color: #4B5563;
                background: transparent;
            }
            #nav:hover { background: #F3F4F6; color: #111827; }
            #nav:checked { background: #EFF6FF; color: #2563EB; font-weight: 600; }
            QLabel { color: #374151; font-size: 13px; background: transparent; }
            QCheckBox { color: #374151; font-size: 13px; spacing: 8px; }
            QLineEdit {
                border: 1px solid #D1D5DB; border-radius: 6px;
                padding: 0 10px; background: #FFFFFF; color: #111827; font-size: 13px;
            }
            QLineEdit:focus { border-color: #2563EB; }
            QPlainTextEdit {
                border: 1px solid #D1D5DB; border-radius: 8px;
                padding: 8px 10px; background: #FFFFFF; color: #111827; font-size: 13px;
            }
            QPlainTextEdit:focus { border-color: #2563EB; }
            #btn_ghost {
                background: #FFFFFF; color: #374151; border: 1px solid #D1D5DB;
                border-radius: 8px; padding: 0 12px; font-size: 13px;
            }
            #btn_ghost:hover { background: #F9FAFB; border-color: #9CA3AF; }
            #btn_primary {
                background: #2563EB; color: #FFFFFF; border: none;
                border-radius: 8px; padding: 0 16px; font-size: 13px; font-weight: 600;
            }
            #btn_primary:hover { background: #1D4ED8; }
            #btn_danger {
                background: #FFFFFF; color: #DC2626; border: 1px solid #FECACA;
                border-radius: 8px; padding: 0 12px; font-size: 13px;
            }
            #btn_danger:hover { background: #FEF2F2; }
            #count_badge {
                background: #F3F4F6; color: #4B5563; border-radius: 10px;
                padding: 2px 8px; font-size: 11px; font-weight: 600;
            }
            #pill_seg {
                background: #F3F4F6; color: #6B7280; border: 1px solid #E5E7EB;
                border-radius: 6px; padding: 0 10px; font-size: 12px;
            }
            #pill_seg:hover { color: #111827; }
            #pill_seg:checked {
                background: #FFFFFF; color: #2563EB; border-color: #CBD5E1; font-weight: 600;
            }
            #gloss_tbl {
                border: 1px solid #E5E7EB; border-radius: 8px; background: #FFFFFF;
                alternate-background-color: #F9FAFB; color: #111827; font-size: 12px;
                selection-background-color: #EFF6FF; selection-color: #111827;
            }
            #gloss_tbl::item { padding: 4px 8px; border-bottom: 1px solid #F3F4F6; }
            QHeaderView::section {
                background: #F8FAFC; color: #6B7280; border: none;
                border-bottom: 1px solid #E5E7EB; padding: 6px 8px;
                font-size: 11px; font-weight: 600;
            }
            #row_del {
                background: transparent; border: none; color: #9CA3AF;
                font-size: 14px; border-radius: 4px;
            }
            #row_del:hover { background: #FEE2E2; color: #DC2626; }
            QScrollBar:vertical { background: transparent; width: 6px; margin: 2px 0; }
            QScrollBar::handle:vertical { background: #D1D5DB; border-radius: 3px; min-height: 24px; }
            QScrollBar::handle:vertical:hover { background: #9CA3AF; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """
        self._dark_qss = """
            QDialog { background: #14171D; }
            #sidebar { background: #1B1F27; border-right: 1px solid #2A303C; }
            #content { background: #14171D; }
            #sec { background: #1C2029; border: 1px solid #2A303C; border-radius: 12px; }
            #footer { background: #1B1F27; border-top: 1px solid #2A303C; }
            #brand { font-size: 15px; font-weight: 700; color: #F8FAFC; }
            #brand_sub { font-size: 11px; color: #94A3B8; }
            #page_title { font-size: 16px; font-weight: 700; color: #F8FAFC; }
            #sec_title { font-size: 12px; font-weight: 600; color: #94A3B8; }
            #hint { font-size: 12px; color: #94A3B8; }
            #nav {
                text-align: left; border: none; border-radius: 8px;
                padding: 0 12px; font-size: 13px; color: #94A3B8;
                background: transparent;
            }
            #nav:hover { background: #232834; color: #F1F5F9; }
            #nav:checked { background: #253047; color: #60A5FA; font-weight: 600; }
            QLabel { color: #CBD5E1; font-size: 13px; background: transparent; }
            QCheckBox { color: #CBD5E1; font-size: 13px; spacing: 8px; }
            QComboBox {
                background: #232834; color: #F1F5F9; border: 1px solid #333B4A;
                border-radius: 6px; padding: 0 10px; font-size: 13px;
            }
            QComboBox QAbstractItemView {
                background: #232834; color: #F1F5F9;
                selection-background-color: #2F3B52; border: 1px solid #333B4A;
            }
            QLineEdit {
                border: 1px solid #333B4A; border-radius: 6px;
                padding: 0 10px; background: #232834; color: #F1F5F9; font-size: 13px;
            }
            QLineEdit:focus { border-color: #3B82F6; }
            QPlainTextEdit {
                border: 1px solid #333B4A; border-radius: 8px;
                padding: 8px 10px; background: #232834; color: #F1F5F9; font-size: 13px;
            }
            QPlainTextEdit:focus { border-color: #3B82F6; }
            #btn_ghost {
                background: #232834; color: #E2E8F0; border: 1px solid #333B4A;
                border-radius: 8px; padding: 0 12px; font-size: 13px;
            }
            #btn_ghost:hover { background: #2B3140; }
            #btn_primary {
                background: #2563EB; color: #FFFFFF; border: none;
                border-radius: 8px; padding: 0 16px; font-size: 13px; font-weight: 600;
            }
            #btn_primary:hover { background: #1D4ED8; }
            #btn_danger {
                background: #232834; color: #F87171; border: 1px solid #5B2B30;
                border-radius: 8px; padding: 0 12px; font-size: 13px;
            }
            #btn_danger:hover { background: #332026; }
            #count_badge {
                background: #232834; color: #94A3B8; border-radius: 10px;
                padding: 2px 8px; font-size: 11px; font-weight: 600;
            }
            #pill_seg {
                background: #232834; color: #94A3B8; border: 1px solid #333B4A;
                border-radius: 6px; padding: 0 10px; font-size: 12px;
            }
            #pill_seg:hover { color: #F1F5F9; }
            #pill_seg:checked {
                background: #253047; color: #60A5FA; border-color: #3B82F6; font-weight: 600;
            }
            #gloss_tbl {
                border: 1px solid #333B4A; border-radius: 8px; background: #1C2029;
                alternate-background-color: #212631; color: #F1F5F9; font-size: 12px;
                selection-background-color: #253047; selection-color: #F8FAFC;
            }
            #gloss_tbl::item { padding: 4px 8px; border-bottom: 1px solid #2A303C; }
            QHeaderView::section {
                background: #232834; color: #94A3B8; border: none;
                border-bottom: 1px solid #333B4A; padding: 6px 8px;
                font-size: 11px; font-weight: 600;
            }
            #row_del {
                background: transparent; border: none; color: #64748B;
                font-size: 14px; border-radius: 4px;
            }
            #row_del:hover { background: #451B22; color: #F87171; }
            QScrollBar:vertical { background: transparent; width: 6px; margin: 2px 0; }
            QScrollBar::handle:vertical { background: #3B4252; border-radius: 3px; min-height: 24px; }
            QScrollBar::handle:vertical:hover { background: #4C566A; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """
        self.setWindowTitle("课堂同传 · 设置")
        self.setMinimumSize(620, 440)
        self.resize(680, 490)
        self._cfg = dict(cfg)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---------- 左侧导航栏 ----------
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(156)
        sbl = QVBoxLayout(sidebar)
        sbl.setContentsMargins(12, 18, 12, 14)
        sbl.setSpacing(4)

        brand = QLabel("CaptiNote")
        brand.setObjectName("brand")
        brand_sub = QLabel("设置")
        brand_sub.setObjectName("brand_sub")
        sbl.addWidget(brand)
        sbl.addWidget(brand_sub)
        sbl.addSpacing(12)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for idx_nav, text_nav in enumerate(["识别与翻译", "字幕外观", "课程术语表"]):
            nb = QPushButton(text_nav)
            nb.setObjectName("nav")
            nb.setCheckable(True)
            nb.setFixedHeight(36)
            nb.setCursor(Qt.PointingHandCursor)
            self.nav_group.addButton(nb, idx_nav)
            sbl.addWidget(nb)
            if idx_nav == 0:
                nb.setChecked(True)

        sbl.addStretch(1)
        sb_foot = QLabel(f"v{APP_VERSION} · 本地优先")
        sb_foot.setObjectName("brand_sub")
        sbl.addWidget(sb_foot)
        root.addWidget(sidebar)

        # ---------- 右侧内容 + 底栏 ----------
        right = QWidget()
        right.setObjectName("content")
        rlay = QVBoxLayout(right)
        rlay.setContentsMargins(0, 0, 0, 0)
        rlay.setSpacing(0)

        self.stack = QStackedWidget()
        self.nav_group.idClicked.connect(self.stack.setCurrentIndex)

        def _make_card(title_txt: str):
            card = QFrame()
            card.setObjectName("sec")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(16, 12, 16, 14)
            cl.setSpacing(10)
            st = QLabel(title_txt)
            st.setObjectName("sec_title")
            cl.addWidget(st)
            return card, cl

        # ---------- Page 0: 识别与翻译 ----------
        p0 = QWidget()
        v0 = QVBoxLayout(p0)
        v0.setContentsMargins(20, 18, 20, 14)
        v0.setSpacing(12)
        t0 = QLabel("识别与翻译")
        t0.setObjectName("page_title")
        v0.addWidget(t0)

        c_tr, c_tr_l = _make_card("翻译服务")
        f_tr = QFormLayout()
        f_tr.setContentsMargins(0, 0, 0, 0)
        f_tr.setSpacing(10)
        f_tr.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.cb_tr = QComboBox()
        self.cb_tr.setFixedHeight(32)
        self.cb_tr.addItems(self.TR_LABELS)
        cur = self._cfg.get("translator", "local")
        if cur in self.TR_VALUES:
            self.cb_tr.setCurrentIndex(self.TR_VALUES.index(cur))
        f_tr.addRow("翻译方式", self.cb_tr)

        self.ed_key = QLineEdit(self._cfg.get("api_key", ""))
        self.ed_key.setFixedHeight(32)
        self.ed_key.setEchoMode(QLineEdit.Password)
        self.ed_key.setPlaceholderText("sk-...（只有 DeepSeek 才用到，只存在本机 config.json）")
        self.btn_eye = QPushButton("显示")
        self.btn_eye.setObjectName("btn_ghost")
        self.btn_eye.setFixedHeight(32)
        self.btn_eye.setMinimumWidth(58)
        self.btn_eye.setCursor(Qt.PointingHandCursor)

        def _toggle_eye():
            show = self.ed_key.echoMode() == QLineEdit.Password
            self.ed_key.setEchoMode(QLineEdit.Normal if show else QLineEdit.Password)
            self.btn_eye.setText("隐藏" if show else "显示")

        self.btn_eye.clicked.connect(_toggle_eye)
        key_row = QHBoxLayout()
        key_row.setContentsMargins(0, 0, 0, 0)
        key_row.setSpacing(6)
        key_row.addWidget(self.ed_key, 1)
        key_row.addWidget(self.btn_eye)
        f_tr.addRow("API Key", key_row)

        def _key_changed(text: str):
            if text.strip() and self.TR_VALUES[self.cb_tr.currentIndex()] in ("mymemory", "local"):
                self.cb_tr.setCurrentIndex(self.TR_VALUES.index("deepseek"))

        self.ed_key.textChanged.connect(_key_changed)
        c_tr_l.addLayout(f_tr)
        v0.addWidget(c_tr)

        c_asr, c_asr_l = _make_card("语音识别与音频")
        f_asr = QFormLayout()
        f_asr.setContentsMargins(0, 0, 0, 0)
        f_asr.setSpacing(10)
        f_asr.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.cb_engine = QComboBox()
        self.cb_engine.setFixedHeight(32)
        self.cb_engine.addItem("Parakeet（英语推荐，快 13 倍、自带标点）", "parakeet")
        self.cb_engine.addItem("SenseVoice（中文课推荐，20 倍速、自带标点）", "sensevoice")
        self.cb_engine.addItem("Whisper（支持多语言，延迟较高）", "whisper")
        _eng = self._cfg.get("asr_engine", "parakeet")
        for _i in range(self.cb_engine.count()):
            if self.cb_engine.itemData(_i) == _eng:
                self.cb_engine.setCurrentIndex(_i)
        f_asr.addRow("识别引擎", self.cb_engine)

        self.cb_lang = QComboBox()
        self.cb_lang.setFixedHeight(32)
        for _label, _val in [
            ("英语（推荐，最快最准）", "en"),
            ("中文（中文课模式 · SenseVoice 极速）", "zh"),
            ("自动检测", None),
            ("日语", "ja"),
            ("韩语", "ko"),
            ("西班牙语", "es"),
            ("法语", "fr"),
            ("德语", "de"),
        ]:
            self.cb_lang.addItem(_label, _val)
        _cl = self._cfg.get("language", "en")
        for _i in range(self.cb_lang.count()):
            if self.cb_lang.itemData(_i) == _cl:
                self.cb_lang.setCurrentIndex(_i)
        f_asr.addRow("识别语言", self.cb_lang)

        self.cb_model = QComboBox()
        self.cb_model.setFixedHeight(32)
        for _label, _val in [
            ("轻量 small · 约 460 MB · 快，准确率一般", "small"),
            ("标准 large-v3-turbo · 约 780 MB · 推荐", "large-v3-turbo"),
            ("多语言 large-v3 · 约 3 GB · 支持日韩等", "large-v3"),
        ]:
            self.cb_model.addItem(_label, _val)
        _cur = self._cfg.get("model", "large-v3-turbo")
        for _i in range(self.cb_model.count()):
            if self.cb_model.itemData(_i) == _cur:
                self.cb_model.setCurrentIndex(_i)
        f_asr.addRow("Whisper 模型", self.cb_model)

        self.cb_src = QComboBox()
        self.cb_src.setFixedHeight(32)
        self.cb_src.addItem("麦克风（上课）", "mic")
        self.cb_src.addItem("系统声音（网课/视频）", "system")
        _as = self._cfg.get("audio_source", "mic")
        for _i in range(self.cb_src.count()):
            if self.cb_src.itemData(_i) == _as:
                self.cb_src.setCurrentIndex(_i)
        f_asr.addRow("音频来源", self.cb_src)

        self.cb_pace = QComboBox()
        self.cb_pace.setFixedHeight(32)
        for _plbl, _pval in [
            ("均衡（推荐 · 兼顾速度与完整度）", "balanced"),
            ("极速跟手（语速快 / 数学课推荐）", "fast"),
            ("长句准确（语速慢 / 更重上下文）", "accurate"),
        ]:
            self.cb_pace.addItem(_plbl, _pval)
        _cp = self._cfg.get("vad_pace") or ("fast" if self._cfg.get("language") == "zh" else "balanced")
        for _i in range(self.cb_pace.count()):
            if self.cb_pace.itemData(_i) == _cp:
                self.cb_pace.setCurrentIndex(_i)
                break
        f_asr.addRow("断句节奏", self.cb_pace)

        self.cb_mic = QComboBox()
        self.cb_mic.setFixedHeight(32)
        for idx, name in _input_devices():
            self.cb_mic.addItem(str(name), idx)
        dev = self._cfg.get("device")
        for i in range(self.cb_mic.count()):
            if self.cb_mic.itemData(i) == dev:
                self.cb_mic.setCurrentIndex(i)
                break
        f_asr.addRow("麦克风", self.cb_mic)
        c_asr_l.addLayout(f_asr)
        v0.addWidget(c_asr)

        tip1 = QLabel("中文课推荐选「中文 + SenseVoice」（纯离线可用，填 DeepSeek Key 可额外纠数学/专业同音词）；换引擎/语言/麦克风后重启生效。")
        tip1.setObjectName("hint")
        tip1.setWordWrap(True)
        v0.addWidget(tip1)
        v0.addStretch(1)

        def _sync_lang_engine():
            lang = self.cb_lang.currentData()
            eng = self.cb_engine.currentData()
            if lang == "zh" and eng == "parakeet":
                for _i in range(self.cb_engine.count()):
                    if self.cb_engine.itemData(_i) == "sensevoice":
                        self.cb_engine.blockSignals(True)
                        self.cb_engine.setCurrentIndex(_i)
                        self.cb_engine.blockSignals(False)
                        break
            elif lang == "en" and eng == "sensevoice":
                for _i in range(self.cb_engine.count()):
                    if self.cb_engine.itemData(_i) == "parakeet":
                        self.cb_engine.blockSignals(True)
                        self.cb_engine.setCurrentIndex(_i)
                        self.cb_engine.blockSignals(False)
                        break
            _sync_enabled()

        def _sync_enabled():
            self.cb_mic.setEnabled(self.cb_src.currentData() != "system")
            use_fast = (
                (self.cb_engine.currentData() == "parakeet" and self.cb_lang.currentData() in ("en", None))
                or (self.cb_engine.currentData() == "sensevoice" and self.cb_lang.currentData() in ("zh", None))
            )
            self.cb_model.setEnabled(not use_fast)
            is_ds = self.TR_VALUES[self.cb_tr.currentIndex()] == "deepseek"
            self.ed_key.setPlaceholderText(
                "sk-...（只存在本机 config.json）"
                if is_ds else "当前方式无需 Key（填入将自动切为 DeepSeek）"
            )

        self.cb_tr.currentIndexChanged.connect(lambda _i: _sync_enabled())
        self.cb_src.currentIndexChanged.connect(lambda _i: _sync_enabled())
        self.cb_engine.currentIndexChanged.connect(lambda _i: _sync_enabled())
        self.cb_lang.currentIndexChanged.connect(lambda _i: _sync_lang_engine())
        _sync_enabled()
        self.stack.addWidget(p0)

        # ---------- Page 1: 字幕外观 ----------
        p1 = QWidget()
        v1 = QVBoxLayout(p1)
        v1.setContentsMargins(20, 18, 20, 14)
        v1.setSpacing(12)
        t1 = QLabel("字幕外观")
        t1.setObjectName("page_title")
        v1.addWidget(t1)

        c_app, c_app_l = _make_card("主题与排版")
        f2 = QFormLayout()
        f2.setContentsMargins(0, 0, 0, 0)
        f2.setSpacing(10)
        f2.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.cb_theme = QComboBox()
        self.cb_theme.setFixedHeight(32)
        self.cb_theme.addItems(["深色", "浅色"])
        if self._cfg.get("theme") == "light":
            self.cb_theme.setCurrentIndex(1)
        f2.addRow("界面主题", self.cb_theme)

        self.cb_font = QComboBox()
        self.cb_font.setFixedHeight(32)
        self.cb_font.addItems(["小", "标准", "大", "特大"])
        _fs = float(self._cfg.get("font_scale", 1.0))
        self.cb_font.setCurrentIndex(min(3, max(0, round((_fs - 0.85) / 0.15))))
        f2.addRow("字幕字号", self.cb_font)

        self.cb_lines = QComboBox()
        self.cb_lines.setFixedHeight(32)
        _line_opts = [
            (1, "1 条"),
            (2, "2 条"),
            (3, "3 条"),
            (4, "4 条"),
            (5, "5 条"),
            (10, "10 条"),
            (20, "20 条"),
            (50, "50 条"),
            (0, "全部（最多 500 条，可滚轮回看）"),
        ]
        for _val, _lbl in _line_opts:
            self.cb_lines.addItem(_lbl, _val)
        _cur_lines = int(self._cfg.get("max_lines", 0))
        _idx_lines = self.cb_lines.findData(_cur_lines)
        if _idx_lines < 0:
            if _cur_lines <= 0 or _cur_lines > 50:
                _idx_lines = self.cb_lines.findData(0)
            else:
                _pos = [(i, v) for i, (v, _) in enumerate(_line_opts) if v > 0]
                _idx_lines = min(_pos, key=lambda iv: abs(iv[1] - _cur_lines))[0]
        self.cb_lines.setCurrentIndex(max(0, _idx_lines))
        f2.addRow("显示条数", self.cb_lines)

        self.cb_opacity = QComboBox()
        self.cb_opacity.setFixedHeight(32)
        self.cb_opacity.addItems(["70%", "80%", "90%", "100%"])
        self.cb_opacity.setCurrentIndex(
            min(3, max(0, {70: 0, 80: 1, 90: 2, 100: 3}.get(
                int(self._cfg.get("opacity", 100)), 3)))
        )
        f2.addRow("背景不透明度", self.cb_opacity)
        c_app_l.addLayout(f2)
        v1.addWidget(c_app)

        c_win, c_win_l = _make_card("窗口行为")
        w_row = QHBoxLayout()
        w_row.setContentsMargins(0, 0, 0, 0)
        w_row.setSpacing(12)
        self.cb_lock = QCheckBox("锁定窗口大小（防止误拖边缘）")
        self.cb_lock.setChecked(bool(self._cfg.get("lock_size")))
        btn_remember = QPushButton("把当前大小设为默认")
        btn_remember.setObjectName("btn_ghost")
        btn_remember.setFixedHeight(32)
        btn_remember.setCursor(Qt.PointingHandCursor)
        btn_remember.clicked.connect(self._remember_size)
        w_row.addWidget(self.cb_lock, 1)
        w_row.addWidget(btn_remember)
        c_win_l.addLayout(w_row)
        self.cb_draft_zh = QCheckBox("草稿实时中文翻译（本地模型，关闭后草稿仅显示英文）")
        self.cb_draft_zh.setChecked(bool(self._cfg.get("draft_zh", True)))
        c_win_l.addWidget(self.cb_draft_zh)
        v1.addWidget(c_win)
        v1.addStretch(1)
        self.stack.addWidget(p1)

        # ---------- Page 2: 课程术语表 ----------
        p2 = QWidget()
        v2 = QVBoxLayout(p2)
        v2.setContentsMargins(20, 18, 20, 14)
        v2.setSpacing(12)
        t2 = QLabel("课程术语表")
        t2.setObjectName("page_title")
        v2.addWidget(t2)

        c_gl, c_gl_l = _make_card("按课程管理词表")
        self.cb_auto_gloss = QCheckBox("自动认课与动态术语（推荐：免手动切换、防串课）")
        self.cb_auto_gloss.setChecked(bool(self._cfg.get("auto_glossary", True)))
        c_gl_l.addWidget(self.cb_auto_gloss)
        self._courses = [dict(c) for c in (self._cfg.get("courses") or [])]
        if not self._courses:
            self._courses = [{"name": "默认课程",
                              "glossary": self._cfg.get("glossary", "")}]
        _act = self._cfg.get("active_course") or self._courses[0]["name"]

        crow = QHBoxLayout()
        crow.setSpacing(6)
        crow.addWidget(QLabel("课程"))
        self.cb_course = QComboBox()
        self.cb_course.setFixedHeight(32)
        for c in self._courses:
            self.cb_course.addItem(c["name"])
        idx = [c["name"] for c in self._courses].index(_act) if _act in [
            c["name"] for c in self._courses] else 0
        self.cb_course.setCurrentIndex(idx)
        crow.addWidget(self.cb_course, 1)
        b_new = QPushButton("新建")
        b_new.setObjectName("btn_ghost")
        b_new.setFixedHeight(32)
        b_new.setMinimumWidth(58)
        b_new.setCursor(Qt.PointingHandCursor)
        b_del = QPushButton("删除")
        b_del.setObjectName("btn_danger")
        b_del.setFixedHeight(32)
        b_del.setMinimumWidth(58)
        b_del.setCursor(Qt.PointingHandCursor)
        crow.addWidget(b_new)
        crow.addWidget(b_del)
        crow.addSpacing(6)

        self.lab_gloss_cnt = QLabel("0 条")
        self.lab_gloss_cnt.setObjectName("count_badge")
        crow.addWidget(self.lab_gloss_cnt)

        self.gloss_mode_group = QButtonGroup(self)
        self.gloss_mode_group.setExclusive(True)
        self.btn_mode_list = QPushButton("列表")
        self.btn_mode_raw = QPushButton("纯文本")
        for m_id, mb in enumerate((self.btn_mode_list, self.btn_mode_raw)):
            mb.setObjectName("pill_seg")
            mb.setCheckable(True)
            mb.setFixedHeight(28)
            mb.setCursor(Qt.PointingHandCursor)
            self.gloss_mode_group.addButton(mb, m_id)
            crow.addWidget(mb)
        self.btn_mode_list.setChecked(True)
        c_gl_l.addLayout(crow)

        self.add_bar = QWidget()
        add_row = QHBoxLayout(self.add_bar)
        add_row.setContentsMargins(0, 0, 0, 0)
        add_row.setSpacing(6)
        self.ed_add_en = QLineEdit()
        self.ed_add_en.setFixedHeight(30)
        self.ed_add_en.setPlaceholderText("原文或易错词，如 turbine")
        self.ed_add_zh = QLineEdit()
        self.ed_add_zh.setFixedHeight(30)
        self.ed_add_zh.setPlaceholderText("译名或正确写法，如 风机")
        b_add = QPushButton("+ 添加")
        b_add.setObjectName("btn_primary")
        b_add.setFixedHeight(30)
        b_add.setMinimumWidth(68)
        b_add.setCursor(Qt.PointingHandCursor)
        add_row.addWidget(self.ed_add_en, 1)
        add_row.addWidget(self.ed_add_zh, 1)
        add_row.addWidget(b_add)
        c_gl_l.addWidget(self.add_bar)

        self._syncing_gloss = False
        self.gloss_stack = QStackedWidget()

        self.tbl_gloss = QTableWidget(0, 3)
        self.tbl_gloss.setObjectName("gloss_tbl")
        self.tbl_gloss.setHorizontalHeaderLabels(["原文 / 易错词", "目标写法 / 译名", ""])
        self.tbl_gloss.verticalHeader().setVisible(False)
        self.tbl_gloss.setShowGrid(False)
        self.tbl_gloss.setAlternatingRowColors(True)
        self.tbl_gloss.setSelectionBehavior(QTableWidget.SelectRows)
        hdr = self.tbl_gloss.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.Fixed)
        self.tbl_gloss.setColumnWidth(2, 34)
        self.tbl_gloss.cellChanged.connect(self._on_gloss_cell_changed)
        self.gloss_stack.addWidget(self.tbl_gloss)

        self.ed_gloss = QPlainTextEdit(self._courses[idx]["glossary"])
        self.ed_gloss.setPlaceholderText(
            "课程：示例课程（如新能源工程）\n"
            "week six / 第六周\n"
            "lab two / 实验二\n"
            "turbine 风机  blade 叶片  nacelle 机舱"
        )
        self.gloss_stack.addWidget(self.ed_gloss)
        c_gl_l.addWidget(self.gloss_stack, 1)
        v2.addWidget(c_gl, 1)

        def _switch_gloss_mode(m_id: int):
            self.gloss_stack.setCurrentIndex(m_id)
            self.add_bar.setVisible(m_id == 0)
            if m_id == 0:
                self._load_gloss_table()
            else:
                lines = [ln for ln in self.ed_gloss.toPlainText().splitlines() if ln.strip()]
                self.lab_gloss_cnt.setText(f"{len(lines)} 条")

        self.gloss_mode_group.idClicked.connect(_switch_gloss_mode)
        b_add.clicked.connect(self._add_gloss_term)
        self.ed_add_zh.returnPressed.connect(self._add_gloss_term)
        self._load_gloss_table()

        tip3 = QLabel("支持表格直接编辑、双击单元格修改，或切到「纯文本」批量粘贴。")
        tip3.setObjectName("hint")
        tip3.setWordWrap(True)
        v2.addWidget(tip3)

        self.cb_course.currentIndexChanged.connect(self._switch_course)
        b_new.clicked.connect(self._new_course)
        b_del.clicked.connect(self._del_course)
        self.stack.addWidget(p2)

        rlay.addWidget(self.stack, 1)

        # ---------- 底部操作栏 ----------
        footer = QFrame()
        footer.setObjectName("footer")
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(20, 12, 20, 12)
        fl.setSpacing(8)
        b_upd = QPushButton("检查更新")
        b_upd.setObjectName("btn_ghost")
        b_upd.setFixedHeight(32)
        b_upd.setMinimumWidth(84)
        b_upd.setCursor(Qt.PointingHandCursor)
        b_upd.clicked.connect(lambda: UpdateDialog(self).exec())
        fl.addWidget(b_upd)
        fl.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.setObjectName("btn_ghost")
        b_cancel.setFixedHeight(32)
        b_cancel.setMinimumWidth(72)
        b_cancel.setCursor(Qt.PointingHandCursor)
        b_save = QPushButton("保存设置")
        b_save.setObjectName("btn_primary")
        b_save.setFixedHeight(32)
        b_save.setMinimumWidth(92)
        b_save.setCursor(Qt.PointingHandCursor)
        b_cancel.clicked.connect(self.reject)
        b_save.clicked.connect(self.accept)
        fl.addWidget(b_cancel)
        fl.addWidget(b_save)
        rlay.addWidget(footer)

        root.addWidget(right, 1)

        self.setWindowIcon(QIcon(os.path.join(ROOT, "app.png")))
        self.cb_theme.currentIndexChanged.connect(self._apply_theme)
        self._apply_theme()

    def _apply_theme(self):
        self.setStyleSheet(self._light_qss if self.cb_theme.currentIndex() == 1 else self._dark_qss)

    def values(self) -> dict:
        cfg = dict(self._cfg)
        cfg["translator"] = self.TR_VALUES[self.cb_tr.currentIndex()]
        cfg["api_key"] = self.ed_key.text().strip()
        cfg["model"] = self.cb_model.currentData() or "large-v3-turbo"
        cfg["language"] = self.cb_lang.currentData()
        cfg["asr_engine"] = self.cb_engine.currentData() or "parakeet"
        cfg["device"] = self.cb_mic.currentData()
        cfg["audio_source"] = self.cb_src.currentData() or "mic"
        cfg["vad_pace"] = self.cb_pace.currentData() or "balanced"
        cfg["theme"] = "light" if self.cb_theme.currentIndex() == 1 else "dark"
        cfg["glossary"] = self.ed_gloss.toPlainText().strip()
        name = self.cb_course.currentText() or "默认课程"
        for c in self._courses:
            if c["name"] == name:
                c["glossary"] = self.ed_gloss.toPlainText().strip()
        if not self._courses:
            self._courses = [{"name": name, "glossary": cfg["glossary"]}]
        cfg["courses"] = self._courses
        cfg["active_course"] = name
        cfg["glossary"] = next(
            (c["glossary"] for c in self._courses if c["name"] == name), cfg["glossary"])
        cfg["lock_size"] = self.cb_lock.isChecked()
        cfg["draft_zh"] = self.cb_draft_zh.isChecked()
        cfg["auto_glossary"] = self.cb_auto_gloss.isChecked()
        cfg["font_scale"] = [0.85, 1.0, 1.15, 1.35][self.cb_font.currentIndex()]
        cfg["max_lines"] = int(self.cb_lines.currentData())
        cfg["opacity"] = [70, 80, 90, 100][self.cb_opacity.currentIndex()]
        return cfg

    def _remember_size(self):
        w = self.parent()
        if w is None:
            return
        try:
            w._save_geometry(force=True)
            self.cb_lock.setChecked(True)
        except Exception:
            pass

    def _parse_gloss_lines(self, text: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for raw in (text or "").splitlines():
            s = raw.strip()
            if not s:
                continue
            lhs, rhs = s, ""
            for sep in (" — ", "—", " / ", "／", "：", ": ", " - "):
                if sep in s:
                    a, b = s.split(sep, 1)
                    lhs, rhs = a.strip(), b.strip()
                    break
            out.append((lhs, rhs))
        return out

    def _load_gloss_table(self):
        rows = self._parse_gloss_lines(self.ed_gloss.toPlainText())
        self._syncing_gloss = True
        try:
            self.tbl_gloss.setRowCount(0)
            for r_idx, (lhs, rhs) in enumerate(rows):
                self.tbl_gloss.insertRow(r_idx)
                self.tbl_gloss.setRowHeight(r_idx, 32)
                self.tbl_gloss.setItem(r_idx, 0, QTableWidgetItem(lhs))
                self.tbl_gloss.setItem(r_idx, 1, QTableWidgetItem(rhs))
                bd = QPushButton("×")
                bd.setObjectName("row_del")
                bd.setFixedSize(26, 24)
                bd.setCursor(Qt.PointingHandCursor)
                bd.clicked.connect(lambda _chk=False, btn=bd: self._del_gloss_by_btn(btn))
                self.tbl_gloss.setCellWidget(r_idx, 2, bd)
            self.lab_gloss_cnt.setText(f"{len(rows)} 条")
        finally:
            self._syncing_gloss = False

    def _del_gloss_by_btn(self, btn: QPushButton):
        for r in range(self.tbl_gloss.rowCount()):
            if self.tbl_gloss.cellWidget(r, 2) is btn:
                self._del_gloss_row(r)
                return

    def _del_gloss_row(self, row: int):
        if 0 <= row < self.tbl_gloss.rowCount():
            self.tbl_gloss.removeRow(row)
            self._sync_gloss_from_table()

    def _on_gloss_cell_changed(self, _r: int, _c: int):
        if not getattr(self, "_syncing_gloss", False):
            self._sync_gloss_from_table()

    def _sync_gloss_from_table(self):
        lines = []
        for r in range(self.tbl_gloss.rowCount()):
            it0 = self.tbl_gloss.item(r, 0)
            it1 = self.tbl_gloss.item(r, 1)
            a = (it0.text() if it0 else "").strip()
            b = (it1.text() if it1 else "").strip()
            if not a and not b:
                continue
            lines.append(f"{a} — {b}" if (a and b) else (a or b))
        self.ed_gloss.setPlainText("\n".join(lines))
        self.lab_gloss_cnt.setText(f"{len(lines)} 条")

    def _add_gloss_term(self):
        a = self.ed_add_en.text().strip()
        b = self.ed_add_zh.text().strip()
        if not a and not b:
            return
        line = f"{a} — {b}" if (a and b) else (a or b)
        cur = self.ed_gloss.toPlainText().strip()
        self.ed_gloss.setPlainText((cur + "\n" + line).strip())
        self.ed_add_en.clear()
        self.ed_add_zh.clear()
        self.ed_add_en.setFocus()
        self._load_gloss_table()
        self.tbl_gloss.scrollToBottom()

    def _switch_course(self, idx: int):
        prev = getattr(self, "_cur_idx", None)
        if prev is not None and 0 <= prev < len(self._courses) and prev != idx:
            self._courses[prev]["glossary"] = self.ed_gloss.toPlainText()
        if 0 <= idx < len(self._courses):
            self._cur_idx = idx
            self.ed_gloss.setPlainText(self._courses[idx]["glossary"])
            self._load_gloss_table()

    def _new_course(self):
        name, ok = QInputDialog.getText(self, "新建课程", "课程名称（例如：机械设计）")
        name = (name or "").strip()
        if not ok or not name:
            return
        if any(c["name"] == name for c in self._courses):
            return
        prev = getattr(self, "_cur_idx", 0)
        self._courses[prev]["glossary"] = self.ed_gloss.toPlainText()
        self._courses.append({"name": name, "glossary": ""})
        self.cb_course.blockSignals(True)
        self.cb_course.addItem(name)
        self.cb_course.setCurrentIndex(len(self._courses) - 1)
        self.cb_course.blockSignals(False)
        self._cur_idx = len(self._courses) - 1
        self.ed_gloss.setPlainText("")
        self._load_gloss_table()

    def _del_course(self):
        if len(self._courses) <= 1:
            QMessageBox.information(self, "提示", "至少留一个课程")
            return
        idx = self.cb_course.currentIndex()
        name = self._courses[idx]["name"]
        if QMessageBox.question(self, "删除课程", f"删掉「{name}」和它的词表？") != QMessageBox.Yes:
            return
        self._courses.pop(idx)
        self.cb_course.blockSignals(True)
        self.cb_course.removeItem(idx)
        self.cb_course.setCurrentIndex(min(idx, len(self._courses) - 1))
        self.cb_course.blockSignals(False)
        self._cur_idx = self.cb_course.currentIndex()
        self.ed_gloss.setPlainText(self._courses[self._cur_idx]["glossary"])
        self._load_gloss_table()


_HALLUCINATIONS = {
    "thank you.",
    "thanks.",
    "thank you",
    "you",
    ".",
    "bye.",
    "please subscribe.",
    "thank you for watching.",
}


def _dedupe(text: str) -> str:
    """Whisper 偶尔会把同一句吐两遍，这里把连续重复的句子压掉。"""
    parts = [p.strip() for p in re.split(r"(?<=[.!?。！？])\s+", text) if p.strip()]
    out: list[str] = []
    for p in parts:
        if out and p == out[-1]:
            continue
        out.append(p)
    res = " ".join(out)
    half = len(res) // 2
    if half > 8 and res[:half].strip() == res[half:].strip():
        res = res[:half].strip()
    return res


def _modal(dlg) -> int:
    """让对话框和字幕窗同一层级并强制置前，否则会被"总在最前"的字幕窗盖住。"""
    dlg.setWindowFlag(Qt.WindowStaysOnTopHint, True)
    dlg.setWindowFlag(Qt.WindowDoesNotAcceptFocus, False)
    dlg.raise_()
    dlg.activateWindow()
    return dlg.exec()


def _ask(parent, title: str, text: str, yes: str, no: str) -> bool:
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    b_yes = box.addButton(yes, QMessageBox.AcceptRole)
    box.addButton(no, QMessageBox.RejectRole)
    _modal(box)
    return box.clickedButton() is b_yes


def _clean_title(text: str) -> str:
    """从总结里取一个能当文件夹名的标题。"""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = line.lstrip("#").strip()
        line = re.sub(r"^(标题|title)\s*[:：]\s*", "", line, flags=re.I).strip()
        line = re.sub(r"^[\d一二三四五六七八九十]+\s*[.、)．]\s*", "", line)
        line = line.strip("*").strip()
        if not line or "这节课讲了什么" in line or "关键概念" in line:
            continue
        line = re.sub(r"[\\/:*?\"<>|\r\n]", " ", line)
        line = re.sub(r"\s+", " ", line).strip()
        return line[:22].strip(" .-_、，,：:")
    return ""


def _safe_filename(name: str, max_len: int = 36) -> str:
    """清洗 Windows 文件/文件夹非法字符。"""
    s = re.sub(r'[\\/:*?"<>|\r\n]+', " ", (name or "").strip())
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len].strip(" .-_、，,：:")


def _rename_session(folder: str, title: str) -> str | None:
    title = _safe_filename(title)
    if not title:
        return None
    base = os.path.dirname(folder)
    dest = os.path.join(base, title)
    if os.path.abspath(dest) == os.path.abspath(folder):
        return None
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(base, f"{title} ({n})")
        n += 1
    try:
        os.rename(folder, dest)
        return dest
    except Exception as exc:
        _log(f"文件夹改名失败 {os.path.basename(folder)} → {title}: {exc.__class__.__name__}: {exc}")
        return None


def _rename_session_retry(
    folder: str,
    title: str,
    attempts: int = 8,
    delay: float = 1.5,
    on_moved=None,
) -> str | None:
    moved = _rename_session(folder, title)
    if moved or not os.path.isdir(folder):
        return moved

    def _retry():
        for _ in range(attempts):
            time.sleep(delay)
            if not os.path.isdir(folder):
                return
            m = _rename_session(folder, title)
            if m:
                if on_moved:
                    try:
                        on_moved(m)
                    except Exception:
                        pass
                return

    threading.Thread(target=_retry, daemon=True).start()
    return None


class InlinePlayer(QWidget):
    """嵌在窗口里的回放条：播放/暂停、进度条、±10 秒。"""

    def __init__(self, parent, folder: str):
        super().__init__(parent)
        self._folder = folder
        self._data = None
        self._pos = 0
        self._playing = False
        self._stream = None
        self._speeds = [1.0, 1.25, 1.5, 2.0]
        self._speed_idx = 0
        self._speed = 1.0

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.btn = QPushButton("▶")
        self.btn.setFixedWidth(44)
        self.btn.setStyleSheet(
            "QPushButton { background:#2563EB; color:#FFFFFF; border:none; "
            "border-radius:8px; padding:5px 0; font-weight:600; }"
            "QPushButton:hover { background:#1D4ED8; }"
            "QPushButton:disabled { background:#93C5FD; }"
        )
        self.back = QPushButton("−10s")
        self.fwd = QPushButton("+10s")
        self.btn_speed = QPushButton("1.0×")
        self.btn_speed.setMinimumWidth(56)
        self.btn_speed.setStyleSheet("QPushButton { padding: 5px 10px; }")
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setStyleSheet(SLIDER_QSS)
        self.lab = QLabel("加载录音中…")
        self.lab.setStyleSheet("color:#6B7280;font-size:12px;")
        self.lab.setMinimumWidth(96)
        for w in (self.btn, self.back, self.fwd, self.btn_speed, self.slider):
            w.setEnabled(False)

        lay.addWidget(self.btn)
        lay.addWidget(self.back)
        lay.addWidget(self.fwd)
        lay.addWidget(self.btn_speed)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.lab)

        self.btn.clicked.connect(self.toggle)
        self.back.clicked.connect(lambda: self.seek(self._pos / SR - 10))
        self.fwd.clicked.connect(lambda: self.seek(self._pos / SR + 10))
        self.btn_speed.clicked.connect(self._cycle_speed)
        self.slider.sliderMoved.connect(lambda v: self.seek(v / 1000.0))

        QTimer(self, timeout=self._tick).start(250)
        threading.Thread(target=self._load, daemon=True).start()

    def _path(self):
        for name in ("audio.opus", "audio.wav"):
            p = os.path.join(self._folder, name)
            if os.path.exists(p):
                return p
        return None

    def _load(self):
        path = self._path()
        if not path:
            self.lab.setText("无录音")
            return
        try:
            import av
            import numpy as np

            c = av.open(path)
            st = c.streams.audio[0]
            res = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=SR)
            parts = []
            for f in c.decode(st):
                for g in res.resample(f):
                    parts.append(g.to_ndarray().reshape(-1))
            c.close()
            self._data = np.concatenate(parts).astype(np.int16) if parts else np.zeros(1, np.int16)
            dur = len(self._data) / SR
            self.slider.setRange(0, max(1, int(dur * 1000)))
            self.lab.setText("00:00 / " + _fmt_time(dur))
            for w in (self.btn, self.back, self.fwd, self.btn_speed, self.slider):
                w.setEnabled(True)
        except Exception as exc:
            _log(f"内嵌回放加载失败 {exc.__class__.__name__}: {exc}")
            self.lab.setText("加载失败")

    def stop(self):
        self._playing = False
        try:
            self.btn.setText("▶")
        except Exception:
            pass
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass
        self._stream = None

    def __del__(self):
        self.stop()

    def closeEvent(self, e):
        self.stop()
        super().closeEvent(e)

    def toggle(self):
        if self._data is None:
            return
        if self._playing:
            self.stop()
            return
        self._playing = True
        self.btn.setText("⏸")
        try:
            import sounddevice as sd

            self._stream = sd.OutputStream(samplerate=SR, channels=1, dtype="int16",
                                           callback=self._cb, blocksize=int(SR * 0.1))
            self._stream.start()
        except Exception as exc:
            _log(f"内嵌回放启动失败 {exc.__class__.__name__}")
            self._playing = False
            self.btn.setText("▶")

    def _cycle_speed(self):
        self._speed_idx = (self._speed_idx + 1) % len(self._speeds)
        self._speed = self._speeds[self._speed_idx]
        self.btn_speed.setText(f"{self._speed:g}×" if self._speed != 1.0 else "1.0×")

    def _cb(self, outdata, frames, t, status):
        if not self._playing or self._data is None:
            outdata.fill(0)
            return
        if self._speed == 1.0:
            end = min(len(self._data), self._pos + frames)
            chunk = self._data[self._pos:end]
            outdata[:len(chunk), 0] = chunk
            if len(chunk) < frames:
                outdata[len(chunk):, 0] = 0
                self._playing = False
            self._pos = end
            return
        idx = self._pos + (np.arange(frames, dtype=np.float32) * self._speed).astype(np.int64)
        valid = idx[idx < len(self._data)]
        n = len(valid)
        if n > 0:
            outdata[:n, 0] = self._data[valid]
            self._pos = int(valid[-1]) + 1
        if n < frames:
            outdata[n:, 0] = 0
            self._playing = False

    def seek(self, sec):
        if self._data is None:
            return
        self._pos = max(0, min(len(self._data) - 1, int(sec * SR)))

    def _tick(self):
        if self._data is None:
            return
        cur = self._pos / SR
        total = len(self._data) / SR
        self.slider.setValue(int(cur * 1000))
        self.lab.setText(_fmt_time(cur) + " / " + _fmt_time(total))


class HistoryDialog(QDialog):
    """历史记录：列出所有课堂录音，可看纪要、听回放。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("历史记录")
        self.setStyleSheet("QDialog { background: #F5F7FA; }")
        self.resize(640, 500)
        self._rows = []
        self._all_dirs: list[str] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.lab_head = QLabel("课堂记录")
        self.lab_head.setStyleSheet("font-size:16px;font-weight:700;color:#111827;")
        self.lab_count = QLabel("0 条")
        self.lab_count.setStyleSheet(
            "background:#E5E7EB;color:#4B5563;border-radius:10px;"
            "padding:2px 8px;font-size:11px;font-weight:600;"
        )
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索课程标题…")
        self.ed_search.setClearButtonEnabled(True)
        self.ed_search.setFixedHeight(30)
        self.ed_search.setFixedWidth(210)
        self.ed_search.setStyleSheet(
            "QLineEdit { background:#FFFFFF; border:1px solid #D1D5DB; border-radius:8px; "
            "padding:0 10px; font-size:12px; }"
            "QLineEdit:focus { border-color:#2563EB; }"
        )
        top.addWidget(self.lab_head)
        top.addWidget(self.lab_count)
        top.addStretch(1)
        top.addWidget(self.ed_search)
        lay.addLayout(top)

        self.lst = QListWidget()
        self.lst.setStyleSheet("""
            QListWidget { border:1px solid #E6EAF0; border-radius:12px;
                          background:#FFFFFF; padding:6px; }
            QListWidget::item { border-radius:8px; margin:2px 2px; }
            QListWidget::item:selected { background:#EFF6FF; }
            QListWidget::item:hover { background:#F9FAFB; }
        """)
        lay.addWidget(self.lst, 1)

        self.lab_empty = QLabel("还没有记录。点「开始」录一节课，这里就会出现。")
        self.lab_empty.setAlignment(Qt.AlignCenter)
        self.lab_empty.setStyleSheet("color:#9CA3AF;font-size:13px;")
        lay.addWidget(self.lab_empty)

        row = QHBoxLayout()
        self.btn_sum = QPushButton("查看纪要")
        self.btn_regen = QPushButton("重新生成纪要")
        self.btn_play = QPushButton("录音回放")
        self.btn_dir = QPushButton("打开文件夹")
        self.btn_del = QPushButton("删除")
        self.btn_close = QPushButton("关闭")
        for b in (self.btn_sum, self.btn_regen, self.btn_play, self.btn_dir, self.btn_del, self.btn_close):
            b.setMinimumHeight(32)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet("""
                QPushButton { background:#FFFFFF; border:1px solid #D1D5DB;
                              border-radius:8px; padding:6px 14px; font-size:13px; }
                QPushButton:hover { background:#F3F4F6; }
                QPushButton:pressed { background:#E5E7EB; }
                QPushButton:disabled { color:#9CA3AF; border-color:#E5E7EB; background:#F9FAFB; }
            """)
            row.addWidget(b)
        self.btn_sum.setStyleSheet("""
            QPushButton { background:#2563EB; color:#FFFFFF; border:none;
                          border-radius:8px; padding:6px 16px; font-size:13px; font-weight:600; }
            QPushButton:hover { background:#1D4ED8; }
            QPushButton:disabled { background:#93C5FD; color:#FFFFFF; }
        """)
        self.btn_del.setStyleSheet("""
            QPushButton { color:#DC2626; background:#FFFFFF; border:1px solid #FECACA;
                          border-radius:8px; padding:6px 14px; font-size:13px; }
            QPushButton:hover { background:#FEF2F2; }
            QPushButton:disabled { color:#9CA3AF; border-color:#E5E7EB; background:#F9FAFB; }
        """)
        lay.addLayout(row)

        self.btn_close.clicked.connect(self.close)
        self.btn_dir.clicked.connect(self._open_dir)
        self.btn_del.clicked.connect(self._delete)
        self.btn_play.clicked.connect(self._play)
        self.btn_sum.clicked.connect(self._summary)
        self.btn_regen.clicked.connect(self._regen)
        self.lst.itemDoubleClicked.connect(lambda _i: self._summary())
        self.lst.currentRowChanged.connect(lambda _r: self._sync_buttons())
        self.ed_search.textChanged.connect(lambda _t: self._apply_filter())

        try:
            if BRIDGE is not None:
                BRIDGE.summary_done.connect(self._on_regen_done)
        except Exception:
            pass

        self._load()

    def _load(self):
        import glob

        base = os.path.join(ROOT, "recordings")
        dirs = [d for d in glob.glob(os.path.join(base, "*")) if os.path.isdir(d)]
        dirs.sort(key=lambda d: os.path.getmtime(d), reverse=True)
        self._all_dirs = dirs
        self._apply_filter()

    def _apply_filter(self):
        q = self.ed_search.text().strip().lower() if hasattr(self, "ed_search") else ""
        self.lst.clear()
        self._rows.clear()
        dirs = [d for d in self._all_dirs if not q or q in os.path.basename(d).lower()]
        self.lab_count.setText(f"{len(dirs)} 条" if not q else f"{len(dirs)}/{len(self._all_dirs)} 条")
        for d in dirs:
            name = os.path.basename(d)
            try:
                mt = datetime.datetime.fromtimestamp(os.path.getmtime(d))
                when = mt.strftime("%m-%d %H:%M")
            except Exception:
                when = ""
            dur = ""
            for f in ("audio.opus", "audio.wav"):
                fp = os.path.join(d, f)
                if os.path.exists(fp):
                    try:
                        sz = os.path.getsize(fp)
                        if f.endswith("wav"):
                            mins = (sz / (SR * 2)) / 60.0
                            dur = "<1 分钟" if mins < 1 else f"{int(round(mins))} 分钟"
                        else:
                            mins = (sz / 1048576) / 0.33
                            dur = "<1 分钟" if mins < 1 else f"约 {int(round(mins))} 分钟"
                    except Exception:
                        pass
                    break
            has_sum = os.path.exists(os.path.join(d, "summary.md"))
            item = QListWidgetItem()
            item.setSizeHint(QSize(0, 62))
            self.lst.addItem(item)
            w = QWidget()
            w.setStyleSheet("background:transparent; border-bottom:1px solid #F3F4F6;")
            vl = QVBoxLayout(w)
            vl.setContentsMargins(12, 8, 12, 8)
            vl.setSpacing(2)
            t = QLabel(name)
            t.setStyleSheet("font-size:14px;font-weight:600;color:#111827;border:none;")
            sub_txt = when + (f"　·　{dur}" if dur else "") + ("　·　● 已生成纪要" if has_sum else "　·　○ 没有纪要")
            sub = QLabel(sub_txt)
            sub.setStyleSheet("font-size:12px;border:none;color:" + ("#059669" if has_sum else "#9CA3AF") + ";")
            vl.addWidget(t)
            vl.addWidget(sub)
            self.lst.setItemWidget(item, w)
            self._rows.append(d)
        if not self._rows:
            self.lab_empty.setText("没有匹配的记录" if q else "还没有记录。点「开始」录一节课，这里就会出现。")
            self.lab_empty.show()
        else:
            self.lab_empty.hide()
            self.lst.setCurrentRow(0)
        self._sync_buttons()

    def _sync_buttons(self):
        has = self._cur() is not None
        for b in (self.btn_sum, self.btn_regen, self.btn_play, self.btn_dir, self.btn_del):
            b.setEnabled(has)

    def _delete(self):
        d = self._cur()
        if not d:
            return
        name = os.path.basename(d)
        if QMessageBox.question(
            self, "删除记录", f"彻底删除「{name}」及其录音和纪要？"
        ) != QMessageBox.Yes:
            return
        try:
            shutil.rmtree(d)
            self._refresh()
        except Exception as exc:
            QMessageBox.warning(self, "删除失败", f"无法删除：{exc.__class__.__name__}")

    def _cur(self):
        i = self.lst.currentRow()
        if i < 0 or i >= len(self._rows):
            return None
        return self._rows[i]

    def _open_dir(self):
        d = self._cur()
        if d:
            os.startfile(d)

    def _play(self):
        d = self._cur()
        if d:
            PlayerDialog(self, d).show()

    def _on_regen_done(self, msg: str):
        self.btn_regen.setEnabled(True)
        self.btn_regen.setText("重新生成纪要")
        if msg.startswith("REGEN|"):
            QMessageBox.information(self, "完成", "纪要已重新生成，可以点「查看纪要」。")
            self._refresh()
        elif msg.startswith("REGENERR|"):
            QMessageBox.warning(self, "失败",
                                "生成失败：" + msg.split("|", 1)[1] + "\n检查网络后再试。")

    def _refresh(self):
        self.lst.clear()
        self._rows.clear()
        self._load()

    def _regen(self):
        d = self._cur()
        if not d:
            return
        tx_path = os.path.join(d, "transcript.md")
        if not os.path.exists(tx_path):
            QMessageBox.information(self, "没有原文", "这次没有转录文本，无法生成。")
            return
        with open(tx_path, encoding="utf-8-sig") as f:
            tx = f.read()
        if len(tx.strip()) < 40:
            QMessageBox.information(
                self, "内容太少",
                "这次的转录几乎是空的（可能没识别到声音），\n"
                "先去检查麦克风或音频来源，重新录一次。")
            return
        key = _load_config().get("api_key", "").strip()
        if not key:
            QMessageBox.information(self, "缺少 API Key",
                                    "设置里填一个 DeepSeek key 才能生成纪要。")
            return
        self.btn_regen.setEnabled(False)
        self.btn_regen.setText("生成中…")

        def work():
            nonlocal d
            try:
                obj = llm_summary(tx, key, _load_config().get("target_lang", "zh"))
                md = summary_md(obj)
                with open(os.path.join(d, "summary.md"), "w", encoding="utf-8") as f:
                    f.write(md)
                title = (obj.get("title") or "").strip() or _clean_title(md)
                if re.match(r"^\d{4}_\d{4}(_\d+)?$", os.path.basename(d)) and title:
                    moved = _rename_session(d, title)
                    if moved:
                        d = moved
                _log(f"重新生成纪要完成 {os.path.basename(d)}")
                BRIDGE.summary_done.emit("REGEN|" + d)
            except Exception as exc:
                BRIDGE.summary_done.emit("REGENERR|" + exc.__class__.__name__)

        threading.Thread(target=work, daemon=True).start()

    def _summary(self):
        d = self._cur()
        if not d:
            return
        md_path = os.path.join(d, "summary.md")
        if not os.path.exists(md_path):
            QMessageBox.information(self, "没有纪要", "这次录音还没有生成纪要。")
            return
        with open(md_path, encoding="utf-8") as f:
            md = f.read()
        tx_path = os.path.join(d, "transcript.md")
        tx = ""
        if os.path.exists(tx_path):
            with open(tx_path, encoding="utf-8-sig") as f:
                tx = f.read()
            if len(tx) > 120000:
                tx = tx[:120000] + "\n\n……（原文过长，仅显示前 12 万字）"
        SummaryDialog(self, os.path.basename(d), md, d, tx,
                      key=_load_config().get("api_key", "").strip()).show()

    def closeEvent(self, e):
        try:
            if BRIDGE is not None:
                BRIDGE.summary_done.disconnect(self._on_regen_done)
        except Exception:
            pass
        super().closeEvent(e)


class PlayerDialog(QDialog):
    """录音回放：进度条可拖、可暂停、可跳 10 秒。"""

    def __init__(self, parent, folder: str):
        super().__init__(parent)
        self.setWindowTitle("录音回放")
        self.setStyleSheet("QDialog { background: #F5F7FA; } #pcard { background:#FFFFFF; border:1px solid #E6EAF0; border-radius:12px; }")
        self.resize(520, 180)
        self._folder = folder
        self._data = None
        self._pos = 0
        self._playing = False
        self._stream = None
        self._speeds = [1.0, 1.25, 1.5, 2.0]
        self._speed_idx = 0
        self._speed = 1.0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        card = QFrame()
        card.setObjectName("pcard")
        outer.addWidget(card)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        self.lab_title = QLabel(os.path.basename(folder.rstrip("\\/")) or "录音")
        self.lab_title.setStyleSheet("font-size:15px;font-weight:700;color:#111827;")
        lay.addWidget(self.lab_title)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.btn_play = QPushButton("▶ 播放")
        self.btn_play.setFixedWidth(88)
        self.btn_play.setStyleSheet(
            "QPushButton { background:#2563EB; color:#FFFFFF; border:none; "
            "border-radius:8px; padding:6px 12px; font-weight:600; }"
            "QPushButton:hover { background:#1D4ED8; }"
            "QPushButton:disabled { background:#93C5FD; }"
        )
        self.btn_back = QPushButton("−10s")
        self.btn_fwd = QPushButton("+10s")
        self.btn_speed = QPushButton("1.0×")
        self.btn_speed.setMinimumWidth(60)
        self.btn_speed.setStyleSheet("QPushButton { padding: 6px 10px; }")
        self.lab_time = QLabel("加载录音中…")
        self.lab_time.setStyleSheet("color:#6B7280;font-size:12px;")
        for w in (self.btn_play, self.btn_back, self.btn_fwd, self.btn_speed):
            w.setEnabled(False)
        row.addWidget(self.btn_play)
        row.addWidget(self.btn_back)
        row.addWidget(self.btn_fwd)
        row.addWidget(self.btn_speed)
        row.addStretch(1)
        row.addWidget(self.lab_time)
        lay.addLayout(row)

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setStyleSheet(SLIDER_QSS)
        self.slider.setEnabled(False)
        lay.addWidget(self.slider)

        self.btn_play.clicked.connect(self._toggle)
        self.btn_back.clicked.connect(lambda: self._seek(self._pos / SR - 10))
        self.btn_fwd.clicked.connect(lambda: self._seek(self._pos / SR + 10))
        self.btn_speed.clicked.connect(self._cycle_speed)
        self.slider.sliderMoved.connect(lambda v: self._seek(v / 1000.0))

        QTimer(self, timeout=self._tick).start(250)
        threading.Thread(target=self._load, daemon=True).start()

    def _audio_path(self):
        for name in ("audio.opus", "audio.wav"):
            p = os.path.join(self._folder, name)
            if os.path.exists(p):
                return p
        return None

    def _load(self):
        path = self._audio_path()
        if not path:
            self.lab_time.setText("这次没有录音文件")
            return
        try:
            import av
            import numpy as np

            c = av.open(path)
            st = c.streams.audio[0]
            res = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=SR)
            parts = []
            for f in c.decode(st):
                for g in res.resample(f):
                    parts.append(g.to_ndarray().reshape(-1))
            c.close()
            data = np.concatenate(parts).astype(np.int16) if parts else np.zeros(1, np.int16)
            self._data = data
            dur = len(data) / SR
            self.slider.setRange(0, max(1, int(dur * 1000)))
            self.lab_time.setText("00:00 / " + _fmt_time(dur))
            self.lab_title.setText(f"{os.path.basename(self._folder.rstrip(chr(92)+chr(47)))}　{dur/60:.1f} 分钟")
            for w in (self.btn_play, self.btn_back, self.btn_fwd, self.btn_speed, self.slider):
                w.setEnabled(True)
        except Exception as exc:
            _log(f"回放加载失败 {exc.__class__.__name__}: {exc}")
            self.lab_time.setText(f"加载失败：{exc.__class__.__name__}")

    def _toggle(self):
        if self._data is None:
            return
        if self._playing:
            self._playing = False
            self.btn_play.setText("▶ 播放")
            if self._stream is not None:
                try:
                    self._stream.stop()
                    self._stream.close()
                except Exception:
                    pass
                self._stream = None
            return
        self._playing = True
        self.btn_play.setText("⏸ 暂停")
        try:
            import sounddevice as sd

            self._stream = sd.OutputStream(samplerate=SR, channels=1, dtype="int16",
                                           callback=self._cb, blocksize=int(SR * 0.1))
            self._stream.start()
        except Exception as exc:
            _log(f"回放启动失败 {exc.__class__.__name__}")
            self._playing = False
            self.btn_play.setText("▶ 播放")

    def _cycle_speed(self):
        self._speed_idx = (self._speed_idx + 1) % len(self._speeds)
        self._speed = self._speeds[self._speed_idx]
        self.btn_speed.setText(f"{self._speed:g}×" if self._speed != 1.0 else "1.0×")

    def _cb(self, outdata, frames, t, status):
        if not self._playing or self._data is None:
            outdata.fill(0)
            return
        if self._speed == 1.0:
            end = min(len(self._data), self._pos + frames)
            chunk = self._data[self._pos:end]
            outdata[:len(chunk), 0] = chunk
            if len(chunk) < frames:
                outdata[len(chunk):, 0] = 0
                self._playing = False
            self._pos = end
            return
        idx = self._pos + (np.arange(frames, dtype=np.float32) * self._speed).astype(np.int64)
        valid = idx[idx < len(self._data)]
        n = len(valid)
        if n > 0:
            outdata[:n, 0] = self._data[valid]
            self._pos = int(valid[-1]) + 1
        if n < frames:
            outdata[n:, 0] = 0
            self._playing = False

    def _seek(self, sec):
        if self._data is None:
            return
        self._pos = max(0, min(len(self._data) - 1, int(sec * SR)))

    def _tick(self):
        if self._data is None:
            return
        cur = self._pos / SR
        self.slider.setValue(int(cur * 1000))
        total = len(self._data) / SR
        self.lab_time.setText(_fmt_time(cur) + " / " + _fmt_time(total))

    def closeEvent(self, e):
        self._playing = False
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass
        super().closeEvent(e)


class SummaryDialog(QDialog):
    def __init__(self, parent, title: str, body: str, folder: str,
                 transcript: str = "", key: str = ""):
        super().__init__(parent)
        self._key = key
        self._summary = body
        self._transcript = transcript
        self._folder = folder
        self._title = title
        self._playing = False
        self._busy = False
        self._answers: queue.Queue = queue.Queue()
        self.setStyleSheet("""
            QDialog { background: #F5F7FA; }
            QTabWidget::pane { border: 1px solid #E6EAF0; border-radius: 12px;
                               background: #FFFFFF; top: -1px; }
            QTextBrowser { background: #FFFFFF; padding: 12px 16px; }
        """)
        self.setWindowTitle("本次总结")
        self.setMinimumSize(640, 640)
        self.resize(680, 660)
        self.setWindowIcon(QIcon(os.path.join(ROOT, "app.png")))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)

        head = QLabel(title or "本次总结")
        head.setStyleSheet("font-size:16px;font-weight:700;color:#111827;")
        head.setWordWrap(True)
        lay.addWidget(head)

        tabs = QTabWidget()
        self._tabs = tabs
        self.vue = QTextBrowser()
        self.vue.setStyleSheet("font-size:14px;")
        self.vue.setHtml(self._summary_html(body))
        self.vue.setOpenLinks(False)
        self.vue.anchorClicked.connect(self._play)
        tabs.addTab(self.vue, "纪要")

        self.vtx = QTextBrowser()
        self.vtx.setStyleSheet("font-size:14px;")
        self.vtx.setHtml(self._transcript_html(transcript or "（没有记录）"))
        self.vtx.setOpenLinks(False)
        self.vtx.anchorClicked.connect(self._play)
        tabs.addTab(self.vtx, "原文")
        lay.addWidget(tabs, 1)

        # 问答：像千问一样放在最下面，问过之后才展开记录区
        self.player = InlinePlayer(self, folder)
        lay.addWidget(self.player)

        self.chat = QTextBrowser()
        self.chat.setVisible(False)
        self.chat.setFixedHeight(96)          # 固定小条，不跟布局抢空间
        self.chat.setStyleSheet(
            "background:#F9FAFB; border:1px solid #E5E7EB; "
            "border-radius:8px; padding:4px 8px; font-size:13px;"
        )
        lay.addWidget(self.chat)

        row2 = QHBoxLayout()
        self.qin = QLineEdit()
        self.qin.setPlaceholderText("就这次记录提问，例如：作业截止是哪天？")
        b_send = QPushButton("发送")
        b_send.setFixedWidth(68)
        b_send.setStyleSheet(
            "QPushButton { background:#2563EB; color:#FFFFFF; border:none; "
            "border-radius:8px; padding:6px 14px; font-weight:600; }"
            "QPushButton:hover { background:#1D4ED8; }"
        )
        row2.addWidget(self.qin, 1)
        row2.addWidget(b_send)
        lay.addLayout(row2)

        b_send.clicked.connect(self._ask)
        self.qin.returnPressed.connect(self._ask)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(300)

        row = QHBoxLayout()
        row.addStretch(1)
        b_copy = QPushButton("复制")
        b_terms = QPushButton("术语存进词表")
        b_export = QPushButton("导出")
        m_export = _style_menu(QMenu(b_export))
        self._export_menu = m_export
        m_export.addAction("导出纪要 · Markdown (.md)", lambda: self._export_md("summary"))
        m_export.addAction("导出纪要 · Word (.docx)", lambda: self._export_word("summary"))
        m_export.addAction("导出纪要 · PDF (.pdf)", lambda: self._export_pdf("summary"))
        m_export.addSeparator()
        m_export.addAction("导出原文 · Markdown (.md)", lambda: self._export_md("transcript"))
        m_export.addAction("导出原文 · Word (.docx)", lambda: self._export_word("transcript"))
        m_export.addAction("导出原文 · PDF (.pdf)", lambda: self._export_pdf("transcript"))
        m_export.addSeparator()
        m_export.addAction("导出完整合集（纪要 + 原文）.md", lambda: self._export_md("both"))
        b_export.setMenu(m_export)
        b_open = QPushButton("打开文件夹")
        b_close = QPushButton("关闭")
        for b in (b_copy, b_terms, b_export, b_open, b_close):
            row.addWidget(b)
        lay.addLayout(row)

        def _copy_md():
            is_tx = getattr(self, "_tabs", None) is not None and self._tabs.currentIndex() == 1
            txt = (self._transcript or "") if is_tx else (self._summary or "")
            QApplication.clipboard().setText(txt)
            b_copy.setText("已复制原文 ✓" if is_tx else "已复制纪要 ✓")
            QTimer.singleShot(1500, lambda: b_copy.setText("复制"))

        b_copy.clicked.connect(_copy_md)
        b_terms.clicked.connect(self._save_terms)
        b_open.clicked.connect(lambda: os.startfile(self._folder))
        b_close.clicked.connect(self.accept)

    # ---------- 术语入库 ----------
    def _save_terms(self):
        lines = []
        hit = False
        for line in (self._summary or "").splitlines():
            s = line.strip()
            if s.startswith("### "):
                hit = "术语" in s
                continue
            if hit and s.startswith("- "):
                clean = _strip_md(s[2:]).strip()
                if clean and len(clean) < 60:
                    lines.append(clean)
        if not lines:
            self.chat.setVisible(True)
            self.chat.append("<b>这次总结里没有术语</b><br>")
            return
        cfg = _load_config()
        act = cfg.get("active_course") or "默认课程"
        courses = cfg.get("courses") or []
        if courses:
            for c in courses:
                if c.get("name") == act:
                    old = (c.get("glossary") or "").strip()
                    break
            else:
                old = (cfg.get("glossary") or "").strip()
        else:
            old = (cfg.get("glossary") or "").strip()
        have = {ln.strip() for ln in old.splitlines()}
        added = [ln for ln in lines if ln not in have]
        if not added:
            self.chat.setVisible(True)
            self.chat.append("<b>这些术语词表里已经有了</b><br>")
            return
        merged = (old + "\n" + "\n".join(added)).strip()
        cfg["glossary"] = merged
        for c in courses:
            if c.get("name") == act:
                c["glossary"] = merged
        cfg["courses"] = courses
        _save_config(cfg)
        self.chat.setVisible(True)
        self.chat.append(f"<b>已加入词表</b>：{len(added)} 条，下次识别就按这个纠正<br>")

    # ---------- 导出 ----------
    def _export_content(self, kind: str) -> tuple[str, str, str] | None:
        base = _safe_filename(self._title or "纪要") or "纪要"
        if kind == "transcript":
            tx = (self._transcript or "").strip()
            if not tx:
                self.chat.setVisible(True)
                self.chat.append("<b>没有可导出的原文</b><br>")
                return None
            return f"{base}（原文）", f"{base}_原文", tx
        if kind == "both":
            parts = [f"# {base}\n\n{(self._summary or '').strip()}"]
            tx = (self._transcript or "").strip()
            if tx:
                parts.append(f"\n\n---\n\n# 完整原文\n\n{tx}")
            return base, f"{base}_完整记录", "\n".join(parts).strip() + "\n"
        return base, base, (self._summary or "").strip()

    def _export_md(self, kind: str = "summary"):
        got = self._export_content(kind)
        if not got:
            return
        heading, default_stem, text = got
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 Markdown", os.path.join(self._folder, f"{default_stem}.md"),
            "Markdown 文档 (*.md)")
        if not path:
            return
        content = text if kind == "both" else f"# {heading}\n\n{text}\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        self.chat.setVisible(True)
        self.chat.append(f"<b>已导出</b>：{html.escape(path)}<br>")

    def _export_word(self, kind: str = "summary"):
        from docx import Document

        got = self._export_content(kind)
        if not got:
            return
        heading, default_stem, text = got
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 Word", os.path.join(self._folder, f"{default_stem}.docx"),
            "Word 文档 (*.docx)")
        if not path:
            return
        doc = Document()
        doc.add_heading(heading, level=0)
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("### "):
                doc.add_heading(_strip_md(s[4:]), level=2)
            elif s.startswith("## "):
                doc.add_heading(_strip_md(s[3:]), level=1)
            elif s.startswith("# "):
                doc.add_heading(_strip_md(s[2:]), level=1)
            elif s.startswith("> "):
                doc.add_paragraph(_strip_md(s[2:]), style="Intense Quote")
            elif s.startswith("- "):
                doc.add_paragraph(_strip_md(s[2:]), style="List Bullet")
            else:
                doc.add_paragraph(_strip_md(s))
        doc.save(path)
        self.chat.setVisible(True)
        self.chat.append(f"<b>已导出</b>：{html.escape(path)}<br>")

    def _export_pdf(self, kind: str = "summary"):
        from PySide6.QtGui import QPageSize, QPdfWriter, QTextDocument

        got = self._export_content(kind)
        if not got:
            return
        heading, default_stem, text = got
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 PDF", os.path.join(self._folder, f"{default_stem}.pdf"),
            "PDF (*.pdf)")
        if not path:
            return
        writer = QPdfWriter(path)
        writer.setPageSize(QPageSize(QPageSize.A4))
        writer.setResolution(150)
        doc = QTextDocument()
        doc.setMarkdown(f"# {heading}\n\n{text}")
        doc.print_(writer)
        self.chat.setVisible(True)
        self.chat.append(f"<b>已导出</b>：{html.escape(path)}<br>")

    # ---------- 纪要 / 原文 HTML ----------
    def _summary_html(self, md: str) -> str:
        def _inline(s: str) -> str:
            esc = html.escape(s)
            esc = re.sub(
                r"\[\*\*(.+?)\*\*\]\((play:\d+)\)",
                r'<a href="\2" style="background:#EFF6FF;color:#1D4ED8;padding:2px 8px;'
                r'border-radius:4px;text-decoration:none;font-weight:600;">▶ \1</a>',
                esc,
            )
            esc = re.sub(
                r"\[(.+?)\]\((play:\d+)\)",
                r'<a href="\2" style="background:#EFF6FF;color:#1D4ED8;padding:2px 8px;'
                r'border-radius:4px;text-decoration:none;font-weight:600;">▶ \1</a>',
                esc,
            )
            esc = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", esc)
            return esc

        blocks: list[str] = []
        in_list = False

        def _close_list():
            nonlocal in_list
            if in_list:
                blocks.append("</ul>")
                in_list = False

        for raw in (md or "").splitlines():
            s = raw.strip()
            if not s:
                _close_list()
                continue
            if s.startswith("### "):
                _close_list()
                blocks.append(
                    f'<h3 style="margin:16px 0 8px 0;font-size:15px;'
                    f'font-weight:700;color:#111827;">{_inline(s[4:])}</h3>'
                )
            elif s.startswith("> "):
                _close_list()
                blocks.append(
                    '<table cellspacing="0" cellpadding="0" width="100%" '
                    'style="margin:4px 0 14px 0;"><tr>'
                    '<td width="3" bgcolor="#2563EB"></td>'
                    '<td bgcolor="#F8FAFC" style="padding:10px 14px;'
                    f'color:#334155;line-height:1.6;">{_inline(s[2:])}</td>'
                    '</tr></table>'
                )
            elif s.startswith("- "):
                if not in_list:
                    blocks.append('<ul style="margin:4px 0 10px 0;padding-left:20px;">')
                    in_list = True
                blocks.append(f'<li style="margin:3px 0;line-height:1.6;">{_inline(s[2:])}</li>')
            else:
                _close_list()
                blocks.append(f'<p style="margin:10px 0 4px 0;line-height:1.6;">{_inline(s)}</p>')
        _close_list()
        return (
            '<div style="font-family:\'Microsoft YaHei UI\',\'Segoe UI\',sans-serif;'
            'font-size:14px;color:#1F2937;line-height:1.65;">'
            + "\n".join(blocks)
            + "</div>"
        )

    # ---------- 点击回放 ----------
    def _transcript_html(self, text: str) -> str:
        out = []
        for line in text.splitlines():
            s = line.rstrip()
            if not s:
                out.append("<p style='margin:4px 0;'></p>")
                continue
            esc = html.escape(s)

            def _wrap(m):
                return (
                    f'<a href="play:{_mmss(m.group(1))}" '
                    f'style="background:#EFF6FF;color:#1D4ED8;padding:1px 6px;'
                    f'border-radius:4px;text-decoration:none;font-weight:600;">'
                    f'▶ {m.group(1)}</a>'
                )

            esc = re.sub(r"\[(\d{1,2}:\d{2})\]", _wrap, esc)
            esc = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", esc)
            out.append(f'<p style="margin:5px 0;line-height:1.6;">{esc}</p>')
        return (
            '<div style="font-family:\'Microsoft YaHei UI\',\'Segoe UI\',sans-serif;'
            'font-size:14px;color:#1F2937;">'
            + "\n".join(out)
            + "</div>"
        )

    def _play(self, url):
        try:
            sec = int(str(url.toString()).split(":")[1])
        except Exception:
            return
        try:
            self.player.seek(sec)
            if not self.player._playing:
                self.player.toggle()
        except Exception as exc:
            _log(f"回放跳转失败 {exc.__class__.__name__}")

    def _stop_audio(self):
        self._playing = False
        try:
            sd.stop()
        except Exception:
            pass

    def _play_from(self, sec: int):
        try:
            import av
            import numpy as np

            src = None
            for name in ("audio.opus", "audio.wav"):
                p = os.path.join(self._folder, name)
                if os.path.exists(p):
                    src = p
                    break
            if src is None:
                _log("回放失败：这次没有录音文件")
                return
            container = av.open(src)
            stream = container.streams.audio[0]
            # seek 的时间戳要按流的 time_base 换算，用 av.time_base 会跳到文件末尾
            _tb = float(stream.time_base or 0.000001)
            container.seek(int(max(0, int(sec) - 1) / _tb), stream=stream)
            res = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=SR)
            want = SR * 14
            got = []
            for frame in container.decode(stream):
                for f in res.resample(frame):
                    arr = f.to_ndarray()
                    got.append(arr.reshape(-1))
                    if sum(len(g) for g in got) >= want:
                        break
                if sum(len(g) for g in got) >= want:
                    break
            container.close()
            if not got or not self._playing:
                return
            audio = np.concatenate(got).astype("float32") / 32768.0
            sd.play(audio, SR)
            sd.wait()
        except Exception:
            pass

    def _ask(self):
        q = self.qin.text().strip()
        if not q or self._busy:
            return
        if not self._key:
            self.chat.setVisible(True)
            self.chat.append("<b>提示</b>：没有配置 API key，无法提问。<br>")
            return
        self.qin.clear()
        self._busy = True
        self.chat.setVisible(True)
        self.chat.append(f"<b>你</b>：{html.escape(q)}<br>")

        def work():
            try:
                self._answers.put(llm_qa(self._key, self._transcript, self._summary, q))
            except Exception as exc:
                self._answers.put(f"[失败] {exc.__class__.__name__}")

        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        try:
            a = self._answers.get_nowait()
        except queue.Empty:
            return
        self._busy = False
        self.chat.append(f"<b>助教</b>：{html.escape(a)}<br>")

    def _stop_player(self):
        try:
            if getattr(self, "player", None) is not None:
                self.player.stop()
        except Exception:
            pass
        try:
            if getattr(self, "_timer", None) is not None:
                self._timer.stop()
        except Exception:
            pass

    def closeEvent(self, e):
        self._stop_player()
        super().closeEvent(e)

    def done(self, r):
        self._stop_player()
        super().done(r)


_SINGLE_MUTEX = None


def _release_single_instance():
    global _SINGLE_MUTEX
    if _SINGLE_MUTEX is not None and sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(_SINGLE_MUTEX)
        except Exception:
            pass
        _SINGLE_MUTEX = None


class WinHotkeyFilter(QAbstractNativeEventFilter):
    """Windows 全局快捷键：Alt+R 录/停，Alt+P 暂停/继续，Alt+H 显隐字幕。"""

    def __init__(self, bindings: list[tuple[int, int, object]]):
        super().__init__()
        self._cbs: dict[int, object] = {}
        if sys.platform != "win32":
            return
        try:
            import ctypes

            u32 = ctypes.windll.user32
            for hid, vk, cb in bindings:
                if u32.RegisterHotKey(None, hid, 0x0001 | 0x4000, vk):
                    self._cbs[hid] = cb
        except Exception:
            pass

    def nativeEventFilter(self, eventType, message):
        if self._cbs and sys.platform == "win32":
            try:
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
                if msg.message == 0x0312:
                    cb = self._cbs.get(int(msg.wParam))
                    if cb is not None:
                        QTimer.singleShot(0, cb)
                        return True, 0
            except Exception:
                pass
        return False, 0

    def unregister(self):
        if sys.platform == "win32" and self._cbs:
            try:
                import ctypes

                u32 = ctypes.windll.user32
                for hid in list(self._cbs):
                    u32.UnregisterHotKey(None, hid)
            except Exception:
                pass
            self._cbs.clear()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=None)
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--file", default=None, help="用音频文件代替麦克风（测试）")
    ap.add_argument("--test-loop", action="store_true", help="自检：录 5 秒系统声音并报告音量")
    ap.add_argument("--auto-rec", action="store_true", help="自检：启动 2 秒后自动开始录音")
    ap.add_argument("--device", default=None, help="麦克风设备名或序号")
    ap.add_argument("--prompt", default=None)
    ap.add_argument("--translator", default=None, choices=["local", "mymemory", "deepseek", "off"])
    ap.add_argument("--key", default=None, help="翻译服务的 API key（也可以写在 config.json）")
    ap.add_argument("--preview", action="store_true", help="只显示窗口，不采集音频")
    ap.add_argument("--shot", default=None, help="预览时把窗口存成图片")
    ap.add_argument("--dialog-shot", default=None, help="把设置窗口存成图片（自检用）")
    ap.add_argument("--quit-after", type=int, default=0, help="N 秒后自动退出（自检用）")
    ap.add_argument("--auto-test", action="store_true", help="用文件跑完整流程并自动结束（自检用）")
    args = ap.parse_args()

    cfg = _load_config()
    args.model = args.model or cfg.get("model") or "large-v3-turbo"
    args.threads = args.threads or int(cfg.get("threads") or 8)
    args.device = args.device or cfg.get("device")
    args.prompt = args.prompt or cfg.get("prompt") or DEFAULT_PROMPT
    args.translator = args.translator or cfg.get("translator") or "local"
    args.key = args.key or cfg.get("api_key") or ""
    if args.translator == "deepseek" and not args.key:
        args.translator = "local"

    # 单实例：已经有一个在跑就退出，避免两个窗口抢麦克风
    if sys.platform == "win32":
        try:
            import ctypes

            global _SINGLE_MUTEX
            _SINGLE_MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "CaptiNote.SingleInstance")
            if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                print("已有一个 CaptiNote 在运行，本实例退出", flush=True)
                return 0
        except Exception:
            pass

    app = QApplication(sys.argv)
    # 主面板是 Qt.Tool，关掉设置/总结对话框时不能被当成"最后一个窗口"而退出
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(GLOBAL_QSS)

    win = Overlay()
    win.show()
    _cfg0 = _load_config()
    _mdir = os.path.join(ROOT, "models")
    _has_model = os.path.isdir(_mdir) and any(
        os.scandir(_mdir) for _ in [0]
    )
    if not _has_model:
        win.set_status("首次启动：正在下载识别模型约 1.6 GB，请耐心等待…", "#fbbf24")
    win.size_locked = bool(_cfg0.get("lock_size"))
    win.font_scale = float(_cfg0.get("font_scale", 1.0))
    win.max_lines = int(_cfg0.get("max_lines", 0))
    win.opacity = int(_cfg0.get("opacity", 100))
    win.draft_zh = bool(_cfg0.get("draft_zh", True))
    win.set_theme(_cfg0.get("theme", "dark"))

    if args.dialog_shot:
        dlg = SettingsDialog(win, _load_config())
        dlg.show()

        def _grab_dialog():
            dlg.grab().save(args.dialog_shot)
            print("dialog shot saved", flush=True)
            app.quit()

        QTimer.singleShot(700, _grab_dialog)
        return app.exec()

    if args.preview:
        win.set_status("预览模式", "#94a3b8")
        win.show_text(
            "Today we are going to discuss the design of machine elements.",
            "今天我们要讨论机械零件的设计。",
        )
        win.show_text(
            "When two parts must fit together, we define a clearance or an interference.",
            "当两个零件需要配合时，我们定义间隙配合或过盈配合。",
        )
        win.show_text(
            "A clearance fit always leaves a small gap between the shaft and the hole.",
            "间隙配合总会在轴和孔之间留下一点小的空隙。",
        )
        if args.shot:
            def _grab():
                pm = win.grab()
                pm.save(args.shot)
                print("shot saved", args.shot, flush=True)
                app.quit()
            QTimer.singleShot(900, _grab)
        return app.exec()

    bridge = Bridge()
    global BRIDGE
    BRIDGE = bridge
    _cfg1 = _load_config()
    rec = Recognizer(_resolve_model(args.model), args.threads, args.prompt,
                     language=_cfg1.get("language", "en"),
                     engine=_cfg1.get("asr_engine", "parakeet"))
    _auto_gl = bool(cfg.get("auto_glossary", True))
    _src_lang = _cfg1.get("language", "en")

    def _make_translator(t_name: str, key: str, gl: str, lang: str | None, target: str = "zh"):
        if lang == "zh":
            if t_name == "deepseek" and key:
                return DeepSeek(key, glossary=gl, target="zh", source_lang="zh")
            return PassthroughTranslator()
        if t_name == "local":
            return LocalMarian()
        if t_name == "mymemory":
            return MyMemory()
        if t_name == "deepseek" and key:
            return DeepSeek(key, glossary=gl, target=target, source_lang="en")
        return Translator()

    factory = lambda: _make_translator(
        args.translator,
        args.key,
        "" if _auto_gl else _active_glossary(cfg),
        _src_lang,
        cfg.get("target_lang", "zh"),
    )
    tr = TranslatorWorker(factory)

    def _on_topic_update(gl: str, _matched: str, _topic: str):
        if isinstance(tr.tr, DeepSeek):
            tr.tr.glossary = gl

    topic_tracker = SessionTopicTracker(
        args.key if args.translator == "deepseek" else "",
        courses=cfg.get("courses") or [],
        enabled=_auto_gl,
        on_update=_on_topic_update,
    )

    # 草稿专用的本地翻译线程（不进 API、不花钱、不走外部兜底）
    draft_tr = TranslatorWorker(
        lambda: LocalMarian(), allow_fallback=False, latest_only=True
    )

    def _on_draft(en: str, zh: str):
        state["drafts"] = state.get("drafts", 0) + 1
        if not zh:
            state["last_zh"] = ""
            bridge.draft.emit(en, "")
            return
        now_t = time.time()
        if now_t - state.get("draft_zh_t", 0) < 0.6:
            bridge.draft.emit(en, state.get("last_zh", ""))
            return
        state["draft_zh_t"] = now_t
        state["last_zh"] = zh
        bridge.draft.emit(en, zh)
        if os.environ.get("DSH_DEBUG_DRAFT"):
            print(f"DRAFT: {en}\n   → {zh}", flush=True)

    draft_tr.on_text = _on_draft

    state = {"paused": False, "loading": True, "source_lang": _src_lang}
    state["draft_tr"] = draft_tr
    state["draft"] = None

    def _shot():
        try:
            win.grab().save(os.path.join(ROOT, "work", "live.png"))
            print("shot saved", flush=True)
        except Exception as exc:
            print("shot failed", exc, flush=True)

    bridge.shot.connect(_shot)
    def _on_zh_raw(text: str):
        if _is_filler_only(text):
            return
        eid = win.show_text("", text)
        if not tr.submit(text, entry_id=eid):
            if session is not None:
                session.write_line("", text)
            if state.get("recording"):
                topic_tracker.observe("", text)

    def _show(o: str, t: str, eid: int = 0):
        if _is_filler_only(o) and _is_filler_only(t):
            return
        if eid > 0 and state.get("source_lang") == "zh":
            win.update_entry(eid, "", t)
            print(f"ZH(fix): {t}\n", flush=True)
            if session is not None:
                session.write_line("", t)
            if state.get("recording"):
                topic_tracker.observe("", t)
            return
        print(f"EN: {o}\nZH: {t}\n", flush=True)
        win.show_text(o, t)
        if session is not None:
            session.write_line(o, t)
        if state.get("recording"):
            topic_tracker.observe(o, t)

    bridge.asr_done.connect(tr.submit)
    bridge.zh_raw.connect(_on_zh_raw)
    bridge.mt_done.connect(_show)
    bridge.quit_now.connect(app.quit)
    rec.on_text = bridge.asr_done.emit
    tr.on_entry = bridge.mt_done.emit

    def _asr_out(text: str):
        if _is_filler_only(text):
            return
        if state.get("source_lang") == "zh" and isinstance(tr.tr, DeepSeek):
            bridge.zh_raw.emit(text)
        else:
            bridge.asr_done.emit(text)

    rec.on_text = _asr_out

    def check_ready():
        if state["loading"] and rec.ready:
            state["loading"] = False
            if rec.sv is None and isinstance(state.get("draft"), SenseVoiceDraftStreamer):
                try:
                    state["draft"].close()
                except Exception:
                    pass
                state["draft"] = None
                if _has_sherpa_model("stream-zip-bi"):
                    try:
                        ds = DraftStreamer(source_lang="zh")
                        ds.on_draft = _submit_draft
                        state["draft"] = ds
                    except Exception:
                        state["draft"] = None
                _log("SenseVoice 未就绪，中文草稿已回退")
            if not state.get("recording"):
                if rec.engine == "sensevoice":
                    label = "SenseVoice 中文"
                elif rec.engine == "parakeet":
                    label = "Parakeet"
                else:
                    label = args.model
                win.set_status(f"{label} · 监听中")
    timer = QTimer()
    timer.timeout.connect(check_ready)
    timer.start(500)

    if args.quit_after > 0:
        QTimer.singleShot(args.quit_after * 1000, app.quit)

    def toggle_pause():
        _toggle_rec()

    def open_settings():
        old = _load_config()
        dlg = SettingsDialog(win, old)
        if _modal(dlg) != QDialog.Accepted:
            return
        new = dlg.values()
        _save_config(new)
        win.set_theme(new.get("theme", "dark"))
        win.size_locked = bool(new.get("lock_size"))
        win.font_scale = float(new.get("font_scale", 1.0))
        win.max_lines = int(new.get("max_lines", 0))
        win.opacity = int(new.get("opacity", 100))
        win.draft_zh = bool(new.get("draft_zh", True))
        win._restyle()
        win._refresh_depths()

        topic_tracker.configure(
            key=(new.get("api_key", "") if new.get("translator") == "deepseek" else ""),
            courses=new.get("courses") or [],
            enabled=bool(new.get("auto_glossary", True)),
        )

        if (
            new.get("translator") != old.get("translator")
            or new.get("api_key") != old.get("api_key")
            or _active_glossary(new) != _active_glossary(old)
            or bool(new.get("auto_glossary", True)) != bool(old.get("auto_glossary", True))
            or new.get("language") != old.get("language")
        ):
            t = new.get("translator")
            _ag = bool(new.get("auto_glossary", True))
            _nl = new.get("language", "en")
            tr.reload(
                lambda: _make_translator(
                    t,
                    new.get("api_key", ""),
                    "" if _ag else _active_glossary(new),
                    _nl,
                    new.get("target_lang", "zh"),
                )
            )

        if new.get("vad_pace") != old.get("vad_pace"):
            try:
                seg_holder["seg"] = VadSegmenter(pace=new.get("vad_pace"))
                _log(f"断句节奏已切换为 {new.get('vad_pace')}")
            except Exception:
                pass

        if any(new.get(k) != old.get(k) for k in ("model", "device", "asr_engine", "language")):
            if _ask(win, "需要重启", "识别设置或麦克风改了，要现在重启吗？", "现在重启", "稍后"):
                win._save_geometry()
                _release_single_instance()
                os.execl(sys.executable, sys.executable, *sys.argv)

    win.btn_gear.clicked.connect(open_settings)
    win.btn_hist.clicked.connect(lambda: HistoryDialog(win).show())

    seg_holder = {"seg": Segmenter()}
    try:
        seg_holder["seg"] = VadSegmenter(pace=cfg.get("vad_pace"))
    except Exception:
        pass

    session: Session | None = None
    stream_holder: dict[str, object] = {"s": None}
    state.update(recording=False)

    def _stop_mic() -> None:
        stream_holder["loop"] = False
        s = stream_holder["s"]
        if s is not None:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
        stream_holder["s"] = None

    def _shutdown() -> None:
        _stop_mic()
        ds = state.get("draft")
        if ds is not None and hasattr(ds, "close"):
            try:
                ds.close()
            except Exception:
                pass
        if session is not None:
            session.close()

    app.aboutToQuit.connect(_shutdown)

    holder = {"dir": None, "transcript": ""}

    def _submit_draft(en: str):
        if state.get("source_lang") == "zh":
            bridge.draft.emit("", en)
            return
        if not getattr(win, "draft_zh", True):
            bridge.draft.emit(en, "")
            return
        state["draft_tr"].submit(en)

    def _start_rec() -> None:
        nonlocal session
        if state["recording"]:
            return
        _rcfg = _load_config()
        _ag = bool(_rcfg.get("auto_glossary", True))
        topic_tracker.reset(courses=_rcfg.get("courses") or [], enabled=_ag)
        if isinstance(tr.tr, DeepSeek):
            tr.tr.glossary = "" if _ag else _active_glossary(_rcfg)
        session = Session()

        # 草稿链路：中文课复用 SenseVoice 滚动解码（自带标点、零叠字、零额外内存）；
        # 其他模式走本地流式草稿模型（缺失时后台自动下载，不阻塞界面）
        try:
            if state.get("source_lang") == "zh" and rec.engine == "sensevoice":
                if state.get("draft") is None:
                    state["draft"] = SenseVoiceDraftStreamer(rec)
                    state["draft"].on_draft = _submit_draft
                else:
                    state["draft"].reset()
            elif state.get("draft") is None:
                if _has_sherpa_model("stream-zip-bi"):
                    state["draft"] = DraftStreamer(source_lang=state.get("source_lang", "en"))
                    state["draft"].on_draft = _submit_draft
                elif not state.get("draft_loading"):
                    state["draft_loading"] = True
                    _dl_lang = state.get("source_lang", "en")

                    def _bg_load_draft():
                        try:
                            ds = DraftStreamer(source_lang=_dl_lang)
                            ds.on_draft = _submit_draft
                            state["draft"] = ds
                        except Exception as exc:
                            _log(f"草稿模型加载失败 {exc.__class__.__name__}: {exc}")
                            state["draft"] = None
                        finally:
                            state["draft_loading"] = False

                    threading.Thread(target=_bg_load_draft, daemon=True).start()
            else:
                state["draft"].reset()
        except Exception:
            state["draft"] = None

        # 统一走 _open_mic：麦克风 / 系统声音都由它决定
        if not _open_mic():
            session.discard()
            session = None
            win.set_status("音频设备打不开", "#f87171")
            _log("打开音频设备失败")
            return
        state["recording"] = True
        state["paused"] = False
        state["last_loud"] = time.time()
        state["pos"] = 0.0
        state["drafts"] = 0
        state["last_zh"] = ""
        state["draft_zh_t"] = 0
        state["emitted"] = 0.0
        state["silent_flag"] = False
        state["ctx"] = None
        win.set_running(True)
        src = "系统声音" if _load_config().get("audio_source") == "system" else "麦克风"
        win.set_status(f"正在录音 · {src}", "#f87171")

    def _open_mic() -> bool:
        # 系统声音：用 loopback 抓电脑正在播放的音频
        if _load_config().get("audio_source", "mic") == "system":
            def _loop():
                try:
                    import soundcard as sc

                    spk = sc.default_speaker()
                    mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
                    with mic.recorder(samplerate=SR, channels=1, blocksize=BLOCK) as rec:
                        while stream_holder.get("loop", False):
                            data = rec.record(numframes=BLOCK)
                            if data is None or len(data) == 0:
                                continue
                            mono = data[:, 0] if data.ndim > 1 else data
                            on_audio(np.asarray(mono, dtype=np.float32))
                except Exception as exc:
                    _log(f"环回采集失败 {exc.__class__.__name__}: {exc}")

            stream_holder["loop"] = True
            t = threading.Thread(target=_loop, daemon=True)
            t.start()
            stream_holder["s"] = None
            stream_holder["loop_thread"] = t
            _log("音频来源=系统声音(环回)")
            return True

        def cb(indata, frames, t, status):
            on_audio(indata[:, 0].astype(np.float32) / 32768.0)

        try:
            s = sd.InputStream(
                samplerate=SR, blocksize=BLOCK, channels=1, dtype="int16",
                device=args.device, callback=cb,
            )
            s.start()
        except Exception:
            return False
        stream_holder["s"] = s
        _log("音频来源=麦克风")
        return True

    def _toggle_pause() -> None:
        if not state["recording"]:
            return
        paused = not state.get("paused")
        state["paused"] = paused
        if paused:
            _stop_mic()
            win.btn_pause2.setText("继续")
            win.set_status("已暂停（麦克风已释放）", "#fbbf24")
        else:
            if _open_mic():
                win.btn_pause2.setText("暂停")
                win.set_status("正在录音", "#f87171")
            else:
                state["paused"] = True
                win.set_status("麦克风打不开", "#f87171")

    def _finish(recorded: Session) -> None:
        key = _load_config().get("api_key", "").strip()
        holder["dir"] = recorded.dir
        text = recorded.read_text()
        _log(f"对账 草稿 {state.get('drafts', 0)} 条 / 定稿 {len([l for l in text.splitlines() if l.strip()])} 行")
        try:
            _gl = _active_glossary(_load_config())
            _terms = []
            for _line in _gl.splitlines():
                _line = _line.strip()
                if not _line or _line.startswith("课程"):
                    continue
                for _part in _line.replace("/", " ").replace("／", " ").split():
                    if (len(_part) >= 3 and _part.isascii()
                            and any(c.isalpha() for c in _part)
                            and _part.lower() not in _GLOSS_STOP):
                        _terms.append(_part.lower())
            _terms = sorted(set(_terms))
            _low = text.lower()
            _hit = [t for t in _terms if t in _low]
            _log(f"术语命中 {len(_hit)}/{len(_terms)}：{', '.join(_hit[:12])}")
        except Exception:
            pass
        holder["transcript"] = text
        if not key:
            win.set_status("记录已保存（没配 key，未生成总结）", "#fbbf24")
            return
        _finish_text(text, key)

    def _recheck_asr(folder: str) -> None:
        """课后用 Whisper 把整段录音重识别一遍，写 transcript_whisper.md。"""
        try:
            src = None
            for name in ("audio.opus", "audio.wav"):
                p = os.path.join(folder or "", name)
                if os.path.exists(p):
                    src = p
                    break
            if src is None:
                _log("课后复核：没有录音文件")
                return
            from faster_whisper.audio import decode_audio

            _log("课后复核开始（Whisper 全量重识别）")
            audio = decode_audio(src, sampling_rate=SR)
            for _ in range(240):
                if getattr(rec, "model", None) is not None:
                    break
                time.sleep(0.5)
            got = getattr(rec, "model", None)
            if got is None:
                _log("课后复核跳过：Whisper 模型未就绪")
                return
            segs, _info = got.transcribe(
                audio, language="en", beam_size=1, vad_filter=True,
                condition_on_previous_text=False,
                initial_prompt=DEFAULT_PROMPT)
            lines = []
            for sg in segs:
                t = sg.text.strip()
                if not t:
                    continue
                mm, ss = int(sg.start // 60), int(sg.start % 60)
                lines.append(f"[{mm:02d}:{ss:02d}] {t}")
            if len(lines) < 3:
                _log("课后复核：结果太少，放弃")
                return
            out = os.path.join(folder, "transcript_whisper.md")
            with open(out, "w", encoding="utf-8") as f:
                f.write("# 课后复核转录（Whisper）\n\n" + "\n".join(lines) + "\n")
            _log(f"课后复核完成 {len(lines)} 行 → transcript_whisper.md")
        except Exception as exc:
            _log(f"课后复核失败 {exc.__class__.__name__}: {exc}")

    def _retranslate_all(text: str, key: str, folder: str) -> None:
        """下课后按全文语境把逐句译文重译一遍，写 transcript_zh.md。"""
        if _load_config().get("language") == "zh":
            _log("中文课模式，跳过英译中批量重译")
            return
        try:
            en_lines = []
            for raw in text.splitlines():
                m = re.match(r"^\[\d{1,2}:\d{2}\]\s*\*\*(.+?)\*\*\s*$", raw.strip())
                if m:
                    en_lines.append(m.group(1).strip())
            if len(en_lines) >= 3:
                lines = en_lines
            else:
                lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]
            if len(lines) < 3:
                return
            gl = _active_glossary(_load_config())
            out = []
            for i in range(0, len(lines), 20):
                batch = lines[i:i + 20]
                zh = llm_translate_batch(batch, key, gl)
                out.extend(zip(batch, zh))
                _log(f"重译进度 {len(out)}/{len(lines)}")
            dest_dir = folder if (folder and os.path.isdir(folder)) else (holder.get("dir") or os.path.join(ROOT, "recordings"))
            target = os.path.join(dest_dir, "transcript_zh.md")
            with open(target, "w", encoding="utf-8") as f:
                f.write("# 课后重译（按全文语境）\n\n")
                for en, zh in out:
                    f.write(f"- {en}\n  {zh}\n")
            _log(f"课后重译完成 {len(out)} 行 → {os.path.basename(target)}")
        except Exception as exc:
            _log(f"课后重译失败 {exc.__class__.__name__}: {exc}")

    def _finish_text(text: str, key: str) -> None:
        if len((text or "").strip()) < 40:
            _log(f"转录太短({len((text or '').strip())} 字符)，跳过总结")
            win.set_status("这次没识别到内容：检查麦克风/音频来源后重试", "#f87171")
            return
        win.set_status("正在生成总结…", "#94a3b8")
        threading.Thread(target=_retranslate_all,
                         args=(text, key, holder.get("dir")), daemon=True).start()
        if _load_config().get("recheck_asr", False):
            threading.Thread(target=_recheck_asr,
                             args=(holder.get("dir"),), daemon=True).start()

        def work():
            try:
                obj = llm_summary(text, key, _load_config().get("target_lang", "zh"))
                bridge.summary_done.emit("OK|" + json.dumps(obj, ensure_ascii=False))
            except Exception as exc:
                bridge.summary_done.emit("ERR|" + exc.__class__.__name__)

        threading.Thread(target=work, daemon=True).start()

    def _start_pending_compress(folder: str = "") -> None:
        cs = holder.pop("compress_session", None)
        if cs is None:
            return
        if folder and os.path.isdir(folder):
            cs.dir = folder
            cs.wav = os.path.join(folder, "audio.wav")
        threading.Thread(target=cs.compress, daemon=True).start()

    def _stop_rec(discard: bool) -> None:
        nonlocal session
        if not state["recording"]:
            return
        _stop_mic()
        state["recording"] = False
        win.set_running(False)
        win.set_speaking(False)
        win.set_draft()
        if state.get("draft") is not None:
            try:
                state["draft"].reset()
            except Exception:
                pass
        if session is not None:
            session.close()
        if discard:
            if session is not None:
                session.discard()
            session = None
            win.set_status("已丢弃这次录音", "#94a3b8")
            return
        will_summarize = (
            session is not None
            and len(session.read_text()) > 80
            and bool(_load_config().get("api_key", "").strip())
        )
        if session is not None:
            if will_summarize:
                # 先让总结完成并重命名文件夹，再在后台转码，避免 Windows 文件锁导致改名失败
                holder["compress_session"] = session
            else:
                threading.Thread(target=session.compress, daemon=True).start()
        if session is not None and len(session.read_text()) > 80:
            _finish(session)
        else:
            win.set_status("没听到内容，记录已保存", "#fbbf24")
        session = None

    def _ask_stop() -> None:
        if not state["recording"]:
            return
        box = QMessageBox(win)
        box.setWindowTitle("结束录音")
        box.setText("这次录音要怎么处理？")
        b_save = box.addButton("结束并总结", QMessageBox.AcceptRole)
        b_drop = box.addButton("丢弃这次", QMessageBox.DestructiveRole)
        box.addButton("继续录音", QMessageBox.RejectRole)
        _modal(box)
        hit = box.clickedButton()
        if hit is b_save:
            _stop_rec(False)
        elif hit is b_drop:
            if _ask(win, "确认丢弃", "这段录音会被删除，无法恢复。确定？", "丢弃", "取消"):
                _stop_rec(True)

    def _toggle_rec() -> None:
        if state["recording"]:
            _ask_stop()
        else:
            _start_rec()

    def _on_summary(msg: str):
        if msg.startswith("REGEN"):
            return
        tag, body = msg.split("|", 1)
        if tag != "OK":
            _start_pending_compress(holder.get("dir") or "")
            win.set_status(f"总结失败：{body}", "#f87171")
            return
        try:
            obj = json.loads(body)
            md = summary_md(obj)
            title = (obj.get("title") or "").strip() or _clean_title(md)
        except Exception:
            md = body
            title = _clean_title(md)
        folder = holder["dir"] or ROOT
        try:
            with open(os.path.join(folder, "summary.md"), "w", encoding="utf-8") as f:
                f.write(md)
        except Exception:
            pass
        moved = _rename_session(folder, title) if folder != ROOT else None
        if moved:
            folder = moved
            holder["dir"] = moved
        _start_pending_compress(folder)
        if not moved and folder != ROOT and title and re.match(r"^\d{4}_\d{4}(_\d+)?$", os.path.basename(folder)):
            _rename_session_retry(folder, title, on_moved=lambda m: holder.update(dir=m))
        win.set_status("总结好了", "#4ade80")
        if state.get("auto_test"):
            print("SUMMARY_OK|" + folder, flush=True)
            QTimer.singleShot(400, app.quit)
            return
        _modal(SummaryDialog(win, title or "本次总结", md, folder,
                             holder.get("transcript", ""),
                             key=_load_config().get("api_key", "")))

    bridge.summary_done.connect(_on_summary)
    bridge.level.connect(win.meter.push)
    bridge.speaking.connect(win.set_speaking)
    bridge.draft.connect(win.set_draft)
    bridge.silence.connect(win.set_silence)

    def _model_watch():
        """模型没加载完时，把下载/加载进度显示出来，别让人以为卡死。"""
        dl_txt = _MODEL_DL_STATUS.get("text", "")
        if dl_txt:
            state["was_dl"] = True
            win.set_status(dl_txt, "#fbbf24")
            return
        if state.get("was_dl"):
            state["was_dl"] = False
            if state.get("recording"):
                if state.get("paused"):
                    win.set_status("已暂停（麦克风已释放）", "#fbbf24")
                else:
                    src = "系统声音" if _load_config().get("audio_source") == "system" else "麦克风"
                    win.set_status(f"正在录音 · {src}", "#f87171")
            elif rec.ready:
                win.set_status("准备就绪 · 点「开始」", "#94a3b8")
        loaded = rec.ready
        if loaded:
            if not state.get("model_ready"):
                state["model_ready"] = True
                _log("模型加载完成")
                if not state.get("recording"):
                    win.set_status("准备就绪 · 点「开始」", "#94a3b8")
            return
        if state.get("model_ready"):
            return
        try:
            total = 0
            mdir = os.path.join(ROOT, "models")
            for root, _dirs, files in os.walk(mdir):
                for fn in files:
                    try:
                        total += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
            mb = total // (1024 * 1024)
        except Exception:
            mb = 0
        if mb > 50:
            win.set_status(f"正在加载识别模型… 已就位 {mb} MB", "#fbbf24")
        else:
            win.set_status("首次启动：正在下载识别模型，请保持联网…", "#fbbf24")

    _model_timer = QTimer()
    _model_timer.timeout.connect(_model_watch)
    _model_timer.start(1000)

    def _last_unfinished():
        base = os.path.join(ROOT, "recordings")
        best = None
        try:
            for d in os.listdir(base):
                p = os.path.join(base, d)
                md = os.path.join(p, "transcript.md")
                if (os.path.isdir(p) and os.path.exists(md)
                        and not os.path.exists(os.path.join(p, "summary.md"))
                        and os.path.getsize(md) > 400):
                    t = os.path.getmtime(md)
                    if best is None or t > best[0]:
                        best = (t, p)
        except Exception:
            return None
        return best[1] if best else None

    def _offer_recovery():
        p = _last_unfinished()
        if not p:
            return
        key = _load_config().get("api_key", "").strip()
        if not key:
            return
        if _ask(win, "补总结", f"发现一次没生成总结的记录：\n{os.path.basename(p)}\n要现在补吗？",
                "补总结", "跳过"):
            holder["dir"] = p
            try:
                with open(os.path.join(p, "transcript.md"), encoding="utf-8-sig") as f:
                    holder["transcript"] = f.read()
            except Exception:
                holder["transcript"] = ""
            _finish_text(holder["transcript"], key)

    QTimer.singleShot(2500, _offer_recovery)
    def _silence_watch():
        if not state.get("recording") or state.get("paused"):
            return
        silent_for = time.time() - state.get("last_loud", time.time())
        was = state.get("silent_flag", False)
        if silent_for > 6.0 and not was:
            state["silent_flag"] = True
            bridge.silence.emit(True)
            _log("静音超过6秒，提示用户检查设备")
        elif silent_for < 1.5 and was:
            state["silent_flag"] = False
            bridge.silence.emit(False)
            _log("声音恢复")

    _silence_timer = QTimer()
    _silence_timer.timeout.connect(_silence_watch)
    _silence_timer.start(2000)

    win.btn_main.clicked.connect(_toggle_rec)
    win.btn_pause2.clicked.connect(_toggle_pause)
    if getattr(args, "auto_rec", False):
        QTimer.singleShot(2000, win.btn_main.click)

    icon_png = os.path.join(ROOT, "app.png")
    app_icon = QIcon(icon_png) if os.path.exists(icon_png) else QIcon()
    app.setWindowIcon(app_icon)
    win.setWindowIcon(app_icon)

    tray = QSystemTrayIcon(app_icon, app)
    tray.setToolTip("课堂同传")
    menu = _style_menu(QMenu())
    act_toggle = menu.addAction("显示 / 隐藏字幕  Alt+H")
    act_pause = menu.addAction("开始 / 结束录音  Alt+R")
    menu.addSeparator()
    act_history = menu.addAction("历史记录")
    act_player = menu.addAction("录音回放")
    act_import = menu.addAction("导入外部逐字稿…")
    act_folder = menu.addAction("打开记录文件夹")
    menu.addSeparator()
    act_through = menu.addAction("鼠标穿透")
    act_settings = menu.addAction("偏好设置…")
    act_update = menu.addAction("检查更新…")
    act_through.setCheckable(True)
    menu.addSeparator()
    act_quit = menu.addAction("退出 CaptiNote")
    tray.setContextMenu(menu)
    tray.show()

    hotkeys = WinHotkeyFilter([
        (1, 0x52, _toggle_rec),
        (2, 0x50, _toggle_pause),
        (3, 0x48, lambda: win.setVisible(not win.isVisible())),
    ])
    app.installNativeEventFilter(hotkeys)
    app.aboutToQuit.connect(hotkeys.unregister)

    act_toggle.triggered.connect(lambda: win.setVisible(not win.isVisible()))
    act_pause.triggered.connect(_toggle_rec)
    act_settings.triggered.connect(open_settings)
    act_update.triggered.connect(lambda: _modal(UpdateDialog(win)))
    act_folder.triggered.connect(
        lambda: os.startfile(holder["dir"] or os.path.join(ROOT, "recordings"))
    )

    def _import_record():
        """导入别的工具导出的逐字稿，直接生成纪要与术语。"""
        path, _ = QFileDialog.getOpenFileName(
            win, "选择导出的记录", "", "文本 (*.md *.txt);;所有文件 (*)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8-sig") as f:
                text = f.read()
        except Exception as exc:
            win.set_status(f"读不了这个文件：{exc.__class__.__name__}", "#f87171")
            return
        if len(text.strip()) < 50:
            win.set_status("文件内容太少，没东西可总结", "#fbbf24")
            return
        stamp = datetime.datetime.now().strftime("%m%d_%H%M")
        folder = os.path.join(ROOT, "recordings", f"{stamp}_导入")
        try:
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "transcript.md"), "w", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            folder = os.path.dirname(path)
        holder["dir"] = folder
        holder["transcript"] = text
        key = _load_config().get("api_key", "").strip()
        if not key:
            win.set_status("没有 API key，无法生成纪要", "#fbbf24")
            return
        _log(f"导入外部记录 {os.path.basename(path)} {len(text)} 字")
        _finish_text(text, key)

    act_import.triggered.connect(_import_record)
    act_through.toggled.connect(win.set_clickthrough)

    def _open_player():
        d = holder.get("dir")
        if not d or not os.path.isdir(d):
            import glob

            dirs = sorted(glob.glob(os.path.join(ROOT, "recordings", "*")),
                          key=os.path.getmtime, reverse=True)
            dirs = [x for x in dirs if os.path.isdir(x)]
            if not dirs:
                win.set_status("还没有任何录音", "#fbbf24")
                return
            d = dirs[0]
        PlayerDialog(win, d).show()

    act_player.triggered.connect(_open_player)
    act_history.triggered.connect(lambda: HistoryDialog(win).show())
    act_quit.triggered.connect(app.quit)
    tray.activated.connect(
        lambda reason: win.setVisible(not win.isVisible())
        if reason == QSystemTrayIcon.Trigger
        else None
    )
    app.aboutToQuit.connect(tray.hide)

    def on_audio(audio: np.ndarray):
        rms = float(np.sqrt(np.mean(np.square(audio, dtype=np.float32)))) + 1e-9
        db = 20.0 * np.log10(rms)
        bridge.level.emit(max(0.0, min(1.0, (db + 55.0) / 40.0)))
        if session is not None:
            session.write_audio(audio)
        piece = seg_holder["seg"].feed(audio)
        state["pos"] = state.get("pos", 0.0) + len(audio) / SR
        if piece is not None and len(piece) > SR // 5:
            ctx = state.get("ctx")
            ctx_n = 0 if ctx is None else len(ctx)
            feed_len = (ctx_n + len(piece)) / SR
            window_start = max(0.0, state["pos"] - feed_len)
            skip = max(0.0, state.get("emitted", 0.0) - window_start)
            rec.submit(piece, ctx, skip)
            if isinstance(state.get("draft"), SenseVoiceDraftStreamer):
                state["draft"].reset()
            state["ctx"] = piece[-SR * 3:].copy()
            state["emitted"] = state["pos"]
        ds = state.get("draft")
        if ds is not None:
            try:
                ds.feed(audio)
            except Exception as exc:
                _log(f"草稿异常 {exc.__class__.__name__}: {exc}")
                try:
                    ds.reset()
                except Exception:
                    pass
        spk = bool(getattr(seg_holder["seg"], "speaking", False))
        if spk != state.get("speaking"):
            state["speaking"] = spk
            bridge.speaking.emit(spk)

        # 记录最近一次听到声音的时间，判断交给看门狗定时器
        if db > -60.0:
            state["last_loud"] = time.time()

    def _confirm_quit() -> bool:
        if not state["recording"]:
            return True
        box = QMessageBox(win)
        box.setWindowTitle("正在录音")
        box.setText("还在录音，确定退出吗？")
        b_save = box.addButton("结束并保存", QMessageBox.AcceptRole)
        b_drop = box.addButton("丢弃这次", QMessageBox.DestructiveRole)
        box.addButton("取消", QMessageBox.RejectRole)
        _modal(box)
        hit = box.clickedButton()
        if hit is b_save:
            _stop_rec(False)
            return True
        if hit is b_drop:
            _stop_rec(True)
            return True
        return False

    win.before_close = _confirm_quit

    def _on_feed_done():
        if state.get("auto_test"):
            _stop_rec(False)
        else:
            app.quit()

    bridge.feed_done.connect(_on_feed_done)

    if args.test_loop:
        import soundcard as sc

        try:
            spk = sc.default_speaker()
            print("默认扬声器:", spk.name, flush=True)
            mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
            print("环回设备:", mic.name if mic else "拿不到", flush=True)
            chunks = []
            with mic.recorder(samplerate=SR, channels=1, blocksize=1600) as r:
                for _ in range(50):
                    d = r.record(numframes=1600)
                    if d is not None and len(d):
                        chunks.append(d[:, 0].copy())
            if chunks:
                a = np.concatenate(chunks)
                rms = float(np.sqrt(np.mean(a.astype(np.float32) ** 2)))
                peak = float(np.max(np.abs(a)))
                print(f"采到 {len(a)/SR:.1f}s  RMS={rms:.4f}  峰值={peak:.3f}", flush=True)
                print("判定:", "有声音" if rms > 0.01 else "几乎静音（电脑可能没在放声音）", flush=True)
            else:
                print("一个样本都没采到", flush=True)
        except Exception as exc:
            import traceback

            traceback.print_exc()
            print("失败:", exc.__class__.__name__, exc, flush=True)
        return 0

    if args.file:
        state["auto_test"] = bool(args.auto_test)
        audio = decode_audio(args.file, sampling_rate=SR)
        win.set_status(f"文件模式：{os.path.basename(args.file)}")
        if args.auto_test:
            _start_rec()
        threading.Thread(
            target=_feed_file, args=(audio, on_audio, rec, tr, bridge, win), daemon=True
        ).start()
    else:
        win.set_status("准备就绪 · 点「开始」", "#94a3b8")

    return app.exec()


def _feed_file(audio, on_audio, rec, tr, bridge, win):
    step = BLOCK
    for i in range(0, len(audio), step):
        on_audio(audio[i: i + step])
        time.sleep(0.02)
    for _ in range(8):
        on_audio(np.zeros(step, dtype=np.float32))
        time.sleep(0.02)

    # 等模型加载 + 两个队列排空，最多 180 秒
    deadline = time.time() + 180
    while time.time() < deadline:
        if rec.ready and rec.jobs.empty() and tr.jobs.empty():
            time.sleep(2.0)
            break
        time.sleep(0.3)

    win.set_status("测试结束")
    print("done", flush=True)
    bridge.feed_done.emit()


if __name__ == "__main__":
    raise SystemExit(main())
