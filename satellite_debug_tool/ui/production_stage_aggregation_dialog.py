"""Offline aggregation of independently finished production archives."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QThread, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from satellite_debug_tool.core.production.stage_aggregation import (
    AttemptSelection,
    StageAggregationError,
    StageBatch,
    export_stage_summary,
    load_stage_batch,
    summarize_stage_batches,
)
from satellite_debug_tool.i18n import tr, tr_source


_STAGE_LABELS = {
    "fixed": tr_source("Fixed-site"),
    "vehicle": tr_source("Vehicle"),
}
_VERDICT_LABELS = {
    "pass": tr_source("Pass"),
    "fail": tr_source("Fail"),
    "missing": tr_source("Missing"),
    "incomplete": tr_source("Evidence incomplete"),
    "aborted": tr_source("Aborted"),
    "skipped": tr_source("Skipped"),
    "selection_required": tr_source("Select an attempt"),
    "identity_conflict": tr_source("Identity conflict"),
    "identity_pending": tr_source("Identity pending"),
}


class _ArchiveReader(QThread):
    def __init__(self, path: Path, parent=None) -> None:
        super().__init__(parent)
        self.path = path
        self.result: StageBatch | None = None
        self.error = ""

    def run(self) -> None:
        try:
            self.result = load_stage_batch(self.path)
        except StageAggregationError as exc:
            self.error = str(exc)


class ProductionStageAggregationDialog(QDialog):
    """选取独立批次，在本机汇总和显式选用补测记录。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Production stage summary"))
        self.resize(860, 620)
        self._batches: dict[str, StageBatch] = {}
        self._selections: dict[tuple[str, str, str], AttemptSelection] = {}
        self._reader: _ArchiveReader | None = None
        self._archive_ids: list[str] = []

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._project = QLineEdit(self)
        form.addRow(tr("Project ID (optional)"), self._project)
        layout.addLayout(form)

        self._archives = QListWidget(self)
        self._archives.setMaximumHeight(125)
        layout.addWidget(self._archives)
        actions = QHBoxLayout()
        self._add = QPushButton(tr("Add batch archive"), self)
        self._remove = QPushButton(tr("Remove archive"), self)
        self._remove.setEnabled(False)
        actions.addWidget(self._add)
        actions.addWidget(self._remove)
        actions.addStretch()
        layout.addLayout(actions)

        self._devices = self._table([tr("Device SN"), tr("Fixed-site"), tr("Vehicle"), tr("Overall result")])
        layout.addWidget(self._devices, 2)
        self._attempts = self._table([tr("Device SN"), tr("Stage"), tr("Test"), tr("Attempt")])
        layout.addWidget(self._attempts, 2)
        self._status = QLabel(tr("Add the folders of completed test batches."), self)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self._export = buttons.addButton(tr("Export summary"), QDialogButtonBox.ButtonRole.ActionRole)
        self._export.setEnabled(False)
        layout.addWidget(buttons)
        buttons.rejected.connect(self.reject)
        self._export.clicked.connect(self._write_summary)
        self._add.clicked.connect(self._choose_archive)
        self._remove.clicked.connect(self._remove_archive)
        self._archives.currentRowChanged.connect(self._archive_selection_changed)

    def _table(self, headers: list[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers), self)
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        return table

    @Slot(int)
    def _archive_selection_changed(self, row: int) -> None:
        self._remove.setEnabled(self._reader is None and row >= 0)

    @Slot()
    def _choose_archive(self) -> None:
        path = QFileDialog.getExistingDirectory(self, tr("Select a completed batch archive"))
        if not path:
            return
        self._reader = _ArchiveReader(Path(path), self)
        self._reader.finished.connect(self._archive_read)
        self._status.setText(tr("Reading batch archive…"))
        self._add.setEnabled(False)
        self._remove.setEnabled(False)
        self._export.setEnabled(False)
        self._reader.start()

    @Slot()
    def _archive_read(self) -> None:
        reader = self._reader
        if reader is None:
            return
        self._reader = None
        self._add.setEnabled(True)
        batch = reader.result
        error = reader.error
        reader.deleteLater()
        if batch is not None:
            try:
                summarize_stage_batches((*self._batches.values(), batch))
            except StageAggregationError as exc:
                error = str(exc)
            else:
                self._batches.setdefault(batch.source_id, batch)
        self._render()
        if error:
            QMessageBox.warning(self, self.windowTitle(), error)

    @Slot()
    def _remove_archive(self) -> None:
        row = self._archives.currentRow()
        if row < 0:
            return
        source_id = self._archive_ids[row]
        self._batches.pop(source_id)
        self._selections = {
            key: value for key, value in self._selections.items() if value.source_id != source_id
        }
        self._render()

    def _render(self) -> None:
        summary = summarize_stage_batches(tuple(self._batches.values()), selections=self._selections)
        self._archives.clear()
        self._archive_ids = []
        for batch in summary.sources:
            label = tr(_STAGE_LABELS[batch.stage]) if batch.stage else tr("Mixed or unknown stage")
            self._archives.addItem(f"{batch.batch_id} · {label} · {batch.directory}")
            self._archive_ids.append(batch.source_id)
        self._devices.setRowCount(len(summary.devices))
        self._attempts.setRowCount(0)
        for index, device in enumerate(summary.devices):
            values = (
                device.serial_number, tr(_VERDICT_LABELS[device.fixed_verdict]),
                tr(_VERDICT_LABELS[device.vehicle_verdict]), tr(_VERDICT_LABELS[device.overall_verdict]),
            )
            for column, value in enumerate(values):
                self._devices.setItem(index, column, QTableWidgetItem(value))
            for cell in device.cells:
                if len(cell.candidates) < 2:
                    continue
                row = self._attempts.rowCount()
                self._attempts.insertRow(row)
                for column, value in enumerate((device.serial_number, tr(_STAGE_LABELS[cell.stage]), cell.test_id)):
                    self._attempts.setItem(row, column, QTableWidgetItem(value))
                choices = QComboBox(self._attempts)
                choices.addItem(tr("Select an attempt"), None)
                for item in cell.candidates:
                    choices.addItem(
                        f"{item.batch_id} · {item.finished_utc} · {item.source_id[:12]} · "
                        f"#{item.attempt.attempt_id} · {tr(_VERDICT_LABELS[item.verdict])}",
                        f"{item.source_id}/{item.attempt.attempt_id}",
                    )
                key = device.serial_number, cell.stage, cell.test_id
                prior = self._selections.get(key)
                if prior:
                    choices.setCurrentIndex(choices.findData(f"{prior.source_id}/{prior.attempt_id}"))
                choices.activated.connect(lambda _index, key=key, choices=choices: self._choose_attempt(key, choices))
                self._attempts.setCellWidget(row, 3, choices)
        self._attempts.setVisible(self._attempts.rowCount() > 0)
        self._archive_selection_changed(self._archives.currentRow())
        self._export.setEnabled(bool(summary.sources) and self._reader is None)
        self._status.setText(
            tr("Added archives: {archives} · Devices: {devices}", archives=len(summary.sources), devices=len(summary.devices))
            if summary.sources else tr("Add the folders of completed test batches.")
        )

    def _choose_attempt(self, key: tuple[str, str, str], choices: QComboBox) -> None:
        selected = choices.currentData()
        if selected is None:
            self._selections.pop(key, None)
        else:
            reason, confirmed = QInputDialog.getText(self, tr("Select an attempt"), tr("Reason for selecting this attempt"))
            if confirmed and reason.strip():
                source_id, _, attempt_id = selected.rpartition("/")
                self._selections[key] = AttemptSelection(
                    source_id, int(attempt_id), reason.strip(), datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
        self._render()

    @Slot()
    def _write_summary(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, tr("Select a folder for the stage summary"))
        if not folder:
            return
        try:
            summary = summarize_stage_batches(tuple(self._batches.values()), selections=self._selections)
            document, _index = export_stage_summary(summary, folder, project_id=self._project.text())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
            return
        self._status.setText(tr("Stage summary saved: {path}", path=str(document)))

    def reject(self) -> None:
        if self._reader is None:
            super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._reader is not None:
            event.ignore()
        else:
            super().closeEvent(event)
