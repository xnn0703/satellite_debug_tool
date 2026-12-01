"""安装参考平面回归：所有模型显示共享的水平零姿态参考面。"""

from __future__ import annotations

import pytest
from pyqtgraph.opengl.items.GLGridItem import GLGridItem

from satellite_debug_tool.ui.attitude_widget import AttitudeWidget


def test_reference_plane_is_adaptive_to_model_radius(qapplication_session) -> None:
    """参考面按当前模型包围球半径自适应：任意尺寸模型平面都在球外。"""
    import numpy as np

    widget = AttitudeWidget()
    try:
        assert isinstance(widget._grid, GLGridItem)
        assert widget._grid in widget._gl_view.items

        # 占位机体（半尺寸 0.6/1.8/0.08）包围球半径 ≈1.899。
        expected_radius = float(np.sqrt(0.6**2 + 1.8**2 + 0.08**2))
        expected_z = -(expected_radius + 0.35)
        assert widget._reference_plane_z == pytest.approx(expected_z, abs=0.01)
        size = max(7.0, round((expected_radius + 0.7) * 2.0, 1))
        assert widget._grid.size() == [size, size, 1.0]
        assert widget._grid.spacing() == [size / 14.0, size / 14.0, 1.0]

        # 姿态变化不改变参考面位置。
        widget.update_attitude(20.0, -10.0, 30.0, "roll", "pitch", "yaw")
        assert widget._reference_plane_z == pytest.approx(expected_z, abs=0.01)
        assert widget._grid.size() == [size, size, 1.0]
    finally:
        widget.close()
        widget.deleteLater()


def test_local_tilt_preview_keeps_transform_across_mesh_rebuild(qapplication_session) -> None:
    widget = AttitudeWidget()
    try:
        widget.update_attitude(15.0, -20.0, None, "roll", "pitch", "yaw", show_tilt_preview=True)
        preview_transform = widget._body.transform()
        widget._have_ant = True
        widget.update_pointing(None, None, 30.0, 42.0)
        assert len(widget._ant_line.pos) == 0

        # 加载自定义机体，切换主题触发重建，再回到通用面板。
        assert widget.try_load_device_model("AFD01D")
        assert widget._body.visible()
        assert widget._body.transform() == preview_transform
        widget.set_theme("light")
        assert widget._body.visible()
        assert widget._body.transform() == preview_transform
        widget.clear_device_model()
        assert widget._body.visible()
        assert widget._body.transform() == preview_transform
        assert widget._body_rot is None
        assert not widget._nose_arrow.visible()

        # 未开启预览的使用方保留完整姿态渲染条件。
        widget.update_attitude(15.0, -20.0, None, "roll", "pitch", "yaw")
        assert not widget._body.visible()
    finally:
        widget.close()
        widget.deleteLater()
