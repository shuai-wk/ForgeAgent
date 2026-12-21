def format_label(cents: int) -> str:
    """生成元和两位小数的运费标签。"""
    return f"运费 {cents // 100}.{cents % 100:02d} 元"
