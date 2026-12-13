#!/usr/bin/env python3
"""数据集探查工具：下载完之后，先看清楚里面有什么

解决的问题：公开数据集的格式五花八门（pickle / MATLAB / BIDS 目录 / zip），
下载完打开是乱码，不知道自己下对了没有。

本工具不解析全部数据，只做三件事：
    ① 这个文件夹 / 文件里都有什么
    ② 如果认识这种格式，把结构直接打出来（变量名、形状、类型）
    ③ 如果不认识，告诉你该用什么工具打开

纯标准库实现，不需要 numpy / scipy，任何 Python 3.10+ 都能跑。
理由：本机环境常常是裸的，为了"看一眼结构"去装 200MB 的科学计算栈不划算。

关键技术点：DEAP 的 .dat 是 pickle 存出来的 numpy 数组，
    没有 numpy 就反序列化不了。本工具用一个自定义 Unpickler **拦截** numpy 的
    构造过程，只记录 shape 与 dtype，不真正构造数组 —— 所以既不需要 numpy，
    也比真正加载 100MB 数组更快。

用法：
    python3 inspect_dataset.py ~/Downloads/data_preprocessed_python
    python3 inspect_dataset.py data_preprocessed_python/s01.dat
    python3 inspect_dataset.py ~/data/nm000177 --bids
    python3 inspect_dataset.py DREAMER.mat
    python3 inspect_dataset.py DEAP.zip
"""

from __future__ import annotations

import argparse
import json
import pickle
import struct
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

# ============================================================================
# 常量表
# ============================================================================

# MATLAB miMATRIX 的 class 编号 → 名字
MAT_CLASS = {
    1: "cell", 2: "struct", 3: "object", 4: "char", 5: "sparse",
    6: "double", 7: "single", 8: "int8", 9: "uint8",
    10: "int16", 11: "uint16", 12: "int32", 13: "uint32",
    14: "int64", 15: "uint64", 16: "function", 17: "opaque", 18: "logical",
}

# 常见扩展名 → 格式说明
EXT_HINT = {
    ".dat": "DEAP 用的是 pickle 存的；其他数据集可能是二进制",
    ".mat": "MATLAB 数据文件",
    ".pkl": "Python pickle",
    ".csv": "逗号分隔的表格",
    ".tsv": "制表符分隔的表格（BIDS 的 participants.tsv 就是）",
    ".json": "文本配置（BIDS 里放采样率、通道名）",
    ".edf": "欧洲数据格式（脑电通用），用 MNE-Python 读",
    ".gdf": "通用数据格式（Kumar2024 用的），用 MNE-Python 读",
    ".set": "EEGLAB 格式（配一个同名 .fdt），用 MNE-Python 读",
    ".fdt": "EEGLAB 的数据本体，要和 .set 配对",
    ".vhdr": "BrainVision 格式，用 MNE-Python 读",
    ".bdf": "BioSemi 格式，用 MNE-Python 读",
    ".fif": "MNE 自己的格式，用 MNE-Python 读",
    ".txt": "纯文本，通常是说明文档",
    ".md": "Markdown 说明文档",
    ".pdf": "论文或说明文档",
    ".zip": "压缩包",
    ".gz": "压缩包",
    ".7z": "压缩包",
    ".rar": "压缩包",
    ".xlsx": "Excel 表格",
    ".npy": "numpy 数组（需要 numpy 才能读）",
}

# 这些是文本类，可以直接打开看（表格单独处理，见下面）
TEXT_EXT = {".txt", ".md", ".json", ".yml", ".yaml", ".bidsignore", ".gitattributes", ".tsv.txt"}

# 表格类：按行列展示
TABLE_EXT = {".csv", ".tsv"}

# 这些是脑电专用格式，本工具不解析，只给建议
EEG_EXT = {".edf", ".gdf", ".set", ".fdt", ".vhdr", ".vmrk", ".eeg", ".bdf", ".cnt", ".fif"}


# ============================================================================
# 小工具
# ============================================================================

def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def head_bytes(path: Path, n: int = 512) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except Exception:
        return b""


def detect_format(path: Path) -> str:
    """按魔数 + 扩展名猜格式。魔数优先，扩展名兜底。"""
    h = head_bytes(path, 256)
    ext = path.suffix.lower()

    if h[:4] == b"PK\x03\x04":
        return "zip"
    if h[:2] == b"\x1f\x8b":
        return "gzip"
    if h[:8] == b"\x89HDF\r\n\x1a\n":
        return "matlab-v73-hdf5"
    if h[:4] == b"7z\xbc\xaf":
        return "7z"
    if h[:6] == b"Rar!\x1a\x07":
        return "rar"
    if h[:2] == b"\x80\x02" or h[:2] == b"\x80\x03" or h[:2] == b"\x80\x04" or h[:2] == b"\x80\x05":
        return "pickle"
    if h[:1] in (b"(", b"c", b"]", b"}", b"p", b"U", b"V", b"("):
        # 协议 0/1 的 pickle 开头；但太容易误判，只对 .dat/.pkl 采用
        if ext in (".dat", ".pkl", ".pickle"):
            return "pickle"
    if h[:8] == b"0       ":
        return "edf"
    if h[:3] == b"GDF":
        return "gdf"
    if h[:8] == b"\x93NUMPY\x01\x00":
        return "npy"
    if b"MATLAB 5.0 MAT-file" in h:
        return "matlab-v5"
    if len(h) > 262 and h[257:262] == b"ustar":
        return "tar"
    if ext in TABLE_EXT:
        return "csv"
    if h[:4] == b"\x0d\x0a\x1a\x0a":
        return "text"
    if ext in TEXT_EXT:
        return "text"
    if ext in (".dat", ".bin"):
        return "unknown-binary"
    return "unknown"


# ============================================================================
# numpy 拦截：不装 numpy 也能读出数组的形状
# ============================================================================
#
# numpy 数组被 pickle 时，序列化成这样一个调用：
#     numpy.core.multiarray._reconstruct(numpy.ndarray, (0,), b'b')
# 后面跟一个 state 元组：(version, shape, dtype, is_fortran, raw_data)
#
# 所以只要在反序列化时把 numpy 的构造函数替换成占位对象，
# 就能在 state 里拿到**真实的 shape 与 dtype**，而不必真的构造数组。

class ArrayStub:
    """代替 numpy.ndarray，只保留形状与类型。"""

    def __init__(self, *args, **kwargs) -> None:
        self.shape: tuple = ()
        self.dtype: str = "?"
        self.nbytes: int | None = None

    def __setstate__(self, state) -> None:
        try:
            # numpy 的 state = (version, shape, dtype, is_fortran, data)
            if isinstance(state, tuple) and len(state) >= 3:
                self.shape = tuple(int(x) for x in state[1])
                self.dtype = str(state[2])
                if len(state) >= 5 and isinstance(state[4], (bytes, bytearray)):
                    self.nbytes = len(state[4])
        except Exception:
            pass

    def __repr__(self) -> str:
        size = f"  ≈{human_size(self.nbytes)}" if self.nbytes else ""
        return f"array  shape={self.shape}  dtype={self.dtype}{size}"


class DtypeStub:
    def __init__(self, descr=None, *args, **kwargs) -> None:
        self.descr = descr

    def __str__(self) -> str:
        return str(self.descr)


class ScalarStub:
    def __init__(self, *args, **kwargs) -> None:
        pass


def _numpy_placeholder(*args, **kwargs):
    return None


class SafeUnpickler(pickle.Unpickler):
    """遇到 numpy 就换成占位对象，其余正常加载。"""

    NUMPY_SKIP = {
        "_reconstruct": "array",
        "ndarray": "ndarray",
        "dtype": "dtype",
        "scalar": "scalar",
        "matrix": "array",
    }

    def find_class(self, module: str, name: str):
        root = (module or "").split(".")[0]
        if root in ("numpy", "numpy_dtype", "_numpy"):
            kind = self.NUMPY_SKIP.get(name)
            if kind == "array" and name == "_reconstruct":
                return lambda *a, **k: ArrayStub()
            if kind == "ndarray" or kind == "array":
                return ArrayStub
            if kind == "dtype":
                return DtypeStub
            if kind == "scalar":
                return ScalarStub
            # 其他 numpy 内部的辅助调用，一律吞掉，避免解析中断
            return _numpy_placeholder
        return super().find_class(module, name)


def describe_object(obj, depth: int = 0, max_depth: int = 3,
                    max_items: int = 12, indent: str = "") -> list[str]:
    """把反序列化出来的对象讲成人能看懂的样子。"""
    lines: list[str] = []
    pad = "  " * depth

    if isinstance(obj, ArrayStub):
        lines.append(f"{pad}{obj!r}")
        return lines

    if isinstance(obj, dict):
        keys = list(obj.keys())
        lines.append(f"{pad}dict（{len(keys)} 个键）")
        if depth >= max_depth:
            lines.append(f"{pad}  …（层级过深，已折叠）")
            return lines
        for i, k in enumerate(keys):
            if i >= max_items:
                lines.append(f"{pad}  …（还有 {len(keys) - max_items} 个键）")
                break
            v = obj[k]
            if isinstance(v, (dict, list, tuple)):
                lines.append(f"{pad}  ├─ {k!r}:")
                lines.extend(describe_object(v, depth + 2, max_depth, max_items))
            else:
                lines.append(f"{pad}  ├─ {k!r}: {v!r}")
        return lines

    if isinstance(obj, (list, tuple)):
        kind = "list" if isinstance(obj, list) else "tuple"
        lines.append(f"{pad}{kind}（{len(obj)} 项）")
        if depth >= max_depth:
            lines.append(f"{pad}  …（层级过深，已折叠）")
            return lines
        for i, v in enumerate(obj[:max_items]):
            if isinstance(v, (dict, list, tuple)):
                lines.append(f"{pad}  ├─ [{i}]:")
                lines.extend(describe_object(v, depth + 2, max_depth, max_items))
            else:
                lines.append(f"{pad}  ├─ [{i}]: {v!r}")
        if len(obj) > max_items:
            lines.append(f"{pad}  …（还有 {len(obj) - max_items} 项）")
        return lines

    lines.append(f"{pad}{obj!r}")
    return lines


def explain_structure(obj) -> list[str]:
    """少量启发式解读：认出常见数据集就直说，认出不来就返回空。"""
    notes: list[str] = []
    if isinstance(obj, dict):
        keys = set(obj.keys())
        # DEAP 的特征：同时有 data 和 labels
        if {"data", "labels"} <= keys:
            d, l = obj.get("data"), obj.get("labels")
            if isinstance(d, ArrayStub) and isinstance(l, ArrayStub):
                notes.append("这看起来是 DEAP 的单个被试文件（pickle 格式）")
                if len(d.shape) == 3:
                    notes.append(f"  data  形状 {d.shape} = 试次 × 通道 × 采样点")
                    if d.shape[1] == 40:
                        notes.append("  注意：40 个通道里【前 32 个是 EEG，后 8 个是外周信号】，"
                                     "做脑电只取前 32 导")
                    if d.shape[2] == 8064:
                        notes.append("  注意：8064 点 = 63 秒 × 128 Hz，其中【前 3 秒是基线】，"
                                     "剪掉才是 60 秒有效数据")
                if len(l.shape) == 2 and l.shape[1] == 4:
                    notes.append("  labels 四列依次是：效价 / 唤醒 / 支配 / 喜好，取值 1–9（连续分，需自己切二分类）")
    return notes


def probe_pickle(path: Path, full: bool = False) -> None:
    size = path.stat().st_size
    print(f"  格式      : Python pickle（Python 序列化格式）")
    print(f"  体积      : {human_size(size)}")
    if size > 200 * 1024 * 1024:
        print(f"  [!] 文件较大，解析可能需要十几秒")

    try:
        with open(path, "rb") as f:
            if full:
                obj = pickle.load(f, encoding="latin1")
            else:
                obj = SafeUnpickler(f, encoding="latin1").load()
    except ModuleNotFoundError as exc:
        print(f"  [×] 反序列化失败：缺少模块 {exc.name}")
        print(f"      这说明文件里存了这个模块的对象。装上它再试，或用 --full 配合已装环境。")
        return
    except Exception as exc:
        print(f"  [×] 反序列化失败：{type(exc).__name__}: {exc}")
        print(f"      可能不是 pickle，或文件不完整（下载中断过？比对一下体积）")
        return

    print()
    print("  —— 里面的结构 ——")
    for line in describe_object(obj):
        print("  " + line)

    if not full:
        stub_count = _count_stubs(obj)
        if stub_count:
            print()
            print(f"  [i] 其中有 {stub_count} 个数组只显示了形状，没有真正加载数据（省内存）。")
            print(f"      要真正把它当数组用，需要装 numpy：pip install numpy")

    notes = explain_structure(obj)
    if notes:
        print()
        print("  —— 结构识别 ——")
        for n in notes:
            print("  " + n)


def _count_stubs(obj, depth: int = 0) -> int:
    if depth > 4:
        return 0
    if isinstance(obj, ArrayStub):
        return 1
    if isinstance(obj, dict):
        return sum(_count_stubs(v, depth + 1) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return sum(_count_stubs(v, depth + 1) for v in obj)
    return 0


# ============================================================================
# MATLAB 解析（v5 直接读；v7.3 是 HDF5，只能识别）
# ============================================================================

def _read_tag(buf: bytes, pos: int):
    """读一个 MATLAB 数据元素标签，返回 (type, size, data_pos, next_pos)。

    MATLAB 有一种"小数据元素格式"：当数据不超过 4 字节时，
    标签只占 4 字节，高 16 位存长度、低 16 位存类型。
    """
    if pos + 8 > len(buf):
        return 0, 0, pos, len(buf)
    t, s = struct.unpack_from("<II", buf, pos)
    if t & 0xFFFF0000:          # 小数据元素格式
        return t & 0xFFFF, t >> 16, pos + 4, pos + 8
    return t, s, pos + 8, pos + 8 + s


def _parse_mat_element(buf: bytes, pos: int, end: int,
                       depth: int, max_depth: int):
    """读一个元素。返回 (解析结果或 None, 下一个位置)。"""
    if pos + 8 > end:
        return None, end
    typ, size, dpos, nxt = _read_tag(buf, pos)

    if typ == 15:               # miCOMPRESSED：zlib 压缩，解压后递归
        try:
            sub = zlib.decompress(buf[dpos:dpos + size])
        except Exception:
            return None, nxt
        info, _ = _parse_mat_element(sub, 0, len(sub), depth, max_depth)
        return info, nxt

    if typ != 14:               # 不是 miMATRIX（纯数值数据等），跳过
        return None, nxt

    return _parse_mi_matrix(buf, dpos, dpos + size, depth, max_depth), nxt


def _parse_mi_matrix(buf: bytes, pos: int, end: int,
                     depth: int, max_depth: int) -> dict:
    """解析一个 miMATRIX：拿 类(class) / 形状(dimensions) / 名字(name) / 字段。"""
    info: dict = {"class": 0, "shape": (), "name": "", "fields": []}

    # ① array flags：低 8 位是类型编号
    if pos + 8 <= end:
        typ, size, dpos, nxt = _read_tag(buf, pos)
        if typ == 6 and size >= 4:          # miUINT32
            flags = struct.unpack_from("<I", buf, dpos)[0]
            info["class"] = flags & 0xFF
        pos = nxt

    # ② dimensions：每个 4 字节的 int32
    if pos + 8 <= end:
        typ, size, dpos, nxt = _read_tag(buf, pos)
        if typ == 5 and size >= 4:          # miINT32
            nd = min(size // 4, 8)
            info["shape"] = tuple(struct.unpack_from(f"<{nd}i", buf, dpos))
        pos = nxt

    # ③ name：变量名
    if pos + 8 <= end:
        typ, size, dpos, nxt = _read_tag(buf, pos)
        if typ == 1 and size:               # miINT8
            info["name"] = buf[dpos:dpos + size].decode("latin1", "replace")
        pos = nxt

    # ④ struct：把字段名和字段值读出来（这是最有用的一层）
    if info["class"] == 2 and depth < max_depth and pos + 8 <= end:
        typ, size, dpos, nxt = _read_tag(buf, pos)
        if typ == 5 and size >= 4:          # field name length
            flen = struct.unpack_from("<i", buf, dpos)[0]
            pos = nxt
            if pos + 8 <= end:
                typ2, size2, dpos2, nxt2 = _read_tag(buf, pos)
                if typ2 == 1 and flen > 0 and size2:
                    raw = buf[dpos2:dpos2 + size2]
                    nfield = size2 // flen
                    names = [
                        raw[i * flen:(i + 1) * flen].split(b"\x00")[0].decode("latin1", "replace")
                        for i in range(nfield)
                    ]
                    pos = nxt2
                    for i, nm in enumerate(names):
                        if i >= 12 or pos + 8 > end:
                            break
                        sub, pos = _parse_mat_element(buf, pos, end, depth + 1, max_depth)
                        info["fields"].append((nm, sub))
    return info


def _fmt_mat_tree(info: dict, depth: int = 0, max_depth: int = 3,
                  max_lines: int = 60) -> list[str]:
    lines: list[str] = []
    pad = "  " * depth
    cls = MAT_CLASS.get(info.get("class", 0), f"class{info.get('class')}")
    shape = "×".join(str(x) for x in info.get("shape", ())) or "?"
    name = info.get("name") or "(顶层变量)"
    lines.append(f"{pad}{name}   [{cls}  {shape}]")

    if depth >= max_depth or not info.get("fields"):
        return lines
    for nm, sub in info["fields"]:
        if len(lines) > max_lines:
            lines.append(f"{pad}  …（内容较多，已截断）")
            break
        if sub is None:
            lines.append(f"{pad}  ├─ {nm}: （数值数据，跳过）")
        else:
            sub_lines = _fmt_mat_tree(sub, depth + 2, max_depth, max_lines)
            lines.append(f"{pad}  ├─ {nm}:")
            lines.extend(sub_lines)
    return lines


def probe_matlab(path: Path, fmt: str) -> None:
    if fmt == "matlab-v73-hdf5":
        print(f"  格式      : MATLAB v7.3（内部是 HDF5）")
        print(f"  体积      : {human_size(path.stat().st_size)}")
        print()
        print("  [i] v7.3 是 HDF5 容器，本工具不解析。两种打开方式：")
        print("      · pip install h5py  然后  import h5py; f = h5py.File('...','r')")
        print("      · 或直接装 scipy：scipy.io.loadmat 对 v7.3 无效，v7.3 必须 h5py")
        return

    print(f"  格式      : MATLAB v5 格式")
    print(f"  体积      : {human_size(path.stat().st_size)}")
    try:
        raw = path.read_bytes()
    except Exception as exc:
        print(f"  [×] 读取失败：{exc}")
        return

    print()
    print("  —— 里面的变量 ——")
    pos, end, found = 128, len(raw), 0
    try:
        while pos + 8 <= end and found < 20:
            info, nxt = _parse_mat_element(raw, pos, end, 0, 2)
            if nxt <= pos:
                break
            pos = nxt
            if info:
                found += 1
                for line in _fmt_mat_tree(info):
                    print("  " + line)
    except Exception as exc:
        print(f"  [!] 解析中断：{type(exc).__name__}: {exc}")
        print("      这是简化解析器，遇到复杂结构可能停在中途。已解析出的部分仍然有效。")

    if not found:
        print("  （没读到变量。可能是压缩格式或结构较特殊）")
        print("  建议直接用 scipy 打开：")
        print("      pip install scipy")
        print("      python3 -c \"from scipy.io import loadmat; d = loadmat('文件路径'); print(d.keys())\"")

    # 字段名启发式：认出 DREAMER
    all_field_names = _collect_field_names(raw)
    hint = {"stimuli", "baseline"} & all_field_names
    if all_field_names & {"EEG", "ECG"} or hint:
        print()
        print("  —— 结构识别 ——")
        print("  这看起来是 DREAMER 数据集（字段里有 EEG / ECG / stimuli / baseline）")
        print("  提醒：DREAMER 的自评分是【1–5 分】，DEAP 是 1–9 分 —— 两套数据的阈值不能混用")


def _collect_field_names(raw: bytes) -> set:
    """粗粒度地把 .mat 里出现过的字段名抓出来（用于启发式判断）。"""
    names: set = set()
    needles = [b"EEG", b"ECG", b"stimuli", b"baseline", b"Data", b"valence",
               b"arousal", b"dominance", b"subject", b"label"]
    for nd in needles:
        if nd in raw:
            names.add(nd.decode())
    return names


# ============================================================================
# 其他格式
# ============================================================================

def probe_csv(path: Path, max_rows: int = 5) -> None:
    print(f"  格式      : 表格文本（{path.suffix}）")
    print(f"  体积      : {human_size(path.stat().st_size)}")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = []
            for i, line in enumerate(f):
                lines.append(line.rstrip("\n"))
                if i >= max_rows:
                    break
    except Exception as exc:
        print(f"  [×] 读取失败：{exc}")
        return
    if not lines:
        print("  （空文件）")
        return
    sep = "\t" if path.suffix.lower() == ".tsv" else ","
    ncol = len(lines[0].split(sep))
    print(f"  列数      : {ncol}")
    print()
    print("  —— 前几行 ——")
    for i, line in enumerate(lines):
        mark = "表头" if i == 0 else f"第{i}行"
        shown = line if len(line) < 160 else line[:160] + " …"
        print(f"  [{mark}] {shown}")
    print()
    print(f"  [i] 行数用这个数：wc -l '{path.name}'")

    # 从列名猜一下这是什么样的表（对"特征表"特别有用）
    header = lines[0].lower()
    marks: list[str] = []
    for key, note in (("alpha", "α 波功率特征"), ("beta", "β 波功率特征"),
                      ("theta", "θ 波功率特征"), ("gamma", "γ 波功率特征"),
                      ("valence", "效价标签"), ("arousal", "唤醒标签"),
                      ("label", "标签列"), ("subject", "被试编号"),
                      ("trial", "试次编号"), ("participant", "被试编号")):
        if key in header:
            marks.append(note)
    if marks:
        uniq = list(dict.fromkeys(marks))
        print(f"  [i] 从列名看，这像是一张【特征表】：{'、'.join(uniq)}")
        if any(m.startswith(("效价", "唤醒", "标签")) for m in uniq):
            print(f"      → 有标签列，说明可以直接用来算准确率")


def probe_zip(path: Path, limit: int = 30) -> None:
    print(f"  格式      : zip 压缩包")
    print(f"  体积      : {human_size(path.stat().st_size)}")
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            total = sum(i.file_size for i in infos)
            print(f"  内含      : {len(infos)} 个文件，解压后约 {human_size(total)}")
            print()
            print("  —— 前若干个 ——")
            for i in infos[:limit]:
                flag = "/" if i.is_dir() else " "
                print(f"  {human_size(i.file_size):>10}  {i.filename}")
            if len(infos) > limit:
                print(f"  …（还有 {len(infos) - limit} 个）")
    except Exception as exc:
        print(f"  [×] 打开失败：{exc}")


def probe_tar(path: Path, limit: int = 30) -> None:
    print(f"  格式      : tar 压缩包")
    print(f"  体积      : {human_size(path.stat().st_size)}")
    try:
        with tarfile.open(path) as t:
            members = t.getmembers()
            print(f"  内含      : {len(members)} 个条目")
            print()
            for m in members[:limit]:
                print(f"  {human_size(m.size):>10}  {m.name}")
            if len(members) > limit:
                print(f"  …（还有 {len(members) - limit} 个）")
    except Exception as exc:
        print(f"  [×] 打开失败：{exc}")


def probe_text(path: Path, limit: int = 25) -> None:
    print(f"  格式      : 文本")
    print(f"  体积      : {human_size(path.stat().st_size)}")
    print()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= limit:
                    print("  …（后面还有内容）")
                    break
                print("  " + line.rstrip("\n")[:200])
    except Exception as exc:
        print(f"  [×] 读取失败：{exc}")


def probe_unknown(path: Path, fmt: str) -> None:
    h = head_bytes(path, 32)
    ext = path.suffix.lower()
    known_hint = EXT_HINT.get(ext)
    if fmt == "unknown-binary" or known_hint:
        print(f"  格式      : 本工具不解析这种（扩展名 {path.suffix or '无'}）")
    else:
        print(f"  格式      : 未能识别（扩展名 {path.suffix or '无'}）")
    print(f"  体积      : {human_size(path.stat().st_size)}")
    print(f"  文件头    : {' '.join(f'{b:02x}' for b in h[:16])}")
    if known_hint:
        print(f"  扩展名提示: {known_hint}")
    if ext in EEG_EXT:
        print()
        print("  [i] 这是脑电专用格式，本工具不解析。用 MNE-Python 打开：")
        print("      pip install mne")
        print(f"      python3 -c \"import mne; raw = mne.io.read_raw('{path.name}', preload=False); "
              f"print(raw.info)\"")
        print("      注意：.set 需要同目录下有同名的 .fdt；.vhdr 需要同名的 .eeg 和 .vmrk")


# ============================================================================
# 目录扫描
# ============================================================================

def scan_dir(root: Path, show_files: int = 15) -> None:
    groups: dict[str, dict] = {}
    total_files = 0
    total_size = 0

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        total_files += 1
        try:
            sz = p.stat().st_size
        except Exception:
            sz = 0
        total_size += sz
        ext = p.suffix.lower() or "(无扩展名)"
        g = groups.setdefault(ext, {"n": 0, "size": 0, "samples": []})
        g["n"] += 1
        g["size"] += sz
        if len(g["samples"]) < 3:
            g["samples"].append(p.name)

    print(f"  文件总数  : {total_files}")
    print(f"  总体积    : {human_size(total_size)}")
    print()
    print("  —— 按类型分组 ——")
    for ext, g in sorted(groups.items(), key=lambda kv: -kv[1]["size"]):
        hint = EXT_HINT.get(ext, "")
        hint = f"   ← {hint}" if hint else ""
        print(f"  {ext:<14} {g['n']:>5} 个   {human_size(g['size']):>10}{hint}")
        for s in g["samples"]:
            print(f"      · {s}")
        if g["n"] > len(g["samples"]):
            print(f"      …（还有 {g['n'] - len(g['samples'])} 个同类文件）")

    # 三件套检查
    exts = set(groups.keys())
    has_signal = bool(exts & ({".dat", ".mat", ".csv", ".edf", ".gdf", ".set", ".fdt",
                               ".vhdr", ".bdf", ".fif", ".npy", ".npz"}))
    has_label = bool(exts & {".mat", ".csv", ".tsv", ".txt", ".json"})
    has_doc = bool(exts & {".txt", ".md", ".pdf", ".json"})

    print()
    print("  —— 三件套检查 ——")
    print(f"  {'✓' if has_signal else '×'} 信号数据文件")
    print(f"  {'✓' if has_label else '?'} 可能的标签文件（需要打开确认，有的数据集标签内嵌在信号文件里）")
    print(f"  {'✓' if has_doc else '×'} 说明文档（readme / 论文 PDF）")
    if not has_doc:
        print("      [!] 没看到说明文档。必须去数据集官网找 readme 或论文，"
              "否则你不知道通道顺序和基线位置")


def scan_bids(root: Path) -> None:
    print("  —— BIDS 结构检查 ——")
    desc = root / "dataset_description.json"
    if desc.exists():
        try:
            meta = json.loads(desc.read_text(encoding="utf-8"))
            for k in ("Name", "BIDSVersion", "License", "DatasetDOI"):
                if k in meta:
                    print(f"  {k:<14}: {meta[k]}")
        except Exception as exc:
            print(f"  [!] dataset_description.json 读取失败：{exc}")
    else:
        print("  [!] 没找到 dataset_description.json —— 可能不是 BIDS 数据集根目录")

    parts = root / "participants.tsv"
    if parts.exists():
        try:
            with open(parts, encoding="utf-8", errors="replace") as f:
                rows = [ln for ln in f if ln.strip()]
            print(f"  participants  : {max(len(rows) - 1, 0)} 位被试（含表头共 {len(rows)} 行）")
            if rows:
                print(f"  表头          : {rows[0].strip()[:120]}")
        except Exception as exc:
            print(f"  [!] participants.tsv 读取失败：{exc}")

    subs = sorted([d for d in root.iterdir() if d.is_dir() and d.name.startswith("sub-")]) \
        if root.exists() else []
    if subs:
        print(f"  被试文件夹    : {len(subs)} 个（{subs[0].name} … {subs[-1].name}）")
        ses = sorted([d for d in subs[0].iterdir() if d.is_dir() and d.name.startswith("ses-")])
        if ses:
            print(f"  首位被试的次  : {len(ses)} 个 session（{', '.join(d.name for d in ses[:8])}）")
            print(f"  [i] 一个被试有多个 session → 这就是【纵向数据】，可用于跨次变化分析")
        else:
            print("  首位被试的次  : 无 session 分层（单次采集）")
    else:
        print("  [!] 没找到 sub-* 文件夹")


# ============================================================================
# 主流程
# ============================================================================

def inspect_file(path: Path, full: bool = False, max_rows: int = 5) -> None:
    print("=" * 74)
    print(f"文件：{path}")
    print("=" * 74)
    fmt = detect_format(path)
    print(f"  大小      : {human_size(path.stat().st_size)}")

    if fmt == "pickle":
        probe_pickle(path, full=full)
    elif fmt in ("matlab-v5", "matlab-v73-hdf5"):
        probe_matlab(path, fmt)
    elif fmt == "zip":
        probe_zip(path)
    elif fmt == "tar":
        probe_tar(path)
    elif fmt == "csv":
        probe_csv(path, max_rows=max_rows)
    elif fmt == "gzip":
        if path.name.lower().endswith(".tar.gz") or path.suffix.lower() == ".tgz":
            probe_tar(path)
        else:
            print(f"  格式      : gzip 压缩（单个文件）")
            print(f"  体积      : {human_size(path.stat().st_size)}")
            print(f"  [i] 解压：gunzip '{path.name}'")
    elif fmt == "text":
        probe_text(path)
    else:
        probe_unknown(path, fmt)
    print()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="数据集探查工具：下载完之后先看清楚里面有什么",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""例子：
  python3 inspect_dataset.py ~/Downloads/data_preprocessed_python
  python3 inspect_dataset.py data_preprocessed_python/s01.dat
  python3 inspect_dataset.py ~/data/nm000177 --bids
  python3 inspect_dataset.py DEAP.zip
""")
    ap.add_argument("path", help="要探查的文件或文件夹")
    ap.add_argument("--bids", action="store_true",
                    help="按 BIDS 结构分析（用于 OpenNeuro / NEMAR 下载的目录）")
    ap.add_argument("--full", action="store_true",
                    help="真正反序列化数组（需要装 numpy；不加则是拦截模式，只读形状）")
    ap.add_argument("--rows", type=int, default=5, help="表格显示前几行（默认 5）")
    args = ap.parse_args()

    p = Path(args.path).expanduser()
    if not p.exists():
        print(f"[×] 路径不存在：{p}")
        print("    提示：路径里有空格时要加引号；也可以把文件从访达直接拖进终端窗口。")
        return 1

    print()
    if p.is_dir():
        print("=" * 74)
        print(f"文件夹：{p}")
        print("=" * 74)
        scan_dir(p)
        if args.bids:
            print()
            scan_bids(p)
        print()
        print("  下一步：挑一个信号文件单独看结构 ——")
        print(f"      python3 inspect_dataset.py \"{p}/<文件名>\"")
        print()
        return 0

    inspect_file(p, full=args.full, max_rows=args.rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
