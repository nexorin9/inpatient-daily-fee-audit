"""卡片层：IM 卡片（飞书 / 企业微信）的渲染与状态文案。

本包只负责**把判定结论变成一张能给人看的卡片**，不负责判定 —— 判定在
``fee_audit.engine``。分三层：

* ``tokens`` —— 读 ``design-system/tokens.json``（唯一真源是 ``tokens.css``），
  按令牌名取色取号，代码里不写死十六进制值；
* ``icons``  —— Phosphor inline SVG 几何，颜色走 ``currentColor``，emoji 不得作图标；
* ``templates`` / ``states`` —— 卡片版式与七态文案（任务 3 落）；
* ``anchors`` / ``assembly`` —— 依据行锚点深链与真实结论装配（任务 43 落）。
"""

from __future__ import annotations

__all__ = ["anchors", "assembly", "icons", "states", "templates", "tokens"]
