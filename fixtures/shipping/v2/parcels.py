"""运费按克计重，金额单位为分。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Parcel:
    grams: int
    remote: bool = False

    def units(self) -> int:
        """每满或不足五百克都算一档。"""
        if self.grams <= 0:
            raise ValueError("INVALID_WEIGHT")
        return (self.grams + 499) // 500
