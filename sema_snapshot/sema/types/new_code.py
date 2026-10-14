from typing import Literal
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.property_format import SpaceheatName


class NewCode(SemaType):
    """Sema: https://schemas.electricity.works/types/new.code/100"""

    hw_uid: str
    actor_node_name: SpaceheatName
    type_name: Literal["new.code"] = "new.code"
    version: Literal["100"] = "100"
