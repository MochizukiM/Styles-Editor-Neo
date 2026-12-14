# Copyright 2026 MochizukiM
#
# 本文件是 chrisgoringe/Styles-Editor 的衍生作品（derivative work）：
#   https://github.com/chrisgoringe/Styles-Editor
# 原作品以 Apache License 2.0 授权。本文件已整体重写（不是增量修改），
# 改动说明见仓库根目录的 NOTICE 文件。
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""样式编辑器（Style Editor Neo）—— 面向 styles.csv 的表格化编辑器。

从 chrisgoringe/Styles-Editor（作者已停止维护、仅支持 Gradio 3）移植到
Forge Neo / Forge Classic（Gradio 4，支持多个 styles 文件）。

与原版的差别：
  * 一次只编辑一个样式文件（顶部下拉框选择），不再把所有文件合并成一张表；
  * 支持 ``--styles-file`` 的多次指定与通配符，自定义存放路径同样有效；
  * 适配 Gradio 4（``gr.update()``、Dataframe 表头、``js=`` 钩子）；
  * Gradio 4 的表格是虚拟滚动的（DOM 里只有可见行），所以筛选放在服务端做：
    完整数据留在内存，筛选后按行号合并编辑结果，不会丢行；
  * 行操作（删除/复制）通过插件自己的 HTTP 队列 + 隐藏按钮完成，不依赖 Gradio 内部结构。
"""

import csv
import datetime
import fnmatch
import io
import json
import os
import re
import shutil
import threading
import time
from collections import Counter
from pathlib import Path

import gradio as gr
import pandas as pd
from fastapi import FastAPI
from pydantic import BaseModel

import modules.scripts as scripts
from modules import paths, script_callbacks, shared

EXT_TITLE = "样式编辑器"
API_PREFIX = "/styles-editor-neo"

# 表格列（同时也是 DataFrame 的列名）
SORT, NAME, PROMPT, NEG, NOTES = "排序", "名称", "正向提示词", "负向提示词", "备注"
HEADERS = [SORT, NAME, PROMPT, NEG, NOTES]
TEXT_COLUMNS = (NAME, PROMPT, NEG, NOTES)

# CSV 文件里的列名（格式不变，和 Forge 保持一致）
CSV_FIELDS = ["name", "prompt", "negative_prompt"]

FILTER_MODES = ["精确匹配", "忽略大小写", "正则"]

EXT_DIR = Path(scripts.basedir())

# 需要在 on_app_started 里访问的组件
UI: dict = {}

HELP_TEXT = """
双击单元格即可编辑，每次修改都会立刻写盘（旧版本会存成 `.bak`）。

* **排序** —— 显示顺序。勾选「自动排序」后改数字会重新排列；保存时按当前顺序写回文件。
* **名称** —— 样式名。同一文件内重名会自动在后面补 `x`。
* **正向提示词 / 负向提示词** —— 就是 styles.csv 里的 prompt / negative_prompt。
* **备注** —— 随便写，存在本插件目录的 `notes.json` 里，**不会**写进 CSV（Forge 看不到）。

**选中行**：在行上点右键，或 `Ctrl` / `⌘` + 左键点击（选中后整行变橙色）。
选中后按 `Delete` / `Backspace` 删除，按 `D` 复制。`Ctrl` / `⌘` + `C` 复制光标所在单元格的文字。

筛选由服务端完成，所以即使一次只渲染几十行，筛的也是整个文件。
"""


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def sort_frame(df: pd.DataFrame) -> pd.DataFrame:
    """按「排序」列排序；只要有一个值不是数字就原样返回。"""
    try:
        nums = pd.to_numeric(df[SORT], errors="coerce")
        if nums.isna().any():
            return df
        order = nums.sort_values(kind="stable").index
        return df.loc[order].reset_index(drop=True)
    except Exception:
        return df


def _safe_report(msg: str) -> None:
    try:
        from modules import errors

        errors.report(msg, exc_info=True)
    except Exception:
        print(f"[{EXT_TITLE}] {msg}")


class RowRef(BaseModel):
    name: str = ""


class OpRequest(BaseModel):
    op: str = ""
    rows: list[RowRef] = []
    value: str = ""


class OpQueue:
    """浏览器与 Gradio 回调之间的操作队列。"""

    lock = threading.Lock()
    items: list[OpRequest] = []

    @classmethod
    def push(cls, req: OpRequest) -> int:
        with cls.lock:
            cls.items.append(req)
            return len(cls.items)

    @classmethod
    def drain(cls) -> list[OpRequest]:
        with cls.lock:
            items, cls.items = cls.items, []
        return items


class Background:
    """每隔 ``interval`` 秒检查一次，只有被标记为待办时才执行。"""

    def __init__(self, method, interval: float) -> None:
        self.method = method
        self.interval = interval
        self._pending = False
        self._started = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(
            target=self._run, daemon=True, name="style-editor-backup"
        ).start()

    def set_pending(self) -> None:
        with self._lock:
            self._pending = True

    def _run(self) -> None:
        while True:
            due = False
            with self._lock:
                if self._pending:
                    self._pending = False
                    due = True
            if due:
                try:
                    self.method()
                except Exception:
                    _safe_report("样式编辑器：后台备份失败")
            time.sleep(self.interval)


# --------------------------------------------------------------------------- #
# 样式文件读写
# --------------------------------------------------------------------------- #
class Store:
    basedir = EXT_DIR
    backup_dir = EXT_DIR / "backups"
    notes_path = EXT_DIR / "notes.json"

    _notes: dict | None = None

    current_key: str = ""  # 当前编辑的文件（keys() 里的短名）
    full: pd.DataFrame | None = None  # 当前文件的全部行
    view_index: list[int] = []  # 屏幕上每一行在 full 里的位置
    filter_text: str = ""
    filter_mode: str = FILTER_MODES[0]

    # -- 配置 --------------------------------------------------------------- #
    @staticmethod
    def patterns() -> list[str]:
        pats = getattr(shared, "styles_filename", None)
        if not pats:
            pats = getattr(getattr(shared, "cmd_opts", None), "styles_file", None)
        if not pats:
            return []
        if isinstance(pats, (str, Path)):
            pats = [pats]

        out: list[str] = []
        for p in (str(p) for p in pats):
            if p not in out:
                out.append(p)

        # StyleDatabase 会把解析后的默认路径插进同一个列表，这里去掉被通配符覆盖的具体路径
        wildcards = [p for p in out if any(c in Path(p).name for c in "*?[")]
        keep: list[str] = []
        for p in out:
            name = Path(p).name
            if any(c in name for c in "*?["):
                keep.append(p)
                continue
            covered = False
            for w in wildcards:
                try:
                    same_dir = (
                        Store.resolve(Path(w).parent).resolve()
                        == Store.resolve(Path(p).parent).resolve()
                    )
                except Exception:
                    same_dir = False
                if same_dir and fnmatch.fnmatch(name.lower(), Path(w).name.lower()):
                    covered = True
                    break
            if not covered:
                keep.append(p)
        return keep or out

    @staticmethod
    def resolve(path) -> Path:
        p = Path(str(path))
        return p if p.is_absolute() else Path(paths.script_path) / p

    @classmethod
    def covered_by_config(cls, path: Path) -> bool:
        """Forge 会不会因为 --styles-file 而加载这个文件？"""
        target = cls.resolve(path).resolve()
        for pat in cls.patterns():
            p = cls.resolve(pat)
            folder, fname = p.parent, p.name
            if any(ch in fname for ch in "*?["):
                try:
                    if folder.resolve() != target.parent:
                        continue
                except Exception:
                    continue
                if fnmatch.fnmatch(target.name.lower(), fname.lower()):
                    return True
            else:
                try:
                    if p.resolve() == target:
                        return True
                except Exception:
                    continue
        return False

    # -- 文件发现 ----------------------------------------------------------- #
    @classmethod
    def files(cls) -> list[Path]:
        """Forge 当前认识的所有样式文件（按加载顺序）。"""
        db = getattr(shared, "prompt_styles", None)
        out: list[Path] = []
        default = None
        if db is not None:
            default = getattr(db, "default_path", None)
            for f in getattr(db, "all_styles_files", None) or []:
                p = Path(f)
                if p not in out:
                    out.append(p)
        if default:
            p = Path(default)
            if p not in out:
                out.insert(0, p)
        if not out:
            for pat in cls.patterns():
                p = cls.resolve(pat)
                if not any(ch in p.name for ch in "*?["):
                    if p not in out:
                        out.append(p)
        return out

    @classmethod
    def default_path(cls) -> Path:
        db = getattr(shared, "prompt_styles", None)
        d = getattr(db, "default_path", None) if db is not None else None
        if d:
            return Path(d)
        files = cls.files()
        if files:
            return files[0]
        return Path(paths.data_path) / "styles.csv"

    @classmethod
    def keys(cls) -> dict[str, Path]:
        """短名 -> 绝对路径。短名就是文件名，重名时退化为相对路径。"""
        files = cls.files()
        base = Path(paths.script_path)
        rel: dict[Path, str] = {}
        for f in files:
            try:
                rel[f] = Path(os.path.relpath(f, base)).as_posix()
            except Exception:
                rel[f] = str(f)
        seen = Counter(Path(r).name.lower() for r in rel.values())
        out: dict[str, Path] = {}
        for f, r in rel.items():
            name = Path(r).name
            out[name if seen[name.lower()] == 1 else r] = f
        return out

    @classmethod
    def key_for(cls, path: Path) -> str:
        for key, p in cls.keys().items():
            if Path(p) == Path(path):
                return key
        return Path(path).name

    @classmethod
    def path_for_key(cls, key: str) -> Path | None:
        key = (key or "").strip().replace("\\", "/")
        if not key:
            return None
        keys = cls.keys()
        if key in keys:
            return keys[key]
        low = key.lower()
        for k, v in keys.items():
            if k.lower() == low or Path(k).name.lower() == low:
                return v
        return None

    @classmethod
    def current_path(cls) -> Path | None:
        return cls.path_for_key(cls.current_key)

    # -- 读取 --------------------------------------------------------------- #
    @staticmethod
    def read(path: Path) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh, skipinitialspace=True)
                for row in reader:
                    clean = {}
                    for k, v in row.items():
                        if k is None:
                            continue
                        clean[k.strip()] = "" if v is None else v
                    name = clean.get("name", "").strip()
                    if not name or name.startswith("#"):
                        continue
                    prompt = clean.get("prompt") or clean.get("text") or ""
                    out.append((name, prompt, clean.get("negative_prompt", "")))
        except FileNotFoundError:
            pass
        except Exception:
            _safe_report(f"样式编辑器：读取 {path} 失败")
        return out

    @classmethod
    def notes(cls) -> dict:
        if cls._notes is None:
            try:
                cls._notes = json.loads(cls.notes_path.read_text(encoding="utf-8"))
                if not isinstance(cls._notes, dict):
                    cls._notes = {}
            except Exception:
                cls._notes = {}
        return cls._notes

    # -- 表格 <-> 磁盘 ------------------------------------------------------ #
    @staticmethod
    def normalise(df) -> pd.DataFrame:
        if df is None:
            return pd.DataFrame(columns=HEADERS)
        if not isinstance(df, pd.DataFrame):
            try:
                df = pd.DataFrame(df)
            except Exception:
                return pd.DataFrame(columns=HEADERS)
        df = df.copy()
        if list(df.columns) != HEADERS:
            if len(df.columns) == len(HEADERS):
                df.columns = HEADERS
            else:
                for col in HEADERS:
                    if col not in df.columns:
                        df[col] = ""
                df = df[HEADERS]
        df = df.fillna("")
        for col in HEADERS:
            df[col] = df[col].map(lambda v: "" if v is None else str(v))
        return df.reset_index(drop=True)

    @classmethod
    def reload(cls) -> pd.DataFrame:
        """从磁盘重新读取当前文件，并重建视图。"""
        keys = cls.keys()
        if not keys:
            cls.current_key = ""
            cls.full = pd.DataFrame(columns=HEADERS)
            return cls.refresh_view()
        if cls.current_key not in keys:
            cls.current_key = next(iter(keys))
        path = keys[cls.current_key]
        notes = cls.notes()
        rows: list[dict] = []
        for name, prompt, neg in cls.read(path):
            rows.append(
                {
                    SORT: str(len(rows) + 1),
                    NAME: name,
                    PROMPT: prompt,
                    NEG: neg,
                    NOTES: notes.get(f"{cls.current_key}::{name}", ""),
                }
            )
        cls.full = pd.DataFrame(rows, columns=HEADERS)
        return cls.refresh_view()

    @classmethod
    def is_filtered(cls) -> bool:
        return bool(cls.filter_text.strip())

    @classmethod
    def refresh_view(cls) -> pd.DataFrame:
        """按当前筛选条件，从 full 里算出屏幕上要显示的行。"""
        if cls.full is None:
            cls.full = pd.DataFrame(columns=HEADERS)
        text = cls.filter_text.strip()
        index = list(range(len(cls.full)))
        if text:
            mode = cls.filter_mode
            regex = None
            if mode == "正则":
                try:
                    regex = re.compile(text)
                except re.error:
                    regex = None
            needle = text.lower()
            keep: list[int] = []
            for i, rec in enumerate(cls.full.to_dict("records")):
                hay = [str(rec.get(c, "")) for c in TEXT_COLUMNS]
                if mode == "正则":
                    hit = bool(regex) and any(regex.search(h) for h in hay)
                elif mode == "忽略大小写":
                    hit = any(needle in h.lower() for h in hay)
                else:
                    hit = any(text in h for h in hay)
                if hit:
                    keep.append(i)
            index = keep
        cls.view_index = index
        if not index:
            return pd.DataFrame(columns=HEADERS)
        return cls.full.iloc[index].reset_index(drop=True)

    @classmethod
    def view(cls) -> pd.DataFrame:
        return cls.refresh_view()

    @classmethod
    def absorb(cls, view_df) -> str | None:
        """把（可能被筛选过的）表格里的修改合并回 full。"""
        view_df = cls.normalise(view_df)
        if cls.full is None or cls.full.empty:
            cls.full = view_df
            cls.view_index = list(range(len(view_df)))
            return None

        if len(view_df) == len(cls.full) and len(cls.view_index) == len(cls.full):
            cls.full = view_df
            cls.view_index = list(range(len(view_df)))
            return None

        if len(view_df) == len(cls.view_index):
            for pos, idx in enumerate(cls.view_index):
                cls.full.iloc[idx] = view_df.iloc[pos].values
            return None

        if len(view_df) > len(cls.view_index):
            extra = view_df.iloc[len(cls.view_index) :].reset_index(drop=True)
            base = len(cls.full)
            cls.full = pd.concat([cls.full, extra], ignore_index=True)
            cls.view_index = cls.view_index + list(range(base, base + len(extra)))
            return None

        return "行数发生变化，本次修改已忽略"

    # -- 写入 --------------------------------------------------------------- #
    @staticmethod
    def dedupe(records: list[dict]) -> list[dict]:
        used: set[str] = set()
        for rec in records:
            name = str(rec.get(NAME, "")).strip()
            if not name:
                continue
            new = name
            while new.lower() in used:
                new += "x"
            used.add(new.lower())
            rec[NAME] = new
        return records

    @classmethod
    def write(cls, path: Path, records: list[dict]) -> bool:
        rows = [
            (str(r.get(NAME, "")).strip(), str(r.get(PROMPT, "")), str(r.get(NEG, "")))
            for r in records
            if str(r.get(NAME, "")).strip()
        ]

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file():
            # 比较“解析后的内容”而不是字节，内容没变就不写盘、也不产生 .bak
            existing = cls.read(path)
            if len(existing) == len(rows) and all(a == b for a, b in zip(existing, rows)):
                return False
            try:
                shutil.copyfile(path, str(path) + ".bak")
            except Exception:
                pass

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(CSV_FIELDS)
        writer.writerows(rows)
        path.write_bytes(buf.getvalue().encode("utf-8-sig"))
        return True

    @classmethod
    def write_notes(cls, df: pd.DataFrame) -> None:
        notes = cls.notes()
        records = df.to_dict("records")
        prefix = cls.current_key
        live = {f"{prefix}::{r[NAME]}" for r in records}
        for key in list(notes):
            if key.startswith(prefix + "::") and key not in live:
                notes.pop(key, None)
        for rec in records:
            key = f"{prefix}::{rec[NAME]}"
            value = str(rec.get(NOTES, "")).strip()
            if value:
                notes[key] = value
        try:
            cls.notes_path.write_text(
                json.dumps(notes, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception:
            _safe_report("样式编辑器：写入 notes.json 失败")

    @classmethod
    def reload_db(cls) -> None:
        db = getattr(shared, "prompt_styles", None)
        if db is None:
            return
        try:
            db.reload()
        except Exception:
            _safe_report("样式编辑器：Forge 重新加载样式失败")

    @classmethod
    def save(cls, df) -> str:
        df = cls.normalise(df)
        path = cls.current_path()
        if path is None:
            return "**没有可写入的样式文件**"
        if df.empty and path.is_file() and len(cls.read(path)) > 0:
            return "**表格为空，已拒绝保存**（请用「重新载入」）"

        records = cls.dedupe(df.to_dict("records"))
        try:
            changed = cls.write(path, records)
        except Exception:
            _safe_report(f"样式编辑器：写入 {path} 失败")
            return f"**写入 {path.name} 失败**"

        cls.write_notes(df)
        cls.reload_db()
        return f"已保存 {path.name}" if changed else "无改动"

    # -- 其它 --------------------------------------------------------------- #
    @classmethod
    def describe(cls) -> str:
        pats = cls.patterns()
        lines = [
            "**来源：** "
            + (", ".join(f"`{p}`" for p in pats) if pats else "_（Forge 默认）_")
        ]
        for key, path in cls.keys().items():
            mark = " ←正在编辑" if key == cls.current_key else ""
            if Path(path).is_file():
                lines.append(f"- `{key}` — {len(cls.read(Path(path)))} 条{mark}")
            else:
                lines.append(f"- `{key}` — _文件不存在，保存时创建_{mark}")
        return "\n".join(lines)

    @classmethod
    def summary(cls) -> str:
        total = 0 if cls.full is None else len(cls.full)
        shown = len(cls.view_index)
        name = cls.current_key or "（无）"
        if cls.is_filtered():
            return (
                f"正在编辑 **`{name}`** · 显示 **{shown}** / {total} 条 · "
                f"筛选 `{cls.filter_text}`（{cls.filter_mode}）"
            )
        return f"正在编辑 **`{name}`** · 共 **{total}** 条"

    @classmethod
    def file_choices(cls) -> list[str]:
        return list(cls.keys().keys())

    @classmethod
    def list_backups(cls) -> list[str]:
        try:
            files = sorted(
                (p for p in cls.backup_dir.glob("*.csv") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except Exception:
            return []
        return [p.name for p in files]

    @classmethod
    def backup_now(cls) -> str:
        cls.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%y%m%d_%H%M")
        count = 0
        for path in cls.files():
            path = Path(path)
            if not path.is_file():
                continue
            key = cls.key_for(path).replace("/", "~").replace("\\", "~")
            dst = cls.backup_dir / f"{key}--{stamp}.csv"
            if dst.exists():
                continue
            try:
                shutil.copyfile(path, dst)
                count += 1
            except Exception:
                _safe_report(f"样式编辑器：备份 {path} 失败")
        try:
            old = sorted(
                (p for p in cls.backup_dir.glob("*.csv") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in old[60:]:
                p.unlink(missing_ok=True)
        except Exception:
            pass
        return f"已备份 {count} 个文件" if count else "没有需要备份的内容"

    @classmethod
    def restore(cls, name: str) -> str | None:
        src = cls.backup_dir / name
        if not src.is_file():
            return f"找不到备份 `{name}`"
        key = name.split("--")[0].replace("~", "/")
        target = cls.path_for_key(key) or cls.default_path()
        try:
            if Path(target).is_file():
                shutil.copyfile(target, str(target) + ".pre-restore.bak")
            shutil.copyfile(src, target)
        except Exception:
            _safe_report(f"样式编辑器：恢复 {name} 失败")
            return f"恢复 `{name}` 失败"
        cls.reload_db()
        return None


backup_task = Background(Store.backup_now, 600)


# --------------------------------------------------------------------------- #
# Gradio 回调
# --------------------------------------------------------------------------- #
def handle_input(df, autosort):
    if df is None:
        return gr.skip(), gr.skip()
    df = Store.normalise(df)
    # 服务端刷新表格时 gradio 也会触发 input 事件，这类要忽略，否则会重复保存
    try:
        current = Store.view()
        if df.shape == current.shape and df.equals(current):
            return gr.skip(), gr.skip()
    except Exception:
        pass
    note = Store.absorb(df)
    if autosort and Store.full is not None:
        Store.full = sort_frame(Store.full)
    status = Store.save(Store.full)
    backup_task.set_pending()
    if note:
        status += f" · {note}"
    return Store.refresh_view(), status


def handle_autosort(df, autosort):
    if df is None or not autosort:
        return gr.skip(), gr.skip()
    Store.absorb(df)
    Store.full = sort_frame(Store.full)
    status = Store.save(Store.full)
    backup_task.set_pending()
    return Store.refresh_view(), status


def handle_file_change(key):
    """切换正在编辑的样式文件。"""
    if key and key != Store.current_key:
        Store.current_key = key
        Store.filter_text = ""
        Store.filter_mode = FILTER_MODES[0]
    Store.reload()
    return (
        Store.view(),
        Store.summary(),
        Store.describe(),
        gr.update(value=Store.current_key),
        gr.update(value=""),
    )


def handle_filter(text, mode):
    Store.filter_text = text or ""
    Store.filter_mode = mode or FILTER_MODES[0]
    return Store.refresh_view(), Store.summary()


def handle_reload():
    Store.reload()
    return (
        Store.view(),
        Store.summary(),
        Store.describe(),
        gr.update(choices=Store.file_choices(), value=Store.current_key),
        gr.update(choices=Store.list_backups()),
    )


def handle_search_replace(search, replace, df):
    Store.absorb(df)
    if not search:
        return Store.refresh_view(), "没有填写要查找的内容"
    data = Store.full.copy()
    hits = 0
    for col in TEXT_COLUMNS:
        series = data[col].map(lambda v: "" if v is None else str(v))
        mask = series.str.contains(search, regex=False)
        count = int(mask.sum())
        if count:
            hits += count
            data.loc[mask, col] = series[mask].str.replace(search, replace, regex=False)
    if not hits:
        return Store.refresh_view(), "没有匹配内容"
    Store.full = data
    status = Store.save(Store.full)
    backup_task.set_pending()
    return Store.refresh_view(), f"替换了 {hits} 处 · {status}"


def handle_new_file(name):
    name = (name or "").strip().strip('"')
    if not name:
        return gr.skip(), "请先填写文件名", gr.skip(), gr.skip(), gr.skip()
    if not name.lower().endswith(".csv"):
        name += ".csv"
    target = Path(name)
    if not target.is_absolute():
        target = Store.default_path().parent / target
    existed = target.is_file()
    if not existed:
        try:
            Store.write(target, [])
        except Exception:
            _safe_report(f"样式编辑器：创建 {target} 失败")
            return gr.skip(), f"创建 `{target}` 失败", gr.skip(), gr.skip(), gr.skip()
    Store.reload_db()
    key = Store.key_for(target)
    Store.current_key = key
    Store.reload()
    msg = ("已存在，切换过去" if existed else "已创建") + f" `{target}`"
    if not Store.covered_by_config(target):
        msg += (
            " · ⚠ 不匹配 `--styles-file`，Forge 重启后不会加载它，"
            f'建议加参数 `--styles-file "{target.parent.name}/*.csv"`'
        )
    return (
        Store.view(),
        msg,
        Store.describe(),
        gr.update(choices=Store.file_choices(), value=key),
        gr.update(value=""),
    )


def handle_delete_file(key):
    if not key:
        return gr.skip(), "请选择要删除的文件", gr.skip(), gr.skip(), gr.skip()
    path = Store.path_for_key(key)
    if path is None or not Path(path).is_file():
        return gr.skip(), f"`{key}` 不是有效的样式文件", gr.skip(), gr.skip(), gr.skip()
    Store.backup_now()
    try:
        Path(path).unlink()
    except Exception:
        _safe_report(f"样式编辑器：删除 {path} 失败")
        return gr.skip(), f"删除 `{key}` 失败", gr.skip(), gr.skip(), gr.skip()
    Store.reload_db()
    if Store.current_key == key:
        Store.current_key = ""
    Store.reload()
    return (
        Store.view(),
        f"已删除 `{key}`（副本在 `backups/`）",
        Store.describe(),
        gr.update(choices=Store.file_choices(), value=Store.current_key),
        gr.update(choices=Store.file_choices(), value=None),
    )


def apply_op(df: pd.DataFrame, req: OpRequest) -> tuple[pd.DataFrame, str]:
    records = df.to_dict("records")
    names = [r.name.strip() for r in req.rows if r.name.strip()]

    def matches(rec: dict) -> bool:
        return str(rec[NAME]) in names

    if not names:
        return df, "没有选中任何行"

    if req.op == "delete":
        kept = [r for r in records if not matches(r)]
        return pd.DataFrame(kept, columns=HEADERS), f"已删除 {len(records) - len(kept)} 条"

    if req.op == "duplicate":
        out: list[dict] = []
        for rec in records:
            out.append(rec)
            if matches(rec):
                clone = dict(rec)
                clone[NAME] = f"{rec[NAME]} 副本"
                out.append(clone)
        return (
            pd.DataFrame(out, columns=HEADERS),
            f"已复制 {len(out) - len(records)} 条",
        )

    return df, f"未知操作 `{req.op}`"


def handle_api():
    ops = OpQueue.drain()
    if not ops:
        Store.reload()
        return Store.view(), Store.summary(), Store.describe()

    if Store.full is None:
        Store.reload()
    messages: list[str] = []
    for req in ops:
        try:
            Store.full, msg = apply_op(Store.full, req)
            messages.append(msg)
        except Exception:
            _safe_report(f"样式编辑器：操作 {req.op!r} 失败")
            messages.append(f"`{req.op}` 执行失败")
    status = Store.save(Store.full)
    backup_task.set_pending()
    return (
        Store.view(),
        " · ".join(messages) + f" · {status}",
        Store.describe(),
    )


def handle_restore(selection):
    if not selection:
        return gr.skip(), "请先选择一个备份", gr.skip()
    error = Store.restore(selection)
    if error:
        return gr.skip(), error, gr.skip()
    Store.reload()
    return Store.view(), f"已恢复 `{selection}`", Store.describe()


def handle_backup_now():
    message = Store.backup_now()
    return gr.update(choices=Store.list_backups(), value=None), message


def handle_refresh_backups():
    return gr.update(choices=Store.list_backups(), value=None)


def handle_upload(tempfile):
    if not tempfile:
        return gr.skip(), "没有收到文件", gr.skip()
    target = Store.current_path() or Store.default_path()
    try:
        Store.backup_now()
        shutil.copyfile(tempfile, target)
    except Exception:
        _safe_report("样式编辑器：导入失败")
        return gr.skip(), "导入失败", gr.skip()
    Store.reload_db()
    Store.reload()
    return Store.view(), f"已导入到 `{Store.key_for(target)}`", Store.describe()


def handle_tab_select():
    try:
        Store.reload()
        return Store.view(), Store.summary()
    except Exception:
        return gr.skip(), gr.skip()


# --------------------------------------------------------------------------- #
# 界面
# --------------------------------------------------------------------------- #
def on_ui_tabs():
    try:
        initial = Store.reload()
    except Exception:
        _safe_report("样式编辑器：初始加载失败")
        initial = pd.DataFrame(columns=HEADERS)

    choices = Store.file_choices()

    with gr.Blocks(analytics_enabled=False) as ui:
        with gr.Row():
            with gr.Column(scale=1, min_width=320):
                with gr.Accordion("使用说明", open=False):
                    gr.Markdown(HELP_TEXT)
                with gr.Accordion("样式文件", open=False):
                    files_md = gr.Markdown(Store.describe())
                    with gr.Row():
                        new_name = gr.Textbox(
                            label="新建文件",
                            placeholder="新文件名.csv",
                            scale=3,
                            max_lines=1,
                        )
                        new_btn = gr.Button("创建", scale=1)
                    with gr.Row():
                        del_dd = gr.Dropdown(choices=choices, label="删除文件", scale=3)
                        del_btn = gr.Button("删除", variant="stop", scale=1)
                with gr.Accordion("筛选", open=False):
                    filter_box = gr.Textbox(
                        placeholder="输入关键字…", show_label=False, max_lines=1
                    )
                    filter_mode = gr.Dropdown(
                        choices=FILTER_MODES,
                        value=FILTER_MODES[0],
                        show_label=False,
                    )
                with gr.Accordion("查找替换", open=False):
                    search_box = gr.Textbox(
                        placeholder="查找", show_label=False, max_lines=1
                    )
                    replace_box = gr.Textbox(
                        placeholder="替换为", show_label=False, max_lines=1
                    )
                    replace_btn = gr.Button("全部替换")
                with gr.Accordion("备份", open=False):
                    gr.Markdown(
                        "有改动时每 10 分钟自动备份一次（保留最近 60 份），"
                        "备份放在本插件的 `backups/` 目录。"
                    )
                    backup_dd = gr.Dropdown(
                        choices=Store.list_backups(), value=None, label="备份列表"
                    )
                    with gr.Row():
                        restore_btn = gr.Button("恢复", variant="primary")
                        backup_btn = gr.Button("立即备份")
                        backup_refresh_btn = gr.Button("刷新")
                    upload = gr.File(
                        file_types=[".csv"], label="上传 CSV 导入到当前文件"
                    )
            with gr.Column(scale=4, min_width=600):
                with gr.Row():
                    file_dd = gr.Dropdown(
                        choices=choices,
                        value=Store.current_key or None,
                        label="编辑文件",
                        scale=3,
                        min_width=200,
                    )
                    reload_btn = gr.Button("重新载入", scale=1)
                with gr.Row():
                    del_rows_btn = gr.Button("删除选中", variant="stop")
                    dup_rows_btn = gr.Button("复制选中")
                    autosort = gr.Checkbox(value=False, label="自动排序")
                status_md = gr.Markdown(Store.summary())
                dataeditor = gr.Dataframe(
                    value=initial,
                    headers=HEADERS,
                    datatype="str",
                    col_count=(len(HEADERS), "fixed"),
                    interactive=True,
                    wrap=True,
                    height=760,
                    show_label=False,
                    elem_id="style_editor_grid",
                    column_widths=["70px", "200px", "460px", "360px", "200px"],
                )
        # 隐藏的桥接按钮，javascript/main.js 用它把队列里的操作应用掉
        handle = gr.Button("应用", elem_id="style_editor_handle_api", elem_classes="se-bridge")

        # ------------------------------------------------------------------ #
        # 事件绑定（gradio 4 要求写在 Blocks 上下文里）
        # ------------------------------------------------------------------ #
        ui.load(fn=None, js="() => { window.seInit && window.seInit(); }")

        dataeditor.input(
            fn=handle_input,
            inputs=[dataeditor, autosort],
            outputs=[dataeditor, status_md],
            show_progress="hidden",
        )

        autosort.change(
            fn=handle_autosort,
            inputs=[dataeditor, autosort],
            outputs=[dataeditor, status_md],
            show_progress="hidden",
        )

        file_dd.change(
            fn=handle_file_change,
            inputs=[file_dd],
            outputs=[dataeditor, status_md, files_md, file_dd, filter_box],
            show_progress="hidden",
        )

        filter_box.change(
            fn=handle_filter,
            inputs=[filter_box, filter_mode],
            outputs=[dataeditor, status_md],
            show_progress="hidden",
        )
        filter_mode.change(
            fn=handle_filter,
            inputs=[filter_box, filter_mode],
            outputs=[dataeditor, status_md],
            show_progress="hidden",
        )

        reload_btn.click(
            fn=handle_reload,
            inputs=[],
            outputs=[dataeditor, status_md, files_md, file_dd, backup_dd],
            show_progress="hidden",
        )

        replace_btn.click(
            fn=handle_search_replace,
            inputs=[search_box, replace_box, dataeditor],
            outputs=[dataeditor, status_md],
            show_progress="hidden",
        )

        new_btn.click(
            fn=handle_new_file,
            inputs=[new_name],
            outputs=[dataeditor, status_md, files_md, file_dd, filter_box],
            show_progress="hidden",
        )

        del_btn.click(
            fn=handle_delete_file,
            inputs=[del_dd],
            outputs=[dataeditor, status_md, files_md, file_dd, del_dd],
            show_progress="hidden",
            js="(f) => [f && confirm('确定删除样式文件 ' + f + ' 吗？副本会保留在 backups/ 里。') ? f : null]",
        )

        handle.click(
            fn=handle_api,
            inputs=[],
            outputs=[dataeditor, status_md, files_md],
            show_progress="hidden",
        ).then(
            fn=None,
            js="() => { window.seRefreshStyles && window.seRefreshStyles(); }",
        )

        del_rows_btn.click(fn=None, js="() => { window.seDelete && window.seDelete(); }")
        dup_rows_btn.click(fn=None, js="() => { window.seDuplicate && window.seDuplicate(); }")

        restore_btn.click(
            fn=handle_restore,
            inputs=[backup_dd],
            outputs=[dataeditor, status_md, files_md],
            show_progress="hidden",
        )
        backup_btn.click(
            fn=handle_backup_now,
            inputs=[],
            outputs=[backup_dd, status_md],
            show_progress="hidden",
        )
        backup_refresh_btn.click(
            fn=handle_refresh_backups,
            inputs=[],
            outputs=[backup_dd],
            show_progress="hidden",
        )
        upload.upload(
            fn=handle_upload,
            inputs=[upload],
            outputs=[dataeditor, status_md, files_md],
            show_progress="hidden",
        )

    UI["dataeditor"] = dataeditor
    UI["status"] = status_md
    UI["files"] = files_md

    return [(ui, EXT_TITLE, "style_editor")]


# --------------------------------------------------------------------------- #
# FastAPI 接口
# --------------------------------------------------------------------------- #
def on_app_started(demo, app: FastAPI):
    existing = {getattr(route, "path", None) for route in app.routes}
    if API_PREFIX + "/op" not in existing:

        @app.post(API_PREFIX + "/op", include_in_schema=False)
        def style_editor_op(req: OpRequest):
            return {"ok": True, "pending": OpQueue.push(req)}

        @app.get(API_PREFIX + "/ping", include_in_schema=False)
        def style_editor_ping():
            return {"ok": True}

    backup_task.start()

    # 切换标签页时重新读盘，方便看到别处（比如 Forge 自带的样式编辑）的改动
    try:
        dataeditor = UI.get("dataeditor")
        status_md = UI.get("status")
        if dataeditor is not None:
            with demo:  # gradio 4 需要活跃的 Blocks 上下文
                for child in demo.children:
                    if isinstance(child, gr.layouts.Tabs):
                        child.select(
                            fn=handle_tab_select,
                            inputs=[],
                            outputs=[dataeditor, status_md],
                            show_progress="hidden",
                        )
    except Exception:
        _safe_report("样式编辑器：标签页切换钩子注册失败")


class Script(scripts.Script):
    def title(self):
        return EXT_TITLE

    def show(self, is_img2img):
        return scripts.AlwaysVisible

    def ui(self, is_img2img):
        return ()


script_callbacks.on_ui_tabs(on_ui_tabs)
script_callbacks.on_app_started(on_app_started)
