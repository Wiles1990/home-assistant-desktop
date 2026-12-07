"""Draw the HA Desktop icon: a dashboard-style house with a mic badge (original artwork)."""
from PIL import Image, ImageDraw

S = 1024


def draw(size=S):
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # rounded-square tile, Home Assistant-style blue
    d.rounded_rectangle((40, 40, S - 40, S - 40), radius=210, fill=(24, 188, 242))
    d.rounded_rectangle((40, 520, S - 40, S - 40), radius=210, fill=(3, 169, 244))
    d.rectangle((40, 520, S - 40, 700), fill=(3, 169, 244))
    # house outline
    w = 58
    roof = [(512, 190), (230, 450), (794, 450)]
    d.line([roof[1], roof[0], roof[2]], fill="white", width=w, joint="curve")
    for p in roof:
        d.ellipse((p[0] - w / 2, p[1] - w / 2, p[0] + w / 2, p[1] + w / 2), fill="white")
    d.rounded_rectangle((285, 420, 739, 800), radius=40, outline="white", width=w)
    # dashboard tiles inside the house
    for x0, y0 in ((355, 490), (530, 490), (355, 625)):
        d.rounded_rectangle((x0, y0, x0 + 140, y0 + 110), radius=22, fill="white")
    # mic badge bottom-right
    cx, cy, r = 720, 735, 175
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255))
    d.ellipse((cx - r + 22, cy - r + 22, cx + r - 22, cy + r - 22), fill=(33, 33, 33))
    d.rounded_rectangle((cx - 42, cy - 105, cx + 42, cy + 30), radius=42, fill="white")
    d.arc((cx - 82, cy - 70, cx + 82, cy + 72), 0, 180, fill="white", width=22)
    d.line((cx, cy + 72, cx, cy + 112), fill="white", width=22)
    d.line((cx - 45, cy + 112, cx + 45, cy + 112), fill="white", width=22)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    big = draw()
    big.resize((256, 256), Image.LANCZOS).save("icon.png")
    big.save("icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("icon.png / icon.ico written")
