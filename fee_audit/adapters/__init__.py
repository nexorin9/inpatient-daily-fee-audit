"""取数适配层：三种形态（HIS 只读视图 / 文件投递 / HIS 查询接口）产出同一内部结构 StayRecord。"""

from . import base  # noqa: F401
from . import file_drop  # noqa: F401
from . import db_view  # noqa: F401
from . import his_api  # noqa: F401
from .base import (  # noqa: F401
    ADAPTER_SIGNATURE,
    AdapterError,
    AdapterResult,
    AdapterSpec,
    FieldMappingMismatchError,
    build_conclusion_guard,
    registered_adapters,
)
