"""SHADOW MODE ONLY. There is no live order path in this bot.
Going live needs the owner's explicit approval AND a separate, audited build. This stub only raises."""

class LiveTradingDisabled(RuntimeError):
    pass

def place_order(*args, **kwargs):
    raise LiveTradingDisabled("shadow mode: live orders are not built. Needs the owner's explicit approval and a audited live build.")
