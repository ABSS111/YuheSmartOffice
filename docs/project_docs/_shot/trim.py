import sys
from PIL import Image
im = Image.open(sys.argv[1]).convert("RGB")
w,h = im.size
px = im.load()
last = 0
for y in range(h-1,-1,-1):
    for x in range(0,w,3):
        r,g,b = px[x,y]
        if not (r>245 and g>245 and b>245):
            last = y; break
    if last: break
im.crop((0,0,w,min(h,last+40))).save(sys.argv[2], optimize=True)
print("crop", (w, min(h,last+40)))
