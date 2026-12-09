# Takes the image made by find-eye.py (greyscale with a red square on the eye)
# and makes random crops. Each crop has a random width and height and
# a random position, so the eye isn't always in the centre, but the red square
# is never cut off. Each crop is then resized to the same final size.

import os

import matplotlib.pyplot as plt
import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_IMAGE = os.path.join(SCRIPT_DIR, "data", "eye_marked.png")
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "data", "crops")

NUM_CROPS = 5
MIN_SIZE = 200          # smallest crop width/height (pixels)
MAX_SIZE = 600          # largest crop width/height (pixels)
FINAL_SIZE = 448        # every crop is resized to FINAL_SIZE x FINAL_SIZE
RED_MARGIN = 3         # pixels to keep between the red square and the crop edge
RANDOM_SEED = 42        # set to None for different crops every run


def find_red_box(image):
    # Returns (top, bottom, left, right) of all the pure red pixels
    red = (image[:, :, 0] > 0.9) & (image[:, :, 1] < 0.1) & (image[:, :, 2] < 0.1)
    rows = np.where(red.any(axis=1))[0]
    cols = np.where(red.any(axis=0))[0]
    return rows[0], rows[-1], cols[0], cols[-1]


def random_start(rng, image_length, crop_length, keep_start, keep_end):
    # Random first row/column so the crop stays inside the image and still
    # contains everything from keep_start to keep_end
    lowest = max(0, keep_end - crop_length + 1)
    highest = min(keep_start, image_length - crop_length)
    return int(rng.integers(lowest, highest + 1))


def resize_nearest(image, size):
    # Nearest-neighbour resize: no blending, so the red stays pure red
    height, width = image.shape[:2]
    rows = (np.arange(size) * height / size).astype(int)
    cols = (np.arange(size) * width / size).astype(int)
    return image[rows[:, None], cols[None, :]]


def main():
    rng = np.random.default_rng(RANDOM_SEED)
    image = plt.imread(INPUT_IMAGE)[:, :, :3]
    height, width = image.shape[:2]

    top, bottom, left, right = find_red_box(image)
    keep_top, keep_bottom = top - RED_MARGIN, bottom + RED_MARGIN
    keep_left, keep_right = left - RED_MARGIN, right + RED_MARGIN

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    crops = []
    for i in range(NUM_CROPS):
        # Random size (width and height picked separately) and random position
        crop_h = int(rng.integers(min(MIN_SIZE, height), min(MAX_SIZE, height) + 1))
        crop_w = int(rng.integers(min(MIN_SIZE, width), min(MAX_SIZE, width) + 1))
        y = random_start(rng, height, crop_h, keep_top, keep_bottom)
        x = random_start(rng, width, crop_w, keep_left, keep_right)

        crop = resize_nearest(image[y:y + crop_h, x:x + crop_w], FINAL_SIZE)
        out_path = os.path.join(OUTPUT_DIR, f"crop_{i}.png")
        plt.imsave(out_path, crop)
        crops.append(crop)
        print(f"Saved {out_path} (cut {crop_w}x{crop_h} at x={x}, y={y})")

    fig, axes = plt.subplots(1, NUM_CROPS, figsize=(4 * NUM_CROPS, 4))
    for i, (axis, crop) in enumerate(zip(axes, crops)):
        axis.imshow(crop)
        axis.set_title(f"crop_{i}")
        axis.axis("off")
    fig.tight_layout()
    plt.show()


if __name__ == "__main__":
    main()
