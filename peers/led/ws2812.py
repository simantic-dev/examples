# WS2812 / SK6812 LED chain as a Scripted.ScriptedGpioPeer in burst mode: one burst per frame on the data line, decoded from the
# edge timestamps (the engine stamps each edge; the peer never drives the line). L3: pad edges in, pixels out.
#
# Decode (WS2812B datasheet, 800 kHz class): a bit is one rising edge to the next; the high time tells the value,
# T0H = 0.4 us nominal, T1H = 0.8 us; high > T_SPLIT_NS is a 1. Bits are packed MSB first into bytes, three bytes (G, R, B on the
# wire, the part's colour order) per pixel. A bit whose rising-edge period is outside PERIOD_NS +- PERIOD_TOL_NS counts as bad,
# and so does a frame whose bit count is not a multiple of 24. The line idles low, so a frame ends with the burst gap
# (BURST_GAP_NS, above any in-frame low and below the >50 us reset that latches the pixels).
# Every frame is logged: `WS2812 frame <n>: <pixels> px grb=<hex per pixel...> bad=<bits>`; self.frames counts the frames
# and self.bad the bad bits and ragged frames. No frame is kept: a list of them grows all run and slows Python's garbage collector.
#
# MODELED SIMPLIFICATION: no reset-latch timing check (a frame's pixels show as soon as its burst ends), no
# daisy-chain shift (the whole frame belongs to this one peer), no RGBW (SK6812 4-byte pixels read as ragged).
T_SPLIT_NS = globals().get("T_SPLIT_NS", 600)
PERIOD_NS = globals().get("PERIOD_NS", 1200)
PERIOD_TOL_NS = globals().get("PERIOD_TOL_NS", 150)


def decode(edges):
    """[(t_ns, level)] -> (bytes, bad_bits): one bit per rising edge, closed by the following falling edge."""
    bits, bad, rise, last_rise = [], 0, None, None
    for t, level in edges:
        if level and rise is None:
            rise = t
        elif not level and rise is not None:
            bits.append(1 if t - rise > T_SPLIT_NS else 0)
            if last_rise is not None and abs((rise - last_rise) - PERIOD_NS) > PERIOD_TOL_NS:
                bad += 1
            last_rise, rise = rise, None
    out = bytearray()
    for i in range(0, len(bits) - len(bits) % 8, 8):
        out.append(int("".join(map(str, bits[i:i + 8])), 2))
    if len(bits) % 24:
        bad += 1
    return bytes(out), bad


class Slave:
    BURST_GAP_NS = 20_000

    def __init__(self, ctx):
        self.ctx = ctx
        self.frames = 0
        self.bad = 0

    def on_burst(self, line, edges):
        data, bad = decode(edges)
        pixels = [tuple(data[i:i + 3]) for i in range(0, len(data) - len(data) % 3, 3)]
        self.frames += 1
        self.bad += bad
        self.ctx.info("WS2812 frame %d: %d px grb=%s bad=%d" % (
            self.frames, len(pixels), " ".join("%02x%02x%02x" % p for p in pixels), bad))
        return None
