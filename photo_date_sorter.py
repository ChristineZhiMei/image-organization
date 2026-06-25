import concurrent.futures
import contextlib
import datetime as dt
import io
import os
import queue
import shutil
import sys
import threading
from pathlib import Path
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

try:
    import exifread
except ImportError:  # pragma: no cover - shown to users at runtime
    exifread = None


APP_TITLE = "照片按拍摄日期整理工具"
IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".nef",
    ".png",
    ".tif",
    ".tiff",
    ".raw",
    ".cr2",
    ".cr3",
    ".arw",
    ".dng",
    ".rw2",
    ".orf",
}
DATE_TAGS = (
    "EXIF DateTimeOriginal",
    "Image DateTimeOriginal",
    "EXIF DateTimeDigitized",
    "Image DateTime",
)
DESTINATION_LOCK = threading.Lock()


def app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def preferred_title_font(root: tk.Misc) -> tuple[str, int, str]:
    available_fonts = set(tkfont.families(root))
    candidates = (
        "Microsoft YaHei UI",
        "PingFang SC",
        "Heiti SC",
        "Arial Unicode MS",
        "TkDefaultFont",
    )
    family = next((name for name in candidates if name in available_fonts), "TkDefaultFont")
    return family, 18, "bold"


def is_image_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS


def scan_images(source: Path) -> list[Path]:
    seen = set()
    images: list[Path] = []
    for root, _, files in os.walk(source):
        root_path = Path(root)
        for name in files:
            path = root_path / name
            if not is_image_file(path):
                continue
            key = str(path.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            images.append(path)
    return images


def parse_exif_datetime(value: str) -> dt.datetime | None:
    text = value.strip()
    formats = (
        "%Y:%m:%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y:%m:%d %H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S%z",
    )
    for fmt in formats:
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def read_taken_date(path: Path) -> tuple[dt.datetime | None, str]:
    if exifread is None:
        return None, "未安装 exifread，无法读取 EXIF 拍摄日期"

    try:
        with path.open("rb") as handle:
            with contextlib.redirect_stderr(io.StringIO()):
                tags = exifread.process_file(
                    handle,
                    details=False,
                    stop_tag="EXIF DateTimeOriginal",
                    strict=False,
                )
    except Exception as exc:
        return None, f"读取元数据失败：{exc}"

    for tag_name in DATE_TAGS:
        value = tags.get(tag_name)
        if not value:
            continue
        parsed = parse_exif_datetime(str(value))
        if parsed:
            return parsed, ""

    return None, "未找到 EXIF 拍摄日期"


def unique_destination(path: Path) -> Path:
    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    index = 1
    while True:
        candidate = parent / f"{stem}_{index:03d}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def resolve_destination(path: Path, conflict_policy: str) -> tuple[Path | None, str]:
    if not path.exists():
        return path, "normal"
    if conflict_policy == "skip":
        return None, "skipped"
    if conflict_policy == "overwrite":
        return path, "overwrite"
    return unique_destination(path), "keep"


def planned_destination(path: Path, output_root: Path) -> tuple[Path, bool, str]:
    taken_date, reason = read_taken_date(path)
    ext_name = path.suffix.lstrip(".").upper() or "UNKNOWN"

    if taken_date:
        dest_dir = output_root / taken_date.strftime("%Y_%m_%d") / ext_name
        classified = True
    else:
        dest_dir = output_root / "未分类"
        classified = False

    return dest_dir / path.name, classified, reason


def destination_key(path: Path) -> str:
    return str(path.resolve()).lower()


def detect_one_file(path: Path, output_root: Path) -> dict:
    destination, classified, reason = planned_destination(path, output_root)
    conflicts: list[str] = []
    if destination.exists():
        conflicts.append("目标已存在同名文件")

    return {
        "source": str(path),
        "destination": str(destination),
        "status": "checked",
        "classified": classified,
        "action": "检测",
        "reason": reason,
        "conflicts": conflicts,
        "destination_key": destination_key(destination),
    }


def process_one_file(path: Path, output_root: Path, operation: str, conflict_policy: str) -> dict:
    destination_path, classified, reason = planned_destination(path, output_root)

    with DESTINATION_LOCK:
        dest_dir = destination_path.parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        destination, conflict_result = resolve_destination(destination_path, conflict_policy)
        if destination is None:
            return {
                "source": str(path),
                "destination": str(destination_path),
                "status": "skipped",
                "classified": classified,
                "action": "跳过",
                "reason": "目标已存在同名文件",
            }

        if conflict_result == "overwrite" and destination.exists():
            destination.unlink()

        if operation == "move":
            shutil.move(str(path), str(destination))
            action = "剪切"
        else:
            shutil.copy2(str(path), str(destination))
            action = "复制"

        if conflict_result == "overwrite":
            action += "/覆盖"
        elif conflict_result == "keep":
            action += "/保留改名"

    return {
        "source": str(path),
        "destination": str(destination),
        "status": "success",
        "classified": classified,
        "action": action,
        "reason": reason,
    }


class PhotoSorterApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("820x560")
        self.minsize(760, 520)

        self.source_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.operation_var = tk.StringVar(value="copy")
        self.conflict_var = tk.StringVar(value="skip")
        self.status_var = tk.StringVar(value="请选择源文件夹。")
        self.current_file_var = tk.StringVar(value="-")

        self.images: list[Path] = []
        self.output_run_dir: Path | None = None
        self.log_path: Path | None = None
        self.worker_queue: queue.Queue = queue.Queue()
        self.processing = False

        self.total_count = 0
        self.done_count = 0
        self.success_count = 0
        self.fail_count = 0
        self.skip_count = 0
        self.conflict_count = 0
        self.unclassified_count = 0
        self.log_lines: list[str] = []

        self._build_ui()
        self.operation_var.trace_add("write", self._handle_operation_change)
        self.after(100, self._poll_queue)

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=18)
        root.pack(fill=tk.BOTH, expand=True)

        title = ttk.Label(root, text=APP_TITLE, font=preferred_title_font(self))
        title.pack(anchor=tk.W)

        subtitle = ttk.Label(
            root,
            text="按照片 EXIF 拍摄日期整理，不使用文件创建时间或修改时间。",
            foreground="#555555",
        )
        subtitle.pack(anchor=tk.W, pady=(4, 16))

        source_frame = ttk.LabelFrame(root, text="第一步：选择源文件夹并扫描")
        source_frame.pack(fill=tk.X, pady=(0, 12))
        self._path_row(source_frame, self.source_var, self.choose_source, 0)
        self.scan_button = ttk.Button(source_frame, text="下一步：扫描图片", command=self.start_scan)
        self.scan_button.grid(row=1, column=2, sticky=tk.E, padx=10, pady=(0, 10))

        options_frame = ttk.LabelFrame(root, text="第二步：选择输出文件夹和操作")
        options_frame.pack(fill=tk.X, pady=(0, 12))
        self._path_row(options_frame, self.output_var, self.choose_output, 0)
        action_frame = ttk.Frame(options_frame)
        action_frame.grid(row=1, column=0, columnspan=3, sticky=tk.W, padx=10, pady=(0, 10))
        ttk.Radiobutton(action_frame, text="复制", variable=self.operation_var, value="copy").pack(side=tk.LEFT)
        ttk.Radiobutton(action_frame, text="剪切", variable=self.operation_var, value="move").pack(side=tk.LEFT, padx=(20, 0))
        ttk.Radiobutton(action_frame, text="仅检测冲突", variable=self.operation_var, value="detect").pack(side=tk.LEFT, padx=(20, 0))
        self.conflict_frame = ttk.Frame(options_frame)
        self.conflict_frame.grid(row=2, column=0, columnspan=3, sticky=tk.W, padx=10, pady=(0, 10))
        ttk.Label(self.conflict_frame, text="遇到重名照片：").pack(side=tk.LEFT)
        ttk.Radiobutton(self.conflict_frame, text="跳过", variable=self.conflict_var, value="skip").pack(side=tk.LEFT)
        ttk.Radiobutton(self.conflict_frame, text="覆盖", variable=self.conflict_var, value="overwrite").pack(side=tk.LEFT, padx=(20, 0))
        ttk.Radiobutton(self.conflict_frame, text="保留", variable=self.conflict_var, value="keep").pack(side=tk.LEFT, padx=(20, 0))
        self.start_button = ttk.Button(options_frame, text="开始整理", command=self.start_process, state=tk.DISABLED)
        self.start_button.grid(row=2, column=2, sticky=tk.E, padx=10, pady=(0, 10))

        progress_frame = ttk.LabelFrame(root, text="第三步：处理进度")
        progress_frame.pack(fill=tk.BOTH, expand=True)

        self.progress = ttk.Progressbar(progress_frame, orient=tk.HORIZONTAL, mode="determinate")
        self.progress.pack(fill=tk.X, padx=10, pady=(12, 8))

        stats = ttk.Frame(progress_frame)
        stats.pack(fill=tk.X, padx=10)
        self.stats_label = ttk.Label(stats, text="总数：0    已完成：0    成功：0    冲突：0    跳过：0    失败：0    未分类：0")
        self.stats_label.pack(anchor=tk.W)

        current = ttk.Label(progress_frame, textvariable=self.current_file_var, foreground="#444444")
        current.pack(anchor=tk.W, padx=10, pady=(8, 0))

        self.log_box = tk.Text(progress_frame, height=10, wrap=tk.NONE)
        self.log_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self.log_box.configure(state=tk.DISABLED)

        status = ttk.Label(root, textvariable=self.status_var, foreground="#333333")
        status.pack(anchor=tk.W, pady=(8, 0))

    def _path_row(self, parent: ttk.Frame, variable: tk.StringVar, command, row: int) -> None:
        parent.columnconfigure(0, weight=1)
        entry = ttk.Entry(parent, textvariable=variable)
        entry.grid(row=row, column=0, columnspan=2, sticky=tk.EW, padx=10, pady=10)
        button = ttk.Button(parent, text="浏览...", command=command)
        button.grid(row=row, column=2, sticky=tk.E, padx=10, pady=10)

    def choose_source(self) -> None:
        path = filedialog.askdirectory(title="选择源图片文件夹")
        if path:
            self.source_var.set(path)
            self.start_button.configure(state=tk.DISABLED)
            self.images = []
            self._set_status("请选择“下一步：扫描图片”。")

    def choose_output(self) -> None:
        path = filedialog.askdirectory(title="选择输出文件夹")
        if path:
            self.output_var.set(path)
            self._refresh_start_state()

    def start_scan(self) -> None:
        source = Path(self.source_var.get().strip())
        if not source.exists() or not source.is_dir():
            messagebox.showwarning(APP_TITLE, "请先选择有效的源文件夹。")
            return

        self.scan_button.configure(state=tk.DISABLED)
        self.start_button.configure(state=tk.DISABLED)
        self._set_status("正在递归扫描图片，请稍候...")
        self._append_log("开始扫描：" + str(source))

        threading.Thread(target=self._scan_worker, args=(source,), daemon=True).start()

    def _scan_worker(self, source: Path) -> None:
        try:
            images = scan_images(source)
            self.worker_queue.put(("scan_done", images))
        except Exception as exc:
            self.worker_queue.put(("scan_error", str(exc)))

    def start_process(self) -> None:
        if not self.images:
            messagebox.showwarning(APP_TITLE, "请先扫描图片。")
            return

        output_base = Path(self.output_var.get().strip())
        if not output_base.exists() or not output_base.is_dir():
            messagebox.showwarning(APP_TITLE, "请先选择有效的输出文件夹。")
            return

        operation = self.operation_var.get()
        if operation == "move":
            confirmed = messagebox.askyesno(
                APP_TITLE,
                "你选择了“剪切”。文件会从源文件夹移动到输出文件夹。\n\n确定继续吗？",
            )
            if not confirmed:
                return

        run_name = dt.datetime.now().strftime("%Y_%m_%d_%H_%M")
        self.output_run_dir = output_base
        log_prefix = "冲突检测日志" if operation == "detect" else "整理日志"
        self.log_path = self.output_run_dir / f"{log_prefix}_{run_name}.txt"

        self.total_count = len(self.images)
        self.done_count = 0
        self.success_count = 0
        self.fail_count = 0
        self.skip_count = 0
        self.conflict_count = 0
        self.unclassified_count = 0
        self.log_lines = [
            f"程序：{APP_TITLE}",
            f"开始时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"源文件夹：{self.source_var.get()}",
            f"输出文件夹：{self.output_run_dir}",
            f"操作：{self._operation_label()}",
        ]
        if operation != "detect":
            self.log_lines.append(f"重名处理：{self._conflict_label()}")
        self.log_lines.append("")

        self.processing = True
        self.progress.configure(maximum=self.total_count, value=0)
        self.scan_button.configure(state=tk.DISABLED)
        self.start_button.configure(state=tk.DISABLED)
        self._update_stats()
        if operation == "detect":
            self._set_status("正在检测冲突，不会复制或剪切照片...")
            self._append_log("开始检测冲突，目标输出文件夹：" + str(self.output_run_dir))
        else:
            self._set_status("正在整理图片...")
            self._append_log("开始整理到：" + str(self.output_run_dir))

        threading.Thread(target=self._process_worker, daemon=True).start()

    def _process_worker(self) -> None:
        assert self.output_run_dir is not None
        operation = self.operation_var.get()
        max_workers = min(8, max(2, (os.cpu_count() or 4)))

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            if operation == "detect":
                future_map = {
                    executor.submit(detect_one_file, path, self.output_run_dir): path
                    for path in self.images
                }
                results = []
                destination_groups: dict[str, list[dict]] = {}
                for future in concurrent.futures.as_completed(future_map):
                    path = future_map[future]
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = {
                            "source": str(path),
                            "destination": "",
                            "status": "failed",
                            "classified": False,
                            "action": "失败",
                            "reason": str(exc),
                            "conflicts": [],
                            "destination_key": "",
                        }
                    results.append(result)
                    if result["destination_key"]:
                        destination_groups.setdefault(result["destination_key"], []).append(result)

                for group in destination_groups.values():
                    if len(group) < 2:
                        continue
                    for result in group:
                        result["conflicts"].append("本次待处理照片之间目标路径重复")

                for result in results:
                    result.pop("destination_key", None)
                    self.worker_queue.put(("file_done", result))
                self.worker_queue.put(("process_done", None))
                return

            conflict_policy = self.conflict_var.get()
            future_map = {
                executor.submit(process_one_file, path, self.output_run_dir, operation, conflict_policy): path
                for path in self.images
            }
            for future in concurrent.futures.as_completed(future_map):
                path = future_map[future]
                try:
                    result = future.result()
                except Exception as exc:
                    result = {
                        "source": str(path),
                        "destination": "",
                        "status": "failed",
                        "classified": False,
                        "action": "失败",
                        "reason": str(exc),
                    }
                self.worker_queue.put(("file_done", result))

        self.worker_queue.put(("process_done", None))

    def _poll_queue(self) -> None:
        try:
            while True:
                event, payload = self.worker_queue.get_nowait()
                if event == "scan_done":
                    self._handle_scan_done(payload)
                elif event == "scan_error":
                    self._handle_scan_error(payload)
                elif event == "file_done":
                    self._handle_file_done(payload)
                elif event == "process_done":
                    self._handle_process_done()
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _handle_scan_done(self, images: list[Path]) -> None:
        self.images = images
        self.scan_button.configure(state=tk.NORMAL)
        self.progress.configure(maximum=max(1, len(images)), value=0)
        self.total_count = len(images)
        self.done_count = 0
        self.success_count = 0
        self.fail_count = 0
        self.skip_count = 0
        self.conflict_count = 0
        self.unclassified_count = 0
        self._update_stats()
        self._append_log(f"扫描完成，找到图片：{len(images)} 张")
        self._set_status(f"扫描完成：共找到 {len(images)} 张候选图片。请选择输出文件夹和操作。")
        self._refresh_start_state()

    def _handle_scan_error(self, message: str) -> None:
        self.scan_button.configure(state=tk.NORMAL)
        self._set_status("扫描失败。")
        self._append_log("扫描失败：" + message)
        messagebox.showerror(APP_TITLE, "扫描失败：\n" + message)

    def _handle_file_done(self, result: dict) -> None:
        self.done_count += 1
        self.current_file_var.set(result["source"])
        if result["status"] == "success":
            self.success_count += 1
            if not result["classified"]:
                self.unclassified_count += 1
            line = (
                f"[成功][{result['action']}] {result['source']} -> "
                f"{result['destination']}"
            )
            if result["reason"]:
                line += f" | {result['reason']}"
        elif result["status"] == "checked":
            if not result["classified"]:
                self.unclassified_count += 1
            conflicts = result.get("conflicts") or []
            if conflicts:
                self.conflict_count += 1
                line = (
                    f"[冲突][{'; '.join(conflicts)}] {result['source']} -> "
                    f"{result['destination']}"
                )
            else:
                line = f"[无冲突] {result['source']} -> {result['destination']}"
            if result["reason"]:
                line += f" | {result['reason']}"
        elif result["status"] == "skipped":
            self.skip_count += 1
            line = f"[跳过] {result['source']} | {result['reason']} -> {result['destination']}"
        else:
            self.fail_count += 1
            line = f"[失败] {result['source']} | {result['reason']}"

        self.log_lines.append(line)
        self._append_log(line)
        self.progress.configure(value=self.done_count)
        self._update_stats()

    def _handle_process_done(self) -> None:
        self.processing = False
        self.scan_button.configure(state=tk.NORMAL)
        self.start_button.configure(state=tk.NORMAL)
        self.log_lines.extend(
            [
                "",
                f"结束时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"总数：{self.total_count}",
                f"成功：{self.success_count}",
                f"冲突：{self.conflict_count}",
                f"跳过：{self.skip_count}",
                f"失败：{self.fail_count}",
                f"未分类：{self.unclassified_count}",
            ]
        )
        if self.log_path:
            self.log_path.write_text("\n".join(self.log_lines), encoding="utf-8")

        if self.operation_var.get() == "detect":
            self._set_status("检测完成。")
            title = "检测完成！"
        else:
            self._set_status("整理完成。")
            title = "整理完成！"
        messagebox.showinfo(
            APP_TITLE,
            f"{title}\n\n"
            f"总数：{self.total_count}\n"
            f"成功：{self.success_count}\n"
            f"冲突：{self.conflict_count}\n"
            f"跳过：{self.skip_count}\n"
            f"失败：{self.fail_count}\n"
            f"未分类：{self.unclassified_count}\n\n"
            f"输出文件夹：{self.output_run_dir}\n"
            f"日志：{self.log_path}",
        )

    def _refresh_start_state(self) -> None:
        state = tk.NORMAL if self.images and self.output_var.get().strip() else tk.DISABLED
        self.start_button.configure(state=state)

    def _update_stats(self) -> None:
        self.stats_label.configure(
            text=(
                f"总数：{self.total_count}    已完成：{self.done_count}    "
                f"成功：{self.success_count}    冲突：{self.conflict_count}    "
                f"跳过：{self.skip_count}    "
                f"失败：{self.fail_count}    "
                f"未分类：{self.unclassified_count}"
            )
        )

    def _operation_label(self) -> str:
        labels = {
            "copy": "复制",
            "move": "剪切",
            "detect": "仅检测冲突",
        }
        return labels.get(self.operation_var.get(), "复制")

    def _conflict_label(self) -> str:
        labels = {
            "skip": "跳过",
            "overwrite": "覆盖",
            "keep": "保留并自动改名",
        }
        return labels.get(self.conflict_var.get(), "跳过")

    def _handle_operation_change(self, *_args) -> None:
        is_detect = self.operation_var.get() == "detect"
        self.start_button.configure(text="开始检测" if is_detect else "开始整理")
        for child in self.conflict_frame.winfo_children():
            child.configure(state=tk.DISABLED if is_detect else tk.NORMAL)

    def _append_log(self, text: str) -> None:
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.insert(tk.END, text + "\n")
        self.log_box.see(tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)


def main() -> None:
    if exifread is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(APP_TITLE, "缺少依赖 exifread，请先安装 requirements.txt，或运行对应系统的打包脚本。")
        return

    app = PhotoSorterApp()
    app.mainloop()


if __name__ == "__main__":
    main()
