from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from autodl_fresh.image_picker import ImagePicker, image_columns


def test_base_image_filters_compare_separate_fields_and_keep_exact_id():
    app = QApplication.instance() or QApplication([])
    target = {"id": "target-image", "label": "PyTorch / 2.5.1 / 3.12(ubuntu22.04) / 12.4",
              "accelerator_name": "CUDA"}
    images = [
        {"id": "previous-image", "label": "PyTorch / 2.0 / 3.8(ubuntu20.04) / 11.8"},
        target,
        {"id": "tf-image", "label": "TensorFlow / 2.9.0 / 3.8(ubuntu20.04) / 11.2"},
    ]
    picker = ImagePicker(None, images, "basicImage", images[0])
    assert picker.table.rowCount() == 3
    assert picker.selected_image() == images[0]
    framework = picker.filters[0][1]
    version = picker.filters[1][1]
    framework.setCurrentIndex(framework.findData("PyTorch"))
    assert picker.table.rowCount() == 2
    assert version.findData("2.9.0") == -1
    picker.search.setText("pytorch python3.12 ubuntu22.04 cuda12.4")
    assert picker.table.rowCount() == 1
    assert picker.selected_image() == target
    assert [picker.table.item(0, column).text() for column in range(5)] == [
        "PyTorch", "2.5.1", "3.12", "ubuntu22.04", "CUDA 12.4",
    ]
    picker.search.setText("no match")
    assert picker.table.rowCount() == 0 and not picker.confirm.isEnabled()
    picker.clear.click()
    assert picker.table.rowCount() == 3 and picker.selected_image() is None
    QTest.keyClick(picker.search, Qt.Key.Key_Down)
    QTest.keyClick(picker.search, Qt.Key.Key_Down)
    QTest.keyClick(picker.search, Qt.Key.Key_Return)
    assert picker.result() == ImagePicker.DialogCode.Accepted and picker.selected_image() == target
    picker.deleteLater()
    app.processEvents()


def test_community_same_display_name_keeps_original_version_and_ids():
    app = QApplication.instance() or QApplication([])
    images = [
        {"id": "repo-001", "kind": "image", "version": "1.0", "label": "同名镜像 / v1.0"},
        {"id": "repo-002", "kind": "image", "version": "1.0", "label": "同名镜像 / v1.0"},
    ]
    picker = ImagePicker(None, images, "CodeWithGPU", images[1])
    assert picker.selected_image() == images[1]
    picker.search.setText("repo-001")
    assert picker.selected_image() == images[0]
    picker.reject()
    assert picker.result() == ImagePicker.DialogCode.Rejected
    assert image_columns({"label": "项目 / 私有镜像"}, False) == ("项目 / 私有镜像",)
    picker.deleteLater()
    app.processEvents()
