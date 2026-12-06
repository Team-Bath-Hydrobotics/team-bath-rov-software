# 1. Load the hurricane image and convert it to black and white (greyscale).
# 2. Blur it twice with a Gaussian filter: a light blur (keeps the small dark
#    eye) and a wide blur (the average brightness of the area around it).
# 3. The eye is a dark hole inside bright cloud, so it's the point where the
#    surroundings are much brighter than the point itself.
# 4. Make an all-black image with a single white pixel at the eye.
# 5. Draw a red square on the greyscale image at that pixel and save it.

import os

import matplotlib.pyplot as plt
import numpy as np
from scipy import ndimage

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_IMAGE = os.path.join(SCRIPT_DIR, "..", "..", "Hurricane Data", "chosen-image.jpeg") # change filepath to raw image
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "data")
EYE_PIXEL_IMAGE = os.path.join(OUTPUT_DIR, "eye_pixel.png")    # black + one white pixel
MARKED_IMAGE = os.path.join(OUTPUT_DIR, "eye_marked.png")      # greyscale + red square

# Tuned with compare-eyes.py on hurricane_eye_pairs (hit rate 78.7% -> 85.6%)
LIGHT_SIGMA = 0         # light blur (pixels)
WIDE_SIGMA = 9          # wide blur, roughly the size of the area around the eye (pixels)
CLOUD_FRACTION = 0.86   # only look where the wide blur is at least 86% of its brightest
RED_DOT_RADIUS = 3      # red square is (2 * radius + 1) pixels wide


def main():
    # 1. Black and white: weighted average of R, G, B (0.0 = black, 1.0 = white)
    image = plt.imread(INPUT_IMAGE)[:, :, :3].astype(float) / 255
    grey = image @ [0.299, 0.587, 0.114]

    # 2. Two Gaussian blurs
    light = ndimage.gaussian_filter(grey, LIGHT_SIGMA)
    wide = ndimage.gaussian_filter(grey, WIDE_SIGMA)

    # 3. How much darker each point is than its surroundings, inside bright cloud only
    darker_than_around = wide - light
    in_cloud = wide > CLOUD_FRACTION * wide.max()
    score = np.where(in_cloud, darker_than_around, 0)
    eye_row, eye_col = np.unravel_index(np.argmax(score), score.shape)
    print(f"Eye found at x={eye_col}, y={eye_row}")

    # 4. All black, one white pixel at the eye
    eye_pixel = np.zeros_like(grey)
    eye_pixel[eye_row, eye_col] = 1.0

    # 5. Red square on the greyscale image (everything else stays black and white)
    marked = np.stack([grey, grey, grey], axis=-1)
    r = RED_DOT_RADIUS
    marked[max(0, eye_row - r):eye_row + r + 1, max(0, eye_col - r):eye_col + r + 1] = [1.0, 0.0, 0.0]

    # Save as PNG (lossless, so the red stays exactly #FF0000 for random-crop.py)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    plt.imsave(EYE_PIXEL_IMAGE, eye_pixel, cmap="gray")
    plt.imsave(MARKED_IMAGE, marked)
    print(f"Saved {EYE_PIXEL_IMAGE}\nSaved {MARKED_IMAGE}")

    # Show each step (the single white pixel is circled so you can see it)
    fig, axes = plt.subplots(1, 5, figsize=(22, 4))
    steps = [(grey, "Black and white"), (wide, "Wide Gaussian"), (score, "Darker than around"),
            (eye_pixel, "Eye pixel"), (marked, "Marked")]
    for axis, (step_image, title) in zip(axes, steps):
        axis.imshow(step_image, cmap="gray")
        axis.set_title(title)
        axis.axis("off")
    axes[3].scatter(eye_col, eye_row, s=200, facecolors="none", edgecolors="white")
    fig.tight_layout()
    plt.show()


if __name__ == "__main__":
    main()
