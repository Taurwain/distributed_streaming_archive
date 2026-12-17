"""Generate 720p BGR0 frames for FFmpeg, paced by a monotonic clock."""
from binascii import crc_hqx
from math import cos, sin, tau
import sys
import time

import cairo

W, H, FPS = 1280, 720, 30
WHITE = (0.93, 0.97, 1)
MUTE = (0.54, 0.70, 0.80)
MINT = (0.24, 1, 0.81)
AMBER = (1, 0.68, 0.34)
MID = (905, 348)
frame = cairo.ImageSurface(cairo.FORMAT_RGB24, W, H)
c = cairo.Context(frame)


def text(x, y, label, size, color=WHITE, bold=False, mono=True):
    c.select_font_face("Noto Sans Mono" if mono else "Noto Sans", 0, int(bold))
    c.set_font_size(size)
    c.set_source_rgb(*color)
    c.move_to(x, y)
    c.show_text(label)
    c.new_path()


def line(x, y, xx, yy, color, width=1, alpha=1):
    c.set_source_rgba(*color, alpha)
    c.set_line_width(width)
    c.move_to(x, y)
    c.line_to(xx, yy)
    c.stroke()


def dot(x, y, r, color, alpha=1):
    c.set_source_rgba(*color, alpha)
    c.arc(x, y, r, 0, tau)
    c.fill()


def backdrop():
    g = cairo.RadialGradient(*MID, 0, *MID, 860)
    g.add_color_stop_rgb(0, .04, .18, .24)
    g.add_color_stop_rgb(.5, .033, .084, .15)
    g.add_color_stop_rgb(1, .02, .037, .087)
    c.set_source(g)
    c.paint()
    for x in range(64, 1217, 24):
        for y in range(108, 590, 24):
            dot(x, y, 1, MUTE, .19)
    for y in [84, 610]:
        line(64, y, 1216, y, MUTE, 1, .4)
    for i, h in enumerate([8, 18, 30, 18, 8]):
        line(66 + i*7, 47-h/2, 66 + i*7, 47+h/2, MINT, 4)
    text(115, 56, "Вектор", 27, WHITE, True, False)
    text(239, 54, "/  ТЕЛЕМЕТРИЯ", 18, MUTE)
    text(900, 54, "СИНТЕТИЧЕСКИЙ СИГНАЛ", 17, MUTE)
    text(1171, 54, "LIVE", 18, MINT, True)
    text(64, 167, "01   /   ВРЕМЯ ЭФИРА", 18, MINT)
    text(64, 368, "02   /   ФАЗА СИГНАЛА", 18, MUTE)
    text(64, 572, "I   СИНФАЗНЫЙ", 16, MINT)
    text(315, 572, "Q   КВАДРАТУРНЫЙ", 16, AMBER)
    for i in range(11):
        line(64+50*i, 402, 64+50*i, 538, MUTE, 1, .15)
    line(64, 470, 564, 470, MUTE, 1, .4)
    c.save()
    c.translate(*MID)
    for r in (65, 130, 195, 234):
        c.arc(0, 0, r, 0, tau)
        c.set_source_rgba(*MUTE, .26)
        c.stroke()
    for i in range(120):
        a = i*tau/120
        r = 219 if i % 10 == 0 else 228
        line(r*cos(a), r*sin(a), 234*cos(a), 234*sin(a), MUTE, 1.5, .7)
    for i in range(4):
        a = i*tau/4
        line(0, 0, 216*cos(a), 216*sin(a), MUTE, 1, .21)
    c.restore()
    text(64, 686, "UTC   /", 15, MUTE)
    text(909, 686, "H.264   /   720p   /   30 FPS", 17, MUTE)
    surface = cairo.ImageSurface(cairo.FORMAT_RGB24, W, H)
    ctx = cairo.Context(surface)
    ctx.set_source_surface(frame)
    ctx.paint()
    return surface


def orbit(t):
    c.save()
    c.translate(*MID)
    c.rotate(t*.19)
    for i in range(24):
        u = i/23
        c.set_line_width(1.6)
        c.set_source_rgba(.24, .45 + .55*u, 1-.2*u, .52+.44*u)
        for j in range(241):
            a = tau*j/240
            r = 84+84*u+30*sin(3*a+u*5+t)+14*sin(7*a-t*1.7)+9*cos(5*a+u*6-t)
            c.line_to(r*cos(a), r*sin(a))
        c.close_path()
        c.stroke()
    for i in range(48):
        a = t*.92 - i*.014
        dot(234*cos(a), 234*sin(a), 3, AMBER, (1-i/48)**2)
    dot(234*cos(t*.92), 234*sin(t*.92), 7, AMBER)
    dot(0, 0, 17+4*cos(2*t), MINT, .15)
    dot(0, 0, 6, MINT)
    c.restore()


def draw(bg, ms, elapsed):
    t = elapsed / 1000
    c.set_source_surface(bg)
    c.paint()
    dot(1151, 47, 6, MINT, .7+.3*cos(t*5))
    s = elapsed // 1000
    text(59, 271, f"{s//3600%100:02}:{s//60%60:02}:{s%60:02}", 78, WHITE, True)
    text(439, 271, f".{elapsed%1000:03}", 49, MINT, True)
    for phase, color in [(0, MINT), (tau/4, AMBER)]:
        c.set_source_rgb(*color)
        c.set_line_width(3)
        for i in range(251):
            y = 470 + (40+16*sin(t+i*.033))*sin(i*.088-4*t+phase)
            c.line_to(64+2*i, y)
        c.stroke()
        dot(564, y, 5, color)
    orbit(t)
    # 48-bit Unix ms + CRC-16/CCITT-FALSE, MSB first. Read the centre of each cell.
    code = ms << 16 | crc_hqx(ms.to_bytes(6, "big"), 0xffff)
    for i in range(64):
        c.set_source_rgb(*(MINT if code & (1 << (63-i)) else (.12, .22, .29)))
        c.rectangle(64+i*18, 632, 15, 23)
        c.fill()
    text(147, 686, time.strftime("%Y-%m-%d  %H:%M:%S", time.gmtime(ms//1000))
         + f".{ms%1000:03}", 17)
    frame.flush()


if __name__ == "__main__":
    bg = backdrop()
    start = time.monotonic_ns()
    index = 0
    try:
        while True:
            deadline = start + index*10**9//FPS
            time.sleep(max(0, (deadline-time.monotonic_ns())/1e9))
            draw(bg, time.time_ns()//10**6, (time.monotonic_ns()-start)//10**6)
            sys.stdout.buffer.write(frame.get_data())
            index += 1
    except BrokenPipeError:
        pass
