from rules import Parcel


def quote(parcel: Parcel) -> int:
    """运费包含首重、续重和偏远地区附加费。"""
    extra = parcel.units() - 1
    return 800 + 200 * extra + (500 if parcel.remote else 0)
