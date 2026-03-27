from __future__ import annotations

import json
import queue
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, messagebox
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from server import ProxyConfig, create_server


APP_TITLE = "Local LLM Gateway"
DEFAULT_CONFIG_PATH = Path("proxy_config.json")


def default_config() -> dict[str, Any]:
    return {
        "proxy": {
            "host": "127.0.0.1",
            "port": 8765,
            "requestTimeout": 600,
            "defaultRoute": "glm",
            "defaultModel": "GLM-4.7",
            "debug": True,
        },
        "routes": [
            {
                "id": "glm",
                "label": "GLM Primary",
                "enabled": True,
                "baseUrl": "http://127.0.0.1:8001/v1",
                "chatPath": "/chat/completions",
                "responsePath": "/responses",
                "modelsPath": "/models",
                "apiKey": "",
                "modelId": "GLM-4.7",
                "interactionMode": "response:chat",
                "headers": {},
                "limits": {"maxOutputTokens": 8192, "requestTimeout": 120},
            }
        ],
    }


def normalize_config(data: dict[str, Any] | None) -> dict[str, Any]:
    base = default_config()
    if not isinstance(data, dict):
        return base

    proxy = base["proxy"] | dict(data.get("proxy") or {})
    routes_data = data.get("routes") or []
    routes: list[dict[str, Any]] = []
    for index, route in enumerate(routes_data):
        if not isinstance(route, dict):
            continue
        normalized = {
            "id": str(route.get("id") or f"route{index + 1}"),
            "label": str(route.get("label") or ""),
            "enabled": bool(route.get("enabled", True)),
            "baseUrl": str(route.get("baseUrl") or ""),
            "chatPath": str(route.get("chatPath") or "/chat/completions"),
            "responsePath": str(route.get("responsePath") or "/responses"),
            "modelsPath": str(route.get("modelsPath") or "/models"),
            "apiKey": str(route.get("apiKey") or ""),
            "modelId": str(
                route.get("modelId")
                or (route.get("modelIds") or route.get("models") or [""])[0]
                or ""
            ),
            "interactionMode": str(route.get("interactionMode") or "response:chat"),
            "headers": dict(route.get("headers") or {}),
            "limits": dict(route.get("limits") or {}),
        }
        routes.append(normalized)

    if not routes:
        routes = base["routes"]
    return {"proxy": proxy, "routes": routes}


class ProxyDesktopApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1380x920")
        self.root.minsize(1200, 820)

        self.config_path = DEFAULT_CONFIG_PATH
        self.config_data = normalize_config(self._load_or_default(self.config_path))
        self.selected_route_index = 0

        self.server = None
        self.server_thread: threading.Thread | None = None
        self.event_queue: queue.Queue[dict[str, Any]] = queue.Queue()

        self.status_var = tk.StringVar(value="Stopped")
        self.address_var = tk.StringVar(value="http://127.0.0.1:8765")
        self.current_route_var = tk.StringVar(value="No traffic yet")
        self.current_model_var = tk.StringVar(value="No model selected")
        self.config_path_var = tk.StringVar(value=str(self.config_path.resolve()))

        self.proxy_host_var = tk.StringVar()
        self.proxy_port_var = tk.StringVar()
        self.proxy_timeout_var = tk.StringVar()
        self.debug_var = tk.BooleanVar()
        self.proxy_enabled_var = tk.BooleanVar(value=False)
        self.model_selector_var = tk.StringVar()
        self.model_selector: ttk.Combobox | None = None
        self.model_options: list[dict[str, str]] = []
        self.proxy_toggle_canvas: tk.Canvas | None = None

        self.route_id_var = tk.StringVar()
        self.route_label_var = tk.StringVar()
        self.route_enabled_var = tk.BooleanVar(value=True)
        self.route_base_url_var = tk.StringVar()
        self.route_api_key_var = tk.StringVar()
        self.route_model_id_var = tk.StringVar()
        self.route_interaction_mode_var = tk.StringVar()

        self.headers_text: ScrolledText | None = None
        self.limits_text: ScrolledText | None = None
        self.route_listbox: tk.Listbox | None = None
        self.log_dir = self._runtime_dir() / "logs"
        self.debug_log_path: Path | None = None

        self._configure_style()
        self._build_ui()
        self._load_config_into_form()
        self.root.after(180, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_style(self) -> None:
        self.root.configure(bg="#F3F0EA")
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", background="#F3F0EA", foreground="#24313F", font=("Segoe UI", 10))
        style.configure("Card.TFrame", background="#FFFFFF", relief="flat")
        style.configure("Muted.TLabel", background="#F3F0EA", foreground="#6B7785", font=("Segoe UI", 10))
        style.configure("Title.TLabel", background="#F3F0EA", foreground="#17212B", font=("Segoe UI Semibold", 22))
        style.configure("Section.TLabel", background="#FFFFFF", foreground="#17212B", font=("Segoe UI Semibold", 12))
        style.configure("Value.TLabel", background="#FFFFFF", foreground="#17212B", font=("Segoe UI Semibold", 16))
        style.configure("TButton", padding=(14, 8), font=("Segoe UI Semibold", 10))
        style.configure("Accent.TButton", background="#234B66", foreground="#FFFFFF")
        style.map("Accent.TButton", background=[("active", "#18374D")])
        style.configure("Treeview", rowheight=28)

    def _build_ui(self) -> None:
        shell = ttk.Frame(self.root, padding=20)
        shell.pack(fill="both", expand=True)

        header = ttk.Frame(shell)
        header.pack(fill="x")

        title_block = ttk.Frame(header)
        title_block.pack(side="left", fill="x", expand=True)
        ttk.Label(title_block, text=APP_TITLE, style="Title.TLabel").pack(anchor="w")

        action_block = ttk.Frame(header)
        action_block.pack(side="right")
        ttk.Button(action_block, text="Open JSON", command=self._open_config).pack(side="left", padx=6)
        ttk.Button(action_block, text="Save JSON", command=self._save_config).pack(side="left", padx=6)

        ttk.Label(shell, textvariable=self.config_path_var, style="Muted.TLabel").pack(anchor="w", pady=(10, 0))

        metrics = ttk.Frame(shell)
        metrics.pack(fill="x", pady=(18, 16))
        self._make_stat_card(metrics, "Service", self.status_var).pack(side="left", fill="x", expand=True, padx=(0, 10))
        self._make_stat_card(metrics, "Listen Address", self.address_var).pack(side="left", fill="x", expand=True, padx=10)
        self._make_stat_card(metrics, "Current Route", self.current_route_var).pack(side="left", fill="x", expand=True, padx=10)
        self._make_stat_card(metrics, "Current Model", self.current_model_var).pack(side="left", fill="x", expand=True, padx=(10, 0))

        main = ttk.Panedwindow(shell, orient="horizontal")
        main.pack(fill="both", expand=True)

        left = ttk.Frame(main, style="Card.TFrame", padding=18)
        right = ttk.Frame(main)
        main.add(left, weight=2)
        main.add(right, weight=5)

        ttk.Label(left, text="LLM Routes", style="Section.TLabel").pack(anchor="w")

        self.route_listbox = tk.Listbox(
            left,
            bg="#FFFFFF",
            fg="#17212B",
            relief="flat",
            highlightthickness=0,
            activestyle="none",
            font=("Segoe UI", 11),
            selectbackground="#D7E7F1",
            selectforeground="#17212B",
        )
        self.route_listbox.pack(fill="both", expand=True)
        self.route_listbox.bind("<<ListboxSelect>>", self._on_route_select)

        route_buttons = ttk.Frame(left)
        route_buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(route_buttons, text="Add Route", command=self._add_route).pack(side="left")
        ttk.Button(route_buttons, text="Remove Route", command=self._remove_route).pack(side="left", padx=(8, 0))
        ttk.Button(route_buttons, text="Apply Route", command=self._apply_route_form).pack(side="left", padx=(8, 0))

        right_top = ttk.Frame(right)
        right_top.pack(fill="both", expand=True)

        settings_row = ttk.Frame(right_top)
        settings_row.pack(fill="x")

        general_card = ttk.Frame(settings_row, style="Card.TFrame", padding=18)
        general_card.pack(side="left", fill="x", expand=True)
        ttk.Label(general_card, text="Proxy Settings", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self._labeled_entry(general_card, "Host", self.proxy_host_var, 2, 0)
        self._labeled_entry(general_card, "Port", self.proxy_port_var, 2, 1)
        self._labeled_entry(general_card, "Request Timeout", self.proxy_timeout_var, 2, 2)
        ttk.Checkbutton(general_card, text="Debug Mode", variable=self.debug_var).grid(row=3, column=3, sticky="w", pady=(24, 0))

        control_card = ttk.Frame(settings_row, style="Card.TFrame", padding=18)
        control_card.pack(side="left", padx=(16, 0))
        control_card.configure(width=340)
        control_card.pack_propagate(False)
        ttk.Label(control_card, text="Gateway Control", style="Section.TLabel").grid(row=0, column=0, sticky="w", columnspan=2)
        ttk.Label(control_card, text="Default Model", style="Muted.TLabel").grid(row=2, column=0, sticky="w", pady=(0, 6))
        self.model_selector = ttk.Combobox(control_card, textvariable=self.model_selector_var, state="readonly", width=28)
        self.model_selector.grid(row=3, column=0, sticky="ew", padx=(0, 14))
        self.model_selector.bind("<<ComboboxSelected>>", self._on_model_selected)
        self.proxy_toggle_canvas = tk.Canvas(control_card, width=92, height=40, bg="#FFFFFF", highlightthickness=0, bd=0)
        self.proxy_toggle_canvas.grid(row=3, column=1, sticky="e")
        self.proxy_toggle_canvas.bind("<Button-1>", self._toggle_proxy_click)
        control_card.columnconfigure(0, weight=1)

        route_card = ttk.Frame(right_top, style="Card.TFrame", padding=18)
        route_card.pack(fill="both", expand=True, pady=(16, 0))
        ttk.Label(route_card, text="Route Config", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(route_card, text="Apply Route", style="Accent.TButton", command=self._apply_route_form).grid(row=0, column=3, sticky="e")

        self._labeled_entry(route_card, "Route ID", self.route_id_var, 2, 0)
        self._labeled_entry(route_card, "Label", self.route_label_var, 2, 1)
        self._labeled_entry(route_card, "Base URL", self.route_base_url_var, 4, 0, colspan=2)
        self._labeled_entry(route_card, "API Key", self.route_api_key_var, 4, 2, colspan=2, show="*")
        self._labeled_entry(route_card, "Model ID", self.route_model_id_var, 6, 0, colspan=2)
        ttk.Label(route_card, text="Interaction Mode", style="Muted.TLabel").grid(row=6, column=2, sticky="w", pady=(0, 6))
        mode_selector = ttk.Combobox(
            route_card,
            textvariable=self.route_interaction_mode_var,
            state="readonly",
            values=["chat:response", "chat:chat", "response:chat", "response:response"],
        )
        mode_selector.grid(row=7, column=2, sticky="ew", padx=(0, 10))
        ttk.Checkbutton(route_card, text="Enabled", variable=self.route_enabled_var).grid(row=7, column=3, sticky="w", pady=(10, 0))

        ttk.Label(route_card, text="Headers JSON", style="Muted.TLabel").grid(row=9, column=0, sticky="w", pady=(14, 6))
        ttk.Label(route_card, text="Limits JSON", style="Muted.TLabel").grid(row=9, column=2, sticky="w", pady=(14, 6))
        self.headers_text = ScrolledText(route_card, height=8, wrap="word", font=("Cascadia Mono", 10), relief="flat", bg="#FBFBFA")
        self.headers_text.grid(row=10, column=0, columnspan=2, sticky="nsew", padx=(0, 10))
        self.limits_text = ScrolledText(route_card, height=8, wrap="word", font=("Cascadia Mono", 10), relief="flat", bg="#FBFBFA")
        self.limits_text.grid(row=10, column=2, columnspan=2, sticky="nsew")

        for column in range(4):
            route_card.columnconfigure(column, weight=1)
        route_card.rowconfigure(10, weight=1)

    def _make_stat_card(self, parent: ttk.Frame, title: str, variable: tk.StringVar) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=18)
        ttk.Label(card, text=title, style="Muted.TLabel").pack(anchor="w")
        ttk.Label(card, textvariable=variable, style="Value.TLabel").pack(anchor="w", pady=(10, 0))
        return card

    def _labeled_entry(
        self,
        parent: ttk.Frame,
        label: str,
        variable: tk.StringVar,
        row: int,
        column: int,
        colspan: int = 1,
        show: str | None = None,
    ) -> None:
        ttk.Label(parent, text=label, style="Muted.TLabel").grid(row=row, column=column, columnspan=colspan, sticky="w", pady=(0, 6))
        entry = ttk.Entry(parent, textvariable=variable, show=show or "")
        entry.grid(row=row + 1, column=column, columnspan=colspan, sticky="ew", padx=(0, 10 if column < 3 else 0))

    def _render_proxy_toggle(self) -> None:
        if self.proxy_toggle_canvas is None:
            return
        canvas = self.proxy_toggle_canvas
        canvas.delete("all")
        enabled = bool(self.proxy_enabled_var.get())
        bg = "#1E6A52" if enabled else "#CDD4DB"
        knob_x = 54 if enabled else 8
        canvas.create_oval(8, 6, 34, 32, fill=bg, outline=bg)
        canvas.create_rectangle(21, 6, 71, 32, fill=bg, outline=bg)
        canvas.create_oval(58, 6, 84, 32, fill=bg, outline=bg)
        canvas.create_oval(knob_x, 8, knob_x + 24, 32, fill="#FFFFFF", outline="#FFFFFF")
        canvas.create_text(46, 20, text="ON" if enabled else "OFF", fill="#FFFFFF" if enabled else "#546170", font=("Segoe UI Semibold", 9))

    def _toggle_proxy_click(self, _event: object) -> None:
        self.proxy_enabled_var.set(not self.proxy_enabled_var.get())
        self._render_proxy_toggle()
        self._on_proxy_toggle()

    def _runtime_dir(self) -> Path:
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve().parent
        return Path(__file__).resolve().parent

    def _open_debug_log_file(self) -> None:
        if not self.debug_var.get():
            self.debug_log_path = None
            return
        self.log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.debug_log_path = self.log_dir / f"{timestamp}_gateway.log"
        self.debug_log_path.touch(exist_ok=True)

    def _write_debug_log(self, line: str) -> None:
        if self.debug_log_path is None:
            return
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.debug_log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] {line}\n")

    def _load_or_default(self, path: Path) -> dict[str, Any]:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                messagebox.showwarning(APP_TITLE, f"{path} 不是合法 JSON，已回退到默认配置。")
        return default_config()

    def _load_config_into_form(self) -> None:
        proxy = self.config_data["proxy"]
        self.proxy_host_var.set(str(proxy.get("host", "127.0.0.1")))
        self.proxy_port_var.set(str(proxy.get("port", 8765)))
        self.proxy_timeout_var.set(str(proxy.get("requestTimeout", 600)))
        self.debug_var.set(bool(proxy.get("debug", False)))
        self.proxy_enabled_var.set(self.server is not None)
        self.address_var.set(f"http://{self.proxy_host_var.get()}:{self.proxy_port_var.get()}")
        self._refresh_route_list()
        self._refresh_model_selector()
        self._load_selected_route_into_form()
        self._render_proxy_toggle()

    def _refresh_route_list(self) -> None:
        if self.route_listbox is None:
            return
        self.route_listbox.delete(0, "end")
        for route in self.config_data["routes"]:
            marker = "●" if route.get("enabled", True) else "○"
            model_id = route.get("modelId") or "unassigned"
            interaction_mode = route.get("interactionMode") or "response:chat"
            self.route_listbox.insert("end", f"{marker} {route.get('id')}  {model_id}  [{interaction_mode}]")
        if self.config_data["routes"]:
            self.selected_route_index = min(self.selected_route_index, len(self.config_data["routes"]) - 1)
            self.route_listbox.selection_set(self.selected_route_index)

    def _refresh_model_selector(self) -> None:
        proxy = self.config_data["proxy"]
        default_route = str(proxy.get("defaultRoute", ""))
        default_model = str(proxy.get("defaultModel", ""))
        self.model_options = []

        for route in self.config_data["routes"]:
            model_id = str(route.get("modelId") or "").strip()
            if not model_id:
                continue
            self.model_options.append(
                {
                    "display": f"{model_id}  ·  {route.get('id')}",
                    "routeId": str(route.get("id") or ""),
                    "modelId": model_id,
                }
            )

        if self.model_selector is not None:
            self.model_selector["values"] = [item["display"] for item in self.model_options]

        selected_display = ""
        for item in self.model_options:
            if item["routeId"] == default_route and item["modelId"] == default_model:
                selected_display = item["display"]
                break
        if not selected_display and self.model_options:
            selected_display = self.model_options[0]["display"]
            proxy["defaultRoute"] = self.model_options[0]["routeId"]
            proxy["defaultModel"] = self.model_options[0]["modelId"]
        self.model_selector_var.set(selected_display)
        selected = self._selected_model_option()
        if selected:
            self.current_route_var.set(selected["routeId"])
            self.current_model_var.set(selected["modelId"])

    def _load_selected_route_into_form(self) -> None:
        routes = self.config_data["routes"]
        if not routes:
            return
        route = routes[self.selected_route_index]
        self.route_id_var.set(route.get("id", ""))
        self.route_label_var.set(route.get("label", ""))
        self.route_enabled_var.set(bool(route.get("enabled", True)))
        self.route_base_url_var.set(route.get("baseUrl", ""))
        self.route_api_key_var.set(route.get("apiKey", ""))
        self.route_model_id_var.set(route.get("modelId", ""))
        self.route_interaction_mode_var.set(route.get("interactionMode", "response:chat"))
        self._set_text(self.headers_text, json.dumps(route.get("headers") or {}, ensure_ascii=False, indent=2))
        self._set_text(self.limits_text, json.dumps(route.get("limits") or {}, ensure_ascii=False, indent=2))

    def _set_text(self, widget: ScrolledText | None, value: str) -> None:
        if widget is None:
            return
        widget.delete("1.0", "end")
        widget.insert("1.0", value)

    def _on_route_select(self, _event: object) -> None:
        if self.route_listbox is None:
            return
        selection = self.route_listbox.curselection()
        if not selection:
            return
        self._apply_route_form(silent=True)
        self.selected_route_index = int(selection[0])
        self._load_selected_route_into_form()

    def _read_json_text(self, widget: ScrolledText | None, label: str) -> dict[str, Any]:
        raw = (widget.get("1.0", "end").strip() if widget is not None else "") or "{}"
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{label} 不是合法 JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"{label} 必须是 JSON object")
        return parsed

    def _apply_route_form(self, silent: bool = False) -> bool:
        routes = self.config_data["routes"]
        if not routes:
            return False
        try:
            headers = self._read_json_text(self.headers_text, "Headers")
            limits = self._read_json_text(self.limits_text, "Limits")
        except ValueError as exc:
            if not silent:
                messagebox.showerror(APP_TITLE, str(exc))
            return False

        route = routes[self.selected_route_index]
        route["id"] = self.route_id_var.get().strip() or f"route{self.selected_route_index + 1}"
        route["label"] = self.route_label_var.get().strip()
        route["enabled"] = bool(self.route_enabled_var.get())
        route["baseUrl"] = self.route_base_url_var.get().strip()
        route["chatPath"] = "/chat/completions"
        route["responsePath"] = "/responses"
        route["modelsPath"] = "/models"
        route["apiKey"] = self.route_api_key_var.get().strip()
        route["modelId"] = self.route_model_id_var.get().strip()
        route["interactionMode"] = self.route_interaction_mode_var.get().strip() or "response:chat"
        route["headers"] = headers
        route["limits"] = limits
        self._refresh_route_list()
        self._refresh_model_selector()
        return True

    def _add_route(self) -> None:
        self._apply_route_form(silent=True)
        next_index = len(self.config_data["routes"]) + 1
        self.config_data["routes"].append(
            {
                "id": f"route{next_index}",
                "label": "",
                "enabled": True,
                "baseUrl": "",
                "apiKey": "",
                "modelId": "",
                "interactionMode": "response:chat",
                "headers": {},
                "limits": {},
            }
        )
        self.selected_route_index = len(self.config_data["routes"]) - 1
        self._refresh_route_list()
        self._load_selected_route_into_form()

    def _remove_route(self) -> None:
        if len(self.config_data["routes"]) <= 1:
            messagebox.showinfo(APP_TITLE, "至少保留一个路由。")
            return
        del self.config_data["routes"][self.selected_route_index]
        self.selected_route_index = max(0, self.selected_route_index - 1)
        self._refresh_route_list()
        self._refresh_model_selector()
        self._load_selected_route_into_form()

    def _collect_config_from_form(self) -> bool:
        if not self._apply_route_form(silent=False):
            return False
        try:
            port = int(self.proxy_port_var.get().strip())
            timeout = float(self.proxy_timeout_var.get().strip())
        except ValueError:
            messagebox.showerror(APP_TITLE, "Port 和 Request Timeout 必须是数字。")
            return False

        selected_model = self._selected_model_option()
        self.config_data["proxy"] = {
            "host": self.proxy_host_var.get().strip() or "127.0.0.1",
            "port": port,
            "requestTimeout": timeout,
            "defaultRoute": selected_model["routeId"] if selected_model else "",
            "defaultModel": selected_model["modelId"] if selected_model else "",
            "debug": bool(self.debug_var.get()),
        }
        self.address_var.set(f"http://{self.config_data['proxy']['host']}:{port}")
        return True

    def _selected_model_option(self) -> dict[str, str] | None:
        selected_display = self.model_selector_var.get().strip()
        for item in self.model_options:
            if item["display"] == selected_display:
                return item
        return self.model_options[0] if self.model_options else None

    def _on_model_selected(self, _event: object) -> None:
        selected = self._selected_model_option()
        if not selected:
            return
        self.config_data["proxy"]["defaultRoute"] = selected["routeId"]
        self.config_data["proxy"]["defaultModel"] = selected["modelId"]
        self.current_model_var.set(selected["modelId"])
        self.current_route_var.set(selected["routeId"])
        self._write_debug_log(f"Selected default model: {selected['modelId']} via route {selected['routeId']}")

    def _on_proxy_toggle(self) -> None:
        if self.proxy_enabled_var.get():
            self._start_server()
        else:
            self._stop_server()

    def _open_config(self) -> None:
        path = filedialog.askopenfilename(
            title="Open proxy config JSON",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"读取配置失败: {exc}")
            return
        self.config_path = Path(path)
        self.config_path_var.set(str(self.config_path.resolve()))
        self.config_data = normalize_config(data)
        self.selected_route_index = 0
        self._load_config_into_form()
        self._write_debug_log(f"Opened config: {self.config_path}")

    def _save_config(self) -> bool:
        if not self._collect_config_from_form():
            return False
        if self.config_path == DEFAULT_CONFIG_PATH and not self.config_path.exists():
            suggested = filedialog.asksaveasfilename(
                title="Save proxy config JSON",
                defaultextension=".json",
                initialfile=self.config_path.name,
                filetypes=[("JSON files", "*.json")],
            )
            if suggested:
                self.config_path = Path(suggested)
            elif self.config_path == DEFAULT_CONFIG_PATH:
                return False
        try:
            self.config_path.write_text(json.dumps(self.config_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"保存配置失败: {exc}")
            return False
        self.config_path_var.set(str(self.config_path.resolve()))
        self._write_debug_log(f"Saved config: {self.config_path}")
        return True

    def _start_server(self) -> None:
        if self.server is not None:
            self.proxy_enabled_var.set(True)
            self._render_proxy_toggle()
            return
        if not self._collect_config_from_form():
            self.proxy_enabled_var.set(False)
            self._render_proxy_toggle()
            return
        if not self._save_config():
            self.proxy_enabled_var.set(False)
            self._render_proxy_toggle()
            return
        try:
            self._open_debug_log_file()
            config = ProxyConfig.from_json_file(self.config_path)
            self.server = create_server(config, event_logger=self._enqueue_event)
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"启动失败: {exc}")
            self.server = None
            self.proxy_enabled_var.set(False)
            self._render_proxy_toggle()
            self.debug_log_path = None
            return

        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.status_var.set("Running")
        self.proxy_enabled_var.set(True)
        self._render_proxy_toggle()
        self.address_var.set(f"http://{config.host}:{self.server.server_address[1]}")
        self._write_debug_log(f"Proxy started on {self.address_var.get()}")

    def _stop_server(self) -> None:
        if self.server is None:
            self.proxy_enabled_var.set(False)
            self._render_proxy_toggle()
            return
        server = self.server
        self.server = None
        try:
            server.shutdown()
            server.server_close()
        finally:
            self.status_var.set("Stopped")
            self.proxy_enabled_var.set(False)
            self._render_proxy_toggle()
            self._write_debug_log("Proxy stopped")
            self.debug_log_path = None

    def _enqueue_event(self, payload: dict[str, Any]) -> None:
        self.event_queue.put(payload)

    def _poll_events(self) -> None:
        while True:
            try:
                payload = self.event_queue.get_nowait()
            except queue.Empty:
                break
            self._handle_event(payload)
        self.root.after(180, self._poll_events)

    def _handle_event(self, payload: dict[str, Any]) -> None:
        event = payload.get("event", "event")
        level = payload.get("level", "info")
        route_id = payload.get("route_id") or payload.get("routeId")
        model = payload.get("model")
        if route_id:
            self.current_route_var.set(str(route_id))
        if model:
            self.current_model_var.set(str(model))
        self._write_debug_log(json.dumps(payload, ensure_ascii=False))

        if level == "error":
            self.status_var.set("Error")
        elif self.server is not None:
            self.status_var.set("Running")
        self._render_proxy_toggle()

    def _on_close(self) -> None:
        self._stop_server()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    ProxyDesktopApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
