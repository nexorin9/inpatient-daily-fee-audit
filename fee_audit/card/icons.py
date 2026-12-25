"""图标：Phosphor inline SVG（regular / fill 两态）。

**本模块只放图标路径与令牌引用**，不写任何色值、字号、间距：

* 图形来自 Phosphor Icons（MIT），取 ``assets/regular`` 与 ``assets/fill``
  的 ``<path d="…">`` 几何数据，viewBox 统一 256×256；
* 颜色一律走 ``fill="currentColor"``，由调用方的令牌类名/样式给色，
  因此同一个图标能被 danger / success / info 等语义色复用；
* 尺寸走 ``icon_size.*`` 令牌（sm 14 / md 16 / lg 20），由
  ``fee_audit.card.tokens`` 从 ``design-system/tokens.json`` 取值换算；
* **emoji 不得作图标** —— 这是「像 demo」的最强信号，审计脚本会扫。

语义 → 图标的映射见 ``ICON_ROLE``，业务代码按语义取图标，不直接写图标名::

    from fee_audit.card.icons import icon_svg
    icon_svg("confirm")          # → '<svg …><path d="…"/></svg>'
    icon_svg("reject", tone="danger")
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from fee_audit.card.tokens import px, token

#: Phosphor 图标的统一 viewBox
VIEW_BOX = "0 0 256 256"

#: 图标来源与许可（写进 README 的「项目结构」注释，避免读者误以为是自制图形）
ICON_SOURCE = "Phosphor Icons (MIT) · @phosphor-icons/core 2.1.1"


@dataclass(frozen=True)
class IconSpec:
    """一个图标的几何数据。"""

    name: str
    weight: str  # "regular" | "fill"
    path_d: str
    view_box: str = VIEW_BOX


# ---------------------------------------------------------------------------
# 图标几何（Phosphor regular / fill）
# ---------------------------------------------------------------------------

_ICONS: dict[str, IconSpec] = {
    "check-circle": IconSpec(
        "check-circle",
        "regular",
        "M173.66,98.34a8,8,0,0,1,0,11.32l-56,56a8,8,0,0,1-11.32,0l-24-24a8,8,0,0,1,"
        "11.32-11.32L112,148.69l50.34-50.35A8,8,0,0,1,173.66,98.34ZM232,128A104,104,"
        "0,1,1,128,24,104.11,104.11,0,0,1,232,128Zm-16,0a88,88,0,1,0-88,88A88.1,88.1,0,"
        "0,0,216,128Z",
    ),
    "check-circle-fill": IconSpec(
        "check-circle-fill",
        "fill",
        "M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm45.66,85.66-56,56a8,"
        "8,0,0,1-11.32,0l-24-24a8,8,0,0,1,11.32-11.32L112,148.69l50.34-50.35a8,8,0,"
        "0,1,11.32,11.32Z",
    ),
    "x-circle": IconSpec(
        "x-circle",
        "regular",
        "M165.66,101.66,139.31,128l26.35,26.34a8,8,0,0,1-11.32,11.32L128,139.31l-26.34,"
        "26.35a8,8,0,0,1-11.32-11.32L116.69,128,90.34,101.66a8,8,0,0,1,11.32-11.32L128,"
        "116.69l26.34-26.35a8,8,0,0,1,11.32,11.32ZM232,128A104,104,0,1,1,128,24,104.11,"
        "104.11,0,0,1,232,128Zm-16,0a88,88,0,1,0-88,88A88.1,88.1,0,0,0,216,128Z",
    ),
    "x-circle-fill": IconSpec(
        "x-circle-fill",
        "fill",
        "M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm37.66,130.34a8,8,0,"
        "0,1-11.32,11.32L128,139.31l-26.34,26.35a8,8,0,0,1-11.32-11.32L116.69,128,"
        "90.34,101.66a8,8,0,0,1,11.32-11.32L128,116.69l26.34-26.35a8,8,0,0,1,11.32,"
        "11.32L139.31,128Z",
    ),
    "clock": IconSpec(
        "clock",
        "regular",
        "M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm0,192a88,88,0,1,1,88-88"
        "A88.1,88.1,0,0,1,128,216Zm64-88a8,8,0,0,1-8,8H128a8,8,0,0,1-8-8V72a8,8,0,0,1,16,"
        "0v48h48A8,8,0,0,1,192,128Z",
    ),
    "file-text": IconSpec(
        "file-text",
        "regular",
        "M213.66,82.34l-56-56A8,8,0,0,0,152,24H56A16,16,0,0,0,40,40V216a16,16,0,0,0,16,16H200"
        "a16,16,0,0,0,16-16V88A8,8,0,0,0,213.66,82.34ZM160,51.31,188.69,80H160ZM200,216H56V40"
        "h88V88a8,8,0,0,0,8,8h48V216Zm-32-80a8,8,0,0,1-8,8H96a8,8,0,0,1,0-16h64A8,8,0,0,1,"
        "168,136Zm0,32a8,8,0,0,1-8,8H96a8,8,0,0,1,0-16h64A8,8,0,0,1,168,168Z",
    ),
    "info": IconSpec(
        "info",
        "regular",
        "M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm0,192a88,88,0,1,1,88-88"
        "A88.1,88.1,0,0,1,128,216Zm16-40a8,8,0,0,1-8,8,16,16,0,0,1-16-16V128a8,8,0,0,1,0-"
        "16,16,16,0,0,1,16,16v40A8,8,0,0,1,144,176ZM112,84a12,12,0,1,1,12,12A12,12,0,0,1,"
        "112,84Z",
    ),
    "warning": IconSpec(
        "warning",
        "regular",
        "M236.8,188.09,149.35,36.22h0a24.76,24.76,0,0,0-42.7,0L19.2,188.09a23.51,23.51,0,0,"
        "0,0,23.72A24.35,24.35,0,0,0,40.55,224h174.9a24.35,24.35,0,0,0,21.33-12.19A23.51,"
        "23.51,0,0,0,236.8,188.09ZM222.93,203.8a8.5,8.5,0,0,1-7.48,4.2H40.55a8.5,8.5,0,0,"
        "1-7.48-4.2,7.59,7.59,0,0,1,0-7.72L120.52,44.21a8.75,8.75,0,0,1,15,0l87.45,"
        "151.87A7.59,7.59,0,0,1,222.93,203.8ZM120,144V104a8,8,0,0,1,16,0v40a8,8,0,0,1-16,"
        "0Zm20,36a12,12,0,1,1-12-12A12,12,0,0,1,140,180Z",
    ),
    "warning-fill": IconSpec(
        "warning-fill",
        "fill",
        "M236.8,188.09,149.35,36.22h0a24.76,24.76,0,0,0-42.7,0L19.2,188.09a23.51,23.51,0,0,"
        "0,0,23.72A24.35,24.35,0,0,0,40.55,224h174.9a24.35,24.35,0,0,0,21.33-12.19A23.51,"
        "23.51,0,0,0,236.8,188.09ZM120,104a8,8,0,0,1,16,0v40a8,8,0,0,1-16,0Zm8,88a12,12,"
        "0,1,1,12-12A12,12,0,0,1,128,192Z",
    ),
    "caret-right": IconSpec(
        "caret-right",
        "regular",
        "M181.66,133.66l-80,80a8,8,0,0,1-11.32-11.32L164.69,128,90.34,53.66a8,8,0,0,1,"
        "11.32-11.32l80,80A8,8,0,0,1,181.66,133.66Z",
    ),
    "arrows-clockwise": IconSpec(
        "arrows-clockwise",
        "regular",
        "M224,48V96a8,8,0,0,1-8,8H168a8,8,0,0,1,0-16h28.69L182.06,73.37a79.56,79.56,0,0,"
        "0-56.13-23.43h-.45A79.52,79.52,0,0,0,69.59,72.71,8,8,0,0,1,58.41,61.27a96,96,0,"
        "0,1,135,.79L208,76.69V48a8,8,0,0,1,16,0ZM186.41,183.29a80,80,0,0,1-112.47-.66"
        "L59.31,168H88a8,8,0,0,0,0-16H40a8,8,0,0,0-8,8v48a8,8,0,0,0,16,0V179.31l14.63,"
        "14.63A95.43,95.43,0,0,0,130,222.06h.53a95.36,95.36,0,0,0,67.07-27.33,8,8,0,0,"
        "0-11.18-11.44Z",
    ),
}


# ---------------------------------------------------------------------------
# 语义 → 图标 / 色调
# ---------------------------------------------------------------------------

#: 业务语义 → 图标名。业务代码只认语义，不认图标名。
ICON_ROLE: dict[str, str] = {
    "confirm": "check-circle",       # 已确认 / 合规
    "reject": "x-circle",            # 已退回
    "pending": "clock",              # 待确认
    "basis": "file-text",            # 依据行
    "notice": "info",                # 说明 / 口径提示
    "alert": "warning",              # 拒判 / 错误
    "expand": "caret-right",         # 展开明细
    "retry": "arrows-clockwise",     # 重试
}

#: 语义 → 色调令牌名（**令牌名**，不是色值）。取色由渲染层按名解析。
ICON_TONE: dict[str, str] = {
    "primary": "color.primary",
    "danger": "color.danger",
    "warning": "color.warning",
    "success": "color.success",
    "info": "color.info",
    "muted": "color.text-secondary",
}

#: 尺寸档 → 尺寸令牌名
SIZE_TOKENS: dict[str, str] = {
    "sm": "icon_size.sm",
    "md": "icon_size.md",
    "lg": "icon_size.lg",
}


def icon_names() -> list[str]:
    """全部可用图标名（按字典序）。"""
    return sorted(_ICONS)


def resolve(name: str) -> IconSpec:
    """按图标名或业务语义取图标几何。"""
    key = ICON_ROLE.get(name, name)
    if key not in _ICONS:
        raise KeyError(f"没有这个图标：{name!r}（可选：{', '.join(icon_names())}）")
    return _ICONS[key]


def icon_svg(
    name: str,
    *,
    size: str = "md",
    tone: str | None = None,
    title: str | None = None,
    class_name: str | None = None,
) -> str:
    """渲染一枚 inline SVG 图标。

    :param name: 图标名或业务语义（见 ``ICON_ROLE``）
    :param size: 尺寸档 ``sm`` / ``md`` / ``lg``，取 ``icon_size.*`` 令牌
    :param tone: 语义色调名（``danger`` / ``success`` / …），**只写进 class**
    :param title: 无障碍标题；给了就渲染 ``<title>``，否则 ``aria-hidden``
    :param class_name: 附加 class（模板层用来定位与着色）

    颜色不内联：SVG 用 ``fill="currentColor"``，实际颜色由外层元素的
    ``color`` 决定 —— 也就是令牌里的语义色。这样同一枚图标能被四种状态复用。
    """
    spec = resolve(name)
    if size not in SIZE_TOKENS:
        raise KeyError(f"没有这个尺寸档：{size!r}（可选：{', '.join(sorted(SIZE_TOKENS))}）")

    dimension = px(SIZE_TOKENS[size])
    classes: list[str] = ["fee-icon", f"fee-icon--{size}"]
    if tone:
        if tone not in ICON_TONE:
            raise KeyError(f"没有这个色调：{tone!r}（可选：{', '.join(sorted(ICON_TONE))}）")
        classes.append(f"fee-icon--{tone}")
    if class_name:
        classes.append(class_name)

    a11y = (
        f'role="img" aria-label="{title}"'
        if title
        else 'aria-hidden="true" focusable="false"'
    )
    return (
        f'<svg class="{" ".join(classes)}" width="{dimension:g}" height="{dimension:g}" '
        f'viewBox="{spec.view_box}" fill="currentColor" {a11y}>'
        f'<path d="{spec.path_d}"/>'
        f"</svg>"
    )


def icon_map(names: Iterable[str], *, size: str = "md") -> dict[str, str]:
    """批量渲染成 ``{名字: svg}`` 映射（预览页拼卡片用）。"""
    return {name: icon_svg(name, size=size) for name in names}


__all__ = [
    "ICON_ROLE",
    "ICON_SOURCE",
    "ICON_TONE",
    "SIZE_TOKENS",
    "IconSpec",
    "VIEW_BOX",
    "icon_map",
    "icon_names",
    "icon_svg",
    "resolve",
    "token",
]
