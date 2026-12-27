"""射频和维护页共用的设备状态开关。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton


def configure_switch(switch: QPushButton) -> None:
    switch.setObjectName("customerArraySwitch")
    switch.setCheckable(True)
    switch.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
    switch.setFixedSize(50, 28)


def switch_style(pal: dict[str, str]) -> str:
    return (
        f"#customerArraySwitch {{ background-color: {pal['card_2']}; color: {pal['text_2']}; "
        f"border: 1px solid {pal['border_2']}; border-radius: 14px; "
        "text-align: left; padding: 0 5px; font-size: 16px; }"
        f"#customerArraySwitch:checked {{ background-color: {pal['accent']}; color: {pal['accent_ink']}; "
        f"border-color: {pal['accent']}; text-align: right; }}"
        f"#customerArraySwitch:disabled {{ border-color: {pal['border']}; }}"
        f"#customerArraySwitch:checked:disabled {{ background-color: {pal['selected_bg']}; "
        f"color: {pal['selected_text']}; }}"
        f"#customerArraySwitch:focus {{ border: 2px solid {pal['focus']}; }}"
    )
