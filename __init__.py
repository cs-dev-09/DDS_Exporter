import os
import json
import re
import subprocess
import tempfile
import shutil
import concurrent.futures
import substance_painter
import substance_painter.application
import substance_painter.textureset
import substance_painter.event
import substance_painter.export
import substance_painter.project
import substance_painter.resource
import substance_painter.ui

IS_QT5 = substance_painter.application.version_info() < (10, 1, 0)
if IS_QT5:
    from PySide2 import QtWidgets, QtCore, QtGui
else:
    from PySide6 import QtWidgets, QtCore, QtGui

# --- CONFIGURATION ---
__version__ = "1.0.4"

# Dynamically locate the plugin's root directory
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))

# Point to the bundled nvcompress.exe inside the "bin" subfolder
NVTT_EXECUTABLE = os.path.join(PLUGIN_DIR, "bin", "nvcompress.exe")

# Display name → nvcompress flag mapping
FORMAT_MAP = {
    "DXT1 (BC1)": "-bc1",
    "DXT5 (BC3)": "-bc3",
    "BC5":        "-bc5",
    "BC7":        "-bc7",
}

FORMAT_TOOLTIPS = {
    "DXT1 (BC1)": "No alpha — best for opaque color maps, masks",
    "DXT5 (BC3)": "Interpolated alpha — for textures with transparency",
    "BC5":        "Two channel — ideal for normal maps (XY only)",
    "BC7":        "High quality — best overall, supports full alpha",
}

class NVTTWorker(QtCore.QThread):
    """Background thread to process DDS conversion and per-map image scaling."""
    progress_update = QtCore.Signal(int)
    finished_success = QtCore.Signal(int)
    finished_with_errors = QtCore.Signal(int, int, str)

    def __init__(self, exported_files, temp_dir, final_out_dir, exe_path, global_res, global_format, ts_settings, mipmap_options):
        super().__init__()
        self.exported_files = exported_files
        self.temp_dir = temp_dir
        self.final_out_dir = final_out_dir
        self.exe_path = exe_path
        self.global_res = global_res
        self.global_format = global_format 
        self.ts_settings = ts_settings 
        self.mipmap_options = mipmap_options

        # --- PRECOMPUTED ONCE PER RUN ---
        self.global_res_int = int(global_res)
        self._sorted_ts_names = sorted(self.ts_settings.keys(), key=len, reverse=True)
        self._compiled_rules = self._compile_rules()

    def _compile_rules(self):
        """Turn each texture set's map-name templates into compiled regexes once."""
        compiled = {}
        for ts_name, ts_data in self.ts_settings.items():
            rule_list = []
            for tmpl, rules in ts_data.get("rules", {}).items():
                safe_tmpl = re.escape(tmpl)
                regex_pattern = re.sub(r'\\\$[a-zA-Z0-9]+', '.*', safe_tmpl)
                regex_pattern = re.compile(f"^{regex_pattern}$", re.IGNORECASE)
                is_normal_tmpl = "norm" in tmpl.lower() or "_n" in tmpl.lower()
                rule_list.append((regex_pattern, rules, is_normal_tmpl))
            compiled[ts_name] = rule_list
        return compiled

    def _find_texture_set(self, base_name):
        for ts_name in self._sorted_ts_names:
            if ts_name in base_name:
                return ts_name
        return None

    def _process_one(self, file):
        """Resolve rules, resize if needed, and run nvcompress for a single exported file."""
        input_file = os.path.join(self.temp_dir, file)
        output_file = os.path.join(self.final_out_dir, file.replace(".png", ".dds"))
        base_name = os.path.splitext(file)[0]

        # --- IDENTIFY TEXTURE SET ---
        matching_ts = self._find_texture_set(base_name)

        if matching_ts:
            ts_data = self.ts_settings[matching_ts]
            comp_format = ts_data["fallback"]["comp"]
            target_res_str = ts_data["fallback"]["res"]
            compiled_rules = self._compiled_rules.get(matching_ts, [])
        else:
            comp_format = "Global"
            target_res_str = "Global"
            compiled_rules = []

        is_normal = False

        # --- DYNAMIC MATCHING ENGINE ---
        for regex_pattern, rules, is_normal_tmpl in compiled_rules:
            if regex_pattern.match(base_name):
                comp_format = rules["comp"]
                target_res_str = rules["res"]
                is_normal = is_normal_tmpl
                break

        if not is_normal and ("normal" in base_name.lower() or "_n" in base_name.lower()):
            is_normal = True

        # --- RESOLUTION & FORMAT RESIZING ENGINE ---
        target_res_int = self.global_res_int if target_res_str == "Global" else int(target_res_str)
        resolved_comp = self.global_format if comp_format == "Global" else comp_format
        final_comp_format = FORMAT_MAP.get(resolved_comp, resolved_comp)

        if target_res_int != self.global_res_int:
            try:
                img = QtGui.QImage(input_file)
                if not img.isNull():
                    max_dim = max(img.width(), img.height())
                    if max_dim != target_res_int:
                        scale_factor = target_res_int / max_dim
                        new_w = max(1, int(img.width() * scale_factor))
                        new_h = max(1, int(img.height() * scale_factor))

                        scaled_img = img.scaled(new_w, new_h, QtCore.Qt.IgnoreAspectRatio, QtCore.Qt.SmoothTransformation)
                        scaled_img.save(input_file)
            except Exception as e:
                print(f"Warning: Failed to resize {file}. Error: {e}")

        # --- APPLY NVTT COMMANDS ---
        command = [self.exe_path, final_comp_format]

        if not self.mipmap_options["generate"]:
            command.append("-nomips")
        else:
            filter_val = self.mipmap_options['filter'].lower()
            if filter_val == "mitchell":
                filter_val = "mitchell-netravali"
            
            if filter_val in ["box", "triangle", "kaiser", "mitchell-netravali"]:
                command.extend(["-mipfilter", filter_val])

            if self.mipmap_options["min_size"] > 1:
                command.extend(["-min-mip-size", str(self.mipmap_options["min_size"])])

            if self.mipmap_options["max_count"] > 0:
                command.extend(["-max-mip-count", str(self.mipmap_options["max_count"])])

            is_color_map = any(kw in base_name.lower() for kw in ["basecolor", "diffuse", "albedo"])
            if self.mipmap_options["gamma"] and is_color_map:
                command.append("-color")

            if self.mipmap_options["premult"] and is_color_map:
                command.append("-alpha")

        # Removed -normal flag , as it can cause unexpected channel normalization artifacts.

        command.extend([input_file, output_file])

        subprocess.run(command, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        return file

    def run(self):
        total_files = len(self.exported_files)
        if total_files == 0:
            self.finished_success.emit(0)
            return

        max_workers = min(8, max(1, os.cpu_count() or 4), total_files)
        failed_files = []

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_file = {executor.submit(self._process_one, f): f for f in self.exported_files}
                completed = 0
                for future in concurrent.futures.as_completed(future_to_file):
                    file = future_to_file[future]
                    try:
                        future.result()
                    except subprocess.CalledProcessError as e:
                        failed_files.append(f"{file}: {e}")
                    except Exception as e:
                        failed_files.append(f"{file}: {e}")

                    completed += 1
                    progress_percent = int((completed / total_files) * 100)
                    self.progress_update.emit(progress_percent)

            succeeded = total_files - len(failed_files)
            if failed_files:
                error_log = "\n".join(failed_files)
                self.finished_with_errors.emit(succeeded, len(failed_files), error_log)
            else:
                self.finished_success.emit(total_files)
        except Exception as e:
            self.finished_with_errors.emit(0, total_files, str(e))

class CollapsibleGroupWidget(QtWidgets.QWidget):
    toggled = QtCore.Signal(bool)

    def __init__(self, title, is_checked=True, parent=None):
        super().__init__(parent)
        
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 15, 0, 0)
        layout.setSpacing(2)
        
        self.header_layout = QtWidgets.QHBoxLayout()
        self.toggle_btn = QtWidgets.QToolButton()
        self.toggle_btn.setArrowType(QtCore.Qt.RightArrow)
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setChecked(False)
        self.toggle_btn.setStyleSheet("border: none; background: transparent; padding: 2px;")
        
        self.title_label = QtWidgets.QLabel(title)
        font = self.title_label.font()
        font.setBold(True)
        self.title_label.setFont(font)
        
        self.header_layout.addWidget(self.toggle_btn)
        self.header_layout.addWidget(self.title_label)
        self.header_layout.addStretch()
        
        self.content_widget = QtWidgets.QWidget()
        self.content_layout = QtWidgets.QGridLayout(self.content_widget)
        self.content_layout.setContentsMargins(30, 5, 5, 10) 
        self.content_widget.setVisible(False)
        
        layout.addLayout(self.header_layout)
        layout.addWidget(self.content_widget)
        
        self.toggle_btn.toggled.connect(self.on_toggle)

    def on_toggle(self, checked):
        self.toggle_btn.setArrowType(QtCore.Qt.DownArrow if checked else QtCore.Qt.RightArrow)
        self.content_widget.setVisible(checked)
        
    def isChecked(self):
        return True
        
    def setChecked(self, checked):
        pass

SUBSTANCE_STYLESHEET = """
QWidget {
    background-color: #2b2b2b;
    color: #d9d9d9;
    font-family: "Segoe UI", "Open Sans", sans-serif;
    font-size: 11px;
}
QLabel, QCheckBox, QToolButton {
    background: transparent;
}
QComboBox, QLineEdit {
    background-color: #1e1e1e;
    border: 1px solid #3c3c3c;
    border-radius: 2px;
    padding: 3px 5px;
}
QSpinBox {
    background-color: #1e1e1e;
    border: 1px solid #3c3c3c;
    border-radius: 2px;
}
QComboBox:hover, QLineEdit:hover, QSpinBox:hover {
    border: 1px solid #5a5a5a;
}
QPushButton {
    background-color: #3e3e3e;
    border: 1px solid #5a5a5a;
    border-radius: 2px;
    padding: 5px 15px;
}
QPushButton:hover {
    background-color: #4d4d4d;
    border: 1px solid #777777;
}
QPushButton:pressed {
    background-color: #0078d7;
    border: 1px solid #0078d7;
    color: white;
}
QProgressBar {
    background-color: #1e1e1e;
    border: 1px solid #3c3c3c;
    border-radius: 2px;
    text-align: center;
}
QProgressBar::chunk {
    background-color: #0078d7;
}
QScrollArea {
    border: none;
    background-color: #2b2b2b;
}
QCheckBox::indicator {
    width: 14px;
    height: 14px;
    background-color: #1e1e1e;
    border: 1px solid #3c3c3c;
    border-radius: 2px;
}
QCheckBox::indicator:checked {
    background-color: #0078d7;
    border: 1px solid #0078d7;
}
QCheckBox::indicator:hover {
    border: 1px solid #5a5a5a;
}
"""

class SmartPathComboBox(QtWidgets.QComboBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        self.setMinimumWidth(100)
        self.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(1)
        self.full_path = ""
        self.lineEdit().installEventFilter(self)
        self.lineEdit().editingFinished.connect(self._on_edit_finished)
        self.currentIndexChanged.connect(self._on_index_changed)

    def _on_index_changed(self, index):
        if index >= 0:
            self.set_path(self.itemText(index))

    def _on_edit_finished(self):
        text = self.lineEdit().text()
        if "…" not in text and "..." not in text:
            self.full_path = text
            self.update_elision()

    def update_elision(self):
        if self.full_path and not self.lineEdit().hasFocus():
            metrics = self.lineEdit().fontMetrics()
            elided = metrics.elidedText(self.full_path, QtCore.Qt.ElideMiddle, self.width() - 25)
            self.lineEdit().blockSignals(True)
            self.lineEdit().setText(elided)
            self.lineEdit().blockSignals(False)

    def eventFilter(self, obj, event):
        if obj == self.lineEdit():
            if event.type() == QtCore.QEvent.FocusIn:
                self.lineEdit().blockSignals(True)
                self.lineEdit().setText(self.full_path)
                self.lineEdit().blockSignals(False)
            elif event.type() == QtCore.QEvent.FocusOut:
                self.update_elision()
            elif event.type() == QtCore.QEvent.Resize:
                self.update_elision()
        return super().eventFilter(obj, event)

    def set_path(self, path):
        self.full_path = path
        self.update_elision()

    def text(self):
        text = self.lineEdit().text()
        return self.full_path if ("…" in text or "..." in text) else text

    def setText(self, path):
        self.set_path(path)

    def add_to_history(self, path):
        if not path: return
        path = path.replace('\\', '/')
        items = [self.itemText(i) for i in range(self.count())]
        if path in items:
            items.remove(path)
        items.insert(0, path)
        items = items[:5]
        self.blockSignals(True)
        self.clear()
        self.addItems(items)
        self.set_path(path)
        self.blockSignals(False)
        
    def get_history(self):
        return [self.itemText(i) for i in range(self.count())]

class TextureSetWidget(QtWidgets.QWidget):
    """Custom Accordion-style widget for individual texture sets"""
    export_toggled = QtCore.Signal(str, bool)

    def __init__(self, ts_name, is_exported=True, parent=None):
        super().__init__(parent)
        self.ts_name = ts_name
        
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        
        self.header_layout = QtWidgets.QHBoxLayout()
        self.toggle_btn = QtWidgets.QToolButton()
        self.toggle_btn.setArrowType(QtCore.Qt.RightArrow)
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setStyleSheet("border: none; background: transparent; padding: 2px;")
        
        self.export_chk = QtWidgets.QCheckBox(ts_name)
        self.export_chk.setChecked(is_exported)
        
        self.header_layout.addWidget(self.toggle_btn)
        self.header_layout.addWidget(self.export_chk)
        self.header_layout.addStretch()
        
        self.content_widget = QtWidgets.QWidget()
        self.content_layout = QtWidgets.QGridLayout(self.content_widget)
        self.content_layout.setContentsMargins(30, 5, 5, 10) 
        self.content_widget.setVisible(False)
        
        layout.addLayout(self.header_layout)
        layout.addWidget(self.content_widget)
        
        self.toggle_btn.toggled.connect(self.on_toggle)
        self.export_chk.toggled.connect(lambda checked: self.export_toggled.emit(self.ts_name, checked))

    def on_toggle(self, checked):
        self.toggle_btn.setArrowType(QtCore.Qt.DownArrow if checked else QtCore.Qt.RightArrow)
        self.content_widget.setVisible(checked)

class DDSExporterWidget(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.is_loading_ui = True 
        self.temp_dir = None
        self.setWindowTitle("DDS Exporter")
        self.preset_data = {} 
        self.ts_settings = {} 
        self.ts_widgets = {} 

        self._save_timer = QtCore.QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._write_state_to_disk)

        try:
            self.setup_ui()
            self.populate_presets()
            
            self.preset_combo.currentTextChanged.connect(self.update_rules_ui)
            if self.preset_combo.count() > 0:
                self.update_rules_ui(self.preset_combo.currentText())
                
            self.is_loading_ui = False
            
            if substance_painter.project.is_open():
                self.load_state()
                self.populate_texture_sets()
        except Exception as e:
            print(f"NVTT Init Error: {e}")

    def setup_ui(self):
        self.setStyleSheet(SUBSTANCE_STYLESHEET)
        
        main_layout = QtWidgets.QVBoxLayout(self)
        main_layout.setContentsMargins(10, 10, 10, 10)
        
        # --- TOP STATIC AREA ---
        dir_layout = QtWidgets.QHBoxLayout()
        self.dir_input = SmartPathComboBox()
        self.dir_input.lineEdit().setPlaceholderText("Select output directory...")
        self.dir_input.lineEdit().textChanged.connect(self.save_state) 
        self.dir_btn = QtWidgets.QPushButton("Browse")
        self.dir_btn.clicked.connect(self.browse_directory)
        dir_layout.addWidget(self.dir_input)
        dir_layout.addWidget(self.dir_btn)
        main_layout.addLayout(dir_layout)

        grid_layout = QtWidgets.QGridLayout()
        grid_layout.setColumnStretch(0, 0)
        grid_layout.setColumnStretch(1, 1)
        
        grid_layout.addWidget(QtWidgets.QLabel("Export Preset:"), 0, 0)
        self.preset_combo = QtWidgets.QComboBox()
        self.preset_combo.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        self.preset_combo.setMinimumWidth(100)
        grid_layout.addWidget(self.preset_combo, 0, 1)
        
        grid_layout.addWidget(QtWidgets.QLabel("Global Resolution:"), 1, 0)
        self.res_combo = QtWidgets.QComboBox()
        self.res_combo.setMinimumWidth(100)
        self.resolutions = {"8192": 13, "4096": 12, "2048": 11, "1024": 10, "512": 9, "256": 8}
        self.res_combo.addItems(list(self.resolutions.keys()))
        self.res_combo.setCurrentText("2048")
        self.res_combo.currentTextChanged.connect(self.save_state) 
        grid_layout.addWidget(self.res_combo, 1, 1)

        grid_layout.addWidget(QtWidgets.QLabel("Global Format:"), 2, 0)
        self.global_format_combo = QtWidgets.QComboBox()
        self.global_format_combo.setMinimumWidth(100)
        for name in FORMAT_MAP.keys():
            self.global_format_combo.addItem(name)
        self.global_format_combo.setCurrentText("BC7")
        # Add tooltips per item
        for i, name in enumerate(FORMAT_MAP.keys()):
            self.global_format_combo.setItemData(i, FORMAT_TOOLTIPS.get(name, ""), QtCore.Qt.ToolTipRole)
        self.global_format_combo.currentTextChanged.connect(self.save_state)
        grid_layout.addWidget(self.global_format_combo, 2, 1)

        main_layout.addLayout(grid_layout)
        
        self.ts_header_label = QtWidgets.QLabel("Texture Sets / Per-Map Rules")
        main_layout.addWidget(self.ts_header_label)
        
        # --- SCROLLABLE TEXTURE SETS ---
        self.ts_container_widget = QtWidgets.QWidget()
        self.ts_container_layout = QtWidgets.QVBoxLayout(self.ts_container_widget)
        self.ts_container_layout.setContentsMargins(0, 0, 0, 0)
        self.ts_container_layout.setSpacing(2)
        
        scroll_area = QtWidgets.QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QtWidgets.QFrame.NoFrame) 
        scroll_area.setWidget(self.ts_container_widget)
        
        main_layout.addWidget(scroll_area, stretch=1)
        
        # --- BOTTOM STATIC AREA ---
        
        self.mipmap_group = CollapsibleGroupWidget("Mipmap Options")
        self.mipmap_group.toggled.connect(self.save_state) 
        mipmap_layout = self.mipmap_group.content_layout
        mipmap_layout.setColumnStretch(0, 1)
        mipmap_layout.setColumnStretch(1, 0)

        mipmap_layout.addWidget(QtWidgets.QLabel("Minimum Mipmap Size"), 0, 0)
        self.min_mip_spin = QtWidgets.QSpinBox()
        self.min_mip_spin.setRange(1, 8192)
        self.min_mip_spin.setValue(4)
        self.min_mip_spin.setSuffix(" px")
        self.min_mip_spin.valueChanged.connect(self.save_state) 
        mipmap_layout.addWidget(self.min_mip_spin, 0, 1)
        
        mipmap_layout.addWidget(QtWidgets.QLabel("Maximum Mipmap Count"), 1, 0)
        self.max_mip_spin = QtWidgets.QSpinBox()
        self.max_mip_spin.setRange(0, 20)
        self.max_mip_spin.setSpecialValueText("MAX") 
        self.max_mip_spin.setValue(0)
        self.max_mip_spin.valueChanged.connect(self.save_state) 
        mipmap_layout.addWidget(self.max_mip_spin, 1, 1)
        
        self.gamma_chk = QtWidgets.QCheckBox("Gamma Correct")
        self.gamma_chk.setChecked(True)
        self.gamma_chk.stateChanged.connect(self.save_state) 
        mipmap_layout.addWidget(self.gamma_chk, 2, 0, 1, 2)
        
        self.premult_chk = QtWidgets.QCheckBox("Premultiplied Alpha Blending")
        self.premult_chk.setChecked(True)
        self.premult_chk.stateChanged.connect(self.save_state) 
        mipmap_layout.addWidget(self.premult_chk, 3, 0, 1, 2)
        
        mipmap_layout.addWidget(QtWidgets.QLabel("Filter Type"), 4, 0)
        self.filter_combo = QtWidgets.QComboBox()
        self.filter_combo.addItems(["Box", "Triangle", "Kaiser", "Mitchell"])
        self.filter_combo.setCurrentText("Mitchell")
        self.filter_combo.currentTextChanged.connect(self.save_state) 
        mipmap_layout.addWidget(self.filter_combo, 4, 1)
        main_layout.addWidget(self.mipmap_group)
        
        # --- STICKY FOOTER ---
        export_h_layout = QtWidgets.QHBoxLayout()
        self.export_btn = QtWidgets.QPushButton("Export to DDS")
        export_h_layout.addStretch()
        export_h_layout.addWidget(self.export_btn)
        export_h_layout.addStretch()
        
        main_layout.addLayout(export_h_layout)
        
        self.export_btn.clicked.connect(self.start_export_process)

        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        main_layout.addWidget(self.progress_bar)

        self.version_layout = QtWidgets.QHBoxLayout()
        self.version_layout.addStretch()
        
        self.update_btn = QtWidgets.QPushButton("Check for Updates")
        self.update_btn.setStyleSheet("color: #4CAF50; border: none; font-size: 10px; background: transparent; text-decoration: underline;")
        self.update_btn.setCursor(QtCore.Qt.PointingHandCursor)
        self.update_btn.clicked.connect(self.check_for_updates)
        self.version_layout.addWidget(self.update_btn)

        version_label = QtWidgets.QLabel(f"v{__version__}")
        version_label.setStyleSheet("color: gray; font-size: 10px; padding: 0px;")
        self.version_layout.addWidget(version_label)
        
        main_layout.addLayout(self.version_layout)
        

    def check_for_updates(self):
        repo = "cs-dev-09/DDS_Exporter" 
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        
        self.update_btn.setText("Checking...")
        self.update_btn.setEnabled(False)
        QtWidgets.QApplication.processEvents()
        
        try:
            # Use curl to bypass Substance Painter's embedded Python socket restrictions (WinError 10013)
            result = subprocess.run(
                ["curl", "-s", url], 
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW
            )
            
            if not result.stdout:
                QtWidgets.QMessageBox.warning(self, "Update Check Failed", "Failed to retrieve data from GitHub.")
                return
                
            data = json.loads(result.stdout.decode("utf-8", errors="ignore"))
            
            if "message" in data and "Not Found" in data["message"]:
                QtWidgets.QMessageBox.warning(self, "Update Check", "Could not find releases for this repository on GitHub.")
                return
                
            raw_tag = data.get("tag_name", "")
            match = re.search(r'(\d+\.\d+\.\d+)', raw_tag)
            latest_version = match.group(1) if match else raw_tag.lstrip("v")
            
            if not latest_version:
                QtWidgets.QMessageBox.warning(self, "Update Check", "Could not parse version from GitHub. Make sure you have created a Release.")
                return
                
            if latest_version != __version__:
                msg = QtWidgets.QMessageBox(self)
                msg.setWindowTitle("Update Available")
                msg.setText(f"A new version (v{latest_version}) is available!\nYou are currently using v{__version__}.")
                msg.setInformativeText("Would you like to open the GitHub releases page to download it?")
                msg.setStandardButtons(QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No)
                if msg.exec_() == QtWidgets.QMessageBox.Yes:
                    QtGui.QDesktopServices.openUrl(QtCore.QUrl(data.get("html_url", "")))
            else:
                QtWidgets.QMessageBox.information(self, "Up to Date", f"You are using the latest version (v{__version__}).")
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "Update Check Failed", f"Could not check for updates.\nError: {e}")
        finally:
            self.update_btn.setText("Check for Updates")
            self.update_btn.setEnabled(True)

    def populate_texture_sets(self):
        if not substance_painter.project.is_open():
            return
            
        was_loading = getattr(self, 'is_loading_ui', False)
        self.is_loading_ui = True 
            
        while self.ts_container_layout.count():
            item = self.ts_container_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.ts_widgets.clear()
        self.ts_settings.clear()
        
        for ts in substance_painter.textureset.all_texture_sets():
            ts_name = ts.name()
            if ts_name not in self.ts_settings:
                self.ts_settings[ts_name] = {
                    "export": True, 
                    "rules": {}, 
                    "fallback": {"res": "Global", "comp": "Global"} 
                }
            
            is_exported = self.ts_settings[ts_name]["export"]
            ts_widget = TextureSetWidget(ts_name, is_exported, parent=self.ts_container_widget)
            ts_widget.export_toggled.connect(self.on_ts_export_toggled)
            
            self.ts_container_layout.addWidget(ts_widget)
            self.ts_widgets[ts_name] = ts_widget
            
        self.ts_container_layout.addStretch()
            
        if self.preset_combo.count() > 0:
            self.update_rules_ui(self.preset_combo.currentText())

        self.is_loading_ui = was_loading

    def on_ts_export_toggled(self, ts_name, checked):
        if self.is_loading_ui: return
        if ts_name in self.ts_settings:
            self.ts_settings[ts_name]["export"] = checked
            self.save_state()

    def populate_presets(self):
        self.preset_data.clear()
        self.preset_combo.clear()
        for shelf in substance_painter.resource.Shelves.all():
            export_presets_dir = f"{shelf.path()}/export-presets"
            if not os.path.isdir(export_presets_dir): continue
            for filename in os.listdir(export_presets_dir):
                if filename.endswith(".spexp"):
                    name = os.path.splitext(filename)[0]
                    filepath = os.path.join(export_presets_dir, filename)
                    preset_id = substance_painter.resource.ResourceID(context=shelf.name(), name=name)
                    self.preset_data[name] = {"url": preset_id.url(), "filepath": filepath}
                    self.preset_combo.addItem(name)

    def get_preset_maps(self, filepath):
        try:
            with open(filepath, 'rb') as f:
                raw_bytes = f.read()
            clean_bytes = raw_bytes.replace(b'\x00', b'')
            raw_text = clean_bytes.decode('utf-8', 'ignore')
            maps = []
            maps.extend(re.findall(r'"fileName"\s*:\s*"([^"]+)"', raw_text))
            maps.extend(re.findall(r'<fileName>\s*([^<]+)\s*</fileName>', raw_text))
            maps.extend(re.findall(r'fileName\s*=\s*"([^"]+)"', raw_text))
            if not maps:
                maps.extend(re.findall(r'([a-zA-Z0-9_-]*\$textureSet[a-zA-Z0-9_-]*)', raw_text))
                maps.extend(re.findall(r'([a-zA-Z0-9_-]*\$project[a-zA-Z0-9_-]*)', raw_text))
                maps.extend(re.findall(r'([a-zA-Z0-9_-]*\$mesh[a-zA-Z0-9_-]*)', raw_text))
            seen = set()
            return [x for x in maps if not (x in seen or seen.add(x))]
        except Exception as e:
            print(f"DDS Exporter: Error parsing preset '{filepath}': {e}")
            return []

    def update_rules_ui(self, preset_name):
        was_loading = getattr(self, 'is_loading_ui', False)
        
        if not was_loading:
            for ts_name in self.ts_settings:
                self.ts_settings[ts_name]["rules"] = {}
                self.ts_settings[ts_name]["fallback"] = {"res": "Global", "comp": "Global"}
        
        self.is_loading_ui = True 
        
        filepath = self.preset_data.get(preset_name, {}).get("filepath")
        if not filepath:
            self.is_loading_ui = was_loading
            return
            
        map_templates = self.get_preset_maps(filepath)
        formats_pool = ["Global"] + list(FORMAT_MAP.keys())
        res_pool = ["Global", "8192", "4096", "2048", "1024", "512", "256", "128", "64", "32"]

        for ts_name, widget in self.ts_widgets.items():
            layout = widget.content_layout
            
            for i in reversed(range(layout.count())):
                w = layout.itemAt(i).widget()
                if w:
                    w.hide()
                    layout.removeWidget(w)
                    w.deleteLater()
                
            layout.addWidget(QtWidgets.QLabel("Map Output"), 0, 0)
            layout.addWidget(QtWidgets.QLabel("Target Size"), 0, 1)
            layout.addWidget(QtWidgets.QLabel("Format"), 0, 2)
            
            layout.setColumnStretch(0, 1)
            layout.setColumnStretch(1, 0)
            layout.setColumnStretch(2, 0)
            
            ts_rules = self.ts_settings[ts_name].get("rules", {})
            
            row = 1
            for tmpl in map_templates:
                if tmpl not in ts_rules:
                    ts_rules[tmpl] = {"res": "Global", "comp": "Global"}
                    
                rule = ts_rules[tmpl]
                
                lbl = QtWidgets.QLabel(tmpl)
                lbl.setWordWrap(True)
                
                res_combo = QtWidgets.QComboBox()
                res_combo.setMinimumWidth(80)
                res_combo.addItems(res_pool)
                res_combo.setCurrentText(rule["res"])
                res_combo.currentTextChanged.connect(lambda val, t_set=ts_name, t_tmpl=tmpl: self.on_rule_value_changed(t_set, t_tmpl, "res", val))
                
                comp_combo = QtWidgets.QComboBox()
                comp_combo.setMinimumWidth(80)
                comp_combo.addItems(formats_pool)
                for ci, fname in enumerate(formats_pool):
                    comp_combo.setItemData(ci, FORMAT_TOOLTIPS.get(fname, ""), QtCore.Qt.ToolTipRole)
                comp_combo.setCurrentText(rule["comp"])
                comp_combo.currentTextChanged.connect(lambda val, t_set=ts_name, t_tmpl=tmpl: self.on_rule_value_changed(t_set, t_tmpl, "comp", val))
                
                layout.addWidget(lbl, row, 0)
                layout.addWidget(res_combo, row, 1)
                layout.addWidget(comp_combo, row, 2)
                row += 1

            
            self.ts_settings[ts_name]["rules"] = ts_rules

        self.is_loading_ui = was_loading
        if not self.is_loading_ui:
            self.save_state()

    def on_rule_value_changed(self, ts_name, tmpl, key, value):
        if self.is_loading_ui: return
        self.ts_settings[ts_name]["rules"][tmpl][key] = value
        self.save_state()

    def get_global_prefs_path(self):
        return os.path.join(os.path.expanduser('~'), 'Documents', 'SP_NVTT_Settings.json')

    def save_state(self):
        if getattr(self, 'is_loading_ui', False): return
        self._save_timer.start()

    def _write_state_to_disk(self):
        # --- Per-project settings → saved inside .spp via Metadata API ---
        if substance_painter.project.is_open():
            try:
                meta = substance_painter.project.Metadata("DDS_Exporter")
                project_state = {
                    "output_dir": self.dir_input.text(),
                    "preset": self.preset_combo.currentText(),
                    "global_res": self.res_combo.currentText(),
                    "global_format": self.global_format_combo.currentText(),
                    "ts_settings": self.ts_settings
                }
                meta.set("settings", project_state)
            except Exception as e:
                print(f"DDS Exporter: Failed to save project metadata: {e}")

        # --- Global defaults → saved to JSON file ---
        global_state = {
            "mipmap": {
                "generate": self.mipmap_group.isChecked(),
                "min_size": self.min_mip_spin.value(),
                "max_count": self.max_mip_spin.value(),
                "gamma": self.gamma_chk.isChecked(),
                "premult": self.premult_chk.isChecked(),
                "filter": self.filter_combo.currentText()
            },
            "recent_paths": self.dir_input.get_history()
        }
        prefs_path = self.get_global_prefs_path()
        try:
            with open(prefs_path, 'w') as f:
                json.dump(global_state, f, indent=4)
        except Exception as e:
            print(f"DDS Exporter: Failed to save global prefs: {e}")

    def load_state(self):
        self.is_loading_ui = True

        # --- Load global defaults from JSON ---
        prefs_path = self.get_global_prefs_path()
        legacy_data = {}
        try:
            if os.path.exists(prefs_path):
                with open(prefs_path, 'r') as f:
                    legacy_data = json.load(f)
                if "mipmap" in legacy_data:
                    mip = legacy_data["mipmap"]
                    self.mipmap_group.setChecked(mip.get("generate", True))
                    self.min_mip_spin.setValue(mip.get("min_size", 4))
                    self.max_mip_spin.setValue(mip.get("max_count", 0))
                    self.gamma_chk.setChecked(mip.get("gamma", True))
                    self.premult_chk.setChecked(mip.get("premult", True))
                    self.filter_combo.setCurrentText(mip.get("filter", "Mitchell"))
                
                if "recent_paths" in legacy_data:
                    paths = legacy_data["recent_paths"]
                    self.dir_input.blockSignals(True)
                    self.dir_input.clear()
                    self.dir_input.addItems(paths)
                    self.dir_input.blockSignals(False)
        except Exception:
            pass

        # --- Load per-project settings from .spp Metadata ---
        if substance_painter.project.is_open():
            migrated = False
            try:
                meta = substance_painter.project.Metadata("DDS_Exporter")
                state = meta.get("settings")
            except Exception:
                state = None

            # --- One-time migration from legacy JSON ---
            if not state and legacy_data:
                proj_path = substance_painter.project.file_path()
                legacy_key = proj_path.replace("\\", "/").lower() if proj_path else None
                legacy_state = None
                if legacy_key:
                    legacy_state = legacy_data.get(legacy_key)
                if not legacy_state:
                    legacy_state = legacy_data.get(proj_path, legacy_data.get("UNSAVED_PROJECT"))
                if legacy_state and isinstance(legacy_state, dict) and "output_dir" in legacy_state:
                    state = legacy_state
                    migrated = True
                    # Also migrate mipmap from this project's old data
                    if "mipmap" in legacy_state:
                        mip = legacy_state["mipmap"]
                        self.mipmap_group.setChecked(mip.get("generate", True))
                        self.min_mip_spin.setValue(mip.get("min_size", 4))
                        self.max_mip_spin.setValue(mip.get("max_count", 0))
                        self.gamma_chk.setChecked(mip.get("gamma", True))
                        self.premult_chk.setChecked(mip.get("premult", True))
                        self.filter_combo.setCurrentText(mip.get("filter", "Mitchell"))

            if state:
                if "output_dir" in state:
                    self.dir_input.setText(state["output_dir"])
                if "preset" in state:
                    self.preset_combo.blockSignals(True)
                    self.preset_combo.setCurrentText(state["preset"])
                    self.preset_combo.blockSignals(False)
                    self.update_rules_ui(state["preset"])
                if "global_res" in state:
                    self.res_combo.setCurrentText(state["global_res"])
                if "global_format" in state:
                    self.global_format_combo.setCurrentText(state["global_format"])
                if "ts_settings" in state:
                    self.ts_settings = state["ts_settings"]

            # Save migrated data into project Metadata so it's not needed again
            if migrated:
                self.is_loading_ui = False
                self.save_state()
                self.is_loading_ui = True

        self.is_loading_ui = False

    def browse_directory(self):
        directory = QtWidgets.QFileDialog.getExistingDirectory(self, "Select Output Directory")
        if directory: 
            self.dir_input.setText(directory)
            self.dir_input.add_to_history(directory)
            self.save_state()

    def start_export_process(self):
        if not substance_painter.project.is_open():
            QtWidgets.QMessageBox.warning(self, "Error", "No project is currently open.")
            return
            
        final_out_dir = self.dir_input.text()
        if not final_out_dir or not os.path.exists(final_out_dir):
            QtWidgets.QMessageBox.warning(self, "Error", "Please select a valid output directory.")
            return
            
        self.dir_input.add_to_history(final_out_dir)
        self.save_state()
            
        if not os.path.exists(NVTT_EXECUTABLE):
            QtWidgets.QMessageBox.critical(self, "NVTT Missing", f"Could not find the bundled NVTT executable.\n\nPlease ensure your plugin folder contains the 'bin' folder with 'nvcompress.exe' here:\n\n{NVTT_EXECUTABLE}")
            return

        active_texture_sets = []
        for ts_name, widget in self.ts_widgets.items():
            if widget.export_chk.isChecked():
                active_texture_sets.append({"rootPath": ts_name})
                
        if not active_texture_sets:
            QtWidgets.QMessageBox.warning(self, "Error", "No texture sets are selected for export.")
            return

        self.export_btn.setEnabled(False)
        self.progress_bar.setValue(0)
        self.temp_dir = tempfile.mkdtemp(prefix="sp_dds_export_").replace("\\", "/")
        
        target_res_log2 = self.resolutions[self.res_combo.currentText()]
        selected_preset_name = self.preset_combo.currentText()
        selected_preset_url = self.preset_data[selected_preset_name]["url"]
        
        export_config = {
            "exportShaderParams": False,
            "exportPath": self.temp_dir,
            "defaultExportPreset": selected_preset_url,
            "exportList": active_texture_sets,
            "exportParameters": [{"parameters": {"fileFormat": "png", "bitDepth": "8", "dithering": True, "paddingAlgorithm": "infinite", "sizeLog2": [target_res_log2, target_res_log2]}}]
        }
        
        try:
            substance_painter.export.export_project_textures(export_config)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Export Error", str(e))
            self.cleanup_and_reset()
            return
            
        exported_files = [f for f in os.listdir(self.temp_dir) if f.endswith(".png")]
        if not exported_files:
            QtWidgets.QMessageBox.information(self, "Info", "No textures were exported.")
            self.cleanup_and_reset()
            return
            
        self.worker = NVTTWorker(
            exported_files, 
            self.temp_dir, 
            final_out_dir, 
            NVTT_EXECUTABLE, 
            self.res_combo.currentText(),
            self.global_format_combo.currentText(), 
            self.ts_settings, 
            {
                "generate": self.mipmap_group.isChecked(), 
                "min_size": self.min_mip_spin.value(), 
                "max_count": self.max_mip_spin.value(), 
                "gamma": self.gamma_chk.isChecked(), 
                "premult": self.premult_chk.isChecked(), 
                "filter": self.filter_combo.currentText()
            }
        )
        self.worker.progress_update.connect(self.update_progress)
        self.worker.finished_success.connect(self.on_success)
        self.worker.finished_with_errors.connect(self.on_partial_error)
        self.worker.start()

    def update_progress(self, val): self.progress_bar.setValue(val)
    
    def on_success(self, count):
        QtWidgets.QMessageBox.information(self, "Success", f"Successfully exported {count} textures.")
        self.cleanup_and_reset()
        
    def on_partial_error(self, succeeded, failed, error_log):
        msg = QtWidgets.QMessageBox(self)
        msg.setIcon(QtWidgets.QMessageBox.Warning)
        msg.setWindowTitle("Export Completed with Errors")
        msg.setText(f"{succeeded} succeeded, {failed} failed.")
        msg.setDetailedText(error_log)
        msg.exec_()
        self.cleanup_and_reset()
        
    def cleanup_and_reset(self):
        if self.temp_dir and os.path.exists(self.temp_dir): shutil.rmtree(self.temp_dir, ignore_errors=True)
        self.export_btn.setEnabled(True)
        self.progress_bar.setValue(0)

# --- PLUGIN LIFECYCLE HOOKS ---
plugin_widget = None
project_opened_handler = None
project_created_handler = None
project_edition_handler = None

def on_project_changed(event=None):
    if plugin_widget:
        plugin_widget.populate_texture_sets()
        plugin_widget.load_state()

def start_plugin():
    global plugin_widget, project_opened_handler, project_created_handler, project_edition_handler
    plugin_widget = DDSExporterWidget()
    substance_painter.ui.add_dock_widget(plugin_widget)
    
    project_opened_handler = substance_painter.event.DISPATCHER.connect(
        substance_painter.event.ProjectOpened, on_project_changed
    )
    project_created_handler = substance_painter.event.DISPATCHER.connect(
        substance_painter.event.ProjectCreated, on_project_changed
    )
    project_edition_handler = substance_painter.event.DISPATCHER.connect(
        substance_painter.event.ProjectEditionEntered, on_project_changed
    )


def close_plugin():
    global plugin_widget, project_opened_handler, project_created_handler, project_edition_handler
    if project_opened_handler:
        substance_painter.event.DISPATCHER.disconnect(substance_painter.event.ProjectOpened, project_opened_handler)
        project_opened_handler = None
    if project_created_handler:
        substance_painter.event.DISPATCHER.disconnect(substance_painter.event.ProjectCreated, project_created_handler)
        project_created_handler = None
    if project_edition_handler:
        substance_painter.event.DISPATCHER.disconnect(substance_painter.event.ProjectEditionEntered, project_edition_handler)
        project_edition_handler = None
    if plugin_widget:
        substance_painter.ui.delete_ui_element(plugin_widget)
        plugin_widget = None

if __name__ == "__main__":
    start_plugin()